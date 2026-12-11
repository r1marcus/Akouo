"""Phase 7 segment listing + export router (EXP-01, EXP-02)."""
import json
import os
import re
from datetime import datetime, timedelta
from pathlib import PurePosixPath
from typing import NamedTuple, Optional

import httpx
import pathlib as _pl
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models import (AnzeigeProtokoll, AutoMarker, ChorProgramm, CopyCenterAblage, Marker, MarkerLuecke, MarkerType, OnlineAblage,
                    RecordingSession, SegmentExport, SegmentInsight)
import einstellungen
import ergaenzen
import nas_pfad
import anzeige_titel
import online as online_modul
import session_dokument
import typen
import vermeldungs_suche
from routers.service import _stored_current
from sprache import uebersetze

router = APIRouter(prefix="/api/sessions", tags=["segments"])

AUDIO_SERVICE_URL = os.environ.get("AUDIO_SERVICE_URL", "http://127.0.0.1:8001")

# Resolve templates relative to api/ package, mirroring main.py's BASE_DIR.
_BASE = _pl.Path(__file__).resolve().parent.parent
from vorlagen import templates   # die eine Jinja-Umgebung, siehe api/vorlagen.py


def _safe_filename_part(s: str) -> str:
    """Make a string filesystem-safe (used for service_type + couple_name in MP3 names)."""
    keep = []
    for ch in s:
        if ch.isalnum() or ch in ("-", "_"):
            keep.append(ch)
        elif ch == " ":
            keep.append("_")
    cleaned = "".join(keep).strip("._-")
    return cleaned or "Segment"


async def _anzeige_eintraege(db: AsyncSession, session: RecordingSession) -> list[tuple[datetime, str]]:
    """Das Protokoll des Chorbildschirms während der Aufnahme — samt dem Inhalt, der beim
    Start schon zu sehen war."""
    if session.started_at is None:
        return []
    bis = session.stopped_at or datetime.now()
    vorher = (await db.execute(
        select(AnzeigeProtokoll).where(AnzeigeProtokoll.am < session.started_at)
        .order_by(AnzeigeProtokoll.am.desc(), AnzeigeProtokoll.id.desc()).limit(1))).scalars().all()
    waehrend = (await db.execute(
        select(AnzeigeProtokoll).where(AnzeigeProtokoll.am >= session.started_at,
                                       AnzeigeProtokoll.am <= bis)
        .order_by(AnzeigeProtokoll.am, AnzeigeProtokoll.id))).scalars().all()
    return [(e.am, e.text or "") for e in [*vorher, *waehrend]]


async def _anzeige_punkte(db: AsyncSession, session: RecordingSession) -> tuple[list[tuple[datetime, str]], dict]:
    """Wie _anzeige_eintraege, aber je Eintrag der Programmpunkt („Programm:Index“) — und die
    Mitwirkenden dazu. Daraus kommt der Sprecher eines Beitrags, wenn die Stimme ihn nicht
    sicher erkennt."""
    if session.started_at is None:
        return [], {}
    bis = session.stopped_at or datetime.now()
    vorher = (await db.execute(
        select(AnzeigeProtokoll).where(AnzeigeProtokoll.am < session.started_at)
        .order_by(AnzeigeProtokoll.am.desc(), AnzeigeProtokoll.id.desc()).limit(1))).scalars().all()
    waehrend = (await db.execute(
        select(AnzeigeProtokoll).where(AnzeigeProtokoll.am >= session.started_at,
                                       AnzeigeProtokoll.am <= bis)
        .order_by(AnzeigeProtokoll.am, AnzeigeProtokoll.id))).scalars().all()
    eintraege, wer = [], {}
    programme: dict[int, list] = {}
    for e in [*vorher, *waehrend]:
        schluessel = ""
        if e.programm_id is not None and e.punkt_index is not None:
            schluessel = f"{e.programm_id}:{e.punkt_index}"
            if e.programm_id not in programme:
                p = await db.get(ChorProgramm, e.programm_id)
                try:
                    programme[e.programm_id] = json.loads(p.punkte) if p is not None else []
                except (TypeError, ValueError):
                    programme[e.programm_id] = []
            punkte = programme[e.programm_id]
            if 0 <= e.punkt_index < len(punkte):
                wer[schluessel] = anzeige_titel.punkt_mitwirkende(punkte[e.punkt_index])
        eintraege.append((e.am, schluessel))
    return eintraege, wer


async def _nas_folder(session: RecordingSession, started: datetime,
                      db: AsyncSession) -> str:
    """Ordner innerhalb der NAS-Freigabe, aus der eingestellten Vorlage.

    Die Vorlage kommt aus den Einstellungen; eine Gottesdienstart kann eine eigene
    mitbringen (ServiceType.nas_vorlage). Die Standardwerte reproduzieren die
    gewachsene Ablage genau — siehe api/nas_pfad.py.

    Fällt eine Vorlage aus, wird nicht geraten: dann gilt der Standard aus nas_pfad,
    damit eine kaputte Einstellung keine Aufnahme ohne Ziel lässt.
    """
    werte = nas_pfad.werte_fuer(session, started)

    eigene = typen.nas_vorlage_fuer(session.service_type)
    if eigene:
        vorlage = eigene
    else:
        werte_db = await einstellungen.alle_lesen(db)
        if session.service_type == "Hochzeit":
            vorlage = werte_db.get("nas_vorlage_hochzeit")
        elif session.service_type in ("Sonstiges", online_modul.NUR_TEAM):
            vorlage = werte_db.get("nas_vorlage_sonstiges")
        else:
            vorlage = werte_db.get("nas_vorlage_standard")

    try:
        return nas_pfad.rendern(vorlage, werte)
    except nas_pfad.VorlagenFehler:
        schluessel = ("nas_vorlage_hochzeit" if session.service_type == "Hochzeit"
                      else "nas_vorlage_sonstiges"
                      if session.service_type in ("Sonstiges", online_modul.NUR_TEAM)
                      else "nas_vorlage_standard")
        return nas_pfad.rendern(nas_pfad.STANDARD_VORLAGEN[schluessel], werte)


def _nas_track_name(index: int, marker_type: str) -> str:
    """Track-03 - Kinderchor.mp3 — die Nummer hält die Reihenfolge, der Typ sagt, was es ist.

    Gleich lesbar wie der Typ, nur ohne Zeichen, an denen SMB oder Windows scheitern.
    """
    typ = re.sub(r'[\\/:*?"<>|]', "", marker_type).strip(" .") or "Beitrag"
    return f"Track-{index:02d} - {typ}.mp3"


