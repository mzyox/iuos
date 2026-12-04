"""Run a bounded paired experiment on two app-gated no-disturbance projections."""

from copy import deepcopy
from time import monotonic

from southbound_kit.mock_receiver.topology import normalized_resources
from twin_hub.common import second

from .engine import simulate_track
from .equivalence import cut_binding
from .lot_claims import validate_claims
from .robust_draws import MAX_SEEDS, VERSION, Observation, digest, draw_visits, outages, validate
from .robust_stats import METHOD, deadlines, difference, observe, summarize
from .trace_guard import check_scope, integer


_HINT = ("order_id", "operation_instance_id", "unit_id", "operation_id", "visit_index", "route_version",
         "resource_ids", "start_s", "slot_id", "segment_id")
_INVALID = (KeyError, IndexError, ValueError, TypeError, AttributeError, OverflowError, ZeroDivisionError)
_RULES = dict(generator="SHA-256 keyed JSON counter, first 64 bits big-endian, unbiased rejection, max 64 draws",
              duration="Integer uniform [-duration_bp,+duration_bp] per pending order/visit, nearest second half up, min 1.",
              downtime="Independent Bernoulli basis points and inclusive integer uniform starts in shift seconds. "
                       "Clip to the future horizon and union touching or overlapping intervals per resource.",
              locked="Completed and running MES durations are unchanged. Future downtime may interrupt remaining work.",
              observation="Block offsets are relative to as_of. Order finishes and outages use shift seconds.")


class _Unsupported(ValueError):
    pass


class _Arm:
    def __init__(self, snapshot, reference):
        self.cut, ref = deepcopy(snapshot), deepcopy(reference)
        cut = self.cut
        if (cut["plant"]["planning_model"] not in ("flow_sequence", "discrete_job_shop")
                or cut.get("topology", {}).get("batches") or cut.get("topology", {}).get("handoffs")):
            raise _Unsupported("Sampling requires an ordinary flow, a slotted flow or a discrete job shop")
        if ref["binding"] != cut_binding(cut):
            raise ValueError("Paired input differs from the frozen replay")
        check_scope(cut, ref["selected_order_ids"])
        self.selected = deadlines(cut, ref["selected_order_ids"])
        self.resources = {row["resource_id"] for row in normalized_resources(cut)}
        self.horizon = integer(cut["plant"]["horizon_s"])
        self.cutoff = second(cut["as_of"]) - second(cut["plant"]["shift_start"])
        if self.horizon <= max(0, self.cutoff):
            raise ValueError("Sampling needs a future observation window")
        self.pins = validate_claims(cut, ref["operations"], ref["material_lot_allocations"])
        self.hints, self.identities = [], {}
        for row in ref["operations"]:
            key = row["order_id"], row["operation_instance_id"]
            if key in self.identities or type(row["locked"]) is not bool:
                raise ValueError("Duplicate or ambiguous sampled operation")
            self.identities[key] = tuple(row[k] for k in ("unit_id", "operation_id", "visit_index", "route_version", "locked"))
            if not row["locked"]:
                self.hints.append({k: row[k] for k in _HINT if k in row})
        if not self.identities:
            raise ValueError("Missing sampled operations")
        self.fingerprint = digest(ref)

    def scope(self):
        return (self.cut["as_of"], self.cut["plant"]["shift_start"], self.horizon, self.selected,
                self.resources, self.identities)

    def run(self, shifts, windows, check):
        check()
        sample = Observation(shifts, check)
        extras = [dict(w, start_s=w["start_s"]-self.cutoff, end_s=w["end_s"]-self.cutoff) for w in windows]
        trace = simulate_track(self.cut, self.hints, dict(ad_hoc_unavailable_windows=extras),
                               deepcopy(self.pins), trace_transfers=True, sample=sample)
        check()
        return observe(self.cut, trace, self.selected, sample, self.cutoff)


def _configuration(arms, seeds, duration_bp, downtime, budget_ms):
    original, hardened = arms
    if original.scope() != hardened.scope():
        raise ValueError("Paired tracks need identical order, clock, resource and visit populations")
    rules = validate(seeds, duration_bp, [] if downtime is None else downtime, budget_ms, original.resources)
    config = dict(sampling_version=VERSION, seeds=list(seeds), duration_bp=duration_bp, downtime=rules,
                  original_digest=original.fingerprint, hardened_digest=hardened.fingerprint,
                  horizon_s=original.horizon, cutoff_s=original.cutoff, selected_order_ids=sorted(original.selected))
    return dict(config, scenario_digest=digest(config), budget_ms=budget_ms, sampling_rules=dict(_RULES),
                methods=dict(METHOD))


def _one(seed, arms, report, check):
    original, hardened = arms
    pending = [key for key, identity in original.identities.items() if not identity[-1]]
    shifts = draw_visits(seed, pending, report["duration_bp"])
    windows = outages(seed, report["downtime"], original.cutoff, original.horizon)
    pair = dict(seed=seed, downtime=windows, draws=[dict(order_id=k[0], operation_instance_id=k[1], delta_bp=v)
                                                  for k, v in shifts.items()])
    pair["original"] = original.run(shifts, windows, check)
    pair["hardened"] = hardened.run(shifts, windows, check)
    check()
    return pair


def paired_samples(original_cut, original_reference, hardened_cut, hardened_reference, *,
                   seeds, duration_bp=1000, downtime=None, budget_ms=10000):
    """The caller verifies both projections. Keep complete pairs only, including on a budget stop."""
    start = monotonic()
    report = dict(status="INVALID_INPUT", sampling_version=VERSION, samples=[], completed_pairs=0,
                  requested_pairs=len(seeds) if isinstance(seeds, (tuple, list)) else 0)
    if report["requested_pairs"] > MAX_SEEDS:
        return dict(report, status="SAMPLE_LIMIT", limit=MAX_SEEDS)

    def check():
        if (monotonic() - start)*1000 >= budget_ms:
            raise TimeoutError("Paired simulation budget exhausted")

    try:
        arms = _Arm(original_cut, original_reference), _Arm(hardened_cut, hardened_reference)
        report.update(_configuration(arms, seeds, duration_bp, downtime, budget_ms))
    except _Unsupported as exc:
        return dict(report, status="UNSUPPORTED", reason=str(exc))
    except _INVALID as exc:
        return dict(report, reason=str(exc))
    for seed in report["seeds"]:
        try:
            check()
            row = _one(seed, arms, report, check)
        except TimeoutError as exc:
            report.update(status="BUDGET_EXHAUSTED", interrupted_seed=seed, reason=str(exc))
            break
        except _INVALID as exc:
            report.update(status="FAILED", interrupted_seed=seed, reason=str(exc))
            break
        report["samples"].append(row)
    else:
        report["status"] = "COMPLETE"
    samples = report["samples"]
    report["completed_pairs"] = len(samples)
    if samples:
        n = len(arms[0].selected)
        for arm in ("original", "hardened"):
            report[arm] = summarize([row[arm] for row in samples], n)
        report["delta"] = difference(samples, n)
    return report
