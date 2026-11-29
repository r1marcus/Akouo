"""Nach dem Stopp: die Vermeldungen von selbst suchen und als Entwürfe in die App schicken.

Bis November 2026 wurden Vermeldungen nur gelesen, wenn der Tontechniker einen Track
„Vermeldungen“ gesetzt hatte — am 8. November abends kamen sie nach dem letzten Chorlied,
ohne Marker, und niemand las sie. Jetzt sucht Akouo nach jeder Aufnahme im Hintergrund:

- hinter dem Ende der **letzten Predigt** bis zum Aufnahmeende, mit 30 s Polster davor;
- gibt es keine Predigt, hinter dem letzten Beitrag, der exportiert wird;
- dazu in jedem Track „Vermeldungen“, ebenfalls mit Polster — am 6. November schnitt der
  Marker mitten in den Satz, und das Datum fehlte.

Steht dort nichts, wurde vor den Vermeldungen gestoppt — dann gibt es eben keine, das ist
kein Fehler. Gefunden und eingereicht wird im Audio-Dienst (audio_service/vermeldungen.py),
bestätigt in der Gemeinde-App von Admins. Hier steht nur, wo gesucht wird, und der Stand
(`VermeldungStand`), den die Segmentliste als Info zeigt.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from typing import Callable, Optional

import httpx

log = logging.getLogger(__name__)

AUDIO_SERVICE_URL = os.environ.get("AUDIO_SERVICE_URL", "http://127.0.0.1:8001")
# Nach dem Stopp von selbst suchen. Die Tests schalten es ab (Makefile), damit kein
# Hintergrundlauf eine fremde Datenbank anfasst.
AUTOMATISCH = os.environ.get("VERMELDUNGEN_AUTO", "1") != "0"

VERMELDUNG_TYPEN = ("Vermeldungen",)
# Geht nie als Audio hinaus — kein NAS, keine Station, keine Aufnahme in der App. Gegenstück
# im Audio-Dienst: NIE_EXPORTIEREN in audio_service/main.py.
NIE_EXPORTIEREN = VERMELDUNG_TYPEN
ANKER = "Predigt"
POLSTER_S = 30.0
OFFEN_S = 600.0              # ein Vermeldungen-Track ohne Ende: so lange gilt er
BIS_ENDE = 10_000_000.0      # "bis zum Aufnahmeende" — der Audio-Dienst liest, was da ist
ZEITLIMIT_S = 1800.0         # zwei Stunden Gottesdienst ohne Predigt: Check je Minute
HAENGT_NACH = timedelta(minutes=45)

_laufend: set[int] = set()
_aufgaben: set[asyncio.Task] = set()


def nie_exportieren(marker_type: Optional[str]) -> bool:
    return marker_type in NIE_EXPORTIEREN


def _kanten(m) -> tuple[float, Optional[float]]:
    start = float(m.placed_at_ts) + float(m.start_nudge or 0)
    ende = float(m.ended_at_ts) + float(m.end_nudge or 0) if m.ended_at_ts is not None else None
    return start, ende


def _ergaenzt(m) -> bool:
    return getattr(m, "quelle", None) == "luecke_auto"


def bereiche(marker: list, exportierbar: Callable[[str], bool]) -> list[dict]:
    """Wo gesucht wird: [{"von", "bis", "grund"}], Sekunden ab Aufnahmebeginn.

    Von der Automatik ergänzte Tracks (quelle luecke_auto, api/ergaenzen.py) zählen für den
    Anker nicht: Sie sind ungeprüft, und eine als „Predigt“ verkannte Vermeldung schöbe den
    Suchbereich hinter die Vermeldungen. Außerdem laufen Suche und Ergänzen nach dem Stopp
    gleichzeitig — mit ihnen hinge das Ergebnis davon ab, wer zuerst fertig ist. Ein
    ergänzter Track „Vermeldungen“ erweitert die Suche dagegen, schaden kann er dort nicht."""
    liste = sorted(((m.marker_type, *_kanten(m)) for m in marker if not _ergaenzt(m)),
                   key=lambda x: x[1])

    def ende_von(i: int) -> float:
        typ, start, ende = liste[i]
        if ende is not None:
            return ende
        # Ohne Ende reicht ein Track bis zum nächsten — der letzte bis zum Aufnahmeende,
        # dann wird ab seinem Anfang gesucht
        return liste[i + 1][1] if i + 1 < len(liste) else start

    anker = [i for i, (typ, _, _) in enumerate(liste) if typ == ANKER]
    if not anker:
        anker = [i for i, (typ, _, _) in enumerate(liste)
                 if exportierbar(typ) and not nie_exportieren(typ)]
    von = max(0.0, ende_von(anker[-1]) - POLSTER_S) if anker else 0.0
    ergebnis = [{"von": round(von, 2), "bis": BIS_ENDE, "grund": "nachlauf"}]
    for typ, start, ende in sorted(((m.marker_type, *_kanten(m)) for m in marker),
                                   key=lambda x: x[1]):
        if typ in VERMELDUNG_TYPEN:
            bis = ende if ende is not None else start + OFFEN_S
            ergebnis.append({"von": round(max(0.0, start - POLSTER_S), 2),
                             "bis": round(bis + POLSTER_S, 2), "grund": "marker"})
    return ergebnis


def quelle(session) -> dict:
    """Bezug zur Aufnahme für die App (Schnittstelle: docs/vermeldungen-schnittstelle.md)."""
    beginn = session.started_at or datetime.now()
    return {"system": "akouo", "session": session.id, "datum": beginn.date().isoformat(),
            "beginn": beginn.isoformat(timespec="seconds"),
            "gottesdienst": session.service_type or "", "thema": session.thema or "",
            "tageszeit": "morgens" if beginn.hour < 13 else "abends"}


def antwort(stand) -> dict:
    """Der Stand für die Info-Karte in der Segmentliste."""
    if stand is None:
        return {"status": "offen", "anzahl": 0, "neu": 0, "schon_bekannt": 0,
                "pruefen_url": None, "fehler": None, "arten": {}}
    status = stand.status
    if status == "suche" and stand.am and datetime.now() - stand.am > HAENGT_NACH:
        status = "fehler"            # Dienst neu gestartet, während gesucht wurde
    eintraege = json.loads(stand.eintraege or "[]")
    erg = json.loads(stand.ergebnis or "{}") or {}
    if not isinstance(erg, dict):    # Stand aus der Zeit vor November 2026
        erg = {}
    app = (erg.get("app") or {}).get("eintraege") or []
    arten: dict[str, int] = {}
    for e in eintraege:
        arten[e.get("art", "")] = arten.get(e.get("art", ""), 0) + 1
    return {
        "status": status, "anzahl": len(eintraege),
        "neu": sum(1 for a in app if a.get("status") == "neu"),
        "schon_bekannt": sum(1 for a in app if a.get("status") in ("vorhanden", "erledigt")),
        "pruefen_url": erg.get("pruefen_url"),
        "fehler": erg.get("fehler") or ("unterbrochen" if status == "fehler" and stand.status == "suche" else None),
        "arten": arten,
    }


async def suchen(session_id: int, sessionmaker=None) -> Optional[dict]:
    """Ein Suchlauf, bis zum Ende. Schreibt den Stand vorher und nachher."""
    from sqlalchemy import select

    import typen
    from database import AsyncSessionLocal
    from models import Marker, RecordingSession, VermeldungStand

    sessionmaker = sessionmaker or AsyncSessionLocal
    async with sessionmaker() as db:
        s = await db.get(RecordingSession, session_id)
        if s is None or not s.wav_path:
            return None
        marker = (await db.execute(select(Marker).where(Marker.session_id == session_id))).scalars().all()
        stand = await db.get(VermeldungStand, session_id) or VermeldungStand(session_id=session_id)
        stand.status, stand.eintraege, stand.ergebnis, stand.am = "suche", "[]", None, datetime.now()
        db.add(stand)
        await db.commit()

        nutzlast = {"wav_path": s.wav_path, "bereiche": bereiche(marker, typen.exportieren),
                    "datum": (s.started_at or datetime.now()).date().isoformat(),
                    "quelle": quelle(s), "senden": True}
        ergebnis: dict = {"bereiche": nutzlast["bereiche"]}
        try:
            async with httpx.AsyncClient(timeout=ZEITLIMIT_S) as client:
                r = await client.post(f"{AUDIO_SERVICE_URL}/api/session/vermeldungen/suchen", json=nutzlast)
            if r.status_code == 200:
                daten = r.json()
                stand.status = daten.get("status", "keine")
                stand.eintraege = json.dumps(daten.get("eintraege", []), ensure_ascii=False)
                ergebnis.update({k: daten.get(k) for k in ("pruefen_url", "app", "bloecke")})
            else:
                try:
                    detail = r.json().get("detail")
                except ValueError:
                    detail = None
                stand.status, ergebnis["fehler"] = "fehler", str(detail or f"HTTP {r.status_code}")[:200]
        except httpx.HTTPError as e:
            stand.status, ergebnis["fehler"] = "fehler", f"Audio-Dienst: {type(e).__name__}"
        stand.ergebnis = json.dumps(ergebnis, ensure_ascii=False)
        stand.am = datetime.now()
        await db.commit()
        log.info("Vermeldungen Session %s: %s", session_id, stand.status)
        return antwort(stand)


async def _sicher(session_id: int) -> None:
    try:
        await suchen(session_id)
    except Exception:            # Hintergrund: ein Fehler darf nichts mitreißen, muss aber ins Log
        log.exception("Vermeldungen Session %s: Suche abgebrochen", session_id)
    finally:
        _laufend.discard(session_id)


def im_hintergrund(session_id: int) -> bool:
    """Startet die Suche, ohne auf sie zu warten. False, wenn sie für diese Session schon läuft."""
    if session_id in _laufend:
        return False
    _laufend.add(session_id)
    aufgabe = asyncio.get_running_loop().create_task(_sicher(session_id))
    _aufgaben.add(aufgabe)              # sonst räumt der Garbage Collector sie ab
    aufgabe.add_done_callback(_aufgaben.discard)
    return True


def laeuft(session_id: int) -> bool:
    return session_id in _laufend
