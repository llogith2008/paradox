---
name: code-review
description: Systematic code quality, bug, security, and test verification workflow.
---
# Code Review Skill
1. Locate target files and read the relevant functions before commenting.
2. Check for correctness bugs, missing error handling, duplicated logic, resource leaks, and security risks (SSRF, path traversal, injection).
3. Run `CODE_DIAGNOSE` or `CODE_TEST` (`pytest`) to observe real failures.
4. Report only directly observed file paths, line ranges, symbols, and test outputs.
