"""Disposable ERPNext tenant cloned from the local validation database for reported-actual tests."""

from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
from secrets import token_urlsafe
import subprocess
from textwrap import indent
from time import monotonic, sleep
from urllib.error import URLError
from urllib.request import Request, urlopen
from uuid import uuid4


SOURCE = "iuos-auto-validation-"
BENCH = "/home/frappe/frappe-bench"
ROOT = Path(__file__).resolve().parents[2]
IMPORT_CLIENT = ("sh", "-c", 'export MYSQL_PWD="$MARIADB_ROOT_PASSWORD"; exec mariadb "$@" "$MARIADB_DATABASE"', "mariadb")


def _docker(*args, data=None):
    proc = subprocess.run(["docker", *args], input=data, capture_output=True, check=False)
    if proc.returncode:
        raise RuntimeError(f"Docker {args[0]} failed: " + proc.stderr.decode(errors="replace")[-1500:])
    return proc.stdout


def _config():
    server = SOURCE + "erpnext-backend-1"
    info = json.loads(_docker("inspect", server))[0]
    if info["Config"]["Labels"]["com.docker.compose.project"] != "iuos-auto-validation":
        raise ValueError("Expected the isolated native validation ERPNext backend")
    site = json.loads(_docker("exec", server, "cat", "sites/frontend/site_config.json"))
    if not site.get("db_name") or not site.get("encryption_key"):
        raise ValueError("Validation tenant lacks a database identity or encryption key")
    return site, info["Config"]["Image"]


def _startup_reason(container):
    # Never publish raw initialization logs or the site environment.
    proc = subprocess.run(["docker", "logs", "--tail", "100", container], capture_output=True, timeout=10)
    log = (proc.stdout + proc.stderr).lower()
    for reason in ("certificate is not yet valid", "no space left on device", "permission denied",
                   "out of memory", "unknown option", "certificate has expired", "access denied"):
        if reason.encode() in log:
            return reason
    return "database initialization"


def _empty_database(run, secret):
    # Both attempts have unique names and fresh volumes owned by the same ExitStack.
    # A stopped container has no active network endpoint. No dump has been started.
    for attempt in range(2):
        db = run(f"-db{attempt}", "--network-alias", "erpnext-db", "-e", "MARIADB_ROOT_PASSWORD=" + secret,
                 "-e", "MARIADB_DATABASE=rework", "-e", "MARIADB_USER=rework", "-e", "MARIADB_PASSWORD=" + secret,
                 "mariadb:11.8", "--character-set-server=utf8mb4", "--collation-server=utf8mb4_unicode_ci",
                 "--skip-character-set-client-handshake", "--innodb-snapshot-isolation=OFF")
        deadline = monotonic() + 50
        while True:
            try:
                _docker("exec", db, "healthcheck.sh", "--connect", "--innodb_initialized")
                return db
            except RuntimeError:
                state = json.loads(_docker("inspect", "--format", "{{json .State}}", db))
                if state["Status"] == "exited":
                    reason = _startup_reason(db)
                    detail = f"Empty validation database exited ({state['ExitCode']}, OOM={state['OOMKilled']}): {reason}"
                    if (attempt or state["OOMKilled"] or state["ExitCode"] != 1
                            or reason not in ("certificate is not yet valid", "database initialization")):
                        raise RuntimeError(detail) from None
                    print(detail, "Recreating once before import", flush=True)
                    sleep(1)
                    break
                if state["Status"] not in ("created", "running") or monotonic() >= deadline:
                    raise
                sleep(0.5)


def _wait_for_import_client(target):
    # Container health can precede the new certificate's validity window.
    # Retry only this read, before either end of the dump pipeline starts.
    deadline = monotonic() + 90
    while True:
        try:
            _docker("exec", target, *IMPORT_CLIENT, "--connect-timeout=3", "--execute=SELECT 1")
            return
        except RuntimeError as exc:
            if "TLS/SSL error: certificate is not yet valid" not in str(exc) or monotonic() >= deadline:
                raise
            sleep(0.5)


