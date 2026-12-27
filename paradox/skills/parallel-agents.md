---
name: parallel-agents
description: Fan-out and synthesize parallel subagent workers for independent research or review angles.
---
# Parallel Agents Skill
1. Use `PARALLEL_WORKFLOW` when a request splits into 2–5 independent pieces (e.g., multiple files, multiple research angles, or coder + reviewer).
2. Give each worker a sharp `role` and explicit `task` specifying what to return.
3. Pass `synthesize_goal` when you want all worker outputs merged into one cohesive answer.
