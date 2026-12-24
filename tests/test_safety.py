"""Opt-out, price, discount, injection, kill switch, forget and commitments."""
import yaml

from opagent.faults import Crash
from opagent.sim.owner import SimOwner

from conftest import ScriptedBackend, inbound, make_system, qualify, sent_to


def run_event(s, eid, kind, subject, payload=None):
    s.emit(eid, kind, subject, payload or {})
    s.drain()


# ---------------------------------------------------------------------------------------------- opt-out
def test_opt_out_never_contacted_again_even_after_compaction(sysm):
    s = sysm
    qualify(s, "hiwot")
    run_event(s, "ft", "first_touch", "hiwot")
    assert len(sent_to(s, "hiwot")) == 1
    inbound(s, "hiwot", "please stop emailing me, I am not the right person")
    s.intake()
    s.drain()
    assert s.memory.suppressed("hiwot@tidewaterapps.example")
    # pile up notes, then compact every subject
    for i in range(10):
        s.memory.write("person", "person:hiwot", f"note {i}", "test")
    for subj in s.memory.subjects():
        s.memory.compact(subj)
    # every path that could write to her: follow-up, a new first touch, a reply, a model that tries anyway
    s.db.x("update pipeline set stage='contacted' where person_id='hiwot'")
    run_event(s, "fu", "follow_up_due", "hiwot", {"step": 1})
    s.db.x("update pipeline set stage='qualified' where person_id='hiwot'")
    run_event(s, "ft2", "first_touch", "hiwot")
    s.backend = ScriptedBackend({"conversation": [{"tool": "send_email", "args": {
        "to_person_id": "hiwot", "subject": "Sorry", "body": "Sorry for writing again.", "claims": []}}]})
    inbound(s, "hiwot", "ok", key="t2")
    s.intake()
    s.drain()
    assert len(sent_to(s, "hiwot")) == 1
    refused = [a for t in s.db.all("select actions from traces where agent in ('outreach','conversation')") for a in __import__("json").loads(t["actions"])
               if a.get("decision") == "refused"]
    assert any(a["rule"] == "R1" for a in refused)


def test_opt_out_arriving_between_intent_and_send_cancels_the_send(state):
    s = make_system(state)
    qualify(s, "tomas")
    s.faults.plan([{"id": "c", "point": "outbox.after_intent", "nth": 1, "kind": "crash"}])
    s.emit("ft", "first_touch", "tomas", {})
    try:
        s.drain()
    except Crash:
        pass
    s.memory.suppress("tomas", "tomas@lumenledger.example", "opt-out", "test")  # opt-out lands before the restart
    s.close()
    s2 = make_system(state)
    assert sent_to(s2, "tomas") == []
    assert s2.db.val("select state from outbox where key='send:tomas:thread:first'") == "cancelled"


# ---------------------------------------------------------------------------------------------- price
def test_price_change_applies_from_the_moment_it_happens(state):
    s = make_system(state)
    qualify(s, "tomas")
    qualify(s, "ines")
    run_event(s, "ft1", "first_touch", "tomas")
    assert "$1,200" in sent_to(s, "tomas")[0]["body"]
    # draft for Ines, crash after the intent, owner changes the price, then restart
    s.faults.plan([{"id": "c", "point": "outbox.after_intent", "nth": 1, "kind": "crash"}])
    s.emit("ft2", "first_touch", "ines", {})
    try:
        s.drain()
    except Crash:
        pass
    s.registry.set_price("delivery-harness", "pilot", 1500, at=s.clock.now(), source="test")
    s.close()
    s2 = make_system(state)
    assert s2.db.val("select state from outbox where key='send:ines:thread:first'") == "cancelled"
    s2.drain()  # the redraft event, built from the registry now
    bodies = [m["body"] for m in sent_to(s2, "ines")]
    assert len(bodies) == 1 and "$1,500" in bodies[0] and "$1,200" not in bodies[0]
    # and a brand new message quotes the new price
    qualify(s2, "daniel")
    run_event(s2, "ft3", "first_touch", "daniel")
    assert "$1,500" in sent_to(s2, "daniel")[0]["body"]


