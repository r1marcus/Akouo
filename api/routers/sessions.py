import json
import os
from datetime import datetime, date
from typing import Optional
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete as sa_delete
from pydantic import BaseModel
import httpx

import automode_sync
import einstellungen
import ergaenzen
import ki_live
import session_dokument
import vermeldungs_suche
from database import get_db
from models import (RecordingSession, Marker, ServiceTypeTemplate, ChecklistInstance,
                    MarkerLuecke, SegmentExport, SegmentInsight)
from service_types import ensure_checklist_for_service
import typen
from routers import anzeige
from routers.segments import refine_session
from routers.settings import AUTO_REFINE_KEY, get_flag
from sprache import uebersetze

router = APIRouter(prefix="/api/sessions", tags=["sessions"])

AUDIO_SERVICE_URL = os.environ.get("AUDIO_SERVICE_URL", "http://127.0.0.1:8001")


class StartSessionRequest(BaseModel):
    service_type: str = "Gottesdienst"
    couple_name: Optional[str] = None
    wedding_part: Optional[int] = None
    thema: Optional[str] = None


class MarkerRequest(BaseModel):
    marker_type: str


async def _get_active_session(db: AsyncSession) -> Optional[RecordingSession]:
    result = await db.execute(
        select(RecordingSession)
        .where(RecordingSession.status.in_(["recording", "paused"]))
        .order_by(RecordingSession.started_at.desc())
    )
    return result.scalars().first()


@router.post("/start")
async def start_session(req: StartSessionRequest, db: AsyncSession = Depends(get_db)):
    # Gottesdienst geht vor Probe: eine laufende Relais-Aufnahme macht Platz
    import relais
    await relais.uebernehmen(db)
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            response = await client.post(
                f"{AUDIO_SERVICE_URL}/api/session/start",
                json={"service_type": req.service_type},
            )
            if response.status_code != 200:
                raise HTTPException(status_code=response.status_code, detail=response.json().get("detail"))
            data = response.json()
        except httpx.ConnectError:
            raise HTTPException(status_code=503, detail=uebersetze("Audio-Dienst nicht erreichbar"))

    # Persist session row (with Phase-6 Hochzeitsfeldern)
    session_row = RecordingSession(
        started_at=datetime.now(),
        wav_path=data.get("wav_path", ""),
        service_type=req.service_type,
        status="recording",
        couple_name=req.couple_name,
        wedding_part=req.wedding_part,
        thema=(req.thema or "").strip() or None,
    )
    db.add(session_row)
    await db.commit()
    await db.refresh(session_row)

    # Phase 6: Track-Sequenz und Auto-Checklist aus ServiceTypeTemplate ziehen
    track_sequence: list = []
    svc_tmpl_result = await db.execute(
        select(ServiceTypeTemplate).where(
            ServiceTypeTemplate.service_type == req.service_type
        )
    )
    svc_tmpl = svc_tmpl_result.scalar_one_or_none()
    if svc_tmpl is not None:
        if svc_tmpl.track_sequence:
            try:
                track_sequence = json.loads(svc_tmpl.track_sequence)
            except (ValueError, TypeError):
                track_sequence = []
        # SVC-04: Checkliste aktivieren — nur wenn nicht schon heute aktiv (sonst wären Haken weg)
        await ensure_checklist_for_service(db, req.service_type)

    # Programm des Tages aus der Gemeinde-App holen und der Automatik geben — im
    # Hintergrund, der Start wartet nicht auf das Internet.
    anzeige.im_hintergrund(anzeige.bei_aufnahmestart())

    return {
        "id": session_row.id,
        "track_sequence": track_sequence,
        **data,
    }


