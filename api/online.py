"""Online stellen: aus einem exportierten Beitrag einen Eintrag für die Gemeinde-App machen.

Die Gemeinde-App (Church_Tool) führt das Archiv aller Gottesdienste seit 2016. Sie nimmt
Aufnahmen über `/api/archive/recordings/bulk-import/` entgegen; jede Aufnahme hat einen
`file_key`, der zugleich der Schlüssel im Speicher ist:

    archive/2026/10/18/sonntag-abends/Track-03_-_Predigt.mp3

Dieser Schlüssel muss **genau** so gebildet werden wie im Importskript der Gemeinde-App
(`Church_Tool/scripts/enrichment/build_meta.py`), sonst stünde derselbe Gottesdienst
doppelt im Archiv — einmal von hier, einmal aus einem Nachtrag von Hand. Deshalb sind
Ordner- und Dateiregel unten aus build_meta.py übernommen, nicht neu erfunden.

Hier wird nur der Eintrag gebaut. Hochladen und Eintragen macht der Audio-Dienst, der die
Datei hat (audio_service/online.py).
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Optional

WOCHENTAGE = {"Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"}
_ORDNER = re.compile(r"^(?P<date>\d{4}-\d{2}-\d{2})\s+(?P<weekday>[A-ZÄÖÜ][a-zäöüß]+)\s+"
                     r"(?P<seq>\d+)\.\s+(?P<rest>.+?)\s*$")
_ORDNER_SONDER = re.compile(r"^(?P<date>\d{4}-\d{2}-\d{2})\s+(?P<rest>.+?)\s*$")
_STANDARD = {"morgens", "abends", "morgens 2. Teil", "abends 2. Teil"}

# Akouos Beitragsarten → die 13 Arten der Gemeinde-App (Church_Tool, origin/main,
# backend/apps/archive/classification.py, Stand 6. November 2026): predigt, chor,
# gruppenlied, orchester, instrumental, allgemeingesang, lied, gedicht, zeugnis, gebet,
# prosa, ansage, sonstiges — seit 1.12. auch kinderstunde (Church_Tool Migration 0019). Unbekannte Werte lehnt ihr Sammelimport ab.
# Was hier fehlt, wird "sonstiges" und behält seinen Namen im Titel.
APP_ART = {
    # 1:1 aus der App (classification.py, _AKOUO_MARKERS) — die App ordnet Akouo-Namen
    # selbst zu und hat dabei Vorrang; weichen wir ab, gewinnt ohnehin ihre Tabelle.
    "Chorlied": "chor", "Jugendchor": "chor", "Kinderchor": "chor", "Männerchor": "chor",
    "Orchester": "orchester", "Gruppenlied": "gruppenlied", "Gedicht": "gedicht",
    "Anspiel": "prosa", "Prosa": "prosa", "Kindergeschichte": "prosa", "Predigt": "predigt",
    "Ansage": "ansage",
    # "Vermeldungen" fehlt mit Absicht: sie gehen nie als Aufnahme in die App, sondern als
    # Entwürfe zum Prüfen (vermeldungs_suche.py). eintrag() lehnt sie ab.
    # Kennt die App-Tabelle (noch) nicht — hier entscheiden wir, mit ihren Arten:
    "Frauenchor": "chor", "Gebetslied": "chor", "Gemeindegesang": "allgemeingesang",
    "Kinderlied": "lied", "Kinderstunde": "kinderstunde", "Musikstück": "instrumental", "Gebet": "gebet", "Zeugnis": "zeugnis",
}

# Akouos Gottesdienstart weiß mehr als der Wochentag: eine Gebetsstunde am Samstag ist
# eine Gebetsstunde, ein Erntedankfest kein gewöhnlicher Sonntag. Der Slot bleibt trotzdem
# der aus dem Ordner — an ihm hängt der file_key, und der darf sich nie ändern.
APP_EREIGNIS = {"Gebetsstunde": "gebetsstunde", "Bibelstunde": "bibelstunde",
                "Jugendstunde": "jugendstunde"}
REGELMAESSIG = {"Sonntagmorgen", "Sonntagabend", "Gebetsstunde", "Bibelstunde", "Gottesdienst"}
# Abende, die die App als Themen-Sammlung führt: Art "thema", Titel ist nur das Thema
# ("Starke Ehen"), dazu der Kategorie-Tag — so liegen alle Jungverheirateten-Abende
# seit 2014 im Archiv. Ohne Thema bleibt der Name der Art als Titel.
APP_THEMA = {"Jungverheiratete": "thema-jungverheiratete"}
# Wie vermeldungs_suche.NIE_EXPORTIEREN — hier ohne Import, das Modul bleibt ohne Abhängigkeiten
NIE_ONLINE = ("Vermeldungen",)
# Gottesdienstart für Proben und Mitschnitte, die nur Tontechnik und Dirigenten hören
# sollen. In der App ein Event „andere" mit visibility=team (Church_Tool Migration 0020):
# Mitglieder sehen es nirgends, öffentlich wird es nie. Auf dem NAS liegt es wie
# Sonstiges unter „Sonstige Aufnahmen", ins CopyCenter geht es nicht.
NUR_TEAM = "Tontechnik und Dirigenten"
_DATUM = re.compile(r"(\d{4}-\d{2}-\d{2})")
_WOCHENTAG = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
_NAME = {"gottesdienst": "Gottesdienst", "gebetsstunde": "Gebetsstunde",
         "bibelstunde": "Bibelstunde", "jugendstunde": "Jugendstunde"}


def sauber(name: str) -> str:
    """Wie build_meta.sanitize: alles außer Buchstaben, Ziffern, . _ - wird zu _."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")


