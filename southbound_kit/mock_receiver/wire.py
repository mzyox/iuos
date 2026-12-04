"""Strict UTF-8 JSON, canonical digests and HTTP transport for the kit."""

import hashlib
import json
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


MAX_BODY = 8 * 1024 * 1024
PLANE_A = "/api/southbound/v1/"
PLANE_B = "/api/adapter/v1/"


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"JSON 对象含有重复字段 {key}")
        result[key] = value
    return result


def _invalid_number(value):
    raise ValueError(f"JSON 数值无效 {value}")


def decode(data):
    result = json.loads(data.decode("utf-8"), object_pairs_hook=_object, parse_constant=_invalid_number)
    encode(result)  # Reject overflow and unpaired UTF-16 surrogates.
    return result


def base_url(value):
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError("服务地址必须是 HTTP(S) URL")
    parts = urlsplit(value)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment or "\\" in value):
        raise ValueError("服务地址应只包含 HTTP(S) 协议、主机、端口与路径")
    if parts.port == 0:
        raise ValueError("服务端口必须大于零")
    return value.rstrip("/")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(url, body=None, *, timeout=90, probe=False):
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if probe:
        headers["X-IUOS-Validation-Probe"] = "1"
    req = Request(url, data=None if body is None else encode(body),
                  headers=headers)
    transport = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        response = transport.open(req, timeout=timeout)
    except HTTPError as exc:
        response = exc
    with response:
        raw = response.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise ValueError("接口响应超出 8 MiB")
        if response.status == 204 and not raw:
            return 204, None
        if response.status >= 400 and not raw.lstrip().startswith((b"{", b"[")):
            return response.status, {"message": response.reason}
        return response.status, decode(raw)


def expect(url, body=None, *, status=200, probe=False):
    actual, reply = request(url, body, probe=probe)
    if actual != status:
        raise ValueError(f"{urlsplit(url).path} 应返回 {status}，实际为 {actual}，{reply}")
    return reply


def operation_instance_id(operation, unit="", visit=1):
    if type(visit) is not int or visit < 1:
        raise ValueError("visit_index must be a positive integer")
    base = operation + ("/" + unit if unit and not operation.endswith("/" + unit) else "")
    return base if visit == 1 else f"{base}#{visit}"
