"""Validation-only multi-domain commits, reviewed recovery and effective business baselines."""

from uuid import uuid4

from .evidence import Evidence, error_reply, observe, require
from .probe_commit import CommitChecks, WRITERS
from .probe_io import assert_baseline, durable_state, positions, probe_request, read_snapshot, revision_match, validation_health
from .topology import validate_topology
from .wire import PLANE_B, digest, request


class TransactionProbe(CommitChecks):
    def __init__(self, adapter, evidence=None, witness=None):
        super().__init__(adapter, evidence or Evidence(), witness)
        self.baseline = None

    def prepare_run(self):
        health = validation_health(self.adapter)
        if not self.evidence.declared:
            self.evidence.configure(health)
        require(health["declared_capabilities"] == self.evidence.declared, "运行中能力声明已经变化")
        self.context = {"adapter_url": self.adapter, "plant_namespace": health["plant_namespace"]}
        view = read_snapshot(self.adapter, checked=True)
        validate_topology(view)
        revision_match(self.adapter, view)
        self.baseline = durable_state(view)
        self.initial_positions = positions(view)
        require(self.baseline["pending_transactions"] == [], "缺少明确的空 pending_transactions 基线或存在未结事务")
        self.fixtures = view.get("conformance", {})
        self.targets = [t for t, d in WRITERS.items() if self.evidence.declared[d]["write"]]
        for target in self.targets:
            require(self.evidence.declared[WRITERS[target]]["compensate"], f"{target} 未声明回滚，无法安全探测写入")
        return view

    def consistency(self):
        before = self.prepare_run()
        with observe(self.witness, "snapshot_drift", **self.context, before=before):
            response = request(self.adapter + PLANE_B + "snapshot?bypass_cache=true", probe=True)
            if response[0] == 409:
                error_reply(response, 409, "SNAPSHOT_DRIFT")
                outcome = "SNAPSHOT_DRIFT"
            else:
                status, result = response
                from .validation import validate
                validate("snapshot", result)
                require(status == 200 and result["consistency"] == "revision_checked" and
                        result["revisions"] != before["revisions"], "读取期变更未报告，或未获得新版本的一致切面")
                revision_match(self.adapter, result)
                outcome = "reread"
        assert_baseline(self.adapter, self.baseline)
        return {"snapshot_id": before["snapshot_id"], "read_during_change": outcome,
                "event_watermarks": before["event_watermarks"]}

    def write(self):
        if self.baseline is None:
            self.prepare_run()
        findings = self.evidence.writes.setdefault("committed", {})
        for target in self.targets:
            findings[WRITERS[target]] = self.check_target(target)
        return findings

    def reversal(self, receipt, reviewed=None):
        key = self.compensations.setdefault(receipt["receipt_id"], uuid4().hex)
        body = {"idempotency_key": key, "target": receipt["target"], "receipt": receipt}
        if reviewed is not None:
            body["reviewed"] = reviewed
        return body

    def compensate(self, body):
        result = probe_request(self.adapter, "compensations", body, retry=True)
        require(result[0] == 200, f"逆向补偿失败 {result}")
        receipt = body["receipt"]
        answer = result[1]
        require(answer["receipt_id"] == receipt["receipt_id"] and answer["target"] == receipt["target"]
                and answer["restored"] is True, "补偿未确认原写入回执")
        repeated = probe_request(self.adapter, "compensations", body)
        require(repeated == (200, {**answer, "replayed": True}), "重复补偿未返回原回执")
        after = read_snapshot(self.adapter, checked=True)
        revision_match(self.adapter, after)
        require(answer.get("after_revisions") and answer["after_revisions"].items() <= after["revisions"].items(),
                "补偿回执的写后版本与独立回读不一致")
        self.pending.pop()
        return receipt["receipt_id"]

    def reviewed_compensate(self, body, receipt):
        context = {**self.context, "target": body["target"], "body": body, "receipt": receipt}
        with observe(self.witness, "external_edit", **context) as evidence:
            changed = read_snapshot(self.adapter, checked=True)
            require(not receipt["after_revisions"].items() <= changed["revisions"].items(),
                    "独立人工修改未触发目标版本更新")
            attempted = self.reversal(receipt)
            conflict = error_reply(probe_request(self.adapter, "compensations", attempted), 409, "RECOVERY_REQUIRED")
            preview = conflict["details"].get("recovery_preview")
            require(isinstance(preview, dict) and preview, "恢复冲突未附 recovery_preview")
            assert_baseline(self.adapter, durable_state(changed))
            review = evidence.get("approve")
            require(callable(review) and review(preview) is True, "尚未取得对当前差异的现场确认")
            restored = self.compensate(self.reversal(receipt, preview))
        return restored

    def cleanup(self, *, review=False):
        restored = []
        while self.pending:
            body, receipt = self.pending[-1]
            domain = WRITERS[receipt["target"]]
            self.evidence.mark(domain, "compensate", "FAIL")
            if review and len(self.pending) == 1:
                restored.append(self.reviewed_compensate(body, receipt))
            else:
                restored.append(self.compensate(self.reversal(receipt)))
        final = assert_baseline(self.adapter, self.baseline, self.initial_positions)
        require(not self.uncertain, f"提交结果未确认，请核查幂等键 {sorted(self.uncertain)}")
        return {"receipt_ids": restored, "replayed": True, "before_sha256": digest(self.baseline),
                "restored_sha256": digest(final)}

    def partial_failures(self):
        scenarios = []
        for stop in range(1, len(self.targets)):
            steps = []
            for target in self.targets[:stop]:
                before, body = self.prepare(target)
                status, receipt = self.submit(body)
                require(status == 200, f"部分成功场景前置写入失败 {status}")
                self.check_written(before, body, receipt)
                steps.append(receipt["receipt_id"])
            target = self.targets[stop]
            _, failing = self.prepare(target)
            failing["expected_revisions"] = dict.fromkeys(failing["expected_revisions"], uuid4().hex)
            error_reply(self.submit(failing), 409, "STALE_REVISION")
            restored = self.cleanup()
            require(restored["receipt_ids"] == steps[::-1], "部分成功未按逆序撤销")
            scenarios.append({"failed_step": stop + 1, "failed_target": target, **restored})
        return scenarios

    def restore(self):
        if self.pending:
            body, receipt = self.pending[0]
            with observe(self.witness, "restart", **self.context, target=body["target"], body=body, receipt=receipt):
                status, replay = self.submit(body)
                require(status == 200 and replay == {**receipt, "replayed": True}, "重启后未恢复原提交回执")
        proof = self.cleanup(review=True)
        proof.update(partial_failures=self.partial_failures(), reviewed_recovery=bool(self.targets),
                     bridge_restart_replay=bool(self.targets))
        for target in self.targets:
            self.evidence.mark(WRITERS[target], "compensate", "PASS")
        self.evidence.writes["recovery"] = proof
        return proof
