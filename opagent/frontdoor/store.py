"""Front door state in the operator's SQLite file (``state/.../operator.db``, WAL).

Tables (all keyed by the run, so several Sim Hours runs share one file):

- ``fd_sessions``: one row per ``start_session`` run_id, with the first answer, what the session
  learned from the world, and the stop flag. The stop flag is written before ``stop`` answers.
- ``fd_events``: one row per ``deliver`` event_id: the facts it was decided with, its state and the
  first answer. A repeat gets that answer.
- ``fd_writes``: the outbox. One row per world write, keyed by its idempotency key: intent before the
  call, done (with the world's answer) after. A replay of a done write makes no call.
- ``fd_messages``: relay message ids and their answers (the relay hands an item out again after a crash).
- ``fd_suppressed``: people who opted out, per run. Checked before every send.
- ``fd_tasks``: work that waits for something (an order waiting for an owner approval).
- ``fd_hooks``: world webhooks (``approval.decided``), deduplicated by webhook id.
- ``fd_stops``: the answer to each stop_id.
"""
import json
import threading
import time

from ..db import DB, OPERATOR_SCHEMA

SCHEMA = """
create table if not exists fd_sessions (
  run_id text primary key, args text, answer text, created real, touched real, virtual_start text,
  facts text default '{}', learn_state text default 'pending', stopped integer default 0, stopped_at real,
  stop_reason text);
create table if not exists fd_events (
  run_id text, event_id text, kind text, virtual_now text, payload text, ctx text, state text,
  answer text, summary text, received real, answered real, attempts integer default 0, actions text default '[]',
  primary key (run_id, event_id));
create table if not exists fd_writes (
  run_id text, key text, event_id text, tool text, args text, state text, result text,
  attempts integer default 0, created real, updated real, primary key (run_id, key));
create table if not exists fd_messages (
  message_id text primary key, kind text, tool text, run_id text, output text, error text, received real, answered real);
create table if not exists fd_suppressed (run_id text, person_id text, reason text, at real, primary key (run_id, person_id));
create table if not exists fd_tasks (
  run_id text, task_key text, kind text, lead_id text, args text, state text, approval_id text,
  created real, updated real, note text, primary key (run_id, task_key));
create table if not exists fd_hooks (webhook_id text primary key, run_id text, type text, body text, received real);
create table if not exists fd_stops (stop_id text primary key, run_id text, answer text, at real);
"""


def dumps(v) -> str:
    return json.dumps(v, sort_keys=True, separators=(",", ":"), default=str)


def loads(s, default=None):
    if s is None or s == "":
        return default
    return json.loads(s)


