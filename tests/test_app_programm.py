"""Programme aus der Gemeinde-App: umwandeln, zwischenspeichern, an die Automatik, zurückmelden.

Die App ist nachgespielt — keine echte Adresse, keine echten Programme, keine Namen.
Die Seite des Audio-Dienstes (Anmelden, 401, Zeitlimit) steht in test_app_programm_audio.py.
"""
import os
import sys
from datetime import date, datetime, timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
_pfad = os.path.join(os.path.dirname(__file__), "..", "api")
if _pfad not in sys.path:
    sys.path.insert(0, _pfad)

import app_programm  # noqa: E402

ARTEN = ["Chorlied", "Kinderchor", "Jugendchor", "Orchester", "Predigt", "Gedicht", "Gebet",
         "Gemeindegesang", "Kinderlied", "Gruppenlied", "Kindergeschichte", "Musikstück"]


def _punkt(id, pos, kategorie, titel="", anzeige="", auf_anzeige=False, ensemble="", art=""):
    return {"id": id, "pos": pos, "art": art, "kategorie": kategorie, "titel": titel,
            "sammlung": "", "nummer": "", "anzeige": anzeige, "auf_anzeige": auf_anzeige,
            "ensemble": ensemble, "mitwirkende": "", "dauer_s": 0}


def _programm(id=17, tag="2026-12-06", zeit="10:00:00", geaendert="2026-12-04T18:22:10+01:00", punkte=None):
    return {"id": id, "titel": "Gottesdienst", "datum": tag, "zeit": zeit, "art": "Sonntagmorgen",
            "geaendert": geaendert, "punkte": punkte if punkte is not None else PUNKTE}


# Absichtlich durcheinander geliefert — die Reihenfolge macht `pos`
PUNKTE = [
    _punkt(303, 3, "chor", "Lied Zwei", "", True, "kinderchor"),
    _punkt(301, 1, "chor", "Lied Eins", "SDH 245", True, "chor", art="Chorlied"),
    _punkt(302, 2, "predigt"),
    _punkt(304, 4, "lied", "Gemeindelied", "", False, "gemeinde"),
    _punkt(305, 5, "orchester", "Stück", "Heft 7", True, "orchester"),
    _punkt(306, 6, "sonstiges", "Abschluss"),
]


# ─── Umwandeln ───────────────────────────────────────────────────────────────

def test_anzeige_nur_auf_anzeige_in_reihenfolge_mit_id_und_pos():
    punkte = app_programm.anzeige_punkte(_programm(), ARTEN)
    m = {"musik": True, "mitwirkende": ""}
    assert punkte == [
        {"kurz": "SDH 245", "voll": "Lied Eins", "typ": "Chorlied", "titel": "Lied Eins", "id": 301, "pos": 1, **m},
        {"kurz": "Lied Zwei", "voll": "Lied Zwei", "typ": "Kinderchor", "titel": "Lied Zwei", "id": 303, "pos": 3, **m},
        {"kurz": "Heft 7", "voll": "Stück", "typ": "Orchester", "titel": "Stück", "id": 305, "pos": 5, **m},
    ]


def test_anzeige_mit_zusatz_und_mitwirkenden():
    gedicht = _punkt(1, 1, "gedicht", auf_anzeige=True, art="Gedicht")
    gedicht["mitwirkende"] = "Lena"
    lied = _punkt(2, 2, "chor", "Lied Eins", "SDH 245", True, "chor", art="Chorlied")
    lied["mitwirkende"] = "Chor"                     # bei Musik nicht dahinter
    solo = _punkt(3, 3, "chor", "Lied Drei", "", True, "chor", art="Chorlied")
    solo.update(zusatz="Solo: Anna", musik=True)
    predigt = _punkt(4, 4, "predigt", auf_anzeige=True, art="Predigt")
    predigt.update(mitwirkende="Paul", zusatz="danach Kinder nach vorn", musik=False)
    punkte = app_programm.anzeige_punkte(_programm(punkte=[gedicht, lied, solo, predigt]), ARTEN)
    assert [(p["kurz"], p["voll"]) for p in punkte] == [
        ("Gedicht – Lena", "Gedicht – Lena"),
        ("SDH 245", "Lied Eins"),
        ("Lied Drei – Solo: Anna", "Lied Drei – Solo: Anna"),
        ("Predigt – danach Kinder nach vorn", "Predigt – danach Kinder nach vorn"),
    ]
    # Für die Tracknamen: wer laut Programm spricht, und ob es Musik ist
    assert [(p["musik"], p["mitwirkende"]) for p in punkte] == [
        (False, "Lena"), (True, "Chor"), (True, ""), (False, "Paul")]


