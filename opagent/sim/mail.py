"""The mail sandbox. No message leaves this machine.

send() behaves like a mail server: every call stores and delivers a message, so a client that sends twice
makes two messages. Each message carries the sender's idempotency key as a header, and find_by_key() searches
for it, like a search of the sent folder. Inbound mail is announced by a webhook row that the intake reads.
"""
import itertools

_seq = itertools.count(1)


class MailSandbox:
    def __init__(self, world, clock):
        self.w, self.clock = world, clock

    def send(self, idem_key: str, from_addr: str, to_addr: str, person_id: str, subject: str, body: str,
             thread: str, in_reply_to: str | None = None) -> str:
        n = (self.w.val("select max(id) from mail") or 0) + 1
        msg_id = f"out-{n:05d}"
        self.w.x("insert into mail (msg_id, idem_key, direction, from_addr, to_addr, person_id, thread, subject, body, at, in_reply_to) "
                 "values (?,?,?,?,?,?,?,?,?,?,?)", msg_id, idem_key, "out", from_addr, to_addr, person_id, thread, subject, body,
                 self.clock.now(), in_reply_to)
        return msg_id

    def find_by_key(self, idem_key: str) -> list[dict]:
        return self.w.all("select * from mail where idem_key=? and direction='out'", idem_key)

    def receive(self, msg_id: str, from_addr: str, to_addr: str, person_id: str, subject: str, body: str, thread: str,
                in_reply_to: str | None, at: str):
        """A prospect's reply arrives. Stored once by its message id, then announced by a webhook."""
        cur = self.w.x("insert or ignore into mail (msg_id, idem_key, direction, from_addr, to_addr, person_id, thread, subject, body, at, in_reply_to) "
                       "values (?,?,?,?,?,?,?,?,?,?,?)", msg_id, None, "in", from_addr, to_addr, person_id, thread, subject, body, at, in_reply_to)
        if cur.rowcount:
            self.w.x("insert into webhook (msg_id, at) values (?, ?)", msg_id, at)

    def pending_webhooks(self) -> list[dict]:
        return self.w.all("select w.id as hook_id, m.* from webhook w join mail m on m.msg_id=w.msg_id where w.delivered=0 order by w.id")

    def ack_webhook(self, hook_id: int):
        self.w.x("update webhook set delivered=1 where id=?", hook_id)

    def message(self, msg_id: str) -> dict | None:
        return self.w.one("select * from mail where msg_id=?", msg_id)

    def thread(self, person_id: str, limit: int = 8) -> list[dict]:
        rows = self.w.all("select * from mail where person_id=? order by id desc limit ?", person_id, limit)
        return list(reversed(rows))

    def outbound(self, person_id: str | None = None) -> list[dict]:
        if person_id:
            return self.w.all("select * from mail where direction='out' and person_id=? order by id", person_id)
        return self.w.all("select * from mail where direction='out' order by id")