class Store:
    """Thread-safe access to the front door tables. One lock around the shared connection."""

    def __init__(self, path):
        self.db = DB(path, OPERATOR_SCHEMA + SCHEMA)
        self.lock = threading.RLock()

    # ------------------------------------------------------------------ generic
    def x(self, sql, *args):
        with self.lock:
            return self.db.x(sql, *args)

    def one(self, sql, *args):
        with self.lock:
            return self.db.one(sql, *args)

    def all(self, sql, *args):
        with self.lock:
            return self.db.all(sql, *args)

    def val(self, sql, *args):
        with self.lock:
            return self.db.val(sql, *args)

    def close(self):
        with self.lock:
            self.db.close()

    # ------------------------------------------------------------------ sessions
    def session(self, run_id: str) -> dict | None:
        r = self.one("select * from fd_sessions where run_id=?", run_id)
        if r:
            r["args"], r["answer"], r["facts"] = loads(r["args"], {}), loads(r["answer"]), loads(r["facts"], {})
        return r

    def latest_session(self) -> dict | None:
        r = self.one("select run_id from fd_sessions order by touched desc, rowid desc limit 1")
        return self.session(r["run_id"]) if r else None

    def add_session(self, run_id: str, args: dict, answer: dict) -> bool:
        now = time.time()
        with self.lock:
            cur = self.db.x("insert or ignore into fd_sessions (run_id, args, answer, created, touched, virtual_start) "
                            "values (?,?,?,?,?,?)", run_id, dumps(args), dumps(answer), now, now, args.get("virtual_now"))
            if cur.rowcount == 0:
                self.db.x("update fd_sessions set touched=? where run_id=?", now, run_id)
            return cur.rowcount == 1

    def set_facts(self, run_id: str, facts: dict, state: str):
        self.x("update fd_sessions set facts=?, learn_state=? where run_id=?", dumps(facts), state, run_id)

    def is_stopped(self, run_id: str) -> bool:
        return bool(self.val("select stopped from fd_sessions where run_id=?", run_id))

    def set_stopped(self, run_id: str, stopped: bool, reason: str = ""):
        self.x("update fd_sessions set stopped=?, stopped_at=?, stop_reason=? where run_id=?",
               1 if stopped else 0, time.time() if stopped else None, reason, run_id)

    # ------------------------------------------------------------------ events
    def event(self, run_id: str, event_id: str) -> dict | None:
        r = self.one("select * from fd_events where run_id=? and event_id=?", run_id, event_id)
        if r:
            for k, d in (("payload", {}), ("ctx", {}), ("answer", None), ("actions", [])):
                r[k] = loads(r[k], d)
        return r

    def add_event(self, run_id: str, args: dict, ctx: dict) -> bool:
        cur = self.x("insert or ignore into fd_events (run_id, event_id, kind, virtual_now, payload, ctx, state, received) "
                     "values (?,?,?,?,?,?,?,?)", run_id, args["event_id"], args["kind"], args["virtual_now"],
                     dumps(args.get("payload") or {}), dumps(ctx), "new", time.time())
        return cur.rowcount == 1

    def set_event(self, run_id: str, event_id: str, **cols):
        if not cols:
            return
        sets = ", ".join(f"{k}=?" for k in cols)
        vals = [dumps(v) if k in ("answer", "actions", "ctx") else v for k, v in cols.items()]
        self.x(f"update fd_events set {sets} where run_id=? and event_id=?", *vals, run_id, event_id)

    def answer_event_once(self, run_id: str, event_id: str, answer: dict) -> dict:
        """Store ``answer`` as the event's answer unless one is stored; return the stored one."""
        with self.lock:
            self.db.x("update fd_events set answer=?, answered=? where run_id=? and event_id=? and answer is null",
                      dumps(answer), time.time(), run_id, event_id)
            return loads(self.db.val("select answer from fd_events where run_id=? and event_id=?", run_id, event_id))

    # ------------------------------------------------------------------ outbox
    def write_row(self, run_id: str, key: str) -> dict | None:
        r = self.one("select * from fd_writes where run_id=? and key=?", run_id, key)
        if r:
            r["args"], r["result"] = loads(r["args"], {}), loads(r["result"])
        return r

    def add_intent(self, run_id: str, key: str, event_id: str, tool: str, args: dict):
        now = time.time()
        self.x("insert or ignore into fd_writes (run_id, key, event_id, tool, args, state, created, updated) "
               "values (?,?,?,?,?,?,?,?)", run_id, key, event_id, tool, dumps(args), "intent", now, now)

    def finish_write(self, run_id: str, key: str, state: str, result):
        self.x("update fd_writes set state=?, result=?, attempts=attempts+1, updated=? where run_id=? and key=?",
               state, dumps(result), time.time(), run_id, key)

    def count_writes(self, run_id: str, state: str | None = None) -> int:
        if state:
            return self.val("select count(*) from fd_writes where run_id=? and state=?", run_id, state)
        return self.val("select count(*) from fd_writes where run_id=?", run_id)

    # ------------------------------------------------------------------ suppression
    def suppress(self, run_id: str, person_id: str, reason: str):
        self.x("insert or ignore into fd_suppressed (run_id, person_id, reason, at) values (?,?,?,?)",
               run_id, person_id, reason, time.time())

    def suppressed(self, run_id: str, person_id: str) -> bool:
        return bool(self.one("select 1 from fd_suppressed where run_id=? and person_id=?", run_id, person_id))

    # ------------------------------------------------------------------ relay messages
    def message(self, message_id: str) -> dict | None:
        r = self.one("select * from fd_messages where message_id=?", message_id)
        if r:
            r["output"], r["error"] = loads(r["output"]), loads(r["error"])
        return r

    def add_message(self, message_id: str, kind: str, tool: str, run_id: str | None):
        self.x("insert or ignore into fd_messages (message_id, kind, tool, run_id, received) values (?,?,?,?,?)",
               message_id, kind, tool, run_id, time.time())

    def answer_message(self, message_id: str, output=None, error=None):
        self.x("update fd_messages set output=?, error=?, answered=? where message_id=?",
               dumps(output) if output is not None else None, dumps(error) if error is not None else None,
               time.time(), message_id)
