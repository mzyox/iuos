"""Native conformance proposals must fit the actual resource calendar and process DAG."""

from datetime import datetime, timedelta
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from southbound_bridge.ledger import Ledger
from southbound_bridge.events import capture, page
from southbound_bridge.snapshot import project
from southbound_bridge.template import make_template
from tests.fakes.southbound_ports import BridgeFixture


class TemplatePlacementTest(TestCase):
    def setUp(self):
        self.view = project(BridgeFixture().source.sync_graph(), {})
        self.origin = datetime.fromisoformat(self.view["plant"]["shift_start"])

    def at(self, minute):
        return (self.origin + timedelta(minutes=minute)).isoformat()

    def test_other_order_and_outage_leave_one_gap_before_horizon(self):
        view = self.view
        view["schedules"].append(dict(allocation_id="old", order_id="ORD-B", operation_id="cut",
                                      resource_ids=["M1"], starts_at=self.at(0), ends_at=self.at(5), quantity=1))
        machine = next(r for r in view["resources"] if r["resource_id"] == "M1")
        machine["unavailable_windows"] = [[self.at(10), self.at(20)]]
        got = make_template(view, "ORD-A")
        self.assertEqual((got["resource_ids"], got["starts_at"], got["ends_at"]), (["M1"], self.at(20), self.at(40)))
        view["plant"]["horizon_s"] = 39 * 60
        self.assertIsNone(make_template(view, "ORD-A"))

    def test_running_predecessor_blocks_successor_until_actual_completion_and_lag(self):
        view = self.view
        job = dict(execution_id="card", order_id="ORD-A", unit_id="ORD-A/1", resource_id="M1",
                   operation_id="cut", state="running", completed_quantity=0, actual_starts_at=self.at(0))
        view["executions"].append(job)
        self.assertIsNone(make_template(view, "ORD-A"))
        job.update(state="completed", completed_quantity=1, actual_ends_at=self.at(20))
        op = next(r for r in view["processes"]["operations"] if r["operation_id"] == "inspect")
        op["min_lag_s"] = 300
        result = make_template(view, "ORD-A")
        self.assertEqual((result["operation_id"], result["resource_ids"], result["starts_at"]),
                         ("inspect", ["M3"], self.at(25)))

    def test_bom_revision_and_domain_event_follow_native_process_change(self):
        graph = BridgeFixture().source.sync_graph()
        original = project(graph, {})
        pid, spec = next(iter(graph.processes.items()))
        changed = project(replace(graph, processes={pid: replace(spec, version="next")}), {})
        self.assertNotEqual(original["revisions"]["process:" + pid], changed["revisions"]["process:" + pid])
        folder = self.enterContext(TemporaryDirectory())
        ledger = Ledger(Path(folder) / "events.sqlite3", graph.plant_namespace)
        self.addCleanup(ledger.close)
        previous = capture(ledger, original, self.at(0))["process"]
        current = capture(ledger, changed, self.at(1))["process"]
        self.assertEqual(current, previous + 1)
        event, = page(ledger, "process", previous)
        self.assertEqual((event["body"]["domain"], event["body"]["entity_ids"]), ("process", [pid]))
        self.assertEqual(capture(ledger, changed, self.at(2))["process"], current)
