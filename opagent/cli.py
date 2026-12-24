"""Command line.

  opagent validate                         check every registry entry against its schema
  opagent sales-week [--backend stub]      run the four-week cycle under a supervisor, with injected restarts
  opagent status [--state-dir DIR]         pipeline, goal, kill switch
  opagent kill on|off [--state-dir DIR]    the owner's kill switch
"""
import argparse
import json
import sys
from pathlib import Path

from .system import ROOT


def main(argv=None):
    ap = argparse.ArgumentParser(prog="opagent")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("validate")
    for name in ("sales-week", "child"):
        p = sub.add_parser(name)
        p.add_argument("--backend", default=None)
        p.add_argument("--state-dir", default=None)
        p.add_argument("--days", type=int, default=28)
        p.add_argument("--export-dir", default=None)
        p.add_argument("--fresh", action="store_true")
        p.add_argument("--market-writer", action="store_true")
    st = sub.add_parser("status")
    st.add_argument("--state-dir", default=str(ROOT / "state" / "stub"))
    k = sub.add_parser("kill")
    k.add_argument("state", choices=["on", "off"])
    k.add_argument("--state-dir", default=str(ROOT / "state" / "stub"))
    a = ap.parse_args(argv)

    if a.cmd == "validate":
        import tempfile
        from .system import System
        from .backends.stub import StubBackend
        with tempfile.TemporaryDirectory() as d:
            s = System(ROOT, Path(d), backend=StubBackend())
            print(json.dumps({"rejected": s.registry_rejected, "agents": s.registry.agent_ids(),
                              "products": [p["id"] for p in s.registry.products()]}, indent=2))
            return 1 if s.registry_rejected else 0
    if a.cmd in ("sales-week", "child"):
        import os
        backend = a.backend or ("stub" if os.environ.get("NO_LLM") == "1" else os.environ.get("BACKEND", "stub"))
        state = Path(a.state_dir or ROOT / "state" / backend)
        export = Path(a.export_dir or ROOT / "runs" / backend)
        if a.cmd == "child":
            from .runner import child_main
            return child_main(str(state), backend, a.days, str(export), a.market_writer)
        from .runner import supervise
        return supervise(state, backend, a.days, export, a.fresh, a.market_writer)
    if a.cmd in ("status", "kill"):
        from .backends.stub import StubBackend
        from .system import System
        s = System(ROOT, Path(a.state_dir), backend=StubBackend())
        if a.cmd == "kill":
            s.set_kill_switch(a.state == "on", by="cli")
        print(json.dumps({"now": s.clock.now(), "kill_switch": s.kill_switch_on(), "goal": s.goal_status(),
                          "pipeline": s.pipeline_summary()}, indent=2, default=str))
        return 0


if __name__ == "__main__":
    sys.exit(main())
