"""Stage 5 verification tests: TTS LRU cache, PipeWire AEC activation, and AcousticWakeEngine."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from paradox.voice.aec import configure_pipewire_aec
from paradox.voice.tts import TTSEngine
from paradox.voice.wake import AcousticWakeEngine


def test_stage5_tts_lru_cache_pruning(tmp_path: Path) -> None:
    tts = TTSEngine(cache_dir=tmp_path)
    f1 = tmp_path / "old.mp3"
    f2 = tmp_path / "new.mp3"
    f1.write_bytes(b"A" * 600)
    f2.write_bytes(b"B" * 600)
    os.utime(f1, (1000, 1000))
    os.utime(f2, (2000, 2000))
    tts._prune_cache(max_bytes=700)
    assert not f1.exists()
    assert f2.exists()


def test_stage5_aec_apply_and_wake_engine(tmp_path: Path, monkeypatch) -> None:
    conf = tmp_path / "99-paradox-echo-cancel.conf"
    monkeypatch.setattr("paradox.voice.aec._PIPEWIRE_AEC_CONF", conf)
    with (
        patch("paradox.voice.aec.shutil.which", side_effect=lambda c: f"/usr/bin/{c}" if c in {"systemctl", "wpctl"} else None),
        patch("paradox.voice.aec.subprocess.run") as mock_run,
    ):
        mock_run.return_value = type("Proc", (), {"stdout": " * 54. paradox_aec_source\n", "returncode": 0})()
        res = configure_pipewire_aec(enable=True, apply_now=True)
    assert res["ok"] is True
    assert res["activated"] is True

    wake = AcousticWakeEngine()
    assert isinstance(wake.is_available(), bool)
