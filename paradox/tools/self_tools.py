"""Self-configuration, email setup, settings, and memory tools for PARADOX."""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable

from paradox.config import (
    ALLOWED_ENV_KEYS,
    ENV_PATH,
    SECRET_ENV_KEYS,
    SETTINGS_PATH,
    ParadoxSettings,
    get_api_keys,
    load_settings,
    mask_secret,
    save_settings,
    update_env_vars,
)
from paradox.memory.store import SensitiveDataError
from paradox.system.telemetry import is_online
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec
from paradox.tools.email_tools import _get_email_config, _verify_email_connection_sync

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_MAIL_HOST_PRESETS: dict[str, tuple[str, str]] = {
    "gmail.com": ("imap.gmail.com", "smtp.gmail.com"),
    "googlemail.com": ("imap.gmail.com", "smtp.gmail.com"),
    "outlook.com": ("outlook.office365.com", "smtp.office365.com"),
    "hotmail.com": ("outlook.office365.com", "smtp.office365.com"),
    "live.com": ("outlook.office365.com", "smtp.office365.com"),
    "office365.com": ("outlook.office365.com", "smtp.office365.com"),
    "yahoo.com": ("imap.mail.yahoo.com", "smtp.mail.yahoo.com"),
    "ymail.com": ("imap.mail.yahoo.com", "smtp.mail.yahoo.com"),
    "zoho.com": ("imap.zoho.com", "smtp.zoho.com"),
    "zoho.in": ("imap.zoho.in", "smtp.zoho.in"),
    "icloud.com": ("imap.mail.me.com", "smtp.mail.me.com"),
    "me.com": ("imap.mail.me.com", "smtp.mail.me.com"),
}


def infer_mail_hosts(email_address: str) -> tuple[str, str]:
    """Infer IMAP and SMTP hosts from an email domain."""
    domain = email_address.strip().lower().split("@")[-1]
    if domain in _MAIL_HOST_PRESETS:
        return _MAIL_HOST_PRESETS[domain]
    return f"imap.{domain}", f"smtp.{domain}"


def normalize_app_password(raw_password: str, smtp_host: str = "") -> str:
    """Trim whitespace and collapse 4x4 grouped Gmail-style app passwords."""
    cleaned = (raw_password or "").strip()
    parts = cleaned.split()
    if len(parts) == 4 and all(len(p) == 4 and p.isalnum() for p in parts):
        return "".join(parts)
    if "gmail.com" in smtp_host.lower() and len(cleaned.replace(" ", "")) == 16 and cleaned.replace(" ", "").isalnum():
        return cleaned.replace(" ", "")
    return cleaned


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s in {"1", "true", "yes", "on", "enable", "enabled"}:
        return True
    if s in {"0", "false", "no", "off", "disable", "disabled"}:
        return False
    raise ValueError(f"Expected boolean value, got '{value}'.")


