"""Operator-only staging. Decisions still go through the existing single-use approval route."""
from http import HTTPStatus
import sqlite3

from iuos.ring0 import Ring0Error


def _request(body, secret):
    fields = {"prepare": {"plan_id", "cert_id", "owner", "retain_until_unix"},
              "dispatch": {"approval_id"}, "recover": {"tx_id"}}
    if not isinstance(body, dict) or not isinstance(body.get("action"), str):
        raise ValueError
    action = body.pop("action")
    if action == "recover" and body.get("reconcile_control") is True:
        fields[action].add("reconcile_control")
    if action not in fields or set(body) != fields[action]:
        raise ValueError
    for k, v in body.items():
        if k == "reconcile_control":
            continue  # Only the exact True flag on recover passed the field check.
        if k == "retain_until_unix":
            if type(v) is not int or not 0 < v < 2**53:
                raise ValueError
        elif not isinstance(v, str) or not v.strip() or not v.isprintable() or len(v) > 256 or secret in v:
            raise ValueError
    return action, body


def stage_operator(handler):
    if not handler._require_operator_token():
        return
    runtime = handler.server.runtime
    try:
        action, arguments = _request(handler._read_json(), runtime.approval_secret)
    except (ValueError, RecursionError):
        handler._error(HTTPStatus.BAD_REQUEST, "Invalid workstation request")
        return
    c = runtime.coordinator
    with runtime.operation_lock:
        if handler.server.stopping.is_set():
            handler._error(HTTPStatus.SERVICE_UNAVAILABLE, "The kernel is shutting down")
            return
        try:
            ticket = {"prepare": c.stage_prerequisites, "dispatch": c.stage_linked_dispatch,
                      "recover": c.stage_recovery}[action](**arguments)
        except KeyError:
            handler._error(HTTPStatus.NOT_FOUND, "Unknown approval or source")
        except (ValueError, Ring0Error):
            handler._error(HTTPStatus.CONFLICT, "Cannot stage against current verified evidence")
        except (OSError, sqlite3.Error, RuntimeError):
            handler._error(HTTPStatus.SERVICE_UNAVAILABLE, "Check station and participant status")
        else:
            handler._json(HTTPStatus.OK, ticket)
