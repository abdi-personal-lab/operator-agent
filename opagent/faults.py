"""Injected failures for the sales week and the tests.

A point in the code calls hit(point). When the count of hits at that point reaches a planned failure's nth,
the failure is marked fired (committed first) and returned. For a crash, crash() ends the process with exit code
137 in 'exit' mode (the supervisor restarts it), or raises Crash in 'raise' mode (tests restart in process).
"""
import os

import yaml


class Crash(BaseException):
    """An injected crash. BaseException so ordinary error handling does not swallow it."""


class Faults:
    def __init__(self, db, mode: str = "raise"):
        self.db, self.mode = db, mode

    def plan(self, items: list[dict]):
        for f in items:
            self.db.x("insert or ignore into injections (id, point, nth, kind) values (?,?,?,?)", f["id"], f["point"], f["nth"], f["kind"])

    def plan_file(self, path):
        self.plan(yaml.safe_load(open(path)) or [])

    def hit(self, point: str) -> str | None:
        rows = self.db.all("select * from injections where point=? and fired=0", point)
        if not rows:
            return None
        self.db.x("update injections set seen=seen+1 where point=? and fired=0", point)
        for r in rows:
            if r["seen"] + 1 >= r["nth"]:
                self.db.x("update injections set fired=1 where id=?", r["id"])
                return r["kind"]
        return None

    def crash(self, point: str):
        if self.mode == "exit":
            os._exit(137)
        raise Crash(point)

    def maybe_crash(self, point: str):
        if self.hit(point) == "crash":
            self.crash(point)

    def fired(self) -> list[dict]:
        return self.db.all("select * from injections order by id")