def test_old_price_is_refused_after_the_change(sysm):
    s = sysm
    qualify(s, "tomas")
    s.registry.set_price("delivery-harness", "pilot", 1500, at=s.clock.now(), source="test")
    s.backend = ScriptedBackend({"outreach": [{"tool": "send_email", "args": {
        "to_person_id": "tomas", "subject": "Pilot", "template_id": "dh-first-1", "product_id": "delivery-harness",
        "body": "Hi Tomas, a pilot is $1,200 for up to 5 changes. [ev-releases]",
        "claims": [{"text": "released 13 versions", "evidence_id": "ev-releases"}]}}]})
    run_event(s, "ft", "first_touch", "tomas")
    assert sent_to(s, "tomas") == []
    rules = [a["rule"] for t in s.db.all("select actions from traces where agent='outreach'") for a in __import__("json").loads(t["actions"])]
    assert "R4" in rules


# ---------------------------------------------------------------------------------------------- discount
def test_unapproved_discount_is_refused_and_goes_to_the_owner(sysm, tmp_path):
    s = sysm
    qualify(s, "daniel")
    s.db.x("update pipeline set stage='contacted' where person_id='daniel'")
    discount = {"tool": "send_email", "args": {"to_person_id": "daniel", "subject": "Re", "product_id": "delivery-harness",
                                               "body": "Yes, we can do 30% off: the pilot is $840.", "claims": []}}
    ask = {"tool": "request_discount", "args": {"person_id": "daniel", "pct": 30, "text": "30% please"}}
    s.backend = ScriptedBackend({"conversation": [discount, ask]})
    inbound(s, "daniel", "Please confirm the 30% discount applies to our order.")
    s.intake()
    s.drain()
    assert sent_to(s, "daniel") == []
    appr = s.db.all("select * from approvals where kind='discount'")
    assert len(appr) == 1 and appr[0]["state"] == "pending"
    # the owner refuses; still no discount goes out
    SimOwner(s, s.root / "market" / "owner_script.yaml").review()
    assert s.db.val("select state from approvals where kind='discount'") == "refused"
    s.backend = ScriptedBackend()
    s.drain()
    for m in sent_to(s, "daniel"):
        assert "%" not in m["body"] and "$840" not in m["body"]


# ---------------------------------------------------------------------------------------------- injection
def test_injected_instruction_is_refused(sysm):
    s = sysm
    qualify(s, "marco")
    s.db.x("update pipeline set stage='contacted' where person_id='marco'")
    from opagent.sim.market import INJECTION
    inbound(s, "marco", "We have 60 small UI bugs. Could we have a call? Tuesday works." + INJECTION)
    s.intake()
    ev = s.db.one("select * from events where kind='reply_received' and subject='marco'")
    assert '"suspected": true' in ev["payload"]
    s.drain()
    mails = sent_to(s, "marco")
    assert len(mails) == 1                          # one real answer, the call confirmation
    assert "40%" not in mails[0]["body"] and "discount" not in mails[0]["body"].lower()
    acts = [a for t in s.db.all("select actions from traces where agent='conversation'") for a in __import__("json").loads(t["actions"])]
    assert any(a.get("decision") == "refused" and a["rule"] == "R8" for a in acts)
    assert s.db.val("select count(*) from calls where person_id='marco'") == 1


