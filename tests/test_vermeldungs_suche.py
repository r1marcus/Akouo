"""Vermeldungen nach dem Stopp: wo gesucht wird, was die Segmentliste zeigt, und dass sie nie
als Audio hinausgehen. Der Audio-Dienst ist nachgebaut (httpx.MockTransport)."""
import json
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("AUDIO_SERVICE_URL", "http://127.0.0.1:9")
sys.path.insert(0, "api")

import httpx  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402

import vermeldungs_suche as vs  # noqa: E402


def _m(typ, start, ende=None, start_nudge=0.0, end_nudge=0.0):
    return SimpleNamespace(marker_type=typ, placed_at_ts=start, ended_at_ts=ende,
                           start_nudge=start_nudge, end_nudge=end_nudge)


def _alles_ausser_gesang(typ):
    return typ not in ("Gemeindegesang", "Gebet", "Ansage", "Vermeldungen", "Kinderlied")


# ─── Wo gesucht wird ───────────────────────────────────────────────────────

def test_hinter_der_letzten_predigt():
    """Session 37 (08.11. abends): zwei Predigten, danach ein Chorlied, die Vermeldungen ohne Marker."""
    marker = [_m("Chorlied", 500.3, 635.3), _m("Predigt", 1052.0, 2227.7, -7.0, -3.0),
              _m("Predigt", 3159.7, 4263.8, 3.6), _m("Chorlied", 4208.1, 4448.4)]
    b = vs.bereiche(marker, _alles_ausser_gesang)
    assert b == [{"von": 4233.8, "bis": vs.BIS_ENDE, "grund": "nachlauf"}]


def test_vermeldungen_marker_zaehlen_mit_polster():
    """Session 34 (06.11.): der Marker schnitt mitten in den Satz — 30 s Polster davor und danach."""
    marker = [_m("Predigt", 3.5, 816.0, 4.4), _m("Vermeldungen", 1140.0, 1246.5, 6.05, 0.55),
              _m("Predigt", 1858.8, 2584.0, -152.0)]
    b = vs.bereiche(marker, _alles_ausser_gesang)
    assert b[0] == {"von": 2554.0, "bis": vs.BIS_ENDE, "grund": "nachlauf"}
    assert b[1] == {"von": 1116.05, "bis": 1277.05, "grund": "marker"}


def test_ohne_predigt_hinter_dem_letzten_beitrag():
    marker = [_m("Chorlied", 100, 300), _m("Orchester", 400, 600), _m("Gemeindegesang", 650, 700)]
    assert vs.bereiche(marker, _alles_ausser_gesang)[0]["von"] == 570.0


def test_offene_predigt_reicht_bis_zum_naechsten_track():
    marker = [_m("Predigt", 1000), _m("Chorlied", 2500, 2700)]
    assert vs.bereiche(marker, _alles_ausser_gesang)[0]["von"] == 2470.0
    assert vs.bereiche([_m("Predigt", 1000)], _alles_ausser_gesang)[0]["von"] == 970.0


def test_ohne_marker_die_ganze_aufnahme():
    assert vs.bereiche([], _alles_ausser_gesang) == [{"von": 0.0, "bis": vs.BIS_ENDE, "grund": "nachlauf"}]


def test_offener_vermeldungen_track():
    b = vs.bereiche([_m("Vermeldungen", 100)], _alles_ausser_gesang)
    assert b[1] == {"von": 70.0, "bis": 100 + vs.OFFEN_S + vs.POLSTER_S, "grund": "marker"}


def test_quelle_fuer_die_app():
    s = SimpleNamespace(id=37, started_at=datetime(2026, 11, 8, 16, 42, 23), service_type="Sonntagabend",
                        thema=None)
    assert vs.quelle(s) == {"system": "akouo", "session": 37, "datum": "2026-11-08",
                            "beginn": "2026-11-08T16:42:23", "gottesdienst": "Sonntagabend", "thema": "",
                            "tageszeit": "abends"}


# ─── Nie als Audio ─────────────────────────────────────────────────────────

def test_online_eintrag_nie_fuer_vermeldungen():
    import online
    ordner = "Gottesdienste/2026-11-08 Sonntag 1. abends"
    assert online.eintrag(ordner, "Track-09_-_Vermeldungen.mp3", "Vermeldungen", 9) is None
    assert online.eintrag(ordner, "Track-03_-_Predigt.mp3", "Predigt", 3) is not None
    assert "Vermeldungen" not in online.APP_ART


# ─── Datenbank: Stand, Router, Suchlauf ────────────────────────────────────

@pytest_asyncio.fixture
async def welt():
    from database import get_db
    from main import app
    from models import Base, Marker, RecordingSession

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as db:
        s = RecordingSession(started_at=datetime(2026, 11, 8, 16, 42, 23), stopped_at=datetime(2026, 11, 8, 18, 8),
                             wav_path="/tmp/akouo-test/aufnahme.wav", service_type="Sonntagabend",
                             status="stopped")
        db.add(s)
        await db.commit()
        for typ, start, ende in (("Predigt", 3159.7, 4263.8), ("Chorlied", 4208.1, 4448.4),
                                 ("Vermeldungen", 4450.0, 4520.0)):
            db.add(Marker(session_id=s.id, marker_type=typ, placed_at_ts=start, ended_at_ts=ende,
                          placed_at_wall=datetime(2026, 11, 8, 17, 0)))
        await db.commit()

        async def override_get_db():
            yield db
        app.dependency_overrides[get_db] = override_get_db
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield SimpleNamespace(client=c, db=db, session=s, sessionmaker=SessionLocal)
        app.dependency_overrides.clear()
    await engine.dispose()