def mp3_dateiname(session: RecordingSession, seg: dict, marker_type: str) -> str:
    """YYYY-MM-DD_Art[_Paar][_Thema][_TeilN]_NN_Typ.mp3 — der Name im Archiv auf dem Mac.

    Eine Stelle für Export und Export-Check, damit die Vorschau nie etwas anderes
    zeigt als das, was danach auf der Platte liegt."""
    date_part = (session.started_at.strftime("%Y-%m-%d")
                 if session.started_at else datetime.now().strftime("%Y-%m-%d"))
    parts = [date_part, _safe_filename_part(session.service_type)]
    if session.couple_name:
        parts.append(_safe_filename_part(session.couple_name))
    if session.thema:
        parts.append(_safe_filename_part(session.thema))
    if session.wedding_part:
        parts.append(f"Teil{session.wedding_part}")
    parts.append(f"{seg['index']:02d}")
    parts.append(_safe_filename_part(marker_type))
    return "_".join(parts) + ".mp3"


def _album(folder: str) -> str:
    """Albumname aus dem NAS-Ordner: der Bereich und reine Jahresordner fallen weg.

    Gottesdienste/2026-10-18 Sonntag 1. morgens        → 2026-10-18 Sonntag 1. morgens
    Hochzeiten/2026/2026-06-06 Robin & Laura/2. Teil   → 2026-06-06 Robin & Laura – 2. Teil
    """
    teile = [t for t in PurePosixPath(folder).parts[1:] if not re.fullmatch(r"\d{4}", t)]
    return " – ".join(teile) or PurePosixPath(folder).name


def _kommentar(insight: Optional[SegmentInsight]) -> Optional[str]:
    """Zusammenfassung und Bibelstellen — nur, wenn die KI-Auswertung schon gelaufen ist."""
    if insight is None:
        return None
    teile = [insight.summary.strip()] if insight.summary and insight.summary.strip() else []
    try:
        stellen = json.loads(insight.bible_refs or "[]")
    except ValueError:
        stellen = []
    if stellen:
        teile.append(", ".join(str(st) for st in stellen))
    return "\n\n".join(teile) or None


async def _export_vorgaben(db: AsyncSession) -> dict:
    """Vorauswahl der beiden Schalter beim Export — der Tontechniker kann sie je Export ändern."""
    werte = await einstellungen.alle_lesen(db)
    return {"station_standard": bool(werte.get("nas_copycenter")),
            "online_standard": bool(werte.get("export_online")),
            "gottesdienstarten": list(typen.aktuell.gottesdienstarten)}


def wav_laenge_s(wav_path) -> Optional[float]:
    """Länge einer WAV-Datei aus dem Kopf — liest keine Samples."""
    import wave
    try:
        with wave.open(str(wav_path), "rb") as w:
            return w.getnframes() / float(w.getframerate())
    except (OSError, EOFError, wave.Error, TypeError):
        return None


def luecken_und_teile(start: float, ende: float, luecken) -> tuple[list, list]:
    """Lücken auf den Track beschnitten, und was vom Track übrig bleibt.
    Eine noch offene Lücke reicht bis zum Trackende."""
    geschnitten = []
    for luecke in luecken:
        von = max(start, float(luecke.von_s))
        bis = min(ende, float(luecke.bis_s) if luecke.bis_s is not None else ende)
        if bis - von > 0.05:
            geschnitten.append([round(von, 3), round(bis, 3)])
    geschnitten.sort()
    teile, pos = [], start
    for von, bis in geschnitten:
        if von > pos:
            teile.append([round(pos, 3), round(von, 3)])
        pos = max(pos, bis)
    if ende > pos:
        teile.append([round(pos, 3), round(ende, 3)])
    return geschnitten, teile or [[round(start, 3), round(ende, 3)]]


