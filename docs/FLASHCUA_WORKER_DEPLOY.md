# Deploying an Optional FlashCUA GPU Worker for PARADOX

PARADOX runs completely without a GPU using BYOK APIs (`gemini-3.1-flash-lite`, `nvidia/nemotron-3.5-super-vl-120b-a12b`).
When you want **~100–220 ms closed-loop desktop reflexes**, attach a remote FlashCUA worker or grounding specialist via environment variables—no code changes required.

## 1. Option A — `Qwen4-35B-A3B` NVFP4 (1× B200/B300, ~100 ms/turn)
Deploy `Pranjal2041/FlashCUA` (or any OpenAI-compatible vLLM/SGLang server hosting `Qwen4-35B-A3B` or `DeepSeek-V4.1-Flash`):

```bash
# Example: Modal / RunPod / vLLM OpenAI-compatible server
vllm serve Qwen/Qwen4-35B-A3B --quantization fp8 --max-model-len 32768 --port 8000
```

Then configure in `~/.paradox/.env` (never commit secrets):

```bash
FLASHCUA_BASE_URL=https://your-gpu-endpoint.example.com
FLASHCUA_API_KEY=<your-token>
FLASHCUA_MODEL=qwen4-35b-a3b
FLASHCUA_TIMEOUT_SEC=10
FLASHCUA_JPEG_QUALITY=80
```

Verify connectivity:
```bash
curl -sS -X POST http://127.0.0.1:8787/api/flashcua/probe | jq
```

## 2. Option B — Dedicated Grounding Specialist (`UI-TARS-7B` / `ShowUI` / `OmniParser V2`)
Point `HybridGrounder` at a dedicated grounding server so unlabeled icons & high-res CAD/IDE UIs bypass the general VLM:

```bash
GROUNDING_BASE_URL=https://your-grounder.example.com
GROUNDING_API_KEY=<your-token>
GROUNDING_MODEL=ui-tars-7b
```

`HybridGrounder` automatically executes:
**Tier 0 AT-SPI2** (0 tokens) → **Tier 1 local Tesseract OCR** (0 tokens) → **Tier 2 SpecialistGrounder** → **Tier 2b generic VLM fallback**.

## 3. Endpoints
- `GET /api/flashcua/status` — config, health, latency & action counts
- `POST /api/flashcua/probe` — live `/v1/models` health probe
- `POST /api/flashcua/step` — single ROI-cropped, `Δt`-tagged RIL streaming step
