"""Phase 7 Plan 02 — segment_exporter tests and segment-export endpoint tests.

Tests are split into two sections:
1. Unit tests for export_segment() from segment_exporter.py (TDD RED/GREEN cycle)
2. Integration tests for POST /api/session/segment-export against audio_service main.py
"""
from __future__ import annotations

import pathlib
import sys

import pytest
from pydub import AudioSegment


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _make_silent_wav(path: pathlib.Path, duration_ms: int = 10_000, frame_rate: int = 48_000) -> None:
    """Write a stereo silent WAV at frame_rate for the given duration."""
    audio = (
        AudioSegment.silent(duration=duration_ms, frame_rate=frame_rate)
        .set_channels(2)
    )
    audio.export(str(path), format="wav")


# ─── Section 1: Unit tests for export_segment() ───────────────────────────────

def test_export_segment_duration(tmp_path):
    """Test 1: slice [2.0, 7.0) of a 10s WAV produces MP3 with duration_ms ≈ 5000 (±50ms)."""
    from segment_exporter import export_segment

    wav = tmp_path / "session.wav"
    mp3 = tmp_path / "segment.mp3"
    _make_silent_wav(wav, duration_ms=10_000)

    result = export_segment(wav, start_seconds=2.0, end_seconds=7.0, mp3_path=mp3)

    assert abs(result["duration_ms"] - 5000) <= 50, (
        f"Expected ~5000ms, got {result['duration_ms']}"
    )


def test_export_segment_bad_bounds_start_ge_end(tmp_path):
    """Test 2: start >= end raises ValueError containing 'start must be less than end'."""
    from segment_exporter import export_segment

    wav = tmp_path / "session.wav"
    mp3 = tmp_path / "segment.mp3"
    _make_silent_wav(wav, duration_ms=10_000)

    with pytest.raises(ValueError, match="start must be less than end"):
        export_segment(wav, start_seconds=5.0, end_seconds=5.0, mp3_path=mp3)

    with pytest.raises(ValueError, match="start must be less than end"):
        export_segment(wav, start_seconds=7.0, end_seconds=3.0, mp3_path=mp3)


def test_export_segment_end_exceeds_wav(tmp_path):
    """Test 3: end > WAV length raises ValueError containing 'end exceeds'."""
    from segment_exporter import export_segment

    wav = tmp_path / "session.wav"
    mp3 = tmp_path / "segment.mp3"
    _make_silent_wav(wav, duration_ms=10_000)

    with pytest.raises(ValueError, match="end exceeds"):
        export_segment(wav, start_seconds=0.0, end_seconds=15.0, mp3_path=mp3)


def test_export_segment_schneidet_bei_knapper_ueberschreitung(tmp_path):
    """Ein Ende knapp hinter dem Dateiende ist kein Fehler.

    Ein Track, der beim Stoppen noch lief, bekommt seine Grenze aus der Uhr
    (gestoppt minus gestartet). Der Schreiber hört Sekundenbruchteile früher auf —
    gemessen 0,7 s. Dann wird genommen, was da ist, statt die Datei zu verweigern.
    """
    from segment_exporter import export_segment

    wav = tmp_path / "session.wav"
    mp3 = tmp_path / "segment.mp3"
    _make_silent_wav(wav, duration_ms=10_000)

    ergebnis = export_segment(wav, start_seconds=5.0, end_seconds=10.7, mp3_path=mp3)
    assert mp3.exists()
    assert ergebnis["duration_ms"] <= 5_000 + 100   # bis zum Dateiende, nicht darüber


def test_export_segment_creates_mp3_and_parent(tmp_path):
    """Test 4: output MP3 file exists at returned mp3_path, parent dir auto-created."""
    from segment_exporter import export_segment

    wav = tmp_path / "session.wav"
    mp3 = tmp_path / "subdir" / "nested" / "segment.mp3"
    _make_silent_wav(wav, duration_ms=10_000)

    result = export_segment(wav, start_seconds=1.0, end_seconds=4.0, mp3_path=mp3)

    assert mp3.exists(), "MP3 output must exist after export_segment"
    assert pathlib.Path(result["mp3_path"]) == mp3


