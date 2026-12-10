"""Netzwerk-Relais: an startet eine Team-Aufnahme, aus stoppt sie und stellt sie online.

Alles nachgebaut — kein echtes Relais, keine echte Aufnahme.
"""
import os
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
_pfad = os.path.join(os.path.dirname(__file__), "..", "api")
if _pfad not in sys.path:
    sys.path.insert(0, _pfad)

# Erst im Test importieren: andere Testdateien richten die Datenbank ein, bevor die
# Router geladen werden — ein Import beim Einsammeln käme ihnen zuvor.
relais = online = segments = sessions = None


@pytest.fixture(autouse=True)
def module():
    global relais, online, segments, sessions
    import online as o
    import relais as r
    from routers import segments as sg, sessions as ss
    relais, online, segments, sessions = r, o, sg, ss


@pytest.fixture(autouse=True)
def frisch(module, tmp_path, monkeypatch):
    monkeypatch.setattr(relais, "ZUSTAND", tmp_path / "relais.json")
    monkeypatch.setitem(relais.stand, "session_id", None)

    @asynccontextmanager
    async def db():
        yield SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(id=7)))
    monkeypatch.setattr(relais, "AsyncSessionLocal", db)


@pytest.fixture
def aktiv(monkeypatch):
    """Welche Aufnahme gerade läuft (None = keine)."""
    lauf = {"session": None}
    monkeypatch.setattr(relais, "_aktive_session", AsyncMock(side_effect=lambda db: lauf["session"]))
    return lauf


async def _lesungen(waechter, *werte):
    for w in werte:
        await waechter.takt(w)


@pytest.mark.asyncio
async def test_einschalten_startet_team_aufnahme_mit_automodus(aktiv):
    w = relais.Waechter()
    with patch.object(sessions, "start_session", AsyncMock(return_value={"id": 7})) as start, \
         patch.object(sessions, "automode_schalten", AsyncMock()) as auto:
        await _lesungen(w, False, False, True)
        start.assert_not_called()             # einmal „an“ reicht nicht
        await w.takt(True)
    assert start.call_args.args[0].service_type == online.NUR_TEAM
    auto.assert_awaited_once_with("start")
    assert relais._gemerkt() == 7


@pytest.mark.asyncio
async def test_laufende_aufnahme_wird_nie_angefasst(aktiv):
    aktiv["session"] = SimpleNamespace(id=3)          # Gottesdienst läuft, von Hand
    w = relais.Waechter()
    with patch.object(sessions, "start_session", AsyncMock()) as start, \
         patch.object(sessions, "stop_session", AsyncMock()) as stop:
        await _lesungen(w, False, False, True, True, False, False)
    start.assert_not_called()
    stop.assert_not_called()


@pytest.mark.asyncio
async def test_ausschalten_stoppt_und_exportiert_ohne_station(aktiv):
    relais._merken(7)
    aktiv["session"] = SimpleNamespace(id=7, service_type=online.NUR_TEAM)
    w = relais.Waechter()
    teile = [{"marker_id": 1, "exportieren": True}, {"marker_id": 2, "exportieren": False},
             {"marker_id": 3, "exportieren": True}]
    with patch.object(sessions, "stop_session", AsyncMock()) as stop, \
         patch.object(segments, "_build_segments", AsyncMock(return_value=teile)), \
         patch.object(segments, "sammel_starten", AsyncMock()) as sammel:
        await _lesungen(w, True, True, False, False)
    stop.assert_awaited_once()
    auftrag = sammel.call_args.args[1]
    assert (auftrag.ids, auftrag.station, auftrag.online) == ([1, 3], False, True)
    assert relais._gemerkt() is None


@pytest.mark.asyncio
async def test_aus_nach_neustart_der_api_stoppt_die_gemerkte_aufnahme(aktiv):
    relais._merken(7)
    aktiv["session"] = SimpleNamespace(id=7, service_type=online.NUR_TEAM)
    with patch.object(sessions, "stop_session", AsyncMock()) as stop, \
         patch.object(relais, "nachbearbeiten", AsyncMock()) as nach:
        await _lesungen(relais.Waechter(), False, False)
    stop.assert_awaited_once()
    nach.assert_awaited_once_with(7)


@pytest.mark.asyncio
async def test_an_nach_neustart_startet_nichts(aktiv):
    with patch.object(sessions, "start_session", AsyncMock()) as start:
        await _lesungen(relais.Waechter(), True, True, True)
    start.assert_not_called()


