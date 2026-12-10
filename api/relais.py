"""Ein Netzwerk-Relais (Shelly) startet und stoppt Proben-Aufnahmen.

Relais an  → Aufnahme startet als „Tontechnik und Dirigenten“, der Automodus schneidet mit.
Relais aus → Aufnahme stoppt, Schnittkanten werden nachgezogen, und alle Tracks gehen
             ins Archiv (NAS) und in die Gemeinde-App — nur für Tontechnik und Dirigenten
             sichtbar (online.NUR_TEAM), nie auf die USB-Station. Die App löscht sie nach
             vier Wochen selbst.

Eingerichtet wird es über die Umgebung, nicht im Repo: RELAIS_URL=http://<Adresse des
Relais>. Ohne sie tut die Schleife nichts.

Vorsicht ist eingebaut, weil das Relais auch während eines Gottesdienstes geschaltet werden
kann: Läuft schon eine Aufnahme, startet das Relais keine zweite. Ausschalten stoppt nur
eine Aufnahme, die das Relais selbst gestartet hat. Ein Schaltzustand zählt erst, wenn er
zweimal hintereinander gelesen wurde — ein einzelner Aussetzer im Netz schaltet nichts.

Ein Gottesdienst geht vor: Startet der Tontechniker in Akouo eine Aufnahme, während die
Probe läuft, wird die Probe beendet und nachbearbeitet (uebernehmen) und seine Aufnahme
beginnt. Was der Tontechniker gestartet hat, kann das Relais nie anhalten.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Optional

import httpx
from sqlalchemy import select

import online
from database import AsyncSessionLocal
from models import RecordingSession, SegmentExport

_log = logging.getLogger(__name__)

RELAIS_URL = os.environ.get("RELAIS_URL", "").strip().rstrip("/")
TAKT_S = 2.0
# Merkt sich die vom Relais gestartete Aufnahme über einen Neustart der API hinweg
ZUSTAND = Path(os.environ.get("RELAIS_ZUSTAND", "./data/relais.json"))

stand: dict = {"eingerichtet": bool(RELAIS_URL), "an": None, "fehler": None,
               "session_id": None, "letzte_aktion": None}


def _gemerkt() -> Optional[int]:
    try:
        return int(json.loads(ZUSTAND.read_text()).get("session_id"))
    except (OSError, ValueError, TypeError):
        return None


def _merken(session_id: Optional[int]) -> None:
    stand["session_id"] = session_id
    try:
        ZUSTAND.parent.mkdir(parents=True, exist_ok=True)
        ZUSTAND.write_text(json.dumps({"session_id": session_id}))
    except OSError as e:
        _log.warning("Relais: Zustand nicht gespeichert: %s", e)


async def _curl(adresse: str) -> dict:
    """Über das System-curl lesen. macOS verweigert Programmen ohne Freigabe „Lokales
    Netzwerk“ (hier: dem Python der API) Verbindungen ins LAN mit „No route to host“;
    Apples eigenes curl darf es."""
    proc = await asyncio.create_subprocess_exec(
        "/usr/bin/curl", "-s", "-m", "3", "-f", adresse,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    aus, _ = await proc.communicate()
    if proc.returncode != 0:
        raise httpx.ConnectError(f"curl {proc.returncode}")
    return json.loads(aus)


async def lesen(client: httpx.AsyncClient, url: str = "") -> bool:
    """Ist das Relais an? Shelly der 2. Generation (RPC), sonst die 1. Generation."""
    url = url or RELAIS_URL
    try:
        r = await client.get(f"{url}/rpc/Switch.GetStatus", params={"id": 0})
    except httpx.ConnectError:
        try:
            return bool((await _curl(f"{url}/rpc/Switch.GetStatus?id=0"))["output"])
        except (httpx.ConnectError, KeyError):
            return bool((await _curl(f"{url}/relay/0"))["ison"])
    if r.status_code == 200 and "output" in r.json():
        return bool(r.json()["output"])
    r = await client.get(f"{url}/relay/0")
    r.raise_for_status()
    return bool(r.json()["ison"])


async def _aktive_session(db) -> Optional[RecordingSession]:
    return (await db.execute(
        select(RecordingSession).where(RecordingSession.status.in_(["recording", "paused"]))
        .order_by(RecordingSession.started_at.desc()))).scalars().first()


async def einschalten() -> None:
    from routers import sessions     # hier, sonst kreisen die Importe
    async with AsyncSessionLocal() as db:
        aktiv = await _aktive_session(db)
        if aktiv is not None:
            stand["letzte_aktion"] = "an — Aufnahme lief schon, nichts gestartet"
            _log.info("Relais an: Aufnahme %s läuft schon — kein Start", aktiv.id)
            return
        erg = await sessions.start_session(
            sessions.StartSessionRequest(service_type=online.NUR_TEAM), db)
    _merken(erg["id"])
    try:
        await sessions.automode_schalten("start")
    except Exception as e:  # noqa: BLE001 — ohne Automodus wird nach dem Stopp erkannt
        _log.warning("Relais: Automodus nicht gestartet: %s", e)
    stand["letzte_aktion"] = f"an — Aufnahme {erg['id']} gestartet"
    _log.info("Relais an: Aufnahme %s gestartet", erg["id"])


async def ausschalten() -> None:
    from routers import sessions
    gemerkt = stand["session_id"] or _gemerkt()
    if gemerkt is None:
        stand["letzte_aktion"] = "aus — keine Relais-Aufnahme"
        return
    async with AsyncSessionLocal() as db:
        aktiv = await _aktive_session(db)
        if aktiv is None or aktiv.id != gemerkt or aktiv.service_type != online.NUR_TEAM:
            # Schon von Hand gestoppt, oder eine andere Aufnahme läuft: nichts anfassen.
            # Hat der Tontechniker die Probe von Hand gestoppt, geht sie trotzdem online.
            _merken(None)
            stand["letzte_aktion"] = "aus — Relais-Aufnahme lief nicht mehr"
            if aktiv is None or aktiv.id != gemerkt:
                alt = await db.get(RecordingSession, gemerkt)
                schon = (await db.execute(select(SegmentExport.id).where(
                    SegmentExport.session_id == gemerkt).limit(1))).first()
                if alt is not None and alt.status == "stopped" and schon is None:
                    await nachbearbeiten(gemerkt)
            return
        await sessions.stop_session(db)
    _merken(None)
    stand["letzte_aktion"] = f"aus — Aufnahme {gemerkt} gestoppt, Export läuft"
    _log.info("Relais aus: Aufnahme %s gestoppt", gemerkt)
    await nachbearbeiten(gemerkt)


def ist_relais_aufnahme(session_id: Optional[int]) -> bool:
    gemerkt = stand["session_id"] or _gemerkt()
    return session_id is not None and gemerkt == session_id


async def uebernehmen(db) -> Optional[int]:
    """Der Tontechniker startet eine Aufnahme, während die Probe des Relais läuft: Probe
    beenden (Nachbearbeitung im Hintergrund), damit seine Aufnahme starten kann. Läuft
    keine Relais-Aufnahme, passiert nichts."""
    from routers import sessions
    aktiv = await _aktive_session(db)
    if aktiv is None or not ist_relais_aufnahme(aktiv.id):
        return None
    probe = aktiv.id
    await sessions.stop_session(db)
    _merken(None)
    stand["letzte_aktion"] = f"Tontechnik hat übernommen — Probe {probe} beendet, Export läuft"
    _log.info("Relais: Tontechnik übernimmt, Probe %s beendet", probe)
    asyncio.create_task(_nachbearbeiten_sicher(probe))
    return probe


async def _nachbearbeiten_sicher(session_id: int) -> None:
    try:
        await nachbearbeiten(session_id)
    except Exception as e:  # noqa: BLE001 — Hintergrund: protokollieren, nicht abstürzen
        stand["fehler"] = f"Export Probe {session_id}: {e}"[:200]
        _log.exception("Relais: Nachbearbeitung fehlgeschlagen")


async def nachbearbeiten(session_id: int) -> list[int]:
    """Alle Tracks ins Archiv und in die App, ohne Station. Hat der Automodus nichts
    erkannt, wird die ganze Aufnahme einmal neu erkannt."""
    from routers import segments
    async with AsyncSessionLocal() as db:
        session = await db.get(RecordingSession, session_id)
        if session is None:
            return []
        teile = await segments._build_segments(session, db)
        if not any(s["exportieren"] for s in teile):
            try:
                await segments.neu_erkennen_session(session, db)
            except Exception as e:  # noqa: BLE001
                _log.warning("Relais: Neu erkennen fehlgeschlagen: %s", e)
            teile = await segments._build_segments(session, db)
    ids = [s["marker_id"] for s in teile if s["exportieren"]]
    if not ids:
        stand["letzte_aktion"] = f"aus — Aufnahme {session_id}: keine Tracks erkannt"
        return []
    await segments.sammel_starten(session_id, segments.SammelAuftrag(ids=ids, station=False, online=True))
    return ids


async def _schalten(an: bool) -> None:
    try:
        await (einschalten() if an else ausschalten())
    except Exception as e:  # noqa: BLE001 — die Schleife muss weiterlaufen
        stand["fehler"] = f"{'Start' if an else 'Stopp'}: {e}"[:200]
        _log.exception("Relais: Schalten fehlgeschlagen")


class Waechter:
    """Merkt sich die letzten Lesungen; ein Schaltzustand gilt erst, wenn er zweimal
    hintereinander gelesen wurde."""

    def __init__(self) -> None:
        self.bestaetigt: Optional[bool] = None
        self.zuletzt: Optional[bool] = None

    async def takt(self, an: Optional[bool]) -> None:
        """Eine Lesung; None = Relais nicht erreichbar."""
        if an is None:
            self.zuletzt = None
            return
        if an == self.zuletzt and an != self.bestaetigt:
            if self.bestaetigt is None:
                # Erster Stand nach dem Start der API: nichts starten. Ist das Relais
                # aber aus und die Relais-Aufnahme läuft noch, war es ein Ausschalten.
                if not an and stand["session_id"] is not None:
                    await _schalten(False)
            else:
                await _schalten(an)
            self.bestaetigt = an
            stand["an"] = an
        self.zuletzt = an


async def schleife() -> None:
    if not RELAIS_URL:
        return
    stand["session_id"] = _gemerkt()
    waechter = Waechter()
    async with httpx.AsyncClient(timeout=3.0) as client:
        while True:
            try:
                an = await lesen(client)
                stand["fehler"] = None
            except (httpx.HTTPError, ValueError, KeyError) as e:   # Relais weg: nächster Takt
                stand["fehler"] = f"Relais nicht erreichbar: {type(e).__name__}"
                an = None
            await waechter.takt(an)
            await asyncio.sleep(TAKT_S)
