"""A reporting query cannot become implicit permission to recompute, approve or synchronize."""
from dataclasses import replace
from threading import RLock
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock, patch

from iuos.app._reports import ReportArchive, ReportQueryError
from iuos.app.cockpit_state import _state
from iuos.app.mcp_server import McpRouter, _TOOLS
from iuos.domain import ApprovalTicket, CandidatePlan, SemanticGraph, canonical_json


def runtime(capacity=8):
    graph = SemanticGraph("site", version_tokens={"revision": "1"}, snapshot_id="cut", consistency="revision_checked")
    config = NS(plant_namespace="site", shift_start="08:00", timezone="UTC")
    return NS(config=config, operation_lock=RLock(), approval_secret="private-key", reports=ReportArchive(capacity),
              coordinator=NS(_lock=RLock(), _tickets={}, register_plan=Mock(), get_ticket=Mock()), last_full_snapshot=graph,
              plans={}, plan_snapshots={}, plan_wire_cuts={}, planning_cut=Mock(return_value=(graph, None)),
              sync_snapshot=Mock(side_effect=AssertionError), cockpit_snapshot=Mock(side_effect=AssertionError))


def failed(status="INFEASIBLE", key="trial"):
    conflicts = dict(proof_level="sufficient", conflict_set=[dict(constraint="due", object_id="O", token="secret")])
    return CandidatePlan(key, "site", (), {"revision": "1"}, "makespan", feasible=False, status=status,
                         strategy_id="discrete_job_shop", order_ids=("O",), snapshot_id="cut",
                         infeasibility_explanation=conflicts if status == "INFEASIBLE" else {})


class PlanningReports(TestCase):
    def test_failure_queries_have_no_sync_solve_dispatch_or_credentials(self):
        r = runtime()
        router = McpRouter(r)
        with patch("iuos.app.mcp_server.plan_schedule", side_effect=[failed(), failed("UNKNOWN", "b")]) as solve:
            for _ in range(2):
                router._plan_schedule(["O"])
            self.assertFalse(r.plans)
            r.coordinator.register_plan.assert_not_called()
            page = _state(r, "reports=1&order_id=O&stale=false")["reports"]
            self.assertEqual([x["status"] for x in page["items"]], ["UNKNOWN", "INFEASIBLE"])
            self.assertFalse(any(x["dispatch_executable"] for x in page["items"]))
            reply = router._call_tool("iuos_diagnose", {"work_order_ids": ["O"], "reports": {}})
            self.assertEqual(reply["structuredContent"]["reports"], page)
            self.assertEqual(len(_TOOLS), 8)
            self.assertNotIn("secret", canonical_json(reply))
            self.assertEqual(solve.call_count, 2)
            self.assertEqual(page["items"][1]["conflicts"][0]["object_id"], "O")
        self.assertEqual(_state(r, "reports=1&order_id=other")["reports"]["total"], 0)
        self.assertEqual(_state(r, "reports=1&snapshot_id=foreign")["reports"]["total"], 0)

    def test_no_writes_on_expiry_and_invalid_query(self):
        r = runtime()
        ticket = ApprovalTicket("a", "trial", "cert", "digest", 1)
        r.coordinator._tickets["a"] = ticket
        self.assertEqual(_state(r, "reports=1")["reports"]["total"], 0)
        self.assertEqual(ticket.status, "pending")
        for q in ("reports=1&limit=0", "reports=1&plant_namespace=foreign", "reports=1&stale=1",
                  "reports=1&offset=-1", "reports=1&plan_id=a&plan_id=b", "reports=1&solve=true"):
            with self.assertRaises(ReportQueryError, msg=q):
                _state(r, q)
        self.assertFalse(r.sync_snapshot.called or r.cockpit_snapshot.called)

    def test_capacity_paging_and_stale_read_at_changed_revision(self):
        r = runtime(4)
        for i in range(16):
            r.reports.plan(r.last_full_snapshot, failed(key=str(i)))
        page = _state(r, "reports=1&limit=2")["reports"]
        self.assertEqual((page["total"], page["next_offset"]), (4, 2))
        self.assertEqual(_state(r, "reports=1&offset=2")["reports"]["items"][0]["plan_id"], "13")
        r.last_full_snapshot = replace(r.last_full_snapshot, version_tokens={"revision": "2"})
        item = _state(r, "reports=1&stale=true&plan_id=15")["reports"]["items"][0]
        self.assertTrue(item["stale"])
        self.assertEqual(_state(r, "reports=1&stale=false")["reports"]["total"], 0)
        self.assertEqual(_state(r, "reports=1&report_id=" + item["report_id"])["reports"]["total"], 1)

    def test_missing_history_and_partial_coverage_are_reports_only(self):
        r = runtime()
        router = McpRouter(r)
        with self.assertRaises(KeyError):
            router._plan_schedule(["O"], baseline_plan_id="absent")
        from iuos.engine.solver import CoverageError
        with patch("iuos.app.mcp_server.plan_schedule", side_effect=CoverageError("flow_sequence", {"slot": ["R"]})):
            with self.assertRaises(CoverageError):
                router._plan_schedule(["O"])
        rows = _state(r, "reports=1")["reports"]["items"]
        self.assertEqual([x["status"] for x in rows], ["UNSUPPORTED", "BASELINE_UNAVAILABLE"])
        self.assertTrue(rows[1]["stale"])
        self.assertFalse(r.plans)


