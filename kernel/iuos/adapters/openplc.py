"""OpenPLC Runtime v4 control and the Modbus/TCP FC03 read boundary."""

from base64 import b64decode
from collections.abc import Sequence
from secrets import randbits
import socket
import struct
from threading import RLock
from typing import Protocol

from iuos.domain import AdapterHealth, ControlSnapshot, WriteReceipt, utc_now_iso

from ._openplc_program import OpenPlcProgramClient, compensation_payload, program_version, verify_unmapped_package
from ._machine_artifact import check_idle, machine_artifact, mapped_source
from .http_client import AdapterError, HttpClient, OptimisticLockError, UrllibHttpTransport


def build_read_holding_registers_frame(tx_id, unit_id, start_addr, count) -> bytes:
    if not (0 <= tx_id <= 65535 and 0 <= unit_id <= 255 and 0 <= start_addr <= 65535
            and 1 <= count <= 125 and start_addr + count <= 65536):
        raise ValueError("Invalid Modbus FC03 request range")
    return struct.pack(">HHHBBHH", tx_id, 0, 6, unit_id, 3, start_addr, count)


def parse_holding_registers_response(frame, expected_tx_id, expected_count) -> tuple[int, ...]:
    if len(frame) < 9 or not 1 <= expected_count <= 125:
        raise AdapterError("Invalid Modbus FC03 response length")
    tx_id, protocol, length, _, function, byte_count = struct.unpack_from(">HHHBBB", frame)
    if protocol != 0 or tx_id != expected_tx_id or length != len(frame) - 6:
        raise AdapterError("Invalid Modbus response header")
    if function == 0x83 and len(frame) == 9:
        raise AdapterError(f"Modbus FC03 exception {byte_count}")
    if function != 3 or byte_count != expected_count * 2 or len(frame) != 9 + byte_count:
        raise AdapterError("Invalid Modbus FC03 payload")
    return struct.unpack(f">{expected_count}H", frame[9:])


class ModbusTcpTransport(Protocol):
    def exchange(self, host: str, port: int, frame: bytes, timeout: float = 10.0) -> bytes: ...


class SocketModbusTransport:
    def exchange(self, host, port, frame, timeout=10.0):
        try:
            with socket.create_connection((host, port), timeout) as connection:
                connection.sendall(frame)
                header = _receive(connection, 7)
                length = int.from_bytes(header[4:6], "big")
                if not 3 <= length <= 253:
                    raise AdapterError("Invalid Modbus response length")
                return header + _receive(connection, length - 1)
        except OSError as exc:
            raise AdapterError("Modbus TCP exchange failed") from exc


def _receive(connection, size):
    data = bytearray()
    while len(data) < size:
        chunk = connection.recv(size - len(data))
        if not chunk:
            raise AdapterError("Modbus TCP response ended early")
        data.extend(chunk)
    return bytes(data)


