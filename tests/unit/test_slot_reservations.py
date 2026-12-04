"""K3.1 authenticated slot capacity holds and opening MES evidence through CP, Z3 and DES."""
from copy import deepcopy
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from iuos.adapters.southbound_fidelity import FidelityError, verify_input_fidelity
from iuos.adapters.southbound_graph import graph_from_cut
from iuos.app.what_if_api import verified_replay
from iuos.domain.slot_flow import slot_model
from iuos.domain.topology import ResourceSlot
from iuos.engine.verifier import verify_plan
from southbound_kit.mock_receiver.validation import ValidationError, validate_wire
from tests.fakes.coverage_cases import stamp
from tests.fakes.hybrid_fixture import hybrid_cut
from tests.fakes.slot_assembly_fixture import assembly_cut, reentry_cut
from tests.unit.test_k31_twin_slots import planned, projection
from tests.unit.test_slot_progress import hold, progress_cut, report, schedule
from tests.unit.test_slot_verification import rewrite, swap
from tests.unit.test_verified_replay import signed
from twin_hub.simulation.engine import simulate_track
from twin_hub.simulation.equivalence import verify_no_disturbance


def reserve(view, slot=0, start=-20, end=15, *, key="booking", uid="outside", actual=None):
    row = dict(reservation_id=key, revision="rev1", unit_id=uid, effect="capacity_only",
               starts_at=stamp(view, start), ends_at=stamp(view, end))
    if actual:
        row.update(effect="mes_window", execution_id=actual)
    view["revisions"]["slot_reservation:" + key] = row["revision"]
    view["topology"]["slots"][slot].setdefault("reservations", []).append(row)
    return row


