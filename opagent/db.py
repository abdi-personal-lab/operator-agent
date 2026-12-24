"""SQLite storage. Each statement commits on its own (autocommit), so a crash never loses a write that returned.
Use tx() when several writes must land together."""
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

OPERATOR_SCHEMA = """
create table if not exists meta (k text primary key, v text);
create table if not exists registry_versions (
  kind text, id text, version text, hash text, body text, effective_at text, source text,
  primary key (kind, id, version));
create table if not exists memory (
  id integer primary key, scope text not null, subject text not null, kind text not null default 'note',
  text text not null, source text not null, created_at text not null, replaced_by integer, forgotten_at text,
  status text, due_at text);
create index if not exists memory_subject on memory (subject);
create table if not exists suppression (
  email_hash text primary key, person_id text, reason text, created_at text, source text);
create table if not exists checkpoints (thread text primary key, state text not null, updated_at text);
create table if not exists outbox (
  key text primary key, kind text, agent text, person_id text, payload text, state text,
  created_at text, done_at text, note text, attempts integer default 0);
create table if not exists events (
  id text primary key, kind text, subject text, payload text, due_at text, state text,
  created_at text, done_at text, attempts integer default 0, note text, source text);
create table if not exists event_dupes (id integer primary key, event_id text, at text, source text);
create table if not exists approvals (
  id text primary key, kind text, subject text, agent text, payload text, state text,
  requested_at text, decided_at text, reason text, rule text);
create table if not exists traces (
  id integer primary key, step_id text, at text, wall real, agent text, agent_version text, trigger text,
  model text, backend text, context text, tokens_in integer, tokens_out integer, cost_usd real, api_cost_usd real,
  actions text, versions text, note text, turn integer);
create table if not exists pipeline (
  person_id text primary key, team_id text, product_id text, stage text, qualified integer, fit text,
  reason text, updated_at text, follow_ups integer default 0, last_contact_at text);
create table if not exists calls (id text primary key, person_id text, team_id text, at text, qualified integer, booked_at text);
create table if not exists notifications (id integer primary key, at text, kind text, text text);
create table if not exists reports (id text primary key, at text, week integer, text text);
create table if not exists injections (id text primary key, point text, nth integer, kind text, seen integer default 0, fired integer default 0);
"""

WORLD_SCHEMA = """
create table if not exists mail (
  id integer primary key, msg_id text unique, idem_key text, direction text, from_addr text, to_addr text,
  person_id text, thread text, subject text, body text, at text, in_reply_to text);
create index if not exists mail_key on mail (idem_key);
create table if not exists webhook (id integer primary key, msg_id text, at text, delivered integer default 0);
create table if not exists market_state (person_id text primary key, state text);
create table if not exists market_replies (id text primary key, person_id text, due_at text, subject text, body text,
  in_reply_to text, delivered integer default 0);
create table if not exists calendar (id text primary key, person_id text, at text, booked_at text, note text);
create table if not exists fd_orders (order_id text primary key, product_id text, payload text, state text,
  created_at text, updated_at text, history text);
create table if not exists fd_calls (id integer primary key, tool text, order_id text, at text, outcome text);
create table if not exists owner_log (id text primary key, at text, kind text, text text);
"""


class DB:
    def __init__(self, path: str | Path, schema: str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.c = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=30)
        self.c.row_factory = sqlite3.Row
        self.c.execute("pragma journal_mode=wal")
        self.c.execute("pragma synchronous=full")
        self.c.executescript(schema)

    def x(self, sql: str, *args):
        return self.c.execute(sql, args)

    def one(self, sql: str, *args) -> dict | None:
        r = self.c.execute(sql, args).fetchone()
        return dict(r) if r else None

    def all(self, sql: str, *args) -> list[dict]:
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]

    def val(self, sql: str, *args):
        r = self.c.execute(sql, args).fetchone()
        return r[0] if r else None

    @contextmanager
    def tx(self):
        self.c.execute("begin immediate")
        try:
            yield self
            self.c.execute("commit")
        except BaseException:
            self.c.execute("rollback")
            raise

    def get_meta(self, k: str, default=None):
        v = self.val("select v from meta where k=?", k)
        return json.loads(v) if v is not None else default

    def set_meta(self, k: str, v):
        self.x("insert into meta (k, v) values (?, ?) on conflict(k) do update set v=excluded.v", k, json.dumps(v))

    def close(self):
        self.c.close()


def operator_db(path) -> DB:
    return DB(path, OPERATOR_SCHEMA)


def world_db(path) -> DB:
    return DB(path, WORLD_SCHEMA)
