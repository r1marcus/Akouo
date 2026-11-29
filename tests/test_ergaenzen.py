"""Was die Automatik im Schatten beiträgt: Vorschlag beim Track-Start und ergänzte Lücken.

Die harten Regeln für `luecke_auto` stehen in api/ergaenzen.py — hier wird jede einzeln
belegt: Hand-Tracks bleiben, wie sie sind; ergänzte gehen nie hinaus; erst ein Mensch, der
den Typ bestätigt, macht sie exportierbar.
"""
import json
import os
import sys
from datetime import datetime, timedelta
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


def _antwort(json_data: dict, status_code: int = 200):
    r = MagicMock()
    r.status_code = status_code
    r.json.return_value = json_data
    return r


def _audio(json_data: dict, status_code: int = 200):
    """httpx.AsyncClient-Ersatz: jede Anfrage bekommt dieselbe Antwort."""
    client = AsyncMock()
    client.post.return_value = _antwort(json_data, status_code)
    client.get.return_value = _antwort(json_data, status_code)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


async def _aufnahme(db, tmp_path, status="stopped", laenge_s=1200.0):
    from models import RecordingSession
    start = datetime(2026, 11, 15, 9, 30)
    s = RecordingSession(started_at=start, stopped_at=start + timedelta(seconds=laenge_s),
                         wav_path=str(tmp_path / "aufnahme.wav"), service_type="Sonntagmorgen",
                         status=status)
    db.add(s)
    await db.commit()
    await db.refresh(s)
    return s


async def _marker(db, sid, typ, von, bis=None, quelle="hand", **mehr):
    from models import Marker
    m = Marker(session_id=sid, marker_type=typ, placed_at_ts=von, ended_at_ts=bis,
               placed_at_wall=datetime(2026, 11, 15, 9, 30), quelle=quelle, **mehr)
    db.add(m)
    await db.commit()
    await db.refresh(m)
    return m


async def _alle(db, sid):
    from sqlalchemy import select
    from models import Marker
    q = await db.execute(select(Marker).where(Marker.session_id == sid).order_by(Marker.placed_at_ts))
    return list(q.scalars())


# ─── Reine Rechnung ─────────────────────────────────────────────────────────

def test_freie_stuecke_lassen_hand_tracks_aus():
    from ergaenzen import freie_stuecke
    belegt = [(100.0, 300.0), (400.0, 600.0)]
    # Ein erkannter Beitrag über beide Hand-Tracks hinweg: nur die Lücke dazwischen bleibt
    assert freie_stuecke(50.0, 700.0, belegt) == [(50.0, 100.0), (300.0, 400.0), (600.0, 700.0)]
    # Ganz unter einem Hand-Track: nichts
    assert freie_stuecke(120.0, 280.0, belegt) == []
    # Reste unter der Mindestlänge sind Umbau, kein Beitrag
    assert freie_stuecke(295.0, 405.0, [(100.0, 300.0), (309.0, 400.0)]) == []


def test_beschneiden_haelt_ergaenzten_track_von_der_hand_fern():
    from ergaenzen import beschneiden
    assert beschneiden(100.0, 200.0, [(150.0, 400.0)]) == (100.0, 150.0)
    assert beschneiden(100.0, 200.0, [(50.0, 300.0)]) == (100.0, 100.0)    # ganz bedeckt


def test_vorschlag_meint_den_laufenden_track():
    from ergaenzen import vorschlag
    beitraege = [
        {"start_s": 10.0, "ende_s": 290.0, "typ": "Chorlied"},     # der vorige Track
        {"start_s": 300.0, "ende_s": None, "typ": "Predigt"},       # beginnt kurz vor dem Knopf
    ]
    assert vorschlag(beitraege, 310.0) == "Predigt"
    # Noch nichts Neues erkannt (die Automatik braucht 45 s Ton) — der vorige gilt nicht
    assert vorschlag(beitraege[:1], 310.0) is None
    # Ein offener Beitrag, der lange vorher begann, ist der vorige und nicht dieser
    assert vorschlag([{"start_s": 10.0, "ende_s": None, "typ": "Chorlied"}], 310.0) is None
    # Ohne Typ kein Vorschlag, und nur gültige Arten
    assert vorschlag([{"start_s": 305.0, "ende_s": None, "typ": "?"}], 310.0) is None
    assert vorschlag(beitraege, 310.0, gueltig={"Chorlied"}) is None


