"""Wer predigt? Während der Aufnahme am Stimmklang erkennen und als Sprecher eintragen.

Läuft mit der API (wie automode_sync). Alle 30 s: Gibt es in der laufenden — oder gerade
beendeten — Aufnahme eine Predigt, die lang genug ist, schickt sie einen Ausschnitt an den
Audio-Dienst (/api/session/sprecher). Ein sicherer Treffer wird sofort der Sprecher des
Tracks; so steht er schon während der Predigt in Akouo, auf der Liedanzeige und später in
der Gemeinde-App.

Ein Name, den jemand von Hand eingetragen hat, bleibt immer stehen.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta
from typing import Optional

import httpx
from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError

from database import AsyncSessionLocal
from models import Marker, RecordingSession, SegmentInsight, SprecherErkennung

_log = logging.getLogger(__name__)

AUDIO_SERVICE_URL = os.environ.get("AUDIO_SERVICE_URL", "http://127.0.0.1:8001")
TAKT_S = 30.0
PREDIGT_TYPEN = {"Predigt"}
# Die ersten Sekunden sind oft Begrüßung, Mikrofon, Gebet von jemand anderem
VORLAUF_S = 45.0
MIN_LAENGE_S = 150.0         # erster Versuch, sobald so viel Predigt da ist
NEU_VERSUCH_S = 240.0        # unsicher: wieder, wenn so viel Neues dazukam
AUSSCHNITT_S = 240.0
MAX_VERSUCHE = 5
# Auch andere Sprechbeiträge bekommen ihren Sprecher (11.12.2026) — sie sind kürzer, also
# kürzerer Ausschnitt ohne Vorlauf. Wer kein Profil hat (Kinder beim Gedicht), bleibt leer:
# die Schwelle lässt keinen unsicheren Namen durch.
KURZ_TYPEN = {"Ansage", "Andacht", "Gedicht", "Kindergeschichte", "Kinderstunde", "Prosa",
              "Vermeldungen", "Zeugnis"}
SPRECH_TYPEN = PREDIGT_TYPEN | KURZ_TYPEN
KURZ = {"vorlauf": 3.0, "min": 40.0, "neu": 90.0, "ausschnitt": 120.0}
NACHLAUF = timedelta(minutes=30)   # nach dem Stopp noch prüfen


def plan(laenge_s: float, eintrag: Optional[SprecherErkennung],
         typ: str = "Predigt") -> Optional[tuple[float, float]]:
    """(Start im Track, Dauer) für den nächsten Versuch — oder None, wenn (noch) keiner fällig ist."""
    if typ in PREDIGT_TYPEN:
        vorlauf, minimum, neu, ausschnitt, rest = VORLAUF_S, MIN_LAENGE_S, NEU_VERSUCH_S, AUSSCHNITT_S, 5.0
    else:
        vorlauf, minimum, neu, ausschnitt, rest = KURZ["vorlauf"], KURZ["min"], KURZ["neu"], KURZ["ausschnitt"], 1.0
    if eintrag is not None and (eintrag.name or eintrag.versuche >= MAX_VERSUCHE):
        return None
    if laenge_s < minimum:
        return None
    if eintrag is not None and eintrag.versuche and laenge_s - eintrag.geprueft_bis_s < neu:
        return None
    ende = laenge_s - rest
    start = max(vorlauf, ende - ausschnitt)
    return start, ende - start


async def _sitzungen(db) -> list[RecordingSession]:
    grenze = datetime.now() - NACHLAUF
    q = await db.execute(select(RecordingSession).where(or_(
        RecordingSession.status.in_(["recording", "paused"]),
        RecordingSession.stopped_at >= grenze)).order_by(RecordingSession.started_at.desc()).limit(3))
    return list(q.scalars())


def _aufnahme_bis_s(s: RecordingSession, status: dict) -> float:
    """Wie weit die Aufnahme reicht (s) — laufend vom Audio-Dienst, sonst aus Start/Stopp."""
    if s.status in ("recording", "paused") and status.get("wav_path") == s.wav_path:
        return float(status.get("elapsed_seconds") or 0.0)
    if s.started_at and s.stopped_at:
        return (s.stopped_at - s.started_at).total_seconds()
    return 0.0


async def eintragen(db, marker: Marker, name: str) -> None:
    """Sicherer Treffer: Sprecher des Tracks — außer jemand hat ihn von Hand gesetzt."""
    ins = (await db.execute(select(SegmentInsight).where(
        SegmentInsight.marker_id == marker.id))).scalar_one_or_none()
    if ins is None:
        ins = SegmentInsight(session_id=marker.session_id, marker_id=marker.id, model="hand")
        db.add(ins)
    if not ins.sprecher_von_hand:
        ins.speaker = name


async def durchgang(client: httpx.AsyncClient) -> int:
    """Ein Durchgang über alle fälligen Sprechbeiträge (Predigten zuerst gedacht). Gibt die Zahl der Versuche zurück."""
    from routers.segments import _build_segments     # hier, sonst kreisen die Importe
    try:
        status = (await client.get(f"{AUDIO_SERVICE_URL}/api/session/status")).json()
    except (httpx.HTTPError, ValueError):
        return 0
    versuche = 0
    async with AsyncSessionLocal() as db:
        for s in await _sitzungen(db):
            if not s.wav_path:
                continue
            bis = _aufnahme_bis_s(s, status)
            segmente = {seg["marker_id"]: seg for seg in await _build_segments(s, db)}
            marker = (await db.execute(select(Marker).where(
                Marker.session_id == s.id, Marker.marker_type.in_(SPRECH_TYPEN)))).scalars().all()
            for m in marker:
                seg = segmente.get(m.id)
                if seg is None or seg["gesperrt"]:
                    continue
                offen = m.ended_at_ts is None and seg is list(segmente.values())[-1] and \
                    s.status in ("recording", "paused")
                ende = bis if offen else min(seg["end_seconds"], bis or seg["end_seconds"])
                laenge = ende - seg["start_seconds"]
                eintrag = (await db.execute(select(SprecherErkennung).where(
                    SprecherErkennung.marker_id == m.id))).scalar_one_or_none()
                naechster = plan(laenge, eintrag, m.marker_type)
                if naechster is None:
                    continue
                start, dauer = naechster
                try:
                    r = await client.post(f"{AUDIO_SERVICE_URL}/api/session/sprecher", timeout=240.0, json={
                        "wav_path": s.wav_path, "start_seconds": seg["start_seconds"] + start,
                        "dauer_seconds": dauer})
                    ergebnis = r.json() if r.status_code == 200 else {"status": "fehler", "fehler": f"HTTP {r.status_code}"}
                except (httpx.HTTPError, ValueError) as fehler:
                    ergebnis = {"status": "fehler", "fehler": type(fehler).__name__}
                if ergebnis.get("status") == "aus":
                    return versuche          # nicht eingerichtet: nichts zu tun
                versuche += 1
                if eintrag is None:
                    eintrag = SprecherErkennung(session_id=s.id, marker_id=m.id, versuche=0, geprueft_bis_s=0.0)
                    db.add(eintrag)
                eintrag.versuche += 1
                eintrag.geprueft_bis_s = laenge
                eintrag.am = datetime.now()
                eintrag.fehler = ergebnis.get("fehler")
                if ergebnis.get("status") == "ok":
                    eintrag.kandidat = ergebnis.get("kandidat")
                    eintrag.aehnlichkeit = ergebnis.get("aehnlichkeit")
                    eintrag.zweit = ergebnis.get("zweit")
                    if ergebnis.get("sicher") and ergebnis.get("name"):
                        eintrag.name = ergebnis["name"]
                        await eintragen(db, m, eintrag.name)
                        _log.info("Prediger erkannt (Marker %s, Ähnlichkeit %.2f)", m.id, eintrag.aehnlichkeit or 0)
                await db.commit()
    return versuche


async def schleife() -> None:
    async with httpx.AsyncClient(timeout=10.0) as client:
        while True:
            await asyncio.sleep(TAKT_S)
            try:
                await durchgang(client)
            except (SQLAlchemyError, httpx.HTTPError, ValueError, KeyError, TypeError) as fehler:
                _log.warning("Prediger-Erkennung: %s", type(fehler).__name__)


async def erkannt_fuer(db, marker_id: int) -> Optional[str]:
    """Der sicher erkannte Prediger eines Markers — oder None."""
    e = (await db.execute(select(SprecherErkennung).where(
        SprecherErkennung.marker_id == marker_id))).scalar_one_or_none()
    return e.name if e is not None else None
