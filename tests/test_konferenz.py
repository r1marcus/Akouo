"""Konferenz-Weiterleitung: Zeitfenster, Handsteuerung und der Abgleich mit dem Audio-Dienst.

Adressen sind ausgedacht (example.invalid) — keine echten Streams, keine Zugangsdaten.
"""
import os
import sys
from datetime import datetime

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
_pfad = os.path.join(os.path.dirname(__file__), "..", "api")
if _pfad not in sys.path:
    sys.path.insert(0, _pfad)

import konferenz  # noqa: E402

URL = "https://example.invalid/konferenz.mp3"
CFG = {"url": URL, "aktiv": True, "fenster": [{"von": "2026-12-12T09:30", "bis": "2026-12-12T12:00"}]}
DRIN, DRAUSSEN = datetime(2026, 12, 12, 10, 0), datetime(2026, 12, 12, 13, 0)


@pytest.fixture(autouse=True)
def ohne_hand(monkeypatch):
    monkeypatch.setattr(konferenz, "hand", None)


def test_pruefen():
    cfg = konferenz.pruefen({"url": f" {URL} ", "fenster": [
        {"von": "2026-12-13T09:00", "bis": "2026-12-13T10:00"}, {"von": "2026-12-12T09:30", "bis": "2026-12-12T12:00"}]})
    assert cfg["url"] == URL and cfg["aktiv"] is True
    # Ausschalten geht nicht mehr — automatisch weiterleiten ist immer an
    assert konferenz.pruefen({"url": URL, "aktiv": False})["aktiv"] is True
    assert [f["von"] for f in cfg["fenster"]] == ["2026-12-12T09:30", "2026-12-13T09:00"]   # sortiert
    assert konferenz.pruefen({"url": "live.example.org"})["url"] == "https://live.example.org"
    for falsch in ({"url": "ftp://x"}, {"fenster": [{"von": "morgen", "bis": "x"}]},
                   {"fenster": [{"von": "2026-12-12T10:00", "bis": "2026-12-12T09:00"}]}):
        with pytest.raises(ValueError):
            konferenz.pruefen(falsch)


def test_fenster_und_plan():
    assert konferenz.soll_laufen(CFG, DRIN, None) is True
    assert konferenz.soll_laufen(CFG, DRAUSSEN, None) is False
    assert konferenz.soll_laufen({**CFG, "aktiv": False}, DRIN, None) is False
    assert konferenz.soll_laufen({**CFG, "url": ""}, DRIN, None) is False
    assert konferenz.naechstes(CFG, datetime(2026, 12, 11))["von"] == "2026-12-12T09:30"
    assert konferenz.naechstes(CFG, DRAUSSEN) is None


def test_von_hand_gilt_bis_sich_das_fenster_aendert():
    konferenz.hand_setzen(CFG, False, DRIN)                    # mitten im Fenster gestoppt
    assert konferenz.soll_laufen(CFG, DRIN, konferenz.hand) is False
    konferenz.hand_pruefen(CFG, DRAUSSEN)                       # Fenster vorbei: Plan gilt wieder
    assert konferenz.hand is None
    konferenz.hand_setzen(CFG, True, DRAUSSEN)                  # außerhalb gestartet
    assert konferenz.soll_laufen(CFG, DRAUSSEN, konferenz.hand) is True


class _Antwort:
    def __init__(self, daten):
        self.status_code, self._daten = 200, daten

    def json(self):
        return self._daten


class _Audio:
    def __init__(self, status):
        self.zustand, self.anfragen = status, []

    async def get(self, url, **kw):
        return _Antwort(self.zustand)

    async def post(self, url, json=None, **kw):
        self.anfragen.append((url.rsplit("/", 1)[-1], json))
        self.zustand = {"soll": url.endswith("start"), "quelle": (json or {}).get("quelle")}
        return _Antwort(self.zustand)


