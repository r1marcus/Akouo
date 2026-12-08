import os
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
import httpx

from database import get_db
from models import Setting
from sprache import uebersetze

router = APIRouter(prefix="/api/streaming", tags=["streaming"])

STREAMING_SERVICE_URL = os.environ.get("AUDIO_SERVICE_URL", "http://127.0.0.1:8001")

BASE_DIR = Path(__file__).parent.parent
from vorlagen import templates   # die eine Jinja-Umgebung, siehe api/vorlagen.py

STREAM_TARGET_KEY = "stream_target_url"

# Only these push targets have an equivalent URL a browser can simply play.
# An RTMP/FLV target has none — it yields no listen URL at all.
LISTENABLE_SCHEMES = {"icecast": "http", "http": "http", "https": "https"}


async def _get_stream_target(db: AsyncSession) -> Optional[str]:
    result = await db.execute(select(Setting).where(Setting.key == STREAM_TARGET_KEY))
    setting = result.scalar_one_or_none()
    return setting.value if setting else None


def _listen_url(target: Optional[str]) -> Optional[str]:
    """Playback URL derived from the push target — rebuilt from host/port/path only,
    so credentials can never leak into a response even if the target carries them."""
    if not target:
        return None
    try:
        parts = urlsplit(target.strip())
        scheme = LISTENABLE_SCHEMES.get(parts.scheme.lower())
        if not scheme or not parts.hostname:
            return None
        netloc = f"{parts.hostname}:{parts.port}" if parts.port else parts.hostname
    except ValueError:
        return None
    return urlunsplit((scheme, netloc, parts.path, parts.query, ""))


async def _lies_status() -> dict:
    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            response = await client.get(f"{STREAMING_SERVICE_URL}/api/streaming/status")
            return response.json()
        except (httpx.TransportError, ValueError):
            return {"status": "error", "unreachable": True,
                    "message": uebersetze("Stream-Dienst nicht erreichbar")}


# ─── Gesundheit des Livestreams für die Kopfzeile ──────────────────────────
#
# „Knopf gedrückt" heißt noch nicht „die Gemeinde hört etwas". Drei Belege, jeder für sich:
#   1. Der Audio-Dienst meldet den Encoder als laufend (FFmpeg-Prozess lebt).
#   2. Er hat FFmpeg in den letzten Sekunden tatsächlich Audio übergeben.
#   3. Der Icecast-Server führt unseren Mount in seiner Statusliste.
# Fällt 1 oder 2 aus, ist der Stream sicher kaputt (rot). Fehlt nur 3, kann der Server
# sich auch verspäten oder den Mount verbergen — das ist gelb, nicht rot.

DATEN_STILL_S = 5.0     # so lange ohne Audio an FFmpeg ist kein Ruckler mehr
ANLAUF_S = 15           # so lange darf der Server brauchen, bis er den Mount listet
SERVER_CACHE_S = 10.0   # die Kopfzeile fragt alle paar Sekunden — Icecast nicht so oft

_server_cache: dict = {}


def _mount_gelistet(icestats: dict, mount: str) -> bool:
    """Führt Icecasts status-json.xsl diesen Mount? `source` ist ein Objekt bei einer
    Quelle, eine Liste bei mehreren und fehlt ganz, wenn niemand sendet."""
    quellen = icestats.get("source") or []
    if isinstance(quellen, dict):
        quellen = [quellen]
    for quelle in quellen:
        if not isinstance(quelle, dict):
            continue
        try:
            pfad = urlsplit(str(quelle.get("listenurl") or "")).path
        except ValueError:
            continue
        if pfad and pfad.rstrip("/") == mount.rstrip("/"):
            return True
    return False


async def _server_bestaetigt(listen_url: Optional[str]) -> Optional[str]:
    """'bestaetigt', 'fehlt' oder 'unbekannt' — None, wenn sich das Ziel nicht prüfen lässt
    (RTMP hat keine öffentliche Statusseite)."""
    if not listen_url:
        return None
    teile = urlsplit(listen_url)
    if not teile.path or teile.path == "/":
        return None
    jetzt = time.monotonic()
    zwischen = _server_cache.get(listen_url)
    if zwischen and jetzt - zwischen[0] < SERVER_CACHE_S:
        return zwischen[1]
    status_url = urlunsplit((teile.scheme, teile.netloc, "/status-json.xsl", "", ""))
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            antwort = await client.get(status_url)
        icestats = antwort.json().get("icestats") or {}
        if _mount_gelistet(icestats, teile.path):
            ergebnis = "bestaetigt"
        else:
            # Versteckte oder geschützte Mounts fehlen in der Liste (evch.audio). Dann den
            # Mount selbst fragen: 404 heißt „kein Sender", alles andere (200, 401) „da".
            async with httpx.AsyncClient(timeout=3.0) as client:
                async with client.stream("GET", listen_url) as mount:
                    ergebnis = "fehlt" if mount.status_code == 404 else "bestaetigt"
    except (httpx.HTTPError, ValueError, AttributeError):
        ergebnis = "unbekannt"
    _server_cache[listen_url] = (jetzt, ergebnis)
    return ergebnis


