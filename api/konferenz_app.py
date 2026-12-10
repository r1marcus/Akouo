"""Konferenz aus der Gemeinde-App: Zeiten und Fernstart aus dem Tontechnik-Menü.

Die App erreicht Akouo nicht, also holt Akouo alle TAKT_S Sekunden ab (über den Audio-Dienst,
der die Zugangsdaten hat): die Konferenz-Zeiten und einen offenen Start/Stopp-Befehl.
- **Zeiten:** Die Fenster mit `quelle: "app"` gehören der App und werden bei jedem Abholen
  durch deren Liste ersetzt; hier eingetragene Fenster bleiben. Ein hier eingetragenes Fenster
  mit genau denselben Zeiten wie eines aus der App wird zu dem aus der App (kein Doppel).
- **Befehl:** wie *Jetzt starten* / *Stoppen* auf der Konferenz-Seite (konferenz.hand_setzen).
- **Rückmeldung:** welche Version der Zeiten übernommen und welcher Befehl ausgeführt ist —
  die App zeigt danach den grünen Haken — und wie es der Konferenz gerade geht.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Optional

import httpx
from sqlalchemy.exc import SQLAlchemyError

import konferenz
from database import AsyncSessionLocal

_log = logging.getLogger(__name__)

TAKT_S = 15.0
AUDIO = konferenz.AUDIO_SERVICE_URL


def zusammenfuehren(cfg: dict, app_fenster: list[dict]) -> list[dict]:
    """Eigene Fenster behalten, die der App durch deren aktuelle Liste ersetzen."""
    aus_app = [{"von": f["von"], "bis": f["bis"], "quelle": "app"} for f in app_fenster]
    zeiten = {(f["von"], f["bis"]) for f in aus_app}
    eigene = [f for f in cfg.get("fenster") or []
              if f.get("quelle") != "app" and (f["von"], f["bis"]) not in zeiten]
    return sorted(eigene + aus_app, key=lambda f: f["von"])


async def takt(client: httpx.AsyncClient, jetzt: Optional[datetime] = None) -> Optional[dict]:
    """Einmal abholen, übernehmen, ausführen, zurückmelden. Gibt die Rückmeldung zurück."""
    jetzt = jetzt or datetime.now()
    r = await client.get(f"{AUDIO}/api/online/konferenz")
    if r.status_code != 200:
        return None                         # App nicht eingerichtet oder nicht erreichbar
    daten = r.json()
    async with AsyncSessionLocal() as db:
        cfg = await konferenz.lesen(db)
        neu = zusammenfuehren(cfg, daten.get("fenster") or [])
        if neu != cfg.get("fenster"):
            cfg = konferenz.pruefen({**cfg, "fenster": neu})
            await konferenz.speichern(db, cfg)
            konferenz.hand = None           # wie beim Speichern auf der Konferenz-Seite
            _log.info("Konferenz: %d Zeitfenster aus der App übernommen", len(daten.get("fenster") or []))
    befehl = daten.get("befehl") or {}
    fehler = None
    if befehl.get("art") in ("start", "stop"):
        if befehl["art"] == "start" and not cfg.get("url"):
            fehler = "In Akouo ist keine Konferenz-Adresse eingetragen"
        else:
            konferenz.hand_setzen(cfg, befehl["art"] == "start", jetzt)
            _log.info("Konferenz: %s aus der App", befehl["art"])
    audio = await konferenz.abgleichen(client, cfg, jetzt) or {}
    meldung = {
        "version": daten.get("version", 0),
        "befehl_nr": befehl.get("nr", 0),
        "status": {
            "laeuft": bool(audio.get("laeuft")),
            "soll": konferenz.soll_laufen(cfg, jetzt, konferenz.hand),
            "verbindet": bool(audio.get("verbindet")),
            "fehler": fehler or audio.get("fehler"),
            "seit": audio.get("seit"),
            "von_hand": konferenz.hand is not None,
            "naechstes": konferenz.naechstes(cfg, jetzt),
        },
    }
    await client.post(f"{AUDIO}/api/online/konferenz", json=meldung)
    return meldung


async def schleife() -> None:
    async with httpx.AsyncClient(timeout=20.0) as client:
        while True:
            try:
                await takt(client)
            except (httpx.HTTPError, SQLAlchemyError, ValueError, KeyError, TypeError) as fehler:
                _log.info("Konferenz aus der App: %s", type(fehler).__name__)
            await asyncio.sleep(TAKT_S)
