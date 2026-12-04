from service.domain import aggregation, context, registry

from tests.test_context import ASK, CONTRACT, SCHEMA, Store


class AggregationTest(Store):
    def snapshot(self, **extra):
        request = context.Request.load({**ASK, **extra})
        return aggregation.compute(self.db, request, registry.get(self.db, 1)[0])

    def test_inclusive_history_boundary_and_arrival_visibility(self):
        self.record(event_id="cutoff", happened_at="2026-11-30T18:00:00Z",
                    received_at="2026-11-30T18:01:00Z")
        self.record(event_id="cutoff-before", happened_at="2026-11-30T17:59:59Z",
                    received_at="2026-11-30T18:01:00Z")
        self.record(event_id="following", received_at="2026-12-02T18:00:01Z")
        self.record(event_id="as-of", received_at=ASK["as_of"])
        state = self.snapshot()
        self.assertEqual((state.window_start, state.events), ("2026-11-30T18:00:00Z", 2))
        self.assertEqual(state.features()["returning_session"], 1)

    def test_latest_state_per_listing_uses_occurrence_not_delivery_order(self):
        self.record(event_id="cancel", kind="unsave")
        self.record(event_id="old-save", kind="save", happened_at="2026-12-02T15:00:00Z",
                    received_at="2026-12-02T17:00:00Z")
        self.record(event_id="second-save", listing="flat-2", kind="save")
        self.record(event_id="second-repeat", listing="flat-2", kind="save")
        result = self.snapshot()
        self.assertEqual(result.active_saves, ("flat-2",))
        self.assertEqual(result.features()["save_count"], 1)
        self.assertEqual(result.features()["unique_listings"], 2)

    def test_events_per_district_share_includes_multiple_intents(self):
        self.record()
        self.record(event_id="second-intent", kind="save")
        self.record(event_id="outside", district="river", kind="view")
        self.assertEqual(self.snapshot().features()["same_district_share"], 0.666667)
        self.assertEqual(self.snapshot(district="river").features()["same_district_share"], 0.333333)

    def test_stale_boundaries_hide_features_before_history_expires(self):
        self.record()
        before = self.snapshot(as_of="2026-12-03T03:59:59Z")
        at = self.snapshot(as_of="2026-12-03T04:00:00Z")
        expired = self.snapshot(as_of="2026-12-05T04:00:00Z")
        self.assertEqual([data.status for data in (before, at, expired)], ["ready", "behavior-stale", "cold-start"])
        self.assertEqual(at.features(), {})
        self.assertEqual(at.diagnostics()["visible_events"], 1)
        self.assertEqual(expired.diagnostics()["latest_activity"], None)

    def test_calendar_underflow_clamps_history_to_earliest_timestamp(self):
        state = self.snapshot(as_of="0001-01-01T01:00:00Z")
        self.assertEqual(state.window_start, "0001-01-01T00:00:00Z")
        self.assertEqual(state.status, "cold-start")

    def test_summary_respects_consent_and_schema_lifecycle(self):
        with self.assertRaisesRegex(ValueError, "consent"):
            aggregation.summarize(self.db, {**ASK, "version": 1, "behavior_enabled": False})
        with self.assertRaisesRegex(ValueError, "accepted"):
            aggregation.summarize(self.db, {**ASK, "version": 2})
        registry.retire(self.db, SCHEMA)
        with self.assertRaisesRegex(ValueError, "active"):
            aggregation.summarize(self.db, {**ASK, "version": 1})
        context.publish(self.db, {**CONTRACT, "revision": 2, "behavior_enabled": False})
        with self.assertRaisesRegex(ValueError, "access"):
            aggregation.summarize(self.db, {**ASK, "version": 1})