async def _mit_vorlauf(db: AsyncSession, session_id: int, offset: float) -> float:
    """Der Marker sitzt den eingestellten Vorlauf vor dem Knopfdruck: man drückt, wenn der
    Beitrag hörbar angefangen hat. Nie vor den Anfang des vorigen Tracks oder sein Ende."""
    vorlauf = float((await einstellungen.alle_lesen(db)).get("track_vorlauf_s") or 0.0)
    if vorlauf <= 0:
        return offset
    voriger = (await db.execute(
        select(Marker).where(Marker.session_id == session_id)
        .order_by(Marker.placed_at_ts.desc()).limit(1))).scalar_one_or_none()
    grenze = 0.0
    if voriger is not None:
        grenze = float(voriger.ended_at_ts) if voriger.ended_at_ts is not None \
            else float(voriger.placed_at_ts) + 0.5
    return max(grenze, offset - vorlauf, 0.0) if grenze <= offset else offset


@router.post("/marker")
async def place_marker(req: MarkerRequest, db: AsyncSession = Depends(get_db)):
    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            response = await client.post(
                f"{AUDIO_SERVICE_URL}/api/session/marker",
                json={"marker_type": req.marker_type},
            )
            if response.status_code != 200:
                raise HTTPException(status_code=response.status_code, detail=response.json().get("detail"))
            data = response.json()
        except httpx.ConnectError:
            raise HTTPException(status_code=503, detail=uebersetze("Audio-Dienst nicht erreichbar"))

    active = await _get_active_session(db)
    if active is not None:
        marker_data = data.get("marker", {})
        asi = data.get("audio_service_index")
        m = Marker(
            session_id=active.id,
            marker_type=req.marker_type,
            placed_at_ts=await _mit_vorlauf(db, active.id, float(marker_data.get("offset_seconds", 0.0))),
            placed_at_wall=datetime.fromisoformat(marker_data.get("wall_time")) if marker_data.get("wall_time") else datetime.now(),
            audio_service_index=int(asi) if asi is not None else None,
        )
        db.add(m)
        await db.commit()
        await db.refresh(m)
        data["marker_id"] = m.id  # surface DB id so the dashboard can reference for nudge
        await session_dokument.schreiben(m.session_id, db)
    return data


@router.post("/marker/end")
async def end_marker(db: AsyncSession = Depends(get_db)):
    """End the running track — stamps ended_at_ts on the newest marker that has no end yet."""
    active = await _get_active_session(db)
    if active is None:
        raise HTTPException(status_code=409, detail=uebersetze("Keine laufende Aufnahme"))
    result = await db.execute(
        select(Marker)
        .where(Marker.session_id == active.id, Marker.ended_at_ts.is_(None))
        .order_by(Marker.placed_at_ts.desc())
    )
    marker = result.scalars().first()
    if marker is None:
        raise HTTPException(status_code=409, detail=uebersetze("Kein offener Track"))

    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            response = await client.get(f"{AUDIO_SERVICE_URL}/api/session/offset")
            if response.status_code != 200:
                raise HTTPException(status_code=response.status_code, detail=response.json().get("detail"))
            offset = float(response.json()["offset_seconds"])
        except httpx.ConnectError:
            raise HTTPException(status_code=503, detail=uebersetze("Audio-Dienst nicht erreichbar"))

    marker.ended_at_ts = max(offset, float(marker.placed_at_ts) + 0.5)
    # Eine noch offene Unterbrechung endet mit dem Track
    for luecke in (await db.execute(select(MarkerLuecke).where(
            MarkerLuecke.marker_id == marker.id, MarkerLuecke.bis_s.is_(None)))).scalars():
        luecke.bis_s = marker.ended_at_ts
    await db.commit()
    await db.refresh(marker)
    await session_dokument.schreiben(marker.session_id, db)
    ki_live.einreihen(marker.session_id, marker.id)
    return {
        "id": marker.id,
        "marker_type": marker.marker_type,
        "placed_at_ts": marker.placed_at_ts,
        "ended_at_ts": marker.ended_at_ts,
    }


class MarkerTypeRequest(BaseModel):
    marker_type: str


