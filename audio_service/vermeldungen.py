"""Vermeldungen: Termine, Hinweise und Gebetsanliegen aus dem Gottesdienst.

In den Vermeldungen steht, was die Gemeinde vorhat — „nächsten Samstag um 17 Uhr
Straßenevangelisation in Freiburg“ —, dazu Hinweise und Gebetsanliegen. Nach jeder
Aufnahme sucht Akouo sie von selbst (`finde`) und reicht sie der Gemeinde-App als
**Entwürfe** ein (`einreichen`). Bestätigt wird dort, von Admins — nicht mehr hier am
Tablet. Nichts geht ungeprüft an die Gemeinde: ein verhörtes Datum im Kalender ist
schlimmer als ein fehlender Termin.

Gesucht wird hinter der letzten Predigt (siehe api/vermeldungs_suche.py), in Stücken von
einer Minute: Erst fragt ein kurzer Check das Sprachmodell „ist das eine Vermeldung?“,
dann wird, was dazu gehört, aus der Aufnahme neu verschriftet — das Live-Transkript
zerreißt Sätze an den Häppchengrenzen, am 6. November ging so „morgen“ verloren — und
`lies` zieht die Einträge heraus. Drei Dinge prüft Akouo dabei selbst:

- **Beleg:** Zu jedem Eintrag muss das Modell den Satz wörtlich zitieren. Steht der nicht
  im Transkript, war der Eintrag erfunden und fällt weg.
- **Datum:** „nächsten Samstag“, „am 23.“, „morgen“ rechnet Akouo gegen den Tag des
  Gottesdienstes aus, nicht das Modell. Was sich nicht auflösen lässt, bleibt ohne Datum
  und wird in der App zum Prüfen markiert.
- **Hörprobe:** Zu jedem Eintrag geht ein kurzer Ausschnitt (±10 s um das Zitat) mit, damit
  in der App jemand nachhören kann, was wirklich gesagt wurde.

Den Abgleich mit dem Kalender („ändert den Gottesdienst morgens“) macht seit November 2026
die App beim Prüfen; hier bleibt nur das Nachschlagen für den Vorschlag beim Start.
Schnittstelle: docs/vermeldungen-schnittstelle.md.
"""
from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import subprocess
from datetime import date, timedelta
from typing import Callable, Optional

import httpx

from config import config

log = logging.getLogger(__name__)

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
MODELL = os.environ.get("PROGRAMM_MODELL", "qwen2.5:14b-instruct")
ZEITLIMIT_S = 90.0
ARTEN = ("termin", "thema", "hinweis", "gebetsanliegen")
MORGENS_BIS = 13          # wie die Gemeinde-App (SLOT_BOUNDARY): vor 13 Uhr ist morgens

WOCHENTAGE = ["montag", "dienstag", "mittwoch", "donnerstag", "freitag", "samstag", "sonntag"]
MONATE = ["januar", "februar", "märz", "april", "mai", "juni", "juli", "august",
          "september", "oktober", "november", "dezember"]

_PROMPT = """Unten steht das automatische Transkript der Vermeldungen eines Gottesdienstes
(mit Hörfehlern). Ziehe heraus, was die Gemeinde wissen soll.

Arten:
- termin: eine Veranstaltung mit Zeitpunkt (Datum oder Wochentag), z. B. Jugendstunde,
  Evangelisation, Gemeindeversammlung, Hochzeit, Beerdigung.
- thema: eine Angabe zu einem KOMMENDEN regulären Gottesdienst — Thema, Bibeltext oder
  Anlass, z. B. "nächste Woche ist das Thema Psalm 22", "nächsten Sonntag Kindersegnung".
  Dann steht in "titel" das Thema selbst (z. B. "Psalm 22"), in "wann" der Zeitpunkt.
- hinweis: Organisatorisches ohne eigenen Termin (Spenden, Aufräumen, Hinweise), auch Grüße
  und Dank an die Gemeinde.
- gebetsanliegen: ausdrückliche Bitte um Gebet für Personen oder Anliegen. Dank und Grüße
  sind KEIN Gebetsanliegen.

Gib JSON zurück: {{"eintraege": [{{
  "art": "termin|hinweis|gebetsanliegen",
  "titel": "kurz, z. B. Straßenevangelisation",
  "wann": "Zeitangabe GENAU wie gesagt, z. B. 'nächsten Samstag um 17 Uhr', sonst ''",
  "uhrzeit": "HH:MM oder ''", "ende": "HH:MM oder ''",
  "tageszeit": "morgens|abends|''",
  "ort": "oder ''",
  "text": "ein bis zwei Sätze, worum es geht",
  "beleg": "der Satz aus dem Transkript, WÖRTLICH kopiert, höchstens 25 Wörter"
}}]}}
Erfinde nichts. Gibt es nichts, gib {{"eintraege": []}} zurück.

Transkript:
\"\"\"{text}\"\"\""""


