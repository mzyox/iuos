"""Evidence is local, scoped and independent from an adapter's declaration."""
from unittest import TestCase
from dataclasses import replace

from iuos.domain.execution_capability import CapabilityTable, ExecutionWitness, TARGETS
from iuos.domain.strategy_coverage import COVERAGE_V11, coverage_for
from iuos.domain.constraint_coverage import CONSTRAINT_COVERAGE, STAGES, EXPLICIT_REJECT


def advertisement():
    return dict(protocol_version="1.1", plant_namespace="P", source_id="line-a", target_capabilities=[
        dict(target=t, read=True, write=True, compensate=True, readback=True, ready=True)
        for t in sorted(TARGETS)])


class Capabilities(TestCase):
    def test_old_matrix_is_unchanged_and_new_strategies_never_inherit_old_grants(self):
        self.assertEqual(len(STAGES), 6)
        self.assertEqual(coverage_for("k0.v1", "flow_sequence")["max_wait_s"].maturity, "L5")
        with self.assertRaises(ValueError):
            coverage_for("k0.v1", "hybrid_plant")
        for strategy in ("discrete_job_shop", "flow_sequence", "hybrid_plant"):
            rows = coverage_for(COVERAGE_V11, strategy)
            self.assertTrue(set(CONSTRAINT_COVERAGE) <= set(rows))
            self.assertEqual(rows["production_batch"].solver, EXPLICIT_REJECT)
            self.assertEqual(rows["material_handoff"].maturity, "L1")
            if strategy == "hybrid_plant":
                self.assertTrue(all(r.solver == EXPLICIT_REJECT for r in rows.values()))
            with self.assertRaises(TypeError):
                rows["fake"] = rows["max_wait_s"]

    def test_local_evidence_and_current_target_health_must_both_match(self):
        h = advertisement()
        w = ExecutionWitness("1.1","P","inventory_reservation","line-a","commit-1","read-1","undo-1")
        def table(h=h, witnesses=(w,)):
            return CapabilityTable.from_health(h, "P", "line-a", witnesses)
        self.assertTrue(table().can_execute(["inventory_reservation"]))
        self.assertFalse(table().can_execute(["inventory_reservation", "assembly_binding"]))
        self.assertFalse(table().can_execute([]))
        for changed in (replace(w, plant="Q"), replace(w, source="other"), replace(w, target="execution")):
            self.assertFalse(table(witnesses=(changed,)).can_execute(["inventory_reservation"]))
        for key in ("ready", "read", "write", "compensate", "readback"):
            bad = advertisement()
            next(r for r in bad["target_capabilities"] if r["target"]==w.target)[key]=False
            self.assertFalse(table(bad).can_execute([w.target]))
        self.assertFalse(table(witnesses=()).can_execute([w.target]))
        with self.assertRaises(ValueError):
            replace(w, recovery_id="")
        with self.assertRaises(ValueError):
            table(dict(h, plant_namespace="Q"))
        with self.assertRaises(ValueError):
            table({k: v for k, v in h.items() if k != "source_id"})

    def test_no_duplicate_or_truthy_flags(self):
        for fault in ("duplicate", "truthy", "unknown"):
            h = advertisement()
            rows = h["target_capabilities"]
            if fault == "duplicate":
                rows.append(rows[0].copy())
            elif fault == "truthy":
                rows[0]["write"] = "false"
            else:
                rows[0]["target"] = "other"
            with self.assertRaises(ValueError):
                CapabilityTable.from_health(h, "P", "line-a")
