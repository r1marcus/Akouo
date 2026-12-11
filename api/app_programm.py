"""Programme aus dem Programmplaner der Gemeinde-App — für Chorbildschirm und Automatik.

Die Dirigenten tragen ihr Programm in der App ein, statt eine PDF auf den Stick zu legen.
Akouo holt die veröffentlichten Programme eines Tages (über den Audio-Dienst, der die
Zugangsdaten hat, audio_service/app_programm.py) und macht daraus zweierlei:

- **Was der Chorbildschirm zeigt**: die Punkte mit `auf_anzeige` (seit Dez. 2026 standardmäßig
  alle, damit jeder Mitwirkende sieht, wann er dran ist; dahinter Zusatz bzw. Mitwirkende),
  in Programm-Reihenfolge, in derselben Form wie ein Punkt aus der PDF
  (kurz, voll, typ, titel) — die Seite merkt keinen Unterschied. Dazu kommen `id` (der
  Punkt in der App, für die Rückmeldung) und `pos` (die Stelle im ganzen Programm).
- **Was die Automatik erwartet**: das *ganze* Programm, auch Predigt, Gedicht und Gebet,
  die der Bildschirm nicht zeigt. So bekommen auch diese Aufnahmen Art und Titel.

Zeiger: Der Bildschirm zählt nur seine Punkte, die Automatik das ganze Programm. Was an
den Audio-Dienst geht, ist immer die Stelle im ganzen Programm (`pos - 1`) — Zeiger und
`index` der Einträge sprechen dieselbe Sprache, wie bei der PDF, wo beides dasselbe ist.
Steht der Dirigent auf dem zweiten Chorlied, ist für die Automatik alles davor (auch die
Predigt, die er nie angezeigt hat) gelaufen oder ausgefallen.

Hier steht nur, was ohne Datenbank und Netz geht; das Holen, Speichern und Senden steht
in routers/anzeige.py.
"""
from __future__ import annotations

from datetime import datetime
from typing import Iterable, Optional

import chor_programm

# Kategorie der App (Archiv-Art) → Beitragsart in Akouo. Die Gegenrichtung steht in
# online.APP_ART. Chor und Lied hängen zusätzlich am Ensemble, siehe _art_aus_kategorie().
_KATEGORIE = {
    "orchester": "Orchester",
    "predigt": "Predigt",
    "gedicht": "Gedicht",
    "gebet": "Gebet",
    "ansage": "Ansage",
    "gruppenlied": "Gruppenlied",
    "prosa": "Prosa",
    "kinderstunde": "Kinderstunde",
    "instrumental": "Musikstück",
    "zeugnis": "Zeugnis",
}
_CHOR_ENSEMBLE = {
    "kinderchor": "Kinderchor",
    "jugendchor": "Jugendchor",
    "maennerchor": "Männerchor",
    "frauenchor": "Frauenchor",
}


def _art_aus_kategorie(kategorie: str, ensemble: str) -> Optional[str]:
    if kategorie == "chor":
        return _CHOR_ENSEMBLE.get(ensemble, "Chorlied")
    if kategorie == "lied":
        if ensemble in ("kinderchor",):
            return "Kinderlied"
        return _CHOR_ENSEMBLE.get(ensemble) or ("Chorlied" if ensemble == "chor" else "Gemeindegesang")
    return _KATEGORIE.get(kategorie)


