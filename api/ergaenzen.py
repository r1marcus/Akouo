"""Was die Automatik beiträgt, wenn sie ausgeschaltet ist: Vorschlag und Lückenfüller.

Seit November läuft die Erkennung bei jeder Aufnahme mit, auch ohne Automodus — im
Schatten: Sie setzt dann keine Marker, liefert aber zweierlei.

1. **Den Vorschlag beim Track-Start.** Wer „Track starten" drückt und dann den Typ
   wählt, bekommt oben einen breiten Knopf mit der Einschätzung der Automatik für genau
   diesen Track. Ohne Einschätzung gilt der nächste Punkt aus der Gottesdienst-Vorlage.

2. **Lücken nach dem Stopp.** Wurde von Hand markiert, fehlt im Ablauf alles, was niemand
   markiert hat — Gebet, Gemeindegesang, Ansagen. Nach dem Stopp erkennt die Automatik die
   ganze Aufnahme und trägt diese Bereiche als Tracks nach, Herkunft `luecke_auto`.

Die Regeln für `luecke_auto` sind hart, weil die Tracks ungeprüft sind:

* **Nie exportiert** — weder NAS noch CopyCenter noch Gemeinde-App. Geprüft in der API
  (routers/segments.export_segment) *und* im Audio-Dienst, der die Datei hochlädt.
* **Hand-Tracks bleiben, wie sie sind.** Ergänzt wird nur, wo kein Hand-Track liegt; nichts
  wird verschoben, und ein Track ohne Ende wird durch einen ergänzten nicht verkürzt.
* **Bestätigt ein Mensch den Typ** (oder ändert ihn), wird daraus ein Hand-Track und er geht
  normal in den Export.
* Die Herkunft bleibt in `markers.quelle` stehen — fürs spätere Nachtrainieren.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import timedelta
from typing import Iterable, Optional

import httpx
from sqlalchemy import select
from sqlalchemy import delete as sa_delete

import einstellungen
import session_dokument
from database import AsyncSessionLocal
from models import (AutoMarker, Marker, MarkerLuecke, OnlineAblage, RecordingSession,
                    SegmentExport, SegmentInsight)

_log = logging.getLogger(__name__)

AUDIO_SERVICE_URL = os.environ.get("AUDIO_SERVICE_URL", "http://127.0.0.1:8001")

QUELLE_HAND = "hand"
QUELLE_AUTOMATIK = "automatik"
QUELLE_LUECKE = "luecke_auto"

# Kürzer wird kein ergänzter Track — dieselbe Mindestlänge wie bei der Automatik sonst.
# Ein Rest von drei Sekunden zwischen zwei Hand-Tracks ist ein Umbau, kein Beitrag.
MIN_LUECKE_S = 10.0

# So weit vor dem Marker darf der Beitrag der Automatik beginnen und trotzdem „dieser
# Track" sein — wer drückt, während der Chor schon steht, war ein paar Sekunden zu spät.
VORSCHLAG_VORLAUF_S = 30.0


def gesperrt(marker: Marker) -> bool:
    """Ein ergänzter, noch nicht bestätigter Track: geht nirgendwohin hinaus."""
    return (marker.quelle or QUELLE_HAND) == QUELLE_LUECKE


# ─── Vorschlag beim Track-Start ─────────────────────────────────────────────

def vorschlag(beitraege: Iterable[dict], track_start_s: float,
              gueltig: Optional[set] = None) -> Optional[str]:
    """Wofür hält die Automatik den Track, der bei `track_start_s` begonnen hat?

    Der früheste erkannte Beitrag, der frühestens kurz vor dem Track beginnt und nicht
    schon vor ihm zu Ende war. Ein Beitrag, der lange vorher anfing, ist der vorige — die
    Automatik braucht 45 s Ton, bis sie einen neuen anlegt, so lange gibt es keinen
    Vorschlag von ihr.
    """
    kandidaten = []
    for b in beitraege or []:
        typ = b.get("typ")
        if not typ or typ in ("?", "Unbenannt"):
            continue
        if gueltig is not None and typ not in gueltig:
            continue
        start = float(b.get("start_s") or 0.0)
        ende = b.get("ende_s")
        if start < track_start_s - VORSCHLAG_VORLAUF_S:
            continue
        if ende is not None and float(ende) <= track_start_s:
            continue
        kandidaten.append((start, typ))
    return min(kandidaten)[1] if kandidaten else None


# ─── Freie Bereiche ─────────────────────────────────────────────────────────

def freie_stuecke(von: float, bis: float, belegt: Iterable[tuple[float, float]],
                  min_s: float = MIN_LUECKE_S) -> list[tuple[float, float]]:
    """Was von [von, bis] übrig bleibt, wenn man alle belegten Bereiche herausnimmt.

    Stücke unter `min_s` fallen weg. Rein rechnerisch, damit die Regel „nie in einen
    Hand-Track hinein" ohne Datenbank prüfbar ist."""
    stuecke, pos = [], von
    for a, b in sorted((float(a), float(b)) for a, b in belegt if b > von and a < bis):
        if a > pos:
            stuecke.append((pos, min(a, bis)))
        pos = max(pos, b)
        if pos >= bis:
            break
    if pos < bis:
        stuecke.append((pos, bis))
    return [(round(a, 3), round(b, 3)) for a, b in stuecke if b - a >= min_s]


