"""Vermeldungen: Datum ausrechnen, Belege prüfen, suchen und als Entwurf einreichen.

Sprachmodell, whisper und die Gemeinde-App sind nachgebaut (httpx.MockTransport) — es geht
nichts hinaus. Übernehmen, Kalender-Abgleich und Wiedererkennen prüft die App selbst
(Church_Tool, backend/apps/vermeldungen/tests).
"""
import json
import sys
from datetime import date

import httpx

sys.path.insert(0, "audio_service")

import vermeldungen as v  # noqa: E402

SONNTAG = date(2026, 11, 8)        # ein Sonntag

TRANSKRIPT = ("Liebe Geschwister, nächsten Samstag um 17 Uhr ist Straßenevangelisation in Freiburg. "
              "Bitte betet für Aaron, er liegt auf der Intensivstation. "
              "Die Kollekte heute ist für die Mission.")


def test_datum_gegen_den_gottesdienst_ausrechnen():
    assert v.datum_aus("nächsten Samstag um 17 Uhr", SONNTAG) == date(2026, 11, 14)
    assert v.datum_aus("am Sonntag", SONNTAG) == date(2026, 11, 15)          # nicht heute
    assert v.datum_aus("übernächsten Freitag", SONNTAG) == date(2026, 11, 20)
    assert v.datum_aus("nächste Woche Dienstag", SONNTAG) == date(2026, 11, 10)
    assert v.datum_aus("morgen Abend", SONNTAG) == date(2026, 11, 9)
    assert v.datum_aus("Sonntag morgens", SONNTAG) == date(2026, 11, 15)     # "morgens" ist nicht "morgen"
    assert v.datum_aus("am 23.", SONNTAG) == date(2026, 11, 23)
    assert v.datum_aus("am 3.", SONNTAG) == date(2026, 12, 3)                # schon vorbei → nächster Monat
    assert v.datum_aus("am 6. Januar", SONNTAG) == date(2027, 1, 6)
    assert v.datum_aus("am 24.12.", SONNTAG) == date(2026, 12, 24)
    assert v.datum_aus("demnächst", SONNTAG) is None


def test_belege_muessen_im_transkript_stehen():
    assert v.belegt("nächsten Samstag um 17 Uhr ist Straßenevangelisation", TRANSKRIPT)
    assert not v.belegt("Gemeindeversammlung am Mittwoch um 19 Uhr", TRANSKRIPT)


def test_aufbereiten_verwirft_unbelegtes():
    roh = [
        {"art": "termin", "titel": "Straßenevangelisation", "wann": "nächsten Samstag um 17 Uhr",
         "uhrzeit": "17:00", "ort": "Freiburg", "beleg": "nächsten Samstag um 17 Uhr ist Straßenevangelisation in Freiburg"},
        {"art": "gebetsanliegen", "titel": "Gebet für Aaron", "beleg": "Bitte betet für Aaron, er liegt auf der Intensivstation"},
        {"art": "termin", "titel": "Erfunden", "wann": "Mittwoch", "beleg": "Gemeindeversammlung am Mittwoch um 19 Uhr"},
        {"art": "termin", "titel": "Ohne Datum", "wann": "demnächst", "beleg": "Die Kollekte heute ist für die Mission"},
    ]
    e = v.aufbereiten(roh, TRANSKRIPT, SONNTAG)
    assert [x["titel"] for x in e] == ["Straßenevangelisation", "Gebet für Aaron", "Ohne Datum"]
    assert (e[0]["datum"], e[0]["uhrzeit"], e[0]["pruefen"]) == ("2026-11-14", "17:00", False)
    assert e[1]["pruefen"] is False and e[1]["datum"] == ""
    assert e[2]["pruefen"] is True               # ohne Datum: in der App zum Prüfen markiert


def test_datum_notfalls_aus_dem_zitat():
    """06.11.: Das Modell gab nur "17 Uhr" als Zeitpunkt — das "morgen" stand im Zitat."""
    text = "Wir sind morgen mit einigen Geschwistern ab 17 Uhr auf einer Straßenevangelisation in Freiburg."
    freitag = date(2026, 11, 6)
    e = v.aufbereiten([{"art": "termin", "titel": "Straßenevangelisation", "wann": "17 Uhr", "uhrzeit": "17:00",
                        "beleg": text}], text, freitag)
    assert (e[0]["datum"], e[0]["pruefen"]) == ("2026-11-07", False)
    # Gebetsanliegen nicht: "heute die OP bekommen" ist kein Datum, bis zu dem es gilt
    g = v.aufbereiten([{"art": "gebetsanliegen", "titel": "Aaron", "beleg": "Aaron hat heute die OP bekommen"}],
                      "Aaron hat heute die OP bekommen", freitag)
    assert g[0]["datum"] == ""


