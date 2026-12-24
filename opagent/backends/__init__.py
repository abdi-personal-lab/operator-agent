"""Model backends. Each returns the model's text and what the call cost.

- stub: deterministic, no model call. Used by tests and NO_LLM=1.
- claude-code: `claude -p` on the Claude Code subscription, as in the Week 2 harness. cost_usd is what was
  billed (0 on the subscription); api_cost_usd is the list price Claude Code reports.
- openrouter: optional, needs OPENROUTER_API_KEY.
"""
import os
from dataclasses import dataclass, field


@dataclass
class ModelResult:
    text: str
    model: str
    backend: str
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    api_cost_usd: float = 0.0
    seconds: float = 0.0
    error: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class StepInput:
    agent: dict
    system: str
    user: str
    task: dict
    data: dict           # the structured context parts, for the stub
    turn: int = 1


def get_backend(name: str | None = None):
    name = name or ("stub" if os.environ.get("NO_LLM") == "1" else os.environ.get("BACKEND", "stub"))
    if name == "stub":
        from .stub import StubBackend
        return StubBackend()
    if name == "claude-code":
        if os.environ.get("NO_LLM") == "1":
            raise RuntimeError("NO_LLM=1 is set: no model calls")
        from .claude_code import ClaudeCodeBackend
        return ClaudeCodeBackend()
    if name == "openrouter":
        from .openrouter import OpenRouterBackend
        return OpenRouterBackend()
    raise ValueError(f"unknown backend {name}")