def beschneiden(von: float, bis: float,
                belegt: Iterable[tuple[float, float]]) -> tuple[float, float]:
    """Einen ergänzten Track von allen Hand-Tracks freihalten — das längste freie Stück.

    Für den Fall, dass ein Mensch einen Hand-Track nachträglich über einen ergänzten zieht:
    dann gilt der Hand-Track, und der ergänzte schrumpft. Liegt er ganz darunter, bleibt
    eine Länge von null."""
    stuecke = freie_stuecke(von, bis, belegt, min_s=0.0)
    if not stuecke:
        return von, von
    return max(stuecke, key=lambda s: s[1] - s[0])


# ─── Lücken füllen nach dem Stopp ───────────────────────────────────────────

_laufend: set[int] = set()


def laeuft(session_id: int) -> bool:
    """Wird für diese Aufnahme gerade ergänzt? Die Exportliste zeigt das an."""
    return session_id in _laufend


async def _erkennen(wav_path: str) -> list[dict]:
    """Die ganze Aufnahme erkennen lassen — derselbe Weg wie „Neu erkennen"."""
    async with httpx.AsyncClient(timeout=900.0) as client:
        r = await client.post(f"{AUDIO_SERVICE_URL}/api/session/neu-erkennen",
                              json={"wav_path": wav_path})
    if r.status_code != 200:
        raise RuntimeError(f"neu-erkennen antwortete {r.status_code}")
    return r.json().get("beitraege", [])


async def _ergaenzte_entfernen(db, session_id: int) -> int:
    """Frühere ergänzte Tracks dieser Aufnahme weg — sie werden neu berechnet."""
    alte = (await db.execute(select(Marker).where(
        Marker.session_id == session_id, Marker.quelle == QUELLE_LUECKE))).scalars().all()
    ids = [m.id for m in alte]
    if not ids:
        return 0
    for tabelle in (SegmentInsight, SegmentExport, MarkerLuecke, OnlineAblage, AutoMarker):
        await db.execute(sa_delete(tabelle).where(tabelle.marker_id.in_(ids)))
    for m in alte:
        await db.delete(m)
    await db.flush()
    return len(ids)


async def luecken_fuellen(session_id: int, db, beitraege: Optional[list] = None) -> int:
    """Bereiche ohne Hand-Track als ergänzte Tracks eintragen. Gibt die Anzahl zurück.

    `beitraege` sind die Beiträge der Automatik über die ganze Aufnahme; fehlen sie, wird
    der Audio-Dienst gefragt. Belegt ist, was ein Hand- oder Automatik-Marker abdeckt —
    nach derselben Rechnung wie beim Export, einschließlich eines Tracks ohne Ende, der bis
    zum nächsten reicht. Dorthin kommt nichts."""
    from routers.segments import _build_segments     # hier, sonst kreisen die Importe

    session = await db.get(RecordingSession, session_id)
    if session is None or not session.wav_path:
        return 0
    if beitraege is None:
        beitraege = await _erkennen(session.wav_path)

    await _ergaenzte_entfernen(db, session_id)
    belegt = [(s["start_seconds"], s["end_seconds"]) for s in await _build_segments(session, db)]

    neu = 0
    for b in beitraege:
        if b.get("ende_s") is None:
            continue
        typ = b.get("typ") if b.get("typ") not in (None, "?") else "Unbenannt"
        for von, bis in freie_stuecke(float(b["start_s"]), float(b["ende_s"]), belegt):
            db.add(Marker(
                session_id=session_id, marker_type=typ, quelle=QUELLE_LUECKE,
                placed_at_ts=von, ended_at_ts=bis,
                placed_at_wall=session.started_at + timedelta(seconds=von),
            ))
            belegt.append((von, bis))
            neu += 1
    await db.commit()
    await session_dokument.schreiben(session_id, db)
    return neu


async def soll_fuellen(db, session_id: int, automatik_an: bool) -> bool:
    """Nur nach einer Aufnahme im manuellen Modus und nur, wenn eingeschaltet.

    Hat der Automodus Marker gesetzt oder lief er beim Stopp, bleibt alles wie bisher."""
    if automatik_an:
        return False
    if not (await einstellungen.alle_lesen(db)).get("luecken_fuellen", True):
        return False
    automatik = (await db.execute(select(Marker.id).where(
        Marker.session_id == session_id, Marker.quelle == QUELLE_AUTOMATIK).limit(1))).first()
    return automatik is None


async def _im_hintergrund(session_id: int) -> None:
    _laufend.add(session_id)
    try:
        async with AsyncSessionLocal() as db:
            n = await luecken_fuellen(session_id, db)
        _log.info("Session %s: %d Lücken von der Automatik ergänzt", session_id, n)
    except Exception as fehler:     # noqa: BLE001 — eine Zugabe; der Stopp ist längst durch
        # Audio-Dienst weg, Datenbank gesperrt, WAV unlesbar: die Hand-Tracks stehen
        # unverändert, es fehlen nur die ergänzten. Im Log, nicht im Weg.
        _log.warning("Session %s: Lücken füllen fehlgeschlagen (%s: %s)",
                     session_id, type(fehler).__name__, fehler)
    finally:
        _laufend.discard(session_id)


def starten(session_id: int) -> Optional[asyncio.Task]:
    """Lücken füllen anstoßen, ohne den Stopp warten zu lassen — rund eine Minute für
    zwei Stunden Aufnahme."""
    if session_id in _laufend:
        return None
    _laufend.add(session_id)        # sofort, damit die Exportliste es gleich anzeigt
    return asyncio.create_task(_im_hintergrund(session_id))
