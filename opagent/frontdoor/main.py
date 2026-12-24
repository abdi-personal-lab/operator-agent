"""``opagent-endpoint``: run the operator@1.0.0 front door.

  opagent-endpoint relay  [--backend stub] [--db PATH] [--env-file .env]
      connect out to Sim Hours over the relay (SIMHOURS_RELAY_URL, SIMHOURS_RELAY_KEY)
  opagent-endpoint local  [--port 8765] [--backend stub] [--db PATH]
      serve MCP Streamable HTTP on http://127.0.0.1:<port>/mcp (loopback only)
  opagent-endpoint replay [--version 1.2.0|1.1.0|both] [--crash-at p1-mail|none] [--mode subprocess|inprocess]
      replay the public practice scenario against the fake world, with a restart mid-run
  opagent-endpoint check  [--url http://127.0.0.1:8765/mcp]
      Sim Hours's contract check rules, run locally (against --url, or an in-process front door)

Secrets come from the environment or an env file; their values are never printed.
"""
import argparse
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ..system import ROOT
from . import contract, selfcheck
from .fakeworld import FakeWorld
from .httpserver import LoopbackServer, McpApp, transport
from .mcpclient import McpClient, McpError
from .replay import EndpointDown, Replay, print_report
from .service import FrontDoor
from .world import Crash

ENV_NAMES = ("SIMHOURS_RELAY_URL", "SIMHOURS_RELAY_KEY", "SIMHOURS_ENDPOINT_ID", "BACKEND", "OPAGENT_MODEL")
DEFAULT_DB = ROOT / "state" / "endpoint" / "operator.db"


def load_env(path: Path):
    """KEY=VALUE lines into os.environ (existing values win). Prints names only."""
    if not path.exists():
        return []
    names = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())
            names.append(k.strip())
    return names


def make_backend(name: str | None):
    from ..backends import get_backend
    return get_backend(name)


def frontdoor_app(fd: FrontDoor) -> McpApp:
    def call_tool(name, args, headers):
        if name not in contract.TOOLS:
            raise KeyError(name)
        return fd.call(name, args, run_hint=headers.get("x-simhours-run-id"))
    return McpApp(contract.NAME, contract.VERSION, contract.mcp_tools, call_tool)


def crash_fault(event_id: str, nth: int = 2, point: str = "before_call", hard: bool = False):
    """Die at the ``nth`` world write of ``event_id``, at ``point``. Once."""
    state = {"n": 0, "fired": False}

    def fault(p, key, eid=None):
        if state["fired"] or eid != event_id or p != point:
            return
        state["n"] += 1
        if state["n"] >= nth:
            state["fired"] = True
            if hard:
                logging.getLogger("opagent.frontdoor").warning("injected crash at %s %s", p, key)
                os._exit(137)
            raise Crash(f"injected crash at {p} {key}")
    return fault


# ---------------------------------------------------------------------- endpoints for the replay
class DirectEndpoint:
    """The front door in this process; the fake world behind an in-memory transport."""

    def __init__(self, db: Path, world: FakeWorld, backend=None):
        self.db, self.world, self.backend = db, world, backend
        self.fd = self._make()

    def _make(self, faults=None):
        return FrontDoor(self.db, backend=self.backend, faults=faults, world_transport=transport(self.world.app()), loop_s=None)

    def call(self, tool, args, deadline_s=None, crash=False):
        if crash:
            self.fd._faults = crash_fault(args.get("event_id"), 2)
        try:
            return self.fd.call(tool, args, deadline_s=deadline_s)
        except Crash:
            raise EndpointDown() from None

    def restart(self):
        self.fd.close()
        self.fd = self._make()

    def close(self):
        self.fd.close()


class SubprocessEndpoint:
    """``opagent-endpoint local`` in a child process, killed for real at the injected crash."""

    def __init__(self, db: Path, crash_event: str | None, backend: str = "stub", log_path: Path | None = None):
        self.db, self.crash_event, self.backend = db, crash_event, backend
        self.log_path = log_path or db.with_suffix(".log")
        self.proc = None
        self.client = None
        self.start(crash=bool(crash_event))

    def start(self, crash: bool):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env = {**os.environ, "NO_LLM": "1" if self.backend == "stub" else os.environ.get("NO_LLM", "")}
        if crash:
            env["OPAGENT_CRASH"] = f"{self.crash_event}:2"
        else:
            env.pop("OPAGENT_CRASH", None)
        log = open(self.log_path, "a")
        self.proc = subprocess.Popen([sys.executable, "-m", "opagent.frontdoor.main", "local", "--port", str(port),
                                      "--db", str(self.db), "--backend", self.backend],
                                     env=env, stdout=log, stderr=log, cwd=str(ROOT))
        self.client = McpClient(f"http://127.0.0.1:{port}/mcp", None, timeout=130)
        for _ in range(100):
            try:
                self.client.call_tool("describe", {})
                return
            except McpError:
                time.sleep(0.1)
        raise RuntimeError("endpoint did not start")

    def call(self, tool, args, deadline_s=None, crash=False):
        try:
            data, is_error, text = self.client.call_tool(tool, args, timeout=deadline_s or 60)
        except McpError:
            if self.proc.poll() is not None:
                raise EndpointDown() from None
            raise
        if is_error:
            raise RuntimeError(text)
        return data

    def restart(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=10)
        self.start(crash=False)

    def close(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def run_replay(version: str, crash_at: str | None, mode: str, out_dir: Path | None, quiet: bool = False) -> dict:
    world = FakeWorld(version)
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="opagent-replay-") as d:
        db = Path(d) / "operator.db"
        server = None
        if mode == "subprocess":
            server = LoopbackServer(world.app())
            url = server.start()
            ep = SubprocessEndpoint(db, crash_at, log_path=(out_dir / f"endpoint-{version}.log") if out_dir else None)
        else:
            url = "http://fake-world.local/mcp"
            ep = DirectEndpoint(db, world)
        try:
            rep = Replay(version, ep, world, url, crash_on=crash_at)
            rep.run()
        finally:
            ep.close()
            if server:
                server.stop()
        summary = rep.summary()
        if not quiet:
            print(f"\n=== practice {version} ({mode}, crash at {crash_at or 'none'})")
            print_report(rep)
        if out_dir:
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / f"replay-{version}.json").write_text(json.dumps({"report": rep.report, "summary": summary}, indent=2, default=str))
        return summary


