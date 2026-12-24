"""Reply wording. The rules decide what a reply says; a model may only reword it.

With the stub backend (tests, NO_LLM=1) the template is the reply. With a model backend the model
rewrites the template within a time budget; the draft is kept only if it adds no price, percentage or
capability the template does not have and carries no instruction-like text. Otherwise, or when the
budget runs out, the template goes out.
"""
import re
import threading

from . import rules

_MONEY = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?|\b\d{3,9}\s?cents\b", re.I)
_PCT = re.compile(r"\d+(?:\.\d+)?\s?%")

SYSTEM = (
    "You reword a short sales email so it reads naturally and politely. Keep every fact in it and add none: "
    "no new prices, percentages, discounts, dates, capabilities, promises or names. Keep evidence ids in "
    "brackets as they are. Plain text, under 120 words, no subject line, no signature placeholders. "
    "Return only the email text."
)


def _amounts(text: str) -> set[str]:
    return {re.sub(r"[\s,$]", "", m.lower()) for m in _MONEY.findall(text)}


def safe(draft: str, template: str) -> bool:
    if not draft or len(draft) > 1500:
        return False
    if not _amounts(draft) <= _amounts(template):
        return False
    if not set(_PCT.findall(draft)) <= set(_PCT.findall(template)):
        return False
    if set(rules.capabilities_asked(draft)) - set(rules.capabilities_asked(template)):
        return False
    return not rules.is_injection(draft)


class Drafter:
    def __init__(self, backend=None, model: str | None = None):
        self.backend = backend
        self.model = model
        self.used = {"template": 0, "model": 0, "model_rejected": 0, "model_late": 0}

    @property
    def live(self) -> bool:
        # Only Claude Code rewords: the OpenRouter backend asks for JSON output, which is not an email.
        return self.backend is not None and getattr(self.backend, "name", "stub") == "claude-code"

    def models(self) -> list[str]:
        if not self.live:
            return ["none (rule-based replies)"]
        return [f"{self.backend.name}/{self.model or 'default'}"]

    def reply(self, template: str, budget_s: float = 20.0) -> tuple[str, str]:
        """``(text, source)``: the model's rewording when it is safe and in time, else the template."""
        if not self.live or budget_s < 3:
            self.used["template"] += 1
            return template, "template"
        box: dict = {}

        def run():
            try:
                kw = {"model": self.model} if self.model else {}
                box["r"] = self.backend.write(SYSTEM, template, **kw)
            except Exception as e:  # a model failure never blocks a reply
                box["e"] = e

        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(budget_s)
        r = box.get("r")
        if r is None:
            self.used["model_late" if t.is_alive() else "template"] += 1
            return template, "template"
        draft = (r.text or "").strip()
        if r.error or not safe(draft, template):
            self.used["model_rejected"] += 1
            return template, "template"
        self.used["model"] += 1
        return draft, "model"
