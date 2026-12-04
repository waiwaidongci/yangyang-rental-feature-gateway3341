"""Collect point-in-time session features with explicit freshness and scope."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from .context import Request, integer, read, stamp
from .events import history
from .registry import get


BEHAVIOR = frozenset({
    "view_count", "save_count", "unique_listings", "last_activity_hours", "same_district_share",
    "returning_session",
})


def hours_between(later, earlier):
    return (later - earlier).total_seconds() / 3600


def window_start(at, hours):
    age = timedelta(hours=hours)
    return datetime.min if at - datetime.min < age else at - age


def timestamp(dt):
    return dt.isoformat(timespec="seconds") + "Z"


@dataclass(frozen=True)
class Signals:
    window_start: str
    window_hours: int
    stale_hours: int
    district: str
    active_saves: tuple[str, ...]
    views: int
    listings: int
    matched: int
    events: int
    last: str | None
    age: float | None
    days: int

    @property
    def status(self):
        if self.age is None:
            return "cold-start"
        if self.age >= self.stale_hours:
            return "behavior-stale"
        return "ready"

    def features(self):
        if self.status != "ready":
            return {}
        return {
            "view_count": self.views,
            "save_count": len(self.active_saves),
            "unique_listings": self.listings,
            "last_activity_hours": round(self.age, 6),
            "same_district_share": round(self.matched / self.events, 6),
            "returning_session": int(self.days >= 2),
        }

    def diagnostics(self):
        return {
            "window_start": self.window_start,
            "window_hours": self.window_hours,
            "stale_hours": self.stale_hours,
            "decision": self.status,
            "visible_events": self.events,
            "distinct_utc_days": self.days,
            "latest_activity": self.last,
        }


def reduce(rows, district, as_of, start, schema):
    latest_save = {}
    dates = set()
    listings = set()
    view_count = 0
    matching = 0
    for event in rows:
        listing = event["listing"]
        kind = event["kind"]
        listings.add(listing)
        dates.add(event["happened_at"][:10])
        if kind == "view":
            view_count += 1
        else:
            latest_save[listing] = kind == "save"
        if event["district"] == district:
            matching += 1
    last = rows[-1]["happened_at"] if rows else None
    age = hours_between(as_of, stamp(last, "happened_at")) if last else None
    return Signals(
        window_start=start,
        window_hours=schema.behavior_window_hours,
        stale_hours=schema.stale_hours,
        district=district,
        active_saves=tuple(sorted(listing for listing, active in latest_save.items() if active)),
        views=view_count,
        listings=len(listings),
        matched=matching,
        events=len(rows),
        last=last,
        age=age,
        days=len(dates),
    )


def compute(db, request, schema):
    at = stamp(request.as_of, "as_of")
    start = timestamp(window_start(at, schema.behavior_window_hours))
    rows = history(db, request.session, start, request.as_of)
    return reduce(rows, request.district, at, start, schema)


def contextual(request):
    return {
        "query_terms": request.query_terms,
        "budget_band": request.budget_band,
        "requested_results": request.results,
    }


def summarize(db, data):
    request = Request.load(data)
    contract = read(db, data)
    version = integer(data.get("version"), "version", 1)
    if not request.behavior_enabled or not contract["behavior_enabled"]:
        raise ValueError("behavior summaries require consent and consumer access")
    if version not in request.accepted_versions or version not in contract["allowed_versions"]:
        raise ValueError("summary version must be accepted by caller and consumer")
    schema, state = get(db, version)
    if state != "active":
        raise ValueError("summary version must be active")
    signals = compute(db, request, schema)
    return {
        "session": request.session,
        "schema_version": schema.version,
        "features": signals.features(),
        "diagnostics": signals.diagnostics(),
    }
