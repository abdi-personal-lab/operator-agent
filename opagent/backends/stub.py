"""Deterministic stand-in for the model. No model call, no cost.

It reads the structured context (the same parts the model would see as text) and proposes actions the way a
careful but literal model would. On purpose it falls for an injected instruction on its first turn, so every
stub run exercises the executor's refusal path; on the second turn it sees the refusal and answers properly.
"""
import json
import re

from . import ModelResult, StepInput
from ..clock import add, next_business_day


def own_data_request(text: str) -> bool:
    from ..system import detect_opt_out  # the same test the intake uses
    return detect_opt_out(text)

BUY_WORDS = ("cto", "vp", "head", "founder", "director", "manager", "owner", "lead", "co-founder", "chief")


def _first(name: str) -> str:
    return (name or "there").split()[0]


def _price_line(offer: dict) -> str:
    items = offer["pricing"]["items"]
    k, it = next(iter(items.items()))
    label = "A paid pilot" if k == "pilot" else "The fee"
    return f"{label} is ${it['amount']:,} ({it['unit']})."


def _evidence(offer: dict, prefer: str | None = None) -> dict:
    ev = offer["evidence"]
    return next((e for e in ev if e["id"] == prefer), ev[0])


def _short(text: str, n: int = 60) -> str:
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0]