def ereignis_aus_ordner(ordner: str) -> Optional[dict]:
    """'2026-10-18 Sonntag 2. abends' → Datum, Titel, Art und Slot wie in der Gemeinde-App.

    Übernommen aus build_meta.parse_aufnahme_folder — Änderungen dort gehören auch hierher.
    """
    m = _ORDNER.match(ordner)
    if not m or m.group("weekday") not in WOCHENTAGE:
        m2 = _ORDNER_SONDER.match(ordner)
        if not m2:
            return None
        iso, rest = m2.group("date"), m2.group("rest").strip()
        try:
            d = date.fromisoformat(iso)
        except ValueError:
            return None
        slot = re.sub(r"[^a-z0-9]+", "-", rest.lower()).strip("-") or "event"
        return {"date": iso, "title": f"{rest}, {d.strftime('%d.%m.%Y')}",
                "event_type": "gottesdienst", "slot": slot}
    iso, wochentag, rest = m.group("date"), m.group("weekday"), m.group("rest").strip()
    try:
        d = date.fromisoformat(iso)
    except ValueError:
        return None
    rn = rest.lower()
    morgens = rn.startswith("morgens")
    abends = rn.startswith("abends")
    teil2 = rest.endswith("2. Teil")
    if rest in _STANDARD:
        if d.month == 1 and d.day <= 7 and abends:
            art, name = "gebetsstunde", "Gebetsstunde"
        elif wochentag == "Sonntag":
            art, name = "gottesdienst", "Gottesdienst"
        elif wochentag == "Dienstag" and abends:
            art, name = "bibelstunde", "Bibelstunde"
        elif wochentag == "Freitag" and abends:
            art, name = "gebetsstunde", "Gebetsstunde"
        else:
            art, name = "gottesdienst", "Gottesdienst"
        zeit = "morgens" if morgens else "abends"
        titel = f"{name} — {wochentag} {zeit}, {d.strftime('%d.%m.%Y')}"
        slot = f"{wochentag.lower()}-{zeit}" + ("-teil2" if teil2 else "")
        if teil2:
            titel += " (2. Teil)"
    else:
        art, titel = "gottesdienst", f"{rest}, {d.strftime('%d.%m.%Y')}"
        slot = re.sub(r"[^a-z0-9]+", "-", rest.lower()).strip("-")
    return {"date": iso, "title": titel, "event_type": art, "slot": slot}


def file_key(ereignis: dict, dateiname: str) -> str:
    d = date.fromisoformat(ereignis["date"])
    return f"archive/{d.year:04d}/{d.month:02d}/{d.day:02d}/{ereignis['slot']}/{sauber(dateiname)}"