def bewerte_stream(data: dict, server: Optional[str]) -> dict:
    """Zustand für den Punkt in der Kopfzeile: aus, startet, live, warnung oder fehler."""
    status = data.get("status", "idle")
    if status == "streaming":
        elapsed = data.get("elapsed_seconds") or 0
        # Ältere Audio-Dienste liefern den Datenzähler noch nicht — dann zählt nur der Prozess.
        if "seconds_since_data" in data:
            seit = data.get("seconds_since_data")
            still = seit >= DATEN_STILL_S if seit is not None else elapsed >= DATEN_STILL_S
            if still:
                return {"zustand": "fehler", "text": uebersetze("Keine Audiodaten beim Encoder")}
            if seit is None:
                # Noch kein einziges Byte beim Encoder — grün erst mit Daten
                return {"zustand": "startet", "text": uebersetze("Verbindet mit dem Server…")}
        if server in (None, "bestaetigt"):
            return {"zustand": "live", "text": uebersetze("Live"), "sekunden": elapsed}
        if elapsed < ANLAUF_S:
            return {"zustand": "startet", "text": uebersetze("Verbindet mit dem Server…")}
        if server == "fehlt":
            return {"zustand": "warnung", "text": uebersetze("Server meldet den Stream nicht"),
                    "sekunden": elapsed}
        return {"zustand": "warnung", "text": uebersetze("Server nicht erreichbar"),
                "sekunden": elapsed}
    if status == "error":
        if data.get("unreachable"):
            return {"zustand": "fehler", "text": uebersetze("Stream-Dienst nicht erreichbar")}
        return {"zustand": "fehler", "text": uebersetze("Encoder ausgefallen")}
    if not data.get("configured", True):
        return {"zustand": "aus", "text": uebersetze("Nicht konfiguriert")}
    return {"zustand": "aus", "text": uebersetze("Aus")}


def bewerte_telefon(data: dict) -> Optional[dict]:
    """Nur gelesen — die Telefon-Logik selbst steckt im Audio-Dienst."""
    telefon = data.get("telefon") or {}
    if not telefon.get("configured"):
        return None
    ts = telefon.get("status")
    if ts == "verbunden":
        return {"zustand": "live", "text": uebersetze("Verbunden")}
    if ts == "verbindet":
        return {"zustand": "startet", "text": uebersetze("Wählt ein…")}
    if ts == "fehler":
        return {"zustand": "fehler", "text": uebersetze("Fehler")}
    return {"zustand": "aus", "text": uebersetze("Aus")}


def _status_karte(request: Request, data: dict, listen_url: Optional[str]):
    """Stream und Telefon in einer Karte — beide hängen am selben Knopf."""
    return templates.TemplateResponse(
        "partials/streaming_status.html",
        {
            "request": request,
            "status": data.get("status", "idle"),
            "elapsed_seconds": data.get("elapsed_seconds"),
            "error_message": data.get("message"),
            "configured": data.get("configured", True),
            "target": data.get("target"),
            "channels": data.get("channels"),
            "listen_url": listen_url,
            "telefon": data.get("telefon") or {"status": "nicht_eingerichtet", "configured": False},
        },
    )


@router.get("/status")
async def streaming_status(request: Request, db: AsyncSession = Depends(get_db)):
    """Get current streaming state from native streaming service."""
    data = await _lies_status()

    # Same precedence as /start: settings override the audio service's own STREAM_URL.
    listen_url = _listen_url(await _get_stream_target(db) or data.get("target"))

    if request.headers.get("HX-Request"):
        return _status_karte(request, data, listen_url)
    return {**data, "listen_url": listen_url}


@router.get("/health")
async def streaming_health(db: AsyncSession = Depends(get_db)) -> dict:
    """Kurzbefund für die Kopfzeile, auf jeder Seite. Icecast wird nur gefragt, solange
    gesendet wird."""
    data = await _lies_status()
    server = None
    if data.get("status") == "streaming":
        server = await _server_bestaetigt(
            _listen_url(await _get_stream_target(db) or data.get("target")))
    telefon = data.get("telefon") or {}
    return {
        "stream": bewerte_stream(data, server),
        "telefon": bewerte_telefon(data),
        "server": server,
        # Derselbe Maßstab wie der Knopf im Dashboard: „Stoppen", solange einer der Wege läuft.
        "laeuft": data.get("status") == "streaming" or bool(telefon.get("aktiv")),
    }


@router.post("/start")
async def start_streaming(request: Request, db: AsyncSession = Depends(get_db)):
    """Proxy start command; reads stream_target from settings DB."""
    # Kein Ziel in den Einstellungen? Dann nimmt der Audio-Service das aus seiner .env (STREAM_URL).
    stream_target = await _get_stream_target(db)
    payload = {"stream_target": stream_target} if stream_target else {}

    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            response = await client.post(
                f"{STREAMING_SERVICE_URL}/api/streaming/start",
                json=payload,
            )
            if response.status_code != 200:
                detail = response.json().get("detail")
                raise HTTPException(
                    status_code=response.status_code,
                    detail=uebersetze(detail) if isinstance(detail, str) else detail,
                )
            data = response.json()
        except httpx.ConnectError:
            raise HTTPException(status_code=503, detail=uebersetze("Stream-Dienst nicht erreichbar"))

    if request.headers.get("HX-Request"):
        status = await _lies_status()
        return _status_karte(request, status, _listen_url(stream_target or status.get("target")))
    return data


@router.post("/stop")
async def stop_streaming(request: Request):
    """Proxy stop command to streaming service."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            response = await client.post(f"{STREAMING_SERVICE_URL}/api/streaming/stop")
            if response.status_code != 200:
                detail = response.json().get("detail")
                raise HTTPException(
                    status_code=response.status_code,
                    detail=uebersetze(detail) if isinstance(detail, str) else detail,
                )
            data = response.json()
        except httpx.ConnectError:
            raise HTTPException(status_code=503, detail=uebersetze("Stream-Dienst nicht erreichbar"))

    if request.headers.get("HX-Request"):
        status = await _lies_status()
        return _status_karte(request, status, _listen_url(status.get("target")))
    return data
