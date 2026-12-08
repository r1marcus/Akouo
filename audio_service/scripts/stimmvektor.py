"""Stimmvektor eines Ausschnitts — läuft NICHT im Audio-Dienst, sondern als eigener Prozess
mit dem Python, das SpeechBrain hat (SPRECHER_PYTHON in audio_service/.env).

Warum getrennt: torch und SpeechBrain sind groß, und der Audio-Dienst besitzt den einen
CoreAudio-Stream. Ein Absturz oder Speicherhunger hier darf die Aufnahme nie treffen.

Aufruf:  stimmvektor.py <modellordner> <wav> <start_s> <dauer_s>
Ausgabe: JSON {"vektor": [192 Werte, normiert]} oder {"fehler": "..."} auf stdout.

Verfahren wie bei der Prediger-Auswertung: 16 kHz mono, 0,5-s-Blöcke unter dem
30. Pegelperzentil fallen weg (Pausen, Rascheln), höchstens 90 s Sprache, ECAPA-TDNN
(speechbrain/spkrec-ecapa-voxceleb).
"""
import json
import subprocess
import sys
import warnings


def main() -> None:
    modell, wav, start, dauer = sys.argv[1], sys.argv[2], float(sys.argv[3]), float(sys.argv[4])
    roh = subprocess.run(["ffmpeg", "-v", "quiet", "-ss", f"{start:.2f}", "-t", f"{dauer:.2f}", "-i", wav,
                          "-ac", "1", "-ar", "16000", "-f", "s16le", "-"], capture_output=True).stdout
    import numpy as np
    x = np.frombuffer(roh, np.int16).astype(np.float32) / 32768
    b = 8000
    n = len(x) // b
    if n < 10:
        print(json.dumps({"fehler": "zu kurz"}))
        return
    bl = x[: n * b].reshape(n, b)
    pegel = np.sqrt((bl ** 2).mean(1)) + 1e-9
    x = bl[pegel > np.percentile(pegel, 30)].reshape(-1)[: 16000 * 90]
    if len(x) < 16000 * 20:
        print(json.dumps({"fehler": "zu wenig Sprache"}))
        return
    warnings.filterwarnings("ignore")
    import torch
    from speechbrain.inference.speaker import EncoderClassifier
    torch.set_num_threads(2)            # die Aufnahme läuft daneben
    m = EncoderClassifier.from_hparams(source="speechbrain/spkrec-ecapa-voxceleb", savedir=modell,
                                       run_opts={"device": "cpu"})
    with torch.no_grad():
        v = m.encode_batch(torch.from_numpy(x).unsqueeze(0)).squeeze().numpy()
    print(json.dumps({"vektor": (v / np.linalg.norm(v)).tolist()}))


if __name__ == "__main__":
    main()
