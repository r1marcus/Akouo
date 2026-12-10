"""Konferenz-Zeiten und Fernstart aus der Gemeinde-App — alles nachgebaut, kein Netz."""
import os
import sys
from datetime import datetime

import httpx
import pytest

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
_pfad = os.path.join(os.path.dirname(__file__), "..", "api")
if _pfad not in sys.path:
    sys.path.insert(0, _pfad)

konferenz = konferenz_app = None


@pytest.fixture(autouse=True)
def module(monkeypatch):
    global konferenz, konferenz_app
    import konferenz as k
    import konferenz_app as ka
    konferenz, konferenz_app = k, ka
    gespeichert = {"cfg": {"url": "https://quelle.test/live", "aktiv": True,
                           "fenster": [{"von": "2026-12-20T10:00", "bis": "2026-12-20T11:00"}]}}

    async def lesen(db):
        return dict(gespeichert["cfg"])

    async def speichern(db, cfg):
        gespeichert["cfg"] = cfg

    class DB:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(k, "lesen", lesen)
    monkeypatch.setattr(k, "speichern", speichern)
    monkeypatch.setattr(ka, "AsyncSessionLocal", DB)
    monkeypatch.setattr(k, "hand", None)
    return gespeichert


def test_zusammenfuehren_ersetzt_nur_app_fenster():
    cfg = {"fenster": [{"von": "2026-12-20T10:00", "bis": "2026-12-20T11:00"},
                       {"von": "2026-12-13T09:30", "bis": "2026-12-13T12:00"},
                       {"von": "2026-12-06T09:30", "bis": "2026-12-06T12:00", "quelle": "app"}]}
    neu = konferenz_app.zusammenfuehren(cfg, [{"von": "2026-12-13T09:30", "bis": "2026-12-13T12:00"}])
    assert neu == [{"von": "2026-12-13T09:30", "bis": "2026-12-13T12:00", "quelle": "app"},
                   {"von": "2026-12-20T10:00", "bis": "2026-12-20T11:00"}]


@pytest.mark.asyncio
async def test_takt_uebernimmt_startet_und_meldet(module, monkeypatch):
    gesendet = {}

    def antwort(request):
        pfad = request.url.path
        if pfad == "/api/online/konferenz" and request.method == "GET":
            return httpx.Response(200, json={"version": 4, "befehl": {"nr": 2, "art": "start"},
                                             "fenster": [{"id": 1, "von": "2026-12-13T09:30",
                                                          "bis": "2026-12-13T12:00"}]})
        if pfad == "/api/online/konferenz":
            gesendet.update(httpx.Response(200, content=request.content).json())
            return httpx.Response(200, json={"ok": True})
        if pfad == "/api/konferenz/status":
            return httpx.Response(200, json={"soll": False, "laeuft": False})
        if pfad == "/api/konferenz/start":
            return httpx.Response(200, json={"soll": True, "laeuft": True, "quelle": "https://quelle.test/live"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(antwort), base_url="http://audio") as c:
        monkeypatch.setattr(konferenz_app, "AUDIO", "")
        monkeypatch.setattr(konferenz, "AUDIO_SERVICE_URL", "")
        meldung = await konferenz_app.takt(c, datetime(2026, 12, 10, 8, 0))
    fenster = module["cfg"]["fenster"]
    assert {"von": "2026-12-13T09:30", "bis": "2026-12-13T12:00", "quelle": "app"} in fenster
    assert {"von": "2026-12-20T10:00", "bis": "2026-12-20T11:00"} in fenster          # eigenes bleibt
    assert konferenz.hand is not None and konferenz.hand["an"] is True                 # von Hand gestartet
    assert (gesendet["version"], gesendet["befehl_nr"]) == (4, 2)
    assert gesendet["status"]["laeuft"] is True and gesendet["status"]["von_hand"] is True
    assert meldung == gesendet