def test_export_segment_dict_shape(tmp_path):
    """Test 5: returned dict has keys mp3_path, duration_ms, frame_rate (same shape as export_wav_to_mp3)."""
    from segment_exporter import export_segment

    wav = tmp_path / "session.wav"
    mp3 = tmp_path / "segment.mp3"
    _make_silent_wav(wav, duration_ms=10_000)

    result = export_segment(wav, start_seconds=0.0, end_seconds=5.0, mp3_path=mp3)

    assert set(result.keys()) == {"mp3_path", "duration_ms", "frame_rate"}, (
        f"Unexpected dict keys: {set(result.keys())}"
    )
    assert result["frame_rate"] == 48000
    assert isinstance(result["duration_ms"], int)
    assert isinstance(result["mp3_path"], str)


# ─── Section 2: Integration tests for POST /api/session/segment-export ────────
# Uses FastAPI TestClient against audio_service main.py.
# Patch sounddevice to avoid hardware dependency.

@pytest.fixture(scope="module")
def audio_client(tmp_path_factory):
    """TestClient for audio_service main.py with hardware mocked.

    Uses importlib to load audio_service/main.py explicitly, since api/main.py
    is also on sys.path and would otherwise shadow it.
    """
    import importlib.util
    import os
    from unittest.mock import MagicMock, patch

    audio_service_dir = os.path.join(os.path.dirname(__file__), "..", "audio_service")
    main_path = os.path.join(audio_service_dir, "main.py")

    # Aufnahmeordner auf ein Wegwerf-Verzeichnis umbiegen, BEVOR config geladen wird.
    # Ohne das fiel config.export_dir() auf den echten ~/Recordings/.../exports zurueck
    # (die Test-WAV heisst session.wav, nicht aufnahme.wav, also gibt session_dir()
    # None zurueck) — und die Tests schrieben test.mp3 in den Produktionsordner.
    tmp_recordings = tmp_path_factory.mktemp("recordings")
    vorher_env = os.environ.get("RECORDINGS_DIR")
    os.environ["RECORDINGS_DIR"] = str(tmp_recordings)
    sys.modules.pop("config", None)

    mock_stream_obj = MagicMock()
    mock_stream_obj.start = MagicMock()
    mock_stream_obj.stop = MagicMock()
    mock_stream_obj.close = MagicMock()

    with patch("sounddevice.query_devices") as mock_query, \
         patch("sounddevice.InputStream") as mock_stream:
        mock_query.return_value = [
            {"name": "Focusrite USB Audio", "max_input_channels": 4, "max_output_channels": 0},
        ]
        mock_stream.return_value = mock_stream_obj

        # Force-load audio_service/main.py by file path so api/main.py doesn't shadow it
        for mod_name in list(sys.modules.keys()):
            if mod_name in ("main", "recorder", "streamer", "segment_exporter", "nas_client"):
                del sys.modules[mod_name]

        spec = importlib.util.spec_from_file_location("audio_service_main", main_path)
        audio_main = importlib.util.module_from_spec(spec)
        sys.modules["audio_service_main"] = audio_main
        spec.loader.exec_module(audio_main)

        from fastapi.testclient import TestClient
        client = TestClient(audio_main.app, raise_server_exceptions=False)
        try:
            yield client, audio_main, tmp_path_factory
        finally:
            if vorher_env is None:
                os.environ.pop("RECORDINGS_DIR", None)
            else:
                os.environ["RECORDINGS_DIR"] = vorher_env
            # config NICHT aus sys.modules entfernen: recorder haelt eine Referenz auf
            # dieses config-Objekt. Ein frisches Modul danach wuerde bedeuten, dass
            # spaetere Tests ein anderes config patchen als recorder liest.


def test_endpoint_happy_path(audio_client, tmp_path):
    """Happy path: 200 with export.duration_ms near 5000 and nas.status == 'skipped'."""
    client, audio_main, tmp_path_factory = audio_client

    # Create a real WAV file
    wav = tmp_path / "session.wav"
    _make_silent_wav(wav, duration_ms=10_000)

    resp = client.post("/api/session/segment-export", json={
        "wav_path": str(wav),
        "start_seconds": 2.0,
        "end_seconds": 7.0,
        "mp3_filename": "test_export.mp3",
    })

    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert "export" in body
    assert "nas" in body
    assert body["nas"]["status"] == "skipped"
    assert abs(body["export"]["duration_ms"] - 5000) <= 100


