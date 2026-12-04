"""Local failure witnesses scoped to the nominated native validation order. No HTTP test backdoor."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from iuos.adapters._frepple_records import _writable
from southbound_bridge import approved
from southbound_bridge.service import NativeBridge


class NativeWitness:
    def __init__(self, server, test_order, aps):
        self.server, self.order, self.aps = server, test_order, aps

    def __call__(self, kind, context):
        bridge = self.server.bridge
        if (bridge.environment_mode != "validation" or bridge.test_order_id != self.order
                or bridge.callback_url != context["adapter_url"]):
            raise ValueError("Witness scope differs from the dedicated local validation fixture")
        return getattr(self, kind)(bridge, context)

    @contextmanager
    def restart(self, service, _context):
        with service.lock:
            service.ledger.close()
            restarted = NativeBridge(service.config, service.ledger.path, self.order, environment_mode="validation")
            restarted.callback_url = service.callback_url
            self.server.bridge = restarted
        yield {"observed":self.server.bridge is not service}

    @contextmanager
    def snapshot_drift(self, service, ctx):
        original = service._read
        marker = {"observed":False}
        port = service.source.adapters.schedule
        receipts = []
        def interleave(*args):
            view = original(*args)
            if not receipts:
                row = dict(ctx["before"]["conformance"]["schedule"], allocation_id="T1-"+uuid4().hex)
                if row["order_id"] != self.order or port.read_allocations([self.order]):
                    raise ValueError("Drift test requires its own empty order")
                allocation = approved._record(view, "schedule", row)
                receipts.append(port.write_allocations((allocation,),port.read_versions([self.order])))
                marker["observed"] = bool(port.read_allocations([self.order]))
            return view
        try:
            with patch.object(service,"_read",side_effect=interleave):
                yield marker
        finally:
            for receipt in receipts:
                port.compensate(receipt)

    @contextmanager
    def readback_mismatch(self, _service, context):
        original = approved._read_back
        marker = {"observed":False}
        def wrong_read(port,target,ids,args,saved):
            if target != context["target"]:
                return original(port,target,ids,args,saved)
            method = {"schedule":"read_allocations","execution":"read_executions","control":"read_control"}[target]
            read = getattr(port,method)
            def changed(*values):
                seen = read(*values)
                if not seen:
                    raise ValueError("Fault witness expected an independently observable committed record")
                marker["observed"] = True
                return ()
            with patch.object(port,method,side_effect=changed):
                return original(port,target,ids,args,saved)
        with patch.object(approved,"_read_back",side_effect=wrong_read):
            yield marker

    @contextmanager
    def external_edit(self, service, ctx):
        if ctx["target"] != "schedule":
            raise ValueError("External modification is restricted to the fixture allocation")
        port = service.source.adapters.schedule
        expected = ctx["body"]["payload"]["allocations"][0]
        row, = port.read_allocations([self.order])
        if row.order_id != self.order or row.allocation_id != expected["allocation_id"]:
            raise ValueError("Unexpected allocation owner")
        def later(s):
            return (datetime.fromisoformat(s)+timedelta(minutes=1)).isoformat()
        newer = replace(row,starts_at=later(row.starts_at),ends_at=later(row.ends_at),
                        start_min=row.start_min+1,end_min=row.end_min+1)
        port.write_allocations((newer,),port.read_versions([self.order]))
        key = service.config.plant_namespace+":"+row.allocation_id
        record, = self.aps.rows("manufacturingorder",{"reference":key})
        if record["reference"] != key or record["source"] != service.config.plant_namespace+":"+self.order:
            raise ValueError("External edit read-back failed")
        expected_preview = {key:dict(current=_writable(record), revision=record["lastmodified"],restore=None)}
        yield {"observed":True, "approve":lambda candidate:candidate==expected_preview}