def _clone_database(target, source_database):
    _wait_for_import_client(target)
    donor = ["docker", "exec", SOURCE + "erpnext-db-1", "sh", "-c",
             'export MYSQL_PWD="$MARIADB_ROOT_PASSWORD"; exec mariadb-dump --single-transaction '
             '--skip-lock-tables --no-tablespaces "$1"', "dump", source_database]
    importer = ["docker", "exec", "-i", target, *IMPORT_CLIENT]
    with subprocess.Popen(donor, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as dump:
        with subprocess.Popen(importer, stdin=dump.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as restore:
            dump.stdout.close()
            _, error = restore.communicate(timeout=180)
        if dump.wait(timeout=30) or restore.returncode:
            raise RuntimeError("Validation database clone failed: " + error.decode(errors="replace")[-800:])


def _wait_ready(check, seconds=50):
    deadline = monotonic() + seconds
    while True:
        try:
            check()
            return
        except (RuntimeError, URLError, ConnectionError, TimeoutError):
            if monotonic() >= deadline:
                raise
            sleep(0.5)


@contextmanager
def isolated_erp(*, with_backend=False):
    site, image = _config()
    name = "iuos-k15-" + uuid4().hex[:12]
    secret = token_urlsafe(30)
    with ExitStack() as owned:
        _docker("network", "create", name)
        owned.callback(_docker, "network", "rm", name)

        def run(suffix, *args):
            cid = _docker("run", "-d", "--name", name + suffix, "--network", name, *args).decode().strip()
            owned.callback(_docker, "rm", "-f", "-v", cid)
            return cid

        db = _empty_database(run, secret)
        run("-redis", "--network-alias", "cache", "redis:6.2-alpine")
        _clone_database(db, site["db_name"])
        mount = str(ROOT / "deploy/frappe_app") + ":" + BENCH + "/apps/iuos_mes:ro"
        backend = run("-erp", "-p", "127.0.0.1::8000", "-v", mount, "-e", "PYTHONPATH=" + BENCH + "/apps/iuos_mes", image)
        common = dict(db_host="erpnext-db", db_port=3306, default_site="frontend",
                      redis_cache="redis://cache:6379", redis_queue="redis://cache:6379", redis_socketio="redis://cache:6379")
        site = dict(db_type="mariadb", db_name="rework", db_password=secret, encryption_key=site["encryption_key"])
        setup = """import json,sys
from pathlib import Path
p=Path('sites/frontend')
p.mkdir(exist_ok=True)
for sub in ('private/files','public/files','locks','logs'):
    (p/sub).mkdir(parents=True,exist_ok=True)
common,site=json.load(sys.stdin)
Path('sites/common_site_config.json').write_text(json.dumps(common))
(p/'site_config.json').write_text(json.dumps(site))
Path('sites/apps.txt').write_text('frappe\\nerpnext\\niuos_mes\\n')
"""
        _docker("exec", "-i", backend, "python", "-c", setup, data=json.dumps((common, site)).encode())
        port = _docker("port", backend, "8000/tcp").decode().strip().split(":")[-1]
        url = "http://127.0.0.1:" + port

        def ready():
            req = Request(url + "/api/method/ping", headers={"Host": "frontend"})
            with urlopen(req, timeout=3) as response:
                if json.load(response).get("message") != "pong":
                    raise RuntimeError("Cloned ERP site did not answer ping")

        _wait_ready(ready)
        yield (url, backend) if with_backend else url


def isolated_call(backend, code, *, data=None):
    """Run one test-only Python transaction exclusively inside the disposable ERP clone."""
    import re

    info = json.loads(_docker("inspect", backend))[0]
    if (info["Id"] != backend or not re.fullmatch(r"/iuos-k15-[a-f0-9]{12}-erp", info["Name"])
            or set(info["NetworkSettings"]["Networks"]) != {info["Name"][1:-4]}):
        raise ValueError("Disposable ERP backend identity is required")
    setup = """
import frappe, json, sys
from pathlib import Path
frappe.init(site="frontend", sites_path=str(Path.cwd()))
if (frappe.local.site != "frontend" or frappe.conf.db_name != "rework"
        or frappe.conf.db_host != "erpnext-db" or frappe.conf.db_type != "mariadb"):
    raise ValueError("Expected an isolated frontend clone")
frappe.connect()
try:
    if frappe.db.sql("SELECT DATABASE()")[0][0] != "rework":
        raise ValueError("Expected disposable database")
    data = json.load(sys.stdin)
""" + indent(code, "    ") + """
    frappe.db.commit()
finally:
    frappe.destroy()
"""
    return _docker("exec", "-i", "-w", BENCH + "/sites", backend, BENCH + "/env/bin/python", "-c", setup,
                   data=json.dumps(data).encode())