class SlotReservations(TestCase):
    def checked(self, view):
        validate_wire("1.1", "snapshot", view)
        plan, cert, binding = signed(view)
        self.assertFalse(plan.dispatch_executable)
        outcome = verified_replay(view, plan, cert, binding)
        self.assertTrue(outcome["passed"], outcome)
        return plan

    def test_external_crossing_only_blocks_its_slot_and_setup(self):
        view = progress_cut(80)
        reserve(view)
        view["topology"]["slots"][1]["unavailable_windows"] = [[stamp(view, 60), stamp(view, 80)]]
        view["topology"]["slots"][0]["initial_setup"] = "red"
        view["processes"]["sequence_setup"]["form"]["red"] = {"type": dict(duration_s=5, cost=2)}
        plan = self.checked(view)
        self.assertEqual({(r.slot_id, r.start_s) for r in plan.operations}, {("A", 20), ("B", 0)})
        graph = graph_from_cut(view, 78, 10)
        self.assertFalse(verify_plan(rewrite(graph, plan, swap), graph).verified)
        self.assertFalse(verify_no_disturbance(view, projection(view, planned(view)))["passed"])

    def test_half_open_consecutive_reservations_and_no_quota_debit(self):
        view = progress_cut(80, quota=2)
        view["topology"]["slots"][1]["unavailable_windows"] = [[stamp(view, 60), stamp(view, 80)]]
        reserve(view, end=10)
        reserve(view, start=10, end=20, key="second", uid="next")
        self.assertEqual({(op.slot_id, op.start_s) for op in self.checked(view).operations}, {("A", 20), ("B", 0)})
        reserve(view, start=80, end=81, key="after", uid="next")
        self.checked(view)
        view["topology"]["slots"][0]["reservations"][-1]["starts_at"] = stamp(view, 79)
        self.assertEqual(schedule(view).status, "INFEASIBLE")

    def test_opening_running_and_completed_are_counted_once(self):
        for end in (None, 10):
            with self.subTest(end=end):
                view = progress_cut(80, quota=2)
                report(view, start=-20, end=end)
                reserve(view, 1, -20, end or 40, uid=view["units"][0]["unit_id"], actual="report-0")
                if end:
                    reserve(view, 1, end, 12, key="later")
                view["captured_at"] = view["as_of"] = stamp(view, end or 0)
                plan = self.checked(view)
                self.assertEqual(sorted((o.slot_id, o.start_s) for o in plan.operations), [("A", end or 0), ("B", -20)])
                view["resources"][0]["shift_quota"] = 1
                self.assertEqual(schedule(view, end or 0).status, "INFEASIBLE")

    def test_assembly_and_reentry_use_same_external_slot_envelope(self):
        for factory in (assembly_cut, reentry_cut):
            with self.subTest(factory=factory):
                view = factory(horizon=135)
                reserve(view)
                plan = self.checked(view)
                self.assertEqual(min(op.start_s for op in plan.operations if op.slot_id == "A"), 15)

    def test_incompatible_external_and_locked_mes_occupations_are_not_interruptions(self):
        for end in (10, None):
            with self.subTest(end=end):
                view = progress_cut()
                report(view, slot="A", start=-20, end=end)
                reserve(view)
                self.assertEqual(schedule(view, end or 0).status, "INFEASIBLE")
                with self.assertRaisesRegex(ValueError, "reservation"):
                    simulate_track(view, planned(view), {})

    def test_unimplemented_hybrid_scope_rejects_occupancy(self):
        view = hybrid_cut()
        reserve(view)
        with self.assertRaises(ValidationError):
            validate_wire("1.1", "snapshot", view)
        with self.assertRaises(ValueError):
            graph_from_cut(view, 78, 10)
        with self.assertRaises(ValueError):
            simulate_track(view, [], {})

    def test_ambiguous_claims_rejected_at_each_boundary(self):
        for kind in ("missing", "stale", "unverified", "same_unit", "unknown", "duplicate", "overlap",
                     "simultaneous", "hold", "empty", "foreign", "wrong_slot", "wrong_window", "unsupported",
                     "bad_offset", "blank", "empty_list", "unexpected_alias", "missing_alias"):
            with self.subTest(kind=kind):
                v = progress_cut()
                row = reserve(v)
                if kind == "missing":
                    del v["revisions"]["slot_reservation:booking"]
                if kind == "stale":
                    row["revision"] = "older"
                if kind == "unverified":
                    v["consistency"] = "unverified"
                if kind == "same_unit":
                    row["unit_id"] = v["units"][0]["unit_id"]
                if kind == "unknown":
                    row.update(effect="mes_window", execution_id="missing")
                if kind in ("duplicate", "overlap", "simultaneous"):
                    reserve(v, int(kind != "overlap"), key="booking" if kind == "duplicate" else "other",
                            uid="another" if kind == "overlap" else "outside")
                if kind == "hold":
                    hold(v, 1, "A")
                if kind == "empty":
                    row["ends_at"] = row["starts_at"]
                if kind == "foreign":
                    row["unrecognized"] = "field"
                if kind == "unsupported":
                    row["effect"] = "productive"
                if kind == "bad_offset":
                    row["starts_at"] = row["starts_at"][:19] + "+08:60"
                if kind == "blank":
                    row["unit_id"] = " "
                if kind == "empty_list":
                    v["topology"]["slots"][0]["reservations"] = []
                if kind == "unexpected_alias":
                    row["execution_id"] = "foreign"
                if kind == "missing_alias":
                    row["effect"] = "mes_window"
                if kind in ("wrong_slot", "wrong_window"):
                    report(v, start=-20, slot="A" if kind == "wrong_window" else "B")
                    row.update(effect="mes_window", execution_id="report-0", unit_id=v["units"][0]["unit_id"])
                    if kind == "wrong_slot":
                        row.update(ends_at=stamp(v, 40))
                with self.assertRaises(ValidationError):
                    validate_wire("1.1", "snapshot", v)
                with self.assertRaises(ValueError):
                    graph_from_cut(v, 78, 10)
                with self.assertRaises(ValueError):
                    simulate_track(v, planned(v), {})

    def test_twin_reconstructs_capacity_without_solver_annotations(self):
        view = progress_cut(90)
        reserve(view)
        track = simulate_track(view, planned(view), {})
        self.assertEqual({(op["slot_id"], op["start_s"]) for op in track["operations"]}, {("A", 15), ("B", 0)})
        self.assertFalse(verify_no_disturbance(view, projection(view, planned(view)))["passed"])
        graph = graph_from_cut(view, 78, 10)
        def blind(g):
            return dict(slot_model(g), slot_windows={"A": (), "B": ()})
        with patch("iuos.domain.slot_flow.slot_model", side_effect=blind):
            bad = schedule(view)
        self.assertTrue(bad.feasible)
        self.assertEqual({op.start_s for op in bad.operations}, {0})
        self.assertFalse(verify_plan(bad, graph).verified)

    def test_exact_execution_alias_is_fidelity_bound_and_v1_cannot_consume_it(self):
        view = progress_cut()
        report(view)
        reserve(view, 1, 0, 60, uid=view["units"][0]["unit_id"], actual="report-0")
        graph = graph_from_cut(view, 78, 10)
        a, b = graph.topology.slots
        changed = replace(b, reservations=(dict(b.reservations[0], execution_id="other"),))
        with self.assertRaises(FidelityError) as err:
            verify_input_fidelity(view, replace(graph, topology=replace(graph.topology, slots=(a, changed))))
        self.assertEqual(err.exception.missing_constraints[0]["path"],
                         ("topology", "slots", 1, "reservations", 0, "execution_id"))
        view.update(protocol_version="1.0", schema_version="1.0")
        with self.assertRaises(ValidationError):
            validate_wire("1.0", "snapshot", view, strict_unknown_fields=False)

    def test_immutable_fidelity_and_changed_source_bindings(self):
        view = progress_cut(80)
        claim = reserve(view)
        graph = graph_from_cut(view, 78, 10)
        orig = deepcopy(view)
        plan, cert, binding = signed(view)
        a, b = graph.topology.slots
        stripped = ResourceSlot(a.resource_id, a.slot_id, a.initial_setup, a.unavailable_windows)
        with self.assertRaises(FidelityError) as exc:
            verify_input_fidelity(orig, replace(graph, topology=replace(graph.topology, slots=(stripped, b))))
        self.assertEqual(exc.exception.missing_constraints[0]["path"], ("topology", "slots", 0, "reservations"))
        claim["ends_at"] = stamp(view, 17)
        self.assertNotEqual(a.reservations[0]["ends_at"], claim["ends_at"])
        self.assertFalse(verified_replay(view, plan, cert, binding)["passed"])
        for name in claim:
            changed = replace(a, reservations=(dict(a.reservations[0], **{name: "changed"}),))
            with self.subTest(name=name), self.assertRaises(FidelityError) as exc:
                verify_input_fidelity(orig, replace(graph, topology=replace(graph.topology, slots=(changed, b))))
            self.assertEqual(exc.exception.missing_constraints[0]["path"], ("topology", "slots", 0, "reservations", 0, name))