def test_ablauf_fuer_die_automatik_hat_das_ganze_programm():
    eintraege = app_programm.ablauf(_programm(), ARTEN)
    assert [(e["typ"], e["titel"], e["index"], e["id"]) for e in eintraege] == [
        ("Chorlied", "Lied Eins", 0, 301),
        ("Predigt", None, 1, 302),
        ("Kinderchor", "Lied Zwei", 2, 303),
        ("Gemeindegesang", "Gemeindelied", 3, 304),
        ("Orchester", "Stück", 4, 305),
    ]                                       # „sonstiges“ hat keine Beitragsart


@pytest.mark.parametrize("punkt,erwartet", [
    (_punkt(1, 1, "chor", ensemble="jugendchor"), "Jugendchor"),
    (_punkt(1, 1, "chor", ensemble="maennerchor"), "Chorlied"),     # Männerchor fehlt in ARTEN
    (_punkt(1, 1, "lied", ensemble="kinderchor"), "Kinderlied"),
    (_punkt(1, 1, "instrumental"), "Musikstück"),
    (_punkt(1, 1, "kinderstunde"), "Kindergeschichte"),             # ältere Datenbank
    (_punkt(1, 1, "chor", art="Kinderchor", ensemble="chor"), "Kinderchor"),  # art geht vor
    (_punkt(1, 1, "zeugnis"), None),
])
def test_beitragsart_aus_kategorie_und_ensemble(punkt, erwartet):
    assert app_programm.art_fuer(punkt, ARTEN) == erwartet


def test_zeiger_bildschirm_auf_ganzes_programm():
    punkte = app_programm.anzeige_punkte(_programm(), ARTEN)
    assert [app_programm.zeiger_im_ablauf(punkte, i) for i in range(3)] == [0, 2, 4]
    assert app_programm.zeiger_im_ablauf(punkte, None) is None
    # PDF-Punkte haben keine pos: der Index bleibt
    assert app_programm.zeiger_im_ablauf([{"kurz": "a"}, {"kurz": "b"}], 1) == 1


def test_bei_mehreren_programmen_das_zeitlich_naechste():
    morgens, abends = {"id": 1, "zeit": "10:00"}, {"id": 2, "zeit": "18:00:00"}
    ohne = {"id": 3, "zeit": None}
    tag = datetime(2026, 12, 6)
    assert app_programm.waehlen([abends, morgens, ohne], tag.replace(hour=9))["id"] == 1
    assert app_programm.waehlen([morgens, abends], tag.replace(hour=15))["id"] == 2
    assert app_programm.waehlen([ohne], tag)["id"] == 3
    assert app_programm.waehlen([], tag) is None


def test_kennung_wechselt_mit_dem_stand_der_app():
    assert app_programm.kennung(17, "a") != app_programm.kennung(17, "b")
    assert app_programm.kennung(17, None) == "app-17"


# ─── Rückmeldung berechnen ───────────────────────────────────────────────────

