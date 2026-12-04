"""Counter-based paired samples. No process RNG, no mutable global state."""

from collections import defaultdict
from hashlib import sha256
import json

from .calendar import _merged
from .trace_guard import integer


VERSION = "iuos.paired.sha256.v1"
MAX_SEEDS = 1000
MAX_BUDGET_MS = 120000
MAX_WINDOWS = 128
WINDOW = {"resource_id", "earliest_s", "latest_s", "duration_s", "probability_bp"}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(value):
    return sha256(canonical(value).encode("utf-8")).hexdigest()


def uniform(seed, label, size):
    """Draw on [0,size) by rejection, big-endian SHA-256 first 64 bits."""
    if not 1 <= size <= 2**63:
        raise ValueError("Invalid uniform range")
    bound = 2**64 - 2**64 % size
    for counter in range(64):
        x = int(digest([VERSION, seed, label, counter])[:16], 16)
        if x < bound:
            return x % size
    raise ValueError("Rejection budget exhausted")


def validate(seeds, duration_bp, downtime, budget_ms, resources):
    if (not isinstance(seeds, (list, tuple)) or not seeds or len(set(seeds)) != len(seeds)
            or any(not 0 <= integer(seed) < 2**64 for seed in seeds)
            or not 0 <= integer(duration_bp) <= 10000 or not 1 <= integer(budget_ms) <= MAX_BUDGET_MS):
        raise ValueError("Expected unique uint64 seeds, bounded duration spread and positive time budget")
    if not isinstance(downtime, (list, tuple)) or len(downtime) > MAX_WINDOWS:
        raise ValueError("Invalid downtime specification count")
    for rule in downtime:
        if (set(rule) != WINDOW or rule["resource_id"] not in resources
                or not 0 <= integer(rule["probability_bp"]) <= 10000
                or not 0 <= integer(rule["earliest_s"]) <= integer(rule["latest_s"]) < 2**62
                or not 0 < integer(rule["duration_s"]) < 2**62):
            raise ValueError("Expected bounded whole-second downtime on a known resource")
    return sorted(downtime, key=canonical)


def outages(seed, rules, cutoff, stop):
    grouped = defaultdict(list)
    occurrences = defaultdict(int)
    for rule in rules:
        token = digest(rule)
        key = [token, occurrences[token]]
        occurrences[token] += 1
        if uniform(seed, ["down", key], 10000) >= rule["probability_bp"]:
            continue
        start = rule["earliest_s"] + uniform(seed, ["start", key], rule["latest_s"]-rule["earliest_s"]+1)
        end = min(stop, start + rule["duration_s"])
        if max(cutoff, start) < end:
            grouped[rule["resource_id"]].append((max(cutoff, start), end))
    return [dict(resource_id=rid, start_s=a, end_s=b)
            for rid in sorted(grouped) for a, b in _merged(grouped[rid])]


def draw_visits(seed, identities, spread):
    return {key: uniform(seed, ["duration", *key], 2*spread+1) - spread for key in sorted(identities)}


def duration(seconds, delta):
    return max(1, (integer(seconds)*(10000+delta)+5000)//10000)


class Observation:
    def __init__(self, shifts, check_budget):
        self.shifts, self.check_budget = shifts, check_budget
        self.pending, self.blocks, self.durations = {}, [], {}

    def start(self, task):
        seconds = duration(task.duration(), self.shifts[task.key])
        self.durations[task.key] = seconds
        return seconds

    def admission(self, task, bid, at, full):
        key = task.key, bid
        if full:
            self.pending.setdefault(key, at)
        elif key in self.pending:
            self.close(key, at, False)

    def close(self, key, at, censored):
        (oid, instance), bid = key
        self.blocks.append(dict(order_id=oid, operation_instance_id=instance, buffer_id=bid,
                                start_s=self.pending.pop(key), end_s=at, censored=censored))

    def finish(self, horizon):
        for key in sorted(self.pending):
            self.close(key, horizon, True)
        return sorted(self.blocks, key=lambda r: (r["start_s"], r["buffer_id"], r["order_id"], r["operation_instance_id"]))
