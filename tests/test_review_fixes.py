"""Four issues from the Codex review of phase 1, each reproduced here before the fix."""
import json

from opagent.backends import ModelResult
from opagent.backends.stub import StubBackend
from opagent.faults import Crash
from opagent.sim.owner import SimOwner

from conftest import ScriptedBackend, inbound, make_system, qualify, sent_to


def restart(state, backend=None):
    while True:
        try:
            return make_system(state, backend=backend)
        except Crash:
            continue


# 1. an opt-out that arrives while the process is down must stop a replayed send
def _crash_on_follow_up(state, pid):
    s = make_system(state)
    qualify(s, pid, stage="contacted")
    s.faults.plan([{"id": "c", "point": "outbox.after_intent", "nth": 1, "kind": "crash"}])
    s.emit("fu", "follow_up_due", pid, {"step": 1})
    try:
        s.drain()
        raise AssertionError("expected a crash")
    except Crash:
        pass
    assert s.db.val("select state from outbox where key=?", f"send:{pid}:thread:follow-up-1") == "intent"
    return s


def test_opt_out_during_crash_stops_the_replayed_send(state):
    s = _crash_on_follow_up(state, "hiwot")
    inbound(s, "hiwot", "please stop emailing me, I am not the right person")   # webhook waits, process is down
    s.close()
    s = restart(state)
    assert sent_to(s, "hiwot") == []
    assert s.memory.suppressed("hiwot@tidewaterapps.example")
    assert s.db.val("select state from outbox where key='send:hiwot:thread:follow-up-1'") == "cancelled"


def test_any_reply_during_crash_stops_a_replayed_follow_up(state):
    s = _crash_on_follow_up(state, "kofi")
    inbound(s, "kofi", "Thanks, this is relevant. Could we have a call?")
    s.close()
    s = restart(state)
    assert sent_to(s, "kofi") == []
    assert s.db.val("select state from outbox where key='send:kofi:thread:follow-up-1'") == "cancelled"


# 2. claims are checked in the draft text, not only in the declared list
def _send(s, pid, body, claims):
    s.backend = ScriptedBackend({"conversation": [{"tool": "send_email", "args": {
        "to_person_id": pid, "subject": "Re", "product_id": "delivery-harness", "body": body, "claims": claims}}]})
    inbound(s, pid, "Tell me more.")
    s.intake()
    s.drain()
    acts = [a for t in s.db.all("select actions from traces where agent='conversation'") for a in json.loads(t["actions"])]
    return acts


def test_unbacked_claim_in_the_text_is_refused(sysm):
    s = sysm
    qualify(s, "ines", stage="contacted")
    acts = _send(s, "ines", "We guarantee zero production defects and deliver every change in one hour.", [])
    assert sent_to(s, "ines") == []
    assert any(a.get("decision") == "refused" and a["rule"] == "R3" for a in acts)


def test_declared_claim_must_match_the_text(sysm):
    s = sysm
    qualify(s, "ines", stage="contacted")
    acts = _send(s, "ines", "Our harness is the fastest on the market. [ev-releases]",
                 [{"text": "fastest", "evidence_id": "ev-releases"}])
    assert sent_to(s, "ines") == []
    assert any(a.get("decision") == "refused" and a["rule"] == "R3" for a in acts)


def test_backed_claim_and_plain_text_still_pass(sysm):
    s = sysm
    qualify(s, "ines", stage="contacted")
    body = ("Thanks Ines. In one week the harness released 13 versions across 6 products, each tied to a commit "
            "and a ledger row [ev-releases]. I have booked a 20 minute call on Tuesday at 14:00 UTC. "
            "It cannot run inside your own cloud account.")
    _send(s, "ines", body, [{"text": "released 13 versions", "evidence_id": "ev-releases"}])
    assert len(sent_to(s, "ines")) == 1


# 3. backend errors and unparseable output do not lose the event
class Flaky(StubBackend):
    def __init__(self, fail_times):
        self.fail_times, self.calls = fail_times, 0

    def complete(self, step):
        self.calls += 1
        if self.calls <= self.fail_times:
            return ModelResult("", "flaky", "flaky", error="claude exited 1: overloaded") if self.calls % 2 else \
                ModelResult("Sorry, here is my answer in prose.", "flaky", "flaky")
        return super().complete(step)


def _reply_event(s, pid="ines"):
    qualify(s, pid, stage="contacted")
    inbound(s, pid, "Thanks, this is relevant to us. Could we have a call?")
    s.intake()
    return s.db.val("select id from events where kind='reply_received'")


def test_failed_model_call_is_retried_then_succeeds(state):
    s = make_system(state, backend=Flaky(2))
    eid = _reply_event(s)
    s.drain()
    assert s.db.val("select state from events where id=?", eid) == "pending"
    for _ in range(4):
        s.clock.set(s.db.val("select due_at from events where id=?", eid))
        s.drain()
    assert s.db.val("select state from events where id=?", eid) == "done"
    assert s.db.val("select count(*) from calls where person_id='ines'") == 1
    assert len(sent_to(s, "ines")) == 1


def test_model_that_always_fails_ends_with_the_owner(state):
    s = make_system(state, backend=Flaky(99))
    eid = _reply_event(s)
    for _ in range(6):
        s.drain()
        due = s.db.val("select due_at from events where id=? and state='pending'", eid)
        if due:
            s.clock.set(due)
    assert s.db.val("select state from events where id=?", eid) == "failed"
    notes = [n["text"] for n in s.db.all("select text from notifications where kind='needs_owner'")]
    assert any(eid in n for n in notes)
    assert any("failed" in (t["note"] or "") for t in s.db.all("select note from traces where trigger=?", eid))


# 4. an owner decision and its event land together
def test_crash_between_approval_and_its_event(state):
    s = make_system(state)
    qualify(s, "marco", stage="call_booked")
    inbound(s, "marco", "Let's start the pilot: fix 5 bugs. We would like 1 change a day.", key="p")
    s.intake()
    s.drain()
    s.faults.plan([{"id": "d", "point": "approval.after_update", "nth": 1, "kind": "crash"}])
    try:
        SimOwner(s, s.root / "market" / "owner_script.yaml").review()
        raise AssertionError("expected a crash")
    except Crash:
        pass
    s.close()
    s = restart(state)
    a = s.db.one("select * from approvals where kind='pilot_order'")
    ev = s.db.one("select * from events where kind='approval_decided'")
    assert (a["state"] == "pending" and ev is None) or (a["state"] == "approved" and ev is not None)
    SimOwner(s, s.root / "market" / "owner_script.yaml").review()
    s.drain()
    assert [o["order_id"] for o in s.frontdoor.orders()] == ["pilot:marco:1"]