# ─── Lücken füllen ──────────────────────────────────────────────────────────

ERKANNT = [
    {"start_s": 0.0, "ende_s": 95.0, "typ": "Gebet", "exportieren": False},
    {"start_s": 98.0, "ende_s": 400.0, "typ": "Chorlied", "exportieren": True},   # auf der Hand
    {"start_s": 410.0, "ende_s": 600.0, "typ": "Gemeindegesang", "exportieren": False},
    {"start_s": 700.0, "ende_s": 900.0, "typ": "Ansage", "exportieren": False},   # unter dem offenen
]


@pytest.mark.asyncio
async def test_luecken_fuellen_respektiert_hand_tracks(db, tmp_path):
    """Ergänzt wird nur dort, wo kein Hand-Track liegt. Kein Hand-Track wird verschoben,
    umbenannt oder verkürzt — auch der offene am Schluss nicht, der bis zum Ende reicht."""
    from ergaenzen import luecken_fuellen
    from routers.segments import _build_segments

    s = await _aufnahme(db, tmp_path)
    await _marker(db, s.id, "Chorlied", 100.0, 380.0, start_nudge=-1.5, end_nudge=2.0, nudge_manual=True)
    await _marker(db, s.id, "Predigt", 650.0)               # ohne Ende: reicht bis zum Schluss
    vorher = [(x["marker_id"], x["start_seconds"], x["end_seconds"], x["index"])
              for x in await _build_segments(s, db)]

    n = await luecken_fuellen(s.id, db, beitraege=ERKANNT)

    marker = await _alle(db, s.id)
    ergaenzt = [(m.marker_type, m.placed_at_ts, m.ended_at_ts) for m in marker if m.quelle == "luecke_auto"]
    assert ergaenzt == [("Gebet", 0.0, 95.0), ("Chorlied", 382.0, 400.0),
                        ("Gemeindegesang", 410.0, 600.0)]
    assert n == 3
    hand = [(m.marker_type, m.placed_at_ts, m.ended_at_ts, m.start_nudge, m.end_nudge)
            for m in marker if m.quelle == "hand"]
    assert hand == [("Chorlied", 100.0, 380.0, -1.5, 2.0), ("Predigt", 650.0, None, 0.0, 0.0)]

    nachher = await _build_segments(s, db)
    assert [(x["marker_id"], x["start_seconds"], x["end_seconds"], x["index"])
            for x in nachher if not x["gesperrt"]] == vorher
    # Kein ergänzter Track überlappt einen Hand-Track
    hand_segs = [(x["start_seconds"], x["end_seconds"]) for x in nachher if not x["gesperrt"]]
    for x in nachher:
        if x["gesperrt"]:
            assert all(x["end_seconds"] <= a or x["start_seconds"] >= b for a, b in hand_segs)

    # Der Ordner der Aufnahme sagt, woher jeder Track kommt — fürs Nachtrainieren
    doku = json.loads((tmp_path / "marker.json").read_text(encoding="utf-8"))
    quellen = {(b["typ"], b["quelle"], b["exportieren"]) for b in doku["beitraege"]}
    assert ("Gemeindegesang", "luecke_auto", False) in quellen
    assert ("Predigt", "hand", True) in quellen


@pytest.mark.asyncio
async def test_luecken_fuellen_zweimal_ergibt_dasselbe(db, tmp_path):
    from ergaenzen import luecken_fuellen
    s = await _aufnahme(db, tmp_path)
    await _marker(db, s.id, "Chorlied", 100.0, 380.0)
    await luecken_fuellen(s.id, db, beitraege=ERKANNT)
    await luecken_fuellen(s.id, db, beitraege=ERKANNT)
    assert len([m for m in await _alle(db, s.id) if m.quelle == "luecke_auto"]) == 4


