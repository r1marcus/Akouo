"""Automodus: erkennt während der Aufnahme selbständig, wo ein Beitrag anfängt,
was er ist und wann er vorbei ist.

Wird ausdrücklich eingeschaltet und läuft nie von selbst an.

Arbeitsteilung: hier wird nur erkannt. Marker in die Datenbank schreibt die API,
die diesen Zustand abfragt — damit hängt nichts davon ab, ob ein Browser offen ist.

Der Trick für "live": die Aufnahme läuft durch, also muss nichts in Echtzeit
entschieden werden. Erkennt der Modus zwanzig Sekunden zu spät, dass ein Beitrag
begonnen hat, trägt er ihn trotzdem mit dem richtigen Anfangszeitpunkt ein.
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
from dataclasses import asdict, dataclass, field
from typing import Optional

import numpy as np

import classifier
import einordnung
import programm as programm_modul
from boundaries import envelope

TAKT_S = 3.0              # so oft wird nachgesehen
ANSAGE_FENSTER_S = 90.0   # so weit vor einem Beitrag wird nach einer Ansage gesucht
ANSAGE_TAKT_S = 20.0      # nicht öfter als alle 20 s das Modell fragen
ANSAGE_MAX_S = 150.0      # und nie mehr als diese Spanne auf einmal
PROGRAMM_GUELTIG_S = 1200.0  # nach 20 Minuten ist eine Ansage überholt
# So lange nach dem erkannten Beginn eines Beitrags zählt ein Schritt des Dirigenten noch
# als „das hier“. Wer erst weiterblättert, wenn der Chor schon steht, ist trotzdem gemeint;
# wer mitten im Lied schon zum nächsten Punkt geht, nicht mehr.
ZEIGER_NACHLAUF_S = 20.0

# Ueber PROGRAMM_AUTOMATISCH=0 in der .env abschaltbar. Vorher stand hier ein
# hartverdrahtetes True, und die Betriebsanleitung verwies zum Abschalten auf
# eine Code-Aenderung — fuer ein veroeffentlichtes Projekt der falsche Weg.
PROGRAMM_AUTOMATISCH = os.environ.get("PROGRAMM_AUTOMATISCH", "1") == "1"

# Schattenmodus: Die Erkennung läuft bei jeder Aufnahme mit, auch wenn der Automodus aus
# ist. Sie setzt dann keine Marker (die setzt die API nur bei `aktiv`), liefert aber den
# Vorschlag beim Track-Start. Abschaltbar über AUTOMATIK_SCHATTEN=0 in der .env.
SCHATTEN = os.environ.get("AUTOMATIK_SCHATTEN", "1") == "1"

# Beiträge, die der Klang sicher erkennt: eine Predigt ist lange Einzelrede, ein
# Orchester ist instrumental. Sie dienen als Anker.
#
# Der Grund: Angesagt wird am Erntedankfest genau das, was der Klang NICHT trennen
# kann — Gruppenlied, Gemeindegesang, Gedicht, Prosa. Nicht angesagt wurden die
# Predigten und die Orchesterstücke, also das, was der Klang kann. Beide Quellen
# ergänzen sich; gemessen decken sie zusammen 15 von 16 Programmpunkten ab.
#
# Die Anker halten die Warteliste in Takt: an einem Anker gilt alles als erledigt,
# was davor noch offen stand. Ohne das pflanzte sich ein einziger nie angesagter
# Punkt über den ganzen Gottesdienst fort — genau der Fehler, an dem die
# Zuordnung zuerst gescheitert ist.
# Startwert; die API schiebt den Stand aus der Datenbank herein (siehe
# classifier.anwenden und PUT /api/config/erkennung).
ANKER_TYPEN = ("Predigt", "Orchester")


def programm_automatisch_setzen(an: bool) -> None:
    """Ob der Typ aus den Ansagen abgeleitet wird. Entspricht PROGRAMM_AUTOMATISCH
    in der .env, lässt sich aber auch im laufenden Betrieb umstellen."""
    global PROGRAMM_AUTOMATISCH
    PROGRAMM_AUTOMATISCH = bool(an)


def anker_setzen(typen) -> None:
    """Welche Beitragsarten als Anker dienen. Leere Liste wird ignoriert — ohne Anker
    pflanzt sich ein einziger nie angesagter Punkt ueber den ganzen Gottesdienst fort."""
    global ANKER_TYPEN
    if typen:
        ANKER_TYPEN = tuple(typen)


# Titel sind bewusst nur Anzeige und gehen NICHT in Marker oder Dateinamen.
# Gemessen am Erntedankfest: von sechs vergebenen Titeln waren drei richtig. Der
# Typ ist auch bei falscher Zuordnung brauchbar (er passt zur Klasse und steht
# sichtbar im Auswahlfeld), ein falscher Titel dagegen wandert unbemerkt ins
# Archiv. Erst wenn die Zuordnung verlässlich ist, gehören sie in den Export.
@dataclass
class Beitrag:
    nr: int
    start_s: float
    ende_s: Optional[float] = None
    typ: str = "Unbenannt"
    klasse: str = "?"
    sicherheit: float = 0.0
    alternativen: list = field(default_factory=list)
    exportieren: bool = True
    quelle: str = "klang"        # "klang" | "ansage" | "programm" | "text" | "modell"
    liednummer: Optional[int] = None
    titel: Optional[str] = None


class AutoModus:
    def __init__(self, recorder):
        self._recorder = recorder
        self.aktiv = False
        self.beitraege: list[Beitrag] = []
        self._pegel: list[int] = []
        self._spur: list[str] = []      # Sprache/Musik je Fenster, wächst mit
        self._block_s = classifier.BLOCK_MS / 1000.0
        self._wav: Optional[pathlib.Path] = None
        self._task: Optional[asyncio.Task] = None
        self._naechste_nr = 1
        self.fehler: Optional[str] = None
        # Was angesagt wurde und noch aussteht — Stufe 0
        self.programm = programm_modul.Programm()
        self._transkript_gelesen_bis = 0.0
        self._ansage_zuletzt = -1e9
        # Programm des Dirigenten vom Chorbildschirm: {"kennung", "eintraege"}. Bleibt über
        # start() hinweg stehen — der Dirigent öffnet es oft, bevor die Aufnahme läuft.
        self.vorgabe: Optional[dict] = None
        # Wo der Dirigent im Programm stand: (Stelle in der Aufnahme in s, Index)
        self._zeiger: list[tuple[float, int]] = []

    # ── Programm des Dirigenten ─────────────────────────────────────────────
    def vorgabe_setzen(self, kennung: str, eintraege: list, zeiger: Optional[int]) -> dict:
        """Programm und Zeiger vom Chorbildschirm übernehmen.

        Dasselbe Programm kommt bei jedem Schritt des Dirigenten erneut mit — dann ändert
        sich nur der Zeiger, die Warteliste behält, was schon abgehakt ist. Kommt es nach
        einem Neustart des Dienstes zum ersten Mal, wird es wieder aufgebaut."""
        neu = self.vorgabe is None or self.vorgabe.get("kennung") != kennung
        if neu:
            self.vorgabe = {"kennung": kennung, "eintraege": list(eintraege or [])}
            self._zeiger = []
            if self.aktiv or self.laeuft:      # eingeschaltet oder im Schatten
                self.programm = programm_modul.Programm.aus_vorgabe(self.vorgabe["eintraege"])
        if zeiger is not None and (not self._zeiger or self._zeiger[-1][1] != zeiger):
            self._zeiger.append((self._aufnahme_s(), int(zeiger)))
        return {"kennung": kennung, "neu": neu, "zeiger": zeiger}

    def vorgabe_loeschen(self) -> None:
        self.vorgabe = None
        self._zeiger = []
        if self.programm.hat_vorgabe():
            self.programm = programm_modul.Programm()

    def _aufnahme_s(self) -> float:
        """Stelle in der laufenden Aufnahme; vor dem Start 0."""
        status = self._recorder.status()
        if status.get("state") not in ("recording", "paused"):
            return 0.0
        return float(status.get("elapsed_seconds") or 0.0)

    def _zeiger_bei(self, stelle_s: float) -> Optional[int]:
        """Wo stand der Dirigent, als dieser Beitrag anfing?

        Nicht der Zeiger von jetzt: Die Zuordnung fällt erst eine Weile nach dem Beginn,
        und bis dahin kann er schon zum nächsten Punkt weitergeblättert haben."""
        stand = None
        for zeit, index in self._zeiger:
            if zeit <= stelle_s + ZEIGER_NACHLAUF_S:
                stand = index
        return stand

    # ── Steuerung ────────────────────────────────────────────────────────────
    @property
    def laeuft(self) -> bool:
        """Liest die Schleife gerade mit — eingeschaltet oder im Schatten?"""
        return self._task is not None and not self._task.done()

    async def schatten_starten(self) -> None:
        """Die Erkennung ohne Marker mitlaufen lassen. Tut nichts, wenn sie schon läuft,
        keine Aufnahme läuft oder der Schatten abgeschaltet ist."""
        if not SCHATTEN or self.laeuft or self._recorder is None:
            return
        status = self._recorder.status()
        if status.get("state") not in ("recording", "paused") or not status.get("wav_path"):
            return
        self._neu_beginnen(status["wav_path"])
        self._task = asyncio.create_task(self._schleife())

    def _neu_beginnen(self, wav_path) -> None:
        """Von der ersten Sekunde der Aufnahme an neu lesen."""
        self._wav = pathlib.Path(wav_path)
        self._pegel, self._spur, self.beitraege, self._naechste_nr = [], [], [], 1
        self.programm = programm_modul.Programm.aus_vorgabe(
            self.vorgabe["eintraege"] if self.vorgabe else [])
        # Was vor der Aufnahme geblättert wurde, gilt ab ihrem Anfang
        self._zeiger = [(0.0, self._zeiger[-1][1])] if self._zeiger else []
        self._transkript_gelesen_bis = 0.0
        self._ansage_zuletzt = -1e9
        self.fehler = None

    async def start(self) -> dict:
        if self.aktiv:
            return self.status()
        status = self._recorder.status()
        if status.get("state") not in ("recording", "paused"):
            return {"status": "error", "message": "Automodus braucht eine laufende Aufnahme"}
        if self.laeuft:
            # Der Schatten hat die Aufnahme schon ab der ersten Sekunde gelesen. Er wird
            # einfach scharf geschaltet: die API legt für alles bisher Erkannte Marker an,
            # genau wie früher nach dem Einschalten. Neu anfangen hieße, ihn abzubrechen,
            # während ein Analysefaden noch in seine Listen schreibt.
            self.aktiv = True
            return self.status()
        self._neu_beginnen(status["wav_path"])
        self.aktiv = True
        self._task = asyncio.create_task(self._schleife())
        return self.status()

    async def stop(self) -> dict:
        """Automodus aus. Die Erkennung läuft im Schatten weiter (ohne Marker), solange
        aufgenommen wird — sie liefert weiter den Vorschlag beim Track-Start."""
        self.aktiv = False
        if not SCHATTEN:
            self._abbrechen()
        return self.status()

    def _abbrechen(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None

    def status(self) -> dict:
        return {
            "aktiv": self.aktiv,
            # Läuft ohne Marker mit: Vorschläge ja, Marker nein
            "schatten": self.laeuft and not self.aktiv,
            "gelesen_s": round(len(self._pegel) * self._block_s, 1),
            "fehler": self.fehler,
            "beitraege": [asdict(b) for b in self.beitraege],
            "programm": [asdict(e) for e in self.programm.eintraege],
            "vorgabe": self.vorgabe["kennung"] if self.vorgabe else None,
            "zeiger": self._zeiger[-1][1] if self._zeiger else None,
        }

    # ── Schleife ─────────────────────────────────────────────────────────────
    async def _schleife(self):
        try:
            while True:
                await asyncio.sleep(TAKT_S)
                rek = self._recorder.status()
                zustand = rek.get("state")
                # Eine neue Aufnahme, bevor dieser Takt das Ende gesehen hat (Stopp und
                # Start binnen drei Sekunden), gilt ebenfalls als Ende dieser hier.
                andere = rek.get("wav_path") and pathlib.Path(rek["wav_path"]) != self._wav
                if zustand not in ("recording", "paused") or andere:
                    # Aufnahme vorbei: der Modus hat nichts mehr zu tun. Bleibt er an,
                    # zeigt das Dashboard weiter die Beiträge der alten Session und
                    # liest an einer Datei, die niemand mehr schreibt. Gilt für den
                    # Schatten genauso.
                    self.aktiv = False
                    self._task = None
                    self.beitraege, self._pegel, self._spur = [], [], []
                    self.programm = programm_modul.Programm()
                    # Das Programm galt für diesen Gottesdienst, nicht für den nächsten
                    self.vorgabe, self._zeiger = None, []
                    return
                if zustand != "recording":
                    continue          # Pause: nichts lesen, aber wach bleiben
                try:
                    await asyncio.to_thread(self._aktualisieren)
                    self.fehler = None
                except Exception as exc:          # noqa: BLE001 — nie die Aufnahme gefährden
                    self.fehler = str(exc)
        except asyncio.CancelledError:
            return

    def _aktualisieren(self):
        """Pegel nachladen, Grenzen neu bestimmen, offenen Beitrag nachschärfen."""
        ab = len(self._pegel) * self._block_s
        neu, _, block_s = envelope(self._wav, ab, None, block_ms=classifier.BLOCK_MS)
        self._block_s = block_s
        if neu:
            self._pegel.extend(neu)
        if len(self._pegel) < int(classifier.MIN_BEITRAG_S / self._block_s):
            return

        self._spur_nachziehen()
        self._ansagen_mitlesen()
        grenzen = self._grenzen_aus_pegel()
        grenzen = self._an_klassenwechsel_teilen(grenzen)
        self._grenzen_uebernehmen(grenzen)
        self._offenen_nachschaerfen()

    def _grenzen_aus_pegel(self) -> list:
        """Dieselbe Stille-Logik wie im Nachhinein, nur auf dem laufenden Pegel.

        Zwei Schwellen: die Stille-Schwelle bestätigt einen Beitrag, der Anfang wird
        dann über classifier.start_vorziehen an den leisen Einsatz zurückgezogen. Live
        ist das nötiger als im Nachhinein — der Grundpegel wird aus dem bisher
        Gehörten geschätzt und steigt mit jedem lauten Beitrag.
        """
        pegel = np.array(self._pegel)
        schwelle = float(np.percentile(pegel, 20)) + classifier.STILLE_UEBER_GRUND_DB
        laut = pegel > schwelle
        min_stille = int(classifier.MIN_STILLE_S / self._block_s)
        min_beitrag = int(classifier.MIN_BEITRAG_S / self._block_s)
        # Abgeschlossene Beiträge sind fest: in sie hinein darf kein Anfang wandern,
        # sonst überlappte er sie und würde als derselbe Beitrag wiedererkannt.
        fest = [round(b.ende_s / self._block_s) for b in self.beitraege if b.ende_s is not None]

        def anfang(start: int, voriges_ende: int) -> float:
            grenze = max([voriges_ende] + [e for e in fest if e <= start])
            return classifier.start_vorziehen(pegel, start, grenze, self._block_s) * self._block_s

        segmente, start, stille, voriges_ende = [], None, 0, 0
        for i, ist_laut in enumerate(laut):
            if ist_laut:
                if start is None:
                    start = i
                stille = 0
            else:
                stille += 1
                if start is not None and stille >= min_stille:
                    ende = i - stille + 1
                    if ende - start >= min_beitrag:
                        segmente.append((anfang(start, voriges_ende), ende * self._block_s))
                        voriges_ende = ende
                    start = None
        if start is not None and len(laut) - start >= min_beitrag:
            segmente.append((anfang(start, voriges_ende), None))   # None = läuft noch
        return segmente

    def _ansagen_mitlesen(self):
        """Jede neue Transkriptzeile darauf ansehen, ob dort etwas angekündigt wird.

        Unabhängig von den Beitragsgrenzen: eine Vermeldung kann das halbe
        Restprogramm ansagen, lange bevor der nächste Beitrag beginnt.
        """
        if self.programm.hat_vorgabe():
            # Das gedruckte Programm des Dirigenten ist vollständig, eine Ansage nennt
            # meist nur die nächsten zwei, drei Punkte — und würde den Rest verdrängen.
            return
        jetzt = len(self._pegel) * self._block_s
        if jetzt - self._ansage_zuletzt < ANSAGE_TAKT_S:
            return                      # Bremse: sonst liefe alle 3 s eine Modellanfrage
        # Nie mehr als ANSAGE_MAX_S auf einmal. Ohne diese Grenze ginge beim ersten
        # Takt nach dem Einschalten das ganze bisherige Transkript ans Modell.
        von = max(self._transkript_gelesen_bis, jetzt - ANSAGE_MAX_S)
        zeilen = self._transkript_zeilen(von, jetzt)
        self._ansage_zuletzt = jetzt
        if not zeilen:
            return
        self._transkript_gelesen_bis = jetzt
        text = " ".join(z.get("text", "").strip() for z in zeilen)
        if not programm_modul.lohnt_anfrage(text):
            return
        neue = programm_modul.lies_ansage(text)
        if neue:
            self.programm.uebernehmen(neue, bei_s=zeilen[0].get("start", jetzt))

    def _spur_nachziehen(self):
        """Klassenspur um die inzwischen vollständigen Fenster verlängern.

        Mitlaufend statt im Nachhinein: eine zwanzigminütige Predigt bei jedem Takt
        neu durchzurechnen wäre zu teuer, ein einzelnes Fenster kostet nichts.
        """
        jetzt = len(self._pegel) * self._block_s
        fenster = classifier.KLASSEN_FENSTER_S
        while (len(self._spur) + 1) * fenster <= jetzt:
            von = len(self._spur) * fenster
            # Läuft im Analysefaden (asyncio.to_thread), die Korrelation kostet hier nichts
            signal, rate, korrelation = classifier._lade(self._wav, von, von + fenster)
            f = classifier.merkmale(signal, rate, korrelation)
            self._spur.append(
                "?" if f is None else
                ("Sprache" if classifier._stimmen_fuer_sprache(f) >= classifier.STIMMEN_FUER_SPRACHE
                 else "Musik"))

    def _klassenwechsel(self) -> list:
        """Zeitpunkte, an denen die geglättete Klasse dauerhaft umschlägt."""
        halten = max(1, int(classifier.KLASSEN_HALTEN_S / classifier.KLASSEN_FENSTER_S))
        if len(self._spur) < 2 * halten:
            return []
        geglaettet = []
        for i in range(len(self._spur)):
            f = self._spur[max(0, i - halten // 2): i + halten // 2 + 1]
            geglaettet.append(max(set(f), key=f.count))
        wechsel = [i for i in range(halten, len(geglaettet) - halten)
                   if geglaettet[i] != geglaettet[i - 1]]
        gefiltert = [w for j, w in enumerate(wechsel) if j == 0 or w - wechsel[j - 1] > halten]
        return [w * classifier.KLASSEN_FENSTER_S for w in gefiltert]

    def _an_klassenwechsel_teilen(self, grenzen: list) -> list:
        """Zwischen einem Chorlied und der Ansage danach liegt oft keine Pause."""
        wechsel = self._klassenwechsel()
        if not wechsel:
            return grenzen
        fein = []
        for start, ende in grenzen:
            schluss = ende if ende is not None else len(self._pegel) * self._block_s
            innen = [w for w in wechsel
                     if start + classifier.MIN_BEITRAG_S < w < schluss - classifier.MIN_BEITRAG_S]
            punkte = [start] + innen + [schluss]
            for i in range(len(punkte) - 1):
                letztes = (i == len(punkte) - 2)
                fein.append((punkte[i], ende if (letztes and ende is None) else punkte[i + 1]))
        return fein

    def _grenzen_uebernehmen(self, grenzen: list):
        """Neue Beiträge anlegen, beendete abschließen. Bestehende nie verschieben —
        der Tontechniker soll sich darauf verlassen können, dass nichts springt."""
        for start, ende in grenzen:
            # Über Überlappung wiedererkennen, nicht über den Startpunkt. Am Anfang
            # einer Aufnahme pendelt sich der geschätzte Ruhepegel erst ein, dadurch
            # wandert der erkannte Anfang desselben Stücks um bis zu einer Minute
            # nach vorn — mit Startpunkt-Vergleich entstanden daraus drei Marker für
            # ein Orchesterstück.
            schluss = ende if ende is not None else len(self._pegel) * self._block_s
            # Beiträge dürfen sich NICHT überlappen. Jede Überschneidung, und sei sie
            # klein, bedeutet dasselbe Stück — alles andere erzeugt zwei Marker über
            # derselben Zeit. Eine Schwelle von "mehr als die Hälfte" hatte im Betrieb
            # bei 23 von nötigen 25 Sekunden versagt und ein Lied in zwei Marker
            # zerlegt, einen davon als Ansage.
            treffer = None
            for b in self.beitraege:
                b_ende = b.ende_s if b.ende_s is not None else schluss
                if min(schluss, b_ende) > max(start, b.start_s):
                    treffer = b
                    break
            # Wandert der Anfang nach vorn, korrigieren statt neu anlegen — aber nur
            # solange der Beitrag noch läuft, sonst springt Gesetztes nachträglich weg.
            if treffer is not None and treffer.ende_s is None and start < treffer.start_s:
                treffer.start_s = round(start, 2)
                # Der Bereich ist jetzt ein anderer, also neu bewerten: ein Lied, das
                # zwischendurch nach Sprache klang, soll nicht als Ansage stehen bleiben.
                if treffer.quelle == "klang":
                    self._einschaetzen(treffer, bis=schluss)
            if treffer is None:
                b = Beitrag(nr=self._naechste_nr, start_s=round(start, 2))
                self._naechste_nr += 1
                self._ansage_auswerten(b)
                self.beitraege.append(b)
                treffer = b
            if ende is not None and treffer.ende_s is None:
                treffer.ende_s = round(ende, 2)
                self._einschaetzen(treffer)     # fertiger Beitrag: endgültig bewerten

    def _offenen_nachschaerfen(self):
        """Der laufende Beitrag wird bei jedem Takt neu bewertet — die Einschätzung
        wird mit wachsender Dauer von selbst schärfer (Längen schließen Typen aus)."""
        offen = next((b for b in self.beitraege if b.ende_s is None), None)
        if offen is None:
            return
        jetzt = len(self._pegel) * self._block_s
        if jetzt - offen.start_s < 4:
            return
        self._einschaetzen(offen, bis=jetzt)

    def _einschaetzen(self, b: Beitrag, bis: Optional[float] = None):
        erwartet = [b.typ] if b.quelle == "ansage" else None
        e = classifier.klassifiziere_bereich(self._wav, b.start_s, bis or b.ende_s, erwartet)
        if e is None:
            return
        # Kein Gesang zu hören schlägt jede Ansage: wenn es instrumental klingt, ist
        # es Orchester, auch wenn vorher etwas anderes angekündigt wurde.
        if b.quelle == "ansage" and e.typ == "Orchester" and b.typ != "Orchester":
            b.quelle = "klang"
        # Typ und Klasse müssen zueinander passen. Sagt die Ansage "Gedicht", es klingt
        # aber nach Musik, hat sie sich auf etwas anderes bezogen — dann zählt der Klang.
        erlaubt = tuple(classifier.MUSIK_TYPEN if e.klasse == "Musik" else classifier.SPRACH_TYPEN) + \
            tuple(t for t, k in classifier.NUR_AUF_ANSAGE.items() if k == e.klasse)
        if b.quelle == "ansage" and b.typ not in erlaubt:
            b.quelle = "klang" 
        b.klasse = e.klasse
        b.sicherheit = e.sicherheit
        b.alternativen = e.alternativen[:3]

        # Veto aus dem Text: Whisper wiederholt sich bei Gesang und wirft bei Musik
        # Füllsätze aus. Das schlägt die Akustik, weil es nur anschlägt, wenn es
        # sicher ist — gemessen 7 von 7 richtig, kein Fehlalarm bei echter Sprache.
        if e.klasse == "Sprache":
            gesungen, grund = classifier.gesang_aus_text(
                self._transkript_zeilen(b.start_s, bis or b.ende_s))
            if gesungen:
                b.klasse = "Musik"
                b.quelle = "text"
                b.sicherheit = 0.8
                if b.typ not in classifier.MUSIK_TYPEN:
                    rang = classifier._typ_vermutung("Musik", (bis or b.ende_s) - b.start_s,
                                                     None, None)
                    b.typ, b.alternativen = rang[0], rang[1:4]
                b.exportieren = b.typ not in classifier.NICHT_EXPORTIEREN
                return
        # Steht in der Warteliste etwas, das zur erkannten Klasse passt? Dann ist das
        # verlässlicher als jede Vermutung aus Länge und Klangfarbe.
        # Anker: Predigt und Orchester erkennt der Klang sicher. Der Typ bleibt, und
        # die Warteliste wird an dieser Stelle neu ausgerichtet.
        mit_programm = PROGRAMM_AUTOMATISCH or self.programm.hat_vorgabe()
        if b.quelle == "klang" and mit_programm and e.typ in ANKER_TYPEN \
                and e.sicherheit >= 0.8:
            self._anker_setzen(e.typ)
            b.typ = e.typ
            b.exportieren = b.typ not in classifier.NICHT_EXPORTIEREN
            return

        if b.quelle == "klang" and mit_programm:
            zuordnung = self._aus_programm(b, e.klasse)
            if zuordnung is not None:
                b.typ, b.titel = zuordnung.typ, zuordnung.titel
                b.quelle = "programm"
                b.sicherheit = 0.9
                b.exportieren = b.typ not in classifier.NICHT_EXPORTIEREN
                return

        if b.quelle not in ("ansage", "programm"):   # Ansage schlägt Klang
            b.typ = e.typ
            # Orchester gegen Chorlied mit Begleitung trennt die Klangfarbe schlecht,
            # der Text gut: wo niemand singt, schreibt Whisper nur Füllsätze.
            if e.klasse == "Musik" and b.typ in classifier.MUSIK_TYPEN and b.typ != "Orchester":
                ende = bis or b.ende_s
                if self._transkript_reicht_bis(ende) and classifier.klingt_instrumental(
                        self._transkript_zeilen(b.start_s, ende), ende - b.start_s):
                    b.typ = "Orchester"
                    b.quelle = "text"
            # Ein Gebet klingt wie eine Predigt — nur der Text verrät es.
            if e.klasse == "Sprache":
                text = self._transkript(b.start_s, bis or b.ende_s)
                if text and classifier.ist_gebet(text)[0]:
                    b.typ = "Gebet"
                    b.quelle = "text"
        b.exportieren = b.typ not in classifier.NICHT_EXPORTIEREN

    def _klasse_von(self, typ: str) -> Optional[str]:
        if typ in classifier.MUSIK_TYPEN:
            return "Musik"
        if typ in classifier.SPRACH_TYPEN:
            return "Sprache"
        return classifier.NUR_AUF_ANSAGE.get(typ)

    def _anker_setzen(self, typ: str):
        """Die Warteliste an einem sicher erkannten Beitrag neu ausrichten.

        Alles, was vor diesem Anker noch offen stand, ist entweder gelaufen und
        übersehen worden oder ausgefallen — in beiden Fällen kommt es nicht mehr.
        So bleibt ein Versatz auf die Strecke bis zum nächsten Anker begrenzt.
        """
        for eintrag in self.programm.offen():
            eintrag.erledigt = True
            if eintrag.typ == typ:
                return

    def _aus_programm(self, b: Beitrag, klasse: str):
        """Passt einer der nächsten angesagten Punkte auf diesen Beitrag?

        Ein falsch zugeordneter Titel wandert unbemerkt ins Archiv, während ein
        fehlender nur fehlt — deshalb höchstens drei Einträge vorausschauen und
        eine Ansage nicht ewig gelten lassen.
        """
        gezeigt = self._vom_dirigenten(b, klasse)
        if gezeigt is not None:
            return gezeigt
        for abstand, eintrag in enumerate(self.programm.offen()[:3]):
            if self._klasse_von(eintrag.typ) != klasse:
                continue
            if not eintrag.vorgabe and b.start_s - eintrag.angekuendigt_bei_s > PROGRAMM_GUELTIG_S:
                return None          # zu lange her, die Liste ist wohl überholt
            for ueberholt in self.programm.offen()[:abstand]:
                ueberholt.erledigt = True     # der ist ausgefallen
            eintrag.erledigt = True
            return eintrag
        return None

    def _vom_dirigenten(self, b: Beitrag, klasse: str):
        """Der Punkt, auf dem der Dirigent beim Beginn dieses Beitrags stand.

        Nur ein Hinweis: Passt die Klasse nicht (er steht auf dem Chorlied, gehört wird
        aber noch die Predigt), zählt er nicht, und die Warteliste entscheidet wie sonst.
        Passt sie, ist alles davor gelaufen oder ausgefallen."""
        index = self._zeiger_bei(b.start_s)
        if index is None:
            return None
        offen = self.programm.offen()
        for stelle, eintrag in enumerate(offen):
            if eintrag.index != index:
                continue
            if self._klasse_von(eintrag.typ) != klasse:
                return None
            for vorher in offen[:stelle]:
                vorher.erledigt = True
            eintrag.erledigt = True
            return eintrag
        return None

    # ── Ansagen ──────────────────────────────────────────────────────────────
    def _ansage_auswerten(self, b: Beitrag):
        """Wurde kurz vorher angesagt, was jetzt kommt? Das schlägt den Klang —
        "unser Chor singt" gegen "wir singen gemeinsam" hört man nicht."""
        text = self._transkript(b.start_s - ANSAGE_FENSTER_S, b.start_s)
        if not text:
            return
        a = classifier.erkenne_ankuendigung(text)
        if a is None:
            return
        b.typ = a["erwartet"]
        b.quelle = "ansage"
        b.sicherheit = 0.9
        b.liednummer = a.get("liednummer")
        b.exportieren = a["exportieren"]

    def _transkript_zeilen(self, von_s: float, bis_s: float) -> list:
        """Einzelne Whisper-Zeilen — als Fließtext wäre die Wiederholung nicht mehr
        zu erkennen, und genau die ist das Signal."""
        pfad = self._wav.parent / "transcript.jsonl"
        if not pfad.exists():
            return []
        zeilen = []
        try:
            with open(pfad, encoding="utf-8") as f:
                for roh in f:
                    try:
                        e = json.loads(roh)
                    except ValueError:
                        continue
                    if von_s <= e.get("start", 0) <= bis_s:
                        zeilen.append(e)
        except OSError:
            return []
        return zeilen

    def _transkript_reicht_bis(self, bis_s: float) -> bool:
        """Ist bis hierher schon mitgeschrieben? Live hinkt Whisper rund 10 s hinterher,
        und ohne Transkript sähe jedes Lied textlos aus — also instrumental."""
        zeilen = self._transkript_zeilen(bis_s - 5, float("inf"))
        return bool(zeilen)

    def _transkript(self, von_s: float, bis_s: float) -> str:
        pfad = self._wav.parent / "transcript.jsonl"
        if not pfad.exists():
            return ""
        teile = []
        try:
            with open(pfad, encoding="utf-8") as f:
                for zeile in f:
                    try:
                        e = json.loads(zeile)
                    except ValueError:
                        continue
                    if von_s <= e.get("start", 0) <= bis_s:
                        teile.append(e.get("text", "").strip())
        except OSError:
            return ""
        return " ".join(teile)


# ── Nachlauf: die ganze Aufnahme in einem Zug ───────────────────────────────
def _modell_fragen(modus: "AutoModus", b: Beitrag) -> None:
    """Stufe 3 für gesprochene Beiträge. Ansage und Programm bleiben unangetastet —
    eine Ansage ist eine Tatsachenaussage, das Modell nur eine Vermutung."""
    if b.klasse != "Sprache" or b.quelle not in ("klang", "text") or b.ende_s is None:
        return
    ergebnis = einordnung.ordne_ein(modus._transkript(b.start_s, b.ende_s), b.ende_s - b.start_s)
    if ergebnis is None:
        return
    typ, _grund = ergebnis
    if typ != b.typ:
        b.alternativen = [b.typ] + [t for t in b.alternativen if t not in (typ, b.typ)][:2]
        b.typ = typ
    b.quelle = "modell"
    b.exportieren = b.typ not in classifier.NICHT_EXPORTIEREN


# Stufe 3 beim Neu-Erkennen. Gemessen am 6. November 2026 über 120 von Hand bestätigte
# Tracks: ohne 70/120, mit qwen2.5:14b 68/120 — Prosa blieb 0/7 (auch das Modell hört eine
# Predigt), Gedichte wurden schlechter. Darum aus, bis ein Modell messbar besser trifft:
# EINORDNUNG_AN=1 in der .env schaltet sie ein, scripts/pruefe_typen.py misst nach.
EINORDNUNG_AN = os.environ.get("EINORDNUNG_AN", "0") == "1"


def nachlauf(wav_path, mit_modell: Optional[bool] = None) -> list[dict]:
    """Erkennt eine fertige Aufnahme noch einmal von vorn bis hinten.

    Live muss der Modus mit dem auskommen, was bisher gelaufen ist: der Ruhepegel
    pendelt sich am Anfang erst ein, ein fertiger Beitrag wird nie mehr verschoben,
    und Ansagen von vor dem Einschalten bleiben ungelesen. Hinterher liegt alles
    vor — Pegel über den ganzen Gottesdienst, das ganze Transkript.

    Die Reihenfolge bleibt die des Live-Betriebs, damit die Warteliste der Ansagen
    sich genauso füllt und leert: was vor einem Beitrag gesagt wurde, ist bekannt,
    bevor er beginnt; bewertet wird er erst, wenn auch das gelesen ist, was während
    ihm gesagt wurde. Nur eben mit fertigen Grenzen statt mitlaufenden.
    """
    modus = AutoModus(recorder=None)
    modus._wav = pathlib.Path(wav_path)
    grenzen = classifier.finde_beitraege(modus._wav)
    gelesen_bis = 0.0

    def ansagen_bis(bis_s: float) -> None:
        nonlocal gelesen_bis
        # Häppchen wie live: nie mehr als ANSAGE_MAX_S auf einmal ans Modell
        while gelesen_bis < bis_s:
            stueck_ende = min(bis_s, gelesen_bis + ANSAGE_MAX_S)
            zeilen = [z for z in modus._transkript_zeilen(gelesen_bis, stueck_ende)
                      if z.get("start", 0) < stueck_ende]
            gelesen_bis = stueck_ende
            if not PROGRAMM_AUTOMATISCH or not zeilen:
                continue
            text = " ".join(z.get("text", "").strip() for z in zeilen)
            if not programm_modul.lohnt_anfrage(text):
                continue
            neue = programm_modul.lies_ansage(text)
            if neue:
                modus.programm.uebernehmen(neue, bei_s=zeilen[0].get("start", gelesen_bis))

    for nr, (start, ende) in enumerate(grenzen, start=1):
        ansagen_bis(start)
        b = Beitrag(nr=nr, start_s=round(start, 2), ende_s=round(ende, 2))
        modus._ansage_auswerten(b)
        ansagen_bis(ende)
        modus._einschaetzen(b)
        if EINORDNUNG_AN if mit_modell is None else mit_modell:
            _modell_fragen(modus, b)
        modus.beitraege.append(b)
    return [asdict(b) for b in modus.beitraege]
