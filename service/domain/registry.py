"""Publish immutable feature layouts and negotiate a caller-supported revision."""

import json
import math
from dataclasses import asdict, dataclass

from .context import FEATURES, integer


@dataclass(frozen=True)
class Schema:
    version: int
    names: tuple[str, ...]
    behavior_window_hours: int
    stale_hours: int
    defaults: dict[str, float]

    @classmethod
    def load(cls, data):
        raw = data.get("names")
        defaults = data.get("defaults")
        if not isinstance(raw, list) or not 1 <= len(raw) <= len(FEATURES):
            raise ValueError("names must list one or more known features")
        if any(name not in FEATURES for name in raw) or len(set(raw)) != len(raw):
            raise ValueError("schema names must be distinct supported features")
        if not isinstance(defaults, dict) or set(defaults) != set(raw):
            raise ValueError("defaults must cover features exactly")
        for field, value in defaults.items():
            if type(value) not in (int, float) or not -10000 <= value <= 10000 or not math.isfinite(value):
                raise ValueError(f"default for {field} must be finite and bounded")
        window = integer(data.get("behavior_window_hours", 72), "behavior_window_hours", 1, 720)
        return cls(integer(data.get("version"), "version", 1), tuple(raw), window,
                   integer(data.get("stale_hours", min(24, window)), "stale_hours", 1, window), defaults.copy())

    def wire(self):
        out = asdict(self)
        out["names"] = list(self.names)
        return out


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS rental_schema_versions(
            version INTEGER PRIMARY KEY, payload TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rental_schema_status(
            version INTEGER PRIMARY KEY REFERENCES rental_schema_versions(version),
            status TEXT NOT NULL CHECK(status IN ('active','retired'))
        )
    """)


def get(db, version):
    row = db.execute("""
        SELECT v.payload,s.status FROM rental_schema_versions v JOIN rental_schema_status s
        ON s.version=v.version WHERE v.version=?
    """, (version,)).fetchone()
    if not row:
        raise ValueError("unknown feature schema revision")
    return Schema.load(json.loads(row["payload"])), row["status"]


def inspect(db, data):
    schema, state = get(db, integer(data.get("version"), "version", 1))
    return {**schema.wire(), "status": state}


def publish(db, data):
    schema = Schema.load(data)
    seen = db.execute("SELECT MAX(version) AS latest FROM rental_schema_versions").fetchone()["latest"] or 0
    if schema.version <= seen:
        previous, state = get(db, schema.version)
        if previous == schema:
            return {**schema.wire(), "status": state}
        raise ValueError("schema revision already has different fields")
    if schema.version != seen + 1:
        raise ValueError("first/additional schema versions must be consecutive")
    db.execute("INSERT INTO rental_schema_versions VALUES(?, ?)",
               (schema.version, json.dumps(schema.wire(), sort_keys=True)))
    db.execute("INSERT INTO rental_schema_status VALUES(?, 'active')", (schema.version,))
    return {**schema.wire(), "status": "active"}


def retire(db, data):
    schema, state = get(db, integer(data.get("version"), "version", 1))
    if state != "retired":
        db.execute("UPDATE rental_schema_status SET status='retired' WHERE version=?", (schema.version,))
    return {"version": schema.version, "status": "retired", "changed": state != "retired"}


def negotiate(db, requested, allowed):
    candidates = set(allowed) & set(requested)
    selectable = set(row["version"] for row in db.execute(
        "SELECT version FROM rental_schema_status WHERE status='active'"
    ))
    versions = [version for version in requested if version in candidates & selectable]
    if not versions:
        raise ValueError("no active feature schema matches the accepted versions")
    selected, _ = get(db, versions[0])
    reason = "preferred" if selected.version == requested[0] else "compatible-version"
    return selected, reason


def status(db, _data):
    rows = db.execute("SELECT version,status FROM rental_schema_status ORDER BY version").fetchall()
    return {"schemas": [dict(row) for row in rows],
            "active": sum(row["status"] == "active" for row in rows)}


def compare(db, data):
    old = integer(data.get("from_version"), "from_version", 1)
    new = integer(data.get("to_version"), "to_version", old)
    before, before_status = get(db, old)
    after, after_status = get(db, new)
    previous_set, next_set = set(before.names), set(after.names)
    return {
        "from_version": old, "to_version": new, "old_status": before_status, "new_status": after_status,
        "current_feature_order": list(after.names), "removed": sorted(previous_set - next_set),
        "added": sorted(next_set - previous_set),
        "defaults_changed": sorted(key for key in previous_set & next_set if before.defaults[key] != after.defaults[key]),
        "same_order": before.names == after.names,
        "window_changed": before.behavior_window_hours != after.behavior_window_hours,
    }


def compatibility(db, data):
    current = integer(data.get("version"), "version", 1)
    earlier = integer(data.get("earlier_version"), "earlier_version", 1, current)
    newer, state = get(db, current)
    baseline, _ = get(db, earlier)
    same_semantics = (newer.behavior_window_hours == baseline.behavior_window_hours
                      and newer.stale_hours == baseline.stale_hours)
    slots = []
    for index, name in enumerate(baseline.names):
        target = newer.names.index(name) if name in newer.names else None
        slots.append({"feature": name, "old_slot": index, "new_slot": target,
                      "default_unchanged": target is not None and baseline.defaults[name] == newer.defaults[name]})
    return {"version": current, "earlier_version": earlier, "status": state,
            "active": state == "active", "slots": slots,
            "behavior_semantics_unchanged": same_semantics,
            "can_read_old_prefix": same_semantics and all(
                row["old_slot"] == row["new_slot"] and row["default_unchanged"] for row in slots
            )}
