# Safety Probes & Pre-Execution Risk Tiering

Mirrors Skydive's two-tier Activation Probes via `paradox/tools/safety_probe.py`.

## Tiers
- **Block (`critical`)**: Catastrophic/destructive commands (`rm -rf /`, fork bombs, `curl | sh`, `mkfs`, `dd` to `/dev/`, writes to `/etc/`, `/usr/`, `/boot/`). Never bypass.
- **Confirm (`high`)**: Privilege escalation (`sudo`), `git push --force`, `DROP TABLE` / `TRUNCATE`, `shutdown`/`reboot`, `apt purge`, `kill -9 -1`. Always require explicit user approval.
- **Allow (`low`)**: Safe read-only inspection, local tests, web search, and non-destructive UI operations.

## Recovery Hygiene
- Never run recovery on terminal safety/environment errors (`safety_probe:`, `headless environment`, `not configured`).
- Never substitute unrelated historical `WEB_SEARCH` queries when a tool fails.
