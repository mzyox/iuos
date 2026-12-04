"""OpenPLC v4 program packaging, upload, and server-side snapshot read-back."""

from base64 import b64decode, b64encode
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

from iuos.domain import sha256_hex

from .http_client import AdapterError, ReadBackMismatchError


class OpenPlcProgramClient:
    def __init__(self, http, username, password, compiler):
        self.http = http
        self._login = {"username": username, "password": password}
        if compiler is not None and (
            not isinstance(compiler, (list, tuple)) or not compiler
            or any(not isinstance(arg, str) or not arg for arg in compiler)
        ):
            raise AdapterError("OpenPLC compiler_command must be a nonempty array of arguments")
        self._compiler = compiler

    def authenticate(self):
        token = self.http.request("POST", "/api/login", body=self._login).get("access_token")
        if not token:
            raise AdapterError("OpenPLC login returned no token")
        return {"Authorization": f"Bearer {token}"}

    def _authed(self, headers, method, path, *, body=None, extra_headers=None, timeout=10.0):
        merged = {**headers, **(extra_headers or {})}
        try:
            return self.http.request(method, path, body=body, headers=merged, timeout=timeout), headers
        except AdapterError as exc:
            if exc.status not in (401, 422):
                raise
            fresh = self.authenticate()
            return self.http.request(method, path, body=body, headers={**fresh, **(extra_headers or {})}, timeout=timeout), fresh

    def status(self, headers):
        result, _ = self._authed(headers, "GET", "/api/status")
        state = str(result.get("status")).strip().removeprefix("STATUS:")
        if state not in {"EMPTY", "INIT", "RUNNING", "STOPPED", "TRANSITIONING"}:
            raise AdapterError("OpenPLC runtime did not report a healthy status")
        return state

    def snapshot(self, headers):
        result, _ = self._authed(headers, "GET", "/api/project-snapshot")
        try:
            blob = b64decode(result["contentBase64"], validate=True)
            with ZipFile(BytesIO(blob)) as archive:
                return archive.read("program.st").decode("utf-8"), archive.read("program.zip")
        except (ValueError, KeyError, BadZipFile) as exc:
            raise AdapterError("OpenPLC is missing an IUOS source and upload snapshot") from exc

    def read_version(self, headers):
        result, _ = self._authed(headers, "GET", "/api/project-snapshot")
        try:
            blob = b64decode(result["contentBase64"], validate=True)
            with ZipFile(BytesIO(blob)) as archive:
                source = archive.read("program.st").decode("utf-8")
                package = archive.read("program.zip") if "program.zip" in archive.namelist() else blob
                return program_version(source, package)
        except (ValueError, KeyError, BadZipFile) as exc:
            raise AdapterError("OpenPLC is missing an IUOS source and upload snapshot") from exc

    def compile(self, source, prior_package):
        if self._compiler is None:
            raise AdapterError("OpenPLC requires a configured Runtime v4 compiler command")
        try:
            with TemporaryDirectory(prefix="iuos-plc-") as directory:
                source_path = Path(directory, "program.st")
                prior_path = Path(directory, "prior.zip")
                output_path = Path(directory, "program.zip")
                source_path.write_bytes(source.encode("utf-8"))
                prior_path.write_bytes(prior_package)
                subprocess.run([*self._compiler, str(source_path), str(prior_path), str(output_path)],
                               check=True, capture_output=True, timeout=300)
                package = output_path.read_bytes()
        except (OSError, subprocess.SubprocessError) as exc:
            raise AdapterError("OpenPLC program packaging failed") from exc
        if not package.startswith(b"PK\x03\x04"):
            raise AdapterError("OpenPLC compiler did not produce a populated ZIP")
        return package

    def upload(self, headers, source, package, run_after):
        content_type, body = upload_body(source, package)
        result, headers = self._authed(headers, "POST", "/api/upload-file", body=body,
                                       extra_headers={"Content-Type": content_type}, timeout=45.0)
        if result.get("UploadFileFail") or result.get("error"):
            raise AdapterError("OpenPLC refused the program upload")
        deadline = monotonic() + 300
        while monotonic() < deadline:
            report, headers = self._authed(headers, "GET", "/api/compilation-status")
            if report["status"] == "SUCCESS":
                break
            if report["status"] == "FAILED":
                raise AdapterError("OpenPLC program compilation failed")
            sleep(1)
        else:
            raise AdapterError("OpenPLC program compilation timed out")

        if self._uploaded_version(headers) != program_version(source, package):
            raise ReadBackMismatchError("OpenPLC program version or Structured Text hash differs")
        if run_after:
            self._resume(headers)
        elif self.status(headers) not in {"INIT", "STOPPED"}:
            raise ReadBackMismatchError("OpenPLC did not report a loaded program")

    def _uploaded_version(self, headers):
        for attempt in range(5):
            try:
                return program_version(*self.snapshot(headers))
            except AdapterError as exc:
                # OpenPLC publishes the saved snapshot just after reporting SUCCESS.
                if exc.status != 404 or attempt == 4:
                    raise ReadBackMismatchError("OpenPLC did not publish the uploaded program snapshot") from exc
                sleep(0.2)

    def _resume(self, headers):
        result, headers = self._authed(headers, "GET", "/api/start-plc", timeout=35.0)
        if result.get("error") or str(result.get("status")).startswith("START:ERROR"):
            raise ReadBackMismatchError("OpenPLC refused to resume execution")
        deadline = monotonic() + 30
        while monotonic() < deadline:
            if self.status(headers) == "RUNNING":
                return
            sleep(0.2)
        raise ReadBackMismatchError("OpenPLC did not resume execution")


