"""The outbox: every message is sent exactly once.

The key comes from facts (send:<person>:<thread>:<step>), never from a random id or the model. The order is:
1. record the intent (committed), 2. check the rules again at send time (opt-out, kill switch, the price in the
registry now), 3. hand the message to the mail sandbox, 4. record it as sent.
A crash between 1 and 4 leaves an intent. On start, reconcile() asks the sandbox for each intent's key before any
retry: found means it was sent (mark it), not found means send it now, after the same send-time check.
"""
import json


class Outbox:
    def __init__(self, system):
        self.s = system

    def send(self, key: str, agent_id: str, person_id: str, msg: dict) -> dict:
        s = self.s
        row = s.db.one("select * from outbox where key=?", key)
        if row and row["state"] in ("sent", "cancelled"):
            return {"key": key, "state": row["state"], "repeat": True}
        if not row:
            s.db.x("insert into outbox (key, kind, agent, person_id, payload, state, created_at) values (?,?,?,?,?,?,?)",
                   key, msg.get("kind", "email"), agent_id, person_id, json.dumps(msg), "intent", s.clock.now())
        s.faults.maybe_crash("outbox.after_intent")
        return self._deliver(key)

    def _deliver(self, key: str) -> dict:
        s = self.s
        row = s.db.one("select * from outbox where key=?", key)
        msg = json.loads(row["payload"])
        found = s.mail.find_by_key(key)
        if found:  # it went out before a crash: record it, do not send again
            return self._mark_sent(key, found[0]["msg_id"], msg, note="found in sandbox on reconcile")
        if s.kill_switch_on():
            s.db.x("update outbox set note=? where key=?", "held: kill switch on", key)
            return {"key": key, "state": "held", "reason": "kill switch"}
        task = msg.get("task") or {}
        if task.get("kind") == "follow_up_due" and s.has_replied(row["person_id"]):  # they wrote back after the draft
            s.db.x("update outbox set state='cancelled', done_at=?, note=? where key=?", s.clock.now(), "R11: replied before the send", key)
            return {"key": key, "state": "cancelled", "reason": "person replied", "rule": "R11"}
        d = s.policy.send_checks(row["person_id"], msg["body"], msg.get("product_id"), msg.get("task") or {}, msg.get("claims"), None, at_send=True)
        if not d.allowed:
            s.db.x("update outbox set state='cancelled', done_at=?, note=? where key=?", s.clock.now(), f"{d.rule}: {d.reason}", key)
            s.trace_note(row["agent"], f"send-time check cancelled {key}: {d.rule} {d.reason}")
            if d.rule == "R4":  # the price changed after drafting: write it again from the registry now
                s.emit(f"redraft:{key}", "redraft", row["person_id"], {"key": key, "orig": msg.get("task")}, source="outbox")
            return {"key": key, "state": "cancelled", "reason": d.reason, "rule": d.rule}
        s.db.x("update outbox set attempts=attempts+1 where key=?", key)
        person = s.person(row["person_id"])
        msg_id = s.mail.send(key, s.from_addr, person["email"], row["person_id"], msg["subject"], msg["body"],
                             f"thread:{row['person_id']}", msg.get("in_reply_to"))
        s.faults.maybe_crash("outbox.after_send")
        return self._mark_sent(key, msg_id, msg)

    def _mark_sent(self, key: str, msg_id: str, msg: dict, note: str = "") -> dict:
        s = self.s
        with s.db.tx():
            changed = s.db.x("update outbox set state='sent', done_at=?, note=? where key=? and state!='sent'",
                             s.clock.now(), (note + f" msg {msg_id}").strip(), key).rowcount
            if changed:
                s.after_send(msg, key)
        return {"key": key, "state": "sent", "msg_id": msg_id}

    def reconcile(self) -> list[dict]:
        out = []
        for row in self.s.db.all("select key from outbox where state='intent' order by created_at"):
            out.append(self._deliver(row["key"]))
        return out
