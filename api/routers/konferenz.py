"""Konferenz: Seite und Schnittstellen (Einstellungen, Status, von Hand starten/stoppen)."""
from datetime import datetime

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

import konferenz
from database import get_db
from sprache import uebersetze
from vorlagen import templates

router = APIRouter(tags=["konferenz"])


@router.get("/konferenz", response_class=HTMLResponse, include_in_schema=False)
async def konferenz_seite(request: Request):
    return templates.TemplateResponse("konferenz.html", {"request": request, "standard_url": konferenz.STANDARD_URL})


@router.get("/api/konferenz/einstellungen")
async def einstellungen_lesen(db: AsyncSession = Depends(get_db)) -> dict:
    return await konferenz.lesen(db)


@router.put("/api/konferenz/einstellungen")
async def einstellungen_speichern(eingabe: dict, db: AsyncSession = Depends(get_db)) -> dict:
    try:
        cfg = konferenz.pruefen(eingabe)
    except ValueError as fehler:
        raise HTTPException(status_code=422, detail=uebersetze(str(fehler)))
    await konferenz.speichern(db, cfg)
    # Neue Zeiten gespeichert: ab jetzt gilt der Plan, nicht ein früherer Handgriff.
    # Ein Fenster, das schon begonnen hat und noch läuft, startet damit sofort.
    konferenz.hand = None
    async with httpx.AsyncClient(timeout=10.0) as client:
        await konferenz.abgleichen(client, cfg, datetime.now())    # sofort wirken lassen
    return cfg


@router.get("/api/konferenz/status")
async def status(db: AsyncSession = Depends(get_db)) -> dict:
    cfg = await konferenz.lesen(db)
    jetzt = datetime.now()
    async with httpx.AsyncClient(timeout=5.0) as client:
        audio = await konferenz.audio_status(client)
    return {
        "im_fenster": konferenz.im_fenster(cfg, jetzt) and bool(cfg.get("aktiv")),
        "naechstes": konferenz.naechstes(cfg, jetzt),
        "soll": konferenz.soll_laufen(cfg, jetzt, konferenz.hand),
        "von_hand": konferenz.hand is not None,
        "audio": audio,
    }


async def _hand(an: bool, db: AsyncSession) -> dict:
    cfg = await konferenz.lesen(db)
    if an and not cfg.get("url"):
        raise HTTPException(status_code=409, detail=uebersetze("Erst die Konferenz-Adresse eintragen"))
    jetzt = datetime.now()
    konferenz.hand_setzen(cfg, an, jetzt)
    async with httpx.AsyncClient(timeout=10.0) as client:
        audio = await konferenz.abgleichen(client, cfg, jetzt)
    if audio is None:
        raise HTTPException(status_code=503, detail=uebersetze("Audio-Dienst nicht erreichbar"))
    return audio


@router.post("/api/konferenz/start")
async def starten(db: AsyncSession = Depends(get_db)) -> dict:
    return await _hand(True, db)


@router.post("/api/konferenz/stop")
async def stoppen(db: AsyncSession = Depends(get_db)) -> dict:
    return await _hand(False, db)