@pytest.mark.asyncio
async def test_ohne_erkannte_tracks_wird_neu_erkannt(aktiv):
    leer = [{"marker_id": 1, "exportieren": False}]
    danach = [{"marker_id": 4, "exportieren": True}]
    with patch.object(segments, "_build_segments", AsyncMock(side_effect=[leer, danach])), \
         patch.object(segments, "neu_erkennen_session", AsyncMock()) as neu, \
         patch.object(segments, "sammel_starten", AsyncMock()) as sammel:
        assert await relais.nachbearbeiten(7) == [4]
    neu.assert_awaited_once()
    assert sammel.call_args.args[1].ids == [4]


@pytest.mark.asyncio
async def test_aussetzer_im_netz_schaltet_nichts(aktiv):
    w = relais.Waechter()
    with patch.object(sessions, "start_session", AsyncMock(return_value={"id": 7})) as start, \
         patch.object(sessions, "automode_schalten", AsyncMock()):
        await _lesungen(w, False, False, True, None, True)
        start.assert_not_called()
        await w.takt(True)
    start.assert_awaited_once()


@pytest.mark.asyncio
async def test_lesen_gen2_und_gen1():
    def antwort(request):
        if request.url.path == "/rpc/Switch.GetStatus":
            return httpx.Response(200, json={"id": 0, "output": True})
        return httpx.Response(404)
    async with httpx.AsyncClient(transport=httpx.MockTransport(antwort)) as c:
        assert await relais.lesen(c, "http://relais.test") is True

    def gen1(request):
        if request.url.path == "/relay/0":
            return httpx.Response(200, json={"ison": False})
        return httpx.Response(404, json={})
    async with httpx.AsyncClient(transport=httpx.MockTransport(gen1)) as c:
        assert await relais.lesen(c, "http://relais.test") is False


@pytest.mark.asyncio
async def test_ohne_netzfreigabe_liest_curl(monkeypatch):
    def gesperrt(request):
        raise httpx.ConnectError("No route to host")
    monkeypatch.setattr(relais, "_curl", AsyncMock(return_value={"output": True}))
    async with httpx.AsyncClient(transport=httpx.MockTransport(gesperrt)) as c:
        assert await relais.lesen(c, "http://relais.test") is True
    relais._curl.assert_awaited_once_with("http://relais.test/rpc/Switch.GetStatus?id=0")


@pytest.mark.asyncio
async def test_tontechnik_uebernimmt_die_probe(aktiv, monkeypatch):
    """Gottesdienst geht vor: läuft die Relais-Probe, beendet der Start des Tontechnikers sie."""
    relais._merken(7)
    aktiv["session"] = SimpleNamespace(id=7, service_type=online.NUR_TEAM)
    monkeypatch.setattr(relais, "_nachbearbeiten_sicher", AsyncMock())
    with patch.object(sessions, "stop_session", AsyncMock()) as stop:
        assert await relais.uebernehmen(object()) == 7
    stop.assert_awaited_once()
    assert relais._gemerkt() is None
    # Schaltet der Dirigent danach aus, bleibt die Aufnahme des Tontechnikers unberührt
    aktiv["session"] = SimpleNamespace(id=8, service_type="Gottesdienst")
    with patch.object(sessions, "stop_session", AsyncMock()) as stop:
        await _lesungen(relais.Waechter(), True, True, False, False)
    stop.assert_not_called()


@pytest.mark.asyncio
async def test_ohne_probe_uebernimmt_nichts(aktiv):
    aktiv["session"] = SimpleNamespace(id=3, service_type="Gottesdienst")   # von Hand gestartet
    with patch.object(sessions, "stop_session", AsyncMock()) as stop:
        assert await relais.uebernehmen(object()) is None
    stop.assert_not_called()


@pytest.mark.asyncio
async def test_ausschalten_stoppt_keinen_gottesdienst(aktiv):
    """Selbst wenn die gemerkte ID zu einem Gottesdienst gehört: nur Proben stoppt das Relais."""
    relais._merken(7)
    aktiv["session"] = SimpleNamespace(id=7, service_type="Gottesdienst")
    with patch.object(sessions, "stop_session", AsyncMock()) as stop:
        await relais.ausschalten()
    stop.assert_not_called()
