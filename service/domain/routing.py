"""Per-route feature version leasing with batched, capacity-aware swaps.

Each rental sort route registers the feature schema versions that its online
model and its fallback model can read.  A swap carries concurrent change
requests for several routes and takes effect for the whole batch at once.

The planner guarantees every model keeps a readable version, satisfies as many
online-model first choices as possible, and rejects the entire batch (leaving
the previous allocation untouched) when the distinct enabled versions would
exceed the configured cap.  A version that still supplies a route or is held as
a fallback reservation cannot retire until that occupancy is released.
"""

import json

from .context import code, integer
from . import registry

# Mode values stored per route: which model currently supplies the vectors.
ONLINE = "online"
FALLBACK = "fallback"


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS rental_route_capacity(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            enabled_limit INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rental_routes(
            route TEXT PRIMARY KEY,
            online_versions TEXT NOT NULL,
            fallback_versions TEXT NOT NULL,
            serving_version INTEGER NOT NULL,
            reserved_version INTEGER NOT NULL,
            mode TEXT NOT NULL CHECK(mode IN ('online','fallback'))
        )
    """)


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

def version_list(value, field, known):
    if not isinstance(value, list) or not 1 <= len(value) <= 8:
        raise ValueError(f"{field} must contain one to eight schema revisions")
    versions = [integer(item, field[:-1], 1) for item in value]
    if len(set(versions)) != len(versions):
        raise ValueError(f"{field} cannot repeat a revision")
    for version in versions:
        if version not in known:
            raise ValueError(f"{field} references unknown schema revision {version}")
        if known[version] != "active":
            raise ValueError(f"{field} references retired schema revision {version}")
    return versions


def load_known(db):
    return {row["version"]: row["status"] for row in db.execute(
        "SELECT version,status FROM rental_schema_status ORDER BY version"
    )}


def require_route(db, route):
    row = db.execute("SELECT * FROM rental_routes WHERE route=?", (route,)).fetchone()
    if not row:
        raise ValueError("unknown rental route")
    return row


def get_limit(db):
    row = db.execute("SELECT enabled_limit FROM rental_route_capacity WHERE singleton=1").fetchone()
    if not row:
        raise ValueError("set the enabled version limit before registering routes")
    return row["enabled_limit"]


# ---------------------------------------------------------------------------
# Capacity and registration
# ---------------------------------------------------------------------------

def set_limit(db, data):
    limit = integer(data.get("enabled_limit"), "enabled_limit", 1, 100)
    db.execute("""
        INSERT INTO rental_route_capacity(singleton, enabled_limit) VALUES(1, ?)
        ON CONFLICT(singleton) DO UPDATE SET enabled_limit=excluded.enabled_limit
    """, (limit,))
    return {"enabled_limit": limit}


def register(db, data):
    """Register or replace a route's readable versions and its initial lease."""
    get_limit(db)
    route = code(data.get("route"), "route")
    known = load_known(db)
    if not known:
        raise ValueError("publish at least one feature schema before registering routes")
    online_versions = version_list(data.get("online_versions"), "online_versions", known)
    fallback_versions = version_list(data.get("fallback_versions"), "fallback_versions", known)
    row = db.execute("SELECT * FROM rental_routes WHERE route=?", (route,)).fetchone()
    if row:
        # A registration change keeps the current lease only while it stays
        # readable; otherwise the route must move through an explicit swap.
        serving, reserved = row["serving_version"], row["reserved_version"]
        if serving not in online_versions and serving not in fallback_versions:
            raise ValueError("current serving version would become unreadable; apply a swap instead")
        if reserved not in fallback_versions:
            raise ValueError("current reserved version would leave the fallback model unreadable")
        db.execute("""
            UPDATE rental_routes SET online_versions=?, fallback_versions=? WHERE route=?
        """, (json.dumps(online_versions), json.dumps(fallback_versions), route))
        return read_route(db, route)
    serving, reserved = plan_initial(online_versions, fallback_versions)
    prospective = enabled_versions(db) | {serving, reserved}
    limit = get_limit(db)
    if len(prospective) > limit:
        raise ValueError(
            f"enabled version cap exceeded: {len(prospective)} versions needed, limit is {limit}"
        )
    db.execute("INSERT INTO rental_routes VALUES(?,?,?,?,?,?)",
               (route, json.dumps(online_versions), json.dumps(fallback_versions),
                serving, reserved, ONLINE))
    return read_route(db, route)


def plan_initial(online_versions, fallback_versions):
    serving = online_versions[0]
    reserved = next((version for version in fallback_versions if version != serving),
                    fallback_versions[0])
    return serving, reserved


def enabled_versions(db, routes=None):
    if routes is None:
        routes = db.execute("SELECT serving_version,reserved_version FROM rental_routes").fetchall()
    used = set()
    for row in routes:
        used.add(int(row["serving_version"]))
        used.add(int(row["reserved_version"]))
    return used


# ---------------------------------------------------------------------------
# Batched swap planning
# ---------------------------------------------------------------------------

def parse_requests(data):
    requests = data.get("requests")
    if not isinstance(requests, list) or not 1 <= len(requests) <= 30:
        raise ValueError("requests must contain one to thirty route change requests")
    parsed = []
    seen = set()
    for index, item in enumerate(requests):
        if not isinstance(item, dict):
            raise ValueError(f"request {index} is not an object")
        route = code(item.get("route"), f"requests[{index}].route")
        if route in seen:
            raise ValueError(f"route {route} appears more than once in the batch")
        seen.add(route)
        online_versions = item.get("online_versions")
        fallback_versions = item.get("fallback_versions")
        if online_versions is None and fallback_versions is None:
            raise ValueError(f"request {index} changes neither readable-version list")
        parsed.append((index, route, online_versions, fallback_versions))
    return parsed


def route_options(online_versions, fallback_versions):
    """Every (serving, reserved) pair for a route, best preference first."""
    options = []
    for serving in online_versions:
        for reserved in fallback_versions:
            if reserved == serving:
                continue  # a reservation must hedge against a distinct version
            options.append((serving, reserved))
    if not options:
        # The two models share one readable version: nothing else to lease.
        only = online_versions[0]
        options = [(only, only)]
    # Rank: online first choice first, then fallback first choice, then version.
    options.sort(key=lambda pair: (online_versions.index(pair[0]),
                                   fallback_versions.index(pair[1]), pair))
    return options


def search_plan(entries, base_versions, limit):
    """Maximise online first-choice hits while staying inside the cap.

    ``entries`` is the ordered list of (route, online_versions,
    fallback_versions).  Returns the chosen (serving, reserved) pair per route
    plus the distinct enabled version set, or ``None`` when nothing fits.
    """
    best = {"hits": -1, "pairs": None, "versions": None}
    base = set(base_versions)

    def dive(index, used, pairs, hits):
        if len(base | used) > limit:
            return
        if best["pairs"] is not None and hits + (len(entries) - index) <= best["hits"]:
            return  # cannot beat the incumbent even if every remaining route prefers
        if index == len(entries):
            total = base | used
            if best["pairs"] is None or hits > best["hits"] or (
                hits == best["hits"] and len(total) < len(best["versions"])
            ):
                best["hits"] = hits
                best["pairs"] = list(pairs)
                best["versions"] = total
            return
        _route, online_versions, fallback_versions = entries[index]
        for serving, reserved in route_options(online_versions, fallback_versions):
            pairs.append((serving, reserved))
            dive(index + 1, used | {serving, reserved}, pairs,
                 hits + (serving == online_versions[0]))
            pairs.pop()

    dive(0, set(), [], 0)
    if best["pairs"] is None:
        return None
    return best["pairs"], best["versions"], best["hits"]


def swap(db, data):
    """Apply a batch of concurrent route changes atomically."""
    get_limit(db)
    known = load_known(db)
    requests = parse_requests(data)
    current = {row["route"]: dict(row) for row in db.execute("SELECT * FROM rental_routes")}
    for index, route, _raw_online, _raw_fallback in requests:
        if route not in current:
            raise ValueError(f"request {index}: unknown rental route {route}")

    # Build the post-swap readable lists, validating against published schemas.
    planned = {}
    entries = []
    for index, route, raw_online, raw_fallback in requests:
        before = current[route]
        online_versions = (json.loads(before["online_versions"]) if raw_online is None
                           else version_list(raw_online, f"requests[{index}].online_versions", known))
        fallback_versions = (json.loads(before["fallback_versions"]) if raw_fallback is None
                             else version_list(raw_fallback, f"requests[{index}].fallback_versions", known))
        planned[route] = (online_versions, fallback_versions)
        entries.append((route, online_versions, fallback_versions))

    # Routes outside the batch keep the versions they already hold.
    untouched = [row for route, row in current.items() if route not in planned]
    base_versions = enabled_versions(db, untouched)
    limit = get_limit(db)
    outcome = search_plan(entries, base_versions, limit)
    if outcome is None:
        raise ValueError(
            f"batch rejected: no allocation fits within the enabled version limit of {limit}"
        )
    pairs, needed, preference_hits = outcome

    # All checks passed: commit the batch together inside the caller transaction.
    applied = []
    for (route, online_versions, fallback_versions), (serving, reserved) in zip(entries, pairs):
        db.execute("""
            UPDATE rental_routes
               SET online_versions=?, fallback_versions=?, serving_version=?,
                   reserved_version=?, mode='online'
             WHERE route=?
        """, (json.dumps(online_versions), json.dumps(fallback_versions),
              serving, reserved, route))
        applied.append({
            "route": route,
            "online_versions": online_versions,
            "fallback_versions": fallback_versions,
            "serving_version": serving,
            "reserved_version": reserved,
            "online_preferred": serving == online_versions[0],
        })
    return {
        "applied": applied,
        "routes_changed": len(applied),
        "online_preferences_met": preference_hits,
        "enabled_versions": sorted(needed),
        "enabled_count": len(needed),
        "enabled_limit": limit,
    }


# ---------------------------------------------------------------------------
# Fallback and restoration
# ---------------------------------------------------------------------------

def fallback(db, data):
    """Move one route onto its reserved version; every other route is untouched."""
    route = code(data.get("route"), "route")
    row = require_route(db, route)
    if row["mode"] == FALLBACK:
        return read_route(db, route, changed=False)
    db.execute("UPDATE rental_routes SET mode='fallback', serving_version=reserved_version WHERE route=?",
               (route,))
    return read_route(db, route, changed=True)


def restore(db, data):
    """Return a route from fallback to its online model's served version."""
    route = code(data.get("route"), "route")
    row = require_route(db, route)
    online_versions = json.loads(row["online_versions"])
    target = online_versions[0]
    if row["mode"] == ONLINE and row["serving_version"] == target:
        return read_route(db, route, changed=False)
    db.execute("UPDATE rental_routes SET mode='online', serving_version=? WHERE route=?",
               (target, route))
    return read_route(db, route, changed=True)


# ---------------------------------------------------------------------------
# Retirement and read-back
# ---------------------------------------------------------------------------

def retire(db, data):
    """Retire a schema version only once no route still occupies it."""
    version = integer(data.get("version"), "version", 1)
    registry.get(db, version)  # validates existence
    occupants = []
    for row in db.execute("SELECT route,serving_version,reserved_version,mode FROM rental_routes"):
        roles = []
        if row["serving_version"] == version:
            roles.append("serving")
        if row["reserved_version"] == version:
            roles.append("reserved")
        if roles:
            occupants.append({"route": row["route"], "roles": roles, "mode": row["mode"]})
    if occupants:
        raise ValueError(f"version {version} still occupied; release these leases first: "
                         + json.dumps(occupants, ensure_ascii=False))
    return registry.retire(db, {"version": version})


def read_route(db, route, changed=None):
    row = require_route(db, route)
    result = {
        "route": row["route"],
        "online_versions": json.loads(row["online_versions"]),
        "fallback_versions": json.loads(row["fallback_versions"]),
        "mode": row["mode"],
        "serving_version": row["serving_version"],
        "reserved_version": row["reserved_version"],
    }
    if changed is not None:
        result["changed"] = changed
    return result


def reading(db, data):
    """Read back the version currently supplying each requested route."""
    routes = data.get("routes")
    if routes is None:
        rows = db.execute("SELECT * FROM rental_routes ORDER BY route").fetchall()
    else:
        if not isinstance(routes, list) or not 1 <= len(routes) <= 30:
            raise ValueError("routes must contain one to thirty route codes")
        codes = [code(value, "route") for value in routes]
        if len(set(codes)) != len(codes):
            raise ValueError("routes cannot repeat a route code")
        rows = [require_route(db, route) for route in codes]
    readings = [{
        "route": row["route"],
        "mode": row["mode"],
        "serving_version": row["serving_version"],
        "reserved_version": row["reserved_version"],
    } for row in rows]
    return {
        "readings": readings,
        "enabled_versions": sorted(enabled_versions(db, rows)),
        "enabled_limit": get_limit(db),
    }


def status(db, _data):
    rows = db.execute("SELECT * FROM rental_routes ORDER BY route").fetchall()
    return {
        "enabled_limit": get_limit(db),
        "routes": [read_route(db, row["route"]) for row in rows],
        "enabled_versions": sorted(enabled_versions(db, rows)),
        "enabled_count": len(enabled_versions(db, rows)),
    }