class OpenPlcAdapter:
    def __init__(self, base_url, modbus_host="127.0.0.1", modbus_port=1502, *,
                 username="", password="", verify_tls=True, transport=None, modbus=None,
                 resource_id="plc", resource_ids=None, unit_id=1, start_addr=0, register_count=8, compiler=None):
        http = HttpClient(base_url, transport=transport if transport is not None else
                          UrllibHttpTransport(verify_tls))
        self._program = OpenPlcProgramClient(http, username, password, compiler)
        self._modbus = modbus if modbus is not None else SocketModbusTransport()
        self._address = (modbus_host, modbus_port)
        if resource_ids is not None and (
            not isinstance(resource_ids, Sequence) or isinstance(resource_ids, (str, bytes))
        ):
            raise AdapterError("OpenPLC resource_ids must be a sequence of resource names")
        selected = (resource_id,) if resource_ids is None else tuple(resource_ids)
        if not selected or any(not isinstance(name, str) or not name.strip() for name in selected):
            raise AdapterError("OpenPLC requires at least one nonempty resource ID")
        self._resource_ids = tuple(dict.fromkeys(selected))
        self._registers = (unit_id, start_addr, register_count)
        self._verified_partial_version = None
        self._lock = RLock()

    def health(self):
        try:
            self._program.status(self._program.authenticate())
        except AdapterError as exc:
            return AdapterHealth(False, str(exc))
        return AdapterHealth(True)

    def _read_registers(self):
        unit, start, count = self._registers
        tx_id = randbits(16)
        request = build_read_holding_registers_frame(tx_id, unit, start, count)
        response = self._modbus.exchange(*self._address, request)
        values = parse_holding_registers_response(response, tx_id, count)
        if response[6] != unit:
            raise AdapterError("Modbus response unit does not match request")
        return {str(address): value for address, value in enumerate(values, start)}

    def read_control(self, resource_ids=None) -> tuple[ControlSnapshot, ...]:
        wanted = set(resource_ids) if resource_ids is not None else None
        selected = tuple(rid for rid in self._resource_ids if wanted is None or rid in wanted)
        if not selected:
            return ()
        with self._lock:
            headers = self._program.authenticate()
            self._program.status(headers)
            version = self._program.read_version(headers)
            registers = self._read_registers()
            observed_at = utc_now_iso()
        return tuple(ControlSnapshot(rid, version, observed_at, registers, self._resource_ids) for rid in selected)

    def _require_resource(self, resource_id):
        if resource_id not in self._resource_ids:
            raise AdapterError(f"OpenPLC has no controller for {resource_id}")

    def validate_partial_project(self, expected, recognize_source):
        with self._lock:
            headers = self._program.authenticate()
            source, package = self._program.snapshot(headers)
            version = program_version(source, package)
            if version != expected:
                raise OptimisticLockError("OpenPLC project changed before partial dispatch")
            if version == self._verified_partial_version:
                return
            if not recognize_source(source, self._resource_ids):
                raise ValueError("Partial dispatch cannot preserve a custom OpenPLC program or physical I/O bindings")
            try:
                verify_unmapped_package(self._program, source, package)
            except AdapterError as exc:
                raise ValueError(f"Cannot verify existing project for partial dispatch: {exc}") from exc
            self._verified_partial_version = version

    def controller_groups(self, resource_ids) -> tuple[tuple[str, ...], ...]:
        requested = tuple(resource_ids)
        for rid in requested:
            self._require_resource(rid)
        missing = sorted(set(self._resource_ids) - set(requested))
        if missing:
            raise ValueError(f"OpenPLC replaces the entire controller project. Missing equipment: {', '.join(missing)}")
        return (requested,)

    def prepare_write(self, resource_id, _structured_text, expected_version):
        targets = (resource_id,) if isinstance(resource_id, str) else tuple(resource_id)
        self.controller_groups(targets)
        with self._lock:
            headers = self._program.authenticate()
            source, prior = self._program.snapshot(headers)
            before = program_version(source, prior)
            if before != expected_version:
                raise OptimisticLockError(f"OpenPLC program changed for {targets[0]}")
            running = self._program.status(headers) == "RUNNING"
            if mapped_source(_structured_text) and not running:
                raise OptimisticLockError("Idle controller stopped before preparation")
            return WriteReceipt("control", {rid: before for rid in targets}, {},
                                compensation_payload(targets[0], source, prior, running))

    def machine_build(self, source, resources, expected):
        self.controller_groups(resources)
        with self._lock:
            headers = self._program.authenticate()
            previous, prior = self._program.snapshot(headers)
            if program_version(previous, prior) != expected:
                raise OptimisticLockError("Controller changed before certification")
            check_idle(self._program, headers, previous, prior)
            package = self._program.compile(source, prior)
            build = machine_artifact(self._program._compiler, source, package, prior=prior)
            if self._program.snapshot(headers) != (previous, prior) or self._program.status(headers) != "RUNNING":
                raise OptimisticLockError("Controller changed during certification")
            return build

    def apply_program(self, resource_id, structured_text, expected_version, *, approved_build=None):
        targets = (resource_id,) if isinstance(resource_id, str) else tuple(resource_id)
        self.controller_groups(targets)
        resource_id = targets[0]
        with self._lock:
            headers = self._program.authenticate()
            source, prior = self._program.snapshot(headers)
            before = program_version(source, prior)
            if before != expected_version:
                raise OptimisticLockError(f"OpenPLC program changed for {resource_id}")
            if mapped_source(structured_text) and approved_build is None:
                raise AdapterError("Mapped control requires an approved build")
            if approved_build is not None:
                check_idle(self._program, headers, source, prior)
            package = self._program.compile(structured_text, prior)
            if approved_build is not None:
                observed = machine_artifact(self._program._compiler, structured_text, package, prior=prior)
                if observed != approved_build:
                    raise OptimisticLockError("Compiler or package changed after approval")
            headers = self._program.authenticate()
            runtime = self._program.status(headers)
            if runtime not in {"RUNNING", "STOPPED", "INIT"}:
                raise AdapterError(f"OpenPLC is not ready for a program update on {resource_id}")
            running = runtime == "RUNNING"
            after = program_version(structured_text, package)
            receipt = WriteReceipt("control", {rid: before for rid in targets}, {rid: after for rid in targets},
                                   compensation_payload(resource_id, source, prior, running))
            if program_version(*self._program.snapshot(headers)) != before:
                raise OptimisticLockError(f"OpenPLC program changed while compiling for {resource_id}")
            if approved_build is not None and (not running or self._program.status(headers) != "RUNNING"):
                raise OptimisticLockError("Idle controller stopped before mapped upload")
            try:
                self._program.upload(headers, structured_text, package, running)
            except Exception as exc:
                try:
                    self.compensate(receipt)
                except Exception as restore_error:
                    exc.add_note(f"OpenPLC rollback failed: {restore_error}")
                    exc.recovery_required = True
                    exc.recovery_receipt = receipt
                raise
            return receipt

    def recovery_preview(self, receipt):
        prior = receipt.compensation
        resource = prior["resource_id"]
        self._require_resource(resource)
        with self._lock:
            headers = self._program.authenticate()
            live = program_version(*self._program.snapshot(headers))
            runtime = self._program.status(headers)
        restore = program_version(prior["structured_text"], b64decode(prior["program_zip"], validate=True))
        if (set(receipt.before_versions) != set(self._resource_ids) or
                any(version != restore for version in receipt.before_versions.values())):
            raise OptimisticLockError("OpenPLC recovery backup does not cover the current controller")
        if runtime not in {"RUNNING", "STOPPED", "INIT"}:
            raise AdapterError("OpenPLC is not ready for recovery")
        return {"resources": self._resource_ids, "observed": live, "runtime": runtime,
                "restore": restore, "resume": prior["was_running"]}

    def compensate(self, receipt, *, reviewed=None):
        prior = receipt.compensation
        resource = prior["resource_id"]
        self._require_resource(resource)
        source, package = prior["structured_text"], b64decode(prior["program_zip"], validate=True)
        with self._lock:
            headers = self._program.authenticate()
            runtime = self._program.status(headers)
            before = program_version(*self._program.snapshot(headers))
            after = program_version(source, package)
            expected = receipt.after_versions.get(resource)
            if reviewed is not None:
                if (tuple(reviewed["resources"]) != self._resource_ids or reviewed["observed"] != before
                        or reviewed["runtime"] != runtime or reviewed["restore"] != after
                        or reviewed["resume"] != prior["was_running"]):
                    raise OptimisticLockError(f"OpenPLC changed after the recovery review for {resource}")
            elif before != after and before != expected:
                raise OptimisticLockError(f"OpenPLC program changed before compensation for {resource}")
            if before != after or (runtime == "RUNNING") != prior["was_running"]:
                self._program.upload(headers, source, package, prior["was_running"])
        return WriteReceipt("control", {rid: before for rid in self._resource_ids},
                            {rid: after for rid in self._resource_ids})
