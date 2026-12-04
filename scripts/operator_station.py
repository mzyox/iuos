"""Out-of-band operator client. No proxy, redirects, stored credentials or automatic approval."""
from argparse import ArgumentParser, SUPPRESS
from getpass import getpass
from http.client import HTTPConnection
import json
from urllib.parse import quote


class Station:
    def __init__(self, port, secret):
        if not secret or not secret.isascii() or not secret.isprintable():
            raise ValueError("An operator credential is required")
        self._port, self._secret = port, secret

    def _call(self, path, data=None):
        conn = HTTPConnection("127.0.0.1", self._port, timeout=180)
        try:
            conn.request("GET" if data is None else "POST", "/api/v1/" + path,
                         None if data is None else json.dumps(data).encode(),
                         {"Content-Type": "application/json", "X-IUOS-Approval-Token": self._secret})
            response = conn.getresponse()
            if response.status != 200:
                response.read()
                raise RuntimeError(f"HTTP {response.status}. Review current evidence before any new decision")
            return json.load(response)
        finally:
            conn.close()

    def stage(self, action, **fields):
        return self._call("operator/stage", dict(action=action, **fields))

    def alerts(self):
        return self._call("operator/retention")

    def context(self):
        return self._call("operator/context")

    def review(self, approval_id):
        matches = [t for t in self._call("approvals") if t["approval_id"] == approval_id]
        if len(matches) != 1:
            raise ValueError("Unknown approval")
        return matches[0]

    def decide(self, approval_id, approved, actor):
        return self._call("approvals/" + quote(approval_id, safe="") + "/decision",
                          dict(approved=approved, actor=actor))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True, type=int)
    sub = parser.add_subparsers(required=True, dest="action")
    prepare = sub.add_parser("prepare")
    for name in ("plan_id", "cert_id", "owner"):
        prepare.add_argument(name)
    prepare.add_argument("retain_until_unix", type=int)
    sub.add_parser("dispatch").add_argument("approval_id")
    recovery = sub.add_parser("recover")
    recovery.add_argument("tx_id")
    recovery.add_argument("--reconcile-control", action="store_true", default=SUPPRESS,
                          help="Review the observed PLC project and the proposed restore image before approval")
    sub.add_parser("alerts")
    decision = sub.add_parser("decide")
    decision.add_argument("approval_id")
    decision.add_argument("actor")
    fields = vars(parser.parse_args())
    station = Station(fields.pop("port"), getpass("Operator token > "))
    action = fields.pop("action")
    if action == "alerts":
        result = station.alerts()
    elif action != "decide":
        result = station.stage(action, **fields)
    else:
        ticket = station.review(fields["approval_id"])
        print(json.dumps(dict(station=station.context(), ticket=ticket), indent=2))
        if ticket["status"] != "pending":
            raise SystemExit("No pending decision")
        choice = input("Type APPROVE or REJECT followed by a space and the full change_digest > ")
        responses = {name + " " + ticket["change_digest"]: value for name, value in
                     (("APPROVE", True), ("REJECT", False))}
        if choice not in responses:
            raise SystemExit("No decision sent")
        result = station.decide(approved=responses[choice], **fields)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
