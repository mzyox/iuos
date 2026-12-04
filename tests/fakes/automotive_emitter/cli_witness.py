"""Local fixture driver supplied explicitly to the exported receiver's CLI subprocess."""
from contextlib import contextmanager
import json
import os
from urllib.request import Request, urlopen


@contextmanager
def witness(kind, context):
    base = os.environ["IUOS_TEST_FIXTURE_URL"]
    if context["adapter_url"] != base or not base.startswith("http://127.0.0.1:"):
        raise ValueError("fixture URL mismatch")

    def call(action, **extra):
        data = json.dumps(dict(action=action,kind=kind,context=context,**extra)).encode()
        req = Request(base+"/_fixture",data,{"X-Fixture-Key":os.environ["IUOS_TEST_FIXTURE_KEY"]})
        with urlopen(req,timeout=8) as res:
            return json.load(res)
    marker = call("enter")
    if kind == "external_edit":
        marker["approve"] = lambda preview: call("review",preview=preview)["approved"]
    try:
        yield marker
    finally:
        marker.update(call("exit"))
