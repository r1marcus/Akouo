"""Tracks nach dem Chorbildschirm benennen.

Der Dirigent tippt die Liednummer („SDH 123“) oder blättert in seinem Programm zum
nächsten Punkt („Großer Gott, wir loben dich“). Was dort steht, ist der beste Name für
den Track, der gerade läuft — besser als jede Vermutung aus dem Transkript eines Liedes.

Akouo hält jede Änderung des Inhalts mit Uhrzeit fest (AnzeigeProtokoll). Ein Track
heißt nach dem Inhalt, der während seiner Zeit am längsten zu sehen war. Kein Vorlauf:
Die Nummer des nächsten Liedes steht oft schon da, während das vorige noch läuft — sie
gehört dann zum nächsten Track, nicht zu diesem.

Ohne Abhängigkeiten zur Datenbank, damit es sich für sich prüfen lässt.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable, Optional

# Kürzer sichtbar zählt nicht — ein Vertipper, der gleich wieder weg war.
MIN_SEKUNDEN = 8.0
MAX_LAENGE = 200

# Titel aus den Programm-Vorlagen des Planers: Sie sagen, *was* an der Stelle kommt, nicht
# wie es heißt — als Trackname wären sie falsch („Hauptpredigt“ statt des Themas). Dazu
# alles mit „oder“ („Gedicht oder Gruppenlied“): eine Wahl, die noch offen ist.
PLATZHALTER = {
    "andacht", "ansprache", "auferstehungsgruß", "begrüßung", "begrüßung und programm", "beitrag",
    "eingangslied", "einleitung", "einzug", "familie", "gebet", "gebetslied", "gedicht",
    "glocken / vorspiel", "gruppenlied", "hauptpredigt", "ja-wort und segensgebet", "jugend",
    "kindergeschichte", "kinderlied", "kinderlieder", "kurzpredigt", "lied", "nachspiel",
    "ostergedicht", "predigt", "schlussgebet und segen", "schlusslied", "traupredigt", "vorspiel",
    "weihnachtsgedicht", "weihnachtspredigt", "zeugnis",
}


def platzhalter(titel: str) -> bool:
    t = " ".join(titel.split()).casefold()
    return not t or t in PLATZHALTER or " oder " in f" {t} " or t.startswith("szene ")


def _zeilen_text(zeilen: Any) -> str:
    if not isinstance(zeilen, list):
        return ""
    return " · ".join(" ".join(str(z).split()) for z in zeilen if str(z or "").strip())


def punkt_titel(punkt: Any) -> str:
    """Der Name eines Programmpunkts: sein Titel, sonst der angezeigte Kurztext — außer
    der ist nur die Art („Predigt – Bruder Paul“). Dann gibt es keinen Namen, und die
    KI-Auswertung findet das Thema; das sagt über eine Predigt mehr als die Art."""
    if not isinstance(punkt, dict):
        return ""
    titel = " ".join(str(punkt.get("titel") or "").split())
    typ_name = str(punkt.get("typ") or "").strip().casefold()
    if titel and not platzhalter(titel) and titel.casefold() != typ_name:
        return titel
    kurz = " ".join(str(punkt.get("kurz") or "").split())
    typ = str(punkt.get("typ") or "").strip().lower()
    vorn = kurz.split(" – ")[0].strip()
    if (typ and vorn.lower() == typ) or platzhalter(vorn) or (titel and vorn == titel):
        return ""
    return kurz


def punkt_mitwirkende(punkt: Any) -> str:
    """Wer laut Programm bei einem Beitrag (Predigt, Gedicht …) dran ist — bei Musik nichts,
    da stehen Ensembles, keine Sprecher."""
    if not isinstance(punkt, dict) or punkt.get("musik"):
        return ""
    return " ".join(str(punkt.get("mitwirkende") or "").split())[:MAX_LAENGE]


def inhalt(stand: Any) -> dict:
    """Was ein Stand des Chorbildschirms zeigt — in der Form, die protokolliert wird."""
    if not isinstance(stand, dict):
        return {"ansicht": "leer", "modus": None, "text": "", "programm_id": None, "punkt_index": None}
    ansicht = stand.get("ansicht") or "auswahl"
    modus = str(stand.get("modus") or "")[:60] or None
    leer = {"ansicht": str(ansicht)[:20], "modus": modus, "text": "", "programm_id": None, "punkt_index": None}
    if ansicht == "text":
        return {**leer, "text": _zeilen_text(stand.get("zeilen"))[:MAX_LAENGE]}
    if ansicht == "programm":
        programm = stand.get("programm") if isinstance(stand.get("programm"), dict) else {}
        punkte = programm.get("punkte") if isinstance(programm.get("punkte"), list) else []
        index = stand.get("index")
        if isinstance(index, int) and 0 <= index < len(punkte):
            pid = programm.get("id")
            return {**leer, "text": punkt_titel(punkte[index])[:MAX_LAENGE],
                    "programm_id": pid if isinstance(pid, int) else None, "punkt_index": index}
    return leer          # Uhr, Modus, Auswahl: nichts, wonach ein Track heißen könnte


def titel_im_zeitraum(eintraege: Iterable[tuple[datetime, str]], von: datetime, bis: datetime,
                      jetzt: Optional[datetime] = None) -> Optional[str]:
    """Der Inhalt, der zwischen `von` und `bis` am längsten zu sehen war — oder None.

    `eintraege` sind (ab wann, Text), nach Zeit sortiert; jeder gilt bis zum nächsten,
    der letzte bis `jetzt` (sonst bis `bis`)."""
    liste = list(eintraege)
    dauer: dict[str, float] = {}
    for i, (ab, text) in enumerate(liste):
        if i + 1 < len(liste):
            ende = liste[i + 1][0]
        else:
            ende = max(jetzt or bis, ab)
        a, b = max(ab, von), min(ende, bis)
        if text and b > a:
            dauer[text] = dauer.get(text, 0.0) + (b - a).total_seconds()
    if not dauer:
        return None
    text, sekunden = max(dauer.items(), key=lambda kv: kv[1])
    return text if sekunden >= MIN_SEKUNDEN else None


def wanduhr(placed_at_wall: datetime, placed_at_ts: float, sekunde: float) -> datetime:
    """Sekunde in der Aufnahme → Ortszeit, gemessen am Marker (Pausen stecken schon drin)."""
    return placed_at_wall + timedelta(seconds=sekunde - placed_at_ts)