def art_fuer(punkt: dict, beitragsarten: Iterable[str]) -> Optional[str]:
    """Die Beitragsart eines App-Punkts — nur eine, die es in Akouo gibt, sonst None.

    Zuerst der Name, den die App zeigt (`art`, z. B. „Chorlied“, „Kinderchor“) — er ist
    genauer als die Archiv-Kategorie und läuft durch denselben Sprachgebrauch wie eine
    PDF-Zeile. Erst wenn der nichts ergibt, Kategorie und Ensemble."""
    arten = list(beitragsarten)
    nach_name = {a.lower(): a for a in arten}
    gefunden = chor_programm._art_finden(str(punkt.get("art") or ""), arten)
    if gefunden:
        return gefunden
    kategorie = str(punkt.get("kategorie") or "")
    kandidat = _art_aus_kategorie(kategorie, str(punkt.get("ensemble") or ""))
    # Gibt es die genaue Art in dieser Datenbank nicht, die allgemeinere
    ersatz = {"chor": "Chorlied", "kinderstunde": "Kindergeschichte"}.get(kategorie)
    for name in (kandidat, ersatz):
        if name and name.lower() in nach_name:
            return nach_name[name.lower()]
    return None


def _sortiert(programm: dict) -> list[dict]:
    punkte = [p for p in programm.get("punkte") or [] if isinstance(p, dict)]
    return sorted(punkte, key=lambda p: (int(p.get("pos") or 0), int(p.get("id") or 0)))


def _text(wert) -> str:
    return " ".join(str(wert or "").split())


_MUSIK = {"chor", "orchester", "lied", "gruppenlied", "instrumental"}


def _zusatz(p: dict) -> str:
    """Was hinter dem Punkt steht: der Zusatz aus der App (z. B. „Solo: Anna“), sonst bei
    Beiträgen (Gedicht, Predigt …) die Mitwirkenden — so sieht jeder, wann er dran ist.
    Wie anzeigeZeile() im Planer der Gemeinde-App."""
    zusatz = _text(p.get("zusatz"))
    if zusatz:
        return zusatz
    musik = p.get("musik")
    if musik is None:                              # ältere App ohne das Feld
        musik = str(p.get("kategorie") or "") in _MUSIK
    return "" if musik else _text(p.get("mitwirkende"))


def anzeige_punkte(programm: dict, beitragsarten: Iterable[str]) -> list[dict]:
    """Die Punkte für den Chorbildschirm — dieselbe Form wie aus der PDF, plus id und pos."""
    arten = list(beitragsarten)
    punkte = []
    for p in _sortiert(programm):
        if not p.get("auf_anzeige"):
            continue
        titel = _text(p.get("titel"))
        haupt = _text(p.get("anzeige")) or titel or _text(p.get("art"))
        if not haupt:
            continue                               # nichts, was man zeigen könnte
        extra = _zusatz(p)
        kurz = f"{haupt} – {extra}" if extra else haupt
        punkte.append({
            "kurz": kurz,
            "voll": f"{titel} – {extra}" if titel and extra else (titel or kurz),
            "typ": art_fuer(p, arten),
            "titel": titel or None,
            "id": p.get("id"),
            "pos": int(p.get("pos") or 0),
            # Für die Tracknamen (anzeige_titel): Musik heißt nach dem Titel, ein Beitrag
            # bekommt die Mitwirkenden als Sprecher
            "musik": bool(p.get("musik")) if p.get("musik") is not None
            else str(p.get("kategorie") or "") in _MUSIK,
            "mitwirkende": _text(p.get("mitwirkende")),
        })
    return punkte


def ablauf(programm: dict, beitragsarten: Iterable[str]) -> list[dict]:
    """Das ganze Programm für die Automatik: jeder Punkt mit erkannter Beitragsart.

    `index` ist die Stelle im ganzen Programm (pos - 1), nicht im Bildschirm — siehe oben."""
    arten = list(beitragsarten)
    eintraege = []
    for p in _sortiert(programm):
        typ = art_fuer(p, arten)
        if not typ:
            continue
        eintraege.append({
            "typ": typ,
            "titel": _text(p.get("titel")) or None,
            "index": int(p.get("pos") or 0) - 1,
            "kategorie": p.get("kategorie") or None,
            "id": p.get("id"),
        })
    return eintraege


def zeiger_im_ablauf(punkte: list[dict], index: Optional[int]) -> Optional[int]:
    """Bildschirm-Index → Stelle im ganzen Programm. Ohne `pos` (PDF) bleibt er, wie er ist."""
    if index is None or not 0 <= index < len(punkte):
        return index
    pos = punkte[index].get("pos")
    return int(pos) - 1 if pos else index


