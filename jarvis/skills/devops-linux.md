---
name: devops-linux
description: Managing Linux systemd services, Python virtualenvs, logs, and automated health checks.
---
# Linux & DevOps Skill
1. Run Python tools inside the project `.venv/bin/python` rather than global system Python.
2. Manage persistent services via `systemd --user` (`restart`, `is-active`, `journalctl --user -u <svc>`).
3. Chain dependent shell steps with `&&`, use background tasks for long commands, and verify service health endpoints after restarts.
