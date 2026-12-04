"""A validation-only plane B peer with authoritative reads and reversible business records."""

from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import RLock, Thread
from urllib.parse import parse_qs, urlsplit

from iuos.domain import sha256_hex
from southbound_kit.mock_receiver.validation import validate

from .automotive_emitter.model import example


def view_for(model):
    state = example("automotive")
    first, last = "form", "finish"
    resources, ops = [], []
    for i, key in enumerate((first, last)):
        rid = "machine-" + key
        layout = dict(zone=key, stage_order=i, lane_index=0, upstream_ids=["queue"] if i else [],
                      downstream_ids=[] if i else ["queue"])
        resources.append(dict(resource_id=rid, dimension="equipment", role=key, capabilities=["type"], capacity=4,
                              telemetry_required=True, state="idle", layout=layout, initial_setup="type"))
        ops.append(dict(operation_id=key, predecessor_ids=[first] if i else [], required_roles=[key],
                        required_capabilities=["type"], duration_s=60, min_lag_s=0, parameters={}))
    resources[0]["max_run"] = 2
    state["plant"].update(planning_model=model)
    if model == "flow_sequence":
        # This independent v1 peer publishes its cumulative line limit in capacity.
        state["plant"]["capacity_semantics"] = "legacy_v1_flow_quota"
    state.update(resources=resources, processes=dict(operations=ops, sequence_setup={
        s: {"type": {"type": dict(duration_s=0, cost=0)}} for s in (first, last)}, run_length_bounds={resources[0]["resource_id"]: {"minimum": 1, "maximum": 2}},
        sliding_window_caps=[]), materials=dict(requirements=[], supplies=[]))
    state["orders"][0]["quantity"] = 1
    state["units"] = [dict(state["units"][1], route=[first, last], attributes={first: "type", last: "type"})]
    state["buffers"] = [dict(state["buffers"][1], buffer_id="queue", upstream_ids=[resources[0]["resource_id"]],
                             downstream_ids=[resources[1]["resource_id"]])]
    state["telemetry"] = [dict(state["telemetry"][0], resource_id=r["resource_id"]) for r in resources]
    state["control"] = [dict(resource_id=r["resource_id"], observed_at=state["captured_at"], program_version="prior",
                             registers={}, project_resources=[s["resource_id"] for s in resources]) for r in resources]
    state["revisions"].update({"control:" + r["resource_id"]: "prior" for r in resources})
    state["revisions"]["order:ORDER-A"] = "v0"
    state.pop("conformance")
    return state


class PlanningPeer:
    def __init__(self, model, secret):
        self.state = view_for(model)
        self.secret, self.lock = secret, RLock()
        self.fail_target = self.lose_first_ack = self.old_sample = None
        self.control_available = True
        self.journal, self.actions, self.requests, self.cuts = {}, [], [], {}

    def call(self, path, body, headers):
        self.requests.append((path, body))
        uri = urlsplit(path)
        if parse_qs(uri.query).get("bypass_cache") != ["true"]:
            raise ValueError("expected bypass_cache=true")
        route = uri.path.rsplit("/", 1)[1]
        if route == "snapshot":
            view = deepcopy(self.state)
            view["captured_at"] = view["as_of"] = datetime.now(UTC).isoformat(timespec="seconds")
            for r in view["telemetry"]:
                r["observed_at"] = self.old_sample or view["captured_at"]
            view["snapshot_id"] = sha256_hex((view["revisions"], len(self.requests)))
            self.cuts[view["snapshot_id"]] = view["revisions"]
            return 200, view
        if route == "health":
            h = example("push")["register"]
            h["declared_capabilities"]["plc_control"] = dict.fromkeys(("read", "write", "compensate", "version_conflict"), self.control_available)
            return 200, {**h, "domains": {k: {"ready": True} for k in
                                         ("order", "process", "schedule", "execution", "inventory", "telemetry", "control")}}
        action = {"commits": "commit", "compensations": "compensate"}[route]
        digest = sha256_hex(dict(action=action, plant_namespace=self.state["plant_namespace"], request=body))
        signature = hmac.new(self.secret.encode(), digest.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(headers.get("X-IUOS-Dispatch-Signature", ""), signature):
            return 403, {"error": {"code": "UNAUTHORIZED"}}
        if not body["bypass_cache"]:
            raise ValueError("missing body bypass_cache")
        target = body["target"]
        field = {"schedule": "schedules", "execution": "executions", "control": "control"}[target]
        if action == "compensate":
            receipt = body["receipt"]
            prior, saved = self.journal[receipt["receipt_id"]]
            if saved != receipt:
                raise ValueError("wrong receipt")
            self.actions.append((action, target))
            self.state[field] = prior
            self.state["revisions"].update(saved["before_revisions"])
            return 200, dict(saved, restored=True, after_revisions=saved["before_revisions"])
        validate("commit", body)
        if entry := self.journal.get(body["idempotency_key"]):
            prior, reply = entry
            return 200, dict(reply, replayed=True)
        revisions = body["expected_revisions"]
        if self.cuts[body["snapshot_id"]] != self.state["revisions"] or not revisions.items() <= self.state["revisions"].items():
            return 409, {"error": {"code": "STALE_REVISION"}}
        if target == self.fail_target:
            return 409, {"error": {"code": "STALE_REVISION"}}
        key, payload = body["idempotency_key"], body["payload"]
        prior = deepcopy(self.state[field])
        after = {k: sha256_hex(payload) for k in revisions}
        if target == "control":
            for r in self.state[field]:
                if r["resource_id"] in payload["resource_ids"]:
                    r["program_version"] = after["control:" + r["resource_id"]]
        else:
            self.state[field] = payload["allocations" if target == "schedule" else "executions"]
        self.state["revisions"].update(after)
        reply = dict(target=target, receipt_id=key, compensation_token=sha256_hex(key), replayed=False,
                     before_revisions=revisions, after_revisions=after)
        self.actions.append((action, target))
        self.journal[key] = (prior, reply)
        if self.lose_first_ack == target:
            self.lose_first_ack = None
            return 502, {"error": {"code": "UPSTREAM_UNAVAILABLE"}}
        return 200, reply


@contextmanager
def serve_planning_peer(model, secret):
    peer = PlanningPeer(model, secret)
    class Handler(BaseHTTPRequestHandler):
        def handle_read(self):
            try:
                size = int(self.headers.get("Content-Length", 0))
                with peer.lock:
                    status, reply = peer.call(self.path, json.loads(self.rfile.read(size)) if size else None,
                                              self.headers)
            except Exception as exc:
                status, reply = 422, {"error": {"code": "SCHEMA_INVALID", "message": str(exc)}}
            wire = json.dumps(reply).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(wire)))
            self.end_headers()
            self.wfile.write(wire)
        do_GET = do_POST = handle_read
        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        peer.url = "http://127.0.0.1:" + str(server.server_port)
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield peer
        finally:
            server.shutdown()
            thread.join()
