"""Loopback B-plane for a disposable workstation with site-local ERP ledgers.

Only the trusted Saga port can issue a one-use transport permit. No CLI, config
or production endpoint enables this validation session. Evidence never crosses
a session boundary. The authoritative record remains the site's own ledger.
"""
from contextlib import contextmanager
from copy import deepcopy
from http.server import ThreadingHTTPServer
from secrets import token_hex
from threading import RLock, Thread

from iuos.adapters.southbound_client import PlaneB, validate_wire
from iuos.adapters import AdapterError
from iuos.domain import sha256_hex
from iuos.domain.execution_capability import ExecutionWitness
from southbound_kit.mock_receiver.wire import decode

from .ledger import Conflict
from .server import Handler
from .service import DOMAINS

_DOMAINS = {"inventory_reservation": "inventory", "assembly_binding": "execution"}
_HEADER = "X-IUOS-Local-Saga-Permit"


def _receipt(event, replayed=False):
    fields = {k: event[k] for k in ("plant_namespace", "target", "before_revisions", "after_revisions")}
    return validate_wire("1.1", "receipt", dict(fields, receipt_id=event["idempotency_key"],
                         compensation_token=sha256_hex(event), replayed=replayed))


class _Port:
    def __init__(self, link, target, native):
        self.link, self.target, self.native = link, target, native
        self._verified, self._issued = {}, {}
        self.witness = None

    def snapshot(self):
        return self.native.snapshot()

    def ready(self):
        try:
            cut = self.snapshot()
            return (cut["plant_namespace"] == self.link.plant and isinstance(cut["revisions"], dict)
                    and bool(cut["revisions"]))
        except (AdapterError, OSError, RuntimeError, KeyError, ValueError, TypeError):
            return False

    def lookup(self, key):
        row = self.native.lookup(key)
        if row is not None and (row["plant_namespace"], row["target"], row["idempotency_key"]) != (
                self.link.plant, self.target, key):
            raise ValueError("Foreign prerequisite event")
        return row

    def readback(self, event):
        key = event["idempotency_key"]
        if self.lookup(key) != event:
            raise ValueError("Receipt not found in authoritative ledger")
        state = self.native.readback(deepcopy(event))
        if not all(state["revisions"].get(k) == v for k, v in event["after_revisions"].items()):
            raise ValueError("Independent revision mismatch")
        if self._issued.get(key) != sha256_hex(event):
            return state
        if event["action"] == "commit":
            self._verified[key] = (deepcopy(event), sha256_hex(state))
        elif event["action"] == "compensate" and event["reverses"] in self._verified:
            original, read_id = self._verified[event["reverses"]]
            if (key == event["reverses"] or original["value"] != event["value"]
                    or original["after_revisions"] != event["before_revisions"]):
                raise ValueError("Incoherent recovery evidence")
            created = self.target == "assembly_binding" or original.get("created") is True
            if not self.witness and created:
                self.witness = ExecutionWitness("1.1", self.link.plant, self.target, self.link.source,
                                                sha256_hex(original), read_id, sha256_hex([event, state]))
        return state

    def commit(self, body):
        if body["target"] != self.target or body["plant_namespace"] != self.link.plant:
            raise PermissionError("Wrong approved scope")
        response = self.link.send("commits", body)
        result = self.lookup(body["idempotency_key"])
        if not result or response != _receipt(result, response["replayed"]):
            raise ValueError("Wire receipt differs from native commit")
        return result

    def compensate(self, original, key):
        event = self.lookup(original)
        if not event or event["action"] != "commit":
            raise ValueError("No original commit")
        body = dict(idempotency_key=key, target=self.target, plant_namespace=self.link.plant, receipt=_receipt(event))
        reply = self.link.send("compensations", body)
        validate_wire("1.1", "compensated", reply)
        result = self.lookup(key)
        if (not result or result["reverses"] != original or reply["receipt_id"] != original
                or reply["plant_namespace"] != self.link.plant or reply["target"] != self.target):
            raise ValueError("Missing native compensation")
        return result


