"""Standard-library HTTP transport shared by the native adapters."""

from base64 import b64encode
from dataclasses import dataclass
import json
import ssl
from typing import Any, Mapping, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener

from iuos.domain import AdapterHealth


class AdapterError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class OptimisticLockError(AdapterError):
    pass


class ReadBackMismatchError(AdapterError):
    pass


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes
    headers: Mapping[str, str]

    def json(self) -> Any:
        try:
            return json.loads(self.body)
        except (ValueError, UnicodeError) as exc:
            raise AdapterError("Invalid JSON in HTTP response") from exc


class HttpTransport(Protocol):
    def request(
        self, method: str, url: str, headers: Mapping[str, str] | None = None,
        json_body: Any = None, timeout: float = 10.0,
    ) -> HttpResponse: ...


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class UrllibHttpTransport:
    def __init__(self, verify_tls: bool = True):
        context = ssl.create_default_context()
        if not verify_tls:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        self._opener = build_opener(HTTPSHandler(context=context), _NoRedirects())
        self._local_opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context), _NoRedirects())

    def request(self, method, url, headers=None, json_body=None, timeout=10.0):
        request_headers = {"Accept": "application/json", **(headers or {})}
        body = None
        if isinstance(json_body, bytes):
            body = json_body
        elif json_body is not None:
            request_headers.setdefault("Content-Type", "application/json")
            body = json.dumps(json_body, allow_nan=False).encode("utf-8")
        request = Request(url, data=body, headers=request_headers, method=method)
        host = urlsplit(url).hostname
        opener = self._local_opener if host in ("127.0.0.1", "localhost", "::1") else self._opener
        try:
            with opener.open(request, timeout=timeout) as response:
                return HttpResponse(response.status, response.read(), dict(response.headers.items()))
        except HTTPError as exc:
            exc.close()
            raise _http_error(method, url, exc.code) from None
        except (URLError, OSError) as exc:
            path = urlsplit(url).path
            raise AdapterError(f"{method} {path}: connection failed ({type(exc).__name__})") from exc


def _http_error(method, url, status):
    return AdapterError(f"{method} {urlsplit(url).path}: HTTP {status}", status=status)


def erpnext_headers(api_key: str, api_secret: str, site_host: str) -> dict[str, str]:
    return {"Authorization": f"token {api_key}:{api_secret}", "Host": site_host}


def basic_auth_headers(username: str, password: str) -> dict[str, str]:
    encoded = b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {encoded}"}


class HttpClient:
    def __init__(self, base_url, headers=None, transport=None):
        self.base_url = base_url.rstrip("/")
        self.headers = dict(headers or {})
        self.transport = transport if transport is not None else UrllibHttpTransport()

    def request(self, method, path, *, query=None, body=None, headers=None, timeout=10.0):
        url = self.base_url + path
        if query:
            url += "?" + urlencode(query)
        response = self.transport.request(method, url, {**self.headers, **(headers or {})}, body, timeout)
        if not 200 <= response.status < 300:
            raise _http_error(method, url, response.status)
        return response.json() if response.body else None

    def health(self, path):
        try:
            self.request("GET", path)
        except AdapterError as exc:
            return AdapterHealth(False, str(exc))
        return AdapterHealth(True)
