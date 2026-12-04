"""Strict batch evidence, immutable read projection, and typed negative coverage."""
from dataclasses import replace
from unittest import TestCase

from tests.fakes.batch_fixture import batch_cut, batch_graph, membership, report
from iuos.adapters.southbound_fidelity import FidelityError, verify_input_fidelity
from iuos.domain.strategy_coverage import COVERAGE_BATCH, coverage_for
from iuos.engine.solver import CoverageError, plan_schedule
from southbound_kit.mock_receiver.validation import validate_wire, ValidationError


class BatchContract(TestCase):
    def test_frozen_members_cannot_be_appended_removed_or_relabelled(self):
        for fault in ("late_add", "short", "over", "repeat", "recipe", "clock", "resource", "partial"):
            with self.subTest(fault=fault):
                cut = batch_cut(2)
                b, other = cut["topology"]["batches"]
                c = b["cycle"]
                if fault == "late_add":
                    b["member_instance_ids"].append(other["member_instance_ids"].pop())
                    c["max_load"] += 1
                if fault == "short":
                    b["member_instance_ids"].pop()
                    c["membership_sha256"] = membership(b)
                if fault == "over":
                    c["max_load"] = 1
                if fault == "repeat":
                    b["member_instance_ids"][1] = b["member_instance_ids"][0]
                    c["membership_sha256"] = membership(b)
                if fault == "recipe":
                    cut["units"][0]["attributes"]["form"] = "other"
                if fault == "clock":
                    c["unload_windows_s"] = [[10, 10]]
                if fault == "resource":
                    c["handling_resource_id"] = b["resource_id"]
                if fault == "partial":
                    c.update(state="running", actual={"start_s": 3})
                with self.assertRaises(ValidationError):
                    validate_wire("1.1", "snapshot", cut)

    def test_every_cycle_field_and_each_actual_timestamp_is_audited(self):
        cut = batch_cut()
        report(cut, "completed")
        graph = batch_graph(cut)
        batch, = graph.topology.batches
        self.assertEqual(graph.constraint_coverage_version, COVERAGE_BATCH)
        with self.assertRaises(TypeError):
            batch.cycle["actual"]["start_s"] = 44
        for field in (*batch.cycle, *batch.cycle["actual"]):
            with self.subTest(field=field):
                if field in batch.cycle:
                    altered = dict(batch.cycle, **{field: None})
                else:
                    altered = dict(batch.cycle, actual=dict(batch.cycle["actual"], **{field: -100}))
                topology = replace(graph.topology, batches=(replace(batch, cycle=altered),))
                with self.assertRaises(FidelityError) as err:
                    verify_input_fidelity(cut, replace(graph, topology=topology), max_spindle_temp_c=78)
                self.assertIn(field, err.exception.missing_constraints[0]["path"])

    def test_failed_batches_have_no_implicit_restart_or_soak_rack_support(self):
        cut = batch_cut()
        report(cut, "failed")
        graph = batch_graph(cut)
        with self.assertRaises(CoverageError) as err:
            plan_schedule(graph)
        self.assertIn("batch-1", err.exception.unsupported["production_batch"])
        matrix = coverage_for(COVERAGE_BATCH, "discrete_job_shop")
        self.assertNotEqual(matrix["buffer_soak_rack"].solver, matrix["production_batch"].solver)
