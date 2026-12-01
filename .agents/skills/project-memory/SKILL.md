---
name: project-memory
description: "Trivae: read current development state when switching agents, and record substantive implementation or evaluation progress with verifiable results."
---

# Trivae project memory

When resuming after a context switch:
- Read `docs/PROJECT_STATUS.md` and the top (newest) entries of `docs/DEVLOG.md` as needed.
- Verify current behavior against source and tests. Treat `docs/archive/` and `research/` as historical reference only, never as current contracts or active backlogs.

After meaningful implementation, debugging, or evaluation:
- Prepend a brief dated entry at the **top** of `docs/DEVLOG.md`: relevant files, real change, actual tests/checks and results, notable decisions and next steps.
- Update `docs/PROJECT_STATUS.md` only when its summary changes. Keep operating details in the relevant current guide under `docs/guides/`, `docs/architecture/`, or `docs/evaluation/`.
- Never invent validation, results, or decisions. Do not create log entries for casual Q&A or trivial edits.
- Do **not** automatically create or update files under `interview-docs/` unless the user explicitly asks.