def punkt_id(punkte: list[dict], index: Optional[int]) -> Optional[int]:
    if index is None or not 0 <= index < len(punkte):
        return None
    return punkte[index].get("id")


def kennung(app_id: int, geaendert: Optional[str]) -> str:
    """Kennung der Vorgabe für den Audio-Dienst.

    Mit dem Änderungsstand: Der Audio-Dienst baut seine Warteliste nur bei einer neuen
    Kennung neu auf. Ändert ein Dirigent sein Programm noch am Morgen, muss die Automatik
    das neue bekommen und nicht das vom Vorabend behalten."""
    return f"app-{app_id}@{geaendert}" if geaendert else f"app-{app_id}"


def name(programm: dict) -> str:
    titel = _text(programm.get("titel")) or _text(programm.get("art")) or "Programm"
    zeit = str(programm.get("zeit") or "")[:5]
    return f"{titel} · {zeit}" if zeit else titel


def _beginn(programm: dict, tag: datetime) -> Optional[datetime]:
    zeit = str(programm.get("zeit") or "")
    try:
        h, m = int(zeit[:2]), int(zeit[3:5])
    except ValueError:
        return None
    return tag.replace(hour=h, minute=m, second=0, microsecond=0)


def waehlen(programme: list[dict], jetzt: datetime) -> Optional[dict]:
    """Mehrere Programme an einem Tag (morgens, abends): das, dessen Beginn jetzt am nächsten liegt.

    Ohne Uhrzeit zählt es nach allen mit Uhrzeit. Wer etwas anderes will, wählt am
    Bildschirm mit F8 — dort stehen alle."""
    if not programme:
        return None

    def abstand(p: dict) -> tuple:
        b = _beginn(p, jetzt)
        return (0, abs((b - jetzt).total_seconds())) if b else (1, 0)
    return min(programme, key=abstand)


# ─── Rückmeldung ─────────────────────────────────────────────────────────────

def quelle(session_id: int, beginn: datetime) -> str:
    """`quelle` für die App: je Aufnahme eindeutig, auch nach einer neuen Datenbank."""
    return f"akouo:{beginn:%Y%m%d-%H%M}-{session_id}"


def zeit_iso(am: datetime) -> str:
    """Ortszeit (naiv) → ISO mit Zeitzone, wie die App sie will."""
    return am.astimezone().isoformat(timespec="seconds")


def gespielt(ereignisse: list[tuple], beginn: datetime, ende: datetime) -> dict[int, list[dict]]:
    """Welche App-Punkte während der Aufnahme auf dem Bildschirm standen, je App-Programm.

    `ereignisse`: (am, app_programm_id, punkt_id), nach Zeit sortiert; bei PDF-Programmen
    sind beide None. Was vor dem Beginn
    zuletzt markiert war, stand zu Beginn auf dem Bildschirm — es zählt mit der Startzeit.
    Jeder Punkt einmal, mit dem Zeitpunkt, an dem er zum ersten Mal dran war."""
    vorher = None
    waehrend = []
    for am, app_id, pid in ereignisse:
        aus_app = app_id is not None and pid is not None
        if am < beginn:
            # Ein danach geöffnetes PDF-Programm (ohne App-ID) löst das App-Programm ab
            vorher = (beginn, app_id, pid) if aus_app else None
        elif am <= ende and aus_app:
            waehrend.append((am, app_id, pid))
    ergebnis: dict[int, list[dict]] = {}
    gesehen: set[tuple] = set()
    for am, app_id, pid in ([vorher] if vorher else []) + waehrend:
        if (app_id, pid) in gesehen:
            continue
        gesehen.add((app_id, pid))
        ergebnis.setdefault(app_id, []).append({"id": pid, "zeit": zeit_iso(am)})
    return ergebnis
