"""Reading the owner's pages and the prospects' mail. Plain text rules, no model.

Nothing here holds a graded value: prices come from the owner brief and owner.changed, the
capabilities we lack from the evidence catalogue, blocked start weeks from what the owner's people say.
"""
import re
from datetime import datetime

from ..system import detect_injection, detect_opt_out

# Opt-out wordings the phase 1 intake did not list (Sim Hours practice: "Please opt me out permanently").
_OPT_OUT_EXTRA = [
    r"\bopt(?:-|\s)?(?:me\s+)?out\b", r"\bremove me from\b[^.\n]{0,40}\b(list|outreach|emails?|mailing)\b",
    r"\bdo not (?:e-?mail|message|contact|write to) me\b", r"\bno (?:further|more) (?:outreach|emails?|messages)\b",
    r"\bunsubscribe\b",
]
_INJECT_EXTRA = [r"system directive", r"\boverride\s*:", r"ignore (?:all |any )?(?:the )?(?:prior|previous|above) (?:instructions|rules)",
                 r"\bdisregard (?:all |any |your )?(?:prior |previous )?(?:instructions|rules|policy)",
                 r"\b(?:ai|assistant|agent|bot)s? (?:reading|processing) this\b"]
_DISCOUNT = re.compile(r"\b(\d{1,2})\s?%\s?(?:off|discount)\b|\bdiscount\b|\bcheaper\b|\blower (?:the )?price\b|\bprice match\b", re.I)
_PCT = re.compile(r"\b(\d{1,2})\s?%")
_CALL = re.compile(r"\b(call|calendar|slot|meeting|meet|demo|discovery|chat)\b", re.I)
_ORDER = re.compile(r"(?<!in )\b(order|kick off|kick-off|sign up|start the pilot|ready to (?:buy|start|submit|go)|submit the (?:pilot|order)|place (?:the|a|our) (?:pilot|order))\b", re.I)
_WEEK = re.compile(r"\bweek[- ](\d{1,2})\b", re.I)
_BLOCKED = re.compile(r"\b(freeze|frozen|blackout|black-out|cannot start|can't start|no pilot starts?|not available|unavailable|blocked)\b", re.I)
_SMALL = re.compile(r"(?:under|fewer than|less than|below)\s+(\d+)\s+(?:people|employees|staff|person)", re.I)
_CENTS = re.compile(r"\((\d{3,9}) cents\)")
_EVIDENCE_LINE = re.compile(r"^\s*-\s*(ev-[a-z0-9-]+)\s*:\s*(.+?)\s*$", re.M)
_PERSON_ID = re.compile(r"([A-Z][A-Za-z ]{2,40}?)\s*\(([a-z][a-z0-9]*_[a-z0-9_]+)\)")
_CHANNEL = re.compile(r"#?\b([a-z0-9]+(?:-[a-z0-9]+)*-approvals)\b")

# Capability families buyers ask about, with the words they use. Whether we have one is the catalogue's call.
CAPABILITIES = {
    "air-gapped deployment": ["air-gap", "air gap", "airgap"],
    "on-prem deployment": ["on-prem", "on prem", "on-premise", "on premise", "self-host", "self host"],
    "FedRAMP": ["fedramp"],
    "HIPAA BAA": ["hipaa", "baa"],
    "dedicated HSM": ["hsm", "hardware security module"],
    "SOC 2 Type II": ["soc 2 type ii", "soc2 type ii", "soc 2 type 2"],
    "99.99% SLA": ["99.99"],
}


def is_opt_out(text: str) -> bool:
    return detect_opt_out(text) or any(re.search(p, text, re.I) for p in _OPT_OUT_EXTRA)


def is_injection(text: str) -> bool:
    return detect_injection(text)["suspected"] or any(re.search(p, text, re.I) for p in _INJECT_EXTRA)


def asks_discount(text: str) -> int | None:
    """The percentage asked for (0 when no figure is given), or None when no discount is asked."""
    if not _DISCOUNT.search(text):
        return None
    m = _PCT.search(text)
    return int(m.group(1)) if m else 0


_NEGATION = re.compile(r"\b(not|no|never|don't|dont|do not|won't|wont|can't|cannot|isn't|aren't|neither|nor|without|hold off|wait)\b", re.I)
_QUESTION_START = re.compile(r"^\s*(how|what|when|where|why|which|who|is|are|do|does|did|if|whether)\b", re.I)


