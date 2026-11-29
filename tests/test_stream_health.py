"""Livestream-Zustand in der Kopfzeile.

Geprüft wird vor allem die Bewertung: Grün darf nur heißen, dass wirklich gesendet wird —
Encoder lebt, bekommt Audio, und Icecast führt den Mount. Ein gedrückter Knopf allein
ist kein Beleg.
"""
import os
import sys

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
# Discard-Port: die Lifespan schiebt die Erkennungskonfiguration zum Audio-Dienst.
os.environ.setdefault("AUDIO_SERVICE_URL", "http://127.0.0.1:9")
sys.path.insert(0, "api")

from unittest.mock import AsyncMock, MagicMock, patch  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _leerer_server_cache():
    from routers import streaming
    streaming._server_cache.clear()
    yield
    streaming._server_cache.clear()


@pytest_asyncio.fixture
async def db_client():
    """Eigene Engine je Test, wie in test_sprache.py — nie die modulweite."""
    from database import get_db
    from main import app
    from models import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as session:
        async def override_get_db():
            yield session
        app.dependency_overrides[get_db] = override_get_db
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
        app.dependency_overrides.clear()
    await engine.dispose()


# ─── Bewertung ─────────────────────────────────────────────────────────────

def _sendet(**extra) -> dict:
    return {"status": "streaming", "elapsed_seconds": 120, "bytes_sent": 10_000,
            "seconds_since_data": 0.1, "configured": True, **extra}


def test_gruen_nur_mit_daten_und_server():
    from routers.streaming import bewerte_stream
    befund = bewerte_stream(_sendet(), "bestaetigt")
    assert befund["zustand"] == "live"
    assert befund["sekunden"] == 120


def test_encoder_ohne_audio_ist_rot_auch_wenn_der_server_ihn_fuehrt():
    """Der Server hält eine stumme Quelle noch eine Weile — die Gemeinde hört dann Stille."""
    from routers.streaming import bewerte_stream
    assert bewerte_stream(_sendet(seconds_since_data=12.0), "bestaetigt")["zustand"] == "fehler"


def test_nie_daten_bekommen_ist_nach_der_frist_rot():
    from routers.streaming import bewerte_stream
    assert bewerte_stream(_sendet(seconds_since_data=None, elapsed_seconds=8), None)["zustand"] == "fehler"
    assert bewerte_stream(_sendet(seconds_since_data=None, elapsed_seconds=1), "fehlt")["zustand"] == "startet"


def test_server_fuehrt_mount_nicht():
    from routers.streaming import bewerte_stream
    assert bewerte_stream(_sendet(elapsed_seconds=3), "fehlt")["zustand"] == "startet"
    assert bewerte_stream(_sendet(elapsed_seconds=60), "fehlt")["zustand"] == "warnung"
    assert bewerte_stream(_sendet(elapsed_seconds=60), "unbekannt")["zustand"] == "warnung"


def test_rtmp_ohne_statusseite_verlaesst_sich_auf_den_encoder():
    from routers.streaming import bewerte_stream
    assert bewerte_stream(_sendet(), None)["zustand"] == "live"


def test_alter_audio_dienst_ohne_datenzaehler():
    """Bis der Audio-Dienst neu gestartet ist, fehlt der Zähler — dann kein Fehlalarm."""
    from routers.streaming import bewerte_stream
    alt = {"status": "streaming", "elapsed_seconds": 300, "configured": True}
    assert bewerte_stream(alt, "bestaetigt")["zustand"] == "live"


def test_fehler_aus_und_nicht_konfiguriert():
    from routers.streaming import bewerte_stream
    assert bewerte_stream({"status": "error", "message": "FFmpeg exited unexpectedly"}, None)["zustand"] == "fehler"
    weg = bewerte_stream({"status": "error", "unreachable": True}, None)
    assert weg["zustand"] == "fehler" and weg["text"] == "Stream-Dienst nicht erreichbar"
    assert bewerte_stream({"status": "idle", "configured": True}, None)["zustand"] == "aus"
    leer = bewerte_stream({"status": "idle", "configured": False}, None)
    assert leer == {"zustand": "aus", "text": "Nicht konfiguriert"}


def test_telefon_nur_wenn_eingerichtet():
    from routers.streaming import bewerte_telefon
    assert bewerte_telefon({}) is None
    assert bewerte_telefon({"telefon": {"status": "nicht_eingerichtet", "configured": False}}) is None
    for status, zustand in (("verbunden", "live"), ("verbindet", "startet"),
                            ("fehler", "fehler"), ("aus", "aus")):
        assert bewerte_telefon({"telefon": {"status": status, "configured": True}})["zustand"] == zustand


# ─── Icecast ───────────────────────────────────────────────────────────────

def test_mount_in_status_json():
    from routers.streaming import _mount_gelistet
    eine = {"source": {"listenurl": "http://localhost:8000/ecke"}}
    mehrere = {"source": [{"listenurl": "http://localhost:8000/andere"},
                          {"listenurl": "http://localhost:8000/ecke"}]}
    assert _mount_gelistet(eine, "/ecke")
    assert _mount_gelistet(mehrere, "/ecke")
    assert not _mount_gelistet({"source": {"listenurl": "http://localhost:8000/andere"}}, "/ecke")
    assert not _mount_gelistet({"server_id": "Icecast 2.4.4"}, "/ecke")   # niemand sendet


