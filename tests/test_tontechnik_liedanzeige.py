"""Tontechnik-Liedanzeige: Spiegel des Chorbildschirms, Details zum Programmpunkt, und
Tracknamen aus dem, was am Chorbildschirm stand.

Alles nachgebaut — keine echten Programme, keine echten Namen.
"""
import json
import os
import sys
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
_pfad = os.path.join(os.path.dirname(__file__), "..", "api")
if _pfad not in sys.path:
    sys.path.insert(0, _pfad)

import anzeige_titel  # noqa: E402

T0 = datetime(2026, 12, 6, 10, 0, 0)


def _s(sek: float) -> datetime:
    return T0 + timedelta(seconds=sek)


# ─── Was ein Stand zeigt ─────────────────────────────────────────────────────

def test_inhalt_text_programm_und_rest():
    assert anzeige_titel.inhalt({"ansicht": "text", "modus": "Chor", "zeilen": ["SDH 245", "", " MC  12 "]}) == {
        "ansicht": "text", "modus": "Chor", "text": "SDH 245 · MC 12", "programm_id": None, "punkt_index": None}
    stand = {"ansicht": "programm", "modus": "Chor", "index": 1,
             "programm": {"id": 7, "punkte": [{"kurz": "A", "titel": "Eins"}, {"kurz": "Heft 7", "titel": "Stück"}]}}
    i = anzeige_titel.inhalt(stand)
    assert (i["text"], i["programm_id"], i["punkt_index"]) == ("Stück", 7, 1)
    for ansicht in ("uhr", "modus", None):
        assert anzeige_titel.inhalt({"ansicht": ansicht, "zeilen": ["SDH 1"]})["text"] == ""


def test_punkt_ohne_titel_heisst_nach_dem_kurztext_ausser_der_ist_nur_die_art():
    assert anzeige_titel.punkt_titel({"kurz": "SDH 245", "typ": "Chorlied"}) == "SDH 245"
    assert anzeige_titel.punkt_titel({"kurz": "Predigt – Bruder X", "typ": "Predigt"}) == ""
    assert anzeige_titel.punkt_titel({"kurz": "Predigt", "titel": "Der gute Hirte", "typ": "Predigt"}) == "Der gute Hirte"


# ─── Welcher Inhalt benennt einen Track ──────────────────────────────────────

def test_am_laengsten_gezeigt_gewinnt_ohne_vorlauf():
    eintraege = [(_s(0), "SDH 1"), (_s(100), "SDH 2"), (_s(150), ""), (_s(160), "SDH 3")]
    # Track 90–300: SDH 2 nur 50 s, SDH 3 140 s
    assert anzeige_titel.titel_im_zeitraum(eintraege, _s(90), _s(300), _s(400)) == "SDH 3"
    # Track 0–110: SDH 1 — die Nummer des nächsten Liedes stand nur am Ende kurz da
    assert anzeige_titel.titel_im_zeitraum(eintraege, _s(0), _s(110), _s(400)) == "SDH 1"


def test_zu_kurz_oder_nichts_zu_sehen_gibt_keinen_namen():
    eintraege = [(_s(0), ""), (_s(50), "SDH 9"), (_s(55), "")]
    assert anzeige_titel.titel_im_zeitraum(eintraege, _s(0), _s(100), _s(100)) is None
    assert anzeige_titel.titel_im_zeitraum([], _s(0), _s(100)) is None


def test_der_letzte_eintrag_gilt_bis_jetzt():
    assert anzeige_titel.titel_im_zeitraum([(_s(-30), "SDH 4")], _s(0), _s(60), _s(60)) == "SDH 4"


# ─── API ─────────────────────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def db_session():
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from models import Base
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    fabrik = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with fabrik() as session:
        yield session
    await engine.dispose()