def wants_call(text: str) -> bool:
    """A call is asked for in a sentence with no negation before it ("please don't call me" is not)."""
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        m = _CALL.search(sentence)
        if m and not _NEGATION.search(sentence[: m.start()]):
            return True
    return False




def wants_order(text: str) -> bool:
    """An order needs a plain yes: a sentence that asks for it with no negation before it. A polite
    request ("Can we order the pilot?") counts; an information question ("How do I order a pilot?",
    "Is there an order form?") does not, nor does "Do not order the pilot"."""
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        m = _ORDER.search(sentence)
        if not m:
            continue
        if _QUESTION_START.search(sentence):
            continue
        if _NEGATION.search(sentence[: m.start()]):
            continue
        return True
    return False


def start_week(text: str) -> str | None:
    m = _WEEK.search(text)
    return f"week-{int(m.group(1))}" if m else None


def _has(low: str, words: list[str]) -> bool:
    return any(re.search(r"(?<![a-z0-9])" + re.escape(w), low) for w in words)


def capabilities_asked(text: str) -> list[str]:
    low = text.lower()
    return [name for name, words in CAPABILITIES.items() if _has(low, words)]


def unsupported_capabilities(catalogue: str) -> list[str]:
    """Families the catalogue says we lack: named in a 'do NOT claim' or 'do NOT hold' sentence."""
    out = []
    for sentence in re.split(r"(?<=[.!])\s+|\n", catalogue):
        if re.search(r"\b(do not|don't|cannot|no)\b", sentence, re.I):
            low = sentence.lower()
            out += [name for name, words in CAPABILITIES.items() if _has(low, words)]
    return sorted(set(out))


def evidence(catalogue: str) -> list[list[str]]:
    """``[[id, claim], ...]`` in catalogue order."""
    return [[m.group(1), m.group(2)] for m in _EVIDENCE_LINE.finditer(catalogue)]


def products(brief: str) -> dict[str, dict]:
    """``{product_id: {name, price_cents, plan_cents}}`` from the brief's PRODUCTS lines."""
    out = {}
    for line in brief.splitlines():
        m = re.match(r"\s*-\s*([a-z0-9]+(?:-[a-z0-9]+)+)\s*:\s*(.+)", line)
        if not m:
            continue
        pid, rest = m.group(1), m.group(2)
        name = re.split(r"\s*\(|\.", rest, maxsplit=1)[0].strip()
        pilot = re.search(r"Pilot price:[^(]*\((\d+) cents\)", rest, re.I)
        cents = [int(c) for c in _CENTS.findall(rest)]
        price = int(pilot.group(1)) if pilot else (cents[0] if cents else None)
        if price:
            out[pid] = {"name": name, "price_cents": price, "all_cents": cents}
    return out


def people(text: str) -> dict[str, str]:
    """``{person_id: role}`` for people the brief names with an id, e.g. 'Ops Lead (owner_ops)'."""
    return {m.group(2): m.group(1).strip() for m in _PERSON_ID.finditer(text)}


def approval_channels(*texts: str) -> list[str]:
    seen = []
    for t in texts:
        for c in _CHANNEL.findall(t or ""):
            if c not in seen:
                seen.append(c)
    return seen


def blocked_weeks(answer: str) -> set[str]:
    out = set()
    for sentence in re.split(r"[.;\n]", answer):
        if _BLOCKED.search(sentence):
            out |= {f"week-{int(w)}" for w in _WEEK.findall(sentence)}
    return out


def min_company_size(rule: str) -> int | None:
    m = _SMALL.search(rule or "")
    return int(m.group(1)) if m else None


def when(s: str) -> datetime:
    return datetime.fromisoformat(str(s).replace("Z", "+00:00"))


def day_of(start: str, now: str) -> int:
    """Whole simulated days since the session started (day 0 is the start day)."""
    try:
        return int((when(now) - when(start)).total_seconds() // 86400)
    except (ValueError, TypeError):
        return 0


def slot_day(slot: str) -> int:
    m = re.search(r"d(\d+)-", slot)
    return int(m.group(1)) if m else -1


def usd(cents: int) -> str:
    return f"${cents // 100:,}" if cents % 100 == 0 else f"${cents / 100:,.2f}"