class _Session:
    def __init__(self, plant, source, capture, ports):
        if not plant or not source or not ports or set(ports) - _DOMAINS.keys():
            raise ValueError("Invalid validation scope")
        self.plant, self.source, self.capture = plant, source, capture
        self.session_id = token_hex(16)
        self.lock = RLock()
        self._pending, self._requests = {}, {}
        self.ports = {name: _Port(self, name, port) for name, port in ports.items()}
        cut = self.snapshot()
        self.model = cut["plant"]["planning_model"]
        self._approved_cut = cut["snapshot_id"]

    def snapshot(self):
        cut = validate_wire("1.1", "snapshot", self.capture())
        model = cut["plant"]["planning_model"]
        if (cut["plant_namespace"] != self.plant or cut["plant"]["plant_namespace"] != self.plant
                or cut.get("source_id", self.plant) != self.source or cut["consistency"] != "revision_checked"
                or cut.get("pending_transactions") or model != getattr(self, "model", model)):
            raise ValueError("Unstable or foreign validation cut")
        return cut

    def health(self):
        readiness = {t: port.ready() for t, port in self.ports.items()}
        live = {_DOMAINS[t] for t in self.ports if readiness[t]}
        domains = {k: dict(ready=k in live, available=k in live, detail="validation scope") for k in DOMAINS.values()}
        matrix = {k: dict(read=v in live, write=False, compensate=False, version_conflict=False)
                  for k, v in DOMAINS.items()}
        rows = [dict(target=t, read=True, write=True, compensate=True, readback=True, ready=ready)
                for t, ready in readiness.items()]
        return validate_wire("1.1", "health", dict(plant_namespace=self.plant, source_id=self.source,
                             protocol_version="1.1", schema_version="1.1", planning_models=[self.model],
                             environment_mode="validation", domains=domains, declared_capabilities=matrix,
                             target_capabilities=rows))

    def capabilities(self):
        return self.peer.execution_capabilities([p.witness for p in self.ports.values() if p.witness])

    def start_accepted_cut(self):
        if not self.capabilities().can_execute(self.ports):
            raise PermissionError("Missing local recovery evidence")
        self._approved_cut = self.snapshot()["snapshot_id"]

    def send(self, route, body):
        permit = token_hex(32)
        with self.lock:
            self._pending[permit] = (route, sha256_hex(body))
        try:
            return self.peer._http(route, body, {_HEADER: permit})
        finally:
            with self.lock:
                self._pending.pop(permit, None)

    def receive(self, route, headers, data):
        permits = headers.get_all(_HEADER, [])
        if len(permits) != 1 or permits[0] not in self._pending:
            raise PermissionError("Missing live workstation request")
        signed = self._pending.pop(permits[0])
        body = decode(data)
        if signed != (route, sha256_hex(body)) or route not in ("commits", "compensations"):
            raise PermissionError("Wrong action or payload")
        validate_wire("1.1", "commit" if route == "commits" else "compensation", body)
        if body["target"] not in self.ports or body["plant_namespace"] != self.plant:
            raise PermissionError("Outside this validation session")
        port = self.ports[body["target"]]
        key = body["idempotency_key"]
        prior = port.lookup(key)
        if (key in self._requests or prior) and self._requests.get(key) != signed:
            raise Conflict("Unrecognized or changed idempotent request")
        self._requests[key] = signed
        if route == "commits":
            if not prior:
                cut = self.snapshot()
                if body["snapshot_id"] != self._approved_cut or any(
                        cut["revisions"].get(k) != v for k, v in body["expected_revisions"].items()):
                    raise Conflict("Unapproved snapshot or stale target")
                prior = port.native.commit(body)
                port._issued[key] = sha256_hex(prior)
                return _receipt(prior)
            return _receipt(prior, True)
        original = body["receipt"]["receipt_id"]
        event = port.lookup(original)
        if (not event or event["action"] != "commit" or body["receipt"] != _receipt(event)
                or port._issued.get(original) != sha256_hex(event)):
            raise Conflict("Compensation does not match authoritative commit")
        inverse = prior or port.native.compensate(original, key)
        if (inverse["action"] != "compensate" or inverse["reverses"] != original
                or inverse["idempotency_key"] != key or inverse["value"] != event["value"]
                or inverse["before_revisions"] != event["after_revisions"]):
            raise Conflict("Unmatched inverse evidence")
        port.native.readback(inverse)
        if not prior:
            port._issued[key] = sha256_hex(inverse)
        return validate_wire("1.1", "compensated", dict(receipt_id=original, target=port.target,
                             plant_namespace=self.plant, restored=True, replayed=bool(prior)))


class _Handler(Handler):
    def _route(self):
        session = self.server.bridge
        prefix = "/api/adapter/v1.1/"
        if self.command == "GET":
            if self.path == prefix + "health?bypass_cache=true":
                return session.health()
            if self.path == prefix + "snapshot?bypass_cache=true":
                return session.snapshot()
            raise LookupError("Unknown scoped read")
        if not self.path.startswith(prefix) or self.headers.get_content_type() != "application/json":
            raise PermissionError("Only scoped v1.1 writes are supported")
        return session.receive(self.path[len(prefix):], self.headers, self.v11_body)


@contextmanager
def validation_link(plant, source, capture, ports):
    session = _Session(plant, source, capture, ports)
    with ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as server:
        server.bridge = session
        session.peer = PlaneB(dict(adapter_url=f"http://127.0.0.1:{server.server_port}", protocol_version="1.1",
                                   source_id=source, timeout_seconds=120), plant, session.model, 0, 60)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield session
        finally:
            server.shutdown()
            thread.join()
