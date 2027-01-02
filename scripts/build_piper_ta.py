#!/usr/bin/env python3
"""Standalone stdin->WAV CLI wrapper around OHF-Voice/piper1-gpl (GPL-3.0-or-later).

Packaged as an isolated subprocess sidecar (`piper-ta/piper-ta(.exe)`) by
`scripts/bundle_offline_voice.py` so `paradox-ui` / `paradox-node` invoke Tamil
neural TTS strictly over stdin + temp WAV file without linking GPL code.
"""

from __future__ import annotations

import argparse
import sys
import wave
from pathlib import Path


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
    args = parser.parse_args()

    text = sys.stdin.buffer.read().decode("utf-8", errors="replace").strip()
    if not text:
        print("empty stdin text", file=sys.stderr)
        return 2

    model_path = Path(args.model)
    if not model_path.is_file():
        print(f"model not found: {model_path}", file=sys.stderr)
        return 2

    from piper import PiperVoice  # type: ignore[import-untyped]

    voice = PiperVoice.load(str(model_path))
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