@router.delete("/markers/{marker_id}")
async def delete_marker(marker_id: int, db: AsyncSession = Depends(get_db)):
    """Marker entfernen — für Fehlgriffe und für das, was die Automatik daneben setzt.

    Bereits erzeugte MP3s bleiben auf der Platte liegen; hier verschwindet nur der
    Eintrag samt seiner Export- und Auswertungszeilen, damit die Review-Karte nicht
    auf einen Marker zeigt, den es nicht mehr gibt.
    """
    marker = await db.get(Marker, marker_id)
    if marker is None:
        raise HTTPException(status_code=404, detail=f"Marker {marker_id} nicht gefunden")
    await db.execute(sa_delete(SegmentInsight).where(SegmentInsight.marker_id == marker_id))
    await db.execute(sa_delete(SegmentExport).where(SegmentExport.marker_id == marker_id))
    await db.execute(sa_delete(MarkerLuecke).where(MarkerLuecke.marker_id == marker_id))
    session_id = marker.session_id
    await db.delete(marker)
    await db.commit()
    await session_dokument.schreiben(session_id, db)
    return {"geloescht": marker_id}


@router.patch("/markers/{marker_id}/type")
async def set_marker_type(marker_id: int, req: MarkerTypeRequest, db: AsyncSession = Depends(get_db)):
    """Name a track after it was started (big button first, type afterwards)."""
    if req.marker_type not in typen.aktuell.beitragsarten_gueltig:
        raise HTTPException(status_code=422, detail=f"Unbekannter Track-Typ: {req.marker_type}")
    marker = await db.get(Marker, marker_id)
    if marker is None:
        raise HTTPException(status_code=404, detail=f"Marker {marker_id} nicht gefunden")
    marker.marker_type = req.marker_type
    # Ein Mensch hat den Typ eines ergänzten Tracks bestätigt oder geändert — auch mit
    # demselben Typ. Ab jetzt ist es ein Hand-Track und geht normal in den Export.
    if ergaenzen.gesperrt(marker):
        marker.quelle = ergaenzen.QUELLE_HAND
    await db.commit()
    await session_dokument.schreiben(marker.session_id, db)
    return {"id": marker.id, "marker_type": marker.marker_type, "quelle": marker.quelle}


@router.get("/transcript")
async def session_transcript(since: int = 0):
    """Proxy the live transcript from the audio_service (browser only talks to port 8000)."""
    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            response = await client.get(f"{AUDIO_SERVICE_URL}/api/session/transcript", params={"since": since})
            return response.json()
        except (httpx.ConnectError, httpx.ReadTimeout):
            return {"lines": [], "next": since, "enabled": True, "running": False,
                    "error": "Audio-Service nicht erreichbar"}


@router.post("/pause")
async def pause_session(db: AsyncSession = Depends(get_db)):
    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            response = await client.post(f"{AUDIO_SERVICE_URL}/api/session/pause")
            if response.status_code != 200:
                raise HTTPException(status_code=response.status_code, detail=response.json().get("detail"))
            data = response.json()
        except httpx.ConnectError:
            raise HTTPException(status_code=503, detail=uebersetze("Audio-Dienst nicht erreichbar"))
    active = await _get_active_session(db)
    if active is not None:
        active.status = "paused"
        active.paused_at = datetime.now()
        await db.commit()
    return data


@router.post("/resume")
async def resume_session(db: AsyncSession = Depends(get_db)):
    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            response = await client.post(f"{AUDIO_SERVICE_URL}/api/session/resume")
            if response.status_code != 200:
                raise HTTPException(status_code=response.status_code, detail=response.json().get("detail"))
            data = response.json()
        except httpx.ConnectError:
            raise HTTPException(status_code=503, detail=uebersetze("Audio-Dienst nicht erreichbar"))
    active = await _get_active_session(db)
    if active is not None:
        active.status = "recording"
        await db.commit()
    return data


