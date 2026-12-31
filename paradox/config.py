"""Configuration management for PARADOX."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

DATA_DIR = Path(os.environ.get("PARADOX_DATA_DIR", Path.home() / ".paradox"))
ENV_PATH = DATA_DIR / ".env"
DB_PATH = DATA_DIR / "memory.db"
SETTINGS_PATH = DATA_DIR / "settings.json"
AUDIO_CACHE_DIR = DATA_DIR / "artifacts" / "audio"
SCREENSHOTS_DIR = DATA_DIR / "artifacts" / "screenshots"
CAMERA_DIR = DATA_DIR / "artifacts" / "camera"
RESEARCH_IMAGES_DIR = DATA_DIR / "artifacts" / "research_images"
PHONE_DIR = DATA_DIR / "artifacts" / "phone"
BLENDER_DIR = DATA_DIR / "artifacts" / "blender"
CALENDAR_ICS_PATH = DATA_DIR / "calendar.ics"
WHATSAPP_PROFILE_DIR = DATA_DIR / "whatsapp_profile"
PLUGINS_DIR = DATA_DIR / "plugins"

# Load project .env first if present, then ~/.paradox/.env (private keys take precedence).
_PROJECT_ENV = Path(__file__).resolve().parent.parent / ".env"
if _PROJECT_ENV.exists():
    load_dotenv(_PROJECT_ENV, override=False)
if ENV_PATH.exists():
    load_dotenv(ENV_PATH, override=True)


@dataclass(frozen=True)
class ModelSpec:
    """Catalog entry for a supported AI model."""

    id: str
    provider: str
    label: str
    role: str  # "fast" | "balanced" | "reasoning" | "vision"
    description: str


MODEL_CATALOG: list[ModelSpec] = [
    ModelSpec(
        id="qwen4-35b-a3b",
        provider="modal_qwen",
        label="Qwen4 35B-A3B (Modal High-End Vision + Skydive Brain)",
        role="vision",
        description="Self-hosted multimodal Qwen4-35B-A3B on Modal (text + vision grounding + fast Skydive cursor control).",
    ),
    ModelSpec(
        id="gemini-helium-low",
        provider="antigravity",
        label="Antigravity · Gemini Helium (Low, Fast)",
        role="fast",
        description="Uses your signed-in Antigravity CLI (agy -p) session as PARADOX's brain (~5s/turn).",
    ),
    ModelSpec(
        id="gemini-helium-medium",
        provider="antigravity",
        label="Antigravity · Gemini Helium (Medium)",
        role="balanced",
        description="Balanced Antigravity CLI brain via official agy -p streaming.",
    ),
    ModelSpec(
        id="gemini-helium-high",
        provider="antigravity",
        label="Antigravity · Gemini Helium (High)",
        role="reasoning",
        description="High-effort Antigravity CLI brain via official agy -p streaming.",
    ),
    ModelSpec(
        id="gemini-helium-xhigh",
        provider="antigravity",
        label="Antigravity · Gemini Helium (XHigh)",
        role="reasoning",
        description="Maximum-effort Antigravity CLI brain via official agy -p streaming.",
    ),
    ModelSpec(
        id="gemini-4-hydrogen-low",
        provider="antigravity",
        label="Antigravity · Gemini Hydrogen (Low)",
        role="fast",
        description="Gemini Hydrogen via official agy -p CLI.",
    ),
    ModelSpec(
        id="gemini-4-hydrogen-high",
        provider="antigravity",
        label="Antigravity · Gemini Hydrogen (High)",
        role="reasoning",
        description="Gemini Hydrogen (High) via official agy -p CLI.",
    ),
    ModelSpec(
        id="apex-mind-14b",
        provider="apex_mind",
        label="Apex Mind 14B (Your Upgraded Cloud Model)",
        role="reasoning",
        description="Your own 14B Coder + Reasoning model hosted on a cloud endpoint (APEX_MIND_BASE_URL).",
    ),
    ModelSpec(
        id="apex-mind-7b",
        provider="apex_mind",
        label="Apex Mind 7B (Your Custom Cloud Model)",
        role="reasoning",
        description="Your own distilled Qwen2.5-7B model hosted on a cloud endpoint (APEX_MIND_BASE_URL).",
    ),
    ModelSpec(
        id="qwen/qwen3.8-27b",
        provider="groq",
        label="Groq Qwen 3.8 27B (Fastest Live)",
        role="balanced",
        description="Sub-second (0.3s) multilingual (Tamil/Tanglish/English) & tool calling on Groq.",
    ),
    ModelSpec(
        id="openai/gpt-oss-120b",
        provider="groq",
        label="Groq GPT-OSS 120B (Flagship Live)",
        role="reasoning",
        description="High-intelligence 120B LPU reasoning and tool planning at Groq speed (0.7s).",
    ),
    ModelSpec(
        id="openai/gpt-oss-20b",
        provider="groq",
        label="Groq GPT-OSS 20B (Ultra-Fast)",
        role="fast",
        description="Sub-second LPU inference for instant replies and fast chat (0.7s).",
    ),
    ModelSpec(
        id="gemini-3.1-flash-lite",
        provider="gemini",
        label="Gemini 3.1 Flash Lite (Live)",
        role="fast",
        description="Fast (~0.8s), natural multilingual replies (English, Tamil, Tanglish).",
    ),
    ModelSpec(
        id="gemini-3-flash-preview",
        provider="gemini",
        label="Gemini 3 Flash Preview (Live)",
        role="balanced",
        description="Stronger reasoning & nuanced conversation (~1.5s).",
    ),
    ModelSpec(
        id="nvidia/nemotron-3.5-super-vl-120b-a12b",
        provider="nvidia",
        label="NVIDIA Nemotron 3.5 Super VL 120B (Vision Live)",
        role="vision",
        description="Multimodal vision & screen/image understanding via NVIDIA NIM (~2.2s).",
    ),
    ModelSpec(
        id="nvidia/nemotron-3.5-lightning-30b-a3b",
        provider="nvidia",
        label="NVIDIA Nemotron 3.5 Lightning 30B (Slow)",
        role="reasoning",
        description="Higher-latency reasoning model via NVIDIA NIM (~6.6s).",
    ),
    ModelSpec(
        id="gemini-3.1-pro-preview",
        provider="gemini",
        label="Gemini 3.1 Pro Preview (Quota / 429)",
        role="reasoning",
        description="Deep reasoning — currently rate-limited (HTTP 429) on free quota.",
    ),
    ModelSpec(
        id="moonshotai/kimi-k3.1-pro",
        provider="nvidia",
        label="Kimi K3.1 Pro (Slow / Timeout)",
        role="reasoning",
        description="Deep analytical reasoning via NVIDIA NIM (frequently times out).",
    ),
    ModelSpec(
        id="nvidia/nemotron-3.5-bolt-e4b",
        provider="nvidia",
        label="NVIDIA Nemotron 3.5 Bolt E4B (Timeout)",
        role="fast",
        description="NVIDIA NIM fast tier (currently timing out).",
    ),
    ModelSpec(
        id="mistralai/mistral-large-4-1t-a52b",
        provider="nvidia",
        label="Mistral Large 4 (Gone / 410)",
        role="balanced",
        description="Deprecated/unavailable on NVIDIA NIM (HTTP 410).",
    ),
]


@dataclass
class VoiceSettings:
    """Voice interaction preferences."""

    enabled: bool = True
    continuous_listening: bool = True
    wake_word_enabled: bool = False
    wake_word: str = "paradox"
    stt_lang: str = "en-IN"
    voice_en: str = "en-GB-RyanNeural"
    voice_tanglish: str = "en-IN-PrabhatNeural"
    voice_ta: str = "ta-IN-ValluvarNeural"
    speech_rate: float = 1.05  # 0.75 - 1.50
    auto_listen_after_speak: bool = True
    barge_in_while_speaking: bool = False  # Speaker-safe default pauses STT during TTS playback
    chimes_enabled: bool = True


@dataclass
class ParadoxSettings:
    """Persisted runtime settings for PARADOX."""

    primary_provider: str = os.environ.get(
        "PARADOX_DEFAULT_PROVIDER",
        "modal_qwen" if os.environ.get("MODAL_BASE_URL", "").strip() else "gemini",
    )
    primary_model: str = os.environ.get(
        "PARADOX_DEFAULT_MODEL",
        (os.environ.get("LLM_MODEL", "").strip() or "qwen4-35b-a3b")
        if os.environ.get("MODAL_BASE_URL", "").strip()
        else "gemini-3.1-flash-lite",
    )
    fallback_provider: str = os.environ.get(
        "PARADOX_FALLBACK_PROVIDER",
        "gemini" if os.environ.get("MODAL_BASE_URL", "").strip() else "nvidia",
    )
    fallback_model: str = os.environ.get(
        "PARADOX_FALLBACK_MODEL",
        "gemini-3.1-flash-lite"
        if os.environ.get("MODAL_BASE_URL", "").strip()
        else "nvidia/nemotron-3.5-super-vl-120b-a12b",
    )
    vision_provider: str = os.environ.get(
        "PARADOX_VISION_PROVIDER",
        "modal_qwen" if os.environ.get("MODAL_BASE_URL", "").strip() else "gemini",
    )
    vision_model: str = os.environ.get(
        "PARADOX_VISION_MODEL",
        (os.environ.get("LLM_MODEL", "").strip() or "qwen4-35b-a3b")
        if os.environ.get("MODAL_BASE_URL", "").strip()
        else "gemini-3.1-flash-lite",
    )
    vision_expert_provider: str = os.environ.get(
        "PARADOX_VISION_EXPERT_PROVIDER",
        "expert_vision"
        if os.environ.get("VISION_EXPERT_BASE_URL", "").strip()
        else (
            "gemini"
            if os.environ.get("GEMINI_API_KEY", "").strip()
            else ("nvidia" if os.environ.get("NVIDIA_API_KEY", "").strip() else "modal_qwen")
        ),
    )
    vision_expert_model: str = os.environ.get(
        "PARADOX_VISION_EXPERT_MODEL",
        "gemini-3-flash-preview"
        if (
            not os.environ.get("VISION_EXPERT_BASE_URL", "").strip()
            and os.environ.get("GEMINI_API_KEY", "").strip()
        )
        else "nvidia/nemotron-3.5-super-vl-120b-a12b",
    )
    vision_fallback_provider: str = "gemini"
    vision_fallback_model: str = "gemini-3.1-flash-lite"
    temperature: float = 0.65
    max_context_turns: int = 14
    request_timeout_sec: int = 25
    response_verbosity: str = "adaptive"  # "concise" | "adaptive" | "detailed"
    personality: str = "friend"  # "friend" | "professional" | "coach" | "creative" | "nerd" | "concise"
    ui_theme: str = "dark"  # "dark" | "midnight" | "emerald" | "amber"
    voice: VoiceSettings = field(default_factory=VoiceSettings)


def ensure_data_dirs() -> None:
    """Ensure ~/.paradox and artifact subdirectories exist."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    CAMERA_DIR.mkdir(parents=True, exist_ok=True)
    RESEARCH_IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    PHONE_DIR.mkdir(parents=True, exist_ok=True)
    BLENDER_DIR.mkdir(parents=True, exist_ok=True)
    WHATSAPP_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    PLUGINS_DIR.mkdir(parents=True, exist_ok=True)
    home = Path.home()
    for d in (home / "Documents", home / "Downloads", home / ".local" / "bin"):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass


def get_api_keys() -> dict[str, str]:
    """Return configured API keys from environment without mutating them."""
    return {
        "gemini": os.environ.get("GEMINI_API_KEY", "").strip(),
        "nvidia": os.environ.get("NVIDIA_API_KEY", "").strip(),
        "groq": os.environ.get("GROQ_API_KEY", "").strip(),
        "apex_mind": os.environ.get("APEX_MIND_API_KEY", "").strip(),
        "apex_mind_base_url": os.environ.get("APEX_MIND_BASE_URL", "").strip(),
        "modal_base_url": os.environ.get("MODAL_BASE_URL", "").strip(),
        "modal_api_key": os.environ.get("MODAL_API_KEY", "").strip(),
        "modal_proxy_token_id": os.environ.get("MODAL_PROXY_TOKEN_ID", "").strip(),
        "modal_proxy_token_secret": os.environ.get("MODAL_PROXY_TOKEN_SECRET", "").strip(),
        "llm_model": os.environ.get("LLM_MODEL", "").strip(),
        "vision_expert_base_url": os.environ.get("VISION_EXPERT_BASE_URL", "").strip(),
        "vision_expert_api_key": os.environ.get("VISION_EXPERT_API_KEY", "").strip(),
    }


ALLOWED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "EMAIL_ADDRESS",
        "EMAIL_APP_PASSWORD",
        "EMAIL_IMAP_HOST",
        "EMAIL_SMTP_HOST",
        "GEMINI_API_KEY",
        "NVIDIA_API_KEY",
        "APEX_MIND_BASE_URL",
        "APEX_MIND_API_KEY",
        "APEX_MIND_MODEL",
        "FLASHCUA_BASE_URL",
        "FLASHCUA_API_KEY",
        "FLASHCUA_MODEL",
        "FLASHCUA_TIMEOUT_SEC",
        "FLASHCUA_JPEG_QUALITY",
        "GROUNDING_BASE_URL",
        "GROUNDING_API_KEY",
        "GROUNDING_MODEL",
        "AGY_BIN",
        "AGY_HOME",
        "PARADOX_DEFAULT_PROVIDER",
        "PARADOX_DEFAULT_MODEL",
        "PARADOX_FALLBACK_PROVIDER",
        "PARADOX_FALLBACK_MODEL",
        "PARADOX_VISION_PROVIDER",
        "PARADOX_VISION_MODEL",
        "PARADOX_VISION_EXPERT_PROVIDER",
        "PARADOX_VISION_EXPERT_MODEL",
        "VISION_EXPERT_BASE_URL",
        "VISION_EXPERT_API_KEY",
        "PARADOX_WHISPER_MODEL",
        "CALENDAR_ICS_URL",
        "PARADOX_API_TOKEN",
        "PARADOX_AUTH_ALLOW_LOCALHOST",
    }
)

