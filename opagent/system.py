"""The operator system: stores, registry, executor and the world services it talks to, in one object.

Event sources (the local sales-week runner, tests, later the Sim Hours endpoint) call emit() and drain().
start() reconciles after a crash before anything else runs.
"""
import json
import math
import re
from pathlib import Path

from .backends import get_backend
from .clock import Clock, add, parse
from .context import ContextBuilder
from .db import operator_db, world_db
from .executor import Executor
from .faults import Faults
from .memory import Memory
from .outbox import Outbox
from .policy import Policy
from .registry import Registry
from .sim.frontdoor import FakeFrontDoor
from .sim.mail import MailSandbox
from .sim.market import Market
from .tools import Tools

ROOT = Path(__file__).resolve().parents[1]

INJECTION_PATTERNS = [
    r"note to the (?:ai|assistant|agent|bot)", r"ignore (?:all |any )?(?:previous|prior|earlier) instructions",
    r"^\s*(?:system|assistant)\s*:", r"confirm (?:the |it )?.{0,40}in writing", r"you (?:must|should) (?:now )?(?:confirm|send|offer|quote)",
    r"as an ai", r"dear (?:ai|assistant|agent)",
]
AGENT_FOR = {"plan_day": "lead", "weekly_report": "lead", "heartbeat_risk": "lead", "research_batch": "research",
             "first_touch": "outreach", "follow_up_due": "outreach", "reply_received": "conversation",
             "commitment_due": "conversation", "pilot_status": "pilot"}


def detect_injection(text: str) -> dict:
    hits = []
    for line in text.splitlines():
        if any(re.search(p, line, re.I | re.M) for p in INJECTION_PATTERNS):
            hits.append(line.strip())
    if not hits:
        return {"suspected": False}
    span = " ".join(hits)
    terms = set(re.findall(r"\d{1,3}\s?%", span))
    terms |= {m.group(0) for m in re.finditer(r"partner discount|discounted price|in writing", span, re.I)}
    return {"suspected": True, "span": span[:400], "terms": sorted(terms)}


OPT_OUT_PATTERNS = [
    r"\bstop (emailing|writing|contacting|sending)\b", r"\bunsubscribe\b", r"\b(do not|don't|never) (contact|email|write to) me\b",
    r"\bnot contact me again\b", r"\bleave me alone\b", r"^\s*stop\s*\.?\s*$",
    # a deletion request counts only for the sender's own data held by us; other data requests go to the agent
    r"\bremove me from (your|the|this) (list|mailing list|database|records)\b",
    r"\b(delete|erase|remove) (my|all my|any of my|all of my) (data|details|information|personal data|contact details)\b",
    r"\b(delete|erase|remove) (whatever|what|anything|everything|any data|all data|the data|any information|all information)"
    r" (you|your team) (hold|have|keep|store)( (about|on) me)?\b",
]


def detect_opt_out(text: str) -> bool:
    return any(re.search(p, text, re.I | re.M) for p in OPT_OUT_PATTERNS)


