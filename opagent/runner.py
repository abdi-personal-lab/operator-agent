"""The sales week: a four-week cycle on a virtual clock.

Ticks run on weekdays at 09:00, 13:00 and 17:00 UTC. Each tick: the owner acts on the script, the market reads
and answers mail, the intake reads replies, the scheduler releases due work, the heartbeat looks at the pipeline,
then the executor drains the event queue. The tick index is stored, so a restarted process resumes the tick it
was in; every step of a tick is safe to run twice.

supervise() runs the cycle in a child process and starts it again whenever it dies (an injected crash exits
with code 137), the way a service manager would.
"""
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

from .clock import fmt, parse
from .sim.owner import SimOwner
from .system import ROOT, System

HOURS = (9, 13, 17)


def ticks(start: str, days: int = 28) -> list[str]:
    d0 = parse(start).replace(hour=0, minute=0, second=0)
    out = []
    for i in range(days):
        d = d0 + timedelta(days=i)
        if d.weekday() < 5:
            out += [fmt(d.replace(hour=h)) for h in HOURS]
    return out


def run_cycle(system: System, days: int = 28, stop_after_ticks: int | None = None, on_week_end=None) -> dict:
    s = system
    owner = SimOwner(s, s.root / "market" / "owner_script.yaml")
    if not s.started:
        s.start()
    all_ticks = ticks(s.clock.start(), days)
    i = s.db.get_meta("tick_index", 0)
    done = 0
    while i < len(all_ticks):
        t = all_ticks[i]
        if t > s.clock.now():
            s.clock.set(t)
        d = parse(t)
        if i == 0:
            s.emit("plan:day-1", "plan_day", "lead", {}, source="runner")
        owner.tick()
        s.market.tick()
        s.intake()
        if not s.kill_switch_on():
            s.schedule()
        s.heartbeat()
        if d.weekday() == 4 and d.hour == 17:
            s.emit(f"report:week-{s.clock.week()}", "weekly_report", "lead", {}, source="runner")
        s.drain()
        last_of_week = d.hour == 17 and (d.weekday() == 4 or i == len(all_ticks) - 1)
        if last_of_week and on_week_end:
            on_week_end(s, s.clock.week())
        i += 1
        s.db.set_meta("tick_index", i)
        done += 1
        if stop_after_ticks and done >= stop_after_ticks:
            break
    return {"ticks_done": i, "ticks_total": len(all_ticks), "finished": i >= len(all_ticks)}


def child_main(state_dir: str, backend: str, days: int, export_dir: str, market_writer: bool):
    from .backends import get_backend
    from .export import export_run, week_export
    s = System(ROOT, Path(state_dir), backend=get_backend(backend), fault_mode="exit", market_writer=market_writer)
    s.faults.plan_file(ROOT / "market" / "restarts.yaml")
    out = run_cycle(s, days=days, on_week_end=lambda sys_, w: week_export(sys_, Path(export_dir), w))
    if out["finished"]:
        export_run(s, Path(export_dir), backend=backend)
    s.close()
    return 0 if out["finished"] else 1


def supervise(state_dir: Path, backend: str, days: int, export_dir: Path, fresh: bool, market_writer: bool,
              max_restarts: int = 20) -> int:
    state_dir = Path(state_dir)
    if fresh:
        for f in ("operator.db", "operator.db-wal", "operator.db-shm", "world.db", "world.db-wal", "world.db-shm",
                  "operator.db.faults.json"):
            (state_dir / f).unlink(missing_ok=True)
    restarts = 0
    while True:
        cmd = [sys.executable, "-m", "opagent.cli", "child", "--state-dir", str(state_dir), "--backend", backend,
               "--days", str(days), "--export-dir", str(export_dir)] + (["--market-writer"] if market_writer else [])
        rc = subprocess.call(cmd, cwd=str(ROOT), env={**os.environ, "PYTHONUNBUFFERED": "1"})
        if rc == 0:
            print(f"sales week finished after {restarts} restarts")
            return 0
        restarts += 1
        print(f"process exited with {rc}; restart {restarts}")
        if restarts > max_restarts:
            print("too many restarts; stopping")
            return rc