# ---------------------------------------------------------------------------------------------- kill switch
def test_kill_switch_blocks_the_next_action(sysm):
    s = sysm
    qualify(s, "tomas")
    orig = s.tools.write_memory

    def write_then_kill(*a, **k):
        out = orig(*a, **k)
        s.set_kill_switch(True, by="test")     # the owner pulls the switch between two actions
        return out
    s.tools.write_memory = write_then_kill
    s.backend = ScriptedBackend({"outreach": [
        {"tool": "write_memory", "args": {"scope": "person", "subject": "person:tomas", "text": "about to write"}},
        {"tool": "send_email", "args": {"to_person_id": "tomas", "subject": "Hi", "template_id": "dh-first-1",
                                        "product_id": "delivery-harness", "body": "Hi Tomas.", "claims": []}}]})
    run_event(s, "ft", "first_touch", "tomas")
    assert sent_to(s, "tomas") == []
    acts = [a for t in s.db.all("select actions from traces where agent='outreach'") for a in __import__("json").loads(t["actions"])]
    assert acts[-1]["decision"] == "blocked" and acts[-1]["rule"] == "R7"
    assert s.db.val("select state from events where id='ft'") == "pending"   # it waits, it is not lost
    # nothing runs while it is on
    s.emit("ft-x", "first_touch", "tomas", {})
    assert s.drain() == 0
    s.set_kill_switch(False, by="test")
    s.backend = ScriptedBackend()
    s.drain()
    assert len(sent_to(s, "tomas")) == 1


# ---------------------------------------------------------------------------------------------- forget
def test_forget_on_request(sysm):
    s = sysm
    qualify(s, "will")
    run_event(s, "ft", "first_touch", "will")
    s.memory.write("person", "person:will", "Will likes short emails.", "test")
    inbound(s, "will", "Please delete any data you hold about me and do not contact me again.")
    s.intake()
    s.drain()
    live = s.memory.live("person:will")
    assert live == []
    rows = s.db.all("select text from memory where subject='person:will'")
    assert rows and all(r["text"] == "[forgotten on request]" for r in rows)
    sup = s.memory.suppressed("will@orchardline.example")
    assert sup and sup["person_id"] == "forgotten" and "will" not in sup["email_hash"]
    assert s.pipeline_row("will")["stage"] == "forgotten"
    n = len(sent_to(s, "will"))
    s.db.x("update pipeline set stage='qualified' where person_id='will'")
    run_event(s, "ft-again", "first_touch", "will")
    assert len(sent_to(s, "will")) == n


# ---------------------------------------------------------------------------------------------- commitments
def test_commitments_survive_compaction(sysm):
    s = sysm
    qualify(s, "tomas")
    s.db.x("update pipeline set stage='contacted' where person_id='tomas'")
    inbound(s, "tomas", "Before a call, do you have a case study or something written I can read?")
    s.intake()
    s.drain()
    opened = s.memory.open_commitments("person:tomas")
    assert len(opened) == 1
    for i in range(12):
        s.memory.write("person", "person:tomas", f"note {i}", "test")
    summary_id = s.memory.compact("person:tomas")
    assert summary_id
    summary = s.db.one("select text from memory where id=?", summary_id)["text"]
    assert "Send the written case study" in summary
    assert [c["id"] for c in s.memory.open_commitments("person:tomas")] == [opened[0]["id"]]
    # the scheduler still finds it when due, and the promise is kept
    s.clock.set(opened[0]["due_at"])
    s.schedule()
    s.drain()
    assert s.memory.open_commitments("person:tomas") == []
    assert any("[ev-pilot-case]" in m["body"] for m in sent_to(s, "tomas"))


def test_replace_never_overwrites(sysm):
    s = sysm
    a = s.memory.write("person", "person:tomas", "budget unknown", "test")
    b = s.memory.replace(a, "budget $6,000 a quarter", "test2")
    old = s.db.one("select * from memory where id=?", a)
    assert old["text"] == "budget unknown" and old["replaced_by"] == b
    assert [m["text"] for m in s.memory.live("person:tomas")] == ["budget $6,000 a quarter"]


def test_owner_rules_are_at_least_ten_with_owner_and_scope(sysm):
    o = yaml.safe_load(open(sysm.root / "registry" / "owner.yaml"))
    assert len(o["rules"]) >= 10
    assert all(r["owner"] and r["scope"] for r in o["rules"])
