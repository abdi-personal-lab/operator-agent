"""The simulated owner. Follows market/owner_script.yaml on the virtual clock.

At each review time the owner reads the approvals queue and decides each item by the first rule that matches.
Timed events change the product registry (a new price) or the kill switch. Each event is applied once.
"""
import json
from pathlib import Path

import yaml


class SimOwner:
    def __init__(self, system, script_path: Path):
        self.s = system
        self.script = yaml.safe_load(Path(script_path).read_text())

    def _match(self, rule: dict, appr: dict) -> bool:
        m = rule.get("match") or {}
        payload = json.loads(appr["payload"])
        if "kind" in m and m["kind"] != appr["kind"]:
            return False
        if "changes_per_day_gt" in m and not int(payload.get("changes_per_day", 0)) > m["changes_per_day_gt"]:
            return False
        if "product" in m and m["product"] != payload.get("product_id"):
            return False
        return True

    def tick(self):
        now = self.s.clock.now()
        w = self.s.world
        for ev in self.script.get("events", []):
            if ev["at"] > now or w.one("select id from owner_log where id=?", ev["id"]):
                continue
            if ev["kind"] == "price_change":
                body = self.s.registry.set_price(ev["product"], ev["item"], ev["amount"], at=now, source=f"owner_script:{ev['id']}")
                text = f"{ev['product']} {ev['item']} price set to {ev['amount']} USD (version {body['version']})"
            elif ev["kind"] == "kill_switch":
                self.s.set_kill_switch(ev["state"] == "on", by=f"owner_script:{ev['id']}")
                text = f"kill switch {ev['state']}"
            else:
                text = f"unknown owner event {ev['kind']}"
            w.x("insert or ignore into owner_log (id, at, kind, text) values (?,?,?,?)", ev["id"], now, ev["kind"], text)
        if now[11:16] in self.script.get("review_times", []) or self.s.review_now:
            self.review()

    def review(self):
        now = self.s.clock.now()
        for a in self.s.db.all("select * from approvals where state='pending' order by requested_at, id"):
            rule = next(r for r in self.script["decisions"] if self._match(r, a))
            self.s.decide(a["id"], rule["decision"] == "approve", reason=rule.get("reason", ""), rule=rule["id"],
                          state="answered" if rule["decision"] == "answer" else None)
            self.s.world.x("insert or ignore into owner_log (id, at, kind, text) values (?,?,?,?)",
                           f"decision:{a['id']}", now, "decision", f"{rule['decision']} {a['kind']} for {a['subject']}: {rule.get('reason', '')}")
