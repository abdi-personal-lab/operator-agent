"""Optional OpenRouter backend. Needs OPENROUTER_API_KEY. Not used in the phase 1 runs."""
import os
import time

import httpx

from . import ModelResult, StepInput

URL = "https://openrouter.ai/api/v1/chat/completions"


class OpenRouterBackend:
    name = "openrouter"

    def _call(self, system: str, user: str, model: str) -> ModelResult:
        started = time.monotonic()
        body = {"model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "max_tokens": 2000, "usage": {"include": True}, "response_format": {"type": "json_object"}}
        r = httpx.post(URL, json=body, headers={"Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}"}, timeout=120)
        r.raise_for_status()
        d = r.json()
        u = d.get("usage") or {}
        cost = float(u.get("cost") or 0)
        return ModelResult(d["choices"][0]["message"].get("content") or "", model, "openrouter", u.get("prompt_tokens", 0),
                           u.get("completion_tokens", 0), cost, cost, round(time.monotonic() - started, 1))

    def complete(self, step: StepInput) -> ModelResult:
        return self._call(step.system, step.user, step.agent["model"]["openrouter"])

    def write(self, system: str, user: str, model: str = "anthropic/claude-haiku-5.5") -> ModelResult:
        return self._call(system, user, model)