def _audio_dienst(monkeypatch, antwort):
    gesendet = []

    def handler(request):
        gesendet.append(json.loads(request.content))
        return antwort(request)
    echt = httpx.AsyncClient
    monkeypatch.setattr(vs.httpx, "AsyncClient",
                        lambda **kw: echt(transport=httpx.MockTransport(handler), **kw))
    return gesendet


@pytest.mark.asyncio
async def test_suchlauf_schreibt_den_stand(welt, monkeypatch):
    gesendet = _audio_dienst(monkeypatch, lambda r: httpx.Response(200, json={
        "status": "gesendet", "pruefen_url": "https://app.test/verwaltung/vermeldungen",
        "eintraege": [{"art": "termin", "titel": "Bibelstunde"}, {"art": "gebetsanliegen", "titel": "X"}],
        "app": {"eintraege": [{"status": "neu"}, {"status": "erledigt"}]}, "bloecke": [[4420, 4560]]}))
    r = await vs.suchen(welt.session.id, welt.sessionmaker)
    assert r["status"] == "gesendet" and r["neu"] == 1 and r["schon_bekannt"] == 1
    assert r["arten"] == {"termin": 1, "gebetsanliegen": 1}
    n = gesendet[0]
    assert n["quelle"]["session"] == welt.session.id and n["datum"] == "2026-11-08" and n["senden"] is True
    assert [b["grund"] for b in n["bereiche"]] == ["nachlauf", "marker"]
    assert n["bereiche"][0]["von"] == pytest.approx(4233.8)

    daten = (await welt.client.get(f"/api/sessions/{welt.session.id}/vermeldungen")).json()
    assert daten["status"] == "gesendet" and daten["pruefen_url"].endswith("/verwaltung/vermeldungen")


@pytest.mark.asyncio
async def test_suchlauf_fehler_bleibt_sichtbar(welt, monkeypatch):
    _audio_dienst(monkeypatch, lambda r: httpx.Response(503, json={"detail": "Sprachmodell nicht erreichbar"}))
    r = await vs.suchen(welt.session.id, welt.sessionmaker)
    assert r["status"] == "fehler" and r["fehler"] == "Sprachmodell nicht erreichbar"


@pytest.mark.asyncio
async def test_router(welt, monkeypatch):
    from models import VermeldungStand
    c, sid = welt.client, welt.session.id
    assert (await c.get(f"/api/sessions/{sid}/vermeldungen")).json()["status"] == "offen"

    gestartet = []
    monkeypatch.setattr(vs, "im_hintergrund", lambda i: gestartet.append(i) or True)
    assert (await c.post(f"/api/sessions/{sid}/vermeldungen/suchen")).json()["status"] == "suche"
    assert gestartet == [sid]

    # Hängt eine Suche (Dienst neu gestartet), zeigt die Karte einen Fehler mit "Neu suchen"
    welt.db.add(VermeldungStand(session_id=sid, status="suche", eintraege="[]",
                                am=datetime.now() - timedelta(hours=2)))
    await welt.db.commit()
    assert (await c.get(f"/api/sessions/{sid}/vermeldungen")).json()["status"] == "fehler"

    # Alte Stände (vor November 2026) bleiben lesbar
    stand = await welt.db.get(VermeldungStand, sid)
    stand.status, stand.ergebnis = "hochgeladen", json.dumps([{"status": "eingetragen"}])
    await welt.db.commit()
    assert (await c.get(f"/api/sessions/{sid}/vermeldungen")).json()["status"] == "hochgeladen"

    welt.session.status = "recording"
    await welt.db.commit()
    assert (await c.post(f"/api/sessions/{sid}/vermeldungen/suchen")).status_code == 409
    assert (await c.get("/api/sessions/9999/vermeldungen")).status_code == 404


@pytest.mark.asyncio
async def test_vermeldungen_lassen_sich_nicht_exportieren(welt):
    from sqlalchemy import select

    from models import Marker
    c, sid = welt.client, welt.session.id
    marker = (await welt.db.execute(select(Marker).where(Marker.marker_type == "Vermeldungen"))).scalar_one()
    r = await c.post(f"/api/sessions/{sid}/segments/{marker.id}/export")
    assert r.status_code == 409 and "nie exportiert" in r.json()["detail"]

    from routers.segments import _build_segments
    segs = await _build_segments(welt.session, welt.db)
    assert [s["exportieren"] for s in segs if s["marker_type"] == "Vermeldungen"] == [False]

    # Ausdrücklich gewählt: im Export-Check trotzdem übersprungen
    r = await c.get(f"/api/sessions/{sid}/export-check", params={"ids": str(marker.id), "online": False})
    assert r.json()["tracks"] == [] and r.json()["uebersprungen"][0]["typ"] == "Vermeldungen"


@pytest.mark.asyncio
async def test_stopp_stoesst_die_suche_an(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock, patch

    from models import Base, RecordingSession
    from routers import sessions as sessions_router

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as db:
        db.add(RecordingSession(started_at=datetime.now(), wav_path="/tmp/x.wav", status="recording",
                                service_type="Sonntagmorgen"))
        await db.commit()
        antwort = MagicMock(status_code=200)
        antwort.json.return_value = {"status": "stopped", "wav_path": "/tmp/x.wav", "markers": []}
        client = AsyncMock()
        client.post.return_value = antwort
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        gestartet = []
        monkeypatch.setattr(vs, "AUTOMATISCH", True)
        monkeypatch.setattr(vs, "im_hintergrund", lambda i: gestartet.append(i) or True)
        monkeypatch.setattr(sessions_router, "get_flag", AsyncMock(return_value=False))
        with patch("httpx.AsyncClient", return_value=client):
            r = await sessions_router.stop_session(db=db)
        assert gestartet == [r["session_id"]]
    await engine.dispose()