@pytest.fixture
def client(db_session):
    from fastapi.testclient import TestClient
    from database import get_db
    from main import app
    from routers import anzeige

    async def override():
        yield db_session

    app.dependency_overrides[get_db] = override
    with patch.object(anzeige, "bildschirm", anzeige.Bildschirm()), \
            patch.object(anzeige, "_zuletzt_protokolliert", None), TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def test_seite_und_spiegel(client):
    r = client.get("/tontechnik-liedanzeige")
    assert r.status_code == 200
    assert "/anzeige?spiegel=1" in r.text and "tontechnikLiedanzeige()" in r.text
    # Vor/Zurück: schaltet über den gemeinsamen Stand und meldet den Schritt
    assert "schalten(-1)" in r.text and "schalten(1)" in r.text
    assert "Das ganze Programm zur Orientierung" not in r.text   # keine Liste mehr, nur Details
    assert "Die Tracks der Aufnahme heißen" not in r.text         # Kopfbereich ausgeblendet
    assert "alleZeigen = !alleZeigen" in r.text and "wichtige()" in r.text
    assert "punktArt(i, p)" in r.text and "punktInfo(i)" in r.text   # Art und Details im ganzen Programm
    assert "border-0 pointer-events-none" not in r.text          # Spiegel nimmt Rad/Finger an
    spiegel = client.get("/anzeige?spiegel=1").text
    assert "spiegelRad($event)" in spiegel and "spiegelFinger($event" in spiegel
    assert "/api/anzeige/stand" in r.text and "/api/anzeige/zeiger" in r.text
    assert "window.ANZEIGE_SPIEGEL = true" in client.get("/anzeige?spiegel=1").text
    assert "window.ANZEIGE_SPIEGEL = false" in client.get("/anzeige").text


@pytest.mark.asyncio
async def test_stand_wird_protokolliert_nur_wenn_sich_der_inhalt_aendert(client, db_session):
    from sqlalchemy import select
    from models import AnzeigeProtokoll

    def senden(folge, **stand):
        assert client.post("/api/anzeige/stand", json={"quelle": "pc1", "folge": folge,
                                                      "stand": stand}).status_code == 200
    senden(1, ansicht="text", modus="Chor", zeilen=["SDH 245"])
    senden(2, ansicht="text", modus="Chor", zeilen=["SDH 245"], oben=None)   # gleich: nichts
    senden(3, ansicht="uhr", modus="Chor", zeilen=["SDH 245"])
    senden(4, ansicht="text", modus="Chor", zeilen=["SDH 246"])
    zeilen = (await db_session.execute(select(AnzeigeProtokoll).order_by(AnzeigeProtokoll.id))).scalars().all()
    assert [(z.ansicht, z.text) for z in zeilen] == [("text", "SDH 245"), ("uhr", ""), ("text", "SDH 246")]


ROH_APP = {
    "id": 17, "titel": "Gottesdienst", "datum": "2026-12-06", "zeit": "10:00:00", "art": "Sonntagmorgen",
    "geaendert": "2026-12-04T18:22:10+01:00",
    "punkte": [
        {"id": 301, "pos": 1, "art": "Chorlied", "kategorie": "chor", "titel": "Lied Eins", "sammlung": "SDH",
         "nummer": "245", "anzeige": "", "auf_anzeige": True, "zusatz": "Solo: A", "musik": True,
         "ensemble": "chor", "mitwirkende": "", "dauer_s": 210, "beschreibung": "", "notizen": "leise beginnen",
         "stueck": {"titel": "Lied Eins", "sammlung": "SDH", "nummer": "245", "hinweis": "", "besetzung": "SATB"}},
        {"id": 302, "pos": 2, "art": "Predigt", "kategorie": "predigt", "titel": "", "sammlung": "", "nummer": "",
         "anzeige": "", "auf_anzeige": True, "zusatz": "", "musik": False, "ensemble": "",
         "mitwirkende": "Bruder X", "dauer_s": 0, "beschreibung": "Joh 3,16", "notizen": "", "stueck": None},
    ],
}


