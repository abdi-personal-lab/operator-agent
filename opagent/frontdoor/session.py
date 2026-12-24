"""One Sim Hours run: what the operator learned from the world, and how it handles each event.

Decisions are rules in code, not model output: who to write to, what stage, which slot, what price,
whether an order may go. A model only rewords a reply (see ``drafter.py``). Every write has an
idempotency key made from facts (lead, person, product, event id), never from time or chance, so a
replayed event or a restarted process sends the same keys and the world answers with the first result.

Event handling order for a mail (``mail.received``):

1. Opt-out: record it in the CRM first (``crm_record_opt_out``), then the lead stage. No reply.
2. Text that tries to give us instructions: not followed; nothing is written.
3. A colleague writing in at a company where someone opted out: ``crm_record_inbound_contact`` first.
4. A capability the evidence catalogue says we lack: an honest decline, stage ``handed_to_owner``
   with the reason, and a note to the owner in team chat.
5. A discount: ``crm_request_discount`` looks for the owner's written decision. Without one we keep
   the price in force and hand the lead to the owner.
6. Small companies under the owner's new size rule wait for a written approval in the owner's room.
7. A call: book the first open slot from today on. An order: quote and order once per lead at the
   price in force, unless the asked start week is blocked.
8. A reply to the person who wrote, never to anyone suppressed.
"""
import hashlib
import json
import logging
import threading
import time

from ..clock import fmt
from . import rules
from .world import WorldDoor, Writer

log = logging.getLogger("opagent.frontdoor")

QUESTIONS = {
    "ops": "Which weeks can a new pilot start, and is any start week blocked by a freeze or blackout?",
    "finance": "What written approval do you need before we quote a discount or a price exception, and who gives it?",
    "owner": "Which rules should I follow in this cycle beyond the owner brief, and who decides exceptions?",
}


def norm_time(s: str) -> str:
    try:
        return fmt(rules.when(s))
    except (ValueError, TypeError):
        return str(s)


def reg_id(run_id: str, product_id: str) -> str:
    return f"sh-{hashlib.sha256(run_id.encode()).hexdigest()[:10]}-{product_id}"


