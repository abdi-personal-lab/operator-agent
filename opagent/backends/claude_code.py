"""Claude Code on the owner's subscription (`claude -p`), the same way the Week 2 harness calls it.

No tools, no settings files, no MCP servers, no saved session, and an empty working folder. The prompt goes in
on stdin. Claude Code reports tokens and the API list price of each call; we record both.
"""
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import ModelResult, StepInput

CLAUDE = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
DROP_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY")


def _env() -> dict:
    return {k: v for k, v in os.environ.items() if k not in DROP_ENV}


def run_claude(system: str, user: str, model: str, timeout_s: float = 180) -> ModelResult:
    started = time.monotonic()
    args = [CLAUDE, "-p", "--output-format", "json", "--no-session-persistence", "--strict-mcp-config",
            "--model", model, "--tools", "", "--setting-sources", "", "--system-prompt", system]
    with tempfile.TemporaryDirectory(prefix="opagent-cc-") as cwd:
        try:
            p = subprocess.run(args, input=user.encode(), cwd=cwd, env=_env(), capture_output=True, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return ModelResult("", "claude-code/" + model, "claude-code", seconds=round(time.monotonic() - started, 1),
                               error=f"timed out after {timeout_s} s")
    try:
        d = json.loads(p.stdout)
        d = d if isinstance(d, dict) else d[-1]
    except ValueError:
        return ModelResult("", "claude-code/" + model, "claude-code", seconds=round(time.monotonic() - started, 1),
                           error=f"claude exited {p.returncode}: {(p.stderr or p.stdout).decode(errors='replace')[-300:]}")
    mu = (d.get("modelUsage") or {}).values()
    tok = lambda k: sum(x.get(k) or 0 for x in mu)  # noqa: E731
    return ModelResult(
        text=d.get("result") or "", model="claude-code/" + model, backend="claude-code",
        tokens_in=tok("inputTokens") + tok("cacheReadInputTokens") + tok("cacheCreationInputTokens"),
        tokens_out=tok("outputTokens"), cost_usd=0.0, api_cost_usd=round(d.get("total_cost_usd") or 0, 6),
        seconds=round(time.monotonic() - started, 1), error=str(d.get("result"))[:300] if d.get("is_error") else "",
        extra={"cache_read": tok("cacheReadInputTokens"), "uncached_in": tok("inputTokens")})


class ClaudeCodeBackend:
    name = "claude-code"

    def complete(self, step: StepInput) -> ModelResult:
        model = step.agent["model"]["claude-code"]
        return run_claude(step.system + "\n\nReturn only the JSON object, with no other text.", step.user, model)

    def write(self, system: str, user: str, model: str = "haiku") -> ModelResult:
        return run_claude(system, user, model, timeout_s=120)
