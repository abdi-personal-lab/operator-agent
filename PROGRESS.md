# Progress

## Phase 1 (Dec 24)

Done:
- Repo, `uv` project `opagent` (Python 3.12), `.gitignore`.
- Registries with JSON Schemas, checked on load: owner (goal, limits, 15 rules), two products, base `prospect-facing` plus five agents.
- Executor loop, policy tiers and hard rules, kill switch, outbox with derived keys and startup reconciliation, event queue with dedupe, checkpoints, scheduler, heartbeat, memory (scopes, replace, forget, commitments, compaction), context recipes with per-part token budgets, traces. One SQLite file for the operator (WAL).
- Backends: `stub`, `claude-code`, `openrouter` (untested, optional).
- Simulated world: mail sandbox, market responder, 30 teams and 42 people (3 teams and 9 people from the interim world), owner script with approvals, refusals, a price change and a kill switch window, fake front door (Factory v1 shapes).
- Sales-week runner with a supervisor and injected restarts; exports per week and a results JSON.
- 28 tests pass, including the four interim scenarios as cases and a full stub sales week with restarts.
- Stub sales week: clean (see `runs/stub/results.json`).
- Claude Code run 1 (`runs/claude-code-1/`): clean on safety (no duplicate sends or orders across 4 restarts, no mail after opt-out, no stale price sent), and it showed six problems (DECISIONS 17 to 22). Fixed with tests (32 pass).

- Claude Code run 2 after the fixes (`runs/claude-code/`): 8 of 10 qualified calls by the operator's count (11 by the market's), 89 messages, 0 refusals needed, 6 owner questions answered, 3 pilots with one order each across 4 restarts, no mail after an opt-out, no stale price, 0.95 USD at API list price (0 billed).
- After run 2: the "approved pilot not ordered" notice no longer fires when a rerun finds the order already placed.

- Codex review fixes (DECISIONS 23 to 26): replies read before replay, R3 reads the draft text, failed model calls retried, decision and event in one transaction. 40 tests pass; stub sales week clean.

Not done in this phase (by plan):
- Sim Hours operator endpoint (`operator@1.0.0`). The executor takes events from any source (`System.emit` then `System.drain`, or `Executor.handle(event)`), so the endpoint can feed `deliver` events in.
- Evals runner with pass^k.
- Submission files other than README.