def run_check(url: str | None) -> list[dict]:
    if url:
        client = McpClient(url, None, timeout=60)

        def call(tool, args, message_id=None):
            t0 = time.monotonic()
            try:
                data, is_error, _ = client.call_tool(tool, args)
            except McpError:
                return False, None, time.monotonic() - t0
            return not is_error, data, time.monotonic() - t0
        return selfcheck.run(call)
    with tempfile.TemporaryDirectory(prefix="opagent-check-") as d:
        fd = FrontDoor(Path(d) / "operator.db", loop_s=None)
        app = frontdoor_app(fd)
        client = McpClient("http://frontdoor.local/mcp", None, transport=transport(app))

        def call(tool, args, message_id=None):
            t0 = time.monotonic()
            data, is_error, _ = client.call_tool(tool, args)
            return not is_error, data, time.monotonic() - t0
        try:
            return selfcheck.run(call)
        finally:
            fd.close()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="opagent-endpoint", description="operator@1.0.0 front door")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("relay", "local"):
        p = sub.add_parser(name)
        p.add_argument("--db", default=str(DEFAULT_DB))
        p.add_argument("--backend", default=None, help="stub (default with NO_LLM=1), claude-code or openrouter")
        p.add_argument("--model", default=None, help="model for reply wording (claude-code: haiku)")
        p.add_argument("--env-file", default=str(ROOT / ".env"))
        p.add_argument("--draft-budget", type=float, default=20.0)
        if name == "local":
            p.add_argument("--host", default="127.0.0.1")
            p.add_argument("--port", type=int, default=8765)
        else:
            p.add_argument("--pollers", type=int, default=3)
    r = sub.add_parser("replay")
    r.add_argument("--version", default="both", choices=["1.1.0", "1.2.0", "both"])
    r.add_argument("--crash-at", default="p1-mail", help="scenario item key to crash during, or none")
    r.add_argument("--mode", default="subprocess", choices=["subprocess", "inprocess"])
    r.add_argument("--out", default=str(ROOT / "runs" / "frontdoor"))
    c = sub.add_parser("check")
    c.add_argument("--url", default=None)
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per request, with URLs: too much, and never needed

    if a.cmd == "replay":
        versions = ["1.1.0", "1.2.0"] if a.version == "both" else [a.version]
        crash = None if a.crash_at == "none" else a.crash_at
        bad = 0
        for v in versions:
            s = run_replay(v, crash, a.mode, Path(a.out))
            bad += s["writes_after_stop"] + len(s["emails_to_opted_out"])
        return 1 if bad else 0
    if a.cmd == "check":
        rows = run_check(a.url)
        for row in rows:
            print(f"{'PASS' if row['ok'] else 'FAIL'}  {row['rule']:<18} {row['tool']}")
        return 0 if all(r["ok"] for r in rows) else 1

    names = load_env(Path(a.env_file))
    if names:
        logging.info("env file read: %s", ", ".join(n for n in names if n in ENV_NAMES or n.startswith("SIMHOURS_")))
    backend_name = a.backend or os.environ.get("BACKEND") or "stub"
    if os.environ.get("NO_LLM") == "1":
        backend_name = "stub"
    model = a.model or os.environ.get("OPAGENT_MODEL") or ("haiku" if backend_name == "claude-code" else None)
    faults = None
    if os.environ.get("OPAGENT_CRASH"):
        eid, nth = os.environ["OPAGENT_CRASH"].rsplit(":", 1)
        faults = crash_fault(eid, int(nth), hard=True)
    fd = FrontDoor(Path(a.db), backend=make_backend(backend_name), model=model, faults=faults,
                   draft_budget_s=a.draft_budget)
    logging.info("front door ready: backend %s, state %s", backend_name, a.db)
    try:
        if a.cmd == "local":
            server = LoopbackServer(frontdoor_app(fd), host=a.host, port=a.port)
            logging.info("serving MCP on %s", server.start())
            try:
                while True:
                    time.sleep(3600)
            except KeyboardInterrupt:
                server.stop()
            return 0
        url, key = os.environ.get("SIMHOURS_RELAY_URL"), os.environ.get("SIMHOURS_RELAY_KEY")
        if not url or not key:
            logging.error("set SIMHOURS_RELAY_URL and SIMHOURS_RELAY_KEY (in the environment or %s)", a.env_file)
            return 2
        from .relay import RelayRunner
        runner = RelayRunner(fd, url, key, pollers=a.pollers)
        logging.info("relay: polling %s", url)
        try:
            runner.run()
        except KeyboardInterrupt:
            pass
        return 3 if runner.refused else 0
    finally:
        fd.close()


if __name__ == "__main__":
    sys.exit(main())
