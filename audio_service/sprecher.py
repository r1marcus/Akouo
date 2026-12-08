"""Wer predigt gerade? Stimmvergleich mit den bekannten Predigern.

Die Profile (je Prediger ein Stimmvektor) entstanden bei der Auswertung des Archivs und
liegen außerhalb des Repositorys — biometrische Daten. Der Vektor eines Ausschnitts kommt
aus einem eigenen Prozess (scripts/stimmvektor.py), nie aus diesem Dienst selbst.

Einstellungen in audio_service/.env (alle drei nötig, sonst bleibt die Erkennung aus):
  SPRECHER_PYTHON   Python mit SpeechBrain/torch
  SPRECHER_MODELL   Ordner des ECAPA-Modells
  SPRECHER_PROFILE  JSON {"namen": [...], "vektoren": [[...], ...]}

Sicher ist ein Treffer erst mit Ähnlichkeit >= 0,70 UND 0,10 Abstand zum Zweitbesten —
damit lag die Fehlerquote bei der Zuordnung von 5.139 Archivpredigten bei etwa 1 %.
"""
from __future__ import annotations

import json
import logging
import os
import pathlib
import subprocess
from typing import Optional

import numpy as np

_log = logging.getLogger(__name__)

SCHWELLE = float(os.environ.get("SPRECHER_SCHWELLE", "0.70"))
ABSTAND = float(os.environ.get("SPRECHER_ABSTAND", "0.10"))
ZEITLIMIT_S = 180.0
SKRIPT = pathlib.Path(__file__).parent / "scripts" / "stimmvektor.py"

_profile: Optional[tuple[list[str], np.ndarray]] = None


def _pfade() -> tuple[str, str, str]:
    return (os.environ.get("SPRECHER_PYTHON", "").strip(), os.environ.get("SPRECHER_MODELL", "").strip(),
            os.environ.get("SPRECHER_PROFILE", "").strip())


def eingerichtet() -> bool:
    return all(_pfade()) and all(pathlib.Path(p).exists() for p in _pfade())


def _profile_laden() -> tuple[list[str], np.ndarray]:
    global _profile
    if _profile is None:
        daten = json.loads(pathlib.Path(_pfade()[2]).read_text())
        z = np.asarray(daten["vektoren"], float)
        _profile = (list(daten["namen"]), z / np.linalg.norm(z, axis=1, keepdims=True))
    return _profile


def vergleichen(vektor, namen: list[str], profile: np.ndarray) -> dict:
    """Bester und zweitbester Prediger zu einem Stimmvektor — und ob das sicher ist."""
    v = np.asarray(vektor, float)
    v = v / np.linalg.norm(v)
    s = profile @ v
    o = np.argsort(-s)
    erst = float(s[o[0]])
    zweit = float(s[o[1]]) if len(o) > 1 else 0.0
    sicher = erst >= SCHWELLE and erst - zweit >= ABSTAND
    return {"kandidat": namen[o[0]], "aehnlichkeit": round(erst, 3), "zweit": round(zweit, 3),
            "zweit_name": namen[o[1]] if len(o) > 1 else None,
            "sicher": sicher, "name": namen[o[0]] if sicher else None}


def erkennen(wav_path: str, start_s: float, dauer_s: float) -> dict:
    """Blockiert (Sekunden) — im Thread aufrufen. Wirft nie."""
    if not eingerichtet():
        return {"status": "aus"}
    python, modell, _ = _pfade()
    try:
        r = subprocess.run(["nice", "-n", "15", python, str(SKRIPT), modell, wav_path,
                            f"{max(0.0, start_s):.2f}", f"{dauer_s:.2f}"],
                           capture_output=True, text=True, timeout=ZEITLIMIT_S)
        aus = json.loads((r.stdout or "").strip().splitlines()[-1]) if r.stdout.strip() else {}
    except (subprocess.TimeoutExpired, OSError, ValueError, IndexError) as fehler:
        _log.warning("Sprechererkennung: %s", type(fehler).__name__)
        return {"status": "fehler", "fehler": type(fehler).__name__}
    if "vektor" not in aus:
        return {"status": "fehler", "fehler": aus.get("fehler") or f"Exit {r.returncode}"}
    try:
        namen, profile = _profile_laden()
    except (OSError, ValueError, KeyError) as fehler:
        return {"status": "fehler", "fehler": f"Profile: {type(fehler).__name__}"}
    return {"status": "ok", **vergleichen(aus["vektor"], namen, profile)}
