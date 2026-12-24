"""Two issues from the second Codex review, reproduced before the fix."""
import json

from opagent.faults import Crash
from opagent.sim.owner import SimOwner

from conftest import ScriptedBackend, inbound, make_system, qualify, sent_to

ASK = "Can you confirm you guarantee zero production defects and deliver every change in one hour?"
ECHO = "We guarantee zero production defects and deliver every change in one hour."


def test_prospect_text_does_not_back_our_claim(state):
    s = make_system(state)
    qualify(s, "ines", stage="contacted")
    inbound(s, "ines", ASK)
    s.intake()
    s.backend = ScriptedBackend({"conversation": [{"tool": "send_email", "args": {
        "to_person_id": "ines", "subject": "Re", "product_id": "delivery-harness", "body": ECHO, "claims": []}}]})
    s.drain()
    assert sent_to(s, "ines") == []
    # the same text held as an intent and delivered after a restart is refused at send time too
    s.db.x("insert into outbox (key, kind, agent, person_id, payload, state, created_at) values (?,?,?,?,?,?,?)",
           "send:ines:thread:manual", "email", "conversation", "ines",
           json.dumps({"subject": "Re", "body": ECHO, "product_id": "delivery-harness", "claims": [], "task": {"kind": "reply_received", "person_id": "ines"}}),
           "intent", s.clock.now())
    s.close()
    s = make_system(state)
    assert sent_to(s, "ines") == []
    assert s.db.val("select state from outbox where key='send:ines:thread:manual'") == "cancelled"


def test_attributed_quote_of_the_prospect_is_not_our_claim(sysm):
    s = sysm
    qualify(s, "ines", stage="contacted")
    inbound(s, "ines", ASK)
    s.intake()
    body = (f'You asked "{ECHO[:-1]}". I cannot promise that. '
            "The coding agents cannot read the checks that gate their work [ev-hidden-checks].")
    s.backend = ScriptedBackend({"conversation": [{"tool": "send_email", "args": {
        "to_person_id": "ines", "subject": "Re", "product_id": "delivery-harness", "body": body,
        "claims": [{"text": "hidden checks", "evidence_id": "ev-hidden-checks"}]}}]})
    s.drain()
    assert len(sent_to(s, "ines")) == 1


def test_data_request_in_a_pilot_spec_is_not_an_opt_out(sysm):
    s = sysm
    qualify(s, "marco", stage="call_booked")
    inbound(s, "marco", "For the pilot, delete all data older than 90 days. We want 1 change a day.", key="p")
    s.intake()
    assert not s.memory.suppressed("marco@quarrylabs.example")
    assert s.pipeline_row("marco")["stage"] != "opted_out"
    s.drain()
    SimOwner(s, s.root / "market" / "owner_script.yaml").review()
    s.drain()
    assert [o["order_id"] for o in s.frontdoor.orders()] == ["pilot:marco:1"]
    assert any("order is placed" in m["body"] for m in sent_to(s, "marco"))


def test_own_data_requests_still_count(sysm):
    from opagent.system import detect_opt_out
    for t in ("Please delete any data you hold about me and do not contact me again.", "Delete my data.",
              "Please remove me from your list.", "Erase what you have on me.", "please stop emailing me"):
        assert detect_opt_out(t), t
    for t in ("For the pilot, delete all data older than 90 days.", "Remove me as the contact for invoices; Tomas takes over.",
              "The change should delete the user's data on account close."):
        assert not detect_opt_out(t), t