# ─── Suchen ────────────────────────────────────────────────────────────────

# Wie am 8. November abends: Chorlied, dann die Vermeldungen, Segen, dann Amen-Rauschen.
ZEILEN = [
    (4403, "Segeslos in Jesu Namen. Kommst auch du zu."),
    (4430, "Wie freut sich meine Seele heute?"),
    (4439, "Wie freut sich meine Seele heute?"),
    (4457, "Geschwister, wir sind zum Schluss gekommen, auch mit unserem zweiten Gottesdienst."),
    (4475, "Unsere Schwester Nelly Greiner schreibt herzlichen Dank für eine Karte."),
    (4495, "Unser nächster Gottesdienst ist am Dienstag 19 Uhr, die Bibelstunde, alle herzlich eingeladen."),
    (4504, "Wir wollen unser Gottesdienst somit auch abschließen mit dem Lied 179."),
    (4591, "Herr Jesus, herzlichen Dank für deinen reichen Segen an diesem Sonntag."),
    (4660, "Niemand sollte in Ägypten bleiben. Herr, das ist unser Gebet."),
    (4710, "Amen."),
    (4719, "Amen."),
]


def _aufnahme(tmp_path, zeilen=ZEILEN):
    ordner = tmp_path / "2026-11-08_Sonntagabend_001"
    ordner.mkdir()
    with open(ordner / "transcript.jsonl", "w", encoding="utf-8") as f:
        for start, text in zeilen:
            f.write(json.dumps({"start": start, "end": start + 9, "text": text}, ensure_ascii=False) + "\n")
    return ordner / "aufnahme.wav"


def _check(text):
    return any(w in text for w in ("Schwester", "nächster Gottesdienst", "eingeladen"))


def test_fenster_lassen_rauschen_weg():
    zeilen = [{"start": s, "end": s + 9, "text": t} for s, t in ZEILEN]
    stuecke = v.fenster(zeilen)
    texte = [z["text"] for f in stuecke for z in f]
    assert "Amen." not in texte
    assert texte.count("Wie freut sich meine Seele heute?") == 1     # Wiederholung fällt weg
    assert all(f[-1]["start"] - f[0]["start"] < v.FENSTER_S for f in stuecke)


def test_finde_sucht_nur_wo_der_check_ja_sagt(tmp_path):
    wav = _aufnahme(tmp_path)
    gehoert, gelesen = [], []

    def hoeren(w, von, bis):
        gehoert.append((von, bis))
        return [{"start": von + 50, "end": von + 58, "text": " Am Dienstag um 19 Uhr ist Bibelstunde,"},
                {"start": von + 58, "end": von + 63, "text": " alle sind eingeladen."}]

    def lesen(text, bezug):
        gelesen.append(text)
        return v.aufbereiten([{"art": "termin", "titel": "Bibelstunde", "wann": "Dienstag", "uhrzeit": "19:00",
                               "beleg": "Am Dienstag um 19 Uhr ist Bibelstunde, alle sind eingeladen"}], text, bezug)

    r = v.finde(str(wav), [{"von": 4380, "bis": 1e7, "grund": "nachlauf"}], SONNTAG,
                pruefen=_check, hoeren=hoeren, lesen=lesen)
    ja = [s for s in r["stuecke"] if s["vermeldung"]]
    assert ja and all(4440 <= s["von"] < 4520 for s in ja)
    assert len(r["bloecke"]) == 1 and len(gehoert) == 1
    von, bis = gehoert[0]
    assert von <= ja[0]["von"] - v.POLSTER_S + 0.01 and bis >= ja[-1]["bis"]
    assert gelesen == ["Am Dienstag um 19 Uhr ist Bibelstunde, alle sind eingeladen."]
    e = r["eintraege"][0]
    assert (e["datum"], e["uhrzeit"]) == ("2026-11-10", "19:00")
    assert (e["beleg_von_s"], e["beleg_bis_s"]) == (von + 50, von + 63)


def test_finde_ohne_whisper_nimmt_das_live_transkript(tmp_path):
    wav = _aufnahme(tmp_path)
    gelesen = []
    v.finde(str(wav), [{"von": 4380, "bis": 1e7, "grund": "nachlauf"}], SONNTAG,
            pruefen=_check, hoeren=lambda *a: None, lesen=lambda t, b: gelesen.append(t) or [])
    assert "Nelly Greiner" in gelesen[0] and "Bibelstunde" in gelesen[0]