def test_app_programm_wird_mit_allen_angaben_gespeichert_und_im_detail_gezeigt(client):
    from routers import anzeige

    async def app(tag):
        return [ROH_APP]
    with patch.object(anzeige, "_app_programme_holen", app):
        p = client.post("/api/anzeige/programme/aus-app?datum=2026-12-06").json()["programm"]
    d = client.get(f"/api/anzeige/programme/{p['id']}/punkte/0").json()
    felder = {f["name"]: f["wert"] for f in d["felder"]}
    assert felder["Titel"] == "Lied Eins" and felder["Zusatz auf der Anzeige"] == "Solo: A"
    assert felder["Lied"] == "SDH 245 (SATB)" and felder["Dauer"] == "3:30 min"
    assert felder["Notizen"] == "leise beginnen" and "Beschreibung" not in felder
    assert (d["index"], d["anzahl"], d["trackname"]) == (0, 2, "Lied Eins")
    assert d["naechster"] == "Predigt – Bruder X"
    d = client.get(f"/api/anzeige/programme/{p['id']}/punkte/1").json()
    felder = {f["name"]: f["wert"] for f in d["felder"]}
    assert (felder["Mitwirkende"], felder["Beschreibung"], d["trackname"]) == ("Bruder X", "Joh 3,16", "")
    assert client.get(f"/api/anzeige/programme/{p['id']}/punkte/9").status_code == 404


@pytest.mark.asyncio
async def test_alte_zeile_ohne_rohdaten_wird_beim_naechsten_abholen_ergaenzt(client, db_session):
    from models import ChorProgramm
    from routers import anzeige

    async def app(tag):
        return [ROH_APP]
    with patch.object(anzeige, "_app_programme_holen", app):
        pid = client.post("/api/anzeige/programme/aus-app?datum=2026-12-06").json()["programm"]["id"]
        zeile = await db_session.get(ChorProgramm, pid)
        zeile.roh = None                        # wie vor diesem Stand gespeichert
        await db_session.commit()
        assert client.post("/api/anzeige/programme/aus-app?datum=2026-12-06").json()["geaendert"] is True
    await db_session.refresh(zeile)
    assert json.loads(zeile.roh)["id"] == 17


# ─── Tracks heißen nach dem Chorbildschirm ───────────────────────────────────

@pytest.mark.asyncio
async def test_segmente_bekommen_den_namen_aus_der_anzeige(db_session):
    from models import AnzeigeProtokoll, Marker, RecordingSession
    from routers.segments import _build_segments

    sess = RecordingSession(started_at=T0, stopped_at=_s(600), wav_path="/tmp/x.wav",
                            service_type="Sonntagmorgen", status="stopped")
    db_session.add(sess)
    await db_session.commit()
    for typ, ts in (("Chorlied", 10.0), ("Predigt", 200.0)):
        db_session.add(Marker(session_id=sess.id, marker_type=typ, placed_at_ts=ts,
                              placed_at_wall=_s(ts), start_nudge=0.0, end_nudge=0.0))
    for sek, ansicht, text in ((-120, "text", "SDH 245"), (190, "programm", ""), (590, "uhr", "")):
        db_session.add(AnzeigeProtokoll(am=_s(sek), ansicht=ansicht, text=text))
    await db_session.commit()

    segs = await _build_segments(sess, db_session)
    assert [(s["marker_type"], s["anzeige_titel"]) for s in segs] == [("Chorlied", "SDH 245"), ("Predigt", None)]


# ─── Prediger am Stimmklang erkennen ─────────────────────────────────────────

def test_plan_der_versuche():
    import prediger_erkennung as pe
    from models import SprecherErkennung
    assert pe.plan(100.0, None) is None                         # noch zu kurz
    start, dauer = pe.plan(200.0, None)
    assert start == pe.VORLAUF_S and abs(start + dauer - 195.0) < 1e-6
    unsicher = SprecherErkennung(versuche=1, geprueft_bis_s=200.0)
    assert pe.plan(300.0, unsicher) is None                     # zu wenig Neues
    start, dauer = pe.plan(500.0, unsicher)
    assert (start, dauer) == (255.0, 240.0)                     # die letzten 4 Minuten
    assert pe.plan(2000.0, SprecherErkennung(versuche=1, name="X")) is None
    assert pe.plan(2000.0, SprecherErkennung(versuche=pe.MAX_VERSUCHE, geprueft_bis_s=0.0)) is None


