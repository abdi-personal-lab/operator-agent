"""Virtual clock. The time lives in the operator database, so a restarted process resumes at the same moment."""
from datetime import datetime, timedelta, timezone

FMT = "%Y-%m-%dT%H:%M:%SZ"


def parse(s: str) -> datetime:
    return datetime.strptime(s, FMT).replace(tzinfo=timezone.utc)


def fmt(d: datetime) -> str:
    return d.astimezone(timezone.utc).strftime(FMT)


def add(s: str, days: float = 0, hours: float = 0, minutes: float = 0) -> str:
    return fmt(parse(s) + timedelta(days=days, hours=hours, minutes=minutes))


def next_business_day(s: str, hour: int = 14) -> str:
    d = parse(s) + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return fmt(d.replace(hour=hour, minute=0, second=0))


class Clock:
    def __init__(self, db, start: str = "2027-01-04T08:00:00Z"):
        self.db = db
        if db.get_meta("now") is None:
            db.set_meta("now", start)
            db.set_meta("start", start)

    def now(self) -> str:
        return self.db.get_meta("now")

    def start(self) -> str:
        return self.db.get_meta("start")

    def set(self, s: str):
        self.db.set_meta("now", s)

    def day(self, s: str | None = None) -> int:
        """Day number in the cycle, 1-based, counting calendar days."""
        return (parse(s or self.now()).date() - parse(self.start()).date()).days + 1

    def week(self, s: str | None = None) -> int:
        return (self.day(s) - 1) // 7 + 1

    def date(self, s: str | None = None) -> str:
        return (s or self.now())[:10]
