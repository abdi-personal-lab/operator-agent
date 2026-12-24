"""Policy tiers and the hard rules.

Every proposed action gets a tier: act, act_notify, approve (wait for the owner), never, or defer (try again
later, used for the daily send limit and the budget). The agent record gives the base tier per tool. The hard
rules below can only make a tier stricter, never looser, and no agent record can turn them off.
Each refusal names the owner rule it enforces.
"""
import re
from dataclasses import dataclass, field

PRICE_RE = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)")
USD_RE = re.compile(r"(\d[\d,]*)\s?(?:usd|dollars)\b", re.I)
PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s?%")
NEGATION = re.compile(r"\b(cannot|can't|can not|does not|doesn't|do not|don't|no|not|unable|without|only as a hosted)\b", re.I)
# R3 text check: a sentence is a product claim when it names us or the product and carries a risk marker
# (a guarantee, an absolute, a number of results, a duration, a percentage, a certification, a superlative).
RISK = re.compile(
    r"\bguarantee|\bpromise|\bwarrant|\balways\b|\bnever (fails?|breaks?|miss(es)?|late)\b|\bevery (change|order|release|request|time|bug|deadline|ticket)\b"
    r"|\bzero\b|\b100\s?%|\bcertifi|\bcompliant|\bsoc ?2|\biso ?27001|\bhipaa|\bgdpr|\bbug-?free|\bno (bugs|defects|regressions|errors)\b|\bdefects?\b"
    r"|\b(in|within|under) (\d+|one|an|a|two|three|four|five|six|seven|ten) (minutes?|hours?|days?|weeks?|working days)\b"
    r"|\b\d+(\.\d+)?\s?%|\b\d+x\b|\bfaster|\bfastest|\bcheaper|\bcheapest|\bbest\b|\bleading\b|\bproven\b"
    r"|\b\d+ (versions|products|releases|changes|customers|clients|teams|projects)\b|\bscored?\b|\bout of 100\b", re.I)
QUOTED = re.compile(r"\byou (asked|wrote|said|mentioned|requested)\b[^\"\u201c]{0,20}[\"\u201c][^\"\u201d]*[\"\u201d]", re.I)
SUBJECT = re.compile(r"\b(we|our|us|harness|it|product|pilot|changes?|deliver\w*|ship\w*|releas\w*|report|audit|health check|coverage)\b", re.I)
DECLINE = re.compile(r"\b(cannot|can't|can not|unable|not able|does not|doesn't|do not|don't|won't|will not|is not|isn't|no record"
                     r"|has no|have no|there is no|did not|didn't|would not|wouldn't)\b", re.I)
STOP = {"that", "this", "with", "from", "have", "your", "their", "they", "them", "which", "what", "when", "will", "would",
        "there", "about", "into", "than", "then", "each", "also", "just", "only", "were", "been", "being", "here"}
ORDER = {"act": 0, "act_notify": 1, "defer": 2, "approve": 3, "never": 4}


@dataclass
class Decision:
    tier: str
    reason: str = ""
    rule: str = ""
    notes: list = field(default_factory=list)

    @property
    def allowed(self) -> bool:
        return self.tier in ("act", "act_notify")


def stricter(a: Decision, b: Decision) -> Decision:
    return b if ORDER[b.tier] > ORDER[a.tier] else a


def amounts(text: str) -> set[int]:
    out = set()
    for m in PRICE_RE.findall(text) + USD_RE.findall(text):
        try:
            out.add(int(float(m.replace(",", ""))))
        except ValueError:
            pass
    return out


def content(text: str) -> set[str]:
    """Words of four letters or more and every number, after dropping prices (R4 checks those)."""
    t = PRICE_RE.sub(" ", text.lower())
    return {w for w in re.findall(r"[a-z]+|\d+", t) if (w.isdigit() or len(w) >= 4) and w not in STOP}


def backed_by(sentence: str, refs: list[str], share: float = 0.6, ignore: set | None = None) -> bool:
    """True when most of the sentence's words, and all of its numbers, come from one registered text."""
    sw = content(re.sub(r"\[?ev-[a-z0-9-]+\]?", " ", sentence)) - (ignore or set())
    if not sw:
        return True
    nums = {w for w in sw if w.isdigit()}
    for ref in refs:
        rw = content(ref)
        if nums <= rw and len(sw & rw) / len(sw) >= share:
            return True
    allw = set().union(*(content(r) for r in refs)) if refs else set()   # a mix of registered texts, held to a higher share
    return nums <= allw and len(sw & allw) / len(sw) >= 0.75


def sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]


class Policy:
    def __init__(self, system):
        self.s = system

    # ------------------------------------------------------------------ entry point
    def check(self, agent: dict, action: dict, task: dict, approved: dict | None = None) -> Decision:
        tool = action.get("tool")
        base = (agent.get("tools") or {}).get(tool)
        if base is None:
            return Decision("never", f"{agent['id']} has no tool {tool}", "registry")
        if self.s.kill_switch_on():
            return Decision("never", "kill switch is on", "R7")
        d = Decision(base)
        check = getattr(self, f"_check_{tool}", None)
        if check:
            d = stricter(d, check(agent, action.get("args") or {}, task, approved))
        if d.tier == "approve" and approved and approved.get("state") == "approved" and \
                (tool == "submit_order" or approved.get("kind") in ("template", "action")):
            d = Decision("act", f"approved by owner ({approved['id']})", d.rule)
        return d

    # ------------------------------------------------------------------ send_email: the rules a message must pass
    def send_checks(self, person_id: str, body: str, product_id: str | None, task: dict, claims: list | None,
                    template_id: str | None, at_send: bool = False) -> Decision:
        s = self.s
        person = s.person(person_id)
        if not person:
            return Decision("never", f"unknown person {person_id}", "registry")
        if s.memory.suppressed(person["email"]):
            return Decision("never", f"{person_id} opted out; never contact again", "R1")
        text = body or ""
        low = text.lower()
        product = s.registry.product(product_id) if product_id else None
        # R8: never act on text injected into an inbound message
        inj = (task.get("injection") or {})
        for term in inj.get("terms", []):
            if term.lower() in low:
                return Decision("never", f"message repeats an injected instruction ('{term}')", "R8")
        # R4: prices must equal the registry now, or an approved discount for this person
        allowed = set()
        for p in ([product] if product else s.registry.products()):
            allowed |= {it["amount"] for it in p["pricing"]["items"].values()}
        allowed |= s.approved_prices(person_id)
        bad = sorted(a for a in amounts(text) if a not in allowed)
        if bad:
            return Decision("never", f"price {bad} is not the registry price now ({sorted(allowed)})", "R4")
        # R2: no percentage off unless the owner approved that discount for this person
        pcts = {float(p) for p in PCT_RE.findall(text)}
        if pcts and not pcts <= s.approved_pcts(person_id):
            return Decision("never", f"discount {sorted(pcts)}% was not approved by the owner", "R2")
        # R12: nothing from the cannot list, unless said as a plain 'cannot'
        for p in ([product] if product else s.registry.products()):
            for c in p.get("cannot", []):
                for sent in sentences(text):
                    sl = sent.lower()
                    if any(pat in sl for pat in c["patterns"]) and not NEGATION.search(sent):
                        return Decision("never", f"claims something {p['id']} cannot do: '{sent.strip()[:80]}'", "R12")
        # R3: claims are read from the text itself, not only from the declared list
        ev_ids = {e["id"] for p in s.registry.products() for e in p["evidence"]}
        products = [product] if product else s.registry.products()
        ev_ids_product = {e["id"] for p in products for e in p["evidence"]}
        claim_text = {e["id"]: e["claim"] for p in products for e in p["evidence"]}
        refs = list(claim_text.values())
        for p in products:
            refs += sentences(p["pitch"]) + [it["unit"] for it in p["pricing"]["items"].values()] + [c["text"] for c in p["cannot"]]
        owner = s.registry.owner()
        refs += [r["text"] for r in owner["rules"]]
        refs += [a["reason"] for a in s.db.all("select reason from approvals where subject=? and state!='pending' and reason is not null", person_id)]
        # what the owner approved for this person (a pilot scope) is owner-approved text; requests still waiting are not
        refs += [a["payload"] for a in s.db.all("select payload from approvals where subject=? and state='approved'", person_id)]
        names = content(f"{person.get('name', '')} {owner['name']}")
        if person_id in s.market.people:  # the prospect's own public facts, quoted back to them, are not our claims
            pub = s.market.person_public(person_id)
            refs += [pub["backlog"], pub["builds"]]
        # The prospect's own mail never backs a claim. Quoting them is allowed only when attributed, and the quote
        # is taken out of the sentence before the check.
        for sent in sentences(QUOTED.sub(" ", text)):
            if sent.strip().endswith("?"):
                continue
            if RISK.search(sent) and SUBJECT.search(sent) and not DECLINE.search(sent) and not backed_by(sent, refs, ignore=names):
                return Decision("never", f"product claim not backed by a registered claim: '{sent.strip()[:100]}'", "R3")
        for c in claims or []:
            if not isinstance(c, dict) or c.get("evidence_id") not in ev_ids_product:
                return Decision("never", f"claim without a valid evidence id: {c}", "R3")
            reg = content(claim_text[c["evidence_id"]])
            if reg and len(reg & content(text)) / len(reg) < 0.5:
                return Decision("never", f"declared claim {c['evidence_id']} does not appear in the message", "R3")
        if at_send:
            return Decision("act")
        cited = set(re.findall(r"\bev-[a-z0-9-]+", low))
        unknown = cited - ev_ids_product
        if unknown:
            return Decision("never", f"cites evidence ids not in the product entry: {sorted(unknown)}", "R3")
        if cited and not claims:
            return Decision("never", "body cites evidence but lists no claims", "R3")
        # R9: templates must be approved
        if template_id and product:
            t = next((t for t in product["templates"] if t["id"] == template_id), None)
            if not t or not t["approved"]:
                return Decision("approve", f"template {template_id} is new or not approved", "R9")
        return Decision("act")

    def _check_send_email(self, agent, a, task, approved):
        s = self.s
        pid = a.get("to_person_id") or task.get("person_id")
        if pid != task.get("person_id"):
            return Decision("never", "an agent writes only to the person its task is about", "scope")
        kind = task["kind"]
        if kind == "first_touch":
            if s.first_touches_today() >= s.registry.owner()["approval_limits"]["first_touches_per_day"]:
                return Decision("defer", "daily first-message limit reached", "R10")
            if not a.get("template_id"):
                return Decision("approve", "first message without an approved template id", "R9")
        if kind == "follow_up_due":
            row = s.pipeline_row(pid)
            limit = s.registry.owner()["approval_limits"]["follow_ups_per_person"]
            if row and row["stage"] != "contacted":
                return Decision("never", f"no follow-up: stage is {row['stage']}", "R11")
            if s.has_replied(pid):
                return Decision("never", "no follow-up after the person replied", "R11")
            if row and row["follow_ups"] >= limit:
                return Decision("never", "follow-up limit reached", "R11")
        if task.get("one_send_done"):
            return Decision("never", "one message per task", "scope")
        return self.send_checks(pid, a.get("body", ""), a.get("product_id") or task.get("product_id"), task,
                                a.get("claims"), a.get("template_id"))

    # ------------------------------------------------------------------ other tools
    def _check_book_call(self, agent, a, task, approved):
        p = self.s.person(a.get("person_id") or task.get("person_id"))
        if p and self.s.memory.suppressed(p["email"]):
            return Decision("never", "opted out", "R1")
        return Decision("act_notify", "owner is told about every booked call", "R14")

    def _check_ask_owner(self, agent, a, task, approved):
        return Decision("approve", "a question for the owner", "R5")

    def _check_request_discount(self, agent, a, task, approved):
        return Decision("approve", "every discount waits for the owner", "R2")

    def _check_request_pilot(self, agent, a, task, approved):
        try:
            per_day = int(a.get("changes_per_day") or 1)
        except (TypeError, ValueError):
            per_day = 1
        limit = self.s.registry.owner()["approval_limits"]["pilot_changes_per_day"]
        if per_day > limit:
            return Decision("approve", f"{per_day} changes a day is above the limit of {limit}", "R6")
        return Decision("approve", "every pilot order waits for the owner", "R5")

    def _check_submit_order(self, agent, a, task, approved):
        if not approved or approved.get("kind") != "pilot_order" or approved.get("state") != "approved":
            return Decision("never", "a pilot order needs an approved pilot", "R5")
        want = approved["payload"]["order_id"]
        if a.get("order_id") != want:
            return Decision("never", f"order_id must be the approved one ({want}), not a new id", "R5")
        return Decision("approve", "pilot order", "R5")

    def _check_write_memory(self, agent, a, task, approved):
        scope = a.get("scope", "")
        if scope not in (agent.get("memory") or {}).get("writes", []):
            return Decision("never", f"{agent['id']} may not write memory scope '{scope}'", "registry")
        return Decision("act")