def test_marker_bereich_braucht_keinen_check(tmp_path):
    wav = _aufnahme(tmp_path)
    gefragt = []
    r = v.finde(str(wav), [{"von": 4450, "bis": 4520, "grund": "marker"}], SONNTAG,
                pruefen=lambda t: gefragt.append(t) or False,
                hoeren=lambda w, von, bis: [{"start": von, "end": bis, "text": " Text"}],
                lesen=lambda t, b: [])
    assert gefragt == [] and r["bloecke"] == [[4450.0, 4520.0]]


def test_nichts_dahinter_ist_kein_fehler(tmp_path):
    """Zu früh gestoppt: hinter der Predigt steht nichts — dann gibt es keine Vermeldungen."""
    wav = _aufnahme(tmp_path, zeilen=[(4710, "Amen."), (4719, "Amen.")])
    r = v.finde(str(wav), [{"von": 4700, "bis": 1e7, "grund": "nachlauf"}], SONNTAG,
                pruefen=lambda t: True, hoeren=lambda *a: [], lesen=lambda t, b: [])
    assert r == {"eintraege": [], "stuecke": [], "bloecke": []}


def test_modell_weg_gibt_none(tmp_path):
    wav = _aufnahme(tmp_path)
    assert v.finde(str(wav), [{"von": 0, "bis": 1e7, "grund": "nachlauf"}], SONNTAG,
                   pruefen=lambda t: None) is None


def test_beleg_zeit_findet_das_zitat_ueber_segmentgrenzen():
    segmente = [{"start": 10, "end": 13, "text": " Wir werden noch einmal beten und Bruder Johann Dirksen sch"},
                {"start": 13, "end": 15, "text": "reibt, wir sind morgen mit einigen"},
                {"start": 15, "end": 19, "text": " Geschwistern ab 17 Uhr auf einer Straßenevangelisation in"},
                {"start": 19, "end": 20, "text": " Freiburg."}]
    assert v.beleg_zeit("wir sind morgen mit einigen Geschwistern ab 17 Uhr", segmente) == (13, 19)
    assert v.beleg_zeit("Gemeindeversammlung am Mittwoch", segmente) is None


# ─── Einreichen ────────────────────────────────────────────────────────────

QUELLE = {"system": "akouo", "session": 37, "datum": "2026-11-08", "gottesdienst": "Sonntagabend"}
EINTRAG = {"art": "termin", "titel": "Bibelstunde", "text": "", "wann": "Dienstag", "datum": "2026-11-10",
           "uhrzeit": "19:00", "ende": "", "ort": "", "tageszeit": "abends",
           "beleg": "am Dienstag um 19 Uhr ist Bibelstunde", "pruefen": False,
           "beleg_von_s": 4495.0, "beleg_bis_s": 4504.0}


def _app():
    gesendet = []

    def antwort(request: httpx.Request) -> httpx.Response:
        gesendet.append(request)
        return httpx.Response(200, json={"quelle": "akouo:37", "pruefen_pfad": "/verwaltung/vermeldungen",
                                         "eintraege": [{"index": 0, "status": "neu", "audio": True}]})
    return httpx.Client(base_url="https://app.test", transport=httpx.MockTransport(antwort)), gesendet


def test_einreichen_mit_hoerprobe(monkeypatch, tmp_path):
    client, gesendet = _app()
    schnitte = []
    monkeypatch.setattr(v, "hoerprobe", lambda w, von, bis: schnitte.append((von, bis)) or b"ID3mp3")
    antwort = v.einreichen(client, QUELLE, [EINTRAG, {**EINTRAG, "beleg_von_s": None, "beleg_bis_s": None}],
                           tmp_path / "aufnahme.wav")
    assert antwort["eintraege"][0]["status"] == "neu"
    req = gesendet[0]
    assert req.url.path == "/api/vermeldungen/einreichen/"
    assert req.headers["content-type"].startswith("multipart/form-data")
    koerper = req.content.decode("latin-1")
    assert 'name="audio_0"' in koerper and 'name="audio_1"' not in koerper
    assert '"session": 37' in koerper and '"beleg_von_s": 4495.0' in koerper
    assert "kandidaten" not in koerper and "ausgewaehlt" not in koerper
    assert schnitte == [(4495.0, 4504.0)]


def test_einreichen_ohne_hoerprobe_als_json(monkeypatch, tmp_path):
    client, gesendet = _app()
    monkeypatch.setattr(v, "hoerprobe", lambda *a: None)
    v.einreichen(client, QUELLE, [EINTRAG], tmp_path / "aufnahme.wav")
    daten = json.loads(gesendet[0].content)
    assert gesendet[0].headers["content-type"] == "application/json"
    assert set(daten["eintraege"][0]) == set(v.FELDER) and daten["quelle"] == QUELLE
