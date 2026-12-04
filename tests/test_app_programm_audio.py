"""Programme aus der Gemeinde-App, Seite des Audio-Dienstes: Anmelden, 401, Zeitlimit.

Die App ist mit httpx.MockTransport nachgespielt — keine echte Adresse, keine Zugangsdaten.
"""
import sys

import httpx
import pytest

sys.path.insert(0, "audio_service")

import app_programm  # noqa: E402


@pytest.fixture
def app(monkeypatch):
    """Eine nachgespielte App. `zustand` steuert, was sie antwortet."""
    zustand = {"anmeldungen": 0, "gueltig": None, "anfragen": [], "fehler": None}

    def antwort(request: httpx.Request) -> httpx.Response:
        if zustand["fehler"]:
            raise zustand["fehler"]
        if request.url.path == "/api/auth/login/":
            zustand["anmeldungen"] += 1
            zustand["gueltig"] = f"t{zustand['anmeldungen']}"
            return httpx.Response(200, json={"access": zustand["gueltig"]})
        zustand["anfragen"].append(request)
        if request.headers.get("Authorization") != f"Bearer {zustand['gueltig']}":
            return httpx.Response(401, json={"detail": "abgelaufen"})
        if request.method == "GET":
            return httpx.Response(200, json={"programme": [{"id": 17, "datum": "2026-12-06", "punkte": []}]})
        return httpx.Response(200, json={"ok": True, "gespielt": 2})

    echter = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **k: echter(transport=httpx.MockTransport(antwort), **k))
    monkeypatch.setattr(app_programm.config, "online_api_url", "https://app.test/")
    monkeypatch.setattr(app_programm.config, "online_api_email", "tontechnik@example.org")
    monkeypatch.setattr(app_programm.config, "online_api_passwort", "geheim")
    monkeypatch.setattr(app_programm, "_token", None)
    return zustand


def test_programme_holen_mit_datum_und_gemerktem_token(app):
    assert app_programm.programme_holen("2026-12-06")[0]["id"] == 17
    assert app_programm.programme_holen("2026-12-06")[0]["id"] == 17
    assert app["anmeldungen"] == 1                       # Token wird behalten
    r = app["anfragen"][0]
    assert r.url.path == "/api/conductor/akouo/programme/"
    assert r.url.params["datum"] == "2026-12-06"


def test_abgelaufenes_token_wird_einmal_erneuert(app):
    app_programm.programme_holen()
    app["gueltig"] = "neu-beim-server"                   # Token beim Server abgelaufen
    assert app_programm.programme_holen()[0]["id"] == 17
    assert app["anmeldungen"] == 2


def test_rueckmeldung_geht_an_den_punkt_des_programms(app):
    nutzlast = {"quelle": "akouo:x", "punkte": [{"id": 301, "zeit": "2026-12-06T10:03:12+01:00"}]}
    assert app_programm.gespielt_melden(17, nutzlast) == {"ok": True, "gespielt": 2}
    r = app["anfragen"][-1]
    assert (r.method, r.url.path) == ("POST", "/api/conductor/akouo/programme/17/gespielt/")


def test_zeitlimit_und_offline_werfen_httpx_fehler(app):
    app["fehler"] = httpx.ConnectTimeout("zu langsam")
    with pytest.raises(httpx.HTTPError):
        app_programm.programme_holen()


def test_kaputte_antwort_ist_ein_valueerror(app, monkeypatch):
    monkeypatch.setattr(app_programm, "_anfrage", lambda *a, **k: httpx.Response(200, json={"x": 1}))
    with pytest.raises(ValueError):
        app_programm.programme_holen()


def test_endpunkt_ohne_einrichtung_409_und_offline_502(app, monkeypatch):
    from fastapi.testclient import TestClient
    import main as audio_main
    # Das config, das online.app_eingerichtet() wirklich liest (siehe test_online_audio)
    cfg = audio_main.online_modul.config
    monkeypatch.setattr(cfg, "online_api_url", "")
    c = TestClient(audio_main.app)
    assert c.get("/api/online/programme", params={"datum": "2026-12-06"}).status_code == 409
    monkeypatch.setattr(cfg, "online_api_url", "https://app.test")
    monkeypatch.setattr(cfg, "online_api_email", "tontechnik@example.org")
    monkeypatch.setattr(cfg, "online_api_passwort", "geheim")

    def offline(*a, **k):
        raise httpx.ConnectError("offline")
    monkeypatch.setattr(audio_main.app_programm_modul, "programme_holen", offline)
    assert c.get("/api/online/programme").status_code == 502


def test_programme_holen_fuer_einen_zeitraum(app):
    app_programm.programme_holen(von="2026-12-04", bis="2026-12-17")
    r = app["anfragen"][-1]
    assert (r.url.params["von"], r.url.params["bis"]) == ("2026-12-04", "2026-12-17")
    assert "datum" not in r.url.params


def test_programme_holen_fuers_archiv(app):
    app_programm.programme_holen(vor="2026-12-04", anzahl=300)
    r = app["anfragen"][-1]
    assert (r.url.params["vor"], r.url.params["anzahl"]) == ("2026-12-04", "300")
