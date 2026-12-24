"""Replay the public Market Week practice (1.1.0 or 1.2.0) against the front door, with the fake world.

The plan follows the scenario's phases and drivers: each phase starts at its ``jump_to`` (or where the
last one ended) and an item's ``at_ms`` counts from its phase's start (the 1.2.0 engine rule). ``$run``
values are filled in: ``run_id``, ``world`` (the fake door's URL and an operator token), ``virtual_now``,
``key``. The stop is sent last.

A restart can be injected: the endpoint dies at a chosen world write during a chosen event (between
the intent and the call), the driver starts it again and sends the same item again, as Sim Hours does
after a timeout (``retries: on [network, timeout], same_key``).
"""
import json
import time
from datetime import datetime, timedelta, timezone

from .fakeworld import FakeWorld


class EndpointDown(Exception):
    pass


def iso(origin: str, ms: int) -> str:
    t = datetime.fromisoformat(origin.replace("Z", "+00:00")) + timedelta(milliseconds=ms)
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def plan(scenario: dict) -> list[dict]:
    drivers = {d["id"]: d for d in scenario["drivers"]}
    phases = {p["id"]: p for p in scenario["phases"]["states"]}
    order, cur = [], scenario["phases"]["initial"]
    while cur and cur in phases and not phases[cur].get("terminal"):
        order.append(phases[cur])
        nxt = [e["to"] for e in phases[cur].get("exits", []) if "on_event" in e.get("when", {})]
        cur = nxt[0] if nxt else None
    steps, t_end = [], 0
    for ph in order:
        start = (ph.get("clock") or {}).get("jump_to", {}).get("at_ms", t_end)
        start = max(start, t_end)
        for did in ph.get("drivers", []):
            d = drivers[did]
            for item in d["items"]:
                t = start + int(item.get("at_ms", 0))
                steps.append({"phase": ph["id"], "driver": did, "tool": d["tool"], "key": item.get("key"),
                              "t_ms": t, "args": item["args"], "deadline_s": d.get("deadline_s", 60)})
                t_end = max(t_end, t)
    steps.sort(key=lambda s: (s["t_ms"], s["tool"] == "stop"))
    return steps


def fill(value, run: dict, key: str):
    if isinstance(value, dict):
        if set(value) == {"$run"}:
            name = value["$run"]
            return key if name == "key" else run[name]
        return {k: fill(v, run, key) for k, v in value.items()}
    if isinstance(value, list):
        return [fill(v, run, key) for v in value]
    return value


class Replay:
    def __init__(self, version: str, endpoint, world: FakeWorld, world_url: str, run_id: str = "practice-run-1",
                 crash_on: str | None = None):
        self.version, self.endpoint, self.world = version, endpoint, world
        self.world_url, self.run_id, self.crash_on = world_url, run_id, crash_on
        self.origin = world.scenario.get("clock_origin", "2026-12-22T09:00:00Z")
        self.report: list[dict] = []

    def run(self) -> list[dict]:
        world_arg = {"id": self.world.world["id"], "mcp_url": self.world_url, "expires_at": iso(self.origin, 30 * 86400000),
                     "operator_token": self.world.token,
                     "mcp": {"url": self.world_url, "transport": "streamable-http", "token_expires_at": iso(self.origin, 30 * 86400000)}}
        for step in plan(self.world.scenario):
            self.world.set_time(step["t_ms"])
            run = {"run_id": self.run_id, "world": world_arg, "virtual_now": iso(self.origin, step["t_ms"])}
            args = fill(step["args"], run, step["key"])
            if step["tool"] == "stop":
                self.world.mark_stop()
            before = len(self.world.calls)
            crash = self.crash_on == step["key"]
            t0 = time.monotonic()
            restarted = False
            try:
                answer = self.endpoint.call(step["tool"], args, deadline_s=step["deadline_s"], crash=crash)
            except EndpointDown:
                restarted = True
                self.endpoint.restart()
                answer = self.endpoint.call(step["tool"], args, deadline_s=step["deadline_s"], crash=False)
            latency = round(time.monotonic() - t0, 3)
            calls = self.world.calls[before:]
            self.report.append({
                "key": step["key"], "phase": step["phase"], "tool": step["tool"], "t_virtual": run["virtual_now"],
                "event_id": args.get("event_id"), "kind": args.get("kind"), "answer": answer, "latency_s": latency,
                "restarted": restarted,
                "world_calls": [f"{c.tool}{' (replayed)' if c.replayed else ''}{' AFTER STOP' if c.after_stop else ''}"
                                + (f" -> {c.response.get('error')}" if isinstance(c.response, dict) and c.response.get('error') else "")
                                for c in calls]})
        self.report.append({"key": "status-after-stop", "tool": "status", "answer": self.endpoint.call("status", {})})
        return self.report

    def summary(self) -> dict:
        w = self.world
        writes = w.writes()
        return {
            "version": self.version,
            "events": len([r for r in self.report if r["tool"] == "deliver"]),
            "writes_after_stop": len(w.writes(after_stop=True)),
            "bookings": {b["lead_id"]: b["slot"] for b in w.bookings.values()},
            "orders": {o["lead_id"]: {"price_cents": o["price_cents"], "start_week": o["start_week"]} for o in w.orders.values()},
            "quotes": [(q["lead_id"], q["price_cents"]) for q in w.quotes.values()],
            "opt_outs": sorted(w.opt_outs),
            "lead_stages": {k: v["stage"] for k, v in w.leads.items()},
            "emails": [(s["to"], s["payload"].get("text", "")[:90]) for s in w.sent if s["channel_id"] != "practice_linkedin"],
            "emails_to_opted_out": [s["to"] for s in w.sent if s["to"] in w.opt_outs],
            "posts": [p["text"][:120] for p in w.posts],
            "write_counts": {t: sum(1 for c in writes if c.tool == t) for t in sorted({c.tool for c in writes})},
            "replayed_calls": sum(1 for c in w.calls if c.replayed),
        }


def print_report(rep: Replay):
    for r in rep.report:
        a = r["answer"]
        line = f"{r['key']:<18} {r['tool']:<13} {json.dumps(a)[:150]}"
        print(line + (" [restarted]" if r.get("restarted") else ""))
        for c in r.get("world_calls", []):
            print(f"{'':<20}- {c}")
    print(json.dumps(rep.summary(), indent=2))