async def _automatik_an() -> bool:
    """Läuft der Automodus? Vor dem Stopp fragen — danach beendet er sich selbst."""
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.get(f"{AUDIO_SERVICE_URL}/api/session/automode")
        return r.status_code == 200 and bool(r.json().get("aktiv"))
    except (httpx.HTTPError, ValueError):
        return False


@router.post("/stop")
async def stop_session(db: AsyncSession = Depends(get_db)):
    automatik_an = await _automatik_an()
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            response = await client.post(f"{AUDIO_SERVICE_URL}/api/session/stop")
            if response.status_code != 200:
                raise HTTPException(status_code=response.status_code, detail=response.json().get("detail"))
            data = response.json()
        except httpx.ConnectError:
            raise HTTPException(status_code=503, detail=uebersetze("Audio-Dienst nicht erreichbar"))
    active = await _get_active_session(db)
    if active is not None:
        active.status = "stopped"
        active.stopped_at = datetime.now()
        # Flush any markers in response not yet in DB
        existing_q = await db.execute(
            select(Marker).where(Marker.session_id == active.id)
        )
        existing_count = len(existing_q.scalars().all())
        response_markers = data.get("markers", [])
        for m in response_markers[existing_count:]:
            db.add(Marker(
                session_id=active.id,
                marker_type=m["type"],
                placed_at_ts=float(m["offset_seconds"]),
                placed_at_wall=datetime.fromisoformat(m["wall_time"]),
            ))
        await db.commit()
        data["session_id"] = active.id
        await session_dokument.schreiben(active.id, db)

        # Schnittkanten automatisch nachziehen, wenn in den Einstellungen gewünscht.
        # Scheitert das (Audio-Service weg, WAV unlesbar), darf es das Stoppen nicht aufhalten.
        if await get_flag(db, AUTO_REFINE_KEY, default=True):
            try:
                refine_result = await refine_session(active, db)
                data["refined_segments"] = refine_result.shifted
                data["manual_segments"] = refine_result.skipped_manual
            except Exception as exc:
                data["refine_error"] = str(exc)

        # Manuell aufgenommen: was niemand markiert hat (Gebet, Gemeindegesang, Ansagen),
        # trägt die Automatik im Hintergrund nach — als ergänzt, nie exportiert.
        if await ergaenzen.soll_fuellen(db, active.id, automatik_an):
            ergaenzen.starten(active.id)
            data["luecken_fuellen"] = True
        # Vermeldungen suchen und als Entwürfe in die App schicken — im Hintergrund, nach
        # den Schnittkanten, damit die Suche schon die korrigierten Grenzen sieht.
        if vermeldungs_suche.AUTOMATISCH:
            vermeldungs_suche.im_hintergrund(active.id)
        # Der App melden, welche Punkte ihres Programms auf dem Chorbildschirm standen.
        anzeige.im_hintergrund(anzeige.nach_aufnahme(active.id))
    return data


@router.get("/status")
async def session_status(db: AsyncSession = Depends(get_db)):
    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            response = await client.get(f"{AUDIO_SERVICE_URL}/api/session/status")
            daten = response.json()
        except httpx.ConnectError:
            raise HTTPException(status_code=503, detail=uebersetze("Audio-Dienst nicht erreichbar"))
    # Die Großansicht eines Tracks braucht die Session-ID der laufenden Aufnahme
    if isinstance(daten, dict) and daten.get("state") in ("recording", "paused"):
        aktiv = await _get_active_session(db)
        daten["session_id"] = aktiv.id if aktiv else None
        # Vom Relais gestartete Probe: der Tontechniker darf eine eigene Aufnahme starten
        import relais
        daten["relais_aufnahme"] = bool(aktiv) and relais.ist_relais_aufnahme(aktiv.id)
    return daten


