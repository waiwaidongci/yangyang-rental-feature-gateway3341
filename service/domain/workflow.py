"""Route actions for the rental search feature gateway."""

from . import aggregation, context, events, gateway, registry, routing


def configure(db):
    context.configure(db)
    events.configure(db)
    registry.configure(db)
    routing.configure(db)


ACTIONS = {
    "publish-consumer": context.publish,
    "read-consumer": context.read,
    "consumer-history": context.history,
    "inspect-context": context.inspect,
    "record-behavior": events.record,
    "retract-behavior": events.retract,
    "erase-session": events.erase,
    "session-status": events.status,
    "arrival-lags": events.arrivals,
    "listing-history": events.listing_history,
    "publish-schema": registry.publish,
    "inspect-schema": registry.inspect,
    "retire-schema": registry.retire,
    "schema-status": registry.status,
    "compare-schemas": registry.compare,
    "check-compatibility": registry.compatibility,
    "set-route-capacity": routing.set_limit,
    "register-route": routing.register,
    "apply-swap": routing.swap,
    "fallback-route": routing.fallback,
    "restore-route": routing.restore,
    "retire-route-version": routing.retire,
    "route-reading": routing.reading,
    "route-status": routing.status,
    "summarize-session": aggregation.summarize,
    "online-vector": gateway.online,
    "compare-vectors": gateway.compare,
    "batch-vectors": gateway.batch,
    "verify-vector": gateway.verify,
    "vector-readiness": gateway.readiness,
}