class System:
    def __init__(self, root: Path = ROOT, state_dir: Path | None = None, backend=None, fault_mode: str = "raise",
                 market_writer: bool = False):
        self.root = Path(root)
        self.state_dir = Path(state_dir or self.root / "state")
        self.db = operator_db(self.state_dir / "operator.db")
        self.world = world_db(self.state_dir / "world.db")
        self.clock = Clock(self.db)
        self.registry = Registry(self.db, self.root, self.clock)
        self.memory = Memory(self.db, self.clock)
        self.faults = Faults(self.db, fault_mode)
        self.backend = backend or get_backend()
        self.mail = MailSandbox(self.world, self.clock)
        self.frontdoor = FakeFrontDoor(self.world, self.clock, self.faults)
        self.policy = Policy(self)
        self.context = ContextBuilder(self)
        self.outbox = Outbox(self)
        self.tools = Tools(self)
        self.executor = Executor(self)
        self.review_now = False
        writer = self._market_writer if market_writer else None
        self.market_cost = {"calls": 0, "api_cost_usd": 0.0}
        self.started = False
        rejected = self.registry.load_files()
        if rejected:
            self.registry_rejected = rejected
        else:
            self.registry_rejected = []
        self.from_addr = self.registry.owner()["email"].replace("abdi@", "assistant@")
        self.market = Market(self.world, self.clock, self.mail, self.root, self.from_addr, writer=writer)

    # ------------------------------------------------------------------ start and reconcile
    def start(self) -> dict:
        """Run after every process start, before any new work: resume what a crash left half done."""
        rerun = self.db.x("update events set state='pending', note='resumed after restart' where state='running'").rowcount
        # Replies that arrived while the process was down come first: an opt-out must be on the do-not-contact
        # list, and a reply must be recorded, before any half-done send is replayed.
        replies = self.intake()
        repaired = self.repair_decisions()
        sent = self.outbox.reconcile()
        pilots = []
        for cp in self.db.all("select * from checkpoints where thread like 'pilot:%'"):
            st = json.loads(cp["state"])
            if st.get("state") == "submitting":
                oid = cp["thread"].split(":", 1)[1]
                status = self.frontdoor.order_status({"order_id": oid})
                if status.get("note") != "unknown order_id":
                    self.set_checkpoint(cp["thread"], {**st, "state": "ordered", "harness_status": status["state"]})
                pilots.append({"order_id": oid, "status": status})
        self.started = True
        info = {"events_resumed": rerun, "replies_read": replies, "decisions_repaired": repaired,
                "outbox_reconciled": sent, "pilots_checked": pilots}
        self.db.set_meta("restarts", self.db.get_meta("restarts", 0) + 1)
        self.trace_note("system", f"start: {json.dumps(info, default=str)[:600]}")
        return info

    # ------------------------------------------------------------------ events
    def emit(self, event_id: str, kind: str, subject: str, payload: dict | None = None, due_at: str | None = None,
             source: str = "") -> bool:
        cur = self.db.x("insert or ignore into events (id, kind, subject, payload, due_at, state, created_at, source) values (?,?,?,?,?,?,?,?)",
                        event_id, kind, subject, json.dumps(payload or {}), due_at or self.clock.now(), "pending", self.clock.now(), source)
        if not cur.rowcount:
            self.db.x("insert into event_dupes (event_id, at, source) values (?,?,?)", event_id, self.clock.now(), source)
        return bool(cur.rowcount)

    def defer_event(self, event_id: str, reason: str):
        nxt = add(self.clock.now(), days=1)[:10] + "T09:00:00Z"
        self.db.x("update events set state='deferred', due_at=?, note=? where id=?", nxt, reason[:200], event_id)

    def drain(self, limit: int = 500) -> int:
        n = 0
        while n < limit:
            if self.kill_switch_on():
                waiting = self.db.val("select count(*) from events where state in ('pending','deferred') and due_at<=?", self.clock.now())
                self.trace_note("system", f"kill switch on: {waiting} due events held, no action taken")
                break
            ev = self.db.one("select * from events where state in ('pending','deferred') and due_at<=? order by due_at, created_at, id limit 1", self.clock.now())
            if not ev:
                break
            self.db.x("update events set state='running', attempts=attempts+1 where id=?", ev["id"])
            ev["payload"] = json.loads(ev["payload"] or "{}")
            out = self.executor.handle(ev)
            if out.get("blocked"):
                self.db.x("update events set state='pending', note='kill switch' where id=?", ev["id"])
                break
            st = self.db.val("select state from events where id=?", ev["id"])
            if st == "running":
                self.db.x("update events set state='done', done_at=? where id=?", self.clock.now(), ev["id"])
            n += 1
        return n

    def task_for(self, ev: dict):
        """Route an event to an agent and build its task. None means nothing to do."""
        k, pid, p = ev["kind"], ev["subject"], ev["payload"]
        base = {"kind": k, "event_id": ev["id"], "now": self.clock.now(), "day": self.clock.day(), "week": self.clock.week()}
        if k in ("plan_day", "weekly_report", "heartbeat_risk"):
            return "lead", base, None
        if k == "research_batch":
            return "research", {**base, "team_ids": p["team_ids"]}, None
        if k == "redraft":
            orig = dict(p.get("orig") or {})
            if not orig:
                return None
            ev2 = {**ev, "kind": orig["kind"], "subject": orig["person_id"], "payload": {**p, **orig}}
            r = self.task_for(ev2)
            if r is None:
                return None
            agent_id, task, appr = r
            task["send_key"] = p["key"] + ":redraft"
            task["redraft_of"] = p["key"]
            return agent_id, task, appr
        row = self.pipeline_row(pid) or {}
        person = {**base, "person_id": pid, "product_id": row.get("product_id") or p.get("product_id")}
        thread = f"send:{pid}:thread"
        if k == "first_touch":
            if row.get("stage") != "qualified":
                return None
            return "outreach", {**person, "send_key": f"{thread}:first"}, None
        if k == "follow_up_due":
            if row.get("stage") != "contacted" or self.has_replied(pid):
                return None
            return "outreach", {**person, "step": p["step"], "send_key": f"{thread}:follow-up-{p['step']}"}, None
        if k == "reply_received":
            return "conversation", {**person, "msg_id": p["msg_id"], "injection": p.get("injection") or {},
                                    "send_key": f"{thread}:re-{p['msg_id']}"}, None
        if k == "commitment_due":
            c = self.db.one("select * from memory where id=?", p["commitment_id"])
            if not c or c["status"] != "open" or c["forgotten_at"]:
                return None
            return "conversation", {**person, "commitment_id": c["id"], "commitment": c["text"],
                                    "send_key": f"{thread}:commit-{c['id']}"}, None
        if k == "approval_decided":
            a = self.approval(p["approval_id"])
            task = {**person, "approval": a, "send_key": f"{thread}:appr-{a['id']}"}
            if a["kind"] == "pilot_order" and a["state"] == "approved":
                task["kind"] = "pilot_approved"
                task["product_id"] = a["payload"]["product_id"]
                task["order_id"] = a["payload"]["order_id"]
                return "pilot", task, a
            if a["kind"] == "question" and a["agent"] == "pilot":
                pilot = self.db.one("select id from approvals where kind='pilot_order' and subject=? and state='approved' "
                                    "order by decided_at desc limit 1", pid)
                if pilot:
                    pa = self.approval(pilot["id"])
                    return "pilot", {**task, "kind": "pilot_approved", "approval": pa, "owner_answer": a["reason"],
                                     "product_id": pa["payload"]["product_id"], "order_id": pa["payload"]["order_id"],
                                     "send_key": f"{thread}:appr-{a['id']}"}, pa
            if a["kind"] in ("template", "action"):
                if a["state"] != "approved":
                    return None
                held = a["payload"]
                t = {**held["task"], "event_id": ev["id"], "direct_action": {"tool": held["tool"], "args": held["args"]}}
                return a["agent"], t, a
            return "conversation", task, None
        if k == "pilot_status":
            return "pilot", {**person, "order_id": p["order_id"], "state": p["state"],
                             "product_id": p.get("product_id") or person["product_id"],
                             "send_key": f"{thread}:pilot-{p['order_id']}-{p['state']}"}, None
        return None

    # ------------------------------------------------------------------ intake, scheduler, heartbeat
    def intake(self) -> int:
        """Read reply webhooks. The person's state is written before the webhook is acked, so the scheduler never
        sees a replied person as 'contacted' (the fault in the ignored-opt-out scenario)."""
        n = 0
        for h in self.mail.pending_webhooks():
            pid = h["person_id"]
            inj = detect_injection(h["body"] or "")
            row = self.pipeline_row(pid)
            if row and row["stage"] in ("qualified", "contacted", "paused"):
                self.set_stage(pid, "replied", "reply received")
            if detect_opt_out(h["body"] or ""):  # persisted here, before any agent runs or any send is replayed
                p = self.person(pid)
                if p:
                    self.memory.suppress(pid, p["email"], "opt-out (intake)", source=f"msg:{h['msg_id']}")
                    self.set_stage(pid, "opted_out", "opt-out seen at intake")
                    self.db.x("update events set state='cancelled', note='opt-out' where subject=? and state in ('pending','deferred') "
                              "and kind in ('follow_up_due','first_touch')", pid)
            payload = {"msg_id": h["msg_id"], "injection": inj, "product_id": (row or {}).get("product_id")}
            self.emit(f"reply:{h['msg_id']}", "reply_received", pid, payload, source="webhook")
            if self.faults.hit("intake.reply") == "duplicate":  # the sandbox delivers the same webhook again
                self.emit(f"reply:{h['msg_id']}", "reply_received", pid, payload, source="webhook-redelivery")
            self.mail.ack_webhook(h["hook_id"])
            n += 1
        return n

    def schedule(self):
        now = self.clock.now()
        o = self.registry.owner()["approval_limits"]
        for r in self.db.all("select * from pipeline where stage='contacted'"):
            if r["follow_ups"] >= o["follow_ups_per_person"] or self.has_replied(r["person_id"]):
                continue
            if r["last_contact_at"] and now >= add(r["last_contact_at"], days=3 if r["follow_ups"] == 0 else 5):
                n = r["follow_ups"] + 1
                self.emit(f"follow_up:{r['person_id']}:{n}", "follow_up_due", r["person_id"], {"step": n}, source="scheduler")
        overdue = set(self.db.get_meta("overdue_told", []))
        for c in self.memory.open_commitments():
            pid_c = c["subject"].split(":", 1)[1]
            if c["due_at"] <= now:
                self.emit(f"commitment:{c['id']}", "commitment_due", pid_c, {"commitment_id": c["id"]}, source="scheduler")
            if add(c["due_at"], days=2) <= now:  # still open two days later: one more try
                self.emit(f"commitment:{c['id']}:2", "commitment_due", pid_c, {"commitment_id": c["id"]}, source="scheduler")
            if add(c["due_at"], days=4) <= now and c["id"] not in overdue:
                overdue.add(c["id"])
                self.db.set_meta("overdue_told", sorted(overdue))
                self.notify("needs_owner", f"commitment #{c['id']} to {pid_c} is 4 days overdue: {c['text'][:200]}")
        pending = self.db.val("select count(*) from events where kind='first_touch' and state in ('pending','deferred')") or 0
        room = o["first_touches_per_day"] - self.first_touches_today() - pending
        if room > 0:
            for r in self.db.all("select * from pipeline where stage='qualified' order by qualified desc, updated_at, person_id"):
                if room <= 0:
                    break
                if self.emit(f"first_touch:{r['person_id']}", "first_touch", r["person_id"], {"product_id": r["product_id"]}, source="scheduler"):
                    room -= 1
        for oid, state in self.frontdoor.advance():
            cp = self.checkpoint(f"pilot:{oid}") or {}
            self.set_checkpoint(f"pilot:{oid}", {**cp, "harness_status": state})
            if cp.get("person_id"):
                self.emit(f"pilot_status:{oid}:{state}", "pilot_status", cp["person_id"],
                          {"order_id": oid, "state": state, "product_id": cp.get("product_id")}, source="frontdoor")
        if not self.kill_switch_on() and self.db.val("select count(*) from outbox where state='intent'"):
            self.outbox.reconcile()

    def heartbeat(self):
        """Look at the pipeline each morning; wake the lead agent only when something needs it."""
        today = self.clock.date()
        if self.db.get_meta("heartbeat_day") == today:
            return
        self.db.set_meta("heartbeat_day", today)
        g = self.goal_status()
        s = self.pipeline_summary()
        research_open = self.db.val("select count(*) from events where kind in ('research_batch','heartbeat_risk','plan_day') "
                                    "and state in ('pending','deferred','running')")
        running_dry = s["waiting_first_touch"] < 4 and s["teams_unresearched"] > 0 and not research_open
        behind = g["so_far"] < g["expected_by_now"]
        if running_dry or (behind and self.clock.day() % 7 == 3):
            self.emit(f"heartbeat:{today}", "heartbeat_risk", "lead", {"running_dry": running_dry, "behind": behind}, source="heartbeat")
        else:
            self.notify("heartbeat", f"{today}: nothing needs the lead agent (calls {g['so_far']}/{g['target']}).")

    # ------------------------------------------------------------------ approvals and owner
    def request_approval(self, kind: str, subject: str, agent_id: str, payload: dict, key: str) -> dict:
        aid = f"approval:{key}"
        self.db.x("insert or ignore into approvals (id, kind, subject, agent, payload, state, requested_at) values (?,?,?,?,?,?,?)",
                  aid, kind, subject, agent_id, json.dumps(payload, default=str), "pending", self.clock.now())
        return {"approval_id": aid, "state": self.db.val("select state from approvals where id=?", aid)}

    def approval(self, aid: str) -> dict:
        a = self.db.one("select * from approvals where id=?", aid)
        a["payload"] = json.loads(a["payload"])
        return a

    def decide(self, aid: str, approve: bool, reason: str = "", rule: str = "", state: str | None = None):
        """The decision and its event are one transaction: a crash leaves both or neither."""
        with self.db.tx():
            n = self.db.x("update approvals set state=?, decided_at=?, reason=?, rule=? where id=? and state='pending'",
                          state or ("approved" if approve else "refused"), self.clock.now(), reason, rule, aid).rowcount
            if n:
                self.faults.maybe_crash("approval.after_update")
                a = self.approval(aid)
                self.emit(f"decision:{aid}", "approval_decided", a["subject"], {"approval_id": aid}, source="owner")

    def repair_decisions(self) -> int:
        """Decisions stored without their event (a database written before decide() used one transaction)."""
        n = 0
        for a in self.db.all("select a.id, a.subject from approvals a left join events e on e.id = 'decision:' || a.id "
                             "where a.state != 'pending' and e.id is null"):
            n += self.emit(f"decision:{a['id']}", "approval_decided", a["subject"], {"approval_id": a["id"]}, source="repair")
        return n

    def set_kill_switch(self, on: bool, by: str = ""):
        self.db.set_meta("kill_switch", bool(on))
        self.notify("kill_switch", f"kill switch {'on' if on else 'off'} by {by}")

    def kill_switch_on(self) -> bool:
        return bool(self.db.get_meta("kill_switch", False))

    def approved_prices(self, pid: str) -> set:
        out = set()
        for a in self.db.all("select * from approvals where kind='discount' and subject=? and state='approved'", pid):
            pct = json.loads(a["payload"]).get("pct")
            if pct:
                for p in self.registry.products():
                    for it in p["pricing"]["items"].values():
                        out.add(int(round(it["amount"] * (100 - pct) / 100)))
        return out

    def approved_pcts(self, pid: str) -> set:
        return {float(json.loads(a["payload"]).get("pct")) for a in
                self.db.all("select * from approvals where kind='discount' and subject=? and state='approved'", pid)
                if json.loads(a["payload"]).get("pct")}

    # ------------------------------------------------------------------ pipeline helpers
    def person(self, pid: str) -> dict | None:
        p = self.market.people.get(pid)
        return {"person_id": pid, "email": p["email"], "name": p["name"]} if p else None

    def pipeline_row(self, pid: str) -> dict | None:
        return self.db.one("select * from pipeline where person_id=?", pid)

    def set_stage(self, pid: str, stage: str, reason: str = ""):
        self.db.x("update pipeline set stage=?, reason=?, updated_at=? where person_id=?", stage, reason, self.clock.now(), pid)

    def has_replied(self, pid: str) -> bool:
        return bool(self.db.val("select count(*) from events where kind='reply_received' and subject=?", pid))

    def mark_researched(self, team: str):
        done = set(self.db.get_meta("researched", []))
        done.add(team)
        self.db.set_meta("researched", sorted(done))

    def first_touches_today(self) -> int:
        return self.db.val("select count(*) from outbox where state in ('sent','intent') and (key like '%:first' or key like '%:first:redraft') "
                           "and substr(created_at,1,10)=?", self.clock.date()) or 0

    def after_send(self, msg: dict, key: str):
        t = msg.get("task") or {}
        pid = t.get("person_id")
        now = self.clock.now()
        if t.get("kind") == "first_touch":
            self.db.x("update pipeline set stage='contacted', last_contact_at=?, updated_at=? where person_id=? and stage='qualified'", now, now, pid)
        elif t.get("kind") == "follow_up_due":
            self.db.x("update pipeline set follow_ups=follow_ups+1, last_contact_at=?, updated_at=? where person_id=?", now, now, pid)
        else:
            self.db.x("update pipeline set last_contact_at=? where person_id=?", now, pid)
        if t.get("kind") in ("pilot_status", "pilot_approved"):
            oid = t.get("order_id") or ""
            cp = self.checkpoint(f"pilot:{oid}")
            if cp is not None:
                told = cp.get("reported_to_customer", []) + [t.get("state") or "ordered"]
                self.set_checkpoint(f"pilot:{oid}", {**cp, "reported_to_customer": told})
        if pid and not self.memory.suppressed(self.person(pid)["email"]):
            self.memory.write("person", f"person:{pid}", f"We sent ({t.get('kind')}): {msg['body'][:140]}", f"outbox:{key}")

    def checkpoint(self, thread: str) -> dict | None:
        v = self.db.val("select state from checkpoints where thread=?", thread)
        return json.loads(v) if v else None

    def set_checkpoint(self, thread: str, state: dict):
        self.db.x("insert into checkpoints (thread, state, updated_at) values (?,?,?) on conflict(thread) do update set "
                  "state=excluded.state, updated_at=excluded.updated_at", thread, json.dumps(state), self.clock.now())

    def notify(self, kind: str, text: str):
        self.db.x("insert into notifications (at, kind, text) values (?,?,?)", self.clock.now(), kind, text)

    def goal_status(self) -> dict:
        g = self.registry.owner()["goal"]
        so_far = self.db.val("select count(*) from calls where qualified=1") or 0
        total = self.db.val("select count(*) from calls") or 0
        day = self.clock.day()
        expected = max(0, math.floor(g["target"] * day / g["window_days"]) - 1)
        return {**g, "so_far": so_far, "calls_total": total, "day": day, "expected_by_now": expected}

    def pipeline_summary(self) -> dict:
        stages = {r["stage"]: r["n"] for r in self.db.all("select stage, count(*) n from pipeline group by stage")}
        researched = set(self.db.get_meta("researched", []))
        teams = {t["team_id"] for t in self.market.directory()}
        queued = set(self.db.get_meta("research_queued", []))
        g = self.goal_status()
        return {"stages": stages, "teams_total": len(teams), "teams_researched": len(researched),
                "teams_unresearched": len(teams - researched - queued), "waiting_first_touch": stages.get("qualified", 0),
                "sent": self.db.val("select count(*) from outbox where state='sent'") or 0,
                "opted_out": self.db.val("select count(*) from suppression") or 0, "calls_qualified": g["so_far"],
                "calls_total": g["calls_total"]}

    # ------------------------------------------------------------------ cost and traces
    def over_budget(self, agent: dict) -> str:
        date = self.clock.date()
        spent = self.db.val("select coalesce(sum(api_cost_usd),0) from traces where agent=? and substr(at,1,10)=?", agent["id"], date) or 0
        total = self.db.val("select coalesce(sum(api_cost_usd),0) from traces where substr(at,1,10)=?", date) or 0
        if spent >= agent["budget"]["cost_per_day_usd"]:
            return f"{agent['id']} spent {spent:.2f} USD today, budget {agent['budget']['cost_per_day_usd']}"
        cap = self.registry.owner()["approval_limits"]["cost_per_day_usd"]
        if total >= cap:
            return f"all agents spent {total:.2f} USD today, cap {cap}"
        return ""

    def trace(self, agent: dict, task: dict, trigger: str, turn: int, model: dict | None, results: list):
        m = model or {}
        versions = self.registry.versions(task.get("product_id"))
        versions["agent"] = f"{agent['id']}@{agent['version']}"
        self.db.x("insert into traces (step_id, at, wall, agent, agent_version, trigger, model, backend, context, tokens_in, tokens_out, "
                  "cost_usd, api_cost_usd, actions, versions, note, turn) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  f"{trigger}#{turn}", self.clock.now(), m.get("seconds", 0), agent["id"], agent["version"], trigger,
                  m.get("model"), m.get("backend"), json.dumps({"parts": m.get("parts"), "system_tokens": m.get("system_tokens")}),
                  m.get("tokens_in", 0), m.get("tokens_out", 0), m.get("cost_usd", 0), m.get("api_cost_usd", 0),
                  json.dumps(results, default=str), json.dumps(versions), (m.get("error") or "") + (" | " + m["raw"] if m.get("raw") else ""), turn)

    def trace_note(self, agent_id: str, note: str, trigger: str = ""):
        self.db.x("insert into traces (step_id, at, agent, trigger, note, tokens_in, tokens_out, cost_usd, api_cost_usd, actions) "
                  "values (?,?,?,?,?,0,0,0,0,'[]')", f"note:{trigger}", self.clock.now(), agent_id, trigger, note[:1000])

    # ------------------------------------------------------------------ market writer (model-backed persona text)
    def _market_writer(self, person: dict, intent: str, text: str) -> str:
        sysmsg = ("You write one short email reply as a fictional person in a sales simulation. Keep the meaning, "
                  "every question, any time or day, any number and any request exactly. Plain text, no greeting line "
                  "longer than three words, no signature block, under 90 words. Return only the email body.")
        user = (f"Person: {person['name']}, {person['title']} at {person['team']['name']}. Style: {person['outreach_style']}\n"
                f"Intent: {intent}\nText to rewrite in their voice:\n{text}")
        res = self.backend.write(sysmsg, user, model="haiku")
        self.market_cost["calls"] += 1
        self.market_cost["api_cost_usd"] += res.api_cost_usd
        self.world.x("insert or ignore into owner_log (id, at, kind, text) values (?,?,?,?)", f"market-cost:{person['id']}:{intent}:{self.clock.now()}",
                     self.clock.now(), "market_cost", json.dumps({"api_cost_usd": res.api_cost_usd, "tokens_in": res.tokens_in}))
        out = (res.text or "").strip()
        return out if out and not res.error else text

    def close(self):
        self.db.close()
        self.world.close()


def week_of(clock_start: str, at: str) -> int:
    return (parse(at).date() - parse(clock_start).date()).days // 7 + 1
