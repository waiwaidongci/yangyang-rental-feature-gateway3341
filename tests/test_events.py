from service.domain import events

from tests.test_context import ASK, EVENT, Store


class EventTest(Store):
    def test_delivery_is_idempotent_until_payload_changes(self):
        self.assertTrue(self.record()["recorded"])
        self.assertFalse(self.record()["recorded"])
        for field, value in (("listing", "studio-15"), ("district", "river"), ("kind", "save"),
                             ("received_at", "2026-12-02T16:02:00Z")):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "another"):
                self.record(**{field: value})

    def test_retraction_is_scoped_and_does_not_revive_on_retry(self):
        self.record()
        with self.assertRaisesRegex(ValueError, "no such"):
            events.retract(self.db, {**EVENT, "session": "another"})
        self.assertTrue(events.retract(self.db, EVENT)["changed"])
        self.assertFalse(events.retract(self.db, EVENT)["changed"])
        self.assertEqual(self.record(), {"event_id": "view-157", "recorded": False, "retracted": True})
        self.assertEqual(events.status(self.db, ASK)["retracted_count"], 1)

    def test_erasure_stops_replayed_events_without_affecting_other_session(self):
        self.record()
        self.record(event_id="other-studio", session="another")
        erase = {"session": "r157", "cutoff": "2026-12-02T17:00:00Z"}
        self.assertEqual(events.erase(self.db, erase)["discarded"], 1)
        self.assertEqual(events.erase(self.db, erase)["discarded"], 0)
        with self.assertRaisesRegex(ValueError, "marker"):
            self.record(event_id="new-id", received_at="2026-12-02T17:01:00Z")
        self.assertEqual(events.status(self.db, {"session": "another"})["active_count"], 1)

    def test_erasure_forward_and_later_session_activity(self):
        first = {"session": "r157", "cutoff": "2026-12-02T15:59:59Z"}
        events.erase(self.db, first)
        self.assertTrue(self.record()["recorded"])
        with self.assertRaisesRegex(ValueError, "backward"):
            events.erase(self.db, {**first, "cutoff": "2026-12-02T15:59:58Z"})
        self.assertEqual(events.erase(self.db, {**first, "cutoff": EVENT["happened_at"]})["discarded"], 1)
        self.assertEqual(events.status(self.db, ASK)["erased_through"], EVENT["happened_at"])

    def test_arrival_lag_validation_and_diagnostics(self):
        self.record()
        for arrived in ("2026-12-02T15:59:59Z", "2026-12-04T16:00:01Z"):
            with self.subTest(arrived=arrived), self.assertRaisesRegex(ValueError, "48 hours"):
                self.record(event_id="invalid-delivery", received_at=arrived)
        self.record(event_id="max-lag", received_at="2026-12-04T16:00:00Z")
        report = events.arrivals(self.db, {**ASK, "limit": 2})
        self.assertEqual([row["lag_seconds"] for row in report["events"]], [172800, 60])

    def test_saved_state_survives_listing_history_limit(self):
        self.record(event_id="prior-save", kind="save", happened_at="2026-12-02T15:00:00Z")
        self.record(event_id="new-view")
        result = events.listing_history(self.db, {**ASK, "listing": EVENT["listing"], "limit": 1})
        self.assertTrue(result["saved"])
        self.assertEqual([row["event_id"] for row in result["events"]], ["new-view"])

    def test_out_of_order_delivery_respects_occurrence_time(self):
        self.record(event_id="unsave", kind="unsave")
        self.record(event_id="older-save", kind="save", happened_at="2026-12-02T15:00:00Z",
                    received_at="2026-12-02T17:00:00Z")
        report = events.listing_history(self.db, {**ASK, "listing": EVENT["listing"]})
        self.assertFalse(report["saved"])
        self.assertEqual([row["event_id"] for row in report["events"]], ["unsave", "older-save"])
