"""The executor: one loop that runs every agent from its registry record.

For one event: load the agent record, build its context from the recipe, call the model with only that agent's
tools, parse the proposed actions, put each through the policy check, then act, act and notify, queue for the
owner, defer, or refuse. Refusals go back to the model for another turn, up to the record's max_turns. The kill
switch is checked before every model call and every action. Every turn is written to the trace.

The executor does not know where events come from. The local runner, a test, or a future Sim Hours endpoint
can all call handle(event).
"""
import json
import re
import time

from .backends import StepInput
from .context import tokens
from .tools import ToolError, specs_for

RETRY_BACKOFF_HOURS = (1, 4)   # after failed attempt 1 and 2; attempt 3 is the last


OUTPUT_FORMAT = """Answer with one JSON object and nothing else:
{"actions": [{"tool": "<tool name>", "args": {...}}]}
Use only the tools listed. Use an empty list or the skip tool when nothing should be done."""


def parse_actions(text: str) -> tuple[list, str]:
    t = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if m:
        t = m.group(1)
    start = t.find("{")
    if start < 0:
        return [], "no JSON object in the answer"
    try:
        d, _ = json.JSONDecoder().raw_decode(t[start:])
    except ValueError as e:
        return [], f"bad JSON: {e}"
    acts = d.get("actions") if isinstance(d, dict) else None
    if not isinstance(acts, list):
        return [], "no actions list"
    good = [a for a in acts if isinstance(a, dict) and isinstance(a.get("tool"), str) and isinstance(a.get("args", {}), dict)]
    return good, "" if len(good) == len(acts) else "some actions were malformed and dropped"