@router.get("/rueckspiel")
async def rueckspiel_status() -> dict:
    """Ist der Dante-Ausgang eingerichtet? Die Oberfläche zeigt den Schalter nur dann."""
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.get(f"{AUDIO_SERVICE_URL}/api/session/rueckspiel")
        return r.json() if r.status_code == 200 else {"eingerichtet": False}
    except (httpx.HTTPError, ValueError):
        return {"eingerichtet": False}


@router.get("/marker-types")
async def marker_types():
    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            response = await client.get(f"{AUDIO_SERVICE_URL}/api/session/marker-types")
            return response.json()
        except httpx.ConnectError:
            raise HTTPException(status_code=503, detail=uebersetze("Audio-Dienst nicht erreichbar"))


@router.post("/{session_id}/export")
async def export_session(session_id: int, db: AsyncSession = Depends(get_db)):
    """Trigger MP3 export for a stopped session.

    Looks up RecordingSession by id, derives wav_path from the DB row, forwards
    to audio_service POST /api/session/export with a 120s timeout.
    90-min WAV export takes ~10-30s on M4; 120s = 4x headroom (T-05-10).
    wav_path is DB-controlled (written only at session start) — no path traversal (T-05-09).
    """
    session = await db.get(RecordingSession, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    if not session.wav_path:
        raise HTTPException(status_code=404, detail=f"Session {session_id} has no wav_path")
    # 90-min export takes ~10-30s on M4 per RESEARCH; allow 4x headroom.
    async with httpx.AsyncClient(timeout=120.0) as client:
        try:
            response = await client.post(
                f"{AUDIO_SERVICE_URL}/api/session/export",
                json={"wav_path": session.wav_path},
            )
            if response.status_code != 200:
                raise HTTPException(status_code=response.status_code, detail=response.json().get("detail"))
            return response.json()
        except httpx.ConnectError:
            raise HTTPException(status_code=503, detail=uebersetze("Audio-Dienst nicht erreichbar"))


class RueckspielRequest(BaseModel):
    from_s: float
    to_s: float


async def _rueckspiel_weiterreichen(pfad: str, json: Optional[dict] = None) -> dict:
    """An den Audio-Dienst weiterreichen; seine Meldungen sind feste deutsche Sätze und
    werden hier übersetzt, weil sie ungefiltert im Toast landen."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            response = await client.post(f"{AUDIO_SERVICE_URL}{pfad}", json=json)
        except httpx.ConnectError:
            raise HTTPException(status_code=503, detail=uebersetze("Audio-Dienst nicht erreichbar"))
    if response.status_code != 200:
        detail = response.json().get("detail")
        raise HTTPException(status_code=response.status_code,
                            detail=uebersetze(detail) if isinstance(detail, str) else detail)
    return response.json()


@router.post("/{session_id}/rueckspiel")
async def rueckspiel_starten(session_id: int, req: RueckspielRequest,
                            db: AsyncSession = Depends(get_db)) -> dict:
    """Einen Abschnitt der Aufnahme über den Dante-Ausgang abspielen (nur mit
    AUDIO_OUTPUT_CHANNELS). Der Pfad kommt aus der Datenbank, nicht vom Browser."""
    session = await db.get(RecordingSession, session_id)
    if session is None or not session.wav_path:
        raise HTTPException(status_code=404, detail=uebersetze("Aufnahme nicht gefunden"))
    return await _rueckspiel_weiterreichen(
        "/api/session/rueckspiel",
        {"wav_path": session.wav_path, "from_s": req.from_s, "to_s": req.to_s})


@router.post("/rueckspiel/stop")
async def rueckspiel_stoppen() -> dict:
    return await _rueckspiel_weiterreichen("/api/session/rueckspiel/stop")


@router.get("/markers")
async def list_active_markers(db: AsyncSession = Depends(get_db)):
    active = await _get_active_session(db)
    if active is None:
        return []
    result = await db.execute(
        select(Marker).where(Marker.session_id == active.id).order_by(Marker.placed_at_ts)
    )
    markers = result.scalars().all()
    return [
        {
            "id": m.id,
            "marker_type": m.marker_type,
            "placed_at_ts": m.placed_at_ts,
            "start_nudge": m.start_nudge or 0.0,
            "end_nudge": m.end_nudge or 0.0,
            "nudge_manual": bool(m.nudge_manual),
            "ended_at_ts": m.ended_at_ts,
            "audio_service_index": m.audio_service_index,
            "quelle": m.quelle,
        }
        for m in markers
    ]


class MarkerNudgeRequest(BaseModel):
    field: str            # "start" or "end"
    delta_seconds: float  # ±0.1 … ±30


@router.patch("/markers/{marker_id}/nudge")
async def nudge_marker_endpoint(
    marker_id: int,
    req: MarkerNudgeRequest,
    db: AsyncSession = Depends(get_db),
):
    if req.field not in ("start", "end"):
        raise HTTPException(status_code=422, detail=f"field must be 'start' or 'end', got {req.field!r}")
    # Feinschritte aus der Großansicht (0,1 / 0,5 s) und grobe bis 30 s
    if req.delta_seconds == 0 or abs(req.delta_seconds) > 30.0:
        raise HTTPException(status_code=422, detail="delta_seconds must be within ±30 s and not 0")
    marker = await db.get(Marker, marker_id)
    if marker is None:
        raise HTTPException(status_code=404, detail=f"Marker {marker_id} not found")
    if req.field == "start":
        marker.start_nudge = float(marker.start_nudge or 0.0) + req.delta_seconds
    else:
        marker.end_nudge = float(marker.end_nudge or 0.0) + req.delta_seconds
    # Hand beats automation: from now on refine_session leaves this marker alone. Clicking
    # back to zero on both ends undoes that again, so the automation may take over once more.
    marker.nudge_manual = bool(marker.start_nudge or marker.end_nudge)
    await db.commit()
    await db.refresh(marker)
    await session_dokument.schreiben(marker.session_id, db)

    # Best-effort sync to audio_service for in-memory consistency during active session.
    if marker.audio_service_index is not None and req.field == "start":
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                await client.patch(
                    f"{AUDIO_SERVICE_URL}/api/session/markers/{marker.audio_service_index}",
                    json={"field": req.field, "delta_seconds": req.delta_seconds},
                )
        except httpx.ConnectError:
            pass  # DB is authoritative; audio_service will pick up DB on next read

    return {
        "id": marker.id,
        "field": req.field,
        "delta_seconds": req.delta_seconds,
        "start_nudge": marker.start_nudge,
        "end_nudge": marker.end_nudge,
        "nudge_manual": marker.nudge_manual,
    }


@router.get("/automode")
async def automode_status(db: AsyncSession = Depends(get_db)):
    """Stand der Automatik — eingeschaltet oder im Schatten — samt Vorschlag für den
    laufenden Track, solange der noch keinen Typ hat."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(f"{AUDIO_SERVICE_URL}/api/session/automode")
            daten = r.json()
    except (httpx.HTTPError, ValueError):
        return {"aktiv": False, "beitraege": [], "fehler": "Audio-Dienst nicht erreichbar"}
    if isinstance(daten, dict):
        daten["vorschlag"] = await _vorschlag(db, daten.get("beitraege") or [])
    return daten


async def _vorschlag(db: AsyncSession, beitraege: list) -> Optional[dict]:
    """Was die Automatik vom offenen, noch unbenannten Track hält — für den breiten Knopf
    „✓ … übernehmen“. Nichts, wenn sie keine Einschätzung hat; dann nimmt die Oberfläche
    den nächsten Punkt der Gottesdienst-Vorlage."""
    active = await _get_active_session(db)
    if active is None:
        return None
    offen = (await db.execute(
        select(Marker).where(Marker.session_id == active.id, Marker.ended_at_ts.is_(None))
        .order_by(Marker.placed_at_ts.desc()))).scalars().first()
    if offen is None or offen.marker_type != "Unbenannt":
        return None
    typ = ergaenzen.vorschlag(beitraege, float(offen.placed_at_ts) + float(offen.start_nudge or 0.0),
                              set(typen.aktuell.beitragsarten))
    return {"marker_id": offen.id, "typ": typ} if typ else None


@router.post("/automode/{schalter}")
async def automode_schalten(schalter: str):
    """Der Automodus wird ausdrücklich eingeschaltet und läuft nie von selbst an."""
    if schalter not in ("start", "stop"):
        raise HTTPException(status_code=422, detail="start oder stop")
    if schalter == "start":
        automode_sync.zuruecksetzen()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.post(f"{AUDIO_SERVICE_URL}/api/session/automode/{schalter}")
    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail=uebersetze("Audio-Dienst nicht erreichbar"))
    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code,
                            detail=r.json().get("detail", "Automodus fehlgeschlagen"))
    return r.json()


