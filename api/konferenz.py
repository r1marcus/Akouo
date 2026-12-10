"""Konferenz-Weiterleitung: wann sie laufen soll — und die Schleife, die dafür sorgt.

Eingestellt werden die Adresse des Konferenz-Streams und Zeitfenster (von–bis, Ortszeit).
Innerhalb eines Fensters startet die API die Weiterleitung im Audio-Dienst selbst und
prüft alle 10 s, dass sie läuft; danach stoppt sie sie. Störungen (Empfang weg, keine
Daten) fängt der Audio-Dienst ab, indem er neu verbindet. Reißt der Audio-Dienst selbst
weg (Neustart), startet diese Schleife die Weiterleitung beim nächsten Takt wieder.

Von Hand starten oder stoppen geht immer. Das gilt, bis sich der Fensterzustand ändert —
wer mitten im Fenster stoppt, bleibt gestoppt, bis das Fenster vorbei ist; wer außerhalb
startet, läuft weiter, bis das nächste Fenster beginnt und wieder endet.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime
from typing import Any, Optional

import httpx
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from database import AsyncSessionLocal
from models import Setting

_log = logging.getLogger(__name__)

AUDIO_SERVICE_URL = os.environ.get("AUDIO_SERVICE_URL", "http://127.0.0.1:8001")
SCHLUESSEL = "konferenz"
TAKT_S = 10.0
SCHEMATA = ("http://", "https://", "rtmp://", "rtmps://", "rtsp://", "srt://")
# Die Konferenzen der Gemeinden — leitet auf den MP3-Stream „Konferenzen“ weiter
# Vorgabe-Adresse der Konferenz, je Gemeinde verschieden — kommt aus der Umgebung
# (Startskript der API), nicht aus dem Code. Leer: keine Vorgabe.
STANDARD_URL = os.environ.get("KONFERENZ_STANDARD_URL", "").strip()
MAX_FENSTER = 50

# Von Hand gestartet/gestoppt: {"an": bool, "im_fenster": bool} — nur im Speicher
hand: Optional[dict] = None


def ohne_zugang(url: str) -> str:
    """Adresse ohne Benutzer und Kennwort — so meldet sie der Audio-Dienst zurück."""
    if "@" in url and "//" in url:
        schema, rest = url.split("//", 1)
        return f"{schema}//{rest.split('@', 1)[1]}"
    return url


def leer() -> dict:
    return {"url": STANDARD_URL, "aktiv": True, "fenster": []}


def _zeit(text: Any) -> datetime:
    return datetime.fromisoformat(str(text).strip())


def pruefen(roh: dict) -> dict:
    """Eingabe prüfen und in die gespeicherte Form bringen. Wirft ValueError mit einem
    festen deutschen Satz (die Oberfläche übersetzt ihn)."""
    url = str(roh.get("url") or "").strip()
    if url and "://" not in url:
        url = "https://" + url            # „live.example.org“ getippt
    if url and not url.startswith(SCHEMATA):
        raise ValueError("Die Konferenz-Adresse muss mit http://, https://, rtmp://, rtsp:// oder srt:// beginnen")
    fenster = []
    for f in (roh.get("fenster") or [])[:MAX_FENSTER]:
        try:
            von, bis = _zeit(f.get("von")), _zeit(f.get("bis"))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Ein Zeitfenster hat kein gültiges Datum")
        if bis <= von:
            raise ValueError("Ein Zeitfenster endet, bevor es beginnt")
        eintrag = {"von": von.isoformat(timespec="minutes"), "bis": bis.isoformat(timespec="minutes")}
        if f.get("quelle") == "app":        # in der Gemeinde-App eingetragen (konferenz_app.py)
            eintrag["quelle"] = "app"
        fenster.append(eintrag)
    fenster.sort(key=lambda f: f["von"])
    # Automatisch weiterleiten ist immer an (die Oberfläche zeigt den Schalter nicht mehr).
    return {"url": url, "aktiv": True, "fenster": fenster}


def im_fenster(cfg: dict, jetzt: datetime) -> bool:
    return any(_zeit(f["von"]) <= jetzt < _zeit(f["bis"]) for f in cfg.get("fenster") or [])


def naechstes(cfg: dict, jetzt: datetime) -> Optional[dict]:
    """Das laufende oder nächste Fenster."""
    for f in cfg.get("fenster") or []:
        if _zeit(f["bis"]) > jetzt:
            return f
    return None


def soll_laufen(cfg: dict, jetzt: datetime, von_hand: Optional[dict]) -> bool:
    drin = bool(cfg.get("aktiv")) and bool(cfg.get("url")) and im_fenster(cfg, jetzt)
    if von_hand is not None and von_hand.get("im_fenster") == drin:
        return bool(von_hand["an"]) and bool(cfg.get("url"))
    return drin


def hand_pruefen(cfg: dict, jetzt: datetime) -> None:
    """Hat sich der Fensterzustand seit dem Handgriff geändert, gilt wieder der Plan."""
    global hand
    drin = bool(cfg.get("aktiv")) and bool(cfg.get("url")) and im_fenster(cfg, jetzt)
    if hand is not None and hand.get("im_fenster") != drin:
        hand = None


def hand_setzen(cfg: dict, an: bool, jetzt: datetime) -> None:
    global hand
    drin = bool(cfg.get("aktiv")) and bool(cfg.get("url")) and im_fenster(cfg, jetzt)
    hand = {"an": an, "im_fenster": drin}


async def lesen(db) -> dict:
    zeile = (await db.execute(select(Setting).where(Setting.key == SCHLUESSEL))).scalar_one_or_none()
    if zeile is None or not zeile.value:
        return leer()
    try:
        # „aktiv“ ist immer an — auch wenn früher einmal ausgeschaltet gespeichert wurde.
        return {**leer(), **json.loads(zeile.value), "aktiv": True}
    except ValueError:
        return leer()


async def speichern(db, cfg: dict) -> None:
    zeile = (await db.execute(select(Setting).where(Setting.key == SCHLUESSEL))).scalar_one_or_none()
    text = json.dumps(cfg, ensure_ascii=False)
    if zeile is None:
        db.add(Setting(key=SCHLUESSEL, value=text))
    else:
        zeile.value = text
    await db.commit()


async def audio_status(client: httpx.AsyncClient) -> Optional[dict]:
    try:
        r = await client.get(f"{AUDIO_SERVICE_URL}/api/konferenz/status")
        return r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None


async def abgleichen(client: httpx.AsyncClient, cfg: dict, jetzt: datetime) -> Optional[dict]:
    """Ein Takt: Audio-Dienst auf den Sollzustand bringen. Gibt dessen Status zurück."""
    hand_pruefen(cfg, jetzt)
    soll = soll_laufen(cfg, jetzt, hand)
    status = await audio_status(client)
    if status is None:
        return None
    try:
        if soll and (not status.get("soll") or status.get("quelle") != ohne_zugang(cfg["url"])):
            r = await client.post(f"{AUDIO_SERVICE_URL}/api/konferenz/start", json={"quelle": cfg["url"]})
            status = r.json()
        elif not soll and status.get("soll"):
            status = (await client.post(f"{AUDIO_SERVICE_URL}/api/konferenz/stop")).json()
    except (httpx.HTTPError, ValueError) as fehler:
        _log.info("Konferenz: Audio-Dienst %s", type(fehler).__name__)
    return status


async def schleife() -> None:
    async with httpx.AsyncClient(timeout=10.0) as client:
        while True:
            await asyncio.sleep(TAKT_S)
            try:
                async with AsyncSessionLocal() as db:
                    cfg = await lesen(db)
                await abgleichen(client, cfg, datetime.now())
            except (SQLAlchemyError, httpx.HTTPError, ValueError, KeyError, TypeError) as fehler:
                _log.warning("Konferenz-Schleife: %s", type(fehler).__name__)
