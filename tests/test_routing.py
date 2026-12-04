from service.application import Application
from service.domain import registry, routing, workflow
from service.errors import ServiceError

from tests.test_context import SCHEMA, Store


def schema(version, **extra):
    return {**SCHEMA, "version": version, **extra}


class RoutingStore(Store):
    def setUp(self):
        super().setUp()
        # Four published, active feature versions to combine across routes.
        for version in range(2, 5):
            registry.publish(self.db, schema(version))
        routing.set_limit(self.db, {"enabled_limit": 3})

    def register(self, route, online, fallback, **extra):
        return routing.register(self.db, {
            "route": route, "online_versions": online,
            "fallback_versions": fallback, **extra,
        })


class RegistrationTest(RoutingStore):
    def test_route_leases_online_first_choice_and_distinct_reservation(self):
        result = self.register("match-sort", [1, 2], [2, 3])
        self.assertEqual(result["serving_version"], 1)
        self.assertEqual(result["reserved_version"], 2)
        self.assertEqual(result["mode"], "online")

    def test_shared_single_version_leaves_one_lease(self):
        result = self.register("price-sort", [4], [4])
        self.assertEqual((result["serving_version"], result["reserved_version"]), (4, 4))

    def test_capacity_must_be_set_and_bounds_new_registration(self):
        fresh = type(self.db)(":memory:")
        self.addCleanup(fresh.close)
        fresh.row_factory = type(self.db).row_factory
        workflow.configure(fresh)
        with self.assertRaisesRegex(ValueError, "enabled version limit"):
            routing.register(fresh, {"route": "x", "online_versions": [1], "fallback_versions": [1]})

    def test_unknown_and_retired_versions_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "unknown"):
            self.register("bad", [99], [1])
        registry.retire(self.db, {"version": 3})
        with self.assertRaisesRegex(ValueError, "retired"):
            self.register("bad", [1], [3])

    def test_registration_over_capacity_is_rejected(self):
        self.register("a", [1], [1])
        self.register("b", [2], [2])
        self.register("c", [3], [3])  # distinct versions 1,2,3 hit the cap
        with self.assertRaisesRegex(ValueError, "cap exceeded"):
            self.register("d", [4], [4])
        # Nothing was inserted: the three original routes remain.
        self.assertEqual(len(routing.status(self.db, {})["routes"]), 3)

    def test_replacement_that_orphans_the_serving_version_is_refused(self):
        self.register("a", [1, 2], [2])
        with self.assertRaisesRegex(ValueError, "unreadable"):
            routing.register(self.db, {"route": "a", "online_versions": [3],
                                       "fallback_versions": [3, 4]})

    def test_replacement_keeping_the_lease_readable_is_allowed(self):
        self.register("a", [1, 2], [2, 3])
        result = routing.register(self.db, {"route": "a", "online_versions": [1, 4],
                                            "fallback_versions": [2, 4]})
        self.assertEqual(result["online_versions"], [1, 4])
        self.assertEqual(result["serving_version"], 1)