class _Antwort:
    def __init__(self, daten, status=200):
        self._daten, self.status_code = daten, status

    def json(self):
        return self._daten


class _AudioDienst:
    """Status und Erkennung des Audio-Dienstes, nachgespielt."""

    def __init__(self, status, ergebnis):
        self.status, self.ergebnis, self.anfragen = status, ergebnis, []

    async def get(self, url, **kw):
        return _Antwort(self.status)

    async def post(self, url, json=None, **kw):
        self.anfragen.append(json)
        return _Antwort(self.ergebnis)


@pytest.mark.asyncio
async def test_durchgang_traegt_den_sicher_erkannten_prediger_ein(db_session):
    import contextlib
    import prediger_erkennung as pe
    from models import Marker, RecordingSession, SegmentInsight, SprecherErkennung
    from sqlalchemy import select

    sess = RecordingSession(started_at=T0, wav_path="/tmp/akouo-test.wav", service_type="Sonntagmorgen",
                            status="recording")
    db_session.add(sess)
    await db_session.commit()
    for typ, ts in (("Chorlied", 10.0), ("Predigt", 100.0)):
        db_session.add(Marker(session_id=sess.id, marker_type=typ, placed_at_ts=ts, placed_at_wall=_s(ts),
                              start_nudge=0.0, end_nudge=0.0))
    await db_session.commit()

    @contextlib.asynccontextmanager
    async def sitzung():
        yield db_session
    dienst = _AudioDienst({"state": "recording", "wav_path": "/tmp/akouo-test.wav", "elapsed_seconds": 400.0},
                          {"status": "ok", "kandidat": "Bruder A", "aehnlichkeit": 0.81, "zweit": 0.42,
                           "sicher": True, "name": "Bruder A"})
    with patch.object(pe, "AsyncSessionLocal", sitzung):
        assert await pe.durchgang(dienst) == 1
        assert await pe.durchgang(dienst) == 0                   # erkannt: kein weiterer Versuch
    # Ausschnitt: die letzten 4 Minuten der Predigt (100 s … 395 s)
    assert dienst.anfragen == [{"wav_path": "/tmp/akouo-test.wav", "start_seconds": 155.0, "dauer_seconds": 240.0}]
    e = (await db_session.execute(select(SprecherErkennung))).scalar_one()
    ins = (await db_session.execute(select(SegmentInsight))).scalar_one()
    assert (e.name, ins.speaker, ins.ki_gelaufen) == ("Bruder A", "Bruder A", False)


@pytest.mark.asyncio
async def test_handangabe_bleibt_und_unsicheres_wird_nicht_eingetragen(db_session):
    import prediger_erkennung as pe
    from models import Marker, SegmentInsight

    m = Marker(session_id=1, marker_type="Predigt", placed_at_ts=0.0, placed_at_wall=T0)
    db_session.add(m)
    await db_session.commit()
    db_session.add(SegmentInsight(session_id=1, marker_id=m.id, model="hand", speaker="Von Hand",
                                  sprecher_von_hand=True))
    await db_session.commit()
    await pe.eintragen(db_session, m, "Bruder B")
    from sqlalchemy import select
    assert (await db_session.execute(select(SegmentInsight))).scalar_one().speaker == "Von Hand"


def test_prediger_auf_der_liedanzeige(client):
    assert client.get("/api/anzeige/prediger").json() == {"erkennung": None}


def test_punkt_details_kennzeichnen_notizen():
    """Die Felder tragen ihren Schlüssel — die Seite hebt Notizen und Beschreibung hervor."""
    import json as _json
    from models import ChorProgramm
    from routers.anzeige import punkt_details
    p = ChorProgramm(id=1, name="Gottesdienst", herkunft="app",
                     punkte=_json.dumps([{"id": 7, "kurz": "Gebet", "typ": "Gebet"}]),
                     roh=_json.dumps({"punkte": [{"id": 7, "art": "Gebet", "titel": "Gebet",
                                                  "notizen": "Mikro 3 vorher an", "beschreibung": "kurz"}]}))
    felder = {f["feld"]: f["wert"] for f in punkt_details(p, 0)["felder"]}
    assert felder["notizen"] == "Mikro 3 vorher an" and felder["beschreibung"] == "kurz"


