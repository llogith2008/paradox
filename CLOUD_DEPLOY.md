# Running PARADOX 24/7 in the Cloud

This setup runs PARADOX on any cloud server (Oracle Cloud Free Tier, Hetzner, DigitalOcean, Railway, Render, or Fly.io) so it stays online even when your laptop is shut down.

## 1. Required Environment Variables
Create a `.env` file on your cloud server (or set them in your cloud dashboard):

```env
GEMINI_API_KEY=your_gemini_key
NVIDIA_API_KEY=your_nvidia_key
PARADOX_AUTH_TOKEN=choose_a_strong_secret_token
```

> **Security:** Always set `PARADOX_AUTH_TOKEN` when exposing PARADOX outside `localhost` so only you can access it.

## 2. Deploy with Docker Compose (VPS)
```bash
git clone <your-repo-or-copy-folder> paradox
cd paradox
docker compose up -d --build
```
PARADOX will listen on port `8765` and persist memory/settings in the `paradox_data` Docker volume.

## 3. Enable HTTPS (Required for Voice / Microphone)
Browsers block microphone access (`getUserMedia`) on non-HTTPS public URLs. Put **Caddy** or a **Cloudflare Tunnel** in front of port `8765`:

Example `Caddyfile`:
```text
paradox.yourdomain.com {
    reverse_proxy localhost:8765
}
```
Caddy automatically provisions a free Let's Encrypt HTTPS certificate.

## 4. Deploy on PaaS (Railway / Render / Fly.io)
1. Push this directory (containing `Dockerfile`).
2. Set `GEMINI_API_KEY`, `NVIDIA_API_KEY`, and `PARADOX_AUTH_TOKEN` in the platform's Environment Variables.
3. The platform automatically binds `$PORT` and gives you an `https://...` URL.
