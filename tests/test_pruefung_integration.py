"""Gegenproben nach dem Zusammenführen (Integration 2026-11-16): ergänzte Lücken,
Vermeldungen und ihr Zusammenspiel. Jede Probe sucht einen Weg, auf dem ein ergänzter oder
ein Vermeldungs-Track doch hinausginge — oder auf dem Hand-Tracks sich verschöben."""
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
_API_DIR = os.path.join(os.path.dirname(__file__), "..", "api")
if _API_DIR not in sys.path:
    sys.path.insert(0, _API_DIR)


@pytest_asyncio.fixture
async def db():
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from models import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    fabrik = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with fabrik() as session:
        yield session
    await engine.dispose()


def _audio():
    """httpx.AsyncClient-Ersatz, der jeden Aufruf mitschreibt."""
    client = AsyncMock()
    antwort = MagicMock(status_code=200)
    antwort.json.return_value = {}
    client.post.return_value = antwort
    client.get.return_value = antwort
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


async def _aufnahme(db, tmp_path, laenge_s=3000.0):
    from models import RecordingSession
    start = datetime(2026, 11, 15, 9, 30)
    s = RecordingSession(started_at=start, stopped_at=start + timedelta(seconds=laenge_s),
                         wav_path=str(tmp_path / "aufnahme.wav"), service_type="Sonntagmorgen",
                         status="stopped", nas_folder="Gottesdienste/2026-11-15 Sonntag 1. morgens")
    db.add(s)
    await db.commit()
    await db.refresh(s)
    return s


async def _marker(db, sid, typ, von, bis=None, quelle="hand"):
    from models import Marker
    m = Marker(session_id=sid, marker_type=typ, placed_at_ts=von, ended_at_ts=bis,
               placed_at_wall=datetime(2026, 11, 15, 9, 30), quelle=quelle)
    db.add(m)
    await db.commit()
    await db.refresh(m)
    return m


async def _export(db, sid, mid, **kw):
    from routers.segments import export_segment
    anfrage = MagicMock()
    anfrage.headers = {}
    client = _audio()
    with patch("httpx.AsyncClient", return_value=client):
        try:
            await export_segment(session_id=sid, marker_id=mid, request=anfrage,
                                 station=kw.get("station", True), online=kw.get("online", True), db=db)
            status = 200
        except Exception as fehler:     # noqa: BLE001 — HTTPException erwartet
            status = getattr(fehler, "status_code", 500)
    return status, client


# ─── Kein Weg hinaus ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_online_ersetzen_und_erneut_exportieren_bleiben_gesperrt(db, tmp_path):
    """Auch mit früherem Export und früherer Online-Ablage (Erneut exportieren aus dem Archiv,
    Online-Ersetzen): ergänzte und Vermeldungs-Tracks erreichen den Audio-Dienst nie."""
    from models import OnlineAblage, SegmentExport
    s = await _aufnahme(db, tmp_path)
    await _marker(db, s.id, "Predigt", 100.0, 900.0)
    luecke = await _marker(db, s.id, "Chorlied", 950.0, 1200.0, quelle="luecke_auto")
    verm = await _marker(db, s.id, "Vermeldungen", 1300.0, 1500.0)
    for m in (luecke, verm):
        db.add(SegmentExport(session_id=s.id, marker_id=m.id, marker_type=m.marker_type,
                             start_seconds=m.placed_at_ts, end_seconds=m.ended_at_ts,
                             mp3_path="/x.mp3", mp3_filename="x.mp3", nas_status="uploaded"))
        db.add(OnlineAblage(marker_id=m.id, status="uploaded"))
    await db.commit()
    for m in (luecke, verm):
        status, client = await _export(db, s.id, m.id)
        assert status == 409, m.marker_type
        client.post.assert_not_called()


@pytest.mark.asyncio
async def test_ergaenzte_vermeldungen_auch_nach_bestaetigung_nie_hinaus(db, tmp_path):
    """Die Automatik ergänzt eine Lücke als „Vermeldungen“; jemand bestätigt sie. Dann ist es
    ein Hand-Track — und bleibt trotzdem draußen, weil es Vermeldungen sind."""
    from routers.export_check import export_check
    from routers.segments import _build_segments
    from routers.sessions import MarkerTypeRequest, set_marker_type
    s = await _aufnahme(db, tmp_path)
    await _marker(db, s.id, "Predigt", 100.0, 900.0)
    m = await _marker(db, s.id, "Vermeldungen", 950.0, 1200.0, quelle="luecke_auto")
    await set_marker_type(m.id, MarkerTypeRequest(marker_type="Vermeldungen"), db=db)
    await db.refresh(m)
    assert m.quelle == "hand"
    seg = next(x for x in await _build_segments(s, db) if x["marker_id"] == m.id)
    assert seg["exportieren"] is False
    status, client = await _export(db, s.id, m.id)
    assert status == 409
    client.post.assert_not_called()
    bericht = await export_check(s.id, ids=str(m.id), station=True, online=True, db=db)
    assert bericht["tracks"] == []