def test_endpoint_bad_bounds_422(audio_client, tmp_path):
    """422 when start_seconds >= end_seconds."""
    client, audio_main, _ = audio_client

    wav = tmp_path / "session2.wav"
    _make_silent_wav(wav, duration_ms=10_000)

    resp = client.post("/api/session/segment-export", json={
        "wav_path": str(wav),
        "start_seconds": 5.0,
        "end_seconds": 3.0,
        "mp3_filename": "out.mp3",
    })

    assert resp.status_code == 422, f"Expected 422, got {resp.status_code}: {resp.text}"


def test_endpoint_bad_filename_422(audio_client, tmp_path):
    """422 when mp3_filename has no .mp3 extension."""
    client, audio_main, _ = audio_client

    wav = tmp_path / "session3.wav"
    _make_silent_wav(wav, duration_ms=10_000)

    resp = client.post("/api/session/segment-export", json={
        "wav_path": str(wav),
        "start_seconds": 0.0,
        "end_seconds": 5.0,
        "mp3_filename": "no_extension",
    })

    assert resp.status_code == 422, f"Expected 422, got {resp.status_code}: {resp.text}"


def test_endpoint_traversal_in_remote_subpath(audio_client, monkeypatch, tmp_path):
    """Traversal in remote_subpath: nas.status == 'failed', nas.error mentions '..', upload_file NOT called."""
    client, audio_main, _ = audio_client

    wav = tmp_path / "session4.wav"
    _make_silent_wav(wav, duration_ms=10_000)

    # Monkeypatch config and nas_client.upload_file
    monkeypatch.setattr(audio_main.config, "nas_server", "srv")
    monkeypatch.setattr(audio_main.config, "nas_password", "x")

    sentinel_called = []

    def fake_upload(local_path, remote_subpath):
        sentinel_called.append((local_path, remote_subpath))
        return {"status": "uploaded", "error": None, "nas_path": "\\\\srv\\share\\x", "uploaded_at": None}

    monkeypatch.setattr(audio_main.nas_client, "upload_file", fake_upload)

    resp = client.post("/api/session/segment-export", json={
        "wav_path": str(wav),
        "start_seconds": 0.0,
        "end_seconds": 5.0,
        "mp3_filename": "test.mp3",
        "remote_subpath": "../etc/passwd",
    })

    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body["nas"]["status"] == "failed", f"Expected failed, got {body['nas']}"
    assert ".." in body["nas"]["error"]
    assert len(sentinel_called) == 0, "upload_file should NOT have been called for traversal path"


def test_endpoint_nas_skipped_when_no_server(audio_client, monkeypatch, tmp_path):
    """NAS skipped when nas_server is empty, even with remote_subpath provided."""
    client, audio_main, _ = audio_client

    wav = tmp_path / "session5.wav"
    _make_silent_wav(wav, duration_ms=10_000)

    monkeypatch.setattr(audio_main.config, "nas_server", "")

    resp = client.post("/api/session/segment-export", json={
        "wav_path": str(wav),
        "start_seconds": 0.0,
        "end_seconds": 5.0,
        "mp3_filename": "test2.mp3",
        "remote_subpath": "2026/04/test2.mp3",
    })

    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body["nas"]["status"] == "skipped"


def test_endpoint_exports_into_session_folder(audio_client, tmp_path):
    """New layout: a WAV inside its own session folder exports to <session>/exports/."""
    client, audio_main, _ = audio_client

    session_folder = tmp_path / "sessions" / "2026-09-18_Gebetsstunde_003"
    session_folder.mkdir(parents=True)
    wav = session_folder / "aufnahme.wav"
    _make_silent_wav(wav, duration_ms=10_000)

    resp = client.post("/api/session/segment-export", json={
        "wav_path": str(wav),
        "start_seconds": 0.0,
        "end_seconds": 3.0,
        "mp3_filename": "2026-09-18_Gebetsstunde_01_Predigt.mp3",
    })

    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    mp3_path = pathlib.Path(resp.json()["mp3_path"])
    assert mp3_path.parent == session_folder / "exports"
    assert mp3_path.exists()


