import sqlite3
import unittest

from service.domain import context, workflow


SCHEMA = {
    "version": 1, "names": ["query_terms", "view_count", "save_count", "same_district_share"],
    "defaults": {"query_terms": 0, "view_count": 0, "save_count": 0, "same_district_share": 0.5},
    "behavior_window_hours": 48, "stale_hours": 12,
}
CONTRACT = {"consumer": "lease-ranker", "revision": 1, "allowed_versions": [1, 2]}
ASK = {
    "consumer": "lease-ranker", "accepted_versions": [1], "session": "r157", "district": "station",
    "channel": "web", "query": "studio near metro", "budget_cents": 245000, "as_of": "2026-12-02T18:00:00Z",
}
EVENT = {
    "event_id": "view-157", "session": "r157", "listing": "studio-14", "district": "station", "kind": "view",
    "happened_at": "2026-12-02T16:00:00Z", "received_at": "2026-12-02T16:01:00Z",
}


class Store(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        workflow.configure(self.db)
        workflow.ACTIONS["publish-schema"](self.db, SCHEMA)
        workflow.ACTIONS["publish-consumer"](self.db, CONTRACT)

    def record(self, **extras):
        return workflow.ACTIONS["record-behavior"](self.db, {**EVENT, **extras})


class ContextTest(Store):
    def test_public_context_keeps_features_and_removes_raw_query(self):
        result = context.inspect(self.db, {**ASK, "query": "  studio\tnear\nmetro  ", "sort": "price"})
        self.assertEqual(result["context"]["query_terms"], 3)
        self.assertEqual(result["context"]["budget_band"], 2)
        self.assertEqual(result["context"]["sort"], "price")
        self.assertNotIn("query", result["context"])
        self.assertEqual(result["eligible_versions"], [1])

    def test_version_preferences_validate_order_and_uniqueness(self):
        data = {**ASK, "accepted_versions": [3, 2, 1]}
        self.assertEqual(context.inspect(self.db, data)["eligible_versions"], [2, 1])
        for value in ([], [1, 1], [True], [0], "1", list(range(1, 10))):
            with self.subTest(value=value), self.assertRaises(ValueError):
                context.Request.load({**ASK, "accepted_versions": value})

    def test_bad_timestamps_are_rejected_before_string_comparison(self):
        for bad in ("2026-12-2T18:00:00Z", "2026-02-30T18:00:00Z", "2026-12-02T8:00:00Z",
                    "2026-12-02T18:00:60Z", "2026-12-02T18:00:00+00:00"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "UTC"):
                context.Request.load({**ASK, "as_of": bad})

    def test_consumer_changes_are_consecutive_and_history_is_immutable(self):
        with self.assertRaisesRegex(ValueError, "consecutive"):
            context.publish(self.db, {**CONTRACT, "revision": 3})
        current = context.publish(self.db, {**CONTRACT, "revision": 2, "allowed_versions": [2]})
        self.assertEqual(current["allowed_versions"], [2])
        snapshots = context.history(self.db, ASK)["revisions"]
        self.assertEqual([row["revision"] for row in snapshots], [2, 1])
        self.assertEqual(snapshots[-1]["allowed_versions"], [1, 2])
        self.assertEqual(len(context.history(self.db, {**ASK, "limit": 1})["revisions"]), 1)

    def test_same_consumer_revision_replays_only_identical_contract(self):
        result = context.publish(self.db, {**CONTRACT, "allowed_versions": [2, 1]})
        self.assertEqual(result["allowed_versions"], [1, 2])
        with self.assertRaisesRegex(ValueError, "different contract"):
            context.publish(self.db, {**CONTRACT, "behavior_enabled": False})

    def test_consent_combines_current_consumer_and_request(self):
        self.assertFalse(context.inspect(self.db, {**ASK, "behavior_enabled": False})["behavior_allowed"])
        context.publish(self.db, {**CONTRACT, "revision": 2, "behavior_enabled": False})
        self.assertFalse(context.inspect(self.db, ASK)["behavior_allowed"])

    def test_scope_and_types_are_checked(self):
        invalid = {"query": 2, "consumer": "Bad code", "budget_cents": False, "results": 0,
                   "sort": "high-first", "channel": "kiosk", "behavior_enabled": "yes"}
        for field, value in invalid.items():
            with self.subTest(field=field), self.assertRaises(ValueError):
                context.Request.load({**ASK, field: value})
        with self.assertRaisesRegex(ValueError, "unknown"):
            context.read(self.db, {"consumer": "missing"})
