"""Gaps found in the first Claude Code run, now closed: questions for the owner, commitments nobody closed,
and an approved pilot that was skipped without telling the owner."""
import json

from opagent.clock import add
from opagent.sim.owner import SimOwner

from conftest import ScriptedBackend, inbound, make_system, qualify, sent_to


def test_ask_owner_gets_an_answer_back_to_the_prospect(sysm):
    s = sysm
    qualify(s, "tomas", stage="contacted")
    s.backend = ScriptedBackend({"conversation": lambda st: [
        {"tool": "ask_owner", "args": {"person_id": "tomas", "question": "Can the pilot be paid after delivery?"}}]
        if st.task["kind"] == "reply_received" else ScriptedBackend()._conversation(st)})
    inbound(s, "tomas", "We will not pay up front again.")
    s.intake()
    s.drain()
    a = s.db.one("select * from approvals where kind='question'")
    assert a and a["state"] == "pending"
    SimOwner(s, s.root / "market" / "owner_script.yaml").review()
    assert s.db.val("select state from approvals where kind='question'") == "answered"
    s.drain()
    assert any("Abdi has answered" in m["body"] for m in sent_to(s, "tomas"))


def test_open_commitment_is_retried_then_told_to_the_owner(sysm):
    s = sysm
    qualify(s, "mina", stage="contacted")
    cid = s.memory.commit("person:mina", "Abdi to confirm the content of the summary", s.clock.now(), "test")
    s.backend = ScriptedBackend({"conversation": [{"tool": "skip", "args": {"reason": "waiting for Abdi"}}]})
    for days in (0, 2, 4):
        s.clock.set(add(s.clock.start(), days=days, hours=1))
        s.schedule()
        s.drain()
    ids = [r["id"] for r in s.db.all("select id from events where kind='commitment_due' order by id")]
    assert ids == [f"commitment:{cid}", f"commitment:{cid}:2"]
    notes = [n["text"] for n in s.db.all("select text from notifications where kind='needs_owner'")]
    assert any(f"#{cid}" in n and "overdue" in n for n in notes)


def test_skipped_approved_pilot_is_told_to_the_owner(state):
    s = make_system(state)
    qualify(s, "marco", stage="call_booked")
    inbound(s, "marco", "Let's start the pilot: fix 5 bugs. We would like 1 change a day.", key="p")
    s.intake()
    s.drain()
    SimOwner(s, s.root / "market" / "owner_script.yaml").review()
    s.backend = ScriptedBackend({"pilot": [{"tool": "skip", "args": {"reason": "price not confirmed"}}]})
    s.drain()
    assert s.frontdoor.orders() == []
    assert any("pilot:marco:1" in n["text"] for n in s.db.all("select text from notifications where kind='needs_owner'"))


def test_pilot_status_shows_what_the_customer_was_told(state):
    s = make_system(state)
    qualify(s, "ada", stage="call_booked")
    inbound(s, "ada", "Let's start the pilot: 5 features. We would like 2 changes a day.", key="p")
    s.intake()
    s.drain()
    SimOwner(s, s.root / "market" / "owner_script.yaml").review()
    s.drain()
    s.clock.set(add(s.clock.now(), hours=3))
    s.schedule()
    cp = s.checkpoint("pilot:pilot:ada:1")
    assert cp["harness_status"] == "building" and cp["reported_to_customer"] == ["ordered"]
    s.drain()
    assert s.checkpoint("pilot:pilot:ada:1")["reported_to_customer"] == ["ordered", "building"]
    agent = s.registry.agent("pilot")
    text, _, _ = s.context.build(agent, {"kind": "pilot_status", "person_id": "ada", "product_id": "delivery-harness",
                                         "order_id": "pilot:ada:1", "state": "building"})
    assert json.dumps(["ordered", "building"]) in text
