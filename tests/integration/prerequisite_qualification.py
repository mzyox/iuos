"""Qualify only the active disposable ERP instance. No reusable production grants."""
from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path

from southbound_bridge.prerequisite_link import validation_link
from tests.integration.prereq_station import Workstation


@contextmanager
def qualified(test, fixture, lost_target):
    from tests.integration.test_native_prereq_station import _probe_recovery

    raw = fixture.ports
    test.assertEqual(os.environ.get("IUOS_RUN_ISOLATED_PREREQ_STATION"), "1")
    # Only the first rollback exercise uses the test rig's validation permissions.
    # The next approval must consume the evidence returned by these same live ports.
    with validation_link("plant", "plant", lambda: fixture.capture()[0], raw) as link:
        test.assertFalse(link.capabilities().can_execute(raw))
        probe = Workstation(fixture.capture, dict(link.ports), model=fixture.model)
        tx, recovery = _probe_recovery(test, probe, lost_target)
        table = link.capabilities()
        test.assertTrue(table.can_execute(raw))
        test.assertFalse(link.peer.execution_capabilities().can_execute(raw))
        test.assertEqual(set(table.targets), set(raw))
        original = fixture.source.ports, fixture.source.capabilities
        try:
            fixture.ports = fixture.source.ports = dict(link.ports)
            fixture.source.capabilities = link.capabilities
            link.start_accepted_cut()
            witnesses = [asdict(table.targets[t].witness) for t in sorted(raw)]
            yield link
            report = dict(environment="disposable-erp", production=False, transaction=tx, session_id=link.session_id,
                          recovery_approval=recovery, lost_ack_target=lost_target, witnesses=witnesses)
            folder = Path(__file__).resolve().parents[2] / ".tmp" / "qualification"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / (tx + ".json")).write_text(json.dumps(report, indent=2), encoding="utf-8")
            print("Qualified isolated v1.1 targets", sorted(raw), tx, flush=True)
        finally:
            fixture.ports = raw
            fixture.source.ports, fixture.source.capabilities = original
