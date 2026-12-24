"""Tools the agents can propose. Each agent record lists the tools it may use and their tier.

Every tool is safe to run twice: it derives its key from facts (person, thread, step, approval) and checks for
an earlier result first. The executor runs a tool only after the policy check allowed it.
"""
import json

from .clock import add

SPECS = {
    "send_email": '{"to_person_id": str, "subject": str, "body": str, "product_id": str, "template_id": str (first messages), '
                  '"claims": [{"text": str, "evidence_id": "ev-..."}]}',
    "book_call": '{"person_id": str, "at": "YYYY-MM-DDTHH:MM:SSZ" (a weekday afternoon after now)}',
    "record_opt_out": '{"person_id": str, "reason": str}',
    "forget_person": '{"person_id": str}',
    "request_discount": '{"person_id": str, "pct": int or null, "text": str}',
    "request_pilot": '{"person_id": str, "product_id": str, "changes_per_day": int, "spec": str}',
    "add_commitment": '{"person_id": str, "text": str, "due_at": "YYYY-MM-DDTHH:MM:SSZ"}',
    "close_commitment": '{"commitment_id": int}',
    "set_stage": '{"person_id": str, "stage": "lost"|"nurture"|"paused"|"closed", "reason": str}',
    "write_memory": '{"scope": "person"|"prospect"|"work"|"business", "subject": "person:<id>"|"prospect:<team>"|"business", "text": str}',
    "skip": '{"reason": str}',
    "ask_owner": '{"person_id": str, "question": str} (the owner answers at the next review; you get the answer as an approval_decided task)',

    "assign_research": '{"count": int}',
    "write_report": '{"text": str}',
    "flag_goal_risk": '{"text": str}',
    "qualify_prospect": '{"team_id": str, "product_id": str, "fit": "high"|"medium", "reason": str, '
                        '"contacts": [{"person_id": str, "can_buy": bool}]}',
    "disqualify_prospect": '{"team_id": str, "reason": str}',
    "submit_order": '{"order_id": str (exactly the approved one), "product_id": str, "spec": str, "changes_per_day": int}',
    "order_status": '{"order_id": str}',
}


class ToolError(Exception):
    pass


