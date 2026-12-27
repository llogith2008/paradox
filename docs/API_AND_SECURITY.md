# API Integrations, Personal Data & OS-Level Security

This document maps every external API, environment variable, and personal data store in JARVIS, how to keep secrets strictly on your local operating system (`chmod 600`), and how to integrate new APIs or data sources cleanly.

---

## 1. Environment Variables & API Integrations

All secrets are loaded at runtime by `jarvis/config.py` from `~/.jarvis/.env` (recommended, OS-local) or a local `.env` (gitignored).

| Env Variable | Purpose | Where Integrated | Required? |
| :--- | :--- | :--- | :--- |
| `GEMINI_API_KEY` | Primary & vision LLM (Gemini), research visual audit | `jarvis/ai/gemini_provider.py`, `jarvis/research/visual_audit.py` | **Yes** |
| `NVIDIA_API_KEY` | Fallback LLM & vision models (NVIDIA NIM) | `jarvis/ai/nvidia_provider.py` | Optional |
| `GROQ_API_KEY` | Fast Groq inference provider | `jarvis/ai/groq_provider.py` | Optional |
| `HF_TOKEN` | HuggingFace inference / ZeroGPU auth for FLUX & Hunyuan3D-2 | `jarvis/research/visual_gen.py`, `jarvis/blender/assets.py` | Optional |
| `TRIPO_API_KEY` | Dedicated Tripo3D Text-to-3D `.glb` API (PBR textured) | `jarvis/blender/assets.py` | Optional |
| `MESHY_API_KEY` | Dedicated Meshy v2 Text-to-3D `.glb` API | `jarvis/blender/assets.py` | Optional |
| `CARTESIA_API_KEY` | Ultra-low-latency Cartesia TTS | `jarvis/voice/tts.py` | Optional |
| `APEX_MIND_API_KEY`, `APEX_MIND_BASE_URL`, `APEX_MIND_MODEL` | Custom OpenAI-compatible / self-hosted model endpoint | `jarvis/ai/custom_provider.py` | Optional |
| `EMAIL_ADDRESS`, `EMAIL_APP_PASSWORD`, `EMAIL_IMAP_HOST`, `EMAIL_SMTP_HOST` | IMAP/SMTP email reading & sending | `jarvis/tools/email_tools.py`, `jarvis/tools/self_tools.py` | Optional |
| `JARVIS_API_TOKEN` | Bearer token for remote/non-localhost HUD & desktop applets | `jarvis/config.py`, `jarvis/server/app.py`, `jarvis/desktop/*.py` | Optional |
| `JARVIS_DATA_DIR` | Override default `~/.jarvis` data directory | `jarvis/config.py` | Optional |

### Zero-Key Built-in Integrations
- **PolyHaven CC0 3D Library** (`https://api.polyhaven.com/assets?t=models`): 522+ free CC0 3D models (`jarvis/blender/assets.py`).
- **Edge TTS & Local Whisper STT**: Local/free speech pipeline (`jarvis/voice/`).

---

## 2. Personal Data Stores (Strictly Local, Never Committed)

Everything personal stays inside `~/.jarvis/` (`DATA_DIR`), completely outside the Git repository:

| Path | Contents | Protection |
| :--- | :--- | :--- |
| `~/.jarvis/.env` | API keys and email app passwords | `chmod 600` (`-rw-------`), blocked by `file_tools.py`, gitignored |
| `~/.jarvis/memory.db` | SQLite chat history, memories, reminders, routines, macros, audit log | Secret regex validator blocks storing keys/OTPs/tokens |
| `~/.jarvis/whatsapp_profile/` | Persistent Chromium Playwright profile for WhatsApp Web session | Local OS profile only; never committed |
| `~/.jarvis/settings.json` | User model, voice, timeout, and HUD theme preferences | Local OS config |
| `~/.jarvis/skills/` & `~/.jarvis/artifacts/` | User custom skills, Blender `.blend`/`.glb`/`.png` outputs | Local OS workspace |

---

## 3. Keeping API Keys OS-Local (Never in GitHub)

1. Store secrets in `~/.jarvis/.env` with strict owner-only permissions:
   ```bash
   mkdir -p ~/.jarvis
   chmod 700 ~/.jarvis
   touch ~/.jarvis/.env
   chmod 600 ~/.jarvis/.env
   ```
2. If running JARVIS as a `systemd --user` service, `jarvis/config.py` loads `~/.jarvis/.env` automatically on startup without exposing keys in unit files or Git.
3. Before any `git push`, verify no secrets or `.env` files are staged:
   ```bash
   git status
   grep -rnE "AIza[0-9A-Za-z_-]{20,}|nvapi-[0-9A-Za-z_-]{16,}|hf_[0-9A-Za-z]{16,}|gsk_[0-9A-Za-z]{16,}" jarvis/
   ```

---

## 4. How to Integrate a New API or Personal Data Source

1. **Add the key placeholder** to `.env.example` (never put the real key there) and put the real key in `~/.jarvis/.env`.
2. **Read via `os.environ.get("YOUR_API_KEY", "").strip()`** inside an async client module (for example `jarvis/tools/your_tools.py`).
3. **Register `ToolSpec`s** in `jarvis/tools/__init__.py` (`register_all_tools()`), setting `requires_confirmation=True` for any action that sends messages, modifies external state, or spends paid credits.
4. **Never log raw headers or tokens**: Redact `Bearer ...` and key prefixes in any error summaries returned to the LLM.
5. **Add unit tests** under `tests/` mocking external HTTP calls so CI/offline runs stay deterministic.
