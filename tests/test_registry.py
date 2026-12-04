from service.domain import registry

from tests.test_context import SCHEMA, Store


class RegistryTest(Store):
    def test_published_defaults_and_order_are_authoritative(self):
        original = registry.inspect(self.db, SCHEMA)
        self.assertEqual(original["names"], SCHEMA["names"])
        with self.assertRaisesRegex(ValueError, "different"):
            registry.publish(self.db, {**SCHEMA, "names": SCHEMA["names"][::-1]})
        self.assertEqual(registry.inspect(self.db, SCHEMA), original)

    def test_requested_version_priority_and_active_fallback(self):
        registry.publish(self.db, {**SCHEMA, "version": 2})
        chosen, reason = registry.negotiate(self.db, [2, 1], [1, 2])
        self.assertEqual((chosen.version, reason), (2, "preferred"))
        self.assertTrue(registry.retire(self.db, {"version": 2})["changed"])
        self.assertFalse(registry.retire(self.db, {"version": 2})["changed"])
        chosen, reason = registry.negotiate(self.db, [2, 1], [1, 2])
        self.assertEqual((chosen.version, reason), (1, "compatible-version"))
        with self.assertRaisesRegex(ValueError, "no active"):
            registry.negotiate(self.db, [2], [1, 2])

    def test_republication_keeps_retirement(self):
        registry.retire(self.db, SCHEMA)
        self.assertEqual(registry.publish(self.db, SCHEMA)["status"], "retired")
        self.assertEqual(registry.status(self.db, {})["active"], 0)
        with self.assertRaisesRegex(ValueError, "consecutive"):
            registry.publish(self.db, {**SCHEMA, "version": 3})

    def test_feature_slots_and_default_sets_validate(self):
        malformed = [
            {"names": []}, {"names": ["query_terms", "query_terms"]}, {"names": ["unknown"]},
            {"defaults": {"query_terms": 0}}, {"defaults": {**SCHEMA["defaults"], "view_count": True}},
            {"defaults": {**SCHEMA["defaults"], "view_count": float("nan")}}, {"stale_hours": 49},
        ]
        for extra in malformed:
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                registry.Schema.load({**SCHEMA, **extra})

    def test_appended_layout_keeps_older_prefix(self):
        registry.publish(self.db, {**SCHEMA, "version": 2, "names": SCHEMA["names"] + ["budget_band"],
                                   "defaults": {**SCHEMA["defaults"], "budget_band": 0}})
        result = registry.compatibility(self.db, {"version": 2, "earlier_version": 1})
        self.assertTrue(result["can_read_old_prefix"])
        self.assertEqual([slot["new_slot"] for slot in result["slots"]], [0, 1, 2, 3])

    def test_changed_semantics_prevents_compatible_prefix(self):
        registry.publish(self.db, {**SCHEMA, "version": 2, "stale_hours": 6})
        result = registry.compatibility(self.db, {"version": 2, "earlier_version": 1})
        self.assertFalse(result["behavior_semantics_unchanged"])
        self.assertFalse(result["can_read_old_prefix"])

    def test_compare_reports_removals_additions_defaults_and_window(self):
        defaults = {"query_terms": 1, "view_count": 0, "save_count": 0, "budget_band": 1}
        registry.publish(self.db, {**SCHEMA, "version": 2, "behavior_window_hours": 30,
                                   "names": list(defaults), "defaults": defaults})
        result = registry.compare(self.db, {"from_version": 1, "to_version": 2})
        self.assertEqual(result["defaults_changed"], ["query_terms"])
        self.assertEqual(result["removed"], ["same_district_share"])
        self.assertEqual(result["added"], ["budget_band"])
        self.assertTrue(result["window_changed"])
        self.assertFalse(result["same_order"])
