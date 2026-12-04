"""Exercise content addressing across real solves with controlled timing instrumentation."""

from time import monotonic
from unittest.mock import patch

from iuos.engine import plan_schedule, verify_plan
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph, cut


def check_deterministic_digests(case, objective="makespan"):
    for model in (JOB, FLOW):
        graph = checked_graph(cut(model, 1))
        for horizon in (0, 120):
            with case.subTest(model=model, objective=objective, horizon=horizon):
                baseline = plan_schedule(graph, approval_lead_seconds=0) if horizon else None
                digests = []
                for duration in (0.12, 1.87):
                    clock = "iuos.engine." + ("_job_solver" if model == JOB else "_flow_solver") + ".monotonic"
                    start = monotonic()
                    with patch(clock, side_effect=(start, start + duration)):
                        plan = plan_schedule(graph, objective=objective, approval_lead_seconds=0,
                                             baseline_plan=baseline, freeze_horizon_s=horizon)
                    case.assertAlmostEqual(plan.solver_seconds, duration, places=3)
                    cert = verify_plan(plan, graph, baseline_plan=baseline)
                    case.assertTrue(cert.verified, cert.violations)
                    digests.append((plan.plan_id, cert.plan_digest, cert.change_digest, cert.cert_id))
                case.assertEqual(*digests)