def test_endpoint_legacy_flat_wav_uses_shared_exports(audio_client, monkeypatch, tmp_path):
    """Backwards compatible: a flat WAV from before the session folders exports to exports_dir."""
    client, audio_main, _ = audio_client

    sessions = tmp_path / "sessions"
    sessions.mkdir(parents=True)
    wav = sessions / "2026-04-29_Gottesdienst_001.wav"
    _make_silent_wav(wav, duration_ms=10_000)

    shared_exports = tmp_path / "exports"
    monkeypatch.setattr(audio_main.config, "exports_dir", shared_exports)

    resp = client.post("/api/session/segment-export", json={
        "wav_path": str(wav),
        "start_seconds": 0.0,
        "end_seconds": 3.0,
        "mp3_filename": "2026-04-29_Gottesdienst_01_Predigt.mp3",
    })

    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    mp3_path = pathlib.Path(resp.json()["mp3_path"])
    assert mp3_path.parent == shared_exports
    assert mp3_path.exists()
    assert not (sessions / "exports").exists(), "flat WAV must not grow a sibling exports folder"


def test_endpoint_legt_zusaetzlich_ins_copycenter(audio_client, monkeypatch, tmp_path):
    """Nach dem Haupt-Upload derselbe Track ins CopyCenter, dazu die leere Beschriftung —
    und nichts davon, wenn schon der Haupt-Upload scheitert."""
    client, audio_main, _ = audio_client
    wav = tmp_path / "session6.wav"
    _make_silent_wav(wav, duration_ms=10_000)
    monkeypatch.setattr(audio_main.config, "nas_server", "srv")

    hochgeladen = []
    haupt_status = {"status": "uploaded"}

    def fake_upload(local_path, remote_subpath, allow_overwrite=False):
        hochgeladen.append((pathlib.Path(local_path).suffix, remote_subpath, allow_overwrite))
        status = haupt_status["status"] if len(hochgeladen) == 1 else "uploaded"
        return {"status": status, "error": None if status == "uploaded" else "kaputt",
                "nas_path": "\\\\srv\\share\\" + remote_subpath, "uploaded_at": None}

    monkeypatch.setattr(audio_main.nas_client, "upload_file", fake_upload)
    monkeypatch.setattr(audio_main.nas_client, "exists", lambda pfad: False)

    anfrage = {
        "wav_path": str(wav), "start_seconds": 0.0, "end_seconds": 5.0,
        "mp3_filename": "cc.mp3",
        "remote_subpath": "Gottesdienste/2026-10-18 Sonntag 2. abends/Track-03 - Kinderchor.mp3",
        "allow_overwrite": True,
        "copycenter_folder": "CopyCenter/2026_mp3/Gottesd_261018_So_mp3_b",
        "copycenter_label": "Gottesdienst",
    }
    body = client.post("/api/session/segment-export", json=anfrage).json()
    assert body["copycenter"]["status"] == "uploaded"
    assert hochgeladen == [
        (".mp3", "Gottesdienste/2026-10-18 Sonntag 2. abends/Track-03 - Kinderchor.mp3", True),
        (".mp3", "CopyCenter/2026_mp3/Gottesd_261018_So_mp3_b/Track-03 - Kinderchor.mp3", True),
        (".txt", "CopyCenter/2026_mp3/Gottesd_261018_So_mp3_b/Gottesdienst.txt", False),
    ]

    hochgeladen.clear()
    haupt_status["status"] = "failed"
    body = client.post("/api/session/segment-export", json=anfrage).json()
    assert body["copycenter"] is None
    assert len(hochgeladen) == 1


def test_aufnahme_stoppen_laesst_den_stream_laufen(audio_client, monkeypatch):
    """Nach dem letzten Lied wird oft noch gesprochen — der Stream hat seinen eigenen Knopf."""
    from unittest.mock import AsyncMock
    client, audio_main, _ = audio_client

    monkeypatch.setattr(audio_main.continuous_recorder, "stop_session",
                        AsyncMock(return_value={"status": "stopped"}))
    monkeypatch.setattr(audio_main.transcriber, "stop", AsyncMock())
    stream_stopp = AsyncMock()
    monkeypatch.setattr(audio_main.stream_adapter, "stop", stream_stopp)
    monkeypatch.setattr(audio_main.stream_adapter, "status", lambda: {"status": "streaming"})

    assert client.post("/api/session/stop").status_code == 200
    stream_stopp.assert_not_called()