async def _build_segments(session: RecordingSession, db: AsyncSession) -> list[dict]:
    """Compute segment boundaries from markers.

    A marker with ended_at_ts spans exactly that range — everything between two tracks
    (setup, talking) belongs to no segment. Markers without an end fall back to the old
    rule: up to the next marker, or to the end of the session.

    Von der Automatik ergänzte Tracks (quelle = luecke_auto) zählen dabei nicht als
    „nächster Marker" — ein Hand-Track ohne Ende wird durch sie nie kürzer. Sie selbst
    werden umgekehrt von jedem Hand-Track freigehalten und bekommen weder Nummer noch
    Platz im Sammel-Export.
    """
    markers_q = await db.execute(
        select(Marker).where(Marker.session_id == session.id).order_by(Marker.placed_at_ts)
    )
    markers = list(markers_q.scalars().all())
    if not markers:
        return []

    # Session end in WAV-relative seconds: die Länge der Datei selbst. (stopped_at - started_at)
    # zählt Pausen mit, in denen nichts geschrieben wurde — nur noch Rückfall.
    wav_dauer = wav_laenge_s(session.wav_path) if session.stopped_at else None
    if wav_dauer:
        session_end_seconds = max(wav_dauer, markers[-1].placed_at_ts + 1.0)
    elif session.stopped_at and session.started_at:
        session_end_seconds = max(
            (session.stopped_at - session.started_at).total_seconds(),
            markers[-1].placed_at_ts + 1.0,
        )
    else:
        session_end_seconds = markers[-1].placed_at_ts + 60.0

    # Existing exports keyed by marker_id for status display
    exports_q = await db.execute(
        select(SegmentExport).where(SegmentExport.session_id == session.id)
    )
    exports_by_marker: dict[int, SegmentExport] = {
        e.marker_id: e for e in exports_q.scalars().all()
    }

    online_q = await db.execute(
        select(OnlineAblage).where(OnlineAblage.marker_id.in_([m.id for m in markers])))
    online_by_marker = {o.marker_id: o for o in online_q.scalars().all()}

    luecken_q = await db.execute(
        select(MarkerLuecke).where(MarkerLuecke.marker_id.in_([m.id for m in markers]))
        .order_by(MarkerLuecke.von_s))
    luecken_je_marker: dict[int, list[MarkerLuecke]] = {}
    for luecke in luecken_q.scalars().all():
        luecken_je_marker.setdefault(luecke.marker_id, []).append(luecke)

    # Was am Chorbildschirm stand — daraus heißen die Tracks (anzeige_titel.py)
    anzeige = await _anzeige_eintraege(db, session)
    anzeige_bis = session.stopped_at or datetime.now()
    punkte_zeit, punkt_wer = await _anzeige_punkte(db, session)

    segments: list[dict] = []
    nr = 0
    for idx, m in enumerate(markers):
        start = float(m.placed_at_ts) + float(m.start_nudge or 0.0)
        gesperrt = ergaenzen.gesperrt(m)
        # Der nächste Marker, der einen Track ohne Ende begrenzt — ergänzte zählen nicht
        nxt = next((n for n in markers[idx + 1:] if gesperrt or not ergaenzen.gesperrt(n)), None)
        if m.ended_at_ts is not None:
            end = float(m.ended_at_ts)
        elif nxt is not None:
            end = float(nxt.placed_at_ts) + float(nxt.start_nudge or 0.0)
        else:
            end = float(session_end_seconds)
        # apply end_nudge of the current marker as the segment's end-trim
        end = end + float(m.end_nudge or 0.0)
        if end <= start:
            end = start + 0.5  # guarantee non-empty range; export endpoint will still validate

        luecken, teile = luecken_und_teile(start, end, luecken_je_marker.get(m.id, []))
        existing = exports_by_marker.get(m.id)
        # Die Nummer zählt nur, was ein Mensch gesetzt oder bestätigt hat: ein ergänzter
        # Track verschiebt die Dateinamen der Hand-Tracks nicht.
        if not gesperrt:
            nr += 1
        segments.append({
            "marker_id": m.id,
            "marker_type": m.marker_type,
            "index": None if gesperrt else nr,
            "quelle": m.quelle or ergaenzen.QUELLE_HAND,
            # Von der Automatik ergänzt und noch nicht bestätigt: geht nirgendwohin hinaus
            "gesperrt": gesperrt,
            "start_seconds": round(start, 3),
            "end_seconds": round(end, 3),
            "anzeige_titel": anzeige_titel.titel_im_zeitraum(
                anzeige, anzeige_titel.wanduhr(m.placed_at_wall, m.placed_at_ts, start),
                anzeige_titel.wanduhr(m.placed_at_wall, m.placed_at_ts, end), anzeige_bis)
                if anzeige and m.placed_at_wall else None,
            # Wer laut Programm bei diesem Beitrag dran war (nur Beiträge, keine Musik)
            "anzeige_mitwirkende": (punkt_wer.get(anzeige_titel.titel_im_zeitraum(
                punkte_zeit, anzeige_titel.wanduhr(m.placed_at_wall, m.placed_at_ts, start),
                anzeige_titel.wanduhr(m.placed_at_wall, m.placed_at_ts, end), anzeige_bis) or "") or None)
                if punkte_zeit and m.placed_at_wall else None,
            "duration_seconds": round(sum(b - a for a, b in teile), 3),
            "luecken": luecken,         # [[von, bis], …] innerhalb des Tracks, fehlen im Export
            "teile": teile,
            "nudge_manual": bool(m.nudge_manual),
            # Gemeindegesang, Gebet, Ansagen werden markiert, damit der Ablauf
            # vollständig ist — beim Sammel-Export aber übersprungen.
            # Vermeldungen nie — auch nicht, wenn jemand die Beitragsart umstellt;
            # ergänzte, unbestätigte Tracks auch nicht.
            "exportieren": typen.exportieren(m.marker_type) and not gesperrt
                           and not vermeldungs_suche.nie_exportieren(m.marker_type),
            "export": None if existing is None else {
                "id": existing.id,
                "mp3_filename": existing.mp3_filename,
                "nas_status": existing.nas_status,
                "nas_error": existing.nas_error,
                "uploaded_at": existing.uploaded_at.isoformat() if existing.uploaded_at else None,
            },
            "online": None if m.id not in online_by_marker else {
                "status": online_by_marker[m.id].status,
                "fehler": online_by_marker[m.id].fehler,
            },
        })

    # Ergänzte Tracks von allen anderen freihalten — wer einen Hand-Track nachträglich
    # über einen ergänzten zieht, hat recht.
    belegt = [(s["start_seconds"], s["end_seconds"]) for s in segments if not s["gesperrt"]]
    for seg in segments:
        if seg["gesperrt"]:
            von, bis = ergaenzen.beschneiden(seg["start_seconds"], seg["end_seconds"], belegt)
            seg["start_seconds"], seg["end_seconds"] = von, bis
            seg["luecken"], seg["teile"] = [], [[von, bis]]
            seg["duration_seconds"] = round(bis - von, 3)

    # Auf dem NAS zählt das Archiv fortlaufend — Track-01, -02, … ohne Lücken für
    # Gemeindegesang, Gebet und Ansagen, die beim Sammel-Export nicht mitgehen. Wer so
    # einen Beitrag doch einzeln exportiert, bekommt eine Nummer hinter allen regulären,
    # damit er keinem von ihnen den Platz wegnimmt.
    nas_nr = 0
    for nur_regulaere in (True, False):
        for seg in segments:
            if seg["gesperrt"]:
                seg["nas_nr"] = None
            elif seg["exportieren"] is nur_regulaere:
                nas_nr += 1
                seg["nas_nr"] = nas_nr
    return segments


@router.get("/latest-stopped/segments")
async def latest_stopped_segments(request: Request, db: AsyncSession = Depends(get_db)):
    # A running session owns the dashboard — the previous service's review would only confuse.
    active = await db.execute(
        select(RecordingSession).where(RecordingSession.status.in_(["recording", "paused"]))
    )
    if active.scalars().first() is not None:
        return HTMLResponse("")

    q = await db.execute(
        select(RecordingSession)
        .where(RecordingSession.status == "stopped")
        .order_by(RecordingSession.stopped_at.desc())
    )
    sess = q.scalars().first()
    if sess is None:
        # Empty fragment — host stays empty until a session has been stopped
        return HTMLResponse("")

    # Nur die Review zum aktuell gewählten Gottesdienst, und nur für Aufnahmen, die
    # nach dieser Auswahl begonnen haben. Eine neue Auswahl heißt von vorn — sonst
    # steht die Aufnahme des vorigen Gottesdienstes noch in der Exportliste.
    current = await _stored_current(db)
    if current["service_type"] and sess.service_type != current["service_type"]:
        return HTMLResponse("")
    gewaehlt = current.get("gewaehlt_am")
    if gewaehlt and sess.started_at:
        try:
            if sess.started_at < datetime.fromisoformat(gewaehlt):
                return HTMLResponse("")
        except (ValueError, TypeError):
            pass        # unlesbarer Zeitstempel darf die Karte nicht verschlucken
    segments = await _build_segments(sess, db)
    return templates.TemplateResponse(
        "partials/segment_review.html",
        {
            "request": request,
            "session_id": sess.id,
            "service_type": sess.service_type,
            "started_at": sess.started_at.isoformat() if sess.started_at else None,
            "stopped_at": sess.stopped_at.isoformat() if sess.stopped_at else None,
            "segments": segments,
            "ergaenzt_laeuft": ergaenzen.laeuft(sess.id),
            **(await _export_vorgaben(db)),
        },
    )


