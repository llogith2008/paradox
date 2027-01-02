#!/usr/bin/env python3
"""Standalone stdin->WAV CLI wrapper around OHF-Voice/piper1-gpl (GPL-3.0-or-later).

Packaged as an isolated subprocess sidecar (`piper-ta/piper-ta(.exe)`) by
`scripts/bundle_offline_voice.py` so `paradox-ui` / `paradox-node` invoke native Tamil
neural TTS (AI4Bharat Rasa `ta_IN-rasa_female-medium`) strictly over stdin + temp WAV
without linking GPL code. Includes Tamil tech-token normalization and prosody tuning.
"""

from __future__ import annotations

import argparse
import inspect
import os
import re
import sys
import wave
from pathlib import Path

# Convert common English tech terms/shortcuts to phonetic Tamil so `espeak-ng` stays
# inside Tamil prosody instead of snapping into an American English accent mid-sentence.
_TA_REPLACEMENTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\balt\s*\+\s*space\b", re.I), "ஆல்ட் ஸ்பேஸ்"),
    (re.compile(r"\bctrl\s*\+\s*m\b", re.I), "கண்ட்ரோல் எம்"),
    (re.compile(r"\bctrl\s*\+\s*s\b", re.I), "கண்ட்ரோல் எஸ்"),
    (re.compile(r"\bctrl\s*\+\s*f\b", re.I), "கண்ட்ரோல் எப்"),
    (re.compile(r"\bctrl\s*\+\s*c\b", re.I), "கண்ட்ரோல் சி"),
    (re.compile(r"\bctrl\s*\+\s*v\b", re.I), "கண்ட்ரோல் வி"),
    (re.compile(r"\bctrl\s*\+\s*a\b", re.I), "கண்ட்ரோல் ஏ"),
    (re.compile(r"\bctrl\s*\+\s*z\b", re.I), "கண்ட்ரோல் ஜெட்"),
    (re.compile(r"\bwi-?fi\b", re.I), "வைஃபை"),
    (re.compile(r"\bbluetooth\b", re.I), "ப்ளூடூத்"),
    (re.compile(r"\bwhatsapp\b", re.I), "வாட்ஸ்அப்"),
    (re.compile(r"\byoutube\b", re.I), "யூடியூப்"),
    (re.compile(r"\bchrome\b", re.I), "குரோம்"),
    (re.compile(r"\bpowerpoint\b|\bppt\b", re.I), "பவர்பாயிண்ட்"),
    (re.compile(r"\bparadox\b", re.I), "பாரடாக்ஸ்"),
    (re.compile(r"\benter\b", re.I), "என்டர்"),
    (re.compile(r"\bGB\b"), "ஜிபி"),
    (re.compile(r"\bMB\b"), "எம்பி"),
    (re.compile(r"\bIP\b"), "ஐபி"),
    (re.compile(r"\bCPU\b"), "சிபியூ"),
    (re.compile(r"\bRAM\b"), "ரேம்"),
    (re.compile(r"(\d+)\s*%"), r"\1 சதவீதம்"),
    (re.compile(r"\bURL\b", re.I), "லிங்க்"),
    (re.compile(r"\s*[—–]\s*"), ", "),
]


def normalize_tamil_tts_text(text: str) -> str:
    out = text.strip()
    for pat, repl in _TA_REPLACEMENTS:
        out = pat.sub(repl, out)
    # Collapse repeated punctuation/spaces that create choppy eSpeak pauses.
    out = re.sub(r"[,\s]{2,}", ", ", out)
    out = re.sub(r"\s+", " ", out).strip()
    return out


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
    parser.add_argument("--length-scale", type=float, default=1.06)
    parser.add_argument("--noise-scale", type=float, default=0.667)
    parser.add_argument("--noise-w", type=float, default=0.75)
    parser.add_argument("--speaker-id", type=int, default=None)
    args = parser.parse_args()

    raw_text = sys.stdin.buffer.read().decode("utf-8", errors="replace").strip()
    text = normalize_tamil_tts_text(raw_text)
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

    synth_kwargs: dict[str, object] = {}
    try:
        from piper.config import SynthesisConfig  # type: ignore[import-untyped]

        cfg_params = inspect.signature(SynthesisConfig).parameters
        cfg_args: dict[str, object] = {}
        if "length_scale" in cfg_params:
            cfg_args["length_scale"] = args.length_scale
        if "noise_scale" in cfg_params:
            cfg_args["noise_scale"] = args.noise_scale
        if "noise_w_scale" in cfg_params:
            cfg_args["noise_w_scale"] = args.noise_w
        elif "noise_w" in cfg_params:
            cfg_args["noise_w"] = args.noise_w
        if args.speaker_id is not None and "speaker_id" in cfg_params:
            cfg_args["speaker_id"] = args.speaker_id
        synth_kwargs["syn_config"] = SynthesisConfig(**cfg_args)
    except Exception:
        pass

    with wave.open(str(out_path), "wb") as wf:
        if hasattr(voice, "synthesize_wav"):
            sig = inspect.signature(voice.synthesize_wav).parameters
            if "syn_config" in sig and "syn_config" in synth_kwargs:
                voice.synthesize_wav(text, wf, syn_config=synth_kwargs["syn_config"])
            else:
                voice.synthesize_wav(text, wf)
        else:
            voice.synthesize(text, wf)

    if not out_path.is_file() or out_path.stat().st_size <= 44:
        print("synthesis produced empty WAV", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
