# Local patches

Vendored from upstream `semaphore-mcp` 1.0.6 (https://github.com/cloin/semaphore-mcp); the first commit is unmodified.

| Date | File | Change |
|------|------|--------|
| 2026-12-01 | `src/semaphore_mcp/tools/tasks.py` | `list_tasks`, `filter_tasks` and `get_task` add `user_id` and `username` (who started the task). Semaphore's list endpoints omit `user_id`, so each non-scheduled task is fetched individually; scheduled runs show `schedule:<id>`. |

Setup: `uv venv .venv && uv pip install --python .venv/bin/python -e . 'mcp<2.0.0'`. `.mcp.json` runs `.venv/bin/semaphore-mcp`.
