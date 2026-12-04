"""Native frePPLe 9.19 grid-endpoint writer fallback for manufacturing orders."""

import csv
from http.cookiejar import CookieJar
from io import StringIO
import json
from secrets import token_hex
from socket import gaierror
from threading import RLock
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

from ._values import timestamp
from .http_client import AdapterError

_GRID = "/data/input/manufacturingorder/"
_LOGIN = "/data/login/"
_CSV_FIELDS = ("reference", "operation", "status", "quantity", "source")
_OPTIONAL = ("batch", "demand", "owner", "quantity_completed")


class FreppleGridWriter:
    """Create or update frePPLe ManufacturingOrder rows via the native Django grid."""

    def __init__(self, base_url: str, username: str, password: str, timeout: float = 15.0):
        self._base = base_url.rstrip("/")
        self._username = username
        self._password = password
        self._timeout = timeout
        self._login = None
        self._lock = RLock()

    def _session(self):
        jar = CookieJar()
        handlers = [HTTPCookieProcessor(jar)]
        if urlsplit(self._base).hostname in ("127.0.0.1", "localhost", "::1"):
            handlers.insert(0, ProxyHandler({}))
        opener = build_opener(*handlers)
        try:
            with opener.open(self._base + _LOGIN, timeout=self._timeout) as response:
                response.read()
            csrf = _cookie(jar, "csrftoken")
            form = urlencode({
                "username": self._username, "password": self._password,
                "csrfmiddlewaretoken": csrf, "next": "/",
            }).encode("utf-8")
            login = Request(self._base + _LOGIN, data=form, headers={
                "Referer": self._base + _LOGIN,
                "Content-Type": "application/x-www-form-urlencoded",
            })
            with opener.open(login, timeout=self._timeout) as response:
                response.read()
            if not _cookie(jar, "sessionid", required=False):
                raise AdapterError("frePPLe web login did not establish a session", status=401)
            return opener, _cookie(jar, "csrftoken")
        except HTTPError as exc:
            raise AdapterError(f"POST {_LOGIN}: HTTP {exc.code}", status=exc.code) from None
        except (URLError, OSError) as exc:
            raise AdapterError(f"POST {_LOGIN}: connection failed ({type(exc).__name__})") from exc

    def read_json(self, path, query, timeout):
        """Reuse a Django session for GETs. Every response is fetched from the server."""
        if not path.startswith("/api/") or "://" in path:
            raise ValueError("Expected a native API path")
        url = self._base + path + ("?" + urlencode(query) if query else "")
        for attempt in range(2):
            with self._lock:
                if self._login is None:
                    self._login = self._session()
                session = self._login
            try:
                req = Request(url, headers={"Accept": "application/json", "Cache-Control": "no-cache"})
                with session[0].open(req, timeout=timeout) as response:
                    if response.geturl() != url:
                        raise AdapterError("Unexpected redirect on frePPLe API read", status=401)
                    return json.load(response)
            except HTTPError as exc:
                exc.close()
                if exc.code == 408 and not attempt:
                    # The server timed out receiving a GET. Keep the same session
                    # and share the existing two-attempt limit with auth renewal.
                    continue
                if exc.code not in (401, 403) or attempt:
                    raise AdapterError(f"GET {path}: HTTP {exc.code}", status=exc.code) from None
                with self._lock:
                    if self._login is session:
                        self._login = None

    def _upload_csv(self, opener, csrf: str, row: dict):
        buffer = StringIO()
        writer = csv.writer(buffer, lineterminator="\r\n")
        writer.writerow(_CSV_FIELDS)
        writer.writerow(["" if row.get(key) is None else str(row[key]) for key in _CSV_FIELDS])
        boundary = f"----IUOS{token_hex(12)}"
        head = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="mo.csv"\r\n'
            "Content-Type: text/csv\r\n\r\n"
        ).encode("utf-8")
        body = head + buffer.getvalue().encode("utf-8") + f"\r\n--{boundary}--\r\n".encode("utf-8")
        text = _post(opener, self._base + _GRID, body, {
            "X-CSRFToken": csrf, "Referer": self._base + _GRID,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        }, self._timeout)
        if "0 errors" not in text:
            raise AdapterError("frePPLe CSV upload rejected manufacturing order creation")

    def write(self, row: dict, *, create: bool) -> None:
        with self._lock:
            if create:
                self._submit(self._upload_csv, row)
            self._submit(self._update, row)

    def _submit(self, action, row):
        for attempt in range(2):
            try:
                if self._login is None:
                    self._login = self._session()
                return action(*self._login, row)
            except AdapterError as exc:
                cause = exc.__cause__
                refused = isinstance(getattr(cause, "reason", cause), (ConnectionRefusedError, gaierror))
                login_failed = self._login is None and isinstance(cause, (URLError, OSError))
                if exc.status not in (401, 403) and not isinstance(cause, (URLError, OSError)):
                    raise
                self._login = None
                # A lost response to a delivered write needs WAL reconciliation.
                if attempt or not (exc.status in (401, 403) or refused or login_failed):
                    raise

    def _update(self, opener, csrf, row):
        resources = [[link["resource"], link.get("quantity", 1)] for link in row.get("resources", ())]
        payload = {
            "id": row["reference"], "operation": row["operation"], "status": row["status"],
            "quantity": str(row["quantity"]), "source": row["source"],
            "startdate": _grid_time(row["startdate"]), "enddate": _grid_time(row["enddate"]),
            "resource": repr(resources),
        }
        for key in _OPTIONAL:
            if row.get(key) is not None:
                payload[key] = str(row[key])
        text = _post(opener, self._base + _GRID, json.dumps([payload]).encode("utf-8"), {
            "X-CSRFToken": csrf, "Referer": self._base + _GRID, "Content-Type": "application/json",
        }, self._timeout)
        if text.strip() != "OK":
            raise AdapterError(f"frePPLe grid update failed for {row['reference']}: {text[:160]}")


def _cookie(jar: CookieJar, name: str, *, required: bool = True) -> str:
    for item in jar:
        if item.name == name and item.value:
            return item.value
    if required:
        raise AdapterError(f"frePPLe response missing {name} cookie")
    return ""


def _grid_time(value: str) -> str:
    return timestamp(value).strftime("%Y-%m-%d %H:%M:%S")


def _post(opener, url: str, body: bytes, headers: dict, timeout: float) -> str:
    request = Request(url, data=body, headers=headers, method="POST")
    try:
        with opener.open(request, timeout=timeout) as response:
            if urlsplit(response.geturl()).path.rstrip("/") == _LOGIN.rstrip("/"):
                raise AdapterError("frePPLe grid session expired", status=401)
            return response.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        raise AdapterError(f"POST {_GRID}: HTTP {exc.code}", status=exc.code) from None
    except (URLError, OSError) as exc:
        raise AdapterError(f"POST {_GRID}: connection failed ({type(exc).__name__})") from exc
