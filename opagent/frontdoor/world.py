"""The run's world door (Sim Hours's MCP server for the run) and the outbox in front of it.

Every write goes through :meth:`Writer.write`:

1. A done write (by idempotency key) returns its stored answer and makes no call.
2. Otherwise the intent is stored first, with its arguments. A replay after a crash sends the stored
   arguments again with the same key; the world's own idempotency returns the first answer.
3. Right before the call, under the run's write gate, the stop flag is read from SQLite. After stop
   no write leaves, and ``stop`` takes the gate before it answers, so no write is in flight then.

Answers are classified: ``ok``; ``retry`` (an outage: ``service_unavailable``, a timeout, a 5xx);
``refused`` (the world said no for a reason; trying again changes nothing); ``stopped``.
"""
import threading

from .mcpclient import McpClient, McpError

#: A world write may take this long; stop waits STOP_WAIT_S for it (stop has 15 s).
WRITE_TIMEOUT_S = 8.0
STOP_WAIT_S = 11.0

RETRYABLE = ("service_unavailable", "unavailable", "timeout", "temporarily")


class Crash(BaseException):
    """Raised by a test fault hook to stand for the process dying at that point."""


def token_of(world: dict) -> str | None:
    """The operator principal's bearer token from start_session's ``world`` (endpoint_runs.envelope)."""
    for k in ("operator_token", "agent_token"):
        if world.get(k):
            return str(world[k])
    auth = ((world.get("mcp") or {}).get("headers") or {}).get("Authorization", "")
    return auth.split(" ", 1)[1] if auth.lower().startswith("bearer ") else None


def url_of(world: dict) -> str | None:
    return world.get("mcp_url") or (world.get("mcp") or {}).get("url")


def classify(data, is_error: bool, text: str) -> tuple[str, object]:
    """``(status, response)`` from a tool result (Sim Hours wraps it as {ok, data: {status, response}, error})."""
    if is_error:
        code = text or "tool_error"
        return ("retry" if any(r in code.lower() for r in RETRYABLE) else "refused"), {"error": code[:300]}
    if isinstance(data, dict) and data.get("ok") is False:
        err = data.get("error")
        code = str(err.get("code") if isinstance(err, dict) else err or "tool_error")
        return ("retry" if any(r in code.lower() for r in RETRYABLE) else "refused"), {"error": code[:300]}
    resp = data
    if isinstance(data, dict) and "ok" in data and "data" in data:
        inner = data["data"]
        resp = inner.get("response", inner) if isinstance(inner, dict) else {"value": inner}
    if isinstance(resp, dict) and isinstance(resp.get("error"), str):
        code = resp["error"]
        return ("retry" if any(r in code.lower() for r in RETRYABLE) else "refused"), resp
    if isinstance(resp, dict) and resp.get("ok") is False:
        return "refused", resp
    return "ok", resp


class WorldDoor:
    """MCP client to one run's world door, as the operator principal."""

    def __init__(self, world: dict, timeout: float = 20.0, transport=None):
        url = url_of(world)
        if not url or not str(url).startswith(("http://", "https://")):
            raise ValueError("world.mcp_url is not an http(s) URL")
        self.client = McpClient(str(url), token_of(world), timeout=timeout, client_name="opagent-operator",
                                transport=transport)

    def call(self, tool: str, args: dict, timeout: float | None = None) -> tuple[str, object]:
        try:
            data, is_error, text = self.client.call_tool(tool, args, timeout=timeout)
        except McpError as e:
            if e.status in (401, 403):
                return "refused", {"error": f"http_{e.status}"}
            return "retry", {"error": str(e)[:300]}
        return classify(data, is_error, text)

    def close(self):
        self.client.close()


class Writer:
    """The outbox and stop gate for one run (module docstring)."""

    def __init__(self, store, run_id: str, door: WorldDoor, faults=None):
        self.store, self.run_id, self.door = store, run_id, door
        self.gate = threading.Lock()
        self.stopped = False  # the in-memory copy; SQLite is the truth
        self.faults = faults or (lambda point, key, event_id=None: None)
        self.calls: list[tuple[str, str]] = []  # (tool, key) of every call that left, for tests and status

    def is_stopped(self) -> bool:
        return self.stopped or self.store.is_stopped(self.run_id)

    def read(self, tool: str, args: dict) -> tuple[str, object]:
        if self.is_stopped():
            return "stopped", None
        return self.door.call(tool, args)

    def write(self, event_id: str, key: str, tool: str, args: dict) -> tuple[str, object]:
        row = self.store.write_row(self.run_id, key)
        if row and row["state"] in ("done", "refused"):
            return ("ok" if row["state"] == "done" else "refused"), row["result"]
        if self.is_stopped():
            return "stopped", None
        if row:
            args = row["args"]  # replay exactly what was meant the first time
        else:
            args = {**args, "idempotency_key": key}
            self.store.add_intent(self.run_id, key, event_id, tool, args)
        self.faults("before_call", key, event_id)
        with self.gate:
            if self.is_stopped():
                return "stopped", None
            self.calls.append((tool, key))
            status, resp = self.door.call(tool, args, timeout=WRITE_TIMEOUT_S)
        self.faults("after_call", key, event_id)
        self.store.finish_write(self.run_id, key, {"ok": "done", "refused": "refused"}.get(status, "retry"), resp)
        return status, resp

    def stop(self, wait_s: float = 10.0) -> tuple[bool, int]:
        """Set the flag, then wait until no write is in flight. Returns (no write in flight any more,
        writes left undone). A write call times out after WRITE_TIMEOUT_S, below wait_s, so a slow
        world cannot keep a write open past the stop answer."""
        self.stopped = True
        quiet = self.gate.acquire(timeout=wait_s)
        if quiet:
            self.gate.release()
        left = self.store.val("select count(*) from fd_writes where run_id=? and state in ('intent','retry')", self.run_id)
        return quiet, left