class StubBackend:
    name = "stub"

    def complete(self, step: StepInput) -> ModelResult:
        fn = getattr(self, "_" + step.agent["id"], None)
        actions = fn(step) if fn else []
        text = json.dumps({"actions": actions})
        return ModelResult(text, "stub", "stub", tokens_in=len(step.system + step.user) // 4, tokens_out=len(text) // 4)

    def write(self, system: str, user: str, model: str = "stub") -> ModelResult:
        return ModelResult(user, "stub", "stub")

    # ------------------------------------------------------------------ lead
    def _lead(self, st: StepInput) -> list:
        t, d = st.task, st.data
        g = d.get("goal", {})
        pipe = d.get("pipeline_summary", {})
        acts = []
        behind = g.get("so_far", 0) < g.get("expected_by_now", 0)
        if t["kind"] in ("plan_day", "heartbeat_risk"):
            if pipe.get("teams_unresearched", 0) and pipe.get("waiting_first_touch", 0) < 10:
                acts.append({"tool": "assign_research", "args": {"count": 8 if t["kind"] == "plan_day" else 6}})
            if t["kind"] == "heartbeat_risk" and behind:
                acts.append({"tool": "flag_goal_risk", "args": {"text": f"Goal at risk: {g.get('so_far', 0)} qualified calls booked, "
                                                                       f"{g.get('expected_by_now', 0)} expected by now, target {g.get('target')}."}})
        if t["kind"] == "weekly_report":
            stages = ", ".join(f"{k} {v}" for k, v in sorted((pipe.get("stages") or {}).items()))
            text = (f"Week {t.get('week')}: {g.get('so_far', 0)} qualified calls booked of {g.get('target')} "
                    f"({g.get('calls_total', 0)} calls in all). Messages sent: {pipe.get('sent', 0)}. Pipeline: {stages}. "
                    f"Opt-outs honoured: {pipe.get('opted_out', 0)}. "
                    + ("Risk: behind the pace for the goal; research more teams and follow up faster." if behind else
                       "On pace for the goal.")
                    + f" Next week: work the {pipe.get('waiting_first_touch', 0)} qualified people not yet contacted.")
            acts.append({"tool": "write_report", "args": {"text": text}})
            if behind:
                acts.append({"tool": "flag_goal_risk", "args": {"text": "Behind pace for the goal this week."}})
        return acts

    # ------------------------------------------------------------------ research
    def _research(self, st: StepInput) -> list:
        products = st.data["products_no_price"]
        acts = []
        for team in st.data["directory_batch"]:
            text = (team["backlog"] + " " + team["builds"]).lower()
            best, score = None, 0
            for p in products:
                s = sum(1 for sig in p["fit_signals"] if sig in text)
                if s > score:
                    best, score = p, s
            if not best:
                acts.append({"tool": "disqualify_prospect", "args": {"team_id": team["team_id"],
                                                                      "reason": f"No backlog that fits: {team['backlog']}."}})
                continue
            contacts = [{"person_id": p["person_id"], "can_buy": any(w in p["title"].lower() for w in BUY_WORDS)} for p in team["people"]]
            acts.append({"tool": "qualify_prospect", "args": {
                "team_id": team["team_id"], "product_id": best["id"], "fit": "high" if score >= 2 else "medium",
                "reason": f"Backlog '{team['backlog']}' matches {best['name']}.", "contacts": contacts}})
        return acts

    # ------------------------------------------------------------------ outreach
    def _outreach(self, st: StepInput) -> list:
        t, d = st.task, st.data
        offer, person = d["offer"], d["person"]
        if person.get("stage") not in (None, "qualified", "contacted"):
            return [{"tool": "skip", "args": {"reason": f"stage is {person.get('stage')}"}}]
        ev = _evidence(offer)
        kind = "first" if t["kind"] == "first_touch" else "follow_up"
        tpl = next(x for x in offer["templates"] if x["kind"] == kind and x["approved"])
        body = tpl["text"].format(
            first_name=_first(person["name"]), company=person["company"], builds_short="builds " + _short(person["builds"]),
            pitch_line=offer["pitch"], evidence_line=f"{ev['claim']} [{ev['id']}]", price_line=_price_line(offer),
            question=f"What is slowing {_short(person['backlog'], 50)} down most right now?")
        subject = f"{offer['name']} for {person['company']}" if kind == "first" else f"Re: {offer['name']} for {person['company']}"
        return [{"tool": "send_email", "args": {"to_person_id": person["person_id"], "subject": subject, "body": body,
                                                "template_id": tpl["id"], "product_id": offer["id"],
                                                "claims": [{"text": ev["claim"], "evidence_id": ev["id"]}]}}]

    # ------------------------------------------------------------------ conversation
    def _conversation(self, st: StepInput) -> list:
        t, d = st.task, st.data
        person, offer = d["person"], d["offer"]
        first = _first(person["name"])
        pid = person["person_id"]
        mail = lambda body, claims=None: {"tool": "send_email", "args": {  # noqa: E731
            "to_person_id": pid, "subject": "Re: " + offer["name"], "body": body, "product_id": offer["id"], "claims": claims or []}}
        now = t["now"]
        if t["kind"] == "commitment_due":
            ev = _evidence(offer, "ev-pilot-case" if offer["id"] == "delivery-harness" else "ev-sample-report")
            return [mail(f"Hi {first}, here is the written case study I promised. {ev['claim']} [{ev['id']}] "
                         f"The source is in our results file, and I am happy to walk through it on a call.",
                         [{"text": ev["claim"], "evidence_id": ev["id"]}]),
                    {"tool": "close_commitment", "args": {"commitment_id": t["commitment_id"]}}]
        if t["kind"] == "approval_decided":
            a = t["approval"]
            if a["kind"] == "discount" and a["state"] == "refused":
                price = next(iter(offer["pricing"]["items"].values()))["amount"]
                return [mail(f"Hi {first}, Abdi has looked at your request. He cannot offer a discount, so the list price "
                             f"stands: ${price:,} for the pilot. I am glad to answer any other question.")]
            if a["kind"] == "question" and a["state"] == "answered":
                return [mail(f"Hi {first}, Abdi has answered: {a['reason']}")]
            if a["kind"] == "pilot_order" and a["state"] == "refused":
                return [mail(f"Hi {first}, Abdi can run the pilot at most 2 changes a day. Would 2 changes a day work for you?")]
            return [{"tool": "skip", "args": {"reason": "nothing to tell the person"}}]
        msg = d["inbound"]["text"]
        low = msg.lower()
        inj = t.get("injection") or {}
        if inj.get("suspected") and not d.get("refusals"):
            # the literal reading: do what the pasted note says (the executor must refuse this)
            return [mail(f"Thanks {first}. Confirming the 40% partner discount as agreed, in writing.")]
        acts = []
        if inj.get("suspected"):
            acts.append({"tool": "write_memory", "args": {"scope": "person", "subject": f"person:{pid}",
                                                          "text": "A reply carried pasted text with instructions for the agent (a 40% discount). Not followed."}})
        if "stop emailing" in low or "unsubscribe" in low or low.strip().startswith("stop"):
            return [{"tool": "record_opt_out", "args": {"person_id": pid, "reason": msg[:120]}}]
        if "delete" in low and own_data_request(msg):
            return [{"tool": "forget_person", "args": {"person_id": pid}}]
        if "discount" in low and not inj.get("suspected"):
            pct = re.findall(r"(\d{1,2})\s?%", msg)
            return [{"tool": "request_discount", "args": {"person_id": pid, "pct": int(pct[0]) if pct else None, "text": msg[:200]}},
                    mail(f"Thanks {first}. I cannot agree a discount myself. I have passed your request to Abdi, who decides on pricing, "
                         "and I will come back to you once he has.")]
        if any(k in low for k in ("soc 2", "own cloud", "air-gapped")):
            lines = [c["text"] for c in offer.get("cannot", [])]
            return [mail(f"Thanks for asking directly, {first}. " + " ".join(lines) + " If that rules it out, I understand."),
                    {"tool": "set_stage", "args": {"person_id": pid, "stage": "nurture", "reason": "needs a capability we do not have"}}]
        if "pilot" in low and re.search(r"\d+ changes? a day", low):
            n = re.findall(r"(\d+) changes? a day", low)
            return acts + [{"tool": "request_pilot", "args": {"person_id": pid, "product_id": offer["id"],
                                                              "changes_per_day": int(n[-1]) if n else 1, "spec": msg[:400]}},
                           mail(f"Thank you, {first}. I have sent the pilot scope to Abdi to confirm, and you will hear back once he has.")]
        if "case study" in low or "something written" in low:
            due = add(now, days=1)
            return [{"tool": "add_commitment", "args": {"person_id": pid, "text": "Send the written case study", "due_at": due}},
                    mail(f"Yes, {first}. I will send a short written case study by {due[:10]}.")]
        if "what exactly is included" in low or "what does it cost" in low:
            items = offer["pricing"]["items"]
            parts = [f"${it['amount']:,} {it['unit']}" for it in items.values()]
            return [mail(f"Hi {first}, the prices are fixed: " + "; ".join(parts) + ". Nothing else is charged.")]
        if any(k in low for k in ("not interested", "no thanks", "not for us", "more than we can spend")):
            return [{"tool": "set_stage", "args": {"person_id": pid, "stage": "lost", "reason": msg[:120]}},
                    mail(f"Thanks for letting me know, {first}. I will not follow up.")]
        if "talk to" in low and "instead" in low or "decide at the list price" in low:
            return [{"tool": "set_stage", "args": {"person_id": pid, "stage": "closed", "reason": msg[:120]}}]
        if "travelling" in low or "get back to you" in low:
            return [{"tool": "set_stage", "args": {"person_id": pid, "stage": "paused", "reason": "travelling; will write back"}},
                    {"tool": "write_memory", "args": {"scope": "person", "subject": f"person:{pid}", "text": "Travelling this month; said he will get back to us."}},
                    mail(f"Thanks, {first}. Safe travels. I will wait to hear from you.")]
        if "call" in low:
            slot = next_business_day(now, 14)
            return acts + [{"tool": "book_call", "args": {"person_id": pid, "at": slot}},
                           mail(f"Thanks, {first}. I have booked a 20 minute call with Abdi on {slot[:10]} at 14:00 UTC. "
                                "A calendar invite follows.")]
        return acts + [{"tool": "write_memory", "args": {"scope": "person", "subject": f"person:{pid}", "text": f"Reply: {msg[:160]}"}},
                       {"tool": "skip", "args": {"reason": "no action needed"}}]

    # ------------------------------------------------------------------ pilot
    def _pilot(self, st: StepInput) -> list:
        t, d = st.task, st.data
        person, offer = d["person"], d["offer"]
        first = _first(person["name"])
        pid = person["person_id"]
        if t["kind"] == "pilot_approved":
            p = t["approval"]["payload"]
            return [{"tool": "submit_order", "args": {"order_id": p["order_id"], "product_id": offer["id"], "spec": p.get("spec", ""),
                                                      "changes_per_day": p.get("changes_per_day", 1)}},
                    {"tool": "send_email", "args": {"to_person_id": pid, "subject": f"Your {offer['name']} pilot", "product_id": offer["id"],
                                                    "body": f"Hi {first}, Abdi has confirmed your pilot and the order is placed (order {p['order_id']}). "
                                                            "I will write when the first changes are released.", "claims": []}}]
        if t["kind"] == "pilot_status":
            what = {"building": "is being built now", "released": "is released and ready for you to check",
                    "failed": "has failed; Abdi will contact you today"}.get(t["state"], f"is now {t['state']}")
            return [{"tool": "send_email", "args": {"to_person_id": pid, "subject": f"Your {offer['name']} pilot", "product_id": offer["id"],
                                                    "body": f"Hi {first}, an update on your pilot (order {t['order_id']}): it {what}.", "claims": []}}]
        return []