class ReportScenarios(TestCase):
    def make_session(self, wire):
        from iuos.app.what_if_api import WhatIfSession
        from iuos.adapters.southbound_graph import graph_from_cut
        r = runtime()
        r.config.plant_namespace = wire["plant_namespace"]
        r.config.max_spindle_temp_c = 78
        r.config.raw_config = {"southbound": {"source_id": wire.get("source_id", wire["plant_namespace"])}}
        r.last_full_snapshot = graph_from_cut(wire, 78, 10)
        r.coordinator._certs = {}
        return WhatIfSession(r, None)

    def test_batch_certificate_is_separate_from_reservation(self):
        from tests.fakes.batch_fixture import batch_cut
        from tests.unit.test_verified_replay import signed
        wire = batch_cut()
        plan, cert, _ = signed(wire)
        r = self.make_session(wire).runtime
        r.reports.plan(r.last_full_snapshot, plan)
        r.reports.certificate(cert)
        row = _state(r, "reports=1")["reports"]["items"][0]
        self.assertTrue(row["certificate"]["verified"])
        self.assertEqual(row["production_batches"][0]["member_count"], 2)
        self.assertEqual(row["material_claim_count"], 0)
        self.assertTrue(row["coverage"])
        self.assertNotIn("reservation_success", row)

    def test_explicit_prescription_requires_a_trusted_source_policy(self):
        from tests.unit.test_prescriptions import late
        from iuos.app._report_analysis import run_analysis
        from iuos.engine.solver import plan_schedule
        w, policy = late()
        session = self.make_session(w)
        r = session.runtime
        key = w["snapshot_id"]
        plan = plan_schedule(r.last_full_snapshot, as_of=w["as_of"])
        self.assertFalse(plan.feasible)
        r.reports.plan(r.last_full_snapshot, plan, w)
        query = dict(analysis="prescription", snapshot_id=key)
        for body in (query, dict(query, policy=policy)):
            with self.assertRaises(ValueError):
                run_analysis(session, body)
        r.config.raw_config["prescription_policies"] = {key: policy}
        row = run_analysis(session, query)
        self.assertEqual(row["status"], "PROVEN_MINIMUM")
        self.assertTrue(row["prescriptions"][0]["certificate"]["verified"])
        self.assertNotIn("authorized_by", canonical_json(row))
        self.assertFalse(r.plans)

    def test_prescription_uses_runtime_limits_on_every_cut(self):
        from iuos.adapters.southbound_graph import graph_from_cut
        from iuos.app._report_analysis import run_analysis
        from tests.unit.test_prescriptions import late
        w, policy = late()
        session = self.make_session(w)
        r = session.runtime
        key = w["snapshot_id"]
        r.plan_wire_cuts[key] = w
        r.config.max_spindle_temp_c = 68.5
        r.config.raw_config.update(prescription_policies={key: policy}, fuxa={"poll_stale_seconds": 4})
        r.config.raw_config["southbound"]["poll_stale_seconds"] = 2
        with patch("iuos.app._prescriptions.graph_from_cut", wraps=graph_from_cut) as original, \
                patch("iuos.app._scenarios.graph_from_cut", wraps=graph_from_cut) as derived:
            run_analysis(session, dict(analysis="prescription", snapshot_id=key))
        self.assertEqual(original.call_args.args[1:], (68.5, 2))
        self.assertTrue(derived.called)
        self.assertTrue(all(call.args[1:] == (68.5, 2) for call in derived.call_args_list))

    def test_hardening_uses_fuxa_fallback_for_solve_and_both_replays(self):
        from iuos.adapters.southbound_graph import graph_from_cut
        from iuos.app._report_analysis import run_analysis
        from tests.unit.test_scenario_analysis import decision, signed, slot_cut
        w = slot_cut()
        w["processes"]["operations"][0]["duration_s"] = 45
        plan, cert, _ = signed(w)
        session = self.make_session(w)
        r = session.runtime
        r.config.max_spindle_temp_c = 68.5
        r.config.raw_config["fuxa"] = {"poll_stale_seconds": "4"}
        r.plans[plan.plan_id] = plan
        r.coordinator._certs[cert.cert_id] = cert
        r.plan_wire_cuts[w["snapshot_id"]] = w
        body = dict(analysis="robustness", snapshot_id=w["snapshot_id"], plan_id=plan.plan_id,
                    cert_id=cert.cert_id, seeds=[7], decision=decision(w))
        with patch("iuos.app._verified_reference.graph_from_cut", wraps=graph_from_cut) as replay, \
                patch("iuos.app._scenarios.graph_from_cut", wraps=graph_from_cut) as derived:
            run_analysis(session, body)
        self.assertEqual([call.args[1:] for call in replay.call_args_list], [(68.5, 4)] * 2)
        self.assertEqual(derived.call_args.args[1:], (68.5, 4))

    def test_paired_analysis_runs_only_on_explicit_post(self):
        from tests.unit.test_scenario_analysis import decision, signed, slot_cut
        from iuos.app.what_if_api import RUN_ROUTE
        wire = slot_cut()
        wire["processes"]["operations"][0]["duration_s"] = 45
        plan, cert, _ = signed(wire)
        session = self.make_session(wire)
        r = session.runtime
        r.plans[plan.plan_id] = plan
        r.coordinator._certs[cert.cert_id] = cert
        r.plan_wire_cuts[wire["snapshot_id"]] = wire
        body = dict(analysis="robustness", plan_id=plan.plan_id, cert_id=cert.cert_id, snapshot_id=wire["snapshot_id"],
                    seeds=[7, 8], duration_bp=0, decision=decision(wire))
        path = "what-if/runs"
        row = session.request(NS(command="POST", path=path), RUN_ROUTE.fullmatch(path), lambda _: body)
        self.assertEqual(row["status"], "COMPLETE")
        self.assertEqual(row["completed_pairs"], 2)
        self.assertNotIn("samples", row)
        with patch("iuos.app._report_analysis.assess_hardening", side_effect=AssertionError):
            self.assertEqual(_state(r, "reports=1&run_id=" + row["run_id"])["reports"]["items"], [row])
        self.assertFalse(row["dispatch_executable"])
