import json
import shutil
from pathlib import Path

import pytest

from opagent.backends import ModelResult
from opagent.backends.stub import StubBackend
from opagent.system import ROOT, System


class ScriptedBackend(StubBackend):
    """Returns the actions a test gives it, per agent; falls back to the stub for other agents."""
    name = "scripted"

    def __init__(self, script=None):
        self.script = script or {}
        self.calls = []

    def complete(self, step):
        self.calls.append(step)
        fn = self.script.get(step.agent["id"])
        if fn is None:
            return super().complete(step)
        actions = fn(step) if callable(fn) else fn
        return ModelResult(json.dumps({"actions": actions}), "scripted", "scripted")


def make_system(state: Path, backend=None, root: Path = ROOT, fault_mode="raise") -> System:
    s = System(root, state, backend=backend or StubBackend(), fault_mode=fault_mode)
    s.start()
    return s


def qualify(s: System, pid: str, product: str = "delivery-harness", stage: str = "qualified", can_buy: bool = True):
    team = s.market.person_public(pid)["team_id"]
    s.db.x("insert or replace into pipeline (person_id, team_id, product_id, stage, qualified, fit, reason, updated_at) values (?,?,?,?,?,?,?,?)",
           pid, team, product, stage, 1 if can_buy else 0, "high", "test", s.clock.now())


def inbound(s: System, pid: str, text: str, key: str = "t1"):
    """A reply from a prospect arrives in the sandbox, as the market would deliver it."""
    p = s.market.people[pid]
    s.mail.receive(f"in-{pid}-{key}", p["email"], s.from_addr, pid, "Re: hello", text, f"thread:{pid}", None, s.clock.now())


def sent_to(s: System, pid: str) -> list[dict]:
    return s.mail.outbound(pid)


@pytest.fixture
def state(tmp_path):
    return tmp_path / "state"


@pytest.fixture
def sysm(state):
    s = make_system(state)
    yield s
    s.close()


@pytest.fixture
def root_copy(tmp_path):
    """A copy of the registry and market, to add entries without touching the repo."""
    r = tmp_path / "root"
    for d in ("registry", "market"):
        shutil.copytree(ROOT / d, r / d)
    return r