def test_luecken_fallen_aus_dem_track():
    """Track unterbrechen: 10 s Track, 3 s Lücke → 7 s Ton, mit kurzer Überblendung."""
    import sys
    sys.path.insert(0, "audio_service")
    from pydub.generators import Sine
    from segment_exporter import UEBERBLENDUNG_MS, _ohne_luecken

    ton = Sine(440).to_audio_segment(duration=20000)
    teil = _ohne_luecken(ton, 5000, 15000, [[8.0, 11.0], [30.0, 40.0]])
    assert abs(len(teil) - (7000 - UEBERBLENDUNG_MS)) <= 5
    assert len(_ohne_luecken(ton, 5000, 15000, [])) == 10000


def test_endpoint_waehlt_die_ziellautheit_nach_klangklasse(audio_client, monkeypatch, tmp_path):
    """Lieder bekommen das Musikziel, Predigten das Sprachziel, Unbekanntes das Sprachziel."""
    client, audio_main, _ = audio_client
    for k, v in {"normalisierung": "Lautheit", "lufs_sprache": -16.0, "lufs_musik": -14.0}.items():
        monkeypatch.setitem(audio_main.laufzeit.EXPORT, k, v)
    gesehen = []

    def fake_export(*args, **kwargs):
        gesehen.append(kwargs["lufs"])
        return {"mp3_path": str(args[3]), "duration_ms": 1000, "frame_rate": 48000}

    monkeypatch.setattr(audio_main, "export_segment", fake_export)
    wav = tmp_path / "session.wav"
    _make_silent_wav(wav, duration_ms=3000)
    for klasse, typ in (("musik", "Chorlied"), ("sprache", "Predigt"), (None, "Gebetslied"),
                        (None, "Unbenannt"), (None, None)):
        r = client.post("/api/session/segment-export", json={
            "wav_path": str(wav), "start_seconds": 0.0, "end_seconds": 2.0,
            "mp3_filename": "x.mp3", "klang_klasse": klasse, "marker_type": typ})
        assert r.status_code == 200, r.text
    assert gesehen == [-14.0, -16.0, -14.0, -16.0, -16.0]


def test_gesamt_export_nutzt_das_sprachziel(audio_client, monkeypatch, tmp_path):
    """Früher ignorierte der Gesamt-Export die Lautheit und blieb bei der Spitze."""
    client, audio_main, _ = audio_client
    for k, v in {"normalisierung": "Lautheit", "lufs_sprache": -17.0, "lufs_musik": -14.0}.items():
        monkeypatch.setitem(audio_main.laufzeit.EXPORT, k, v)
    gesehen = {}

    def fake_export(wav, mp3, **kwargs):
        gesehen.update(kwargs)
        return {"mp3_path": str(mp3), "duration_ms": 1000, "frame_rate": 48000}

    monkeypatch.setattr(audio_main, "export_wav_to_mp3", fake_export)
    wav = tmp_path / "session.wav"
    _make_silent_wav(wav, duration_ms=1000)
    assert client.post("/api/session/export", json={"wav_path": str(wav)}).status_code == 200
    assert gesehen["lufs"] == -17.0


def test_rueckspiel_ohne_ausgang_wird_abgelehnt(audio_client, monkeypatch, tmp_path):
    """Standard ist nur Eingang — das Rückspiel antwortet dann mit 409, nie mit einem Fehler."""
    client, audio_main, _ = audio_client
    monkeypatch.setattr(audio_main.config, "output_channels", [])
    r = client.post("/api/session/rueckspiel",
                    json={"wav_path": str(tmp_path / "x.wav"), "from_s": 0, "to_s": 1})
    assert r.status_code == 409 and r.json()["detail"] == "Rückspiel ist nicht eingerichtet"
    assert client.post("/api/session/rueckspiel/stop").status_code == 409
    assert client.get("/api/session/rueckspiel").json()["eingerichtet"] is False