@router.get("/archiv")
async def archiv(db: AsyncSession = Depends(get_db)):
    """Alle abgeschlossenen Aufnahmen für die Archivansicht.

    Bewusst ohne Pegel und Transkript — die Liste soll schnell sein. Das Nötige für
    eine Entscheidung steht drin: wann, welcher Gottesdienst, wie viele Beiträge, und
    ob schon exportiert wurde.
    """
    q = await db.execute(
        select(RecordingSession)
        .where(RecordingSession.status == "stopped")
        .order_by(RecordingSession.started_at.desc())
    )
    sessions = q.scalars().all()

    marker_q = await db.execute(select(Marker.session_id, Marker.id))
    marker_zahl: dict[int, int] = {}
    for sid, _ in marker_q.all():
        marker_zahl[sid] = marker_zahl.get(sid, 0) + 1

    export_q = await db.execute(select(SegmentExport.session_id, SegmentExport.id))
    export_zahl: dict[int, int] = {}
    for sid, _ in export_q.all():
        export_zahl[sid] = export_zahl.get(sid, 0) + 1

    eintraege = []
    for sess in sessions:
        dauer = None
        if sess.started_at and sess.stopped_at:
            dauer = int((sess.stopped_at - sess.started_at).total_seconds())
        datei = _pl.Path(sess.wav_path) if sess.wav_path else None
        eintraege.append({
            "id": sess.id,
            "gottesdienst": sess.service_type,
            "thema": sess.thema,
            "begonnen": sess.started_at.isoformat() if sess.started_at else None,
            "dauer_s": dauer,
            "beitraege": marker_zahl.get(sess.id, 0),
            "exporte": export_zahl.get(sess.id, 0),
            # Ohne Aufnahmedatei lässt sich nichts nachexportieren — das muss man sehen
            "aufnahme_da": bool(datei and datei.exists()),
        })
    return {"aufnahmen": eintraege}