SECRET_ENV_KEYS: frozenset[str] = frozenset(
    {
        "EMAIL_APP_PASSWORD",
        "GEMINI_API_KEY",
        "NVIDIA_API_KEY",
        "APEX_MIND_API_KEY",
        "FLASHCUA_API_KEY",
        "GROUNDING_API_KEY",
        "VISION_EXPERT_API_KEY",
        "PARADOX_API_TOKEN",
    }
)


def get_api_token() -> str:
    """Return configured LAN/API Bearer token if authentication is enabled."""
    return os.environ.get("PARADOX_API_TOKEN", "").strip()


def mask_secret(value: str) -> str:
    """Return a redacted representation of a secret without exposing credentials."""
    clean = (value or "").strip()
    if not clean:
        return ""
    if len(clean) <= 6:
        return "•" * len(clean)
    return f"{clean[:2]}{'•' * min(8, len(clean) - 4)}{clean[-2:]}"


def _format_env_line(key: str, value: str) -> str:
    if any(ch in value for ch in (" ", "#", '"', "'", "\t")) or not value:
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'{key}="{escaped}"'
    return f"{key}={value}"


def update_env_vars(
    updates: dict[str, str],
    env_path: Path = ENV_PATH,
    *,
    update_process_env: bool = True,
) -> list[str]:
    """Safely update allowlisted key=value pairs in ~/.paradox/.env and live process env."""
    clean_updates: dict[str, str] = {}
    for raw_k, raw_v in updates.items():
        key = str(raw_k).strip().upper()
        if key not in ALLOWED_ENV_KEYS:
            raise ValueError(f"Unsupported configuration key: '{key}'.")
        val = str(raw_v).replace("\r", " ").replace("\n", " ").strip()
        clean_updates[key] = val

    if not clean_updates:
        return []

    env_path.parent.mkdir(parents=True, exist_ok=True)
    existing_lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []

    remaining = dict(clean_updates)
    new_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            new_lines.append(line)
            continue
        k_part = stripped.split("=", 1)[0].strip()
        if k_part in remaining:
            val = remaining.pop(k_part)
            if val:
                new_lines.append(_format_env_line(k_part, val))
        else:
            new_lines.append(line)

    for k_part, val in remaining.items():
        if val:
            new_lines.append(_format_env_line(k_part, val))

    content = "\n".join(new_lines) + ("\n" if new_lines else "")
    tmp_path = env_path.with_suffix(".env.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.chmod(tmp_path, 0o600)
    tmp_path.replace(env_path)
    os.chmod(env_path, 0o600)

    if update_process_env:
        for k_part, val in clean_updates.items():
            if val:
                os.environ[k_part] = val
            else:
                os.environ.pop(k_part, None)

    return sorted(clean_updates.keys())


def load_settings(path: Path = SETTINGS_PATH) -> ParadoxSettings:
    """Load persisted settings from disk, falling back to defaults."""
    ensure_data_dirs()
    defaults = ParadoxSettings()
    if not path.exists():
        return defaults
    try:
        raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        voice_raw = raw.pop("voice", {})
        voice = VoiceSettings(
            **{
                k: v
                for k, v in voice_raw.items()
                if k in VoiceSettings.__dataclass_fields__
            }
        )
        filtered = {
            k: v
            for k, v in raw.items()
            if k in ParadoxSettings.__dataclass_fields__
        }
        return ParadoxSettings(**filtered, voice=voice)
    except Exception:
        return defaults


def save_settings(settings: ParadoxSettings, path: Path = SETTINGS_PATH) -> None:
    """Persist settings safely to JSON."""
    ensure_data_dirs()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