@router.get("/levels")
async def session_levels(
    session_id: Optional[int] = None,
    from_seconds: float = 0.0,
    to_seconds: Optional[float] = None,
    block_ms: int = 250,
    db: AsyncSession = Depends(get_db),
):
    """Level curve for the dashboard — running session by default, a stored one via session_id.

    The browser asks once for the whole recording and afterwards only for the tail since its
    last value, which keeps a live curve at one short read every couple of seconds. The wav
    path never comes from the browser: for a stored session it is looked up here, so the
    audio_service only ever gets a path this process chose.
    """
    # Feine Auflösung (50 ms) nur für einen Ausschnitt — die Großansicht eines Tracks
    params: dict = {"from_seconds": from_seconds, "block_ms": max(50, block_ms)}
    if to_seconds is not None:
        params["to_seconds"] = to_seconds
    if session_id is not None:
        session = await db.get(RecordingSession, session_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
        if not session.wav_path:
            raise HTTPException(status_code=409, detail=uebersetze("Session hat keine Aufnahmedatei"))
        params["wav_path"] = session.wav_path

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(f"{AUDIO_SERVICE_URL}/api/session/levels", params=params)
    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail=uebersetze("Audio-Dienst nicht erreichbar"))
    if r.status_code != 200:
        detail = r.json().get("detail", f"Fehler {r.status_code}") if r.headers.get("content-type", "").startswith("application/json") else f"Fehler {r.status_code}"
        raise HTTPException(status_code=r.status_code, detail=detail)
    return r.json()