@pytest.mark.asyncio
async def test_abgleich_startet_im_fenster_stoppt_danach_und_folgt_der_adresse():
    audio = _Audio({"soll": False, "quelle": None})
    await konferenz.abgleichen(audio, CFG, DRIN)
    assert audio.anfragen == [("start", {"quelle": URL})]
    await konferenz.abgleichen(audio, CFG, DRIN)                # läuft schon: nichts
    assert len(audio.anfragen) == 1
    neu = {**CFG, "url": "https://example.invalid/andere.mp3"}
    await konferenz.abgleichen(audio, neu, DRIN)                # Adresse geändert: neu starten
    assert audio.anfragen[-1] == ("start", {"quelle": neu["url"]})
    await konferenz.abgleichen(audio, neu, DRAUSSEN)
    assert audio.anfragen[-1] == ("stop", None)


def test_zugangsdaten_werden_zum_vergleich_entfernt():
    assert konferenz.ohne_zugang("https://nutzer:geheim@example.invalid/a.mp3") == "https://example.invalid/a.mp3"


# ─── Seite und Schnittstellen ────────────────────────────────────────────────

@pytest.fixture
def client():
    import pytest_asyncio  # noqa: F401
    from fastapi.testclient import TestClient
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from database import get_db
    from main import app
    from models import Base
    import asyncio

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    async def anlegen():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(anlegen())
    fabrik = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def override():
        async with fabrik() as s:
            yield s
    app.dependency_overrides[get_db] = override
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def test_seite_und_einstellungen(client, monkeypatch):
    async def ohne_audio(client, cfg, jetzt):
        return None
    monkeypatch.setattr(konferenz, "abgleichen", ohne_audio)
    assert "konferenzSeite()" in client.get("/konferenz").text
    # Ohne Einstellung gilt die Standardadresse — „Jetzt Konferenz übertragen“ geht sofort
    monkeypatch.setattr(konferenz, "STANDARD_URL", "https://live.example.org")
    assert client.get("/api/konferenz/einstellungen").json() == {
        "url": "https://live.example.org", "aktiv": True, "fenster": []}
    r = client.put("/api/konferenz/einstellungen", json={"url": URL, "aktiv": True, "fenster": CFG["fenster"]})
    assert r.status_code == 200 and r.json()["url"] == URL
    assert client.get("/api/konferenz/einstellungen").json()["fenster"] == CFG["fenster"]
    assert client.put("/api/konferenz/einstellungen", json={"url": "ftp://x"}).status_code == 422


def test_navigation_weitere():
    from vorlagen import templates
    html = templates.env.get_template("partials/navigation.html").render(path="/konferenz")
    for ziel in ("/tontechnik-liedanzeige", "/konferenz", "/archiv", "/settings", "/checkliste"):
        assert f'href="{ziel}"' in html
    # Kein Schnellstart im Menü „Weitere“ — gestartet wird auf der Konferenz-Seite
    assert "Weitere" in html and "/api/konferenz/start" not in html


def test_speichern_mit_laufendem_fenster_startet_auch_nach_handstopp(client, monkeypatch):
    """Beginn schon vorbei, Ende in der Zukunft: Speichern startet sofort — auch wenn
    vorher jemand von Hand „Übertragung beenden“ gedrückt hat."""
    from datetime import timedelta
    gerufen = []

    async def merken(client_, cfg, jetzt):
        gerufen.append(konferenz.soll_laufen(cfg, jetzt, konferenz.hand))
        return None
    monkeypatch.setattr(konferenz, "abgleichen", merken)
    jetzt = datetime.now().replace(second=0, microsecond=0)
    fenster = [{"von": (jetzt - timedelta(minutes=30)).isoformat(timespec="minutes"),
                "bis": (jetzt + timedelta(hours=1)).isoformat(timespec="minutes")}]
    cfg = {"url": URL, "aktiv": True, "fenster": fenster}
    konferenz.hand_setzen(cfg, False, jetzt)          # von Hand gestoppt, mitten im Fenster
    assert konferenz.soll_laufen(cfg, jetzt, konferenz.hand) is False
    r = client.put("/api/konferenz/einstellungen", json=cfg)
    assert r.status_code == 200
    assert konferenz.hand is None and gerufen == [True]
