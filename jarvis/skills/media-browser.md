---
name: media-browser
description: Browser automation, YouTube search/watch, ffmpeg media processing, and validated image pipelines.
---
# Media & Browser Skill
1. For YouTube: use `YOUTUBE_SEARCH` (upload-date sorted for recency) + `YOUTUBE_WATCH` (works even without captions).
2. For JS-rendered websites: use `BROWSE_PAGE` or `BROWSER_INTERACT`; never bypass auth or CAPTCHAs.
3. Validate downloaded images with Pillow and deduplicate by SHA-256 hash; use `ffmpeg` for audio/video preprocessing.
