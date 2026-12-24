# Operator agent (Harness Works)

A small operator system that sells two products for one owner (Abdi) to small software teams: the Delivery Harness from Week 2 and a Repo Health Check. Five agents (lead, research, outreach, conversation, pilot) are records in a registry, and one executor runs them all. Every prospect-facing action goes through a policy check first. This phase runs against our own simulated market on a virtual clock; no real mail leaves the machine and every person is fictional.

## Start

Requirements: Python 3.12, [uv](https://docs.astral.sh/uv/). For model runs, the Claude Code CLI signed in to a subscription.

```
uv sync
uv run opagent validate          # check every registry entry against its schema
uv run pytest -q                 # tests, no model calls
```

## Run the sales week

```
NO_LLM=1 uv run opagent sales-week --fresh                                  # stub model, about 10 s
uv run opagent sales-week --backend claude-code --fresh --market-writer     # Claude Code, about 40 min
```

`sales-week` runs four simulated weeks (weekdays, ticks at 09:00, 13:00 and 17:00 UTC) under a supervisor. The planned failures in `market/restarts.yaml` kill the process between a send's intent and the send, after a send, and during a pilot order; the supervisor starts it again and the system reconciles before it does anything new. `--market-writer` lets a cheap model write the prospects' replies in their own voice; what each prospect does stays fixed by `market/prospects/`.

State goes to `state/<backend>/` (`operator.db` is the operator's one SQLite file; `world.db` is the simulated world). Exports go to `runs/<backend>/`: `traces/week-N.jsonl`, `memory/week-N/`, `mail.jsonl`, `events.jsonl`, `approvals.jsonl` and `results.json`.

Other commands: `uv run opagent status --state-dir state/stub` and `uv run opagent kill on|off --state-dir ...`.

Settings: `BACKEND` (`stub`, `claude-code` or `openrouter`), `NO_LLM=1` (forces the stub and refuses any model call), `OPENROUTER_API_KEY` only for `openrouter`.

## Layout

- `registry/`: `owner.yaml` (goal, limits, 15 numbered rules, voice), `products/*.yaml`, `agents/*.yaml`, and the JSON Schemas each is checked against on load.
- `opagent/`: the executor (`executor.py`), policy (`policy.py`), outbox (`outbox.py`), memory (`memory.py`), context assembly (`context.py`), registry (`registry.py`), tools, backends, and the system that wires them (`system.py`).
- `opagent/sim/`: the simulated world: mail sandbox, market responder, the simulated owner, and a local fake of the harness front door (Factory contract v1 `submit_order` and `order_status`).
- `market/`: 30 prospect teams (`build_prospects.py` makes them; the first three come from `simhours-interim/world.yaml`), the owner script, and the restart plan.
- `tests/`: safety rules, exactly-once, registry, and the four interim scenarios as cases.

See `SPEC.md` for the design and `DECISIONS.md` for where the build differs from it.