class SwapTest(RoutingStore):
    def test_concurrent_requests_take_effect_together(self):
        self.register("match-sort", [1], [2])
        self.register("price-sort", [2], [1])
        result = routing.swap(self.db, {"requests": [
            {"route": "match-sort", "online_versions": [3], "fallback_versions": [4]},
            {"route": "price-sort", "online_versions": [3], "fallback_versions": [1]},
        ]})
        self.assertEqual(result["routes_changed"], 2)
        self.assertEqual(result["online_preferences_met"], 2)
        match = next(item for item in result["applied"] if item["route"] == "match-sort")
        self.assertEqual((match["serving_version"], match["reserved_version"]), (3, 4))

    def test_batch_rejected_when_no_allocation_fits_and_state_is_kept(self):
        routing.set_limit(self.db, {"enabled_limit": 2})
        # Two versions currently serve all three routes.
        self.register("c", [1], [1])
        self.register("a", [2], [1])
        self.register("b", [1], [2])
        # The swap forces each swapping route onto a distinct serving+reserved
        # pair, so the minimum footprint becomes {1, 2, 3} against a cap of two.
        with self.assertRaisesRegex(ValueError, "batch rejected"):
            routing.swap(self.db, {"requests": [
                {"route": "a", "online_versions": [2], "fallback_versions": [3]},
                {"route": "b", "online_versions": [3], "fallback_versions": [2]},
            ]})
        readings = {row["route"]: row for row in routing.reading(self.db, {})["readings"]}
        self.assertEqual(readings["a"]["serving_version"], 2)
        self.assertEqual(readings["b"]["serving_version"], 1)
        self.assertEqual(readings["c"]["serving_version"], 1)

    def test_planner_sacrifices_a_preference_to_keep_the_batch_inside_capacity(self):
        routing.set_limit(self.db, {"enabled_limit": 3})
        # Version 1 stays pinned by a route outside the batch.
        self.register("c", [1], [1])
        self.register("a", [2], [1])
        self.register("b", [3], [1])
        # Route a takes its only serving choice 4 and reserves 3 -> {1, 3, 4}.
        # Route b prefers serving 3, whose only legal reservation is 2, which
        # would add a fourth version.  Its feasible alternative serves version 1
        # (already pinned) with reservation 3, so the batch still fits with one
        # fewer online first choice.
        result = routing.swap(self.db, {"requests": [
            {"route": "a", "online_versions": [4], "fallback_versions": [3]},
            {"route": "b", "online_versions": [3, 2, 1], "fallback_versions": [2, 3]},
        ]})
        self.assertEqual(result["online_preferences_met"], 1)
        self.assertEqual(result["enabled_count"], 3)
        self.assertEqual(result["enabled_versions"], [1, 3, 4])
        chosen = {item["route"]: item["serving_version"] for item in result["applied"]}
        self.assertEqual(chosen["a"], 4)
        self.assertEqual(chosen["b"], 1)
        preferred = {item["route"]: item["online_preferred"] for item in result["applied"]}
        self.assertEqual(preferred, {"a": True, "b": False})

    def test_every_model_keeps_a_readable_version(self):
        self.register("a", [1], [2])
        with self.assertRaises(ValueError):
            routing.swap(self.db, {"requests": [{"route": "a", "online_versions": []}]})
        with self.assertRaisesRegex(ValueError, "unknown rental route"):
            routing.swap(self.db, {"requests": [{"route": "missing", "online_versions": [1]}]})

    def test_duplicate_route_in_one_batch_is_rejected(self):
        self.register("a", [1], [2])
        with self.assertRaisesRegex(ValueError, "more than once"):
            routing.swap(self.db, {"requests": [
                {"route": "a", "online_versions": [2]},
                {"route": "a", "fallback_versions": [1]},
            ]})

    def test_partial_list_omission_keeps_the_other_list(self):
        self.register("a", [1], [2])
        result = routing.swap(self.db, {"requests": [
            {"route": "a", "online_versions": [3]},
        ]})
        applied = result["applied"][0]
        self.assertEqual(applied["online_versions"], [3])
        self.assertEqual(applied["fallback_versions"], [2])

    def test_swap_resets_a_route_from_fallback_to_online(self):
        self.register("a", [1], [2])
        routing.fallback(self.db, {"route": "a"})
        result = routing.swap(self.db, {"requests": [
            {"route": "a", "online_versions": [3], "fallback_versions": [2]},
        ]})
        self.assertEqual(
            routing.reading(self.db, {"routes": ["a"]})["readings"][0]["mode"], "online")


class FallbackTest(RoutingStore):
    def test_one_route_falls_back_while_others_keep_their_versions(self):
        self.register("a", [1], [2])
        self.register("b", [3], [1])
        result = routing.fallback(self.db, {"route": "a"})
        self.assertTrue(result["changed"])
        self.assertEqual(result["mode"], "fallback")
        self.assertEqual(result["serving_version"], 2)  # the reserved version
        readings = {row["route"]: row for row in routing.reading(self.db, {})["readings"]}
        self.assertEqual(readings["a"]["serving_version"], 2)
        self.assertEqual(readings["b"]["serving_version"], 3)  # untouched

    def test_fallback_is_idempotent_and_restore_returns_online_choice(self):
        self.register("a", [1], [2])
        self.assertTrue(routing.fallback(self.db, {"route": "a"})["changed"])
        again = routing.fallback(self.db, {"route": "a"})
        self.assertFalse(again["changed"])
        restored = routing.restore(self.db, {"route": "a"})
        self.assertTrue(restored["changed"])
        self.assertEqual((restored["mode"], restored["serving_version"]), ("online", 1))
        self.assertFalse(routing.restore(self.db, {"route": "a"})["changed"])

    def test_unknown_route_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "unknown rental route"):
            routing.fallback(self.db, {"route": "ghost"})


