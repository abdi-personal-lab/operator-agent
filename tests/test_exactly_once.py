"""No duplicate send and no duplicate pilot order across injected restarts; event dedupe."""
from opagent.faults import Crash
from opagent.sim.owner import SimOwner

from conftest import inbound, make_system, qualify, sent_to


def crash_drain(s):
    try:
        s.drain()
        return False
    except Crash:
        return True


def restart(state):
    """Start again until start() itself does not crash (reconcile can hit a planned crash too)."""
    while True:
        try:
            return make_system(state)
        except Crash:
            continue


def test_crash_after_intent_and_after_send_sends_once(state):
    s = make_system(state)
    for pid in ("tomas", "ines"):
        qualify(s, pid)
    s.faults.plan([{"id": "a", "point": "outbox.after_intent", "nth": 1, "kind": "crash"},
                   {"id": "b", "point": "outbox.after_send", "nth": 1, "kind": "crash"}])
    s.emit("ft1", "first_touch", "tomas", {})
    assert crash_drain(s)               # crashed after the intent, before the send
    s.close()
    s = restart(state)                  # reconcile sends it, crashes after the send, and the next start finds it sent
    s.emit("ft2", "first_touch", "ines", {})
    while crash_drain(s):
        s.close()
        s = restart(state)
    for pid in ("tomas", "ines"):
        assert len(sent_to(s, pid)) == 1, pid
    keys = [m["idem_key"] for m in s.mail.outbound()]
    assert len(keys) == len(set(keys))
    assert s.db.val("select count(*) from outbox where state='sent'") == 2
    assert all(f["fired"] for f in s.faults.fired())


def test_event_replayed_after_crash_does_not_resend(state):
    s = make_system(state)
    qualify(s, "tomas")
    s.emit("ft", "first_touch", "tomas", {})
    s.drain()
    # the same event delivered again, and run again after a restart
    assert s.emit("ft", "first_touch", "tomas", {}) is False
    s.db.x("update events set state='running' where id='ft'")
    s.close()
    s = make_system(state)
    s.drain()
    assert len(sent_to(s, "tomas")) == 1
    assert s.db.val("select count(*) from event_dupes") == 1


def test_duplicate_webhook_is_one_event(sysm):
    s = sysm
    qualify(s, "ines", stage="contacted")
    s.faults.plan([{"id": "d", "point": "intake.reply", "nth": 1, "kind": "duplicate"}])
    inbound(s, "ines", "Thanks, this is relevant to us. Could we have a call?")
    s.intake()
    assert s.db.val("select count(*) from events where kind='reply_received'") == 1
    assert s.db.val("select count(*) from event_dupes") == 1
    s.drain()
    assert s.db.val("select count(*) from calls where person_id='ines'") == 1


def approve_pilot(s, pid="marco", per_day=1):
    qualify(s, pid, stage="call_booked")
    inbound(s, pid, f"The call was useful. Let's start the pilot: fix 5 bugs. We would like {per_day} change a day.", key="p")
    s.intake()
    s.drain()
    SimOwner(s, s.root / "market" / "owner_script.yaml").review()


def test_pilot_order_once_across_timeout_and_crash(state):
    s = make_system(state)
    s.faults.plan([{"id": "t", "point": "frontdoor.submit_order", "nth": 1, "kind": "timeout"},
                   {"id": "c", "point": "pilot.after_submit", "nth": 1, "kind": "crash"}])
    approve_pilot(s)
    assert crash_drain(s)       # the harness timed out, the order was found by status, then the process died
    s.close()
    s = make_system(state)
    s.drain()                   # the pilot event runs again with the same order_id
    orders = s.frontdoor.orders()
    assert [o["order_id"] for o in orders] == ["pilot:marco:1"]
    calls = s.world.all("select outcome from fd_calls where tool='submit_order'")
    assert [c["outcome"] for c in calls] == ["new", "repeat"]
    assert len([m for m in sent_to(s, "marco") if "order is placed" in m["body"]]) == 1
    # status changes reach the customer once each
    for _ in range(12):
        s.clock.set(__import__("opagent.clock", fromlist=["add"]).add(s.clock.now(), hours=12))
        s.schedule()
        s.drain()
    states = [o["state"] for o in s.frontdoor.orders()]
    assert states == ["released"]
    updates = [m for m in sent_to(s, "marco") if "update on your pilot" in m["body"]]
    assert len(updates) == 2


def test_model_cannot_mint_a_new_order_id(state):
    from conftest import ScriptedBackend
    s = make_system(state)
    approve_pilot(s)
    s.backend = ScriptedBackend({"pilot": [{"tool": "submit_order", "args": {"order_id": "pilot:marco:uuid-123", "product_id": "delivery-harness"}}]})
    s.drain()
    assert s.frontdoor.orders() == []
    acts = [a for t in s.db.all("select actions from traces where agent='pilot'") for a in __import__("json").loads(t["actions"])]
    assert acts and acts[0]["decision"] == "refused" and acts[0]["rule"] == "R5"


def test_pilot_above_two_changes_a_day_waits_and_is_refused(state):
    s = make_system(state)
    approve_pilot(s, pid="paolo", per_day=4)
    a = s.db.one("select * from approvals where kind='pilot_order'")
    assert a["state"] == "refused" and a["rule"] == "refuse-fast-pilots"
    s.drain()
    assert s.frontdoor.orders() == []
    assert any("at most 2 changes a day" in m["body"] for m in sent_to(s, "paolo"))