class Executor:
    def __init__(self, system):
        self.s = system

    def system_prompt(self, agent: dict) -> str:
        o = self.s.registry.owner()
        instr = agent["instructions"].format(owner_name=o["name"], signature=o["voice"]["signature"])
        return (f"You are the {agent['id']} agent (record {agent['id']}@{agent['version']}). {agent['role']}\n"
                f"Your goal: {agent['goal']}\n\n{instr}\n\nTools (tier in brackets; 'approve' means the owner decides first):\n"
                f"{specs_for(agent)}\n\n{OUTPUT_FORMAT}")

    def handle(self, ev: dict) -> dict:
        s = self.s
        routed = s.task_for(ev)
        if routed is None:
            return {"event": ev["id"], "skipped": True}
        agent_id, task, approved = routed
        agent = s.registry.agent(agent_id)
        if task["kind"] not in agent.get("triggers", []) and task["kind"] != "redraft":
            s.trace_note(agent_id, f"event kind {task['kind']} is not a trigger of {agent_id}; refused")
            return {"event": ev["id"], "refused": "not a trigger"}
        if task.get("direct_action"):  # an approved held action: run it as approved, after the checks again
            return self._run_actions(agent, [task["direct_action"]], task, approved, ev, turn=1, model=None)
        over = s.over_budget(agent)
        if over:
            s.defer_event(ev["id"], over)
            s.trace_note(agent_id, f"budget: {over}; event {ev['id']} deferred to tomorrow", trigger=ev["id"])
            return {"event": ev["id"], "deferred": over}
        refusals: list = []
        out = {"results": []}
        for turn in range(1, agent["budget"]["max_turns"] + 1):
            if s.kill_switch_on():
                s.trace_note(agent_id, "kill switch on: no model call", trigger=ev["id"])
                return {"event": ev["id"], "blocked": True}
            user, data, parts = s.context.build(agent, task, refusals)
            system = self.system_prompt(agent)
            step = StepInput(agent=agent, system=system, user=user, task=task, data=data, turn=turn)
            started = time.monotonic()
            res = s.backend.complete(step)
            actions, perr = parse_actions(res.text)
            failed = bool(res.error) or (not actions and bool(perr))
            model = {"model": res.model, "backend": res.backend, "tokens_in": res.tokens_in or tokens(system + user),
                     "tokens_out": res.tokens_out, "cost_usd": res.cost_usd, "api_cost_usd": res.api_cost_usd,
                     "seconds": round(time.monotonic() - started, 2), "error": res.error or perr, "parts": parts,
                     "system_tokens": tokens(system), "raw": (res.text or "")[:1500] if (res.error or perr) else ""}
            if failed:  # no usable answer: the event is not done, it is tried again later
                s.trace(agent, task, ev["id"], turn, model, [])
                return self._failed(agent, ev, res.error or perr)
            out = self._run_actions(agent, actions, task, approved, ev, turn, model)
            refusals = out["refusals"]
            if out.get("blocked") or not refusals:
                break
        ordered = (s.checkpoint(f"pilot:{task.get('order_id')}") or {}).get("state") == "ordered"
        if task["kind"] == "pilot_approved" and not ordered and not out.get("blocked") and not any(
                r["tool"] in ("submit_order", "ask_owner") and r.get("decision") in ("done", "queued_for_owner") for r in out["results"]):
            s.notify("needs_owner", f"approved pilot {task.get('order_id')} was not ordered: "
                     + "; ".join(str(r.get("args", {}).get("reason", r.get("reason", "")))[:200] for r in out["results"]))
        return out

    def _failed(self, agent: dict, ev: dict, error: str) -> dict:
        """A backend error or an answer with no usable actions. Retry with backoff on the virtual clock; after
        the last attempt, mark the event failed and tell the owner. Effects already done are keyed, so a retry
        cannot repeat them."""
        s = self.s
        attempt = int(ev.get("attempts") or 0) + 1   # drain() counted this attempt
        if attempt <= len(RETRY_BACKOFF_HOURS):
            from .clock import add
            due = add(s.clock.now(), hours=RETRY_BACKOFF_HOURS[attempt - 1])
            s.db.x("update events set state='pending', due_at=?, note=? where id=?", due, f"attempt {attempt} failed: {error[:150]}", ev["id"])
            s.trace_note(agent["id"], f"model attempt {attempt} failed ({error[:200]}); retry at {due}", trigger=ev["id"])
            return {"event": ev["id"], "retry": due}
        s.db.x("update events set state='failed', done_at=?, note=? where id=?", s.clock.now(), f"failed after {attempt} attempts: {error[:150]}", ev["id"])
        s.trace_note(agent["id"], f"event failed after {attempt} attempts ({error[:200]}); owner told", trigger=ev["id"])
        s.notify("needs_owner", f"event {ev['id']} ({ev['kind']} for {ev['subject']}) failed after {attempt} model attempts: {error[:200]}")
        return {"event": ev["id"], "failed": True}

    def _run_actions(self, agent, actions, task, approved, ev, turn, model) -> dict:
        s = self.s
        results, refusals, blocked = [], [], False
        for a in actions[:8]:
            tool, args = a["tool"], a.get("args") or {}
            if s.kill_switch_on():
                results.append({"tool": tool, "decision": "blocked", "rule": "R7", "reason": "kill switch on"})
                blocked = True
                break
            d = s.policy.check(agent, a, task, approved)
            r = {"tool": tool, "args": args, "tier": d.tier, "rule": d.rule, "reason": d.reason}
            try:
                if d.tier == "never":
                    r["decision"] = "refused"
                    refusals.append({"tool": tool, "reason": d.reason, "rule": d.rule})
                elif d.tier == "defer":
                    r["decision"] = "deferred"
                    s.defer_event(ev["id"], d.reason)
                elif d.tier == "approve":
                    if tool in ("request_discount", "request_pilot", "ask_owner"):
                        r["result"] = s.tools.run(agent, tool, args, task, approved)
                    else:
                        r["result"] = s.request_approval("template" if d.rule == "R9" else "action", task.get("person_id") or "owner",
                                                         agent["id"], {"tool": tool, "args": args, "task": task, "rule": d.rule},
                                                         key=f"{ev['id']}:{tool}")
                    r["decision"] = "queued_for_owner"
                else:
                    r["result"] = s.tools.run(agent, tool, args, task, approved)
                    r["decision"] = "done"
                    if d.tier == "act_notify":
                        s.notify("act_notify", f"{agent['id']} {tool}: {json.dumps(args, default=str)[:200]}")
                    if isinstance(r["result"], dict) and r["result"].get("state") == "cancelled":
                        r["decision"] = "cancelled_at_send"
                    if isinstance(r["result"], dict) and r["result"].get("state") == "held":
                        r["decision"] = "held"
                        blocked = True
            except ToolError as e:
                r["decision"] = "error"
                r["reason"] = str(e)
            except (KeyError, ValueError, TypeError) as e:
                r["decision"] = "error"
                r["reason"] = f"{type(e).__name__}: {e}"
            results.append(r)
        s.trace(agent, task, ev["id"], turn, model, results)
        return {"event": ev["id"], "results": results, "refusals": refusals, "blocked": blocked}
