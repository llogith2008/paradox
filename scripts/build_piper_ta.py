#!/usr/bin/env python3
"""Standalone stdin->WAV CLI wrapper around OHF-Voice/piper1-gpl (GPL-3.0-or-later).

Packaged as an isolated subprocess sidecar (`piper-ta/piper-ta(.exe)`) by
`scripts/bundle_offline_voice.py` so `paradox-ui` / `paradox-node` invoke Tamil
neural TTS strictly over stdin + temp WAV file without linking GPL code.
"""

from __future__ import annotations

import argparse
import inspect
import os
import sys
import wave
from pathlib import Path


def find_espeak_data_dir() -> Path | None:
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "espeak-ng-data")
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "piper" / "espeak-ng-data")
            candidates.append(Path(meipass) / "espeak-ng-data")
    candidates.append(Path(__file__).resolve().parent / "espeak-ng-data")
    for c in candidates:
        if (c / "phontab").is_file():
            return c
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="PARADOX offline Tamil Piper TTS sidecar")
    parser.add_argument("--model", required=True, help="Path to .onnx voice model")
    parser.add_argument(
        "--output-file",
        "--output_file",
        dest="output_file",
        required=True,
        help="Destination 16-bit PCM WAV path",
    )
    parser.add_argument(
        "--espeak-data",
        dest="espeak_data",
        default=None,
        help="Optional override path to espeak-ng-data directory",
    )
    args = parser.parse_args()

    text = sys.stdin.buffer.read().decode("utf-8", errors="replace").strip()
    if not text:
        print("empty stdin text", file=sys.stderr)
        return 2

    model_path = Path(args.model)
    if not model_path.is_file():
        print(f"model not found: {model_path}", file=sys.stderr)
        return 2

    espeak_dir = Path(args.espeak_data) if args.espeak_data else find_espeak_data_dir()
    if espeak_dir is not None and (espeak_dir / "phontab").is_file():
        os.environ["ESPEAK_DATA_PATH"] = str(espeak_dir)

    from piper import PiperVoice  # type: ignore[import-untyped]

    load_kwargs: dict[str, object] = {}
    if espeak_dir is not None and (espeak_dir / "phontab").is_file():
        params = inspect.signature(PiperVoice.load).parameters
        if "espeak_data_dir" in params:
            load_kwargs["espeak_data_dir"] = espeak_dir

    voice = PiperVoice.load(str(model_path), **load_kwargs)
    out_path = Path(args.output_file)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_path), "wb") as wf:
        if hasattr(voice, "synthesize_wav"):
            voice.synthesize_wav(text, wf)
        else:
            voice.synthesize(text, wf)

    if not out_path.is_file() or out_path.stat().st_size <= 44:
        print("synthesis produced empty WAV", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
