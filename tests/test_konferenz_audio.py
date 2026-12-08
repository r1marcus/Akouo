"""Konferenz im Audio-Dienst: FFmpeg-Aufruf, Vorrang des eigenen Streams, Neuverbinden."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "audio_service"))

import konferenz  # noqa: E402

QUELLE = "https://example.invalid/konferenz.mp3"
ZIEL = "icecast://quelle:geheim@example.invalid:8000/mount"


def test_befehl_holt_mit_wiederverbindung_und_sendet_mp3():
    b = konferenz.befehl(QUELLE, ZIEL)
    assert b[b.index("-i") + 1] == QUELLE and b[-1] == ZIEL
    assert "-reconnect_streamed" in b and "libmp3lame" in b and "mp3" in b
    assert "-reconnect" not in konferenz.befehl("srt://example.invalid:9000", ZIEL)


@pytest.mark.asyncio
async def test_eigener_stream_hat_vorrang_und_adresse_wird_geprueft():
    k = konferenz.Konferenz(lambda: ZIEL, lambda: True)
    assert (await k.starten(QUELLE)) == {"status": "wartet", "grund": "eigener_stream"}
    k = konferenz.Konferenz(lambda: ZIEL, lambda: False)
    assert (await k.starten("file:///etc/passwd"))["grund"] == "adresse"
    assert (await konferenz.Konferenz(lambda: "", lambda: False).starten(QUELLE))["grund"] == "kein_ziel"


class _Prozess:
    """FFmpeg, der sofort mit einer Fehlermeldung endet."""

    def __init__(self):
        self.returncode = None
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdout.feed_eof()
        self.stderr.feed_data(f"{QUELLE}: Connection refused\n".encode())
        self.stderr.feed_eof()

    async def wait(self):
        self.returncode = 1
        return 1

    def terminate(self):
        self.returncode = -15

    def kill(self):
        self.returncode = -9


@pytest.mark.asyncio
async def test_bei_stoerung_wird_neu_verbunden(monkeypatch):
    gestartet = []

    async def erzeugen(*befehl, **kw):
        gestartet.append(befehl)
        return _Prozess()
    monkeypatch.setattr(konferenz.asyncio, "create_subprocess_exec", erzeugen)
    monkeypatch.setattr(konferenz, "WARTEN_S", (0.01,))
    k = konferenz.Konferenz(lambda: ZIEL, lambda: False)
    await k.starten(QUELLE)
    for _ in range(100):
        if len(gestartet) >= 3:
            break
        await asyncio.sleep(0.02)
    status = k.status()
    await k.stoppen()
    assert len(gestartet) >= 3 and status["neustarts"] >= 2 and status["soll"] is True
    # Die Adresse steht nie in der Meldung — sie könnte ein Kennwort enthalten
    assert "Connection refused" in status["fehler"] and "geheim" not in status["fehler"]
    assert k.status()["soll"] is False
