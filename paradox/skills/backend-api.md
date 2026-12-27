---
name: backend-api
description: Clean FastAPI/REST/WebSocket/SSE architecture, SQLite WAL, parameterized SQL, and error resilience.
---
# Backend & API Engineering Skill
1. Separate HTTP routes (validation), services (business logic), and store/repositories (SQL).
2. Always use parameterized SQL (`?` / `$1`)—never interpolate user strings into SQL queries.
3. Use `httpx.AsyncClient` with explicit connect/read timeouts and SSE streaming (`text/event-stream`) for low-latency LLM responses.
4. Enable `PRAGMA journal_mode=WAL` on SQLite databases accessed concurrently.