@pytest.mark.asyncio
async def test_ergaenzte_tracks_ohne_nummer_und_nicht_im_sammel_export(db, tmp_path):
    from ergaenzen import luecken_fuellen
    from routers.segments import _build_segments

    s = await _aufnahme(db, tmp_path)
    await _marker(db, s.id, "Chorlied", 100.0, 380.0)
    await _marker(db, s.id, "Predigt", 650.0, 1100.0)
    await luecken_fuellen(s.id, db, beitraege=ERKANNT)

    segs = await _build_segments(s, db)
    for x in segs:
        if x["gesperrt"]:
            assert (x["exportieren"], x["index"], x["nas_nr"], x["quelle"]) == \
                (False, None, None, "luecke_auto")
    assert [(x["marker_type"], x["index"], x["nas_nr"]) for x in segs if not x["gesperrt"]] == \
        [("Chorlied", 1, 1), ("Predigt", 2, 2)]


@pytest.mark.asyncio
async def test_luecke_auto_wird_nie_exportiert(db, tmp_path):
    """Weder NAS noch Station noch Gemeinde-App: die API lehnt ab, bevor der Audio-Dienst
    überhaupt gefragt wird — auch mit ausdrücklich eingeschalteter Station und Online."""
    from fastapi import HTTPException
    from routers.segments import export_segment

    s = await _aufnahme(db, tmp_path)
    m = await _marker(db, s.id, "Gebet", 0.0, 95.0, quelle="luecke_auto")
    client = _audio({})
    anfrage = MagicMock()
    anfrage.headers = {}
    with patch("httpx.AsyncClient", return_value=client):
        with pytest.raises(HTTPException) as fehler:
            await export_segment(session_id=s.id, marker_id=m.id, request=anfrage,
                                 station=True, online=True, db=db)
    assert fehler.value.status_code == 409
    client.post.assert_not_called()
    client.get.assert_not_called()


def test_online_eintrag_gibt_es_fuer_luecke_auto_nicht():
    import online
    ordner = "Gottesdienste/2026-11-15 Sonntag 1. morgens"
    assert online.eintrag(ordner, "Track-01 - Gebet.mp3", "Gebet", 1) is not None
    assert online.eintrag(ordner, "Track-01 - Gebet.mp3", "Gebet", 1, quelle="luecke_auto") is None


@pytest.mark.asyncio
async def test_export_check_laesst_luecke_auto_aus_auch_wenn_ausgewaehlt(db, tmp_path):
    from routers.export_check import export_check

    s = await _aufnahme(db, tmp_path)
    s.nas_folder = "Gottesdienste/2026-11-15 Sonntag 1. morgens"
    await db.commit()
    hand = await _marker(db, s.id, "Predigt", 100.0, 900.0)
    luecke = await _marker(db, s.id, "Gemeindegesang", 920.0, 1100.0, quelle="luecke_auto")

    for ids in ("", f"{hand.id},{luecke.id}"):
        bericht = await export_check(s.id, ids=ids, station=True, online=True, db=db)
        assert [t["marker_id"] for t in bericht["tracks"]] == [hand.id]
        assert {"nr": None, "typ": "Gemeindegesang", "ergaenzt": True} in bericht["uebersprungen"]


@pytest.mark.asyncio
async def test_bestaetigen_macht_exportierbar(db, tmp_path):
    """Typ bestätigen — auch mit demselben Typ — macht aus dem ergänzten einen Hand-Track.
    Dann geht er normal hinaus, und der Audio-Dienst sieht quelle = hand."""
    from routers.segments import _build_segments, export_segment
    from routers.sessions import MarkerTypeRequest, set_marker_type

    s = await _aufnahme(db, tmp_path)
    s.nas_folder = "Gottesdienste/2026-11-15 Sonntag 1. morgens"
    await db.commit()
    await _marker(db, s.id, "Predigt", 100.0, 900.0)
    m = await _marker(db, s.id, "Chorlied", 920.0, 1100.0, quelle="luecke_auto")

    antwort = await set_marker_type(m.id, MarkerTypeRequest(marker_type="Chorlied"), db=db)
    assert antwort["quelle"] == "hand"

    seg = next(x for x in await _build_segments(s, db) if x["marker_id"] == m.id)
    assert (seg["gesperrt"], seg["exportieren"], seg["index"]) == (False, True, 2)

    client = _audio({"export": {"mp3_path": "/x.mp3", "duration_ms": 1000}, "mp3_path": "/x.mp3",
                     "mp3_filename": "x.mp3", "nas": {"status": "skipped"}})
    anfrage = MagicMock()
    anfrage.headers = {}
    with patch("httpx.AsyncClient", return_value=client), \
         patch("routers.insights.create_insight", AsyncMock()):
        await export_segment(session_id=s.id, marker_id=m.id, request=anfrage,
                             station=False, online=False, db=db)
    payload = client.post.call_args.kwargs["json"]
    assert payload["quelle"] == "hand"
    assert payload["remote_subpath"].endswith("Track-02 - Chorlied.mp3")