def register_self_tools(
    registry: ToolRegistry,
    store: Any,
    *,
    router: Any = None,
    settings: ParadoxSettings | None = None,
    settings_path: Path = SETTINGS_PATH,
    env_path: Path = ENV_PATH,
    offline_stt: Any = None,
    on_settings_updated: Callable[[dict[str, Any]], Any] | None = None,
) -> None:
    """Register self-inspection, self-configuration, and memory management tools."""
    active_settings = settings or (router.settings if router is not None else load_settings(settings_path))

    def self_get_config() -> ToolResult:
        email_cfg = _get_email_config()
        keys = get_api_keys()
        mem_items = store.list_memories() if store and hasattr(store, "list_memories") else []
        user_email_mem = next((m["value"] for m in mem_items if m["category"] == "user_info" and m["key"] == "email"), "")
        cfg = {
            "primary": {"provider": active_settings.primary_provider, "model": active_settings.primary_model},
            "fallback": {"provider": active_settings.fallback_provider, "model": active_settings.fallback_model},
            "response_verbosity": active_settings.response_verbosity,
            "personality": getattr(active_settings, "personality", "friend"),
            "ui_theme": getattr(active_settings, "ui_theme", "dark"),
            "temperature": active_settings.temperature,
            "voice": asdict(active_settings.voice),
            "email": {
                "address": email_cfg["address"] or user_email_mem,
                "address_configured": bool(email_cfg["address"]),
                "password_configured": bool(email_cfg["password"]),
                "imap_host": email_cfg["imap_host"],
                "smtp_host": email_cfg["smtp_host"],
            },
            "providers_configured": {
                "gemini": bool(keys["gemini"]),
                "nvidia": bool(keys["nvidia"]),
            },
            "whisper_model": os.environ.get("PARADOX_WHISPER_MODEL", getattr(offline_stt, "model_size", "base")),
            "memories_count": len(mem_items),
        }
        email_state = (
            f"email={cfg['email']['address']} (IMAP/SMTP ready)"
            if cfg["email"]["address_configured"] and cfg["email"]["password_configured"]
            else f"email={cfg['email']['address'] or 'not set'} (app password missing)"
        )
        return ToolResult(
            ok=True,
            tool="SELF_GET_CONFIG",
            summary=(
                f"Primary model: {active_settings.primary_provider}/{active_settings.primary_model}; "
                f"verbosity={active_settings.response_verbosity}; {email_state}; "
                f"memories={len(mem_items)}."
            ),
            data=cfg,
        )

    async def self_configure_email(
        email_address: str = "",
        app_password: str = "",
        imap_host: str = "",
        smtp_host: str = "",
        verify_connection: bool = True,
        _confirmed: bool = False,
    ) -> ToolResult:
        current = _get_email_config()
        target_addr = email_address.strip() or current["address"]
        if not target_addr:
            return ToolResult(
                ok=False,
                tool="SELF_CONFIGURE_EMAIL",
                summary="Email address is required.",
                error="Missing email_address.",
            )
        if not _EMAIL_RE.match(target_addr):
            return ToolResult(
                ok=False,
                tool="SELF_CONFIGURE_EMAIL",
                summary=f"Invalid email address format: '{target_addr}'.",
                error="Invalid email address.",
            )

        inferred_imap, inferred_smtp = infer_mail_hosts(target_addr)
        target_imap = imap_host.strip() or (inferred_imap if email_address.strip() else current["imap_host"])
        target_smtp = smtp_host.strip() or (inferred_smtp if email_address.strip() else current["smtp_host"])
        clean_pw = normalize_app_password(app_password, target_smtp) if app_password.strip() else ""

        if not _confirmed:
            pw_note = "with app password update" if clean_pw else "address & server hosts only (no app password changed)"
            return ToolResult(
                ok=False,
                tool="SELF_CONFIGURE_EMAIL",
                summary=f"Confirmation required to save email configuration for {target_addr}.",
                requires_confirmation=True,
                confirmation_prompt=(
                    f"Update PARADOX email configuration in ~/.paradox/.env for {target_addr} "
                    f"(IMAP: {target_imap}, SMTP: {target_smtp}, {pw_note})?"
                ),
                data={
                    "email_address": target_addr,
                    "imap_host": target_imap,
                    "smtp_host": target_smtp,
                    "password_provided": bool(clean_pw),
                },
            )

        updates: dict[str, str] = {
            "EMAIL_ADDRESS": target_addr,
            "EMAIL_IMAP_HOST": target_imap,
            "EMAIL_SMTP_HOST": target_smtp,
        }
        if clean_pw:
            updates["EMAIL_APP_PASSWORD"] = clean_pw

        updated_keys = await asyncio.to_thread(update_env_vars, updates, env_path)
        if store and hasattr(store, "upsert_memory"):
            try:
                store.upsert_memory("user_info", "email", target_addr)
            except SensitiveDataError:
                pass

        has_pw = bool(clean_pw or os.environ.get("EMAIL_APP_PASSWORD", "").strip())
        verify_info: dict[str, Any] | None = None
        if has_pw and verify_connection and is_online():
            verify_info = await asyncio.to_thread(_verify_email_connection_sync)

        if verify_info and verify_info.get("ok"):
            summary = f"Saved email config for {target_addr} and verified IMAP inbox login ({target_imap})."
        elif verify_info and not verify_info.get("ok"):
            summary = (
                f"Saved email config for {target_addr} to {env_path.name}, "
                f"but IMAP verification failed: {verify_info.get('error')}"
            )
        elif has_pw:
            summary = f"Saved email config for {target_addr} ({target_imap} / {target_smtp}). Ready for live email tools."
        else:
            summary = (
                f"Saved your email address ({target_addr}) to memory and {env_path.name}. "
                "Add an App Password later (via chat or the HUD Email & Integrations modal) to enable reading/sending inbox emails."
            )

        return ToolResult(
            ok=True,
            tool="SELF_CONFIGURE_EMAIL",
            summary=summary,
            data={
                "email_address": target_addr,
                "imap_host": target_imap,
                "smtp_host": target_smtp,
                "password_configured": has_pw,
                "updated_keys": updated_keys,
                "verified_imap": verify_info,
            },
        )

    async def self_update_settings(
        primary_provider: str = "",
        primary_model: str = "",
        fallback_provider: str = "",
        fallback_model: str = "",
        response_verbosity: str = "",
        personality: str = "",
        ui_theme: str = "",
        temperature: float | None = None,
        speech_rate: float | None = None,
        voice_en: str = "",
        voice_tanglish: str = "",
        voice_ta: str = "",
        wake_word: str = "",
        wake_word_enabled: Any = None,
        continuous_listening: Any = None,
        auto_listen_after_speak: Any = None,
        voice_enabled: Any = None,
        whisper_model: str = "",
        _confirmed: bool = False,
    ) -> ToolResult:
        changes: list[str] = []
        if primary_provider.strip() or primary_model.strip():
            changes.append(
                f"primary={primary_provider.strip() or active_settings.primary_provider}/"
                f"{primary_model.strip() or active_settings.primary_model}"
            )
        if fallback_provider.strip() or fallback_model.strip():
            changes.append(
                f"fallback={fallback_provider.strip() or active_settings.fallback_provider}/"
                f"{fallback_model.strip() or active_settings.fallback_model}"
            )
        if response_verbosity.strip():
            changes.append(f"verbosity={response_verbosity.strip()}")
        if personality.strip():
            changes.append(f"personality={personality.strip()}")
        if ui_theme.strip():
            changes.append(f"ui_theme={ui_theme.strip()}")
        if temperature is not None:
            changes.append(f"temperature={float(temperature):.2f}")
        if speech_rate is not None:
            changes.append(f"speech_rate={float(speech_rate):.2f}")
        if voice_en.strip():
            changes.append(f"voice_en={voice_en.strip()}")
        if voice_tanglish.strip():
            changes.append(f"voice_tanglish={voice_tanglish.strip()}")
        if voice_ta.strip():
            changes.append(f"voice_ta={voice_ta.strip()}")
        if wake_word.strip():
            changes.append(f"wake_word={wake_word.strip()}")
        if wake_word_enabled is not None:
            changes.append(f"wake_word_enabled={wake_word_enabled}")
        if continuous_listening is not None:
            changes.append(f"continuous_listening={continuous_listening}")
        if auto_listen_after_speak is not None:
            changes.append(f"auto_listen_after_speak={auto_listen_after_speak}")
        if voice_enabled is not None:
            changes.append(f"voice_enabled={voice_enabled}")
        if whisper_model.strip():
            changes.append(f"whisper_model={whisper_model.strip()}")

        if not changes:
            return ToolResult(ok=False, tool="SELF_UPDATE_SETTINGS", summary="No settings changes provided.", error="No changes.")

        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="SELF_UPDATE_SETTINGS",
                summary="Confirmation required to update PARADOX settings.",
                requires_confirmation=True,
                confirmation_prompt=f"Apply PARADOX self-configuration changes: {', '.join(changes)}?",
                data={"planned_changes": changes},
            )

        try:
            if primary_provider.strip() or primary_model.strip():
                p = (primary_provider or active_settings.primary_provider).strip().lower()
                m = (primary_model or active_settings.primary_model).strip()
                if router is not None:
                    router.select_primary(p, m)
                else:
                    active_settings.primary_provider = p
                    active_settings.primary_model = m

            if fallback_provider.strip() or fallback_model.strip():
                fp = (fallback_provider or active_settings.fallback_provider).strip().lower()
                fm = (fallback_model or active_settings.fallback_model).strip()
                if router is not None:
                    router.select_fallback(fp, fm)
                else:
                    active_settings.fallback_provider = fp
                    active_settings.fallback_model = fm

            if response_verbosity.strip():
                rv = response_verbosity.strip().lower()
                if rv not in {"concise", "adaptive", "detailed"}:
                    raise ValueError("response_verbosity must be 'concise', 'adaptive', or 'detailed'.")
                active_settings.response_verbosity = rv

            if personality.strip():
                pm = personality.strip().lower()
                if pm not in {"friend", "professional", "coach", "creative", "nerd", "concise"}:
                    raise ValueError("personality must be one of: friend, professional, coach, creative, nerd, concise.")
                active_settings.personality = pm

            if ui_theme.strip():
                ut = ui_theme.strip().lower()
                if ut not in {"dark", "midnight", "emerald", "amber", "crimson", "cyberpunk", "frost", "slate"}:
                    raise ValueError("ui_theme must be one of: dark, midnight, emerald, amber, crimson, cyberpunk, frost, slate.")
                active_settings.ui_theme = ut

            if temperature is not None:
                temp_f = float(temperature)
                if not 0.0 <= temp_f <= 1.5:
                    raise ValueError("temperature must be between 0.0 and 1.5.")
                active_settings.temperature = round(temp_f, 2)

            if speech_rate is not None:
                rate_f = float(speech_rate)
                if not 0.6 <= rate_f <= 1.8:
                    raise ValueError("speech_rate must be between 0.6 and 1.8.")
                active_settings.voice.speech_rate = round(rate_f, 2)

            if voice_en.strip():
                active_settings.voice.voice_en = voice_en.strip()
            if voice_tanglish.strip():
                active_settings.voice.voice_tanglish = voice_tanglish.strip()
            if voice_ta.strip():
                active_settings.voice.voice_ta = voice_ta.strip()
            if wake_word.strip():
                active_settings.voice.wake_word = wake_word.strip()
            if wake_word_enabled is not None:
                active_settings.voice.wake_word_enabled = _parse_bool(wake_word_enabled)
            if continuous_listening is not None:
                active_settings.voice.continuous_listening = _parse_bool(continuous_listening)
            if auto_listen_after_speak is not None:
                active_settings.voice.auto_listen_after_speak = _parse_bool(auto_listen_after_speak)
            if voice_enabled is not None:
                active_settings.voice.enabled = _parse_bool(voice_enabled)

            if whisper_model.strip():
                wm = whisper_model.strip().lower()
                if wm not in {"tiny", "base", "small", "medium"}:
                    raise ValueError("whisper_model must be one of: tiny, base, small, medium.")
                await asyncio.to_thread(update_env_vars, {"PARADOX_WHISPER_MODEL": wm}, env_path)
                if offline_stt is not None:
                    offline_stt.model_size = wm
                    offline_stt._model = None

            save_settings(active_settings, settings_path)
            payload = asdict(active_settings)
            if on_settings_updated is not None:
                maybe_coro = on_settings_updated(payload)
                if asyncio.iscoroutine(maybe_coro):
                    await maybe_coro

            return ToolResult(
                ok=True,
                tool="SELF_UPDATE_SETTINGS",
                summary=f"Updated and saved PARADOX settings: {', '.join(changes)}.",
                data={"updated": changes, "settings": payload},
            )
        except Exception as exc:
            return ToolResult(ok=False, tool="SELF_UPDATE_SETTINGS", summary=str(exc), error=str(exc))

    async def self_update_env(key: str, value: str, _confirmed: bool = False) -> ToolResult:
        clean_k = key.strip().upper()
        if clean_k not in ALLOWED_ENV_KEYS:
            return ToolResult(
                ok=False,
                tool="SELF_UPDATE_ENV",
                summary=f"Configuration key '{clean_k}' is not in PARADOX's editable allowlist.",
                error=f"Disallowed key: {clean_k}",
            )
        clean_v = value.strip()
        if not clean_v:
            return ToolResult(ok=False, tool="SELF_UPDATE_ENV", summary="Value cannot be empty.", error="Empty value.")

        display_v = mask_secret(clean_v) if clean_k in SECRET_ENV_KEYS else clean_v
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="SELF_UPDATE_ENV",
                summary=f"Confirmation required to update {clean_k}.",
                requires_confirmation=True,
                confirmation_prompt=f"Update PARADOX environment key {clean_k} to '{display_v}' in ~/.paradox/.env?",
                data={"key": clean_k, "masked_value": display_v},
            )

        await asyncio.to_thread(update_env_vars, {clean_k: clean_v}, env_path)
        return ToolResult(
            ok=True,
            tool="SELF_UPDATE_ENV",
            summary=f"Updated {clean_k} ({display_v}) in {env_path.name} and live runtime.",
            data={"key": clean_k, "value": display_v, "secret": clean_k in SECRET_ENV_KEYS},
        )

    def memory_save(key: str, value: str, category: str = "user_info") -> ToolResult:
        if store is None or not hasattr(store, "upsert_memory"):
            return ToolResult(ok=False, tool="MEMORY_SAVE", summary="Memory store unavailable.", error="No store.")
        try:
            item = store.upsert_memory(category, key, value)
            return ToolResult(
                ok=True,
                tool="MEMORY_SAVE",
                summary=f"Saved long-term memory [{item['category']}] {item['key']} = {item['value']}.",
                data={"memory": item},
            )
        except (SensitiveDataError, ValueError) as exc:
            return ToolResult(ok=False, tool="MEMORY_SAVE", summary=str(exc), error=str(exc))

    def memory_delete(key: str, category: str = "", _confirmed: bool = False) -> ToolResult:
        if store is None or not hasattr(store, "list_memories"):
            return ToolResult(ok=False, tool="MEMORY_DELETE", summary="Memory store unavailable.", error="No store.")
        clean_k = key.strip().lower()
        items = store.list_memories(category=category.strip().lower() or None)
        matches = [m for m in items if m["key"].strip().lower() == clean_k]
        if not matches:
            return ToolResult(
                ok=False,
                tool="MEMORY_DELETE",
                summary=f"No stored memory found for key '{key}'.",
                error="Not found.",
            )
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="MEMORY_DELETE",
                summary=f"Confirmation required to delete {len(matches)} memory item(s) matching '{key}'.",
                requires_confirmation=True,
                confirmation_prompt=f"Delete saved memory '{matches[0]['key']}' ([{matches[0]['category']}])?",
                data={"matches": matches},
            )
        deleted = sum(1 for m in matches if store.delete_memory(m["id"]))
        return ToolResult(
            ok=True,
            tool="MEMORY_DELETE",
            summary=f"Deleted {deleted} memory entry(ies) for '{key}'.",
            data={"deleted": deleted},
        )

    registry.register(
        ToolSpec(
            name="SELF_GET_CONFIG",
            category="self_config",
            description="Inspect PARADOX's own current settings, active AI models, voice settings, email integration status, and memory summary (secrets masked)",
            parameters={},
            handler=self_get_config,
        )
    )
    registry.register(
        ToolSpec(
            name="SELF_CONFIGURE_EMAIL",
            category="self_config",
            description="Configure or update the user's email address, optional App Password, and IMAP/SMTP hosts in PARADOX (~/.paradox/.env + user memory), then verify live IMAP login",
            parameters={
                "email_address": "user's email address (e.g. name@gmail.com)",
                "app_password": "optional 16-char email app password (leave empty if only saving address/hosts)",
                "imap_host": "optional IMAP server host (auto-detected for Gmail/Outlook/Yahoo/Zoho)",
                "smtp_host": "optional SMTP server host (auto-detected for Gmail/Outlook/Yahoo/Zoho)",
                "verify_connection": "true/false whether to test IMAP login immediately when password exists",
            },
            required_params=("email_address",),
            requires_confirmation=True,
            handler=self_configure_email,
        )
    )
    registry.register(
        ToolSpec(
            name="SELF_UPDATE_SETTINGS",
            category="self_config",
            description="Update PARADOX's own AI model selection, response style, temperature, voice settings, speech speed, wake word, or Whisper model cleanly and persistently",
            parameters={
                "primary_provider": "optional 'gemini' or 'nvidia'",
                "primary_model": "optional model id from catalog",
                "fallback_provider": "optional 'gemini' or 'nvidia'",
                "fallback_model": "optional fallback model id",
                "response_verbosity": "optional 'concise', 'adaptive', or 'detailed'",
                "personality": "optional 'friend', 'professional', 'coach', 'creative', 'nerd', or 'concise'",
                "ui_theme": "optional 'dark', 'midnight', 'emerald', 'amber', 'crimson', 'cyberpunk', 'frost', or 'slate'",
                "temperature": "optional float 0.0-1.5",
                "speech_rate": "optional voice speed 0.6-1.8",
                "voice_en": "optional Edge TTS English voice id",
                "voice_tanglish": "optional Edge TTS Tanglish voice id",
                "voice_ta": "optional Edge TTS Tamil voice id",
                "wake_word": "optional wake word phrase",
                "wake_word_enabled": "optional true/false",
                "continuous_listening": "optional true/false",
                "auto_listen_after_speak": "optional true/false",
                "voice_enabled": "optional true/false",
                "whisper_model": "optional 'tiny', 'base', 'small', or 'medium'",
            },
            requires_confirmation=True,
            handler=self_update_settings,
        )
    )
    registry.register(
        ToolSpec(
            name="SELF_UPDATE_ENV",
            category="self_config",
            description="Update an allowlisted configuration key in PARADOX's ~/.paradox/.env (EMAIL_*, GEMINI_API_KEY, NVIDIA_API_KEY, PARADOX_WHISPER_MODEL, PARADOX_DEFAULT_*)",
            parameters={"key": "allowlisted env key name", "value": "new value"},
            required_params=("key", "value"),
            requires_confirmation=True,
            handler=self_update_env,
        )
    )
    registry.register(
        ToolSpec(
            name="MEMORY_SAVE",
            category="memory",
            description="Save or update a non-secret long-term user profile entry, email, preference, project note, or contact in PARADOX memory",
            parameters={
                "category": "'user_info', 'preferences', 'project', 'notes', or 'whatsapp_contacts'",
                "key": "short label (e.g. 'email', 'name', 'editor')",
                "value": "value to store",
            },
            required_params=("key", "value"),
            handler=memory_save,
        )
    )
    registry.register(
        ToolSpec(
            name="MEMORY_DELETE",
            category="memory",
            description="Delete a saved long-term memory item by key (confirmation-gated)",
            parameters={"key": "memory key to delete", "category": "optional category filter"},
            required_params=("key",),
            requires_confirmation=True,
            handler=memory_delete,
        )
    )
