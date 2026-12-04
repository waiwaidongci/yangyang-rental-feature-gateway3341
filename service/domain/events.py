"""Accept append-only listing behavior and support scoped erasure and corrections."""

import hashlib
import json
from datetime import timedelta

from .context import code, integer, stamp


KINDS = ("view", "save", "unsave")


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS rental_events(
            event_id TEXT PRIMARY KEY, session TEXT NOT NULL, listing TEXT NOT NULL, district TEXT NOT NULL,
            happened_at TEXT NOT NULL, received_at TEXT NOT NULL, kind TEXT NOT NULL,
            signal TEXT NOT NULL, retracted INTEGER NOT NULL DEFAULT 0
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS rental_session_activity
        ON rental_events(session, happened_at, received_at)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rental_erasure_marks(
            session TEXT PRIMARY KEY, cutoff TEXT NOT NULL
        )
    """)


def payload(data):
    fields = {name: code(data.get(name), name) for name in ("event_id", "session", "listing", "district")}
    at = stamp(data.get("happened_at"), "happened_at")
    seen = stamp(data.get("received_at"), "received_at")
    if not timedelta(0) <= seen - at <= timedelta(days=2):
        raise ValueError("received_at may lag at most 48 hours after happened_at")
    kind = data.get("kind")
    if kind not in KINDS:
        raise ValueError("kind must be view, save or unsave")
    return {**fields, "happened_at": data["happened_at"], "received_at": data["received_at"], "kind": kind}


def fingerprint(event):
    return hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()


def record(db, data):
    event = payload(data)
    mark = db.execute("SELECT cutoff FROM rental_erasure_marks WHERE session=?", (event["session"],)).fetchone()
    if mark and (event["happened_at"] <= mark["cutoff"] or event["received_at"] <= mark["cutoff"]):
        raise ValueError("event is on or before the session erasure marker")
    signal = fingerprint(event)
    prior = db.execute("SELECT signal,retracted FROM rental_events WHERE event_id=?", (event["event_id"],)).fetchone()
    if prior:
        if prior["signal"] != signal:
            raise ValueError("event id already identifies another event")
        return {"event_id": event["event_id"], "recorded": False, "retracted": bool(prior["retracted"])}
    db.execute("INSERT INTO rental_events VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0)", (
        event["event_id"], event["session"], event["listing"], event["district"],
        event["happened_at"], event["received_at"], event["kind"], signal,
    ))
    return {"event_id": event["event_id"], "recorded": True, "retracted": False}


def retract(db, data):
    event_id = code(data.get("event_id"), "event_id")
    session = code(data.get("session"), "session")
    exists = db.execute("SELECT retracted FROM rental_events WHERE event_id=? AND session=?",
                        (event_id, session)).fetchone()
    if not exists:
        raise ValueError("no such session event")
    db.execute("UPDATE rental_events SET retracted=1 WHERE event_id=? AND session=?", (event_id, session))
    return {"event_id": event_id, "retracted": True, "changed": not bool(exists["retracted"])}


def erase(db, data):
    session = code(data.get("session"), "session")
    stamp(data.get("cutoff"), "cutoff")
    cutoff = data["cutoff"]
    current = db.execute("SELECT cutoff FROM rental_erasure_marks WHERE session=?", (session,)).fetchone()
    if current and cutoff < current["cutoff"]:
        raise ValueError("session erasure cannot move backward")
    removed = db.execute("DELETE FROM rental_events WHERE session=? AND happened_at<=?", (session, cutoff))
    db.execute("""
        INSERT INTO rental_erasure_marks VALUES(?, ?)
        ON CONFLICT(session) DO UPDATE SET cutoff=excluded.cutoff
    """, (session, cutoff))
    return {"session": session, "cutoff": cutoff, "discarded": removed.rowcount}


def history(db, session, start, as_of):
    return db.execute("""
        SELECT listing,district,happened_at,received_at,kind,event_id FROM rental_events
        WHERE session=? AND happened_at BETWEEN ? AND ? AND received_at<=? AND retracted=0
        ORDER BY happened_at,received_at,event_id
    """, (session, start, as_of, as_of)).fetchall()


def status(db, data):
    session = code(data.get("session"), "session")
    raw = db.execute("""
        SELECT kind,retracted,COUNT(*) AS entries FROM rental_events
        WHERE session=? GROUP BY kind,retracted ORDER BY kind,retracted
    """, (session,)).fetchall()
    cutoff = db.execute("SELECT cutoff FROM rental_erasure_marks WHERE session=?", (session,)).fetchone()
    return {
        "session": session, "erased_through": cutoff["cutoff"] if cutoff else None,
        "active_count": sum(entry["entries"] for entry in raw if not entry["retracted"]),
        "retracted_count": sum(entry["entries"] for entry in raw if entry["retracted"]),
        "counts_by_type": {entry["kind"]: entry["entries"] for entry in raw if not entry["retracted"]},
    }


def arrivals(db, data):
    session = code(data.get("session"), "session")
    limit = integer(data.get("limit", 20), "limit", 1, 100)
    entries = db.execute("""
        SELECT event_id,kind,happened_at,received_at FROM rental_events WHERE session=? AND retracted=0
        ORDER BY received_at DESC,event_id LIMIT ?
    """, (session, limit)).fetchall()
    return {"session": session, "events": [
        {"event_id": row["event_id"], "kind": row["kind"],
         "lag_seconds": int((stamp(row["received_at"], "received_at") -
                             stamp(row["happened_at"], "happened_at")).total_seconds())} for row in entries
    ]}


def listing_history(db, data):
    session = code(data.get("session"), "session")
    listing = code(data.get("listing"), "listing")
    limit = integer(data.get("limit", 20), "limit", 1, 100)
    stamp(data.get("as_of"), "as_of")
    entries = db.execute("""
        SELECT event_id,happened_at,received_at,kind,district FROM rental_events
        WHERE session=? AND listing=? AND received_at<=? AND retracted=0
        ORDER BY happened_at DESC,received_at DESC,event_id DESC LIMIT ?
    """, (session, listing, data["as_of"], limit)).fetchall()
    last_change = db.execute("""
        SELECT kind FROM rental_events
        WHERE session=? AND listing=? AND received_at<=? AND retracted=0 AND kind IN ('save','unsave')
        ORDER BY happened_at DESC,received_at DESC,event_id DESC LIMIT 1
    """, (session, listing, data["as_of"])).fetchone()
    return {"session": session, "listing": listing, "saved": bool(last_change and last_change["kind"] == "save"),
            "events": [dict(row) for row in entries]}