class RetirementTest(RoutingStore):
    def test_serving_and_reserved_versions_block_retirement(self):
        self.register("a", [1], [2])
        with self.assertRaisesRegex(ValueError, "still occupied"):
            routing.retire(self.db, {"version": 1})
        with self.assertRaisesRegex(ValueError, "still occupied"):
            routing.retire(self.db, {"version": 2})

    def test_version_retires_only_after_occupancy_is_released(self):
        self.register("a", [1], [2])
        routing.swap(self.db, {"requests": [
            {"route": "a", "online_versions": [3], "fallback_versions": [4]},
        ]})
        retired_1 = routing.retire(self.db, {"version": 1})
        retired_2 = routing.retire(self.db, {"version": 2})
        self.assertEqual((retired_1["status"], retired_2["status"]), ("retired", "retired"))
        # A retired version can no longer be registered against.
        with self.assertRaisesRegex(ValueError, "retired"):
            self.register("b", [1], [3])

    def test_freed_reservation_can_retire_after_restore_swap(self):
        self.register("a", [1], [2])
        routing.fallback(self.db, {"route": "a"})  # now serving 2, reserved 2
        # Version 1 is neither serving nor reserved anymore.
        self.assertEqual(routing.retire(self.db, {"version": 1})["status"], "retired")
        with self.assertRaisesRegex(ValueError, "still occupied"):
            routing.retire(self.db, {"version": 2})


class ReadingTest(RoutingStore):
    def test_readback_lists_serving_versions_and_enabled_set(self):
        self.register("match-sort", [1], [2])
        self.register("price-sort", [3], [1])
        result = routing.reading(self.db, {"routes": ["price-sort", "match-sort"]})
        self.assertEqual([row["route"] for row in result["readings"]],
                         ["price-sort", "match-sort"])
        self.assertEqual(result["readings"][0]["serving_version"], 3)
        self.assertEqual(result["enabled_versions"], [1, 2, 3])
        self.assertEqual(result["enabled_limit"], 3)

    def test_reading_without_routes_returns_all_sorted(self):
        self.register("b", [1], [2])
        self.register("a", [3], [1])
        result = routing.reading(self.db, {})
        self.assertEqual([row["route"] for row in result["readings"]], ["a", "b"])


class TransactionTest(RoutingStore):
    def test_rejected_batch_rolls_back_through_the_application(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "routing.sqlite3", workflow.configure,
                          workflow.ACTIONS)
        app.dispatch("set-route-capacity", {"enabled_limit": 2})
        for version in range(1, 5):
            app.dispatch("publish-schema", schema(version))
        app.dispatch("register-route", {"route": "c", "online_versions": [1],
                                        "fallback_versions": [1]})
        app.dispatch("register-route", {"route": "a", "online_versions": [2],
                                        "fallback_versions": [1]})
        app.dispatch("register-route", {"route": "b", "online_versions": [1],
                                        "fallback_versions": [2]})
        with self.assertRaises(ServiceError) as caught:
            app.dispatch("apply-swap", {"requests": [
                {"route": "a", "online_versions": [2], "fallback_versions": [3]},
                {"route": "b", "online_versions": [3], "fallback_versions": [2]},
            ]})
        self.assertEqual(caught.exception.status, 422)
        result, _ = app.dispatch("route-reading", {})
        serving = {row["route"]: row["serving_version"] for row in result["readings"]}
        self.assertEqual(serving, {"a": 2, "b": 1, "c": 1})
        # The rejected swap left no audit trace.
        self.assertNotIn("apply-swap", [event["action"] for event in app.recent_actions()])

    def test_workflow_exposes_every_routing_action(self):
        for name in ("set-route-capacity", "register-route", "apply-swap", "fallback-route",
                     "restore-route", "retire-route-version", "route-reading", "route-status"):
            self.assertIn(name, workflow.ACTIONS)