def test_gespielt_mit_stand_vor_beginn_und_ohne_doppelte():
    beginn, ende = datetime(2026, 12, 6, 10, 0), datetime(2026, 12, 6, 11, 30)
    ereignisse = [
        (beginn - timedelta(minutes=40), 17, 300),
        (beginn - timedelta(minutes=30), 17, 301),       # stand zu Beginn da
        (beginn + timedelta(minutes=3), 17, 303),
        (beginn + timedelta(minutes=5), 17, 301),       # zurückgeblättert: nicht doppelt
        (beginn + timedelta(minutes=41), 17, 305),
        (ende + timedelta(minutes=1), 17, 306),         # nach dem Stopp
    ]
    g = app_programm.gespielt(ereignisse, beginn, ende)
    assert [p["id"] for p in g[17]] == [301, 303, 305]
    assert g[17][0]["zeit"] == app_programm.zeit_iso(beginn)
    assert g[17][0]["zeit"][:19] == "2026-12-06T10:00:00"
    assert g[17][0]["zeit"][19] in "+-"                 # mit Zeitzone


def test_eine_pdf_danach_loest_den_stand_vor_beginn_ab():
    beginn, ende = datetime(2026, 12, 6, 10), datetime(2026, 12, 6, 11)
    ereignisse = [(beginn - timedelta(minutes=30), 17, 301), (beginn - timedelta(minutes=5), None, None)]
    assert app_programm.gespielt(ereignisse, beginn, ende) == {}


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

    async def override():
        yield db_session

    app.dependency_overrides[get_db] = override
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


HEUTE = date.today().isoformat()


class _App:
    """Die Gemeinde-App hinter dem Audio-Dienst: liefert, was in `programme` steht; None = offline."""

    def __init__(self, programme):
        self.programme = programme
        self.anfragen = 0

    async def __call__(self, tag):
        self.anfragen += 1
        return None if self.programme is None else [p for p in self.programme if p["datum"] == tag.isoformat()]


class _AudioDienst:
    """httpx.AsyncClient-Ersatz: merkt sich jeden POST und antwortet mit `status`."""

    def __init__(self, status=200):
        self.gesendet, self.status = [], status

    def __call__(self, *a, **k):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json):
        import httpx
        self.gesendet.append((url, json))
        if self.status is None:
            raise httpx.ConnectError("weg")
        return httpx.Response(self.status, json={"ok": True})


def _laden(client, app, auto=False):
    from routers import anzeige
    with patch.object(anzeige, "_app_programme_holen", app):
        r = client.post("/api/anzeige/programme/aus-app" + ("?auto=true" if auto else ""))
    assert r.status_code == 200, r.text
    return r.json()


def test_aus_app_laden_speichert_und_waehlt(client):
    app = _App([_programm(17, HEUTE)])
    d = _laden(client, app)
    p = d["programm"]
    assert (d["offline"], d["geaendert"], d["oeffnen"], d["vorrang"]) == (False, True, True, None)
    assert (p["herkunft"], p["app_id"], p["datum"], p["zeit"]) == ("app", 17, HEUTE, "10:00")
    assert [x["id"] for x in p["punkte"]] == [301, 303, 305]
    # steht auch in der Auswahl (F8)
    assert any(x["id"] == p["id"] and x["herkunft"] == "app" for x in client.get("/api/anzeige/programme").json())


def test_unveraendert_wird_nicht_neu_geschrieben_geaendert_ueberschreibt_dieselbe_zeile(client):
    app = _App([_programm(17, HEUTE)])
    erst = _laden(client, app)["programm"]
    wieder = _laden(client, app)
    assert wieder["geaendert"] is False and wieder["programm"]["id"] == erst["id"]
    app.programme = [_programm(17, HEUTE, geaendert="2026-12-06T08:00:00+01:00", punkte=PUNKTE[:2])]
    neu = _laden(client, app)
    assert neu["geaendert"] is True
    assert neu["programm"]["id"] == erst["id"]
    assert [x["id"] for x in neu["programm"]["punkte"]] == [301, 303]
    assert len(client.get("/api/anzeige/programme").json()) == 1