def test_rueckspiel_prueft_pfad_und_abtastrate(audio_client, monkeypatch):
    client, audio_main, _ = audio_client
    monkeypatch.setattr(audio_main.config, "output_channels", [3, 4])
    monkeypatch.setattr(audio_main.continuous_recorder, "rueckspiel_bereit", lambda: True)

    r = client.post("/api/session/rueckspiel", json={"wav_path": "/etc/hosts", "from_s": 0, "to_s": 1})
    assert r.status_code == 400

    wav = audio_main.config.output_dir / "rate.wav"
    wav.parent.mkdir(parents=True, exist_ok=True)
    _make_silent_wav(wav, duration_ms=1000, frame_rate=44_100)
    r = client.post("/api/session/rueckspiel", json={"wav_path": str(wav), "from_s": 0, "to_s": 0.5})
    assert r.status_code == 422
    assert r.json()["detail"] == "Die Abtastrate der Aufnahme passt nicht zum Ausgang"


def test_endpoint_lehnt_ergaenzten_track_ab(audio_client, tmp_path):
    """Zweite Sperre neben der API: ein von der Automatik ergänzter, unbestätigter Track
    wird weder geschnitten noch hochgeladen — egal, was im Payload sonst steht."""
    client, audio_main, _ = audio_client
    wav = tmp_path / "session.wav"
    _make_silent_wav(wav, duration_ms=10_000)

    resp = client.post("/api/session/segment-export", json={
        "wav_path": str(wav), "start_seconds": 2.0, "end_seconds": 7.0,
        "mp3_filename": "ergaenzt.mp3", "remote_subpath": "Gottesdienste/x/Track-01 - Gebet.mp3",
        "copycenter_folder": "CopyCenter/x", "online": {"event": {}, "recording": {}},
        "quelle": "luecke_auto",
    })
    assert resp.status_code == 409
    assert not list(tmp_path.rglob("ergaenzt.mp3"))


# ─── Vermeldungen gehen nie als Audio hinaus ──────────────────────────────────

def test_endpoint_vermeldungen_werden_nie_exportiert(audio_client, tmp_path):
    client, audio_main, _ = audio_client
    wav = tmp_path / "session.wav"
    _make_silent_wav(wav, duration_ms=4_000)
    for extra in ({"marker_type": "Vermeldungen", "mp3_filename": "a.mp3"},
                  {"mp3_filename": "2026-11-08_Vermeldungen.mp3"},
                  {"mp3_filename": "a.mp3", "remote_subpath": "Gottesdienste/x/Track-09 - Vermeldungen.mp3"}):
        resp = client.post("/api/session/segment-export", json={
            "wav_path": str(wav), "start_seconds": 0.5, "end_seconds": 2.0, **extra})
        assert resp.status_code == 422, extra
    assert not list(tmp_path.rglob("*.mp3"))


def test_endpoint_vermeldungen_suchen(audio_client, monkeypatch):
    """Suchen und einreichen — Sprachmodell, whisper und App nachgebaut."""
    client, audio_main, _ = audio_client
    ordner = audio_main.config.output_dir / "sessions" / "2026-11-08_Sonntagabend_001"
    ordner.mkdir(parents=True, exist_ok=True)
    wav = ordner / "aufnahme.wav"
    _make_silent_wav(wav, duration_ms=1_000)
    gefunden = {"eintraege": [{"art": "hinweis", "titel": "Dank", "beleg": "herzlichen Dank für die Karte"}],
                "stuecke": [], "bloecke": [[10.0, 70.0]]}
    monkeypatch.setattr(audio_main.vermeldungen_modul, "finde", lambda *a, **k: gefunden)
    eingereicht = []
    monkeypatch.setattr(audio_main.vermeldungen_modul, "einreichen",
                        lambda c, q, e, w: eingereicht.append((q, e)) or {"pruefen_pfad": "/verwaltung/vermeldungen",
                                                                          "eintraege": [{"status": "neu"}]})
    monkeypatch.setattr(audio_main.online_modul, "_anmelden", lambda c: None)
    nutzlast = {"wav_path": str(wav), "bereiche": [{"von": 0, "bis": 1e7, "grund": "nachlauf"}],
                "datum": "2026-11-08", "quelle": {"system": "akouo", "session": 37}}

    # online_modul kann ein älteres config-Objekt halten (siehe audio_client) — direkt umstellen
    monkeypatch.setattr(audio_main.online_modul, "app_eingerichtet", lambda: False)
    r = client.post("/api/session/vermeldungen/suchen", json=nutzlast).json()
    assert r["status"] == "nicht_eingerichtet" and eingereicht == []

    monkeypatch.setattr(audio_main.online_modul, "app_eingerichtet", lambda: True)
    monkeypatch.setattr(audio_main.config, "online_api_url", "https://app.test")
    assert client.post("/api/session/vermeldungen/suchen",
                       json={**nutzlast, "senden": False}).json()["status"] == "gefunden"
    r = client.post("/api/session/vermeldungen/suchen", json=nutzlast).json()
    assert r["status"] == "gesendet" and r["pruefen_url"] == "https://app.test/verwaltung/vermeldungen"
    assert eingereicht[0][0]["session"] == 37

    monkeypatch.setattr(audio_main.vermeldungen_modul, "finde", lambda *a, **k: None)
    assert client.post("/api/session/vermeldungen/suchen", json=nutzlast).status_code == 503
    # Nur Aufnahmen aus dem Aufnahmeordner
    fremd = {**nutzlast, "wav_path": "/etc/hosts"}
    assert client.post("/api/session/vermeldungen/suchen", json=fremd).status_code == 400


