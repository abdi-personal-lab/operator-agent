"""A local fake of the delivery harness front door, with the Factory contract v1 tool shapes.

submit_order is idempotent by order_id: the same order_id twice is one order and gets the first answer.
order_status returns state, stage and note, and the release once there is one.
An injected 'timeout' on submit_order stores the order and then raises TimeoutError, as a slow harness does.
advance() moves orders forward on the virtual clock: queued, building, released.
"""
import json

from ..clock import add


class FrontDoorTimeout(TimeoutError):
    pass


class FakeFrontDoor:
    def __init__(self, world, clock, faults=None):
        self.w, self.clock, self.faults = world, clock, faults

    def describe(self) -> dict:
        return {"contract_version": "1", "name": "delivery-harness (local fake)", "version": "0.1.0",
                "repo_url": "https://github.com/abdi-personal-lab/delivery-harness"}

    def submit_order(self, a: dict) -> dict:
        now = self.clock.now()
        order_id = a["order_id"]
        existing = self.w.one("select * from fd_orders where order_id=?", order_id)
        self.w.x("insert into fd_calls (tool, order_id, at, outcome) values ('submit_order', ?, ?, ?)",
                 order_id, now, "repeat" if existing else "new")
        if existing:
            return {"accepted": True, "product_id": existing["product_id"], "message": "new_product order accepted"}
        product_id = a.get("product_id") or f"pilot-{order_id.split(':')[1]}"
        self.w.x("insert into fd_orders (order_id, product_id, payload, state, created_at, updated_at, history) values (?,?,?,?,?,?,?)",
                 order_id, product_id, json.dumps(a), "queued", now, now, json.dumps([["queued", now]]))
        if self.faults and self.faults.hit("frontdoor.submit_order") == "timeout":
            raise FrontDoorTimeout("submit_order did not answer within 10 s")
        return {"accepted": True, "product_id": product_id, "message": "new_product order accepted"}

    def order_status(self, a: dict) -> dict:
        o = self.w.one("select * from fd_orders where order_id=?", a.get("order_id", ""))
        self.w.x("insert into fd_calls (tool, order_id, at, outcome) values ('order_status', ?, ?, ?)",
                 a.get("order_id", ""), self.clock.now(), o["state"] if o else "unknown")
        if not o:
            return {"state": "failed", "stage": "", "note": "unknown order_id"}
        out = {"state": o["state"], "stage": o["state"], "note": ""}
        if o["state"] == "released":
            out["release"] = {"version": "1.0.0", "notes": "pilot changes released"}
        return out

    def advance(self) -> list[tuple[str, str]]:
        """Move orders on. Returns (order_id, new_state) for each change."""
        now, changed = self.clock.now(), []
        for o in self.w.all("select * from fd_orders where state in ('queued', 'building')"):
            spec = json.loads(o["payload"])
            changes = int(spec.get("changes", 5))
            per_day = max(1, int(spec.get("changes_per_day", 1)))
            nxt = None
            if o["state"] == "queued" and now >= add(o["created_at"], hours=2):
                nxt = "building"
            elif o["state"] == "building" and now >= add(o["created_at"], days=-(-changes // per_day)):
                nxt = "released"
            if nxt:
                hist = json.loads(o["history"]) + [[nxt, now]]
                self.w.x("update fd_orders set state=?, updated_at=?, history=? where order_id=?", nxt, now, json.dumps(hist), o["order_id"])
                changed.append((o["order_id"], nxt))
        return changed

    def orders(self) -> list[dict]:
        return self.w.all("select * from fd_orders order by created_at")