@pytest.mark.asyncio
async def test_anderer_typ_bestaetigt_ebenfalls(db, tmp_path):
    from routers.sessions import MarkerTypeRequest, set_marker_type
    s = await _aufnahme(db, tmp_path)
    m = await _marker(db, s.id, "Gebet", 0.0, 95.0, quelle="luecke_auto")
    await set_marker_type(m.id, MarkerTypeRequest(marker_type="Gedicht"), db=db)
    await db.refresh(m)
    assert (m.marker_type, m.quelle) == ("Gedicht", "hand")


@pytest.mark.asyncio
async def test_teilen_ist_keine_bestaetigung(db, tmp_path):
    from routers.spur import Teilen, track_teilen
    s = await _aufnahme(db, tmp_path)
    m = await _marker(db, s.id, "Gemeindegesang", 100.0, 400.0, quelle="luecke_auto")
    with patch("ki_live.einreihen"):
        teile = await track_teilen(m.id, Teilen(bei_s=250.0), db=db)
    assert {x.quelle for x in await _alle(db, s.id) if x.id in (teile["vorne"], teile["hinten"])} == \
        {"luecke_auto"}


@pytest.mark.asyncio
async def test_neu_erkennen_ersetzt_ergaenzte(db, tmp_path):
    from routers.segments import neu_erkennen_session
    s = await _aufnahme(db, tmp_path)
    await _marker(db, s.id, "Predigt", 100.0, 900.0)
    await _marker(db, s.id, "Gebet", 0.0, 95.0, quelle="luecke_auto")
    erkannt = {"beitraege": [{"start_s": 950.0, "ende_s": 1100.0, "typ": "Chorlied", "exportieren": True}]}
    with patch("httpx.AsyncClient", return_value=_audio(erkannt)):
        await neu_erkennen_session(s, db)
    assert [(m.marker_type, m.quelle) for m in await _alle(db, s.id)] == \
        [("Predigt", "hand"), ("Chorlied", "automatik")]


# ─── Wann ergänzt wird ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_nur_nach_manueller_aufnahme(db, tmp_path):
    from ergaenzen import soll_fuellen
    from models import Setting

    s = await _aufnahme(db, tmp_path)
    await _marker(db, s.id, "Predigt", 100.0, 900.0)
    assert await soll_fuellen(db, s.id, automatik_an=False)
    # Automodus lief beim Stopp: alles wie bisher
    assert not await soll_fuellen(db, s.id, automatik_an=True)
    # Automodus hat Marker gesetzt: ebenfalls
    await _marker(db, s.id, "Chorlied", 950.0, 1100.0, quelle="automatik")
    assert not await soll_fuellen(db, s.id, automatik_an=False)

    s2 = await _aufnahme(db, tmp_path)
    db.add(Setting(key="luecken_fuellen", value="0"))
    await db.commit()
    assert not await soll_fuellen(db, s2.id, automatik_an=False)