# ─── Belege ────────────────────────────────────────────────────────────────

def _woerter(text: str) -> list[str]:
    return re.findall(r"[a-zäöüß0-9]+", (text or "").lower())


def belegt(beleg: str, transkript: str) -> bool:
    """Steht der zitierte Satz wirklich im Transkript? Toleranz für Satzzeichen und
    einzelne Abweichungen: 80 Prozent seiner Wörter in derselben Reihenfolge."""
    zitat, quelle = _woerter(beleg), _woerter(transkript)
    if len(zitat) < 3:
        return False
    treffer, pos = 0, 0
    for w in zitat:
        try:
            pos = quelle.index(w, pos) + 1
            treffer += 1
        except ValueError:
            continue
    return treffer / len(zitat) >= 0.8


# ─── Datum ─────────────────────────────────────────────────────────────────

def datum_aus(wann: str, bezug: date) -> Optional[date]:
    """Löst die Zeitangabe gegen den Tag des Gottesdienstes auf — oder None."""
    t = (wann or "").lower()
    if not t:
        return None
    if "übermorgen" in t:
        return bezug + timedelta(days=2)
    if re.search(r"\bmorgen\b", t):          # nicht "Sonntag morgens"
        return bezug + timedelta(days=1)
    if re.search(r"\bheute\b", t):
        return bezug

    # 23.11. / 23.11.2026 / 23. November / am 23.
    m = re.search(r"\b(\d{1,2})\.\s*(\d{1,2})\.(\d{2,4})?", t)
    if m:
        tag, monat = int(m.group(1)), int(m.group(2))
        jahr = int(m.group(3)) if m.group(3) else None
        return _naechstes(tag, monat, jahr, bezug)
    m = re.search(r"\b(\d{1,2})\.?\s+(" + "|".join(MONATE) + r")", t)
    if m:
        return _naechstes(int(m.group(1)), MONATE.index(m.group(2)) + 1, None, bezug)

    for i, name in enumerate(WOCHENTAGE):
        if re.search(rf"\b{name}", t):
            if re.search(r"nächste[nr]?\s+woche", t):   # Wochentag der Folgewoche
                return bezug - timedelta(days=bezug.weekday()) + timedelta(days=7 + i)
            tage = (i - bezug.weekday()) % 7 or 7     # "am Sonntag", am Sonntag gesagt
            ziel = bezug + timedelta(days=tage)
            if "übernächst" in t:
                ziel += timedelta(days=7)
            return ziel

    m = re.search(r"\bam\s+(\d{1,2})\.(?!\d)", t)
    if m:
        tag = int(m.group(1))
        monat = bezug.month if tag >= bezug.day else bezug.month % 12 + 1
        return _naechstes(tag, monat, None, bezug)
    return None


def _naechstes(tag: int, monat: int, jahr: Optional[int], bezug: date) -> Optional[date]:
    if jahr is not None and jahr < 100:
        jahr += 2000
    for j in ([jahr] if jahr else [bezug.year, bezug.year + 1]):
        try:
            d = date(j, monat, tag)
        except ValueError:
            return None
        if jahr or d >= bezug:
            return d
    return None


