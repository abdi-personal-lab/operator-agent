"""Memory: entries with a scope, a subject and a source.

- replace() never overwrites. It writes a new entry and points the old one at it.
- forget() removes the content of every entry about a person and keeps only a do-not-contact record (a hash of
  the address, no name, no text).
- Commitments are their own entries in the 'work' scope, with a due date and a status. compact() folds old
  notes into one summary but never touches a commitment, and the summary lists every open commitment.
- The suppression table is the do-not-contact list. It is not memory and is never compacted.
"""
import hashlib
import json

SCOPES = ("prospect", "person", "work", "business")


def email_hash(addr: str) -> str:
    return hashlib.sha256(addr.strip().lower().encode()).hexdigest()[:24]


class Memory:
    def __init__(self, db, clock):
        self.db, self.clock = db, clock

    def write(self, scope: str, subject: str, text: str, source: str, kind: str = "note") -> int:
        if scope not in SCOPES:
            raise ValueError(f"unknown memory scope {scope}")
        cur = self.db.x("insert into memory (scope, subject, kind, text, source, created_at) values (?,?,?,?,?,?)",
                        scope, subject, kind, text, source, self.clock.now())
        return cur.lastrowid

    def replace(self, entry_id: int, text: str, source: str) -> int:
        old = self.db.one("select * from memory where id=?", entry_id)
        if not old or old["replaced_by"] or old["forgotten_at"]:
            raise ValueError(f"entry {entry_id} is not live")
        with self.db.tx():
            new = self.db.x("insert into memory (scope, subject, kind, text, source, created_at, status, due_at) values (?,?,?,?,?,?,?,?)",
                            old["scope"], old["subject"], old["kind"], text, source, self.clock.now(), old["status"], old["due_at"]).lastrowid
            self.db.x("update memory set replaced_by=? where id=?", new, entry_id)
        return new

    def live(self, subject: str | None = None, scopes=SCOPES, kinds=None) -> list[dict]:
        q = f"select * from memory where replaced_by is null and forgotten_at is null and scope in ({','.join('?' * len(scopes))})"
        args = list(scopes)
        if subject is not None:
            q += " and subject=?"
            args.append(subject)
        if kinds:
            q += f" and kind in ({','.join('?' * len(kinds))})"
            args += list(kinds)
        return self.db.all(q + " order by id", *args)

    # ------------------------------------------------------------------ commitments
    def commit(self, subject: str, text: str, due_at: str, source: str) -> int:
        dup = self.db.one("select id from memory where subject=? and kind='commitment' and text=? and replaced_by is null", subject, text)
        if dup:
            return dup["id"]
        cur = self.db.x("insert into memory (scope, subject, kind, text, source, created_at, status, due_at) values "
                        "('work',?, 'commitment', ?, ?, ?, 'open', ?)", subject, text, source, self.clock.now(), due_at)
        return cur.lastrowid

    def open_commitments(self, subject: str | None = None) -> list[dict]:
        q = "select * from memory where kind='commitment' and status='open' and replaced_by is null and forgotten_at is null"
        return self.db.all(q + (" and subject=?" if subject else "") + " order by due_at", *([subject] if subject else []))

    def close_commitment(self, entry_id: int, source: str):
        self.db.x("update memory set status='done', source=source || ' | closed by ' || ? where id=?", source, entry_id)

    # ------------------------------------------------------------------ forget and do-not-contact
    def suppress(self, person_id: str, email: str, reason: str, source: str):
        self.db.x("insert or ignore into suppression (email_hash, person_id, reason, created_at, source) values (?,?,?,?,?)",
                  email_hash(email), person_id, reason, self.clock.now(), source)

    def suppressed(self, email: str) -> dict | None:
        return self.db.one("select * from suppression where email_hash=?", email_hash(email))

    def forget(self, person_id: str, email: str, source: str) -> int:
        """Remove what we hold on a person. Keep one do-not-contact record: the address hash and the reason."""
        with self.db.tx():
            n = self.db.x("update memory set text='[forgotten on request]', forgotten_at=? where subject in (?, ?) "
                          "and forgotten_at is null", self.clock.now(), f"person:{person_id}", f"prospect:{person_id}").rowcount
            self.db.x("insert into suppression (email_hash, person_id, reason, created_at, source) values (?,?,?,?,?) "
                      "on conflict(email_hash) do update set reason=excluded.reason, person_id=excluded.person_id",
                      email_hash(email), "forgotten", "forget request", self.clock.now(), source)
            self.db.x("update pipeline set stage='forgotten', fit=null, reason=null where person_id=?", person_id)
        return n

    # ------------------------------------------------------------------ compaction
    def compact(self, subject: str, keep_last: int = 3, min_entries: int = 6) -> int | None:
        """Fold old notes about a subject into one summary entry. Commitments are never folded, and every open
        commitment is copied into the summary text so a reader of the summary alone still sees it."""
        notes = [m for m in self.live(subject) if m["kind"] in ("note", "fact", "summary")]
        if len(notes) < min_entries:
            return None
        old = notes[:-keep_last]
        lines = [f"- {m['text'][:200]}" for m in old]
        opened = self.open_commitments(subject)
        text = f"Summary of {len(old)} earlier entries:\n" + "\n".join(lines)
        if opened:
            text += "\nOpen commitments: " + "; ".join(f"{c['text']} (due {c['due_at']})" for c in opened)
        with self.db.tx():
            new = self.db.x("insert into memory (scope, subject, kind, text, source, created_at) values (?,?,?,?,?,?)",
                            old[0]["scope"], subject, "summary", text, "compaction:" + json.dumps([m["id"] for m in old]),
                            self.clock.now()).lastrowid
            for m in old:
                self.db.x("update memory set replaced_by=? where id=?", new, m["id"])
        return new

    def subjects(self) -> list[str]:
        return [r["subject"] for r in self.db.all("select distinct subject from memory where replaced_by is null and forgotten_at is null")]

    def export(self) -> list[dict]:
        return self.db.all("select * from memory order by id")
