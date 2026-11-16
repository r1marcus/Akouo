"""Vermeldungen einer Aufnahme: was die Suche nach dem Stopp gefunden und an die App geschickt hat.

Gesucht wird von selbst (api/vermeldungs_suche.py, angestoßen in routers/sessions.py beim
Stopp). Bestätigt wird nicht mehr hier, sondern in der Gemeinde-App unter „Vermeldungen
prüfen“ — die Segmentliste zeigt nur noch, wie viele Entwürfe hinübergingen, mit Link.
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

import vermeldungs_suche
from database import get_db
from models import RecordingSession, VermeldungStand
from sprache import uebersetze

router = APIRouter(prefix="/api/sessions", tags=["vermeldungen"])


async def _session(session_id: int, db: AsyncSession) -> RecordingSession:
    s = await db.get(RecordingSession, session_id)
    if s is None or not s.wav_path:
        raise HTTPException(status_code=404, detail=uebersetze("Aufnahme nicht gefunden"))
    return s


@router.get("/{session_id}/vermeldungen")
async def stand(session_id: int, db: AsyncSession = Depends(get_db)) -> dict:
    await _session(session_id, db)
    daten = vermeldungs_suche.antwort(await db.get(VermeldungStand, session_id))
    if vermeldungs_suche.laeuft(session_id):
        daten["status"] = "suche"
    return daten


@router.post("/{session_id}/vermeldungen/suchen")
async def suchen(session_id: int, db: AsyncSession = Depends(get_db)) -> dict:
    """Noch einmal suchen — die App legt nichts doppelt an (gleiche Session + gleiches Zitat)."""
    s = await _session(session_id, db)
    if s.status in ("recording", "paused"):
        raise HTTPException(status_code=409, detail=uebersetze("Erst nach dem Stopp"))
    vermeldungs_suche.im_hintergrund(session_id)
    return {**vermeldungs_suche.antwort(await db.get(VermeldungStand, session_id)), "status": "suche"}
