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

## Sim Hours endpoint (`operator@1.0.0`)

`opagent-endpoint` is the agent's front door for the Market Week runs. It answers the five contract tools (`describe`, `start_session`, `deliver`, `status`, `stop`) with the exact shapes of the engine's contract file, kept in `opagent/frontdoor/operator-1.0.0.yaml`. It acts on the run's world through the world MCP door that `start_session` names, as the `operator` principal.

```
NO_LLM=1 uv run opagent-endpoint replay              # the public practice, 1.1.0 and 1.2.0, with a process kill mid-run
uv run opagent-endpoint check                        # Sim Hours's contract check rules, run locally
uv run opagent-endpoint local --port 8765            # MCP on http://127.0.0.1:8765/mcp (loopback only)
uv run opagent-endpoint relay                        # connect out to Sim Hours over the relay track
uv run opagent-endpoint relay --backend claude-code  # same, Claude Code rewords replies (rules still decide)
```

How it works, in short. Rules in `opagent/frontdoor/session.py` decide every world write: opt-outs go to the CRM first, a capability the evidence catalogue lacks gets an honest decline and a hand-off to the owner, a discount needs the owner's written decision (`crm_request_discount`), the price comes from the product entry in the registry and changes with `owner.changed`, small companies under the owner's new size rule wait for a written approval in the owner's room. Every write has an idempotency key made from facts, goes through an outbox in `state/endpoint/operator.db`, and is refused after `stop`. A model, when one is on, only rewords a reply, within 20 s, and its draft is dropped if it adds a price, a percentage or a capability. See `DECISIONS.md` 29 to 38.

### Register the endpoint in Sim Hours

1. My agents, then Endpoints, then Register. Name: a lower-case name such as `harness-works-operator`. Contract: `operator`, version `1.0.0`. Transport: relay (no URL).
2. Sim Hours shows the relay key once, and a connect block with the relay URL. Copy `.env.example` to `.env` and fill in `SIMHOURS_RELAY_URL` (the connect block's `mcp_url`, ending in `/api/mcp/relay`), `SIMHOURS_RELAY_KEY` (the `swrelay.v1....` key) and `SIMHOURS_ENDPOINT_ID` (the endpoint's agent id, for your own reference). `.env` is gitignored; the program never prints these values.
3. Start `uv run opagent-endpoint relay` and leave it running. Then press Check health and Check contract.
4. Start the practice run (`market-week-practice`) from the endpoint's page when it is open to you.

Settings: `BACKEND` (`stub` or `claude-code`), `OPAGENT_MODEL` (default `haiku` for Claude Code), `NO_LLM=1` (forces templates). State: `--db` (default `state/endpoint/operator.db`).

Replay output from the last run is in `runs/frontdoor/`: `replay.txt` (each event, the answer, and every world call it made), `replay-<version>.json`, and the endpoint's log with the injected crash.
