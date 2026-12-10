"""Programme aus der Gemeinde-App holen und zurückmelden, was davon dran war.

Die Dirigenten (Chor, Orchester, Kinderchor) tragen ihr Programm für den nächsten
Gottesdienst in der Gemeinde-App ein. Akouo holt die veröffentlichten Programme eines Tages
und meldet nach dem Gottesdienst, welche Punkte wirklich auf dem Chorbildschirm standen.

Hier nur die beiden Anfragen. Die Zugangsdaten hat dieser Dienst (audio_service/.env,
ONLINE_*), deshalb fragt die API über ihn an — wie beim Kalender. Was aus der Antwort
wird (Anzeige, Automatik, Zwischenspeicher), entscheidet die API (api/app_programm.py).

Das Token wird über die Anfragen hinweg behalten: Der Chorbildschirm fragt am Gottesdienst-
tag alle fünf Minuten nach, und dafür jedes Mal neu anzumelden wäre unnötig. Läuft es ab
(401), wird einmal neu angemeldet und die Anfrage wiederholt.
"""
from __future__ import annotations

import logging
import threading
from typing import Optional

import httpx

from config import config

log = logging.getLogger(__name__)

ZEITLIMIT_S = 10.0
PFAD = "/api/conductor/akouo/programme/"

_token: Optional[str] = None
_sperre = threading.Lock()


def _anmelden(client: httpx.Client) -> str:
    r = client.post("/api/auth/login/", json={"email": config.online_api_email,
                                              "password": config.online_api_passwort})
    r.raise_for_status()
    token = r.json().get("access")
    if not token:
        raise RuntimeError("Anmeldung an der Gemeinde-App ohne Token")
    return token


def _anfrage(methode: str, pfad: str, **kwargs) -> httpx.Response:
    """Eine Anfrage mit gemerktem Token; bei 401 einmal neu anmelden und wiederholen.

    Wirft httpx.HTTPError (auch für 4xx/5xx nach dem Wiederholen) oder RuntimeError."""
    global _token
    with httpx.Client(base_url=config.online_api_url.rstrip("/"), timeout=ZEITLIMIT_S) as client:
        for versuch in range(2):
            with _sperre:
                if _token is None:
                    _token = _anmelden(client)
                token = _token
            r = client.request(methode, pfad, headers={"Authorization": f"Bearer {token}"}, **kwargs)
            if r.status_code == 401 and versuch == 0:
                with _sperre:
                    if _token == token:
                        _token = None          # abgelaufen — beim zweiten Durchgang neu
                continue
            r.raise_for_status()
            return r
    raise RuntimeError("Gemeinde-App lehnt die Anmeldung ab")      # pragma: no cover


def programme_holen(datum: Optional[str] = None, von: Optional[str] = None,
                    bis: Optional[str] = None, vor: Optional[str] = None,
                    anzahl: Optional[int] = None) -> list[dict]:
    """Die veröffentlichten Programme eines Tages (ISO-Datum; ohne: heute laut App), eines
    Zeitraums von–bis (die App erlaubt höchstens 14 Tage) oder fürs Archiv die letzten
    `anzahl` vor dem Tag `vor`."""
    if vor:
        params = {"vor": vor, **({"anzahl": anzahl} if anzahl else {})}
    else:
        params = {"von": von, "bis": bis} if von and bis else {"datum": datum} if datum else {}
    daten = _anfrage("GET", PFAD, params=params).json()
    programme = daten.get("programme") if isinstance(daten, dict) else None
    if not isinstance(programme, list):
        raise ValueError("Antwort der Gemeinde-App ohne 'programme'")
    return programme


KONFERENZ = "/api/technik/konferenz/akouo/"


def konferenz_holen() -> dict:
    """Konferenz-Zeiten und offener Start/Stopp-Befehl aus dem Tontechnik-Menü der App."""
    daten = _anfrage("GET", KONFERENZ).json()
    if not isinstance(daten, dict) or "version" not in daten:
        raise ValueError("Antwort der Gemeinde-App ohne 'version'")
    return daten


def konferenz_melden(nutzlast: dict) -> dict:
    """Welchen Stand Akouo übernommen und welchen Befehl es ausgeführt hat."""
    return _anfrage("POST", KONFERENZ, json=nutzlast).json()


def gespielt_melden(programm_id: int, nutzlast: dict) -> dict:
    """Welche Punkte dran waren. Die App ersetzt die Liste je `quelle` — mehrfach senden schadet nicht."""
    return _anfrage("POST", f"{PFAD}{int(programm_id)}/gespielt/", json=nutzlast).json()