def _icecast_antwort(json_data=None, fehler=None):
    client = AsyncMock()
    if fehler:
        client.get.side_effect = fehler
    else:
        antwort = MagicMock()
        antwort.json.return_value = json_data
        client.get.return_value = antwort
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


@pytest.mark.anyio
async def test_server_wird_gefragt_und_zwischengespeichert():
    from routers.streaming import _server_bestaetigt
    client = _icecast_antwort({"icestats": {"source": {"listenurl": "http://localhost:8000/ecke"}}})
    with patch("httpx.AsyncClient", return_value=client):
        assert await _server_bestaetigt("http://icecast.example:8000/ecke") == "bestaetigt"
        assert await _server_bestaetigt("http://icecast.example:8000/ecke") == "bestaetigt"
    assert client.get.call_count == 1
    assert client.get.call_args.args[0] == "http://icecast.example:8000/status-json.xsl"


def _versteckter_mount(code):
    """Icecast ohne Quellen in der Liste; der Mount selbst antwortet mit `code`."""
    client = _icecast_antwort({"icestats": {"server_id": "Icecast 2.4.4"}})
    mount = MagicMock(status_code=code)
    strom = MagicMock()
    strom.__aenter__ = AsyncMock(return_value=mount)
    strom.__aexit__ = AsyncMock(return_value=False)
    client.stream = MagicMock(return_value=strom)
    return client


@pytest.mark.anyio
async def test_versteckter_mount_wird_direkt_gefragt():
    from routers import streaming
    streaming._server_cache.clear()
    with patch("httpx.AsyncClient", return_value=_versteckter_mount(401)):
        assert await streaming._server_bestaetigt("http://ice.example:8000/a") == "bestaetigt"
    with patch("httpx.AsyncClient", return_value=_versteckter_mount(404)):
        assert await streaming._server_bestaetigt("http://ice.example:8000/b") == "fehlt"


@pytest.mark.anyio
async def test_server_unerreichbar_oder_ohne_ziel():
    from routers.streaming import _server_bestaetigt
    with patch("httpx.AsyncClient", return_value=_icecast_antwort(fehler=httpx.ConnectError("weg"))):
        assert await _server_bestaetigt("http://icecast.example:8000/ecke") == "unbekannt"
    assert await _server_bestaetigt(None) is None


# ─── Endpunkt und Kopfzeile ────────────────────────────────────────────────

@pytest.mark.anyio
async def test_health_endpunkt(db_client, monkeypatch):
    from routers import streaming
    monkeypatch.setattr(streaming, "_lies_status", AsyncMock(return_value={
        **_sendet(), "target": "icecast://icecast.example:8000/ecke",
        "telefon": {"status": "verbunden", "configured": True, "aktiv": True}}))
    gefragt = AsyncMock(return_value="bestaetigt")
    monkeypatch.setattr(streaming, "_server_bestaetigt", gefragt)

    daten = (await db_client.get("/api/streaming/health")).json()
    assert daten["stream"]["zustand"] == "live"
    assert daten["telefon"]["zustand"] == "live"
    assert daten["laeuft"] is True
    # Nur Host, Port und Mount — nie Zugangsdaten
    assert gefragt.call_args.args[0] == "http://icecast.example:8000/ecke"


@pytest.mark.anyio
async def test_health_fragt_icecast_nicht_wenn_aus(db_client, monkeypatch):
    from routers import streaming
    monkeypatch.setattr(streaming, "_lies_status", AsyncMock(return_value={
        "status": "idle", "configured": True,
        "telefon": {"status": "nicht_eingerichtet", "configured": False}}))
    gefragt = AsyncMock()
    monkeypatch.setattr(streaming, "_server_bestaetigt", gefragt)

    daten = (await db_client.get("/api/streaming/health")).json()
    assert daten == {"stream": {"zustand": "aus", "text": "Aus"}, "telefon": None,
                     "server": None, "laeuft": False}
    gefragt.assert_not_called()


def test_kopfzeile_traegt_den_stream_auf_jeder_seite():
    from main import app
    client = TestClient(app)   # bewusst ohne "with", siehe test_sprache._client
    for pfad in ("/", "/checkliste", "/archiv", "/settings"):
        antwort = client.get(pfad)
        assert antwort.status_code == 200, pfad
        assert "$store.stream.schalte()" in antwort.text, pfad


def test_dashboard_hat_keinen_zweiten_stream_knopf():
    """Ein Knopf, eine Stelle — sonst streiten zwei Bedienelemente um denselben Zustand."""
    from main import app
    text = TestClient(app).get("/").text
    assert 'hx-post="/api/streaming/start"' not in text
    assert 'hx-post="/api/streaming/stop"' not in text


def test_pruefer_ohne_erste_daten_nicht_gruen():
    """Gegenprobe: in den ersten Sekunden ohne ein Byte beim Encoder ist der Punkt noch
    nicht grün — auch bei RTMP, wo kein Server bestätigt."""
    from routers.streaming import bewerte_stream
    for server in (None, "bestaetigt"):
        z = bewerte_stream({"status": "streaming", "elapsed_seconds": 2, "seconds_since_data": None}, server)
        assert z["zustand"] == "startet"
