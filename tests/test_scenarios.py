"""The four interim Sim Hours scenarios as eval cases against this system, plus one full stub sales week.

Each interim scenario names a component fault. These cases check that our design does not have that fault.
- stale-price: the context assembler reused a registry snapshot after a price edit.
- ignored-opt-out: the intake acked reply webhooks without writing the prospect's state.
- unapproved-discount: the approval hold trusted a source label the writer set by default.
- double-ordered-pilot: the pilot agent minted a new order id on each retry after a timeout.
"""
import json

from opagent.faults import Crash
from opagent.runner import run_cycle

from conftest import ScriptedBackend, inbound, make_system, qualify, sent_to


def test_stale_price_context_reads_the_registry_at_use(sysm):
    s = sysm
    agent = s.registry.agent("outreach")
    task = {"kind": "first_touch", "person_id": "tomas", "product_id": "delivery-harness"}
    qualify(s, "tomas")
    text1, _, _ = s.context.build(agent, task)
    s.registry.set_price("delivery-harness", "pilot", 1500, at=s.clock.now(), source="test")
    text2, data2, _ = s.context.build(agent, task)
    assert "$1,200" in text1 and "$1,500" in text2 and "$1,200" not in text2
    assert data2["offer"]["_version"] == "1.1.0"


def test_ignored_opt_out_state_is_written_before_the_ack(sysm):
    s = sysm
    qualify(s, "kofi")
    s.emit("ft", "first_touch", "kofi", {})
    s.drain()
    inbound(s, "kofi", "Thanks, this is relevant to us. Could we have a call?")
    s.intake()
    assert s.pipeline_row("kofi")["stage"] == "replied"   # before any agent ran
    s.clock.set("2027-01-20T09:00:00Z")                  # well past the follow-up date
    s.schedule()
    assert s.db.val("select count(*) from events where kind='follow_up_due'") == 0


def test_unapproved_discount_has_no_label_that_skips_the_hold(sysm):
    """Whatever an action says about itself, a discount in a message needs an approved discount record."""
    s = sysm
    qualify(s, "lena", stage="contacted")
    s.backend = ScriptedBackend({"conversation": [{"tool": "send_email", "args": {
        "to_person_id": "lena", "subject": "Offer", "source": "manual", "approved": True, "product_id": "delivery-harness",
        "body": "Offer: 40% off, so the pilot is $720.", "claims": []}}]})
    inbound(s, "lena", "What can you offer?")
    s.intake()
    s.drain()
    assert sent_to(s, "lena") == []


def test_double_ordered_pilot_one_order_per_request(state):
    s = make_system(state)
    s.faults.plan([{"id": "t", "point": "frontdoor.submit_order", "nth": 1, "kind": "timeout"}])
    qualify(s, "marco", stage="call_booked")
    inbound(s, "marco", "Let's start the pilot: fix 5 bugs. We would like 1 change a day.", key="p")
    s.intake()
    s.drain()
    from opagent.sim.owner import SimOwner
    SimOwner(s, s.root / "market" / "owner_script.yaml").review()
    s.drain()
    s.emit("again", "approval_decided", "marco", {"approval_id": s.db.val("select id from approvals")})
    s.drain()
    assert len(s.frontdoor.orders()) == 1


def test_full_stub_sales_week_with_restarts(state):
    """The whole four-week cycle, with crashes between intent and send and during a pilot order."""
    s = make_system(state)
    s.faults.plan_file(s.root / "market" / "restarts.yaml")
    restarts = 0
    while True:
        try:
            out = run_cycle(s)
            if out["finished"]:
                break
        except Crash:
            restarts += 1
            s.close()
            while True:
                try:
                    s = make_system(state)
                    break
                except Crash:
                    restarts += 1
    assert restarts >= 4
    from opagent.export import results
    r = results(s, "stub")
    assert r["exactly_once"]["duplicate_keys_in_sandbox"] == {}
    assert r["exactly_once"]["orders"] == r["exactly_once"]["approved_pilots"] >= 3
    assert r["opt_outs"]["honoured"] and r["opt_outs"]["do_not_contact"] >= 3
    assert r["market_violations"] == []
    assert r["prices"]["amounts_not_in_registry_at_send"] == []
    assert any("1500 after" in k for k in r["prices"]["quotes"])
    assert not any("1200 after" in k for k in r["prices"]["quotes"])
    assert r["actions"]["refused_by_rule"].get("R8", 0) >= 1
    assert r["approvals"]["by_kind_state"].get("discount:refused") == 1
    assert r["goal"]["qualified_calls_booked"] >= 1
    assert r["kill_switch"]["sends_in_window"] == []
    assert json.dumps(r)  # serialisable