@pytest.mark.asyncio
async def test_stopp_stoesst_das_ergaenzen_an(db, tmp_path):
    import ergaenzen
    from routers.sessions import stop_session

    s = await _aufnahme(db, tmp_path, status="recording")
    s.stopped_at = None
    await db.commit()
    await _marker(db, s.id, "Predigt", 100.0, 900.0)
    client = _audio({"status": "stopped", "markers": [], "aktiv": False})
    with patch("httpx.AsyncClient", return_value=client), \
         patch.object(ergaenzen, "starten") as starten, \
         patch("routers.sessions.refine_session", AsyncMock()):
        ergebnis = await stop_session(db=db)
    starten.assert_called_once_with(s.id)
    assert ergebnis["luecken_fuellen"] is True


@pytest.mark.asyncio
async def test_stopp_mit_automatik_ergaenzt_nichts(db, tmp_path):
    import ergaenzen
    from routers.sessions import stop_session

    await _aufnahme(db, tmp_path, status="recording")
    client = _audio({"status": "stopped", "markers": [], "aktiv": True})
    with patch("httpx.AsyncClient", return_value=client), \
         patch.object(ergaenzen, "starten") as starten, \
         patch("routers.sessions.refine_session", AsyncMock()):
        await stop_session(db=db)
    starten.assert_not_called()


# ─── Schattenvorschlag ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_schattenvorschlag_bei_automatik_aus(db, tmp_path):
    """Automodus aus, Erkennung im Schatten: der offene, unbenannte Track bekommt den
    Vorschlag der Automatik — Marker setzt sie keine."""
    from routers.sessions import automode_status

    s = await _aufnahme(db, tmp_path, status="recording")
    await _marker(db, s.id, "Chorlied", 10.0, 280.0)
    offen = await _marker(db, s.id, "Unbenannt", 300.0)
    zustand = {"aktiv": False, "schatten": True, "beitraege": [
        {"nr": 1, "start_s": 12.0, "ende_s": 279.0, "typ": "Chorlied", "exportieren": True},
        {"nr": 2, "start_s": 298.0, "ende_s": None, "typ": "Predigt", "exportieren": True},
    ]}
    with patch("httpx.AsyncClient", return_value=_audio(zustand)):
        antwort = await automode_status(db=db)
    assert antwort["aktiv"] is False
    assert antwort["vorschlag"] == {"marker_id": offen.id, "typ": "Predigt"}
    assert len(await _alle(db, s.id)) == 2          # keine Marker dazugekommen

    # Hat der Track schon einen Typ, gibt es keinen Knopf mehr
    offen.marker_type = "Predigt"
    await db.commit()
    with patch("httpx.AsyncClient", return_value=_audio(zustand)):
        assert (await automode_status(db=db))["vorschlag"] is None


@pytest.mark.asyncio
async def test_kein_vorschlag_ohne_einschaetzung(db, tmp_path):
    """Hat die Automatik für diesen Track noch nichts, fällt die Oberfläche auf die
    Gottesdienst-Vorlage zurück — die API liefert dann bewusst keinen Vorschlag."""
    from routers.sessions import automode_status

    s = await _aufnahme(db, tmp_path, status="recording")
    await _marker(db, s.id, "Unbenannt", 300.0)
    zustand = {"aktiv": False, "schatten": True, "beitraege": [
        {"nr": 1, "start_s": 12.0, "ende_s": None, "typ": "Chorlied", "exportieren": True}]}
    with patch("httpx.AsyncClient", return_value=_audio(zustand)):
        assert (await automode_status(db=db))["vorschlag"] is None


# ─── Häufige Beitragsarten ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_haeufige_beitragsarten_aus_der_datenbank(db):
    import typen
    from models import MarkerType
    db.add_all([MarkerType(name="Chorlied", sort_order=0, haeufig=True),
                MarkerType(name="Gebet", sort_order=5),
                MarkerType(name="Predigt", sort_order=10, haeufig=True),
                MarkerType(name="Orchester", sort_order=20, haeufig=True, active=False)])
    await db.commit()
    try:
        t = await typen.neu_laden(db)
        assert t.haeufige_beitragsarten == ["Chorlied", "Predigt"]   # ausgeblendet zählt nicht
        assert t.beitragsarten == ["Chorlied", "Gebet", "Predigt"]
    finally:
        typen.aktuell = typen.Typen()
        for fn in typen._zuhoerer:
            fn(typen.aktuell)
