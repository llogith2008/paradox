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
RASA_TA_HF_BASE = "https://huggingface.co/tinisoft/piper-ta_IN-rasa_female-medium/resolve/main"
PIPER_VOICES = [
    (f"{PIPER_HF_BASE}/en/en_US/lessac/medium/en_US-lessac-medium.onnx", "en_US-lessac-medium.onnx"),
    (f"{PIPER_HF_BASE}/en/en_US/lessac/medium/en_US-lessac-medium.onnx.json", "en_US-lessac-medium.onnx.json"),
    (f"{RASA_TA_HF_BASE}/ta_IN-rasa_female-medium.onnx", "ta_IN-rasa_female-medium.onnx"),
    (f"{RASA_TA_HF_BASE}/ta_IN-rasa_female-medium.onnx.json", "ta_IN-rasa_female-medium.onnx.json"),
]
GPL3_LICENSE_URL = "https://www.gnu.org/licenses/gpl-3.0.txt"
MIN_WAV_BYTES = 10_000
MIN_WAV_RMS = 0.005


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


def build_piper_ta_sidecar(repo_root: Path, bundle_dir: Path, work_dir: Path) -> Path:
    """Package OHF-Voice/piper1-gpl as an isolated GPL-3.0 subprocess sidecar (`piper-ta/`)."""
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "--upgrade", "piper-tts>=1.3.0", "pyinstaller"],
        check=True,
    )
    wrapper_script = repo_root / "scripts" / "build_piper_ta.py"
    dist_dir = work_dir / "pyi-dist"
    build_dir = work_dir / "pyi-build"
    spec_dir = work_dir / "pyi-spec"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--onedir",
            "--name",
            "piper-ta",
            "--collect-all",
            "piper",
            "--console",
            "--distpath",
            str(dist_dir),
            "--workpath",
            str(build_dir),
            "--specpath",
            str(spec_dir),
            str(wrapper_script),
        ],
        check=True,
    )
    built_dir = dist_dir / "piper-ta"
    out_dir = bundle_dir / "piper-ta"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    shutil.copytree(built_dir, out_dir, symlinks=True)
    exe_name = "piper-ta.exe" if sys.platform == "win32" else "piper-ta"
    bin_path = out_dir / exe_name
    if not bin_path.is_file():
        raise RuntimeError(f"Missing frozen piper-ta sidecar: {bin_path}")
    if sys.platform != "win32":
        bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    # Locate espeak-ng-data inside the piper-tts wheel (any layout), or fall back to
    # the bundled `<bundle>/piper/espeak-ng-data` (verified to contain `phontab` + `ta_dict`).
    espeak_probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import pathlib, piper; "
                "root = pathlib.Path(piper.__file__).resolve().parent; "
                "hits = list(root.rglob('phontab')) + list(root.parent.rglob('espeak-ng-data/phontab')); "
                "print(hits[0].parent if hits else '')"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    probe_out = espeak_probe.stdout.strip()
    candidates = []
    if probe_out:
        candidates.append(Path(probe_out))
    candidates.append(bundle_dir / "piper" / "espeak-ng-data")
    espeak_src = next((c for c in candidates if (c / "phontab").is_file()), None)
    if espeak_src is None:
        raise RuntimeError(f"Missing espeak-ng-data/phontab in any candidate: {candidates}")
    espeak_dst = out_dir / "espeak-ng-data"
    if espeak_dst.exists():
        shutil.rmtree(espeak_dst)
    shutil.copytree(espeak_src, espeak_dst)
    print(f"  copied espeak-ng-data from {espeak_src} -> {espeak_dst}")

    notices_src = repo_root / "THIRD_PARTY_NOTICES.md"
    if notices_src.is_file():
        shutil.copy2(notices_src, bundle_dir / "THIRD_PARTY_NOTICES.md")
    try:
        download(GPL3_LICENSE_URL, out_dir / "LICENSE-GPL-3.0.txt")
    except Exception as exc:
        (out_dir / "LICENSE-GPL-3.0.txt").write_text(
            f"GNU GPL v3.0-or-later applies to piper-ta (OHF-Voice/piper1-gpl & espeak-ng).\n"
            f"Source: https://github.com/OHF-Voice/piper1-gpl\nFetch note: {exc}\n",
            encoding="utf-8",
        )
    return bin_path


def compute_wav_rms(path: Path) -> float:
    import math
    import struct

    with wave.open(str(path), "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    if len(raw) < 2:
        return 0.0
    samples = struct.unpack(f"<{len(raw) // 2}h", raw[: (len(raw) // 2) * 2])
    if not samples:
        return 0.0
    mean_sq = sum((s / 32768.0) ** 2 for s in samples) / len(samples)
    return math.sqrt(mean_sq)


def write_silent_wav(path: Path, seconds: float = 1.0, rate: int = 16000) -> None:
    frames = int(seconds * rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * frames)


def run_smoke_tests(
    tinyasr_bin: Path, piper_bin: Path, piper_ta_bin: Path, bundle_dir: Path, work_dir: Path
) -> None:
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

    # 2. Fail-closed English (MIT piper 1.2) + Tamil (GPL-3.0 piper-ta) WAV + RMS smoke tests
    env = os.environ.copy()
    if sys.platform != "win32":
        prev = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = f"{piper_bin.parent}:{prev}" if prev else str(piper_bin.parent)

    for exe, out_flag, voice_file, sample_text, label in [
        (
            piper_bin,
            "--output_file",
            "en_US-lessac-medium.onnx",
            "Paradox offline English voice is ready.",
            "en",
        ),
        (
            piper_ta_bin,
            "--output-file",
            "ta_IN-rasa_female-medium.onnx",
            "வணக்கம், நான் Paradox. பேட்டரி 80% உள்ளது, உங்கள் உதவிக்கு தயாராக இருக்கிறேன்.",
            "ta",
        ),
    ]:
        out_wav = work_dir / f"piper_{label}.wav"
        subprocess.run(
            [
                str(exe),
                "--model",
                str(tts_dir / voice_file),
                out_flag,
                str(out_wav),
            ],
            input=sample_text.encode("utf-8"),
            cwd=exe.parent,
            env=env,
            timeout=90,
            check=True,
        )
        size = out_wav.stat().st_size if out_wav.is_file() else 0
        rms = compute_wav_rms(out_wav) if size > 44 else 0.0
        if size < MIN_WAV_BYTES or rms <= MIN_WAV_RMS:
            raise RuntimeError(
                f"Piper smoke [{label}] FAILED: size={size} B (min {MIN_WAV_BYTES}), rms={rms:.5f} (min {MIN_WAV_RMS})"
            )
        print(f"Piper smoke [{label}] OK: {size} bytes, rms={rms:.4f}")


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

        # 4. Build isolated GPL-3.0 piper-ta sidecar (OHF-Voice/piper1-gpl)
        piper_ta_bin = build_piper_ta_sidecar(repo_root, bundle_dir, work_dir)

        # 5. Download Piper English & Tamil neural voices
        tts_dir = bundle_dir / "models" / "tts"
        tts_dir.mkdir(parents=True, exist_ok=True)
        for url, local_name in PIPER_VOICES:
            download(url, tts_dir / local_name)

        # 6. Live end-to-end offline STT + EN & TA TTS WAV/RMS smoke verification
        run_smoke_tests(tinyasr_bin, piper_bin, piper_ta_bin, bundle_dir, work_dir)

    print(f"Bundle complete at {bundle_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