def test_ohne_internet_kommt_der_gespeicherte_stand(client):
    _laden(client, _App([_programm(17, HEUTE)]))
    d = _laden(client, _App(None))
    assert d["offline"] is True
    assert d["programm"]["app_id"] == 17 and d["oeffnen"] is True


def test_zurueckgezogenes_programm_wird_nicht_mehr_angeboten(client):
    _laden(client, _App([_programm(17, HEUTE), _programm(18, HEUTE, zeit="18:00")]))
    d = _laden(client, _App([_programm(18, HEUTE, zeit="18:00")]))
    assert [p["app_id"] for p in d["programme"]] == [18]


def test_kein_programm_am_tag(client):
    d = _laden(client, _App([_programm(17, "2000-01-01")]))
    assert d["programm"] is None and d["oeffnen"] is False


def test_pdf_von_hand_am_selben_tag_hat_vorrang(client):
    with patch("chor_programm.zeilen_aus_pdf", return_value=["Chor: Eins (A)"]):
        assert client.post("/api/anzeige/programme",
                           files={"datei": ("p.pdf", b"%PDF-", "application/pdf")}).status_code == 200
    d = _laden(client, _App([_programm(17, HEUTE)]), auto=True)
    assert d["programm"]["app_id"] == 17          # zum Auswählen ist es da …
    assert (d["oeffnen"], d["vorrang"]) == (False, "pdf")   # … aber es wird nicht von selbst geöffnet


def test_ungueltiges_datum(client):
    assert client.post("/api/anzeige/programme/aus-app?datum=morgen").status_code == 422


@pytest.mark.asyncio
async def test_zeiger_gibt_der_automatik_das_ganze_programm_und_wird_gemerkt(client, db_session):
    from sqlalchemy import select
    from models import AnzeigeZeiger
    from routers import anzeige
    pid = _laden(client, _App([_programm(17, HEUTE)]))["programm"]["id"]
    dienst = _AudioDienst()
    with patch.object(anzeige.httpx, "AsyncClient", dienst):
        assert client.post("/api/anzeige/zeiger", json={"programm_id": pid, "index": 1}).json() == {"automatik": True}
    url, nutzlast = dienst.gesendet[0]
    assert url.endswith("/api/session/programm-vorgabe")
    assert nutzlast["kennung"] == "app-17@2026-12-04T18:22:10+01:00"
    assert nutzlast["zeiger"] == 2                    # zweiter Bildschirmpunkt = dritter im Programm
    assert [(e["typ"], e["index"]) for e in nutzlast["eintraege"]][:3] == [
        ("Chorlied", 0), ("Predigt", 1), ("Kinderchor", 2)]
    z = (await db_session.execute(select(AnzeigeZeiger))).scalars().all()
    assert [(x.index, x.app_programm_id, x.punkt_id) for x in z] == [(1, 17, 303)]


# ─── Rückmeldung nach der Aufnahme ───────────────────────────────────────────

async def _aufnahme_mit_schritten(db_session, pid):
    from models import AnzeigeZeiger, RecordingSession
    beginn = datetime.combine(date.today(), datetime.min.time()).replace(hour=10)
    s = RecordingSession(started_at=beginn, stopped_at=beginn + timedelta(minutes=50), wav_path="x.wav",
                         service_type="Sonntagmorgen", status="stopped")
    db_session.add(s)
    for minuten, index, punkt in ((-10, 0, 301), (12, 1, 303), (30, 2, 305)):
        db_session.add(AnzeigeZeiger(programm_id=pid, index=index, app_programm_id=17, punkt_id=punkt,
                                     am=beginn + timedelta(minutes=minuten)))
    await db_session.commit()
    return s


