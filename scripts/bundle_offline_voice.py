#!/usr/bin/env python3
"""Bundle Telegram TinyASR (STT) and Piper neural TTS directly into the desktop release package.

Downloads official open-source binaries and quantized models, extracts them cleanly into
<bundle_dir>/{models/tinyasr, models/tts, piper}, and executes offline smoke tests verifying
both English & Tamil STT and TTS load and execute properly on the current OS.
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import wave
import zipfile
from pathlib import Path

TINYASR_HF_BASE = "https://huggingface.co/TelegramMessenger/TinyASR/resolve/main/models"
TINYASR_FILES = [
    ("silero_vad.onnx.gz", "silero_vad.onnx"),
    ("en-ru-uk.tzf.gz", "en-ru-uk.tzf"),
    ("ta-te-kn-ml.tzf.gz", "ta-te-kn-ml.tzf"),
]

PIPER_RELEASE = "2023.11.14-2"
PIPER_ARCHIVES = {
    "linux": f"https://github.com/rhasspy/piper/releases/download/{PIPER_RELEASE}/piper_linux_x86_64.tar.gz",
    "win32": f"https://github.com/rhasspy/piper/releases/download/{PIPER_RELEASE}/piper_windows_amd64.zip",
}

PIPER_HF_BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/main"
PIPER_VOICES = [
    ("en/en_US/lessac/medium/en_US-lessac-medium.onnx", "en_US-lessac-medium.onnx"),
    ("en/en_US/lessac/medium/en_US-lessac-medium.onnx.json", "en_US-lessac-medium.onnx.json"),
    ("ta/ta_IN/google/medium/ta_IN-google-medium.onnx", "ta_IN-google-medium.onnx"),
    ("ta/ta_IN/google/medium/ta_IN-google-medium.onnx.json", "ta_IN-google-medium.onnx.json"),
]


def download(url: str, dest: Path) -> None:
    print(f"Downloading {url} -> {dest}")
    req = urllib.request.Request(url, headers={"User-Agent": "paradox-bundler/1.0"})
    with urllib.request.urlopen(req, timeout=180) as resp, open(dest, "wb") as out:
        shutil.copyfileobj(resp, out)
    size_mb = dest.stat().st_size / 1_000_000
    print(f"  saved {size_mb:.2f} MB")


def extract_piper(archive: Path, out_dir: Path) -> Path:
    tmp_extract = archive.parent / "piper_extract"
    if tmp_extract.exists():
        shutil.rmtree(tmp_extract)
    tmp_extract.mkdir(parents=True, exist_ok=True)
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive, "r") as zf:
            zf.extractall(tmp_extract)
    else:
        with tarfile.open(archive, "r:gz") as tf:
            tf.extractall(tmp_extract)
    src = tmp_extract / "piper"
    if not src.is_dir():
        raise RuntimeError(f"Expected piper/ folder inside {archive.name}")
    if out_dir.exists():
        shutil.rmtree(out_dir)
    shutil.copytree(src, out_dir, symlinks=True)
    exe_name = "piper.exe" if sys.platform == "win32" else "piper"
    piper_bin = out_dir / exe_name
    if not piper_bin.is_file():
        raise RuntimeError(f"Missing Piper executable: {piper_bin}")
    if sys.platform != "win32":
        piper_bin.chmod(piper_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return piper_bin


def build_tinyasr_cli(repo_root: Path, bundle_dir: Path, work_dir: Path) -> Path:
    build_root = work_dir / "tinyasr-build"
    if build_root.exists():
        shutil.rmtree(build_root)
    build_root.mkdir(parents=True, exist_ok=True)

    tinyasr_repo = build_root / "tinyasr"
    subprocess.run(
        ["git", "clone", "--depth", "1", "https://github.com/dkaraush/tinyasr.git", str(tinyasr_repo)],
        check=True,
    )
    wrapper_dst = build_root / "paradox-tinyasr"
    shutil.copytree(repo_root / "tools" / "paradox-tinyasr", wrapper_dst)
    subprocess.run(
        ["cargo", "build", "--release"],
        cwd=wrapper_dst,
        check=True,
    )
    exe_name = "paradox-tinyasr.exe" if sys.platform == "win32" else "paradox-tinyasr"
    built = wrapper_dst / "target" / "release" / exe_name
    if not built.is_file():
        raise RuntimeError(f"Missing built TinyASR CLI: {built}")
    dest = bundle_dir / exe_name
    shutil.copy2(built, dest)
    if sys.platform != "win32":
        dest.chmod(dest.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return dest


def write_silent_wav(path: Path, seconds: float = 1.0, rate: int = 16000) -> None:
    frames = int(seconds * rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * frames)


def run_smoke_tests(tinyasr_bin: Path, piper_bin: Path, bundle_dir: Path, work_dir: Path) -> None:
    silent_wav = work_dir / "silent.wav"
    write_silent_wav(silent_wav)
    tinyasr_dir = bundle_dir / "models" / "tinyasr"
    tts_dir = bundle_dir / "models" / "tts"

    # 1. TinyASR models sanity + EN/TA load & decode test
    r0 = subprocess.run([str(tinyasr_bin), "models"], capture_output=True, text=True, check=True)
    print("TinyASR models:", r0.stdout.strip())
    for model_file, lang in [("en-ru-uk.tzf", "en"), ("ta-te-kn-ml.tzf", "ta")]:
        res = subprocess.run(
            [
                str(tinyasr_bin),
                "transcribe",
                str(silent_wav),
                "--model-file",
                str(tinyasr_dir / model_file),
                "--vad",
                str(tinyasr_dir / "silero_vad.onnx"),
                "--lang",
                lang,
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        parsed = json.loads(res.stdout.strip())
        assert "text" in parsed, f"Unexpected TinyASR output for {lang}: {res.stdout}"
        print(f"TinyASR smoke [{lang}] OK:", res.stdout.strip())

    # 2. Piper TTS EN & TA synthesis test
    env = os.environ.copy()
    if sys.platform != "win32":
        prev = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = f"{piper_bin.parent}:{prev}" if prev else str(piper_bin.parent)

    for voice_file, sample_text, label in [
        ("en_US-lessac-medium.onnx", "PARADOX offline neural voice is ready.", "en"),
        ("ta_IN-google-medium.onnx", "வணக்கம், பாரடாக்ஸ் தயாராக உள்ளது.", "ta"),
    ]:
        out_wav = work_dir / f"piper_{label}.wav"
        subprocess.run(
            [
                str(piper_bin),
                "--model",
                str(tts_dir / voice_file),
                "--output_file",
                str(out_wav),
            ],
            input=sample_text.encode("utf-8"),
            cwd=piper_bin.parent,
            env=env,
            timeout=60,
            check=True,
        )
        size = out_wav.stat().st_size if out_wav.is_file() else 0
        if size < 10_000:
            raise RuntimeError(f"Piper smoke [{label}] produced tiny/empty WAV ({size} bytes)")
        print(f"Piper smoke [{label}] OK: {size} bytes")


def main() -> int:
    if len(sys.argv) != 3:
        print("Usage: bundle_offline_voice.py <repo_root> <bundle_dir>", file=sys.stderr)
        return 2
    repo_root = Path(sys.argv[1]).resolve()
    bundle_dir = Path(sys.argv[2]).resolve()
    bundle_dir.mkdir(parents=True, exist_ok=True)

    if sys.platform not in PIPER_ARCHIVES:
        raise RuntimeError(f"Unsupported platform for Piper bundling: {sys.platform}")

    with tempfile.TemporaryDirectory(prefix="paradox-voice-bundle-") as tmp:
        work_dir = Path(tmp)

        # 1. Build standalone zero-dep Rust paradox-tinyasr CLI
        tinyasr_bin = build_tinyasr_cli(repo_root, bundle_dir, work_dir)

        # 2. Download & gunzip Telegram TinyASR INT4 packs + Silero VAD
        tinyasr_dir = bundle_dir / "models" / "tinyasr"
        tinyasr_dir.mkdir(parents=True, exist_ok=True)
        for gz_name, raw_name in TINYASR_FILES:
            gz_path = work_dir / gz_name
            download(f"{TINYASR_HF_BASE}/{gz_name}", gz_path)
            raw_path = tinyasr_dir / raw_name
            with gzip.open(gz_path, "rb") as src, open(raw_path, "wb") as dst:
                shutil.copyfileobj(src, dst)
            print(f"  extracted {raw_name}: {raw_path.stat().st_size / 1_000_000:.2f} MB")

        # 3. Download & extract Piper standalone binary
        piper_url = PIPER_ARCHIVES[sys.platform]
        piper_archive = work_dir / Path(piper_url).name
        download(piper_url, piper_archive)
        piper_bin = extract_piper(piper_archive, bundle_dir / "piper")

        # 4. Download Piper English & Tamil neural voices
        tts_dir = bundle_dir / "models" / "tts"
        tts_dir.mkdir(parents=True, exist_ok=True)
        for rel_path, local_name in PIPER_VOICES:
            download(f"{PIPER_HF_BASE}/{rel_path}", tts_dir / local_name)

        # 5. Live end-to-end offline STT + TTS smoke verification
        run_smoke_tests(tinyasr_bin, piper_bin, bundle_dir, work_dir)

    print(f"Bundle complete at {bundle_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
