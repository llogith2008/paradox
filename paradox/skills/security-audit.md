---
name: security-audit
description: Security checklist for SSRF, path traversal, XSS, SQL/command injection, and secret hygiene.
---
# Security Audit Skill
1. **SSRF:** Validate URLs and reject private, loopback, and link-local IPs before server-side HTTP requests.
2. **Path Traversal:** Resolve paths with `Path.resolve()` and check `is_relative_to(allowed_root)`.
3. **XSS / Injection:** Escape dynamic strings with `html.escape()` / `xml_escape()`; avoid `shell=True` with untrusted input.
4. **Secrets:** Never store API keys (`gsk_`, `AIza`, `hf_`, `sk-`) in memory stores, git, or plain logs.