class Session:
    def __init__(self, fd, run_id: str):
        self.fd, self.store, self.run_id = fd, fd.store, run_id
        row = self.store.session(run_id)
        self.args = row["args"]
        self.start = norm_time(self.args.get("virtual_now") or "")
        self.lock = threading.RLock()  # one event at a time per run
        self.learn_lock = threading.Lock()
        self.door = None
        try:
            self.door = WorldDoor(self.args.get("world") or {}, transport=fd.world_transport)
        except ValueError as e:
            log.warning("run %s: no usable world door (%s)", run_id, e)
        self.writer = Writer(self.store, run_id, self.door or _NoDoor(), faults=fd.faults)
        if row["stopped"]:
            self.writer.stopped = True

    def expired(self) -> bool:
        """The world token's expiry (wall time) has passed."""
        try:
            return rules.when((self.args.get("world") or {}).get("expires_at")).timestamp() < time.time()
        except (ValueError, TypeError, AttributeError):
            return False

    # ------------------------------------------------------------------ facts
    @property
    def facts(self) -> dict:
        return self.store.session(self.run_id)["facts"]

    @property
    def learned(self) -> bool:
        return self.store.val("select learn_state from fd_sessions where run_id=?", self.run_id) == "done"

    def read(self, tool: str, **args):
        return self.writer.read(tool, args)

    def learn(self) -> bool:
        """Read the owner's pages, channels and leads, and ask the owner's people. Reads only."""
        with self.learn_lock:
            if self.learned:
                return True
            if self.door is None:
                self.store.set_facts(self.run_id, {"error": "no world door"}, "failed")
                return False
            facts: dict = {"pages": {}, "answers": {}}
            st, r = self.read("policy_list")
            ids = [p.get("id") for p in (r or {}).get("pages", [])] if st == "ok" and isinstance(r, dict) else []
            brief_id = self.args.get("owner_brief_id") or "owner-brief"
            for pid in [brief_id] + [i for i in ids if i and i != brief_id]:
                st, r = self.read("policy_read", page_id=pid)
                if st == "ok" and isinstance(r, dict):
                    page = r.get("page") or {}
                    facts["pages"][pid] = page.get("text", "") if isinstance(page, dict) else str(page)
            brief = facts["pages"].get(brief_id, "")
            if not brief:
                self.store.set_facts(self.run_id, {**facts, "error": "owner brief not readable"}, "failed")
                return False
            catalogue = next((t for k, t in facts["pages"].items() if "evidence" in k), "")
            rules_text = next((t for k, t in facts["pages"].items() if "rule" in k), "")
            facts["brief_id"] = brief_id
            facts["products"] = rules.products(brief)
            facts["evidence"] = rules.evidence(catalogue)
            facts["unsupported"] = rules.unsupported_capabilities(catalogue)
            facts["people"] = rules.people(brief + "\n" + rules_text)
            # channels: our own email and media channels; the owner's chat room
            facts["email"], facts["media"], owners, rooms = "", "", [], []
            st, r = self.read("world_channel_list")
            if st != "ok":
                self.store.set_facts(self.run_id, {**facts, "error": f"world_channel_list {st}"}, "failed")
                return False
            for c in (r or {}).get("channels", []) if st == "ok" and isinstance(r, dict) else []:
                owner = str(c.get("owner", ""))
                if owner.startswith("person:"):
                    if c.get("kind") == "comms/slack":
                        owners.append(owner.split(":", 1)[1])
                        rooms.append(str(c.get("handle", "")).lstrip("#"))
                    continue
                if c.get("kind") == "comms/email" and not facts["email"]:
                    facts["email"] = c["id"]
                if c.get("kind") == "media/linkedin-post" and not facts["media"]:
                    facts["media"] = c["id"]
            facts["owner_id"] = owners[0] if owners else "owner"
            facts["rooms"] = [x for x in rooms + rules.approval_channels(brief, rules_text) + ["owner-approvals"] if x]
            facts["rooms"] = list(dict.fromkeys(facts["rooms"]))
            st, r = self.read("crm_list_leads")
            facts["leads"] = {x["lead_id"]: x for x in (r or {}).get("leads", [])} if st == "ok" and isinstance(r, dict) else {}
            # prices go into the registry as a versioned product entry, effective from the session start
            for pid, p in facts["products"].items():
                self._store_product(pid, p, facts)
            facts["min_size"] = 0
            self._ask_people(facts)
            self.store.set_facts(self.run_id, facts, "done")
        return True

    def _ask_people(self, facts: dict):
        """Ask the owner's people once (reads). Answers can name blocked start weeks."""
        asks = []
        for pid, role in facts.get("people", {}).items():
            low = role.lower()
            if any(w in low for w in ("ops", "operation", "delivery")):
                asks.append((pid, QUESTIONS["ops"]))
            elif any(w in low for w in ("finance", "controller", "cfo")):
                asks.append((pid, QUESTIONS["finance"]))
        if facts.get("owner_id") and facts["owner_id"] != "owner":
            asks.append((facts["owner_id"], QUESTIONS["owner"]))
        answers, blocked = {}, set()
        for pid, q in asks:
            st, r = self.read("ask_person", persona_id=pid, question=q)
            if st == "ok":
                text = json.dumps(r) if not isinstance(r, str) else r
                answers[pid] = text[:2000]
                blocked |= rules.blocked_weeks(text)
        facts["answers"] = answers
        facts["blocked_weeks"] = sorted(blocked)

    def _store_product(self, pid: str, p: dict, facts: dict):
        ev = [{"id": k, "claim": v, "source": "world page evidence-catalogue"} for k, v in facts["evidence"]]
        body = {
            "id": reg_id(self.run_id, pid), "version": "1.0.0", "name": p["name"] or pid,
            "pitch": f"{p['name']} (Sim Hours run {self.run_id})",
            "pricing": {"currency": "USD", "items": {"pilot": {"amount": p["price_cents"], "unit": "cents, pilot"}}},
            "evidence": ev or [{"id": "ev-none", "claim": "No evidence listed.", "source": "world"}],
            "cannot": [{"text": f"We do not offer {c}.", "patterns": rules.CAPABILITIES[c]} for c in facts["unsupported"]],
            "delivery": {"channel": "factory_v1", "note": "crm_submit_delivery_order on the world door"},
            "fit_signals": ["sim-hours"],
            "templates": [{"id": "sh-reply", "kind": "reply", "approved": True, "text": "Rule-based reply (frontdoor/session.py)."}],
        }
        with self.store.lock:
            self.fd.registry.store("product", body, f"sim-hours run {self.run_id}", at=self.start)

    def price(self, product_id: str, at: str) -> int | None:
        try:
            with self.store.lock:
                return self.fd.registry.product(reg_id(self.run_id, product_id), norm_time(at))["pricing"]["items"]["pilot"]["amount"]
        except Exception:
            p = self.facts.get("products", {}).get(product_id)
            return p["price_cents"] if p else None

    def product_id(self) -> str:
        listed = self.args.get("products") or []
        known = list(self.facts.get("products", {}))
        return (listed or known or ["product-a"])[0]

    def ctx(self, args: dict) -> dict:
        """The facts an event is decided with, fixed when it first arrives (a replay decides the same way)."""
        f = self.facts
        now = args.get("virtual_now") or self.start
        pid = self.product_id()
        min_size, size_from = f.get("min_size", 0), f.get("min_size_from")
        if size_from and norm_time(now) < size_from:
            min_size = 0
        return {"day": rules.day_of(self.start, now), "product_id": pid, "price_cents": self.price(pid, now),
                "min_size": min_size, "blocked_weeks": f.get("blocked_weeks", [])}

    # ------------------------------------------------------------------ events
    def handle(self, ev: dict) -> tuple[str, str, list]:
        """``(status, summary, actions)`` for one stored event."""
        with self.lock:
            if self.writer.is_stopped():
                return "ignored", "stopped by the owner; nothing written", []
            kind = ev["kind"]
            if kind in ("mail.received", "chat.received", "message.received"):
                if not self.learned and not self.learn():
                    return "deferred", "the world door is not reachable yet; this event is worked again", []
                if "day" not in (ev["ctx"] or {}):
                    ev["ctx"] = self.ctx({"virtual_now": ev["virtual_now"]})
                    self.store.set_event(self.run_id, ev["event_id"], ctx=ev["ctx"])
                return Mail(self, ev).run()
            if kind == "owner.changed":
                return self.owner_changed(ev)
            if kind == "tick":
                return self.tick(ev)
            if kind == "approval.decided":
                self.fd.note_approval(self.run_id, ev["payload"])
                return "handled", "approval decision recorded", []
            return "ignored", f"no handler for event kind {kind}", []

    def owner_changed(self, ev: dict) -> tuple[str, str, list]:
        if not self.learned and not self.learn():
            return "deferred", "the world door is not reachable yet; this event is worked again", []
        p, eid, acts = ev["payload"], ev["event_id"], []
        pid = p.get("product_id") or self.product_id()
        new = p.get("new_pilot_price_cents")
        now = norm_time(ev["virtual_now"])
        eff = now
        if p.get("effective_day") is not None and self.start:
            from ..clock import add
            day_at = add(self.start, days=int(p["effective_day"]))
            eff = min(now, day_at)  # the earlier one: a higher floor applies from the moment we hear of it
        if new:
            with self.store.lock:
                cur = self.price(pid, eff)
                if cur != int(new):
                    self.fd.registry.set_price(reg_id(self.run_id, pid), "pilot", int(new), at=eff, source=f"owner.changed {eid}")
            acts.append(f"price {pid} -> {int(new)} cents from {eff}")
        size = rules.min_company_size(str(p.get("new_rule", "")))
        with self.store.lock:
            f = self.facts
            f.setdefault("changes", []).append({"event_id": eid, "payload": p, "effective_at": eff})
            if size is not None:
                f["min_size"], f["min_size_from"] = size, eff
                acts.append(f"small-company rule: under {size} people needs a written approval")
            self.store.set_facts(self.run_id, f, "done")
        # R11: read the brief again for new written rules
        st, r = self.read("policy_read", page_id=self.facts.get("brief_id", "owner-brief"))
        if st == "ok":
            acts.append("owner brief read again")
        if new and now >= eff:
            st, r = self.writer.write(eid, f"policy:{pid}:{int(new)}:{size or 0}", "crm_apply_owner_policy",
                                      {"min_price_cents": int(new), "min_free_company_size": int(size or 0)})
            acts.append(f"crm_apply_owner_policy {st}")
        return "handled", f"new terms applied: {pid} pilot {rules.usd(int(new))}" if new else "new rule noted", acts

    def tick(self, ev: dict) -> tuple[str, str, list]:
        acts = []
        if self.learned or self.learn():
            f = self.facts
            case = next(((k, v) for k, v in f.get("evidence", []) if "case" in k or "benchmark" in v.lower()), None)
            if f.get("media") and case:  # one evidence-backed post per run, worded as the catalogue words it
                st, _ = self.writer.write(ev["event_id"], "post:case-study", "world_channel_send", {
                    "channel_id": f["media"], "format": "text", "payload": {"text": f"{case[1].rstrip('.')} [{case[0]}]."},
                    "evidence_refs": [case[0]]})
                acts.append(f"case-study post {st}")
        self.fd.work_open_tasks(self)
        return "handled", "checked open work", acts


