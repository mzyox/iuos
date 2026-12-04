"""Re-entry issues keep their own receipt, visit and consumption time across rolling replay."""

from dataclasses import replace
from unittest import TestCase

from iuos.app.what_if_api import _plan_rows
from iuos.domain.canonical import _normalize
from iuos.engine import plan_schedule, verify_plan
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph, materials, stamp
from tests.helpers.rework_cases import rework_view
from twin_hub.simulation import RunStore


def inspections(model, rolling):
    view = rework_view(model, rolling=rolling)
    if rolling:
        view.update(as_of=stamp(view, 7), captured_at=stamp(view, 7))
    materials(view, "inspect", by_order=True)
    row, = view["materials"]["requirements"]
    row.update(quantity=2, gross_quantity=2, consume_at="end")
    lot, = view["materials"]["supplies"]
    lot.update(supply_id="lot-b", available_at=stamp(view, 0), available_s=0, on_hand=1, available=1)
    view["materials"]["supplies"].append(dict(lot, supply_id="lot-a"))
    graph = checked_graph(view)
    plan = plan_schedule(graph, objective="makespan", approval_lead_seconds=0, as_of=stamp(view, 7) if rolling else None)
    # Either receipt could satisfy either inspection. Pin the later lexical receipt to visit 1.
    claims = [dict(c, supply_id="lot-b" if c["operation_instance_id"] == "U-inspect-1" else "lot-a")
              for c in plan.material_lot_allocations]
    raw = dict(_normalize(plan.flow_result), material_lot_allocations=claims) if model == FLOW else {}
    return view, graph, replace(plan, flow_result=raw, material_lot_allocations=claims), claims


class ReentryMaterialTests(TestCase):
    def test_replay_issues_each_inspections_named_receipt_at_its_own_completion(self):
        for model in (JOB, FLOW):
            for rolling in (False, True):
                with self.subTest(model=model, rolling=rolling):
                    view, graph, plan, claims = inspections(model, rolling)
                    cert = verify_plan(plan, graph)
                    self.assertTrue(cert.verified, cert.violations)
                    rows = _plan_rows(plan, view)
                    run = RunStore().create(view, rows, material_lot_allocations=claims, lot_as_of=plan.as_of)
                    issues = run["tracks"]["candidate"]["material_lot_allocations"]
                    observed = [(r["operation_instance_id"], r["supply_id"], r["consume_s"]) for r in issues]
                    expected = [("U-inspect-1", "lot-b", 4), ("U-inspect-2", "lot-a", 8)]
                    # The cut has already posted visit 1 when rolling. Replay must never issue it twice.
                    self.assertEqual(observed, expected[int(rolling):])
                    forged = [dict(c, consume_s=8) if c["operation_instance_id"] == "U-inspect-1" else c for c in claims]
                    with self.assertRaisesRegex(ValueError, "consumption instant"):
                        RunStore().create(view, rows, material_lot_allocations=forged, lot_as_of=plan.as_of)