@pytest.mark.asyncio
async def test_vermeldungen_bleiben_draussen_auch_wenn_die_art_exportieren_soll(db, tmp_path):
    """Jemand stellt in den Einstellungen „Vermeldungen → exportieren“ an: bleibt draußen."""
    import typen
    s = await _aufnahme(db, tmp_path)
    m = await _marker(db, s.id, "Vermeldungen", 950.0, 1200.0)
    with patch.object(typen, "exportieren", lambda typ: True):
        from routers.segments import _build_segments
        seg = (await _build_segments(s, db))[0]
        assert seg["exportieren"] is False
        status, client = await _export(db, s.id, m.id)
    assert status == 409
    client.post.assert_not_called()


@pytest.mark.asyncio
async def test_vermeldungen_lassen_sich_nicht_umbenennen(db):
    """Umbenannt griffe keine der Sperren mehr — sie hängen am Namen."""
    from fastapi import HTTPException
    from models import MarkerType
    from routers.konfiguration import BeitragEingabe, beitrag_aendern
    art = MarkerType(name="Vermeldungen", sort_order=160, active=True, exportieren=False)
    db.add(art)
    await db.commit()
    with pytest.raises(HTTPException) as fehler:
        await beitrag_aendern(art.id, BeitragEingabe(name="Abkündigungen"), db=db)
    assert fehler.value.status_code == 409
    await db.refresh(art)
    assert art.name == "Vermeldungen"


# ─── Lücken füllen und Vermeldungssuche nach dem Stopp ─────────────────────

def _m(typ, start, ende=None, quelle="hand"):
    return SimpleNamespace(marker_type=typ, placed_at_ts=start, ended_at_ts=ende,
                           start_nudge=0.0, end_nudge=0.0, quelle=quelle)


def _export_typ(typ):
    return typ not in ("Gemeindegesang", "Gebet", "Ansage", "Vermeldungen", "Kinderlied")


def test_ergaenzte_predigt_verschiebt_die_suche_nicht():
    """Die Vermeldungen nach der Predigt hat niemand markiert; das Ergänzen hält sie für eine
    Predigt. Die Suche muss trotzdem hinter der echten Predigt anfangen — sonst fände sie
    die Vermeldungen nie, und das Ergebnis hinge davon ab, wer nach dem Stopp schneller war."""
    import vermeldungs_suche as vs
    hand = [_m("Chorlied", 100, 400), _m("Predigt", 500, 2000)]
    ohne = vs.bereiche(hand, _export_typ)
    mit = vs.bereiche(hand + [_m("Predigt", 2050, 2300, "luecke_auto"),
                              _m("Chorlied", 2400, 2600, "luecke_auto")], _export_typ)
    assert ohne == mit == [{"von": 1970.0, "bis": vs.BIS_ENDE, "grund": "nachlauf"}]


def test_ergaenzte_vermeldungen_erweitern_die_suche():
    import vermeldungs_suche as vs
    b = vs.bereiche([_m("Predigt", 500, 2000), _m("Vermeldungen", 100, 200, "luecke_auto")], _export_typ)
    assert b[0]["von"] == 1970.0
    assert {"von": 70.0, "bis": 230.0, "grund": "marker"} in b


@pytest.mark.asyncio
async def test_luecken_fuellen_laesst_nummern_namen_und_kanten_der_hand_tracks(db, tmp_path):
    """Hand-Tracks mit und ohne Ende, dazwischen Lücken: nach dem Ergänzen dieselben
    Nummern, NAS-Nummern, Kanten und Dateinamen."""
    from ergaenzen import luecken_fuellen
    from routers.segments import _build_segments, _nas_track_name
    s = await _aufnahme(db, tmp_path)
    await _marker(db, s.id, "Chorlied", 200.0, 400.0)
    await _marker(db, s.id, "Gebet", 450.0, 500.0)            # nur dokumentiert
    await _marker(db, s.id, "Predigt", 700.0)                 # ohne Ende, bis zum nächsten
    await _marker(db, s.id, "Chorlied", 1500.0, 1700.0)

    def stand(segs):
        return [(x["marker_id"], x["index"], x["nas_nr"], x["start_seconds"], x["end_seconds"],
                 _nas_track_name(x["nas_nr"], x["marker_type"])) for x in segs if not x["gesperrt"]]
    vorher = stand(await _build_segments(s, db))
    erkannt = [{"start_s": 0.0, "ende_s": 190.0, "typ": "Gemeindegesang"},
               {"start_s": 405.0, "ende_s": 690.0, "typ": "Vermeldungen"},
               {"start_s": 1710.0, "ende_s": 2900.0, "typ": "Predigt"}]
    n = await luecken_fuellen(s.id, db, beitraege=erkannt)
    assert n == 4        # 0–190, 405–450, 500–690, 1710–2900
    assert stand(await _build_segments(s, db)) == vorher