# ─── Gegenproben des Prüfers (Integration 2026-11-16) ─────────────────────────

def test_pruefer_vermeldungen_dateiname_ohne_grossschreibung(audio_client, tmp_path):
    """Ein Aufrufer ohne marker_type, der den Dateinamen klein schreibt, kommt nicht durch."""
    client, audio_main, _ = audio_client
    wav = tmp_path / "session.wav"
    _make_silent_wav(wav, duration_ms=4_000)
    for extra in ({"mp3_filename": "2026-11-08_vermeldungen.mp3"},
                  {"mp3_filename": "a.mp3", "remote_subpath": "Gottesdienste/x/Track-09 - VERMELDUNGEN.mp3"}):
        r = client.post("/api/session/segment-export", json={
            "wav_path": str(wav), "start_seconds": 0.5, "end_seconds": 2.0, **extra})
        assert r.status_code == 422, extra
    assert not list(tmp_path.rglob("*.mp3"))


def test_pruefer_ergaenzt_ohne_typ_und_mit_harmlosem_namen(audio_client, tmp_path):
    """quelle luecke_auto allein reicht für die Sperre — auch mit Online-Ersetzen."""
    client, audio_main, _ = audio_client
    wav = tmp_path / "session.wav"
    _make_silent_wav(wav, duration_ms=4_000)
    r = client.post("/api/session/segment-export", json={
        "wav_path": str(wav), "start_seconds": 0.5, "end_seconds": 2.0, "mp3_filename": "Predigt.mp3",
        "quelle": "luecke_auto", "online": {"event": {}, "recording": {}}, "online_ersetzen": True,
        "allow_overwrite": True})
    assert r.status_code == 409
    assert not list(tmp_path.rglob("*.mp3"))


def test_pruefer_vermeldungssuche_nicht_an_der_laufenden_aufnahme(audio_client, monkeypatch):
    """Nur nach dem Stopp: an der wachsenden Datei der laufenden Aufnahme lehnt der Dienst ab."""
    client, audio_main, _ = audio_client
    ordner = audio_main.config.output_dir / "sessions" / "2026-11-15_Pruefung_001"
    ordner.mkdir(parents=True, exist_ok=True)
    wav = ordner / "aufnahme.wav"
    _make_silent_wav(wav, duration_ms=1_000)
    aufgerufen = []
    monkeypatch.setattr(audio_main.vermeldungen_modul, "finde",
                        lambda *a, **k: aufgerufen.append(1) or {"eintraege": [], "stuecke": [], "bloecke": []})
    monkeypatch.setattr(audio_main.continuous_recorder, "status",
                        lambda: {"state": "recording", "wav_path": str(wav)})
    nutzlast = {"wav_path": str(wav), "bereiche": [{"von": 0, "bis": 1e7, "grund": "nachlauf"}],
                "datum": "2026-11-15", "quelle": {"system": "akouo", "session": 1}}
    assert client.post("/api/session/vermeldungen/suchen", json=nutzlast).status_code == 409
    assert aufgerufen == []
    monkeypatch.setattr(audio_main.continuous_recorder, "status", lambda: {"state": "idle"})
    assert client.post("/api/session/vermeldungen/suchen", json={**nutzlast, "senden": False}).status_code == 200
    assert aufgerufen == [1]