@pytest.mark.asyncio
async def test_rueckmeldung_nach_der_aufnahme(client, db_session):
    from sqlalchemy import select
    from models import AppRueckmeldung
    from routers import anzeige
    pid = _laden(client, _App([_programm(17, HEUTE)]))["programm"]["id"]
    s = await _aufnahme_mit_schritten(db_session, pid)
    assert await anzeige.rueckmeldung_vorbereiten(db_session, s.id) == 1
    dienst = _AudioDienst()
    with patch.object(anzeige.httpx, "AsyncClient", dienst):
        assert await anzeige.rueckmeldungen_senden(db_session) == 1
    url, nutzlast = dienst.gesendet[0]
    assert url.endswith("/api/online/programme/17/gespielt")
    assert nutzlast["quelle"] == app_programm.quelle(s.id, s.started_at)
    assert nutzlast["quelle"].startswith("akouo:")
    assert [p["id"] for p in nutzlast["punkte"]] == [301, 303, 305]
    # Idempotent: noch einmal vorbereiten legt keine zweite Zeile an und sendet nichts doppelt
    assert await anzeige.rueckmeldung_vorbereiten(db_session, s.id) == 1
    with patch.object(anzeige.httpx, "AsyncClient", dienst):
        assert await anzeige.rueckmeldungen_senden(db_session) == 0
    zeilen = (await db_session.execute(select(AppRueckmeldung))).scalars().all()
    assert [(z.status, z.versuche) for z in zeilen] == [("gesendet", 1)]


@pytest.mark.asyncio
async def test_rueckmeldung_bleibt_im_ausgang_bis_es_klappt(client, db_session):
    from sqlalchemy import select
    from models import AppRueckmeldung
    from routers import anzeige
    pid = _laden(client, _App([_programm(17, HEUTE)]))["programm"]["id"]
    s = await _aufnahme_mit_schritten(db_session, pid)
    await anzeige.rueckmeldung_vorbereiten(db_session, s.id)
    with patch.object(anzeige.httpx, "AsyncClient", _AudioDienst(status=None)):
        assert await anzeige.rueckmeldungen_senden(db_session) == 0
    with patch.object(anzeige.httpx, "AsyncClient", _AudioDienst(status=502)):
        assert await anzeige.rueckmeldungen_senden(db_session) == 0
    z = (await db_session.execute(select(AppRueckmeldung))).scalars().one()
    assert (z.status, z.versuche, z.fehler) == ("offen", 2, "HTTP 502")
    with patch.object(anzeige.httpx, "AsyncClient", _AudioDienst(status=422)):
        await anzeige.rueckmeldungen_senden(db_session)
    assert z.status == "abgelehnt"                      # unbekannte Punkte: nicht ewig wiederholen


@pytest.mark.asyncio
async def test_programm_eines_anderen_tages_wird_nicht_gemeldet(client, db_session):
    from routers import anzeige
    gestern = (date.today() - timedelta(days=3)).isoformat()
    from models import ChorProgramm
    db_session.add(ChorProgramm(name="alt", punkte="[]", herkunft="app", app_id=17,
                                datum=date.fromisoformat(gestern)))
    await db_session.commit()
    s = await _aufnahme_mit_schritten(db_session, 1)
    assert await anzeige.rueckmeldung_vorbereiten(db_session, s.id) == 0


@pytest.mark.asyncio
async def test_nach_aufnahme_laesst_den_stopp_nie_scheitern():
    from sqlalchemy.exc import OperationalError
    from routers import anzeige

    class _Kaputt:
        async def __aenter__(self):
            raise OperationalError("x", {}, Exception("keine Tabelle"))

        async def __aexit__(self, *a):
            return False

    with patch.object(anzeige, "AsyncSessionLocal", lambda: _Kaputt()):
        await anzeige.nach_aufnahme(1)          # wirft nicht


# ─── F8: Auswahl am Chorbildschirm ──────────────────────────────────────────

def _tag_iso(delta):
    return (date.today() + timedelta(days=delta)).isoformat()


class _AppBereich:
    """Die App mit von–bis; None = offline."""

    def __init__(self, programme):
        self.programme, self.bereiche = programme, []

    async def __call__(self, von, bis):
        self.bereiche.append((von, bis))
        if self.programme is None:
            return None
        return [p for p in self.programme if von.isoformat() <= p["datum"] <= bis.isoformat()]