def _uhrzeit(wert: str) -> str:
    m = re.fullmatch(r"\s*(\d{1,2})[:.](\d{2})\s*", wert or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return ""
    return f"{int(m.group(1)):02d}:{m.group(2)}"


# ─── Lesen ─────────────────────────────────────────────────────────────────

def aufbereiten(roh: list, transkript: str, bezug: date) -> list[dict]:
    """Modellantwort → Einträge. Unbelegtes fällt weg."""
    eintraege = []
    for e in roh if isinstance(roh, list) else []:
        if not isinstance(e, dict):
            continue
        art = str(e.get("art", "")).strip().lower()
        titel = str(e.get("titel", "")).strip()
        if art not in ARTEN or not titel:
            continue
        if not belegt(str(e.get("beleg", "")), transkript):
            log.info("Vermeldungen: unbelegter Eintrag verworfen: %r", titel)
            continue
        d = None
        if art in ("termin", "thema"):
            # Steht die Zeitangabe nur im Zitat („wir sind morgen … ab 17 Uhr“), dann von dort
            d = datum_aus(str(e.get("wann", "")), bezug) or datum_aus(str(e.get("beleg", "")), bezug)
        elif art == "hinweis":     # „bis zum 30. November abgeben“ — danach läuft er ab
            d = datum_aus(str(e.get("wann", "")), bezug)
        uhr = _uhrzeit(str(e.get("uhrzeit", "")))
        eintraege.append({
            "art": art, "titel": titel[:120], "wann": str(e.get("wann", ""))[:80],
            "datum": d.isoformat() if d else "", "uhrzeit": uhr,
            "ende": _uhrzeit(str(e.get("ende", ""))),
            "ort": str(e.get("ort", "")).strip()[:120], "text": str(e.get("text", "")).strip()[:600],
            "tageszeit": _tageszeit(uhr, str(e.get("tageszeit", "")) + " " + str(e.get("wann", ""))),
            "beleg": str(e.get("beleg", "")).strip()[:300],
            "pruefen": (art == "termin" and not (d and uhr)) or (art == "thema" and not d),
        })
    return eintraege


def lies(transkript: str, bezug: date) -> Optional[list[dict]]:
    """None, wenn das Modell nicht antwortet; [] wenn es nichts zu vermelden gab."""
    if len(_woerter(transkript)) < 10:
        return []
    try:
        r = httpx.post(f"{OLLAMA_URL}/api/generate", timeout=ZEITLIMIT_S, json={
            "model": MODELL, "prompt": _PROMPT.format(text=transkript[:8000]),
            "stream": False, "format": "json", "options": {"temperature": 0}})
        r.raise_for_status()
        roh = json.loads(r.json().get("response", "{}")).get("eintraege", [])
    except (httpx.HTTPError, ValueError, AttributeError) as e:
        log.warning("Vermeldungen: Modell nicht erreichbar oder Antwort unlesbar (%s)", e)
        return None
    return aufbereiten(roh, transkript, bezug)


def _tageszeit(uhrzeit: str, text: str) -> str:
    if uhrzeit:
        return "morgens" if int(uhrzeit[:2]) < MORGENS_BIS else "abends"
    t = text.lower()
    return "morgens" if "morgen" in t or "vormittag" in t else ("abends" if "abend" in t or "nachmittag" in t else "")


# ─── Termine eines Tages (für den Vorschlag beim Start) ────────────────────
# Gemeindetermine (ohne Gruppe), keine Dienstplan-Einträge, morgens oder abends.

ZIEL_ARTEN = "gottesdienst,bibelstunde,gebetsstunde,jugendstunde,andere"


def termin_tageszeit(ev: dict) -> str:
    st = ev.get("start_time") or ""
    return _tageszeit(st[:5] if re.fullmatch(r"\d{2}:\d{2}.*", st) else "", ev.get("title", ""))


def kandidaten(client: httpx.Client, datum: str) -> list[dict]:
    r = client.get("/api/calendar/", params={"date_from": datum, "date_to": datum, "types": ZIEL_ARTEN,
                                             "duties": "groups", "page_size": 100})
    r.raise_for_status()
    daten = r.json()
    liste = daten.get("results", []) if isinstance(daten, dict) else daten
    return [{"id": ev["id"], "title": ev.get("title", ""), "start_time": (ev.get("start_time") or "")[:5],
             "event_type": ev.get("event_type", ""), "description": ev.get("description", ""),
             "type_label": ev.get("type_label", "") or "",
             "tageszeit": termin_tageszeit(ev)}
            for ev in liste if not ev.get("group") and ev.get("event_type") != "dienst"]


# ─── Suchen: wo im Gottesdienst stehen die Vermeldungen? ───────────────────

FENSTER_S = 60.0           # so lang ist ein Stück für den Check
POLSTER_S = 30.0           # um ein gefundenes Stück — der Satz davor gehört oft dazu
NEU_HOEREN_MAX_S = 600.0   # länger am Stück schickt man whisper nichts
LIES_ZEICHEN = 2500        # rund zwei Minuten Rede je Aufruf von lies() (das selbst bei 8000 abschneidet)
UEBERLAPPUNG_SEGMENTE = 3
HOERPROBE_RAND_S = 10.0
HOERPROBE_MAX_S = 60.0
CHECK_ZEITLIMIT_S = 60.0

_CHECK = """Unten steht ein Stück aus dem automatischen Transkript eines Gottesdienstes (mit
Hörfehlern). Gehört es zu den VERMELDUNGEN? Das sind Mitteilungen an die Gemeinde: Termine und
Einladungen, organisatorische Hinweise, Grüße und Dank, Gebetsanliegen.
NICHT gemeint: Predigt, Bibellesung, Gebet (ein Gebet redet Gott an), Liedtext, Gedicht, die
Ansage des nächsten Liedes oder Programmpunkts.
Antworte als JSON: {{"vermeldung": true}} oder {{"vermeldung": false}}

Transkript:
\"\"\"{text}\"\"\""""


def zeilen_lesen(transkript: pathlib.Path) -> list[dict]:
    """Das Live-Transkript einer Aufnahme: [{start, end, text}, …] in Sekunden."""
    zeilen = []
    try:
        with open(transkript, encoding="utf-8") as f:
            for roh in f:
                try:
                    z = json.loads(roh)
                    start = float(z.get("start", 0))
                    zeilen.append({"start": start, "end": float(z.get("end", start)),
                                   "text": (z.get("text") or "").strip()})
                except (ValueError, TypeError, AttributeError):
                    continue
    except OSError:
        return []
    return zeilen


def _rauschen(text: str, vorher: str) -> bool:
    """„Amen.“, „Gott, Gott, Gott.“ und die fünfte Wiederholung einer Liedzeile — whisper
    füllt Musik damit. Für den Check sind das nur Störgeräusche."""
    w = _woerter(text)
    return len(set(w)) <= 2 or text == vorher


def fenster(zeilen: list[dict], laenge: float = FENSTER_S) -> list[list[dict]]:
    """Zeilen in Stücke von etwa `laenge` Sekunden, ohne Rauschen."""
    stuecke: list[list[dict]] = []
    vorher = ""
    for z in zeilen:
        if _rauschen(z["text"], vorher):
            vorher = z["text"]
            continue
        vorher = z["text"]
        if not stuecke or z["start"] >= stuecke[-1][0]["start"] + laenge:
            stuecke.append([])
        stuecke[-1].append(z)
    return stuecke


def ist_vermeldung(text: str) -> Optional[bool]:
    """Der kurze Check. None, wenn das Modell nicht antwortet."""
    try:
        r = httpx.post(f"{OLLAMA_URL}/api/generate", timeout=CHECK_ZEITLIMIT_S, json={
            "model": MODELL, "prompt": _CHECK.format(text=text[:3000]), "stream": False,
            "format": "json", "options": {"temperature": 0, "num_predict": 20}})
        r.raise_for_status()
        antwort = json.loads(r.json().get("response", "{}"))
    except (httpx.HTTPError, ValueError, AttributeError) as e:
        log.warning("Vermeldungen: Check nicht möglich (%s)", e)
        return None
    wert = antwort.get("vermeldung") if isinstance(antwort, dict) else None
    return wert is True or str(wert).strip().lower() in ("true", "ja", "yes")


def zusammenlegen(bereiche: list[tuple[float, float]]) -> list[tuple[float, float]]:
    ergebnis: list[list[float]] = []
    for von, bis in sorted(bereiche):
        if ergebnis and von <= ergebnis[-1][1]:
            ergebnis[-1][1] = max(ergebnis[-1][1], bis)
        else:
            ergebnis.append([von, bis])
    return [(von, bis) for von, bis in ergebnis]


def neu_hoeren(wav: pathlib.Path, von: float, bis: float) -> Optional[list[dict]]:
    """Ein Stück der Aufnahme am Stück neu verschriften. Das Live-Transkript hört in
    Häppchen von zehn Sekunden und zerreißt Sätze an den Grenzen — am 6. November wurde
    aus „wir sind morgen mit einigen Geschwistern ab 17 Uhr …“ ein „Gott, Gott, Gott.“
    Gibt Segmente mit Zeiten ab Aufnahmebeginn zurück, oder None."""
    von = max(0.0, von)
    try:
        roh = subprocess.run(
            ["nice", "-n", "10", "ffmpeg", "-nostdin", "-loglevel", "error", "-ss", f"{von:.3f}",
             "-t", f"{bis - von:.3f}", "-i", str(wav), "-ac", "1", "-ar", "16000", "-f", "wav", "pipe:1"],
            capture_output=True, check=True, timeout=120).stdout
        r = httpx.post(config.whisper_url, timeout=300.0,
                       files={"file": ("stueck.wav", roh, "audio/wav")},
                       data={"language": config.transcribe_language, "response_format": "verbose_json",
                             "temperature": "0"})
        r.raise_for_status()
        segmente = r.json().get("segments") or []
    except (OSError, subprocess.SubprocessError, httpx.HTTPError, ValueError) as e:
        log.warning("Vermeldungen: Neu verschriften %.0f–%.0f s nicht möglich (%s)", von, bis, e)
        return None
    return [{"start": von + float(s.get("start", 0)), "end": von + float(s.get("end", 0)),
             "text": s.get("text", "")} for s in segmente if (s.get("text") or "").strip()]


def _text(segmente: list[dict]) -> str:
    """Segmente wörtlich aneinander: whisper trennt mitten im Wort („sch“ + „reibt“) und
    gibt jedem Segment sein eigenes Leerzeichen am Anfang mit."""
    return " ".join("".join(s["text"] for s in segmente).split())


def beleg_zeit(beleg: str, segmente: list[dict], max_segmente: int = 8) -> Optional[tuple[float, float]]:
    """Wo in der Aufnahme steht das Zitat? Die kürzeste Folge von Segmenten, die es belegt."""
    for k in range(1, max_segmente + 1):
        for i in range(0, len(segmente) - k + 1):
            if belegt(beleg, _text(segmente[i:i + k])):
                return segmente[i]["start"], segmente[i + k - 1]["end"]
    return None


def _teile(segmente: list[dict], zeichen: Optional[int] = None,
           ueberlappung: Optional[int] = None) -> list[list[dict]]:
    """Ein langer Block in Teile für lies(). Ein 14B-Modell übersieht in sieben Minuten
    Vermeldungen etwas, das es in zwei Minuten findet (Session 36: Psalm 22). Die Teile
    überlappen um ein paar Segmente, damit kein Satz an der Grenze verloren geht —
    doppelt Gefundenes fällt über das Zitat wieder heraus."""
    zeichen = zeichen or LIES_ZEICHEN
    ueberlappung = UEBERLAPPUNG_SEGMENTE if ueberlappung is None else ueberlappung
    teile: list[list[dict]] = []
    i = 0
    while i < len(segmente):
        teil, laenge = [], 0
        j = i
        while j < len(segmente) and (not teil or laenge + len(segmente[j]["text"]) <= zeichen):
            teil.append(segmente[j])
            laenge += len(segmente[j]["text"])
            j += 1
        teile.append(teil)
        if j >= len(segmente):
            break
        i = max(i + 1, j - ueberlappung)
    return teile


def finde(wav_path: str, bereiche: list[dict], bezug: date, *,
          pruefen: Callable[[str], Optional[bool]] = ist_vermeldung,
          hoeren: Callable[..., Optional[list[dict]]] = neu_hoeren,
          lesen: Callable[[str, date], Optional[list[dict]]] = lies) -> Optional[dict]:
    """Sucht die Vermeldungen in den angegebenen Bereichen der Aufnahme.

    `bereiche`: [{"von", "bis", "grund"}] — Grund "marker" heißt, der Tontechniker hat den
    Bereich als Vermeldungen markiert: dann ohne Check. Sonst wird jedes Stück erst gefragt.
    Gibt {"eintraege", "stuecke", "bloecke"} zurück — oder None, wenn das Sprachmodell
    nicht antwortet. Steht in den Bereichen nichts, sind die Einträge leer: dann wurde
    vor den Vermeldungen gestoppt, und das ist kein Fehler.
    """
    wav = pathlib.Path(wav_path)
    alle = zeilen_lesen(wav.parent / "transcript.jsonl")
    stuecke, treffer = [], []
    for b in bereiche:
        von, bis = float(b["von"]), float(b["bis"])
        if b.get("grund") == "marker":
            treffer.append((max(0.0, von), bis))
            continue
        for f in fenster([z for z in alle if von <= z["start"] < bis]):
            urteil = pruefen(" ".join(z["text"] for z in f))
            if urteil is None:
                return None
            stuecke.append({"von": f[0]["start"], "bis": f[-1]["end"], "vermeldung": urteil,
                            "text": " ".join(z["text"] for z in f)[:200]})
            if urteil:
                treffer.append((max(0.0, f[0]["start"] - POLSTER_S), f[-1]["end"] + POLSTER_S))

    bloecke = zusammenlegen(treffer)
    eintraege, gesehen = [], set()
    for von, bis in bloecke:
        teil_von = von
        while teil_von < bis:
            teil_bis = min(bis, teil_von + NEU_HOEREN_MAX_S)
            segmente = hoeren(wav, teil_von, teil_bis)
            if not segmente:          # whisper weg: dann eben das Live-Transkript
                segmente = [z for z in alle if teil_von <= z["start"] < teil_bis]
            for teil in _teile(segmente):
                gefunden = lesen(_text(teil), bezug)
                if gefunden is None:
                    return None
                for e in gefunden:
                    schluessel = " ".join(_woerter(e["beleg"]))
                    if schluessel in gesehen:
                        continue
                    gesehen.add(schluessel)
                    zeit = beleg_zeit(e["beleg"], teil)
                    e["beleg_von_s"], e["beleg_bis_s"] = (round(zeit[0], 2), round(zeit[1], 2)) if zeit \
                        else (None, None)
                    eintraege.append(e)
            teil_von = teil_bis
    return {"eintraege": eintraege, "stuecke": stuecke,
            "bloecke": [[round(a, 1), round(b, 1)] for a, b in bloecke]}


# ─── Einreichen: als Entwurf in die Gemeinde-App ───────────────────────────
# Schnittstelle: docs/vermeldungen-schnittstelle.md. Die App erkennt Wiederholungen selbst
# (gleiche Session + gleiches Zitat), ein zweiter Lauf ist also gefahrlos.

FELDER = ("art", "titel", "text", "wann", "datum", "uhrzeit", "ende", "ort", "tageszeit", "beleg",
          "beleg_von_s", "beleg_bis_s", "pruefen")


def hoerprobe(wav: pathlib.Path, von: float, bis: float) -> Optional[bytes]:
    """±10 s um das Zitat als kleine MP3 (Mono, 64 kbit/s — es ist Sprache)."""
    von = max(0.0, von - HOERPROBE_RAND_S)
    dauer = min(max(1.0, bis + HOERPROBE_RAND_S - von), HOERPROBE_MAX_S)
    try:
        return subprocess.run(
            ["nice", "-n", "10", "ffmpeg", "-nostdin", "-loglevel", "error", "-ss", f"{von:.3f}",
             "-t", f"{dauer:.3f}", "-i", str(wav), "-ac", "1", "-codec:a", "libmp3lame",
             "-b:a", "64k", "-f", "mp3", "pipe:1"],
            capture_output=True, check=True, timeout=60).stdout or None
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("Vermeldungen: Hörprobe %.0f s nicht geschnitten (%s)", von, e)
        return None


def nutzlast(quelle: dict, eintraege: list[dict]) -> dict:
    return {"quelle": quelle,
            "eintraege": [{k: e.get(k, "") if k not in ("beleg_von_s", "beleg_bis_s", "pruefen")
                           else e.get(k) for k in FELDER} for e in eintraege]}


def einreichen(client: httpx.Client, quelle: dict, eintraege: list[dict],
               wav: pathlib.Path) -> dict:
    """Reicht die Einträge samt Hörproben ein. Gibt die Antwort der App zurück."""
    daten = nutzlast(quelle, eintraege)
    dateien = {}
    for i, e in enumerate(eintraege):
        if e.get("beleg_von_s") is not None:
            probe = hoerprobe(wav, e["beleg_von_s"], e.get("beleg_bis_s") or e["beleg_von_s"])
            if probe:
                dateien[f"audio_{i}"] = (f"{i}.mp3", probe, "audio/mpeg")
    if dateien:
        r = client.post("/api/vermeldungen/einreichen/",
                        data={"daten": json.dumps(daten, ensure_ascii=False)}, files=dateien)
    else:       # ohne Datei schickt httpx kein multipart — dann eben JSON
        r = client.post("/api/vermeldungen/einreichen/", json=daten)
    r.raise_for_status()
    return r.json()
