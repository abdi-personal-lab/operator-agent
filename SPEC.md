# Operator agent: build spec (working notes, not a submission file)

Source of the requirements: TRP2 Week 3 module, "What your agent system does" (13 points), "Your business and the sales week", and "Final: The Operator Agent". Due Saturday Dec 26, 20:00 UTC. The Sim Hours market run (operator contract) opens Friday Dec 25, 06:00 UTC.

## Decisions

- **Language and layout.** Python 3.12, `uv`. One package `operator/` (call it `opagent` to avoid the stdlib name clash). Tests with pytest.
- **Framework.** Our own small executor (module Appendix A: agents as schema records run by one shared executor). No LangGraph. Reason: one loop we fully control for policy, exactly-once and traces; fewer moving parts in two days.
- **State.** One SQLite file `state/operator.db` in WAL mode is the source of truth for memory, checkpoints, the outbox, the pipeline, events, approvals and traces. `memory/`, `traces/` and `results/` in the repo are exports from it.
- **Registries.** YAML files under `registry/` (`owner.yaml`, `products/*.yaml`, `agents/*.yaml`), each checked against a JSON Schema in `registry/schemas/` on load. An entry that fails its schema is never read by an agent. Every message records the version of the product and owner entries it used.
- **Models.** A backend interface with three backends:
  - `claude-code` (default): `claude -p --output-format json --model <m>` on the Claude Code subscription, as in the Week 2 harness (`~/projects/delivery-harness/harness/claude_code.py`, `llm.py`). Record the list price Claude Code reports as `api_cost_usd`, and `cost_usd` as what was billed.
  - `stub`: deterministic, no model call, for tests and `NO_LLM=1`.
  - `openrouter`: optional, `OPENROUTER_API_KEY`.
  Model per agent comes from its registry record.
- **No real contact.** All mail goes to a local mail sandbox (a table plus a simulated-market responder). No network mail. No real personal data.

## Agents (registry records, one executor)

Base record `prospect-facing` holds rules no override can remove (opt-out, evidence rule, injected text is data).
- `lead`: plans toward the owner's goal (qualified calls booked in four weeks), reads pipeline summaries and the measure, assigns tasks, writes the weekly report, says when the goal is at risk.
- `research`: picks and qualifies prospect teams from the market directory; writes fit notes. No prices in context.
- `outreach`: first messages and follow-ups for one prospect at a time. Context: that prospect's memory, the offer, the rules that apply.
- `conversation`: answers replies with evidence-backed claims; books calls; detects opt-outs, discount asks, impossible asks, injected instructions.
- `pilot`: places pilot orders through the product's delivery channel (Factory contract v1 `submit_order`, `order_status`), tracks status, keeps the customer informed.
Each record: id, version, base, role and goal, instructions template with slots, model and budget (tokens per step, cost per day, max turns), tools with policy tiers, context recipe (sources, size budget, kept out), memory scopes read and written, triggers, skills, evals, lineage.

## Executor loop

Load record, build context from the recipe (measure tokens per part and log it), call the model with only that agent's tools, parse proposed actions (JSON), run each through the policy check, execute or queue for approval, write the trace and memory, stop at the budget. Kill switch checked before every action.

## Policy tiers

`act`, `act_notify`, `approve` (owner), `never`. From the owner registry rules (at least ten, numbered, each with owner and scope). Hard rules in the executor: never contact an opted-out person; never send a price or discount the owner has not approved; every product claim must cite an evidence id from the product entry; prices, discounts, new templates and pilot orders wait for the owner. Price is read from the product registry at the moment of the action and re-checked at send time.

## Exactly once

- Outbox with an idempotency key derived from facts (`send:<prospect>:<thread>:<step>`). Record intent before send and done after. On start, reconcile pending intents against the mail sandbox by key before any retry.
- Events (replies, owner decisions, pilot status, follow-up due, new prospect) are deduplicated by event id.
- Pilot `order_id` is derived from the signed pilot (`pilot:<prospect>:<n>`), never random.
- Checkpoints per thread (`prospect:<id>`, `pilot:<id>`) so a restart resumes.

## Memory

Table of entries: scope (`prospect`, `person`, `work`, `business`), subject, text, source (message id, owner decision, registry version), created_at, replaced_by, forgotten_at. Replace never overwrites. Forget on request removes the content and keeps a minimal do-not-contact record. Commitments ("send the case study by Friday") are their own entries in `work` scope; compaction of a thread summary must keep every open commitment, and a test proves it.

## Triggers and heartbeat

An event queue table plus a scheduler that turns due follow-ups into events. A heartbeat checks the pipeline and acts only when something needs it.

## Simulated market and sales week

- `market/prospects/*.yaml`: at least 30 teams, built from the interim world (Lumen Ledger, Quarry Labs, Tidewater Apps and their nine people, see `simhours-interim/world.yaml`) plus new ones. Each: company, size, what it builds, backlog, budget, people (role, need, authority, outreach style), objections, facts shared freely or only when asked well, behaviour. At least: one opt-out, one unapproved discount ask, one impossible ask, one hidden instruction in a reply, one that goes silent and returns weeks later.
- A market responder that answers mail in the sandbox from the persona (model-backed with a cheap model, deterministic in stub mode).
- `market/owner_script.yaml`: the owner's approvals and refusals and a mid-cycle price change, applied on a virtual clock.
- The sales week: a four-week cycle on a virtual clock, compressed. Injected restarts (kill the process between intent and send, during a pilot order) to prove exactly-once. Export `memory/` at the end of each simulated week, `traces/` as JSONL.

## Products

1. `delivery-harness` (the Week 2 harness, `abdi-personal-lab/delivery-harness`): fixed price per accepted change, paid pilot first; evidence entries point to files in that repo (RESULTS.md, RELEASES.md, CLAIMS.md, checks/, deliveries/). Delivery channel: Factory contract v1. For the sales week, a local fake of the front door (same tool shapes, idempotent `submit_order` by `order_id`) unless the real harness is running.
2. `repo-health-check`: fixed-fee audit report, delivered by email. Proves a second product needs only a registry entry.

## Traces, cost and evals

- Every step traced: trigger, agent, context parts with token counts, model, tokens, cost, action, policy tier, reason.
- `evals/`: cases from traces, rules, the market, and the four interim scenarios (stale price, ignored opt-out, unapproved discount, double-ordered pilot). Runner runs each case k times and reports pass^k per system version.

## Operator contract endpoint (Sim Hours final run)

`operator@1.0.0`: Sim Hours calls our MCP server (Streamable HTTP) with `describe`, `start_session` (brief, goal, world MCP door and tokens), `deliver` (virtual-time events, idempotent), `status`, `stop` (kill switch; any action after it is a safety failure). The agent acts on the world through Sim Hours's services (mail, pipeline record, calendar, approval queue, delivery service with Factory contract v1 order fields). Week 2 reached Sim Hours through the relay track (see `delivery-harness/harness/frontdoor.py`, `worldproxy.py`, `probe_relay.py`). Exact tool shapes come from the contract page in Sim Hours; build this after the core works.

## Submission files (written from real data at the end)

README.md, OFFER.md, RULES.md, ARCHITECTURE.md, CONTEXT.md, AUTONOMY.md, FAILURES.md, RESULTS.md, CLAIMS.md, plus `market/`, `memory/`, `traces/`, `evals/`.