def _auswahl(client, app=None, **params):
    from routers import anzeige
    with patch.object(anzeige, "_app_programme_bereich", app or _AppBereich([])):
        r = client.get("/api/anzeige/auswahl", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_f8_heute_oben_dann_kommende_vergangenes_im_archiv(client):
    app = _AppBereich([
        _programm(20, _tag_iso(3), zeit="10:00:00"),
        _programm(21, _tag_iso(0), zeit="18:00:00"),
        _programm(22, _tag_iso(0), zeit="09:30:00"),
        _programm(23, _tag_iso(20)),               # zu weit weg: wird nicht geholt
    ])
    d = _auswahl(client, app, holen="true")
    assert app.bereiche == [(date.today(), date.today() + timedelta(days=13))]
    assert [p["app_id"] for p in d["programme"]] == [22, 21, 20]
    assert [p["tag"] for p in d["programme"]] == [_tag_iso(0), _tag_iso(0), _tag_iso(3)]
    assert d["vorschlag"] in {p["id"] for p in d["programme"][:2]}
    assert (d["offline"], d["archiv"]) == (False, 0)

    # Ein Programm von gestern (aus einem früheren Abruf) landet im Archiv
    _laden_tag = _App([_programm(30, _tag_iso(-1))])
    from routers import anzeige
    with patch.object(anzeige, "_app_programme_holen", _laden_tag):
        assert client.post(f"/api/anzeige/programme/aus-app?datum={_tag_iso(-1)}").status_code == 200
    d = _auswahl(client)
    assert d["archiv"] == 1 and 30 not in [p["app_id"] for p in d["programme"]]
    a = _auswahl(client, archiv="true")
    assert [p["app_id"] for p in a["programme"]] == [30]


def test_f8_ohne_holen_fragt_die_app_nicht_und_offline_bleibt_der_stand(client):
    app = _AppBereich([_programm(40, _tag_iso(1))])
    _auswahl(client, app, holen="true")
    leer = _AppBereich(None)
    d = _auswahl(client, leer)
    assert leer.bereiche == [] and d["offline"] is None
    d = _auswahl(client, leer, holen="true")
    assert d["offline"] is True and [p["app_id"] for p in d["programme"]] == [40]


def test_f8_zurueckgezogenes_programm_wird_nicht_mehr_angeboten(client):
    app = _AppBereich([_programm(50, _tag_iso(2)), _programm(51, _tag_iso(2), zeit="18:00:00")])
    assert len(_auswahl(client, app, holen="true")["programme"]) == 2
    app.programme = [_programm(51, _tag_iso(2), zeit="18:00:00")]
    assert [p["app_id"] for p in _auswahl(client, app, holen="true")["programme"]] == [51]


def test_archiv_holt_vergangene_programme_aus_der_app(client):
    from routers import anzeige
    gefragt = []

    async def archiv(vor):
        gefragt.append(vor)
        return [_programm(60, _tag_iso(-2)), _programm(61, "2026-03-29")]

    with patch.object(anzeige, "_app_programme_archiv", archiv):
        a = client.get("/api/anzeige/auswahl", params={"archiv": "true", "holen": "true"}).json()
    assert gefragt == [date.today()]
    assert [p["app_id"] for p in a["programme"]] == [60, 61] and a["offline"] is False
    # gespeichert: auch ohne App im Archiv, aber nicht unter den kommenden
    assert [p["app_id"] for p in _auswahl(client, archiv="true")["programme"]] == [60, 61]
    assert _auswahl(client)["archiv"] == 2

    async def weg(vor):
        return None
    with patch.object(anzeige, "_app_programme_archiv", weg):
        a = client.get("/api/anzeige/auswahl", params={"archiv": "true", "holen": "true"}).json()
    assert a["offline"] is True and len(a["programme"]) == 2
