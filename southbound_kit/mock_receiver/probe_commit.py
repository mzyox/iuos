"""Independent write, race, retry, tamper and read-back checks for advertised templates."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from copy import deepcopy
from threading import Barrier
from uuid import uuid4

from .evidence import error_reply, observe, require
from .probe_io import assert_baseline, check_positions, durable_state, positions, probe_request, read_snapshot, revision_match
from .validation import validate
from .wire import encode


WRITERS = {"schedule": "aps_schedule", "execution": "mes_execution", "control": "plc_control"}


def proposal(view, fixtures, target):
    template = deepcopy(fixtures.get(target))
    require(template, f"$.conformance.{target} 缺少限定验证资源的模板")
    if target == "control":
        ids = template["resource_ids"]
        payload = {k: template[k] for k in ("resource_ids", "structured_text")}
    elif target == "execution":
        payload, ids = {"executions": [template]}, [template["order_id"]]
    else:
        template["allocation_id"] = "T1-" + uuid4().hex
        payload, ids = {"allocations": [template]}, [template["order_id"]]
    keys = [target + ":" + identifier for identifier in ids]
    return {"target": target, "payload": payload, "snapshot_id": view["snapshot_id"],
            "expected_revisions": {key: view["revisions"][key] for key in keys}, "idempotency_key": uuid4().hex}


def expected_readback(before, body, receipt):
    expected = deepcopy(durable_state(before))
    target = body["target"]
    if target == "control":
        for row in expected["control"]:
            key = "control:" + row["resource_id"]
            if key in receipt["after_revisions"]:
                row["program_version"] = receipt["after_revisions"][key]
        expected["control"].sort(key=encode)
    else:
        name, rows, identifier = (("schedules", "allocations", "allocation_id") if target == "schedule"
                                  else ("executions", "executions", "execution_id"))
        update = body["payload"][rows][0]
        expected[name] = sorted([r for r in expected[name] if r[identifier] != update[identifier]] + [update], key=encode)
    return expected


class CommitChecks:
    def __init__(self, adapter, evidence, witness):
        self.adapter, self.evidence, self.witness = adapter, evidence, witness
        self.pending = []
        self.uncertain = set()
        self.compensations = {}

    def prepare(self, target):
        view = read_snapshot(self.adapter, checked=True)
        revision_match(self.adapter, view)
        body = proposal(view, self.fixtures, target)
        validate("commit", body)
        return view, body

    def submit(self, body, *, lose_response=False):
        key = body["idempotency_key"]
        self.uncertain.add(key)
        status, reply = probe_request(self.adapter, "commits", body, retry=True, lose_first_response=lose_response)
        receipt = reply if status == 200 else reply.get("error", {}).get("details", {}).get("recovery_receipt")
        if receipt:
            require(receipt.get("receipt_id") and receipt.get("compensation_token"), "缺少可恢复的写入回执")
            if all(r["receipt_id"] != receipt["receipt_id"] for _, r in self.pending):
                self.pending.append((body, receipt))
        if status < 500:
            self.uncertain.discard(key)
        return status, reply

    def failed_readback(self, target):
        before, body = self.prepare(target)
        with observe(self.witness, "readback_mismatch", **self.context, target=target, body=body):
            error_reply(self.submit(body), 409, "READBACK_MISMATCH")
        assert_baseline(self.adapter, durable_state(before), positions(before))

    def competing_writes(self, body):
        bodies = [body, {**body, "idempotency_key": uuid4().hex}]
        barrier = Barrier(2)

        def submit(candidate):
            barrier.wait(10)
            return self.submit(candidate, lose_response=True)

        with ThreadPoolExecutor(2) as workers:
            calls = [workers.submit(copy_context().run, submit, candidate) for candidate in bodies]
            results = [call.result() for call in calls]
        winners = [i for i, (status, _) in enumerate(results) if status == 200]
        require(len(winners) == 1, f"并发提交应仅成功一笔，实际状态 {[r[0] for r in results]}")
        winner = winners[0]
        error_reply(results[1 - winner], 409, "STALE_REVISION")
        require(results[winner][1].get("replayed") is True, "首次成功应答丢失后未重放原回执")
        return bodies[winner], results[winner][1]

    def check_written(self, before, body, receipt):
        validate("receipt", receipt)
        require(receipt["target"] == body["target"], "回执目标错误")
        view = read_snapshot(self.adapter, checked=True)
        check_positions(positions(before), view)
        tokens = revision_match(self.adapter, view)
        previous = body["expected_revisions"]
        actual = {key: tokens[key] for key in previous}
        require(receipt["before_revisions"] == previous and actual == receipt["after_revisions"]
                and all(actual[k] != previous[k] for k in previous), "写入前后版本与回执不符")
        require(durable_state(view) == expected_readback(before, body, receipt),
                "写后独立回读与测试请求不一致，或其他业务记录发生改变")
        return view

    def check_target(self, target):
        domain = WRITERS[target]
        self.evidence.mark(domain, "write", "FAIL")
        self.failed_readback(target)
        before, body = self.prepare(target)
        self.evidence.mark(domain, "version_conflict", "FAIL")
        body, receipt = self.competing_writes(body)
        after = self.check_written(before, body, receipt)
        status, replay = self.submit(body)
        require(status == 200 and replay == {**receipt, "replayed": True}, "同键重试未重放原回执")
        key = next(iter(body["expected_revisions"]))
        altered = {**body, "expected_revisions": {**body["expected_revisions"], key: uuid4().hex}}
        error_reply(self.submit(altered), 409, "IDEMPOTENCY_CONFLICT")
        error_reply(self.submit({**body, "idempotency_key": uuid4().hex}), 409, "STALE_REVISION")
        assert_baseline(self.adapter, durable_state(after))
        for action in ("write", "version_conflict"):
            self.evidence.mark(domain, action, "PASS")
        return {"receipt_id": receipt["receipt_id"], "before_revisions": receipt["before_revisions"],
                "after_revisions": receipt["after_revisions"], "snapshot_id": body["snapshot_id"],
                "concurrent_statuses": [200, 409], "idempotency_conflict": 409, "readback_mismatch_protected": True,
                "duplicate_commit_replayed": True, "lost_response_retried": True}
