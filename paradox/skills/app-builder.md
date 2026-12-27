---
name: app-builder
description: End-to-end app building workflow: plan steps, scaffold, implement, test, and verify.
---
# App Builder Skill
1. If requirements are ambiguous, call `ASK_QUESTION` with 2–4 clear options before coding.
2. Post a clean ordered checklist with `UPDATE_STEPS` (3–8 steps).
3. Scaffold modular files, write clean functions with docstrings, and keep configuration separated.
4. Run automated tests and a live smoke check after the final edit; mark all steps `done` only after verification passes.