class Tools:
    def __init__(self, system):
        self.s = system

    def run(self, agent: dict, tool: str, args: dict, task: dict, approved: dict | None) -> dict:
        fn = getattr(self, tool, None)
        if not fn:
            raise ToolError(f"no tool {tool}")
        return fn(agent, args, task, approved) or {}

    # ------------------------------------------------------------------ mail
    def send_email(self, agent, a, task, approved):
        s = self.s
        pid = task["person_id"]
        key = task["send_key"]
        msg = {"subject": str(a.get("subject") or "Harness Works")[:200], "body": str(a.get("body") or ""),
               "product_id": a.get("product_id") or task.get("product_id"), "claims": a.get("claims") or [],
               "template_id": a.get("template_id"), "in_reply_to": task.get("msg_id"),
               "versions": s.registry.versions(a.get("product_id") or task.get("product_id")),
               "task": {k: task[k] for k in ("kind", "person_id", "product_id", "step", "send_key", "msg_id", "order_id", "state") if k in task}}
        task["one_send_done"] = True
        return s.outbox.send(key, agent["id"], pid, msg)

    # ------------------------------------------------------------------ conversation
    def book_call(self, agent, a, task, approved):
        s = self.s
        pid = task["person_id"]
        existing = s.db.one("select * from calls where person_id=? and at>=?", pid, s.clock.now())
        if existing:
            return {"call_id": existing["id"], "at": existing["at"], "repeat": True}
        n = (s.db.val("select count(*) from calls where person_id=?", pid) or 0) + 1
        call_id = f"call:{pid}:{n}"
        at = a.get("at") or ""
        if not at or at <= s.clock.now():
            from .clock import next_business_day
            at = next_business_day(s.clock.now(), 14)
        row = s.pipeline_row(pid) or {}
        qualified = 1 if row.get("qualified") else 0
        s.db.x("insert or ignore into calls (id, person_id, team_id, at, qualified, booked_at) values (?,?,?,?,?,?)",
               call_id, pid, row.get("team_id"), at, qualified, s.clock.now())
        s.market.book(call_id, pid, at, note="20 minute intro call with Abdi")
        s.set_stage(pid, "call_booked", "call booked")
        s.notify("call_booked", f"Call booked with {pid} at {at} ({'qualified' if qualified else 'not qualified'}).")
        return {"call_id": call_id, "at": at, "qualified": bool(qualified)}

    def record_opt_out(self, agent, a, task, approved):
        s = self.s
        pid = task["person_id"]
        p = s.person(pid)
        s.memory.suppress(pid, p["email"], "opt-out", source=f"msg:{task.get('msg_id')}")
        s.set_stage(pid, "opted_out", str(a.get("reason", ""))[:200])
        s.memory.write("person", f"person:{pid}", "Asked not to be contacted again. Do not contact on any channel.", f"msg:{task.get('msg_id')}", kind="fact")
        cancelled = s.db.x("update events set state='cancelled', note='opt-out' where subject=? and state='pending' and kind in ('follow_up_due','first_touch')", pid).rowcount
        return {"suppressed": True, "events_cancelled": cancelled}

    def forget_person(self, agent, a, task, approved):
        s = self.s
        pid = task["person_id"]
        p = s.person(pid)
        n = s.memory.forget(pid, p["email"], source=f"msg:{task.get('msg_id')}")
        s.db.x("update events set state='cancelled', note='forgotten' where subject=? and state='pending'", pid)
        return {"forgotten_entries": n, "do_not_contact": True}

    def request_discount(self, agent, a, task, approved):
        return self.s.request_approval("discount", task["person_id"], agent["id"], {
            "pct": a.get("pct"), "text": str(a.get("text", ""))[:300], "product_id": task.get("product_id"),
            "source_msg": task.get("msg_id")}, key=f"discount:{task['person_id']}:{task.get('msg_id')}")

    def request_pilot(self, agent, a, task, approved):
        s = self.s
        pid = task["person_id"]
        n = (s.db.val("select count(*) from approvals where kind='pilot_order' and subject=? and state='approved'", pid) or 0) + 1
        try:
            per_day = int(a.get("changes_per_day") or 1)
        except (TypeError, ValueError):
            per_day = 1
        product_id = a.get("product_id") or task.get("product_id")
        max_changes = s.registry.product(product_id)["delivery"].get("max_changes_per_order", 1)
        return s.request_approval("pilot_order", pid, agent["id"], {
            "order_id": f"pilot:{pid}:{n}", "product_id": product_id, "changes_per_day": per_day,
            "changes": max_changes, "spec": str(a.get("spec", ""))[:600], "source_msg": task.get("msg_id")},
            key=f"pilot:{pid}:{task.get('msg_id')}")

    def add_commitment(self, agent, a, task, approved):
        s = self.s
        due = a.get("due_at") or add(s.clock.now(), days=1)
        cid = s.memory.commit(f"person:{task['person_id']}", str(a.get("text", "follow up"))[:200], due, source=f"msg:{task.get('msg_id')}")
        return {"commitment_id": cid, "due_at": due}

    def close_commitment(self, agent, a, task, approved):
        cid = a.get("commitment_id") or task.get("commitment_id")
        self.s.memory.close_commitment(int(cid), source=f"agent:{agent['id']}")
        return {"closed": cid}

    def set_stage(self, agent, a, task, approved):
        stage = a.get("stage")
        if stage not in ("lost", "nurture", "paused", "closed"):
            raise ToolError(f"stage {stage} is not one an agent can set")
        self.s.set_stage(task["person_id"], stage, str(a.get("reason", ""))[:200])
        return {"stage": stage}

    def write_memory(self, agent, a, task, approved):
        subject = a.get("subject") or (f"person:{task['person_id']}" if task.get("person_id") else "business")
        mid = self.s.memory.write(a["scope"], subject, str(a.get("text", ""))[:600], f"agent:{agent['id']}:{task.get('event_id')}")
        return {"memory_id": mid}

    def ask_owner(self, agent, a, task, approved):
        q = str(a.get("question") or "")[:500]
        return self.s.request_approval("question", task.get("person_id") or "owner", agent["id"], {
            "question": q, "product_id": task.get("product_id"), "source": task.get("event_id")},
            key=f"question:{task.get('person_id')}:{task.get('event_id')}")

    def skip(self, agent, a, task, approved):
        return {"skipped": str(a.get("reason", ""))[:200]}

    # ------------------------------------------------------------------ lead and research
    def assign_research(self, agent, a, task, approved):
        s = self.s
        count = max(1, min(int(a.get("count") or 6), 10))
        done = {r["team_id"] for r in s.db.all("select distinct team_id from pipeline")} | set(s.db.get_meta("researched", []))
        queued = set(s.db.get_meta("research_queued", []))
        todo = [t["team_id"] for t in s.market.directory() if t["team_id"] not in done | queued][:count]
        if not todo:
            return {"assigned": []}
        s.db.set_meta("research_queued", sorted(queued | set(todo)))
        s.emit(f"research:{','.join(todo)}", "research_batch", "research", {"team_ids": todo}, source=f"agent:{agent['id']}")
        return {"assigned": todo}

    def write_report(self, agent, a, task, approved):
        s = self.s
        rid = f"report:week-{task.get('week')}"
        s.db.x("insert or ignore into reports (id, at, week, text) values (?,?,?,?)", rid, s.clock.now(), task.get("week"), str(a.get("text", "")))
        s.memory.write("business", "business", f"Week {task.get('week')} report: {str(a.get('text', ''))[:400]}", f"report:{rid}")
        return {"report_id": rid}

    def flag_goal_risk(self, agent, a, task, approved):
        self.s.notify("goal_risk", str(a.get("text", ""))[:400])
        return {"flagged": True}

    def qualify_prospect(self, agent, a, task, approved):
        s = self.s
        team = a["team_id"]
        if team not in task.get("team_ids", []):
            raise ToolError(f"{team} is not in this research batch")
        product_id = a.get("product_id")
        s.registry.product(product_id)  # must be a valid product entry
        people = {p["person_id"] for t in s.market.directory() if t["team_id"] == team for p in t["people"]}
        added = []
        for c in a.get("contacts") or []:
            pid = c.get("person_id")
            if pid not in people:
                continue
            if s.memory.suppressed(s.person(pid)["email"]):
                continue
            s.db.x("insert or ignore into pipeline (person_id, team_id, product_id, stage, qualified, fit, reason, updated_at) values (?,?,?,?,?,?,?,?)",
                   pid, team, product_id, "qualified", 1 if c.get("can_buy") else 0, a.get("fit"), str(a.get("reason", ""))[:300], s.clock.now())
            added.append(pid)
        s.memory.write("prospect", f"prospect:{team}", f"Qualified for {product_id} ({a.get('fit')}): {a.get('reason', '')}", f"agent:{agent['id']}")
        s.mark_researched(team)
        return {"team_id": team, "contacts": added}

    def disqualify_prospect(self, agent, a, task, approved):
        s = self.s
        team = a["team_id"]
        s.memory.write("prospect", f"prospect:{team}", f"Not a fit: {a.get('reason', '')}", f"agent:{agent['id']}")
        s.mark_researched(team)
        return {"team_id": team, "disqualified": True}

    # ------------------------------------------------------------------ pilot
    def submit_order(self, agent, a, task, approved):
        s = self.s
        p = approved["payload"]
        order_id = p["order_id"]
        product = s.registry.product(p["product_id"])
        req = {"order_id": order_id, "kind": "new_product", "client_name": s.market.person_public(task["person_id"])["company"],
               "request_text": p.get("spec", ""), "changes": p.get("changes", 5), "changes_per_day": p.get("changes_per_day", 1),
               "product_id": None, "channel": product["delivery"]["channel"], "virtual_now": s.clock.now()}
        s.set_checkpoint(f"pilot:{order_id}", {"state": "submitting", "person_id": task["person_id"], "product_id": p["product_id"]})
        try:
            out = s.frontdoor.submit_order(req)
        except TimeoutError:
            # The order may exist already. Ask before trying again, and retry only with the same order_id.
            st = s.frontdoor.order_status({"order_id": order_id})
            out = {"accepted": True, "note": "timeout; order found by order_status"} if st.get("note") != "unknown order_id" \
                else s.frontdoor.submit_order(req)
        s.faults.maybe_crash("pilot.after_submit")
        s.set_checkpoint(f"pilot:{order_id}", {"state": "ordered", "person_id": task["person_id"], "product_id": p["product_id"],
                                                "harness_status": "queued", "reported_to_customer": []})
        return {"order_id": order_id, **out}

    def order_status(self, agent, a, task, approved):
        return self.s.frontdoor.order_status({"order_id": a.get("order_id") or task.get("order_id")})


def specs_for(agent: dict) -> str:
    lines = []
    for name, tier in (agent.get("tools") or {}).items():
        spec = SPECS.get(name, "{}")
        if name == "write_memory":
            scopes = (agent.get("memory") or {}).get("writes", [])
            spec = '{"scope": ' + "|".join(f'"{x}"' for x in scopes) + ', "subject": "person:<id>"|"prospect:<team>"|"business", "text": str}'
        lines.append(f"- {name} [{tier}]: args {spec}")
    return "\n".join(lines)


def dumps(x) -> str:
    return json.dumps(x, default=str)
