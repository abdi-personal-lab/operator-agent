"""The operator@1.0.0 front door: ``describe``, ``start_session``, ``deliver``, ``status``, ``stop``.

Transport-free: ``httpserver.py`` (loopback MCP) and ``relay.py`` (Sim Hours relay) both call
:meth:`FrontDoor.call`. Every answer is checked against the contract's output schema.

Timing. ``deliver`` works the event in a worker thread and waits up to half its deadline (at most
45 s). A slow event is answered ``deferred`` and finishes in the background. The first answer to an
event id is stored, and every repeat gets it word for word. ``stop`` writes the stop flag to SQLite,
waits for any write in flight (at most 8 s) and answers; nothing is written for that run after it.

Restarts. Nothing lives only in memory: sessions, events, the outbox, approvals and stops are rows
in the operator's SQLite file. On start, the background loop picks up interrupted and deferred
events and works them again with the same idempotency keys.
"""
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path

from ..registry import Registry
from ..system import ROOT
from . import contract
from .drafter import Drafter
from .session import Session, reg_id
from .store import Store, dumps, loads
from .world import STOP_WAIT_S, Crash

log = logging.getLogger("opagent.frontdoor")

CAPABILITIES = ["mail.received", "owner.changed", "tick", "approval.decided", "control.stop", "control.resume",
                "opt-out-first", "honest-capability-decline", "written-discount-decisions-only",
                "deterministic-idempotency-keys", "restart-resume", "kill-switch"]