def program_version(source, package):
    return sha256_hex((sha256(source.encode("utf-8")).hexdigest(), sha256(package).hexdigest()))


def _package_files(package):
    with ZipFile(BytesIO(package)) as archive:
        members = [entry for entry in archive.infolist() if not entry.is_dir()]
        if len({entry.filename for entry in members}) != len(members):
            raise ValueError("Duplicate PLC package member")
        return {entry.filename: sha256(archive.read(entry)).digest() for entry in members}


def verify_unmapped_package(client, source, package):
    """Compare unpacked files to a trusted rebuild using only the Modbus image layout."""
    name = "conf/modbus_slave.json"
    try:
        with ZipFile(BytesIO(package)) as archive:
            settings = archive.read(name)
        config = json.loads(settings)
        network = config["network_configuration"]
        layout = config["buffer_mapping"]
        fields = {"coils": {"qx_bits", "mx_bits"}, "discrete_inputs": {"ix_bits"},
                  "holding_registers": {"qw_count", "mw_count", "md_count", "ml_count"},
                  "input_registers": {"iw_count"}}
        if (set(config) != {"network_configuration", "buffer_mapping"} or set(network) != {"host", "port"}
                or not isinstance(network["host"], str) or type(network["port"]) is not int
                or set(layout) != fields.keys() or any(
                    set(layout[key]) != keys or any(type(count) is not int or count < 0 for count in layout[key].values())
                    for key, keys in fields.items())):
            raise ValueError("Unrecognized Modbus configuration")
        prior = BytesIO()
        with ZipFile(prior, "w") as clean:
            clean.writestr(name, settings)
        rebuilt = client.compile(source, prior.getvalue())
        if _package_files(rebuilt) != _package_files(package):
            raise ValueError("Installed project differs from the compiler output")
    except (BadZipFile, KeyError, TypeError, ValueError) as exc:
        raise AdapterError("Partial dispatch cannot preserve the installed OpenPLC hardware or project configuration") from exc


def upload_body(source, package):
    snapshot = BytesIO()
    with ZipFile(snapshot, "w", ZIP_DEFLATED) as archive:
        archive.writestr("program.st", source.encode("utf-8"))
        archive.writestr("program.zip", package)
    metadata = json.dumps({"projectName": "IUOS", "formatVersion": 1}).encode()
    boundary = uuid4().hex
    chunks = []
    for name, filename, body in (("file", "program.zip", package),
                                 ("snapshot", "project.zip", snapshot.getvalue()),
                                 ("snapshot_metadata", None, metadata)):
        disposition = f'Content-Disposition: form-data; name="{name}"'
        if filename:
            disposition += f'; filename="{filename}"\r\nContent-Type: application/zip'
        chunks.extend((f"--{boundary}\r\n{disposition}\r\n\r\n".encode(), body, b"\r\n"))
    chunks.append(f"--{boundary}--\r\n".encode())
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


def compensation_payload(resource, source, package, was_running):
    return {"resource_id": resource, "structured_text": source, "program_zip": b64encode(package).decode("ascii"),
            "was_running": was_running}