@router.get("/{session_id}/segments")
async def list_segments(
    session_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    session = await db.get(RecordingSession, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    segments = await _build_segments(session, db)
    payload = {
        "session_id": session.id,
        "service_type": session.service_type,
        "started_at": session.started_at.isoformat() if session.started_at else None,
        "stopped_at": session.stopped_at.isoformat() if session.stopped_at else None,
        "segments": segments,
        "ergaenzt_laeuft": ergaenzen.laeuft(session.id),
    }
    if request.headers.get("HX-Request"):
        payload.update(await _export_vorgaben(db))
        return templates.TemplateResponse(
            "partials/segment_review.html",
            {"request": request, **payload},
        )
    return payload


class RefineResult(NamedTuple):
    """Outcome of a refine run: boundaries moved, plus markers left alone because of handwork."""
    shifted: int
    skipped_manual: int


async def refine_session(session: RecordingSession, db: AsyncSession) -> RefineResult:
    """Snap every segment of a session to the real audio edges.

    Markers the operator nudged by hand are skipped completely — neither reset nor overwritten.
    """
    markers_q = await db.execute(
        select(Marker).where(Marker.session_id == session.id).order_by(Marker.placed_at_ts)
    )
    markers = {m.id: m for m in markers_q.scalars().all()}
    shifted = 0
    skipped_manual = sum(1 for m in markers.values() if m.nudge_manual)
    # start from the raw timestamps, otherwise repeated runs would pile shift upon shift
    for marker in markers.values():
        if marker.nudge_manual:
            continue
        marker.start_nudge = 0.0
        marker.end_nudge = 0.0
    await db.commit()

    segments = await _build_segments(session, db)
    voriges_ende = 0.0
    async with httpx.AsyncClient(timeout=120.0) as client:
        for seg in segments:
            marker = markers.get(seg["marker_id"])
            # Ergänzte Tracks kommen schon aus der Erkennung über die ganze Aufnahme
            if marker is not None and ergaenzen.gesperrt(marker):
                continue
            if marker is None or marker.nudge_manual:
                if marker is not None and marker.ended_at_ts is not None:
                    voriges_ende = max(voriges_ende, seg["end_seconds"])
                continue
            try:
                r = await client.post(
                    f"{AUDIO_SERVICE_URL}/api/session/refine-boundaries",
                    json={
                        "wav_path": session.wav_path,
                        "start_seconds": seg["start_seconds"],
                        "end_seconds": seg["end_seconds"],
                    },
                )
            except httpx.ConnectError:
                raise HTTPException(status_code=503, detail=uebersetze("Audio-Dienst nicht erreichbar"))
            if r.status_code != 200:
                continue
            data = r.json()
            start_delta = float(data.get("start_delta") or 0.0)
            # Nie vor das Ende des vorigen Tracks: seit die Suche weiter zurückgreift (leise
            # Anfänge, 08.11.), zog sie sonst eine Vermeldung in die vorige hinein.
            if start_delta < 0 and seg["start_seconds"] + start_delta < voriges_ende:
                start_delta = min(0.0, voriges_ende - seg["start_seconds"])
            marker.start_nudge = round(start_delta, 3)
            marker.end_nudge = float(data.get("end_delta") or 0.0)
            # Nur ein festes Ende ist eine Grenze; ohne Ende gilt der nächste Anfang selbst
            if marker.ended_at_ts is not None:
                voriges_ende = max(voriges_ende, seg["end_seconds"] + marker.end_nudge)
            if marker.start_nudge or marker.end_nudge:
                shifted += 1
    await db.commit()
    return RefineResult(shifted=shifted, skipped_manual=skipped_manual)


@router.post("/{session_id}/segments/refine")
async def refine_segments(session_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    """Manual trigger for the boundary correction (button in the segment review)."""
    session = await db.get(RecordingSession, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    if not session.wav_path:
        raise HTTPException(status_code=409, detail=uebersetze("Session hat keine Aufnahmedatei"))
    await refine_session(session, db)
    return await list_segments(session_id, request, db)


class NeuErkannt(NamedTuple):
    """Ergebnis von „Neu erkennen": ersetzt, neu gesetzt, aus Rücksicht stehen gelassen."""
    ersetzt: int
    neu: int
    behalten: int


def _von_hand(marker: Marker, seg: dict, auto_typ: Optional[str]) -> bool:
    """Hat ein Mensch diesen Marker gesetzt oder angefasst? Dann bleibt er stehen.

    Schon exportierte zählen mit: ihre MP3 liegt vielleicht schon im Archiv, und ein
    neuer Marker an ihrer Stelle bekäme eine zweite.
    """
    return (auto_typ is None                       # von Hand gesetzt
            or auto_typ != marker.marker_type      # von Hand umbenannt
            or marker.nudge_manual                 # von Hand verschoben
            or seg["export"] is not None)          # schon geschnitten


def _ueberdeckt(beitrag: dict, seg: dict, marker: Marker) -> bool:
    """Liegt ein neu erkannter Beitrag auf einem Marker, der stehen bleibt?

    Ein Marker ohne Ende reicht bis zum nächsten — welcher das nach dem Neuerkennen
    ist, steht aber noch nicht fest. Er zählt deshalb nur mit seinem Anfang: ein
    Beitrag, der ihn enthält, ist derselbe.
    """
    start = seg["start_seconds"]
    ende = seg["end_seconds"] if marker.ended_at_ts is not None else start
    return beitrag["start_s"] <= ende and start <= beitrag["ende_s"]


async def neu_erkennen_session(session: RecordingSession, db: AsyncSession) -> NeuErkannt:
    """Die fertige Aufnahme neu erkennen und die automatischen Marker ersetzen."""
    async with httpx.AsyncClient(timeout=900.0) as client:
        try:
            r = await client.post(f"{AUDIO_SERVICE_URL}/api/session/neu-erkennen",
                                  json={"wav_path": session.wav_path})
        except httpx.ConnectError:
            raise HTTPException(status_code=503, detail=uebersetze("Audio-Dienst nicht erreichbar"))
    if r.status_code != 200:
        raise HTTPException(status_code=502, detail=uebersetze("Neu erkennen ist fehlgeschlagen"))
    beitraege = r.json().get("beitraege", [])

    segments = await _build_segments(session, db)
    markers_q = await db.execute(select(Marker).where(Marker.session_id == session.id))
    markers = {m.id: m for m in markers_q.scalars().all()}
    auto_q = await db.execute(select(AutoMarker).where(AutoMarker.marker_id.in_(list(markers))))
    auto = {a.marker_id: a for a in auto_q.scalars().all()}

    bleiben, weg = [], []
    for seg in segments:
        m = markers[seg["marker_id"]]
        a = auto.get(m.id)
        # Ergänzte, unbestätigte Tracks sind Automatik — sie werden mit ersetzt
        bleibt = not ergaenzen.gesperrt(m) and _von_hand(m, seg, a.typ if a else None)
        (bleiben if bleibt else weg).append((seg, m))

    for _, m in weg:
        insight = (await db.execute(
            select(SegmentInsight).where(SegmentInsight.marker_id == m.id))).scalar_one_or_none()
        if insight is not None:
            await db.delete(insight)
        if m.id in auto:
            await db.delete(auto[m.id])
        await db.delete(m)
    await db.flush()

    neu = 0
    for b in beitraege:
        # Wie live: Gemeindegesang, Gebet und Ansagen bekommen keinen Marker
        if not b.get("exportieren", True) or b.get("ende_s") is None:
            continue
        if any(_ueberdeckt(b, seg, m) for seg, m in bleiben):
            continue            # die Hand hat Vorrang
        typ = b["typ"] if b.get("typ") not in (None, "?") else "Unbenannt"
        marker = Marker(
            session_id=session.id,
            marker_type=typ,
            placed_at_ts=b["start_s"],
            placed_at_wall=session.started_at + timedelta(seconds=b["start_s"]),
            ended_at_ts=b["ende_s"],
            quelle=ergaenzen.QUELLE_AUTOMATIK,
        )
        db.add(marker)
        await db.flush()
        db.add(AutoMarker(marker_id=marker.id, typ=typ))
        neu += 1
    await db.commit()

    # Kanten wie nach jedem Stopp auf den echten Ton ziehen — von Hand Verschobenes
    # lässt refine_session ohnehin in Ruhe.
    await refine_session(session, db)
    await session_dokument.schreiben(session.id, db)
    return NeuErkannt(ersetzt=len(weg), neu=neu, behalten=len(bleiben))


@router.post("/{session_id}/segments/neu-erkennen")
async def neu_erkennen(session_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    """Knopf „Neu erkennen" in der Segmentansicht — nur nach dem Stopp."""
    session = await db.get(RecordingSession, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    if not session.wav_path:
        raise HTTPException(status_code=409, detail=uebersetze("Session hat keine Aufnahmedatei"))
    if session.status in ("recording", "paused"):
        raise HTTPException(status_code=409,
                            detail=uebersetze("Neu erkennen geht erst nach dem Stopp"))
    await neu_erkennen_session(session, db)
    return await list_segments(session_id, request, db)


async def _copycenter_ordner(session: RecordingSession, started: datetime,
                             db: AsyncSession) -> Optional[str]:
    """Der CopyCenter-Ordner dieser Aufnahme — beim ersten Track entschieden, dann fest."""
    gemerkt = await db.get(CopyCenterAblage, session.id)
    if gemerkt is not None:
        return gemerkt.ordner
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.post(f"{AUDIO_SERVICE_URL}/api/session/nas-erster-freier",
                                  json={"kandidaten": nas_pfad.copycenter_kandidaten(started)})
    except httpx.ConnectError:
        return None
    if r.status_code != 200:
        return None                 # lieber kein CopyCenter als ein geratener Ordner
    ordner = r.json().get("folder")
    if not ordner:
        return None
    db.add(CopyCenterAblage(session_id=session.id, ordner=ordner))
    await db.commit()
    return ordner


def _copycenter_komplett_mit(segments: list[dict], marker_id: int) -> bool:
    """Ist der Ordner im CopyCenter vollständig, sobald dieser Track drin liegt?

    Die leere Beschriftung (`Gottesdienst.txt`) ist das Zeichen „fertig“. Am 17. und
    20.11. lag sie schon mit Track-01 im Ordner, der letzte Track kam bis zu sechs
    Minuten später — wer in der Zeit an der Station zog, bekam ihn nicht. Deshalb geht
    sie erst mit dem letzten noch fehlenden Track mit. Gezählt wird, was beim
    Sammel-Export mitgeht; ein Track mit CopyCenter-Fehler zählt als fehlend.
    """
    for s in segments:
        if not s["exportieren"] or s["marker_id"] == marker_id:
            continue
        e = s["export"]
        if e is None or e["nas_status"] != "uploaded" or e["nas_error"]:
            return False
    return True


@router.post("/{session_id}/segments/{marker_id}/export")
async def export_segment(
    session_id: int,
    marker_id: int,
    request: Request,
    station: Optional[bool] = None,
    online: Optional[bool] = None,
    db: AsyncSession = Depends(get_db),
):
    """Ins Archiv (NAS) geht immer alles. `station` (das CopyCenter, die USB-Station auf
    dem NAS) und `online` (die Gemeinde-App) wählt der Tontechniker je Export; ohne
    Angabe gilt die Vorauswahl aus den Einstellungen."""
    session = await db.get(RecordingSession, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    if not session.wav_path:
        raise HTTPException(status_code=409, detail=uebersetze("Session hat keine Aufnahmedatei"))

    marker = await db.get(Marker, marker_id)
    if marker is None or marker.session_id != session_id:
        raise HTTPException(status_code=404, detail=f"Marker {marker_id} not found in session {session_id}")
    # Von der Automatik ergänzt und von niemandem bestätigt: geht weder aufs NAS noch auf
    # die Station noch in die App. Hart hier, nicht nur über die Vorauswahl — und der
    # Audio-Dienst prüft es noch einmal (quelle im Payload).
    if ergaenzen.gesperrt(marker):
        raise HTTPException(status_code=409, detail=uebersetze(
            "Von der Automatik ergänzt — erst den Typ bestätigen, dann exportieren"))
    # Vermeldungen gehen als Entwürfe in die App, nie als Audio hinaus — kein NAS, keine
    # Station, keine Aufnahme in der App. Auch nicht einzeln.
    if vermeldungs_suche.nie_exportieren(marker.marker_type):
        raise HTTPException(status_code=409, detail=uebersetze("Vermeldungen werden nie exportiert"))

    # Recompute boundaries (single source of truth)
    segments = await _build_segments(session, db)
    seg = next((s for s in segments if s["marker_id"] == marker_id), None)
    if seg is None:
        raise HTTPException(status_code=404, detail=uebersetze("Kein Segment zu diesem Marker"))

    mp3_filename = mp3_dateiname(session, seg, marker.marker_type)

    # Remote path follows the archive's own layout — see _nas_folder. The local file keeps
    # its descriptive name; on the NAS it is "Track-NN - Typ.mp3" (see _nas_track_name).
    started = session.started_at or datetime.now()
    if session.nas_folder:
        folder = session.nas_folder          # decided on the first upload, kept ever after
    else:
        folder = await _nas_folder(session, started, db)
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                fr = await client.get(f"{AUDIO_SERVICE_URL}/api/session/nas-folder",
                                      params={"folder": folder})
            if fr.status_code == 200:
                folder = fr.json().get("folder", folder)
        except httpx.ConnectError:
            pass                              # upload will fail and report it on its own
        session.nas_folder = folder
        await db.commit()
    remote_subpath = f"{folder}/{_nas_track_name(seg['nas_nr'], marker.marker_type)}"
    # Defence in depth — never trust constructed path either
    if ".." in PurePosixPath(remote_subpath).parts:
        raise HTTPException(status_code=400, detail="invalid remote_subpath")

    # Replacing is only allowed where we uploaded that very file before. Everything else in
    # the share was put there by hand over the years and must not be clobbered by a re-export.
    prior_q = await db.execute(
        select(SegmentExport)
        .where(SegmentExport.session_id == session_id)
        .where(SegmentExport.marker_id == marker_id)
    )
    prior = prior_q.scalar_one_or_none()
    allow_overwrite = prior is not None and prior.nas_status == "uploaded"

    # Track 3/18: gezählt wird, was beim Sammel-Export mitgeht — so wie auf dem NAS
    gesamt = max(sum(1 for x in segments if x["exportieren"]), seg["nas_nr"])
    werte_db = await einstellungen.alle_lesen(db)
    insight = (await db.execute(
        select(SegmentInsight).where(SegmentInsight.marker_id == marker_id))).scalar_one_or_none()
    # Ohne KI-Auswertung hieße der Track in der App nur "Predigt · Track 01" — also vorher
    # nachholen. Ein Fehler dabei hält den Export nicht auf: lieber ohne Thema als gar nicht.
    if (insight is None or not insight.ki_gelaufen) and werte_db.get("export_ki_auswertung", True):
        from routers.insights import create_insight   # hier, sonst kreisen die Importe
        try:
            await create_insight(session_id, marker_id, db)
        except HTTPException:
            pass
        insight = (await db.execute(
            select(SegmentInsight).where(SegmentInsight.marker_id == marker_id))).scalar_one_or_none()
    # Ohne KI-Auswertung heißt der Track nach dem Chorbildschirm (eintragen wie von Hand,
    # aber nicht als Handangabe — eine spätere Auswertung darf ihn noch verbessern)
    if insight is None and (seg.get("anzeige_titel") or seg.get("anzeige_mitwirkende")):
        insight = SegmentInsight(session_id=session_id, marker_id=marker_id, model="hand",
                                 title=seg.get("anzeige_titel"), speaker=seg.get("anzeige_mitwirkende"))
        db.add(insight)
        await db.commit()
    elif insight is not None and not insight.speaker and not insight.sprecher_von_hand \
            and seg.get("anzeige_mitwirkende"):
        insight.speaker = seg["anzeige_mitwirkende"]     # laut Programm, Stimme war nicht sicher
        await db.commit()
    tags = {
        "title": marker.marker_type,
        "album": _album(folder),
        "track": f"{seg['nas_nr']}/{gesamt}",
        "date": started.strftime("%Y-%m-%d"),
        "genre": "Gottesdienst",
        "language": "deu",
    }
    interpret = (werte_db.get("export_interpret") or "").strip()
    if interpret:
        tags["artist"] = tags["album_artist"] = interpret
    kommentar = _kommentar(insight)
    if kommentar:
        tags["comment"] = kommentar

    payload = {
        "wav_path": session.wav_path,
        "start_seconds": seg["start_seconds"],
        "end_seconds": seg["end_seconds"],
        "luecken": seg["luecken"],
        "mp3_filename": mp3_filename,
        "remote_subpath": remote_subpath,
        "allow_overwrite": allow_overwrite,
        "tags": tags,
        # Für die Ziellautheit: Lieder lauter als Predigten. Ohne Klasse entscheidet der
        # Audio-Dienst am Namen.
        "klang_klasse": (await db.execute(
            select(MarkerType.klang_klasse).where(MarkerType.name == marker.marker_type)
        )).scalar_one_or_none(),
        "marker_type": marker.marker_type,
        # Der Audio-Dienst lehnt luecke_auto selbst noch einmal ab
        "quelle": marker.quelle or ergaenzen.QUELLE_HAND,
    }
    # Gottesdienste gehen zusätzlich ins CopyCenter — Hochzeiten und Sonstiges nicht,
    # dort gibt es für sie keine Ablage.
    station = werte_db.get("nas_copycenter") if station is None else station
    if station and folder.startswith("Gottesdienste/"):
        cc_ordner = await _copycenter_ordner(session, started, db)
        if cc_ordner:
            payload["copycenter_folder"] = cc_ordner
            if _copycenter_komplett_mit(segments, marker_id):
                payload["copycenter_label"] = nas_pfad.copycenter_beschriftung(
                    session.service_type, session.thema)

    online = werte_db.get("export_online") if online is None else online
    online_vorher = await db.get(OnlineAblage, marker_id)
    if online:
        item = online_modul.eintrag(folder, _nas_track_name(seg["nas_nr"], marker.marker_type),
                                    marker.marker_type, seg["nas_nr"], insight,
                                    session.service_type, session.thema,
                                    quelle=marker.quelle or ergaenzen.QUELLE_HAND,
                                    beginn=session.started_at)
        if item is not None:
            payload["online"] = item
            # Ersetzen nur, was von hier schon einmal online gestellt wurde
            payload["online_ersetzen"] = online_vorher is not None and online_vorher.status == "uploaded"

    # 90-min sessions slice quickly; segments are <= session length so 180s is generous.
    async with httpx.AsyncClient(timeout=180.0) as client:
        try:
            r = await client.post(f"{AUDIO_SERVICE_URL}/api/session/segment-export", json=payload)
        except httpx.ConnectError:
            raise HTTPException(status_code=503, detail=uebersetze("Audio-Dienst nicht erreichbar"))
    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail=r.json().get("detail"))
    data = r.json()

    if data.get("online"):
        # Einfügen oder ersetzen in einem Schritt: zwei Exporte desselben Tracks gleichzeitig
        # (Tablet und Rechner) sahen beide "noch keine Zeile" — der zweite scheiterte am Schlüssel.
        ergebnis = data["online"]
        werte = {"marker_id": marker_id, "status": ergebnis.get("status", "failed"),
                 "file_key": ergebnis.get("file_key"), "fehler": ergebnis.get("error"), "am": datetime.now()}
        await db.execute(sqlite_insert(OnlineAblage).values(**werte).on_conflict_do_update(
            index_elements=["marker_id"], set_={k: v for k, v in werte.items() if k != "marker_id"}))

    nas = data.get("nas", {}) or {}
    # Ein Fehler im CopyCenter ändert nichts daran, dass der Track im Archiv liegt —
    # der Status bleibt "uploaded", sonst würde ein erneuter Export das eigene File
    # nicht mehr ersetzen dürfen. Sichtbar wird er über den Fehlertext.
    nas_fehler = nas.get("error")
    copycenter = data.get("copycenter")
    if copycenter and copycenter.get("status") != "uploaded":
        nas_fehler = f"{uebersetze('CopyCenter fehlgeschlagen')}: {copycenter.get('error') or ''}"
    uploaded_at_str = nas.get("uploaded_at")
    uploaded_at_dt: Optional[datetime] = None
    if uploaded_at_str:
        try:
            uploaded_at_dt = datetime.fromisoformat(uploaded_at_str)
        except ValueError:
            uploaded_at_dt = None

    # Idempotency: replace existing export row for this (session, marker)
    existing_q = await db.execute(
        select(SegmentExport)
        .where(SegmentExport.session_id == session_id)
        .where(SegmentExport.marker_id == marker_id)
    )
    existing = existing_q.scalar_one_or_none()
    if existing is not None:
        existing.mp3_path = data["mp3_path"]
        existing.mp3_filename = data["mp3_filename"]
        existing.duration_ms = data["export"].get("duration_ms")
        existing.nas_status = nas.get("status", "skipped")
        existing.nas_error = nas_fehler
        existing.nas_path = nas.get("nas_path")
        existing.uploaded_at = uploaded_at_dt
        existing.start_seconds = seg["start_seconds"]
        existing.end_seconds = seg["end_seconds"]
        row = existing
    else:
        row = SegmentExport(
            session_id=session_id,
            marker_id=marker_id,
            marker_type=marker.marker_type,
            start_seconds=seg["start_seconds"],
            end_seconds=seg["end_seconds"],
            mp3_path=data["mp3_path"],
            mp3_filename=data["mp3_filename"],
            duration_ms=data["export"].get("duration_ms"),
            nas_path=nas.get("nas_path"),
            nas_status=nas.get("status", "skipped"),
            nas_error=nas_fehler,
            uploaded_at=uploaded_at_dt,
        )
        db.add(row)
    await db.commit()
    await db.refresh(row)

    if request.headers.get("HX-Request"):
        # Re-render the segment review partial so the row updates in place
        segments_after = await _build_segments(session, db)
        return templates.TemplateResponse(
            "partials/segment_review.html",
            {
                "request": request,
                "session_id": session.id,
                "service_type": session.service_type,
                "started_at": session.started_at.isoformat() if session.started_at else None,
                "stopped_at": session.stopped_at.isoformat() if session.stopped_at else None,
                "segments": segments_after,
                **(await _export_vorgaben(db)),
            },
        )
    return {
        "id": row.id,
        "mp3_filename": row.mp3_filename,
        "nas_status": row.nas_status,
        "nas_error": row.nas_error,
        "uploaded_at": row.uploaded_at.isoformat() if row.uploaded_at else None,
    }


# ---------------------------------------------------------------------------
# Sammel-Export auf dem Mac
#
# Bis 24.11. lief die Schleife "Track für Track" im Browser des Geräts, das auf
# „Exportieren“ drückte. Lud die Seite neu, schlief das Tablet oder drückte man zweimal,
# fehlte am Ende ein Track (17., 20. und 24.11. jeweils der letzte). Jetzt schickt der
# Browser die ganze Liste einmal her, die API arbeitet sie selbst ab, und jedes Gerät
# sieht den Fortschritt. Der Zustand liegt nur im Speicher: ein API-Neustart mitten im
# Export bricht ihn ab — die Liste zeigt dann, was fehlt.
# ---------------------------------------------------------------------------
import asyncio
from pydantic import BaseModel

from database import AsyncSessionLocal

_sammel: dict[int, dict] = {}      # session_id -> Stand
_sammel_tasks: dict[int, asyncio.Task] = {}


class _OhneHtmx:
    """Stellvertreter für den Request: export_segment fragt nur nach HX-Request."""
    headers: dict = {}


class SammelAuftrag(BaseModel):
    ids: list[int]
    station: Optional[bool] = None
    online: Optional[bool] = None


def _sammel_stand(session_id: int) -> dict:
    return _sammel.get(session_id) or {"laeuft": False, "fertig": 0, "gesamt": 0,
                                       "aktuell": None, "fehler": []}


async def _sammel_abarbeiten(session_id: int, auftrag: SammelAuftrag) -> None:
    stand = _sammel[session_id]
    try:
        for marker_id in auftrag.ids:
            stand["aktuell"] = marker_id
            try:
                async with AsyncSessionLocal() as db:
                    await export_segment(session_id, marker_id, _OhneHtmx(),
                                         station=auftrag.station, online=auftrag.online, db=db)
            except HTTPException as e:
                stand["fehler"].append({"marker_id": marker_id, "detail": str(e.detail)})
            except Exception as e:  # ein kaputter Track hält die übrigen nicht auf
                stand["fehler"].append({"marker_id": marker_id, "detail": repr(e)})
            stand["fertig"] += 1
    finally:
        stand["aktuell"] = None
        stand["laeuft"] = False
        stand["ende"] = datetime.now().isoformat(timespec="seconds")
        _sammel_tasks.pop(session_id, None)


@router.post("/{session_id}/export-sammel")
async def sammel_starten(session_id: int, auftrag: SammelAuftrag):
    """Startet den Sammel-Export. Läuft schon einer, bleibt es bei dem — ein zweiter
    Klick (auch von einem anderen Gerät) startet nichts doppelt."""
    if _sammel_stand(session_id)["laeuft"]:
        return {**_sammel_stand(session_id), "schon_laufend": True}
    if not auftrag.ids:
        raise HTTPException(status_code=400, detail=uebersetze("Keine Tracks gewählt"))
    _sammel[session_id] = {"laeuft": True, "fertig": 0, "gesamt": len(auftrag.ids),
                           "aktuell": None, "fehler": [],
                           "start": datetime.now().isoformat(timespec="seconds")}
    _sammel_tasks[session_id] = asyncio.create_task(_sammel_abarbeiten(session_id, auftrag))
    return _sammel_stand(session_id)


# ---------------------------------------------------------------------------
# Umzug nach Typänderung
#
# Am 04.12. lief die Gebetsstunde als „Sonstiges“ an; die ersten Predigten gingen nach
# „Sonstige Aufnahmen“ — und damit weder auf die Station noch in die App. Den Typ danach
# auf „Gebetsstunde“ zu stellen half nicht: der NAS-Ordner bleibt nach dem ersten Export
# fest. Jetzt zieht die Typänderung die exportierten Tracks mit: neu exportieren (NAS in
# den Gottesdienst-Ordner, Station, App — wie ein normaler Export) und danach die alten
# Kopien vom NAS nehmen, aber nur die, deren neuer Export geklappt hat.
# ---------------------------------------------------------------------------

def sammel_laeuft(session_id: int) -> bool:
    return bool(_sammel_stand(session_id)["laeuft"])


async def _alte_kopien_loeschen(session_id: int, alte: dict[int, str]) -> list[dict]:
    ergebnis = []
    async with AsyncSessionLocal() as db:
        zeilen = (await db.execute(select(SegmentExport).where(
            SegmentExport.session_id == session_id))).scalars().all()
        neu = {z.marker_id: z for z in zeilen}
    async with httpx.AsyncClient(timeout=60.0) as client:
        for marker_id, alt_sub in alte.items():
            z = neu.get(marker_id)
            alt_unc = alt_sub.replace("/", "\\")
            if z is None or z.nas_status != "uploaded" or not z.nas_path or z.nas_path.endswith(alt_unc):
                ergebnis.append({"marker_id": marker_id, "status": "behalten"})
                continue
            try:
                r = await client.post(f"{AUDIO_SERVICE_URL}/api/uploads/nas-loeschen",
                                      json={"remote_subpath": alt_sub})
                ergebnis.append({"marker_id": marker_id, **r.json()})
            except Exception as e:  # noqa: BLE001 — die neue Kopie liegt, die alte bleibt eben
                ergebnis.append({"marker_id": marker_id, "status": "failed", "error": repr(e)})
    return ergebnis


async def _umziehen(session_id: int, ids: list[int], alte: dict[int, str]) -> None:
    await _sammel_abarbeiten(session_id, SammelAuftrag(ids=ids))
    try:
        _sammel[session_id]["umzug"] = await _alte_kopien_loeschen(session_id, alte)
    except Exception as e:  # noqa: BLE001
        _sammel[session_id]["umzug"] = [{"status": "failed", "error": repr(e)}]


def umzug_starten(session_id: int, ids: list[int], alte: dict[int, str]) -> None:
    """Startet den Umzug als Sammel-Export — jedes Gerät sieht den Fortschritt wie sonst."""
    _sammel[session_id] = {"laeuft": True, "fertig": 0, "gesamt": len(ids),
                           "aktuell": None, "fehler": [], "umzug": None,
                           "start": datetime.now().isoformat(timespec="seconds")}
    _sammel_tasks[session_id] = asyncio.create_task(_umziehen(session_id, ids, alte))


@router.get("/{session_id}/export-sammel")
async def sammel_status(session_id: int):
    return _sammel_stand(session_id)