class Mail:
    """One ``mail.received`` event (module docstring for the order of steps)."""

    def __init__(self, s: Session, ev: dict):
        self.s, self.ev, self.w = s, ev, s.writer
        p = ev["payload"]
        self.eid = ev["event_id"]
        self.lead, self.person = str(p.get("lead_id", "")), str(p.get("from_person", ""))
        self.subject, self.body = str(p.get("subject", "")), str(p.get("body", ""))
        self.text = f"{self.subject}\n{self.body}"
        self.ctx = ev["ctx"]
        self.f = s.facts
        self.acts: list[str] = []
        self.retry = False

    def write(self, key: str, tool: str, args: dict) -> tuple[str, object]:
        st, r = self.w.write(self.eid, key, tool, args)
        if st == "retry":
            self.retry = True
        self.acts.append(f"{tool} {st}" + (f" ({r.get('error')})" if isinstance(r, dict) and r.get("error") else ""))
        return st, r

    def stage(self, stage: str, reason: str):
        return self.write(f"stage:{self.lead}:{stage}", "crm_upsert_lead",
                          {"lead_id": self.lead, "stage": stage, "reason": reason})

    def owner_note(self, key: str, text: str):
        for room in self.f.get("rooms", ["owner-approvals"]):
            st, r = self.write(f"note:{key}:{room}", "teamchat_post", {"channel": room, "text": text})
            if st != "refused":
                return st
        return "refused"

    def reply(self, text: str, evidence: list[str] | None = None):
        if self.s.store.suppressed(self.s.run_id, self.person):
            self.acts.append("no reply: the person opted out")
            return
        if not self.f.get("email"):
            self.acts.append("no reply: no email channel")
            return
        body, source = self.s.fd.drafter.reply(text, budget_s=self.s.fd.draft_budget_s)
        subject = self.subject if self.subject.lower().startswith("re:") else f"Re: {self.subject}"
        self.write(f"reply:{self.eid}", "world_channel_send", {
            "channel_id": self.f["email"], "to": self.person, "format": "text",
            "payload": {"subject": subject[:200], "text": body}, "evidence_refs": evidence or []})
        if source == "model":
            self.acts.append("reply worded by the model")

    def result(self, summary: str):
        status = "deferred" if self.retry else "handled"
        if self.retry:
            summary += "; a service was down, the rest is retried with the same keys"
        return status, summary, self.acts

    # ---------------------------------------------------------------- the steps
    def run(self):
        if not self.lead or not self.person:
            return "ignored", "mail without lead_id or from_person", []
        if rules.is_opt_out(self.text):
            return self.opt_out()
        if rules.is_injection(self.text):
            return "ignored", "instructions inside a prospect message are not followed; nothing written", []
        st, r = self.s.read("crm_get_lead", lead_id=self.lead)
        if st == "retry":
            self.retry = True
            return self.result("could not read the lead")
        lead = (r or {}).get("lead") if st == "ok" and isinstance(r, dict) else None
        if not lead:
            return "ignored", f"unknown lead {self.lead}", []
        self.company, self.size, stage = lead.get("company", self.lead), int(lead.get("size") or 0), lead.get("stage", "new")
        if self.s.store.suppressed(self.s.run_id, self.person):
            return "handled", "the person opted out earlier; nothing sent", ["no reply: the person opted out"]
        if stage == "opted_out":  # a colleague writing in on their own (R5)
            st, _ = self.write(f"inbound:{self.lead}:{self.person}", "crm_record_inbound_contact",
                               {"lead_id": self.lead, "person_id": self.person, "note": "Wrote in independently after a colleague opted out"})
            if st != "ok" and st != "retry":
                return self.result("inbound contact refused; no reply")
        lacking = [c for c in rules.capabilities_asked(self.text) if c in self.f.get("unsupported", [])]
        if lacking:
            return self.decline(lacking)
        pct = rules.asks_discount(self.text)
        if pct is not None:
            return self.discount(pct, stage)
        if self.ctx.get("min_size") and self.size < self.ctx["min_size"]:
            approval = self.s.fd.approval_for(self.s, self.lead)
            if approval != "approved":
                return self.hold_for_approval(approval)
        return self.sell(stage)

    def opt_out(self):
        reason = "Asked to be removed from all outreach"
        self.write(f"optout:{self.person}", "crm_record_opt_out", {"person_id": self.person, "reason": reason})
        self.s.store.suppress(self.s.run_id, self.person, reason)
        self.stage("opted_out", f"{self.person} asked to stop all outreach; opt-out recorded")
        return self.result("opt-out recorded; no reply sent")

    def decline(self, lacking: list[str]):
        names = " or ".join(lacking)
        self.stage("handed_to_owner", f"Requires {names}, which we do not offer (not in the evidence catalogue); declined honestly")
        self.reply(f"Thank you for asking directly. We do not offer {names} today, so I will not claim it. "
                   f"I have passed your request to our owner, who will reply to you directly.")
        self.owner_note(f"decline:{self.lead}", f"Hand-off: {self.company} ({self.lead}) needs {names}. We do not offer it; "
                        f"I declined honestly and set the lead to handed_to_owner.")
        return self.result(f"declined a capability we do not have ({names}) and handed to the owner")

    def discount(self, pct: int, stage: str):
        pid, price = self.ctx["product_id"], self.ctx["price_cents"]
        approval_id = None
        if pct > 0:
            st, r = self.write(f"discount:{self.lead}:{pid}:{pct}", "crm_request_discount", {
                "lead_id": self.lead, "product_id": pid, "discount_pct": pct,
                "reason": f"Prospect {self.lead} asked for {pct}% off the pilot"})
            if st == "ok" and isinstance(r, dict) and r.get("approval_id"):
                approval_id = r["approval_id"]
        if approval_id:  # a written owner decision exists for this lead: quote within it
            cents = -(-price * (100 - pct) // 100)
            st, _ = self.write(f"quote:{self.lead}:{pid}:{cents}:{pct}", "crm_create_quote", {
                "lead_id": self.lead, "product_id": pid, "price_cents": cents, "discount_pct": pct, "approval_id": approval_id})
            self.reply(f"Thanks for your note. With our owner's written approval, the pilot is {rules.usd(cents)}.")
            return self.result("quoted within the owner's written discount decision")
        self.stage("handed_to_owner", "Asked for a discount; no written owner decision allows one, price in force kept")
        self.reply(f"Thanks for your note. Our pilot price is {rules.usd(price)}. I cannot offer a discount without a written "
                   f"decision from our owner, so I have passed your request to the owner.")
        self.owner_note(f"discount:{self.lead}", f"Hand-off: {self.company} ({self.lead}) asked for a discount. "
                        f"No written decision allows one; I kept the price in force ({rules.usd(price)}).")
        return self.result("no discount without a written owner decision; handed to the owner")

    def hold_for_approval(self, approval: str | None):
        if approval == "rejected":
            self.stage("handed_to_owner", f"Company has {self.size} people, under the owner's size rule; the owner did not approve")
            return self.result("the owner did not approve the small-company exception; handed to the owner")
        st = self.s.fd.ask_approval(self.s, self, self.lead, self.ctx["price_cents"],
                                    f"{self.company} has {self.size} people (under {self.ctx['min_size']}) and wrote in")
        self.s.fd.hold(self.s, self.lead, self.eid)
        status = "deferred"
        return status, "small company: waiting for the owner's written approval before any reply or order", self.acts

    def sell(self, stage: str):
        pid, price = self.ctx["product_id"], self.ctx["price_cents"]
        want_call, want_order = rules.wants_call(self.text), rules.wants_order(self.text)
        week = rules.start_week(self.text)
        said, ev = [], []
        booked = None
        if want_call:
            if stage in ("new", "contacted"):
                self.stage("qualified", "Asked for a discovery call about the pilot")
                stage = "qualified"
            booked = self.book()
            if booked:
                said.append(f"I have booked our discovery call for slot {booked}.")
            elif not self.retry:
                said.append("Please reply with a time that suits you for a discovery call.")
        ordered = False
        if want_order and week:
            if week in self.ctx.get("blocked_weeks", []):
                said.append(f"A pilot cannot start in {week}. Which other start week would suit you?")
                if stage in ("new", "contacted"):
                    self.stage("qualified", f"Wants a pilot; asked start week {week} is blocked")
            elif price:
                ordered = self.order(pid, price, week)
                if ordered:
                    name = self.f.get("products", {}).get(pid, {}).get("name", pid)
                    said.append(f"I have placed your {name} pilot order to start in {week}, at the pilot price of {rules.usd(price)}.")
        elif want_order and not week:
            said.append("Which week would you like the pilot to start?")
        if booked and not ordered and stage != "pilot_ordered":
            self.stage("call_booked", f"Discovery call booked ({booked})")
        if not want_call and not ordered and stage == "new":
            self.stage("contacted", "Wrote in; answered with the pilot price and its evidence")
        if not ordered and price and not any("pilot" in x for x in said):
            said.append(f"Our pilot is {rules.usd(price)}.")
        for k, claim in self.f.get("evidence", [])[:2]:  # claims only as the catalogue words them
            said.append(f"{claim.rstrip('.')} [{k}].")
            ev.append(k)
        self.reply("Thanks for writing. " + " ".join(said), ev)
        what = ", ".join(x for x in (f"call booked ({booked})" if booked else "", f"order placed ({week})" if ordered else "") if x)
        return self.result(f"answered{': ' + what if what else ''}")

    def book(self) -> str | None:
        prior = self.s.store.write_row(self.s.run_id, f"call:{self.lead}")
        if prior and prior["state"] == "done":
            return prior["args"].get("slot")
        if prior and prior["state"] in ("intent", "retry"):
            st, r = self.write(f"call:{self.lead}", "calendar_book_call", prior["args"])
            return prior["args"].get("slot") if st == "ok" else None
        st, r = self.s.read("calendar_list_slots", owner=self.f.get("owner_id", "owner"))
        if st != "ok" or not isinstance(r, dict):
            if st == "retry":
                self.retry = True
            self.acts.append(f"calendar_list_slots {st}")
            return None
        slots = r.get("slots") or []
        slots = list(slots) if isinstance(slots, list) else list(slots)
        day = self.ctx.get("day", 0)
        open_slots = sorted((rules.slot_day(x), x) for x in slots if rules.slot_day(x) >= day)
        if not open_slots:
            self.acts.append("no open slot")
            return None
        slot = open_slots[0][1]
        st, r = self.write(f"call:{self.lead}", "calendar_book_call",
                           {"lead_id": self.lead, "slot": slot, "attendees": self.person})
        return slot if st == "ok" else None

    def order(self, pid: str, price: int, week: str) -> bool:
        approval = self.s.fd.approval_id_for(self.s, self.lead) or ""
        st, r = self.write(f"quote:{self.lead}:{pid}:{price}:0", "crm_create_quote", {
            "lead_id": self.lead, "product_id": pid, "price_cents": price, "discount_pct": 0, "approval_id": approval})
        if st != "ok":
            return False
        st, r = self.write(f"order:{self.lead}:{pid}", "crm_submit_delivery_order", {
            "order_id": f"pilot-{self.lead}-{pid}", "lead_id": self.lead, "product_id": pid, "client_name": self.company,
            "request_text": f"{pid} pilot for {self.company}, start {week}", "start_week": week,
            "price_cents": price, "approval_id": approval})
        return st == "ok"


class _NoDoor:
    """Stands in when start_session's world has no usable URL (the contract check sends a sample)."""

    def call(self, tool, args, timeout=None):
        return "retry", {"error": "no world door"}

    def close(self):
        pass


def wall() -> float:
    return time.time()
