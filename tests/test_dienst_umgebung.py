"""Die .env des Audio-Dienstes von der Einstellungsseite: nur erlaubte Werte, nichts geht verloren."""
import sys

sys.path.insert(0, "audio_service")

import dienst  # noqa: E402

ENV = """# Kommentar bleibt
AUDIO_DEVICE_NAMES=Dante
AUDIO_RECORD_CHANNELS=44,45
NAS_PASSWORD=geheim
STREAM_URL=icecast://source:pw@stream.example.test:8000/x
"""


def test_schreiben_aendert_nur_die_eine_zeile(tmp_path):
    env = tmp_path / ".env"
    env.write_text(ENV)
    dienst.schreibe_umgebung({"AUDIO_RECORD_CHANNELS": "50,51", "OLLAMA_URL": "http://127.0.0.1:11434"}, env)
    text = env.read_text()
    assert "AUDIO_RECORD_CHANNELS=50,51" in text
    assert "# Kommentar bleibt" in text and "NAS_PASSWORD=geheim" in text
    assert "STREAM_URL=icecast://source:pw@stream.example.test:8000/x" in text
    assert text.rstrip().endswith("OLLAMA_URL=http://127.0.0.1:11434")


def test_zugangsdaten_tauchen_nie_auf(tmp_path):
    env = tmp_path / ".env"
    env.write_text(ENV)
    schluessel = {w["schluessel"] for w in dienst.lies_umgebung(env)}
    assert "NAS_PASSWORD" not in schluessel and "STREAM_URL" not in schluessel
    werte = {w["schluessel"]: w["wert"] for w in dienst.lies_umgebung(env)}
    assert werte["AUDIO_RECORD_CHANNELS"] == "44,45"


def test_pruefen_lehnt_ab():
    assert dienst.pruefe({"AUDIO_RECORD_CHANNELS": "50,51"}) == []
    assert dienst.pruefe({"AUDIO_RECORD_CHANNELS": "fünfzig"})
    assert dienst.pruefe({"NAS_PASSWORD": "x"})          # nicht in der Liste
    assert dienst.pruefe({"RECORDINGS_DIR": "/tmp"})       # nur zur Anzeige
    assert dienst.pruefe({"STREAM_NAME": "a\nNAS_PASSWORD=x"})   # keine eingeschmuggelte Zeile


def test_kanaele_haben_ihre_eigene_gruppe_und_ausgaenge_ueberschneiden_sich_nicht(tmp_path):
    env = tmp_path / ".env"
    env.write_text(ENV + "AUDIO_OUTPUT_CHANNELS=61,62\nUEBERSETZUNG_KANAELE=63,64\n")
    gruppen = {w["schluessel"]: w["gruppe"] for w in dienst.lies_umgebung(env)}
    assert {k for k, g in gruppen.items() if g == "kanaele"} == {
        "AUDIO_RECORD_CHANNELS", "AUDIO_STREAM_CHANNELS", "AUDIO_OUTPUT_CHANNELS", "UEBERSETZUNG_KANAELE",
        "TELEFON_AUSGANG"}
    assert dienst.pruefe({"AUDIO_OUTPUT_CHANNELS": "59,60"}, env) == []
    assert dienst.pruefe({"AUDIO_OUTPUT_CHANNELS": "62,63"}, env) == ["Rückspiel und Übersetzung teilen sich Kanal 63"]
    assert dienst.pruefe({"AUDIO_OUTPUT_CHANNELS": "", "UEBERSETZUNG_KANAELE": "61"}, env) == []