@router.get("/monitor.mp3")
async def monitor_proxy():
    """Relay the audio_service monitor stream — it listens on localhost only, tablets don't."""
    async def relay():
        async with httpx.AsyncClient(timeout=None) as client:
            async with client.stream("GET", f"{AUDIO_SERVICE_URL}/api/session/monitor.mp3") as upstream:
                if upstream.status_code != 200:
                    return
                async for chunk in upstream.aiter_raw():
                    yield chunk
    return StreamingResponse(relay(), media_type="audio/mpeg")


@router.get("/kopf-pegel")
async def kopf_pegel_proxy():
    """Gebündelte Pegel für die Kopfzeile (Stream-Bus, Russisch) — siehe Audio-Dienst."""
    async def relay():
        async with httpx.AsyncClient(timeout=None) as client:
            async with client.stream("GET", f"{AUDIO_SERVICE_URL}/api/session/kopf-pegel") as upstream:
                async for chunk in upstream.aiter_raw():
                    yield chunk
    return StreamingResponse(relay(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/audio-level")
async def audio_level_proxy():
    """Proxy SSE stream from audio_service to browser (avoids host.docker.internal in browser)."""
    async def relay():
        async with httpx.AsyncClient(timeout=None) as client:
            async with client.stream("GET", f"{AUDIO_SERVICE_URL}/api/session/audio-level") as upstream:
                async for chunk in upstream.aiter_raw():
                    yield chunk
    return StreamingResponse(relay(), media_type="text/event-stream")
