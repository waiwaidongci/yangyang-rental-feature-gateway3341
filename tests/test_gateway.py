from service.domain import context, events, gateway, registry

from tests.test_context import ASK, CONTRACT, EVENT, SCHEMA, Store


class GatewayTest(Store):
    def test_wire_layout_stays_in_schema_order(self):
        self.record()
        result = gateway.online(self.db, ASK)
        self.assertEqual(result["names"], SCHEMA["names"])
        self.assertEqual(result["vector"], [3, 1, 0, 1.0])
        self.assertEqual(result["defaulted"], [])
        self.assertEqual(gateway.readiness(self.db, ASK)["populated_slots"], 4)

    def test_closed_behavior_cannot_leak_activity_diagnostics(self):
        self.record()
        request = {**ASK, "behavior_enabled": False}
        disabled = gateway.online(self.db, request)
        self.assertEqual(disabled["behavior_status"], "behavior-disabled")
        self.assertEqual(disabled["vector"], [3, 0, 0, .5])
        self.assertEqual(disabled["diagnostics"], {})
        context.publish(self.db, {**CONTRACT, "revision": 2, "behavior_enabled": False})
        self.assertEqual(gateway.online(self.db, ASK)["vector"], disabled["vector"])

    def test_context_only_version_makes_no_behavior_decision(self):
        registry.publish(self.db, {"version": 2, "names": ["budget_band", "requested_results"],
                                   "defaults": {"budget_band": 0, "requested_results": 0}})
        self.record()
        result = gateway.online(self.db, {**ASK, "accepted_versions": [2, 1], "results": 18})
        self.assertEqual(result["behavior_status"], "context-only-schema")
        self.assertEqual(result["vector"], [2, 18])
        self.assertEqual(result["diagnostics"], {})

    def test_same_request_after_retraction_surfaces_cold_start(self):
        self.record()
        self.assertEqual(gateway.online(self.db, ASK)["behavior_status"], "ready")
        events.retract(self.db, EVENT)
        result = gateway.online(self.db, ASK)
        self.assertEqual(result["behavior_status"], "cold-start")
        self.assertEqual(result["defaulted"], ["view_count", "save_count", "same_district_share"])

    def test_rollout_diff_compares_values_and_expires_retired_inputs(self):
        registry.publish(self.db, {**SCHEMA, "version": 2, "stale_hours": 2})
        self.record()
        request = {**ASK, "accepted_versions": [2, 1], "compare_from": 1, "compare_to": 2}
        result = gateway.compare(self.db, request)
        self.assertEqual(result["previous_behavior"], "ready")
        self.assertEqual(result["next_behavior"], "behavior-stale")
        self.assertEqual(result["changed"], [
            {"feature": "view_count", "before": 1, "after": 0},
            {"feature": "same_district_share", "before": 1.0, "after": 0.5},
        ])
        registry.retire(self.db, {"version": 2})
        with self.assertRaisesRegex(ValueError, "active"):
            gateway.compare(self.db, request)
        self.assertEqual(gateway.online(self.db, request)["schema_selection"], "compatible-version")

    def test_batch_keeps_sequence_and_labels_bad_index(self):
        self.record()
        result = gateway.batch(self.db, {"requests": [ASK, {**ASK, "session": "r158"}, ASK]})
        self.assertEqual(result["behavior_statuses"], {"ready": 2, "cold-start": 1})
        self.assertEqual(result["versions"], {"1": 3})
        self.assertEqual([value["session"] for value in result["results"]], ["r157", "r158", "r157"])
        for bad in ("invalid", {**ASK, "accepted_versions": [999]}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "context 1"):
                gateway.batch(self.db, {"requests": [ASK, bad]})

    def test_received_vector_validates_layout_shape_and_types(self):
        packet = gateway.online(self.db, ASK)
        self.assertEqual(gateway.verify(self.db, packet)["values"]["query_terms"], 3)
        cases = ({"names": packet["names"][::-1]}, {"vector": []}, {"vector": [1, 2, False, 4]},
                 {"vector": [1, 2, float("inf"), 4]})
        for extra in cases:
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                gateway.verify(self.db, {**packet, **extra})
