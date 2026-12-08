"""Prediger am Stimmklang: der Vergleich im Audio-Dienst (audio_service/sprecher.py).

Nur ausgedachte Vektoren und Namen — keine echten Stimmprofile.
"""
import os
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "audio_service"))

import sprecher  # noqa: E402

NAMEN = ["A", "B"]
PROFILE = np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]])


def test_klarer_treffer_ist_sicher():
    r = sprecher.vergleichen([0.95, 0.1, 0.1], NAMEN, PROFILE)
    assert (r["name"], r["sicher"], r["zweit_name"]) == ("A", True, "B")


def test_nah_an_zweien_ist_nicht_sicher_aber_ein_kandidat():
    r = sprecher.vergleichen([0.7, 0.68, 0.0], NAMEN, PROFILE)
    assert r["name"] is None and r["sicher"] is False and r["kandidat"] == "A"


def test_zu_unaehnlich_ist_nicht_sicher():
    assert sprecher.vergleichen([0.5, 0.0, 0.85], NAMEN, PROFILE)["sicher"] is False


def test_ohne_einstellungen_aus(monkeypatch):
    for k in ("SPRECHER_PYTHON", "SPRECHER_MODELL", "SPRECHER_PROFILE"):
        monkeypatch.delenv(k, raising=False)
    assert sprecher.eingerichtet() is False
    assert sprecher.erkennen("/gibt/es/nicht.wav", 0, 60) == {"status": "aus"}