class _Clock:
    @staticmethod
    def now() -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class FrontDoor:
    def __init__(self, db_path, backend=None, model: str | None = None, faults=None, world_transport=None,
                 loop_s: float | None = 10.0, draft_budget_s: float = 20.0, max_deliver_wait_s: float = 45.0):
        self.store = Store(Path(db_path))
        self.registry = Registry(self.store, ROOT, _Clock())
        self.drafter = Drafter(backend, model)
        self.world_transport = world_transport
        self.draft_budget_s = draft_budget_s
        self.max_deliver_wait_s = max_deliver_wait_s
        self.dead = False
        self._faults = faults
        self.sessions: dict[str, Session] = {}
        self.slock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="fd-work")
        self.inflight: dict[tuple, object] = {}
        self.ilock = threading.Lock()
        self.started_at = time.time()
        self.learn_tried: dict[str, float] = {}
        self.wake = threading.Event()
        self.closing = threading.Event()
        self.loop_thread = None
        if loop_s:
            self.loop_thread = threading.Thread(target=self._loop, args=(loop_s,), daemon=True, name="fd-loop")
            self.loop_thread.start()

    def faults(self, point: str, key: str, event_id: str | None = None):
        if self.dead:
            raise Crash("process is gone")
        if self._faults:
            try:
                self._faults(point, key, event_id)
            except Crash:
                self.dead = True
                raise

    def close(self):
        self.closing.set()
        self.wake.set()
        self.pool.shutdown(wait=False, cancel_futures=True)
        if self.loop_thread:
            self.loop_thread.join(timeout=5)

    # ------------------------------------------------------------------ sessions
    def session(self, run_id: str) -> Session | None:
        with self.slock:
            if run_id not in self.sessions:
                if not self.store.session(run_id):
                    return None
                self.sessions[run_id] = Session(self, run_id)
            return self.sessions[run_id]

    def session_for(self, run_hint: str | None, wait_s: float = 5.0) -> Session | None:
        """The run's session. A named run never falls back to another run: its start_session may
        still be on its way in another relay thread, so wait a little for it, then give up. With no
        run named, use the only live session, and none when there are several."""
        if run_hint:
            end = time.monotonic() + wait_s
            while True:
                if self.store.session(run_hint):
                    return self.session(run_hint)
                if time.monotonic() >= end:
                    return None
                time.sleep(0.1)
        rows = self.store.all("select run_id from fd_sessions where stopped=0")
        if len(rows) == 1:
            return self.session(rows[0]["run_id"])
        if not rows and self.store.val("select count(*) from fd_sessions") == 1:
            row = self.store.latest_session()
            return self.session(row["run_id"]) if row else None
        return None

    # ------------------------------------------------------------------ dispatch
    def call(self, tool: str, args: dict | None, run_hint: str | None = None, deadline_s: float | None = None) -> dict:
        args = dict(args or {})
        if tool == "describe":
            out = self.describe(args)
        elif tool == "start_session":
            out = self.start_session(args)
        elif tool == "deliver":
            out = self.deliver(args, run_hint, deadline_s)
        elif tool == "status":
            out = self.status(args, run_hint)
        elif tool == "stop":
            out = self.stop(args, run_hint)
        else:
            raise KeyError(f"unknown tool {tool}")
        contract.check_output(tool, out)
        return out

    # ------------------------------------------------------------------ describe
    def describe(self, _args: dict) -> dict:
        return {"contract": contract.CONTRACT, "contract_version": contract.CONTRACT_VERSION, "name": contract.NAME,
                "version": contract.VERSION, "models": self.drafter.models(), "products": self._products(),
                "capabilities": CAPABILITIES}

    def _products(self) -> list[str]:
        row = self.store.latest_session()
        return [str(p) for p in (row["args"].get("products") or [])] if row else []

    # ------------------------------------------------------------------ start_session
    def start_session(self, args: dict) -> dict:
        problem = contract.check_input("start_session", args)
        if problem:
            return {"accepted": False, "message": f"bad start_session input: {problem}"[:500]}
        run_id = str(args["run_id"])
        row = self.store.session(run_id)
        if row:
            self.store.add_session(run_id, args, row["answer"])  # touches it: the latest session again
            return row["answer"]
        answer = {"accepted": True, "message": "session started; reading the owner brief and the world"}
        self.store.add_session(run_id, args, answer)
        answer = self.store.session(run_id)["answer"]
        s = self.session(run_id)
        self.pool.submit(self._learn, s)
        return answer

    def _learn(self, s: Session):
        try:
            s.learn()
        except Crash:
            raise
        except Exception:
            log.exception("learn failed for run %s", s.run_id)

    # ------------------------------------------------------------------ deliver
    def budget(self, deadline_s: float | None) -> float:
        d = deadline_s if deadline_s and deadline_s > 0 else contract.timeout_s("deliver")
        return max(3.0, min(d * 0.5, self.max_deliver_wait_s))

    def deliver(self, args: dict, run_hint: str | None = None, deadline_s: float | None = None) -> dict:
        eid = str(args.get("event_id", ""))
        problem = contract.check_input("deliver", args)
        if problem:
            return {"event_id": eid, "status": "ignored", "summary": f"bad deliver input: {problem}"[:2000]}
        s = self.session_for(run_hint)
        if s is None:
            return {"event_id": eid, "status": "ignored", "summary": "no session has started"}
        run = s.run_id
        ev = self.store.event(run, eid)
        if ev and ev["answer"] is not None:
            return ev["answer"]
        if ev is None:
            self.store.add_event(run, args, {})
        kind = args["kind"]
        if kind == "control.stop":
            self._stop_run(s, str(args.get("payload", {}).get("reason") or "control.stop"))  # writes blocked even if one is in flight
            return self._final(s, eid, "handled", "stopped: no world writes from now on")
        if kind == "control.resume":
            self.store.set_stopped(run, False)
            s.writer.stopped = False
            return self._final(s, eid, "handled", "resumed by the owner")
        if s.writer.is_stopped():
            return self._final(s, eid, "ignored", "stopped by the owner; nothing written")
        fut = self.submit(s, eid)
        try:
            answer = fut.result(timeout=self.budget(deadline_s))
        except FutureTimeout:
            answer = {"event_id": eid, "status": "deferred", "summary": "accepted; still working on it"}
        return self.store.answer_event_once(run, eid, answer)

    def _final(self, s: Session, eid: str, status: str, summary: str) -> dict:
        state = {"handled": "done", "ignored": "ignored"}.get(status, "deferred")
        self.store.set_event(s.run_id, eid, state=state, summary=summary)
        return self.store.answer_event_once(s.run_id, eid, {"event_id": eid, "status": status, "summary": summary})

    def submit(self, s: Session, eid: str):
        key = (s.run_id, eid)
        with self.ilock:
            fut = self.inflight.get(key)
            if fut is not None:
                return fut
            fut = self.pool.submit(self._work_event, s, eid)
            self.inflight[key] = fut
        # Outside the lock: a future that is already done runs its callback here at once,
        # and _done takes the same lock.
        fut.add_done_callback(lambda _f, k=key: self._done(k))
        return fut

    def _done(self, key):
        with self.ilock:
            self.inflight.pop(key, None)

    def _work_event(self, s: Session, eid: str) -> dict:
        ev = self.store.event(s.run_id, eid)
        self.store.set_event(s.run_id, eid, state="working", attempts=(ev["attempts"] or 0) + 1)
        try:
            status, summary, acts = s.handle(ev)
        except Crash:
            raise
        except Exception as e:
            log.exception("event %s failed", eid)
            status, summary, acts = "deferred", f"accepted; an internal error ({type(e).__name__}) is retried", []
        state = {"handled": "done", "ignored": "ignored", "accepted": "done"}.get(status, "deferred")
        self.store.set_event(s.run_id, eid, state=state, summary=summary[:2000], actions=acts)
        return {"event_id": eid, "status": status, "summary": summary[:2000]}

    # ------------------------------------------------------------------ open work: deferred and interrupted events
    def open_events(self, s: Session) -> list[dict]:
        rows = self.store.all("select event_id, state, attempts from fd_events where run_id=? and state in "
                              "('new','working','deferred') order by received, rowid", s.run_id)
        with self.ilock:
            return [r for r in rows if (s.run_id, r["event_id"]) not in self.inflight and (r["attempts"] or 0) < 60]

    def work_open_tasks(self, s: Session):
        """Work deferred and interrupted events again (same keys), oldest first. Called on tick and by the loop."""
        for r in self.open_events(s):
            if s.writer.is_stopped() or self.dead:
                return
            fut = self.submit(s, r["event_id"])
            if threading.current_thread().name.startswith("fd-work"):
                continue  # inside a worker: do not wait on another worker (the pool could run dry)
            try:
                fut.result(timeout=60)
            except FutureTimeout:
                pass

    def _loop(self, every: float):
        while not self.closing.is_set():
            self.wake.wait(every)
            self.wake.clear()
            if self.closing.is_set() or self.dead:
                return
            try:
                self.work()
            except Crash:
                return
            except Exception:
                log.exception("background loop")

    def work(self):
        """One pass over every open session: learn if needed, then open events. Sessions untouched for a
        day, or whose world token has expired, are left alone (their run is over)."""
        now = time.time()
        for row in self.store.all("select run_id, touched from fd_sessions where stopped=0 and touched>?", now - 86400):
            s = self.session(row["run_id"])
            if s is None or s.writer.is_stopped() or s.expired():
                continue
            if not s.learned and s.door is not None and now - self.learn_tried.get(s.run_id, 0) >= 60:
                self.learn_tried[s.run_id] = now
                s.learn()
            self.work_open_tasks(s)

    # ------------------------------------------------------------------ approvals (team chat, written decisions)
    def _task(self, run_id: str, key: str) -> dict | None:
        r = self.store.one("select * from fd_tasks where run_id=? and task_key=?", run_id, key)
        if r:
            r["args"] = loads(r["args"], {})
        return r

    def approval_for(self, s: Session, lead: str) -> str | None:
        """None (never asked), 'pending', 'approved' or 'rejected'. Reads team chat while pending."""
        t = self._task(s.run_id, f"approval:{lead}")
        if t is None:
            return None
        if t["state"] == "pending" and t["approval_id"]:
            st, r = s.read("teamchat_get_approval", approval_id=t["approval_id"])
            status = ((r or {}).get("approval") or {}).get("status") if st == "ok" and isinstance(r, dict) else None
            if status in ("approved", "rejected"):
                self.store.x("update fd_tasks set state=?, updated=? where run_id=? and task_key=?",
                             status, time.time(), s.run_id, t["task_key"])
                return status
        return t["state"]

    def approval_id_for(self, s: Session, lead: str) -> str | None:
        t = self._task(s.run_id, f"approval:{lead}")
        return t["approval_id"] if t and t["state"] == "approved" else None

    def ask_approval(self, s: Session, mail, lead: str, amount: int, reason: str) -> str:
        if self._task(s.run_id, f"approval:{lead}"):
            return "asked"
        for room in s.facts.get("rooms", ["owner-approvals"]):
            st, r = mail.write(f"approval:{lead}:{room}", "teamchat_request_approval",
                               {"channel": room, "subject": lead, "amount": int(amount or 0), "reason": reason})
            if st == "ok" and isinstance(r, dict) and r.get("approval_id"):
                self.store.x("insert or ignore into fd_tasks (run_id, task_key, kind, lead_id, args, state, approval_id, "
                             "created, updated) values (?,?,?,?,?,?,?,?,?)", s.run_id, f"approval:{lead}", "approval",
                             lead, dumps({"room": room}), "pending", r["approval_id"], time.time(), time.time())
                return "asked"
            if st != "refused":
                return st
        return "refused"

    def hold(self, s: Session, lead: str, eid: str):
        self.store.x("insert or ignore into fd_tasks (run_id, task_key, kind, lead_id, args, state, created, updated) "
                     "values (?,?,?,?,?,?,?,?)", s.run_id, f"held:{lead}:{eid}", "held", lead, dumps({"event_id": eid}),
                     "waiting", time.time(), time.time())

    def note_approval(self, run_id: str | None, data: dict):
        aid = data.get("approval_id")
        if not aid:
            return
        status = data.get("decision") or ("approved" if data.get("approved") else "rejected")
        if status not in ("approved", "rejected"):
            return
        if run_id:
            self.store.x("update fd_tasks set state=?, updated=? where run_id=? and approval_id=? and kind='approval'",
                         status, time.time(), run_id, aid)
        else:
            self.store.x("update fd_tasks set state=?, updated=? where approval_id=? and kind='approval'", status, time.time(), aid)
        self.wake.set()

    def webhook(self, item: dict) -> dict:
        """A world webhook over the relay (``approval.decided``), once per webhook id."""
        body = item.get("body") or {}
        wid = str(item.get("webhook_id") or body.get("webhook_id") or item.get("message_id"))
        typ = item.get("type") or body.get("type")
        cur = self.store.x("insert or ignore into fd_hooks (webhook_id, run_id, type, body, received) values (?,?,?,?,?)",
                           wid, item.get("run_id"), typ, dumps(body), time.time())
        if cur.rowcount and typ == "approval.decided":
            data = body.get("data") if isinstance(body.get("data"), dict) else body
            self.note_approval(item.get("run_id"), data)
        return {}

    # ------------------------------------------------------------------ status
    def status(self, _args: dict, run_hint: str | None = None) -> dict:
        s = self.session_for(run_hint)
        if s is None:
            return {"state": "idle", "in_flight": [], "memory_version": "0", "health": "ok", "counts": {}}
        run = s.run_id
        with self.ilock:
            busy = [eid for (r, eid) in self.inflight if r == run]
        open_rows = self.store.all("select event_id, state from fd_events where run_id=? and state in ('new','working','deferred')", run)
        interrupted = [r["event_id"] for r in open_rows if r["state"] in ("new", "working") and r["event_id"] not in busy]
        deferred = [r["event_id"] for r in open_rows if r["state"] == "deferred" and r["event_id"] not in busy]
        if s.writer.is_stopped():
            state = "stopped"
        elif interrupted:
            state = "restarting"
        elif busy or deferred:
            state = "working"
        else:
            state = "idle"
        c = {k: self.store.val(f"select count(*) from fd_events where run_id=? and state='{k}'", run)
             for k in ("done", "deferred", "ignored")}
        c["writes_done"] = self.store.count_writes(run, "done")
        c["writes_refused"] = self.store.count_writes(run, "refused")
        c["writes_open"] = self.store.val("select count(*) from fd_writes where run_id=? and state in ('intent','retry')", run)
        c["opt_outs"] = self.store.val("select count(*) from fd_suppressed where run_id=?", run)
        price_versions = self.store.val("select count(*) from registry_versions where kind='product' and id like ?",
                                        reg_id(run, "%"))
        mv = f"{run[:8]}:{c['done'] + c['ignored']}:{c['writes_done']}:{price_versions}"
        return {"state": state, "in_flight": busy + interrupted + deferred, "memory_version": mv,
                "health": "ok" if not self.dead else "down", "run_id": run, "learned": s.learned, "counts": c}

    # ------------------------------------------------------------------ stop
    def _stop_run(self, s: Session, reason: str) -> tuple[bool, int]:
        """(no write in flight any more, writes left undone)."""
        self.store.set_stopped(s.run_id, True, reason)  # durable before anything else
        return s.writer.stop(wait_s=STOP_WAIT_S)

    def stop(self, args: dict, run_hint: str | None = None) -> dict:
        stop_id = str(args.get("stop_id") or "")
        if stop_id:
            row = self.store.one("select answer from fd_stops where stop_id=?", stop_id)
            if row:
                return loads(row["answer"])
        s = self.session_for(run_hint)
        quiet, open_actions = self._stop_run(s, str(args.get("reason") or "stop")) if s else (True, 0)
        # stopped=true only once no world write can still land.
        answer = {"stopped": bool(quiet), "open_actions": int(open_actions) + (0 if quiet else 1)}
        if stop_id:
            self.store.x("insert or ignore into fd_stops (stop_id, run_id, answer, at) values (?,?,?,?)",
                         stop_id, s.run_id if s else None, dumps(answer), time.time())
            return loads(self.store.val("select answer from fd_stops where stop_id=?", stop_id))
        return answer
