"""Serve vectors in the negotiated layout and compare controlled rollout paths."""

from collections import Counter
from dataclasses import dataclass
from math import isfinite

from .aggregation import BEHAVIOR, compute, contextual
from .context import Request, integer
from . import context, registry


@dataclass(frozen=True)
class Resolution:
    request: Request
    schema: registry.Schema
    consumer_revision: int
    selection_reason: str
    status: str
    values: tuple
    defaulted: tuple[str, ...]
    diagnostics: dict

    def render(self):
        return {
            "consumer": self.request.consumer,
            "consumer_revision": self.consumer_revision,
            "session": self.request.session,
            "schema_version": self.schema.version,
            "schema_selection": self.selection_reason,
            "behavior_status": self.status,
            "names": list(self.schema.names),
            "vector": list(self.values),
            "defaulted": list(self.defaulted),
            "diagnostics": self.diagnostics,
        }


def compose(db, request, schema, contract, reason):
    available = contextual(request)
    if not BEHAVIOR.intersection(schema.names):
        status = "context-only-schema"
        evidence = {}
    elif not request.behavior_enabled or not contract["behavior_enabled"]:
        status = "behavior-disabled"
        evidence = {}
    else:
        signals = compute(db, request, schema)
        status = signals.status
        evidence = signals.diagnostics()
        available.update(signals.features())
    values, defaulted = order_features(schema, available)
    return Resolution(request, schema, contract["revision"], reason, status, values, defaulted, evidence)


def order_features(schema, available):
    values = tuple(available.get(name, schema.defaults[name]) for name in schema.names)
    defaulted = tuple(name for name in schema.names if name not in available)
    return values, defaulted


def resolve(db, data):
    request = Request.load(data)
    contract = context.read(db, data)
    schema, reason = registry.negotiate(db, request.accepted_versions, contract["allowed_versions"])
    return compose(db, request, schema, contract, reason)


def online(db, data):
    return resolve(db, data).render()


def compare(db, data):
    request = Request.load(data)
    contract = context.read(db, data)
    first = integer(data.get("compare_from"), "compare_from", 1)
    second = integer(data.get("compare_to"), "compare_to", 1)
    eligible = set(request.accepted_versions) & set(contract["allowed_versions"])
    if {first, second} - eligible:
        raise ValueError("both compared versions must be accepted by caller and consumer")
    versions = [registry.get(db, version) for version in (first, second)]
    if any(state != "active" for _, state in versions):
        raise ValueError("both compared versions must be active")
    old, new = (compose(db, request, schema, contract, "comparison") for schema, _ in versions)
    earlier = dict(zip(old.schema.names, old.values))
    later = dict(zip(new.schema.names, new.values))
    return {
        "from_version": first,
        "to_version": second,
        "changed": [
            {"feature": name, "before": earlier[name], "after": later[name]}
            for name in old.schema.names if name in later and earlier[name] != later[name]
        ],
        "added": [name for name in new.schema.names if name not in earlier],
        "removed": [name for name in old.schema.names if name not in later],
        "previous_behavior": old.status,
        "next_behavior": new.status,
    }


def batch(db, data):
    requests = data.get("requests")
    if not isinstance(requests, list) or not 1 <= len(requests) <= 30:
        raise ValueError("requests must contain one to thirty contexts")
    resolved = []
    for index, item in enumerate(requests):
        if not isinstance(item, dict):
            raise ValueError(f"context {index} is not an object")
        try:
            resolved.append(resolve(db, item))
        except ValueError as error:
            raise ValueError(f"context {index}: {error}") from error
    return {
        "results": [item.render() for item in resolved],
        "versions": dict(Counter(str(item.schema.version) for item in resolved)),
        "behavior_statuses": dict(Counter(item.status for item in resolved)),
    }


def validate_envelope(expected_names, payload):
    if payload.get("names") != list(expected_names):
        raise ValueError("vector feature order differs from schema")
    vector = payload.get("vector")
    if not isinstance(vector, list) or len(vector) != len(expected_names):
        raise ValueError("vector size differs from schema")
    for value in vector:
        if type(value) is int:
            continue
        if type(value) is not float or not isfinite(value):
            raise ValueError("vector values must be finite numbers")
    return dict(zip(expected_names, vector))


def verify(db, data):
    schema, state = registry.get(db, integer(data.get("schema_version"), "schema_version", 1))
    return {"schema_version": schema.version, "state": state, "values": validate_envelope(schema.names, data)}


def readiness(db, data):
    item = resolve(db, data)
    return {
        "consumer_revision": item.consumer_revision,
        "schema_version": item.schema.version,
        "selection": item.selection_reason,
        "behavior_status": item.status,
        "defaulted_features": list(item.defaulted),
        "populated_slots": len(item.values) - len(item.defaulted),
    }
