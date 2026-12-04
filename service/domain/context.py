"""Validate caller-provided feature context and record compatible route contracts."""

import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime


CODE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
CHANNELS = ("web", "mobile", "desk")
SORT_CODES = ("match", "recent", "price")
FEATURES = ("view_count", "save_count", "unique_listings", "last_activity_hours", "same_district_share",
            "query_terms", "budget_band", "requested_results", "returning_session")


def code(value, field):
    if not isinstance(value, str) or not CODE.fullmatch(value):
        raise ValueError(f"{field} must be a lowercase code (1–64 characters)")
    return value


def integer(value, field, low=0, high=1000000):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{field} must be an integer between {low} and {high}")
    return value


def stamp(value, field):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
        raise ValueError(f"{field} must be a UTC timestamp")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as error:
        raise ValueError(f"{field} must be a UTC timestamp to second precision") from error


@dataclass(frozen=True)
class Request:
    consumer: str
    accepted_versions: tuple[int, ...]
    session: str
    channel: str
    district: str
    as_of: str
    query_terms: int
    budget_band: int
    results: int
    sort: str
    behavior_enabled: bool

    @classmethod
    def load(cls, data):
        versions = data.get("accepted_versions")
        if not isinstance(versions, list) or not 1 <= len(versions) <= 8:
            raise ValueError("accepted_versions must contain one to eight schema revisions")
        choices = tuple(integer(value, "accepted_version", 1) for value in versions)
        if len(set(choices)) != len(choices):
            raise ValueError("accepted_versions cannot repeat a revision")
        channel = data.get("channel")
        if channel not in CHANNELS:
            raise ValueError("channel must be web, mobile or desk")
        sort = data.get("sort", "match")
        if sort not in SORT_CODES:
            raise ValueError("sort is unsupported")
        query = data.get("query", "")
        if not isinstance(query, str) or len(query) > 240:
            raise ValueError("query must be text with at most 240 characters")
        enabled = data.get("behavior_enabled", True)
        if type(enabled) is not bool:
            raise ValueError("behavior_enabled must be boolean")
        stamp(data.get("as_of"), "as_of")
        budget = integer(data.get("budget_cents", 0), "budget_cents", 0, 10000000)
        return cls(code(data.get("consumer"), "consumer"), choices, code(data.get("session"), "session"),
                   channel, code(data.get("district"), "district"), data["as_of"], len(query.split()),
                   min(10, budget // 100000), integer(data.get("results", 20), "results", 1, 100), sort, enabled)

    def wire(self):
        values = asdict(self)
        values["accepted_versions"] = list(self.accepted_versions)
        return values


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS rental_consumers(
            consumer TEXT PRIMARY KEY, revision INTEGER NOT NULL, allowed_versions TEXT NOT NULL,
            behavior_enabled INTEGER NOT NULL CHECK(behavior_enabled IN (0,1))
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rental_consumer_history(
            consumer TEXT NOT NULL REFERENCES rental_consumers(consumer), revision INTEGER NOT NULL,
            allowed_versions TEXT NOT NULL, behavior_enabled INTEGER NOT NULL,
            PRIMARY KEY(consumer, revision)
        )
    """)


def read(db, data):
    consumer = code(data.get("consumer"), "consumer")
    row = db.execute("SELECT * FROM rental_consumers WHERE consumer=?", (consumer,)).fetchone()
    if not row:
        raise ValueError("unknown feature consumer")
    return {"consumer": consumer, "revision": row["revision"], "allowed_versions": json.loads(row["allowed_versions"]),
            "behavior_enabled": bool(row["behavior_enabled"])}


def publish(db, data):
    consumer = code(data.get("consumer"), "consumer")
    revision = integer(data.get("revision"), "revision", 1)
    raw = data.get("allowed_versions")
    if not isinstance(raw, list) or not 1 <= len(raw) <= 8:
        raise ValueError("allowed_versions must contain one to eight revisions")
    allowed = sorted({integer(value, "allowed_version", 1) for value in raw})
    if len(allowed) != len(raw):
        raise ValueError("allowed_versions contains duplicate revisions")
    enabled = data.get("behavior_enabled", True)
    if type(enabled) is not bool:
        raise ValueError("behavior_enabled must be boolean")
    result = {"consumer": consumer, "revision": revision, "allowed_versions": allowed, "behavior_enabled": enabled}
    current = db.execute("SELECT revision FROM rental_consumers WHERE consumer=?", (consumer,)).fetchone()
    before = current["revision"] if current else 0
    if before and before == revision:
        if read(db, data) == result:
            return result
        raise ValueError("consumer revision already has a different contract")
    if revision != before + 1:
        raise ValueError("consumer revision must be consecutive")
    db.execute("""
        INSERT INTO rental_consumers VALUES(?, ?, ?, ?)
        ON CONFLICT(consumer) DO UPDATE SET revision=excluded.revision,
            allowed_versions=excluded.allowed_versions, behavior_enabled=excluded.behavior_enabled
    """, (consumer, revision, json.dumps(allowed), int(enabled)))
    db.execute("INSERT INTO rental_consumer_history VALUES(?, ?, ?, ?)",
               (consumer, revision, json.dumps(allowed), int(enabled)))
    return result


def inspect(db, data):
    req = Request.load(data)
    contract = read(db, data)
    return {"context": req.wire(), "consumer_revision": contract["revision"],
            "eligible_versions": [n for n in req.accepted_versions if n in contract["allowed_versions"]],
            "behavior_allowed": req.behavior_enabled and contract["behavior_enabled"]}


def history(db, data):
    live = read(db, data)
    rows = db.execute("""
        SELECT revision,allowed_versions,behavior_enabled FROM rental_consumer_history
        WHERE consumer=? ORDER BY revision DESC LIMIT ?
    """, (live["consumer"], integer(data.get("limit", 20), "limit", 1, 100)))
    return {"consumer": live["consumer"], "current_revision": live["revision"], "revisions": [
        {"revision": row["revision"], "allowed_versions": json.loads(row["allowed_versions"]),
         "behavior_enabled": bool(row["behavior_enabled"])} for row in rows
    ]}
