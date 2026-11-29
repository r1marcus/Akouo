"""Schattenmodus der Automatik: Sie liest jede Aufnahme mit, auch wenn der Automodus aus
ist — für den Vorschlag beim Track-Start. Marker setzt sie dann keine; die API schreibt
nur bei `aktiv` (api/automode_sync.py)."""
import asyncio
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, "audio_service")

import automode  # noqa: E402


class _Rekorder:
    def __init__(self, state="recording", wav="/tmp/schatten/aufnahme.wav"):
        self.state, self.wav = state, wav

    def status(self):
        return {"state": self.state, "elapsed_seconds": 0, "wav_path": self.wav}


async def _ohne_lesen(modus):
    """Die Schleife laufen lassen, ohne eine WAV anzufassen."""
    modus._aktualisieren = lambda: None


@pytest.fixture(autouse=True)
def schnell():
    with patch.object(automode, "TAKT_S", 0.01), patch.object(automode, "SCHATTEN", True):
        yield


def test_schatten_laeuft_ohne_automodus():
    async def ablauf():
        m = automode.AutoModus(_Rekorder())
        await _ohne_lesen(m)
        await m.schatten_starten()
        await asyncio.sleep(0.03)
        stand = m.status()
        assert stand["aktiv"] is False
        assert stand["schatten"] is True
        await m.schatten_starten()          # zweimal startet nicht zweimal
        aufgabe = m._task
        await m.schatten_starten()
        assert m._task is aufgabe
        m._abbrechen()
    asyncio.run(ablauf())


def test_ohne_aufnahme_kein_schatten():
    async def ablauf():
        m = automode.AutoModus(_Rekorder(state="idle"))
        await m.schatten_starten()
        assert not m.laeuft
    asyncio.run(ablauf())


def test_schatten_abschaltbar():
    async def ablauf():
        m = automode.AutoModus(_Rekorder())
        with patch.object(automode, "SCHATTEN", False):
            await m.schatten_starten()
        assert not m.laeuft
    asyncio.run(ablauf())


def test_einschalten_macht_den_schatten_scharf_und_ausschalten_laesst_ihn_laufen():
    """Automodus an: dieselbe Schleife wird scharf, nichts wird neu gelesen. Aus: sie
    liest weiter mit, nur ohne Marker."""
    async def ablauf():
        m = automode.AutoModus(_Rekorder())
        await _ohne_lesen(m)
        await m.schatten_starten()
        aufgabe = m._task
        m.beitraege.append(automode.Beitrag(nr=1, start_s=12.0, typ="Predigt"))
        await m.start()
        assert m.aktiv and m._task is aufgabe
        assert [b.typ for b in m.beitraege] == ["Predigt"]     # nichts verworfen
        await m.stop()
        assert not m.aktiv and m.laeuft
        assert m.status()["schatten"] is True
        m._abbrechen()
    asyncio.run(ablauf())


def test_schatten_endet_mit_der_aufnahme():
    async def ablauf():
        rek = _Rekorder()
        m = automode.AutoModus(rek)
        await _ohne_lesen(m)
        await m.schatten_starten()
        m.beitraege.append(automode.Beitrag(nr=1, start_s=12.0))
        rek.state = "idle"
        await asyncio.sleep(0.05)
        assert not m.laeuft and not m.aktiv
        assert m.beitraege == []
    asyncio.run(ablauf())


def test_neue_aufnahme_beendet_den_alten_schatten():
    """Stopp und Start binnen eines Takts: der Schatten liest nicht an der alten Datei weiter."""
    async def ablauf():
        rek = _Rekorder()
        m = automode.AutoModus(rek)
        await _ohne_lesen(m)
        await m.schatten_starten()
        rek.wav = "/tmp/schatten/neu/aufnahme.wav"
        await asyncio.sleep(0.05)
        assert not m.laeuft
        await m.schatten_starten()
        assert m.laeuft and str(m._wav) == rek.wav
        m._abbrechen()
    asyncio.run(ablauf())