# ─── Platzhalter, Mitwirkende, kurze Beiträge (11.12.2026) ────────────────────

def test_platzhalter_aus_den_vorlagen_werden_kein_trackname():
    for titel, typ in (("Hauptpredigt", "Predigt"), ("Gedicht oder Gruppenlied", None),
                       ("Kinderlied oder Kindergeschichte", "Kindergeschichte"), ("Schlusslied", "Chorlied"),
                       ("Weihnachtsgedicht", "Gedicht"), ("Szene 2", None), ("Gebet", "Gebet")):
        assert anzeige_titel.punkt_titel({"kurz": titel, "titel": titel, "typ": typ}) == "", titel
    assert anzeige_titel.punkt_titel({"kurz": "SDH 20", "titel": "Der Herr gab uns", "typ": "Chorlied"}) == \
        "Der Herr gab uns"
    assert anzeige_titel.punkt_titel({"kurz": "Gedicht – Anna", "titel": "Was wäre wenn", "typ": "Gedicht"}) == \
        "Was wäre wenn"
    # Platzhalter als Titel, aber eine Nummer zum Anzeigen: die Nummer ist der Name
    assert anzeige_titel.punkt_titel({"kurz": "SDH 7", "titel": "Schlusslied", "typ": "Chorlied"}) == "SDH 7"


def test_mitwirkende_nur_bei_beitraegen():
    assert anzeige_titel.punkt_mitwirkende({"musik": False, "mitwirkende": " Bruder  X "}) == "Bruder X"
    assert anzeige_titel.punkt_mitwirkende({"musik": True, "mitwirkende": "Chor"}) == ""
    assert anzeige_titel.punkt_mitwirkende(None) == ""


def test_plan_fuer_kurze_beitraege():
    import prediger_erkennung as pe
    assert pe.plan(30.0, None, "Ansage") is None                # zu kurz
    start, dauer = pe.plan(60.0, None, "Ansage")
    assert start == pe.KURZ["vorlauf"] and abs(start + dauer - 59.0) < 1e-6
    assert pe.plan(60.0, None, "Predigt") is None                # Predigt braucht weiter 150 s
    assert "Gedicht" in pe.SPRECH_TYPEN and "Chorlied" not in pe.SPRECH_TYPEN


@pytest.mark.asyncio
async def test_sprecher_laut_programm_im_segment(db_session):
    from models import AnzeigeProtokoll, ChorProgramm, Marker, RecordingSession
    from routers.segments import _build_segments

    prog = ChorProgramm(name="Test", herkunft="app", punkte=json.dumps([
        {"kurz": "SDH 5", "titel": "Lied", "typ": "Chorlied", "musik": True, "mitwirkende": "Chor"},
        {"kurz": "Predigt – Bruder Y", "titel": "Hauptpredigt", "typ": "Predigt", "musik": False,
         "mitwirkende": "Bruder Y"}]))
    db_session.add(prog)
    sess = RecordingSession(started_at=T0, stopped_at=_s(900), wav_path="/tmp/y.wav",
                            service_type="Sonntagmorgen", status="stopped")
    db_session.add(sess)
    await db_session.commit()
    for typ, ts in (("Chorlied", 10.0), ("Predigt", 300.0)):
        db_session.add(Marker(session_id=sess.id, marker_type=typ, placed_at_ts=ts,
                              placed_at_wall=_s(ts), start_nudge=0.0, end_nudge=0.0))
    for sek, idx, text in ((5, 0, "Lied"), (290, 1, "")):
        db_session.add(AnzeigeProtokoll(am=_s(sek), ansicht="programm", text=text,
                                        programm_id=prog.id, punkt_index=idx))
    await db_session.commit()
    segs = await _build_segments(sess, db_session)
    assert [(s["anzeige_titel"], s["anzeige_mitwirkende"]) for s in segs] == [("Lied", None), (None, "Bruder Y")]
