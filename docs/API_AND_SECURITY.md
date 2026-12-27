# API Integrations, Personal Data & OS-Level Security

This document maps every external API, environment variable, and personal data store in PARADOX, how to keep secrets strictly on your local operating system (`chmod 600`), and how to integrate new APIs or data sources cleanly.

---

## 1. Environment Variables & API Integrations

All secrets are loaded at runtime by `paradox/config.py` from `~/.paradox/.env` (recommended, OS-local) or a local `.env` (gitignored).

| Env Variable | Purpose | Where Integrated | Required? |
| :--- | :--- | :--- | :--- |
| `GEMINI_API_KEY` | Primary & vision LLM (Gemini), research visual audit | `paradox/ai/gemini_provider.py`, `paradox/research/visual_audit.py` | **Yes** |
| `NVIDIA_API_KEY` | Fallback LLM & vision models (NVIDIA NIM) | `paradox/ai/nvidia_provider.py` | Optional |
| `GROQ_API_KEY` | Fast Groq inference provider | `paradox/ai/groq_provider.py` | Optional |
| `HF_TOKEN` | HuggingFace inference / ZeroGPU auth for FLUX & Hunyuan3D-2 | `paradox/research/visual_gen.py`, `paradox/blender/assets.py` | Optional |
| `TRIPO_API_KEY` | Dedicated Tripo3D Text-to-3D `.glb` API (PBR textured) | `paradox/blender/assets.py` | Optional |
| `MESHY_API_KEY` | Dedicated Meshy v2 Text-to-3D `.glb` API | `paradox/blender/assets.py` | Optional |
| `CARTESIA_API_KEY` | Ultra-low-latency Cartesia TTS | `paradox/voice/tts.py` | Optional |
| `APEX_MIND_API_KEY`, `APEX_MIND_BASE_URL`, `APEX_MIND_MODEL` | Custom OpenAI-compatible / self-hosted model endpoint | `paradox/ai/custom_provider.py` | Optional |
| `EMAIL_ADDRESS`, `EMAIL_APP_PASSWORD`, `EMAIL_IMAP_HOST`, `EMAIL_SMTP_HOST` | IMAP/SMTP email reading & sending | `paradox/tools/email_tools.py`, `paradox/tools/self_tools.py` | Optional |
| `PARADOX_API_TOKEN` | Bearer token for remote/non-localhost HUD & desktop applets | `paradox/config.py`, `paradox/server/app.py`, `paradox/desktop/*.py` | Optional |
| `PARADOX_DATA_DIR` | Override default `~/.paradox` data directory | `paradox/config.py` | Optional |

### Zero-Key Built-in Integrations
- **PolyHaven CC0 3D Library** (`https://api.polyhaven.com/assets?t=models`): 522+ free CC0 3D models (`paradox/blender/assets.py`).
- **Edge TTS & Local Whisper STT**: Local/free speech pipeline (`paradox/voice/`).

---

## 2. Personal Data Stores (Strictly Local, Never Committed)

Everything personal stays inside `~/.paradox/` (`DATA_DIR`), completely outside the Git repository:

| Path | Contents | Protection |
| :--- | :--- | :--- |
| `~/.paradox/.env` | API keys and email app passwords | `chmod 600` (`-rw-------`), blocked by `file_tools.py`, gitignored |
| `~/.paradox/memory.db` | SQLite chat history, memories, reminders, routines, macros, audit log | Secret regex validator blocks storing keys/OTPs/tokens |
| `~/.paradox/whatsapp_profile/` | Persistent Chromium Playwright profile for WhatsApp Web session | Local OS profile only; never committed |
| `~/.paradox/settings.json` | User model, voice, timeout, and HUD theme preferences | Local OS config |
| `~/.paradox/skills/` & `~/.paradox/artifacts/` | User custom skills, Blender `.blend`/`.glb`/`.png` outputs | Local OS workspace |

---

## 3. Keeping API Keys OS-Local (Never in GitHub)

1. Store secrets in `~/.paradox/.env` with strict owner-only permissions:
   ```bash
   mkdir -p ~/.paradox
   chmod 700 ~/.paradox
   touch ~/.paradox/.env
   chmod 600 ~/.paradox/.env
   ```
2. If running PARADOX as a `systemd --user` service, `paradox/config.py` loads `~/.paradox/.env` automatically on startup without exposing keys in unit files or Git.
3. Before any `git push`, verify no secrets or `.env` files are staged:
   ```bash
   git status
   grep -rnE "AIza[0-9A-Za-z_-]{20,}|nvapi-[0-9A-Za-z_-]{16,}|hf_[0-9A-Za-z]{16,}|gsk_[0-9A-Za-z]{16,}" paradox/
   ```

---

## 4. How to Integrate a New API or Personal Data Source

1. **Add the key placeholder** to `.env.example` (never put the real key there) and put the real key in `~/.paradox/.env`.
2. **Read via `os.environ.get("YOUR_API_KEY", "").strip()`** inside an async client module (for example `paradox/tools/your_tools.py`).
3. **Register `ToolSpec`s** in `paradox/tools/__init__.py` (`register_all_tools()`), setting `requires_confirmation=True` for any action that sends messages, modifies external state, or spends paid credits.
4. **Never log raw headers or tokens**: Redact `Bearer ...` and key prefixes in any error summaries returned to the LLM.
5. **Add unit tests** under `tests/` mocking external HTTP calls so CI/offline runs stay deterministic.