def _mit_art(ereignis: dict, gottesdienstart: Optional[str], thema: Optional[str]) -> dict:
    """Art und Titel aus Akouo, wo der Ordner weniger weiß. Slot und Datum bleiben."""
    ereignis = dict(ereignis)
    if gottesdienstart in APP_THEMA:
        ereignis["event_type"] = "thema"
        ereignis["title"] = (thema or "").strip() or gottesdienstart
        ereignis["tags"] = [APP_THEMA[gottesdienstart]]
        return ereignis
    if gottesdienstart in APP_EREIGNIS:
        ereignis["event_type"] = APP_EREIGNIS[gottesdienstart]
    # "Gottesdienst — Sonntag abends, 18.10.2026" → Name vorn austauschen, Rest bleibt
    _, _, rest = ereignis["title"].partition(" — ")
    if rest:
        if thema and thema.strip():
            name = thema.strip()
        elif gottesdienstart and gottesdienstart not in REGELMAESSIG:
            name = gottesdienstart                 # Erntedankfest, Taufe, Karfreitag …
        else:
            name = _NAME.get(ereignis["event_type"], "Gottesdienst")
        ereignis["title"] = f"{name} — {rest}"
    return ereignis


def _team_ereignis(nas_ordner: str, thema: Optional[str],
                   beginn: Optional[datetime] = None) -> Optional[dict]:
    """'Sonstige Aufnahmen/2026/2026-12-02' → Event nur für Tontechnik und Dirigenten.

    Eigener Slot, damit der file_key nie in einen Gottesdienst-Ordner desselben Tages fällt
    (der Sammelimport hängt neue Tracks an das Event eines Geschwister-Tracks). Mit dem
    Beginn der Aufnahme bekommt jede Aufnahme ihren eigenen Unterordner (zwei Proben am
    selben Tag bleiben getrennt), und die App erkennt an der Uhrzeit die feste Probe eines
    Ensembles — die sehen dann nur dessen Dirigenten."""
    treffer = _DATUM.findall(nas_ordner)
    if not treffer:
        return None
    try:
        d = date.fromisoformat(treffer[-1])
    except ValueError:
        return None
    name = (thema or "").strip() or NUR_TEAM
    ereignis = {"date": d.isoformat(),
                "title": f"{name} — {_WOCHENTAG[d.weekday()]}, {d.strftime('%d.%m.%Y')}",
                "event_type": "andere", "type_label": NUR_TEAM, "visibility": "team",
                "slot": "tontechnik-dirigenten"}
    if beginn is not None:
        ereignis["start_time"] = beginn.strftime("%H:%M")
        ereignis["slot"] += "/" + beginn.strftime("%H%M")
    return ereignis


def eintrag(nas_ordner: str, dateiname: str, beitragsart: str, nr: int,
            auswertung=None, gottesdienstart: Optional[str] = None,
            thema: Optional[str] = None, quelle: str = "hand",
            beginn: Optional[datetime] = None) -> Optional[dict]:
    """Der Eintrag für den Sammelimport der Gemeinde-App — oder None, wenn der Ordner
    keinem Gottesdienst zuzuordnen ist (Hochzeiten, Sonstiges), eine Vermeldung ist (die
    gehen nur als Entwürfe in die App) oder der Track von der Automatik ergänzt und noch
    nicht bestätigt ist (siehe api/ergaenzen.py)."""
    if quelle == "luecke_auto" or beitragsart in NIE_ONLINE:
        return None
    if gottesdienstart == NUR_TEAM:
        ereignis = _team_ereignis(nas_ordner, thema, beginn)
        if ereignis is None:
            return None
    else:
        if not nas_ordner.startswith("Gottesdienste/"):
            return None
        ereignis = ereignis_aus_ordner(nas_ordner.split("/", 1)[1])
        if ereignis is None:
            return None
        ereignis = _mit_art(ereignis, gottesdienstart, thema)
    thema = (getattr(auswertung, "title", None) or "").strip()
    try:
        stellen = json.loads(getattr(auswertung, "bible_refs", None) or "[]")
    except ValueError:
        stellen = []
    titel = f"{beitragsart}: {thema}" if thema else f"{beitragsart} · Track {nr:02d}"
    return {
        "event": ereignis,
        "recording": {
            "file_key": file_key(ereignis, dateiname),
            "title": titel[:255],
            "recording_type": APP_ART.get(beitragsart, "sonstiges"),
            "topic": thema,
            "summary": (getattr(auswertung, "summary", None) or "").strip(),
            "bible_reference": "; ".join(str(s) for s in stellen),   # ";" trennt Stellen — "," steckt schon in "Lukas 18,9"
            "speaker": (getattr(auswertung, "speaker", None) or "").strip(),
            "transcript": (getattr(auswertung, "transcript", None) or "").strip(),
        },
    }
