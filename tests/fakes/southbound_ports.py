"""The native bridge above an in-memory frePPLe HTTP transport and test-only ports."""

from contextlib import contextmanager
from dataclasses import replace
from functools import partial
from threading import Thread
from unittest.mock import patch

from iuos.adapters.planning import PortSource
from iuos.app.config import RuntimeConfig
from iuos.engine.graph_sync import sync_semantic_graph
from southbound_bridge.server import create_server
from tests.fakes.frepple import make_frepple
from tests.fakes.industrial import build_fake_bundle
from tests.unit import test_adapters as wire


class BridgeFixture:
    def __init__(self):
        self.rows = {}
        self.port, self.fault = make_frepple(self.rows)
        ports = build_fake_bundle()
        self.port.read_resources = ports.schedule.read_resources
        self.bundle = replace(ports, schedule=self.port)
        self.bind(self.bundle)

    def bind(self, bundle):
        self.bundle = bundle
        read = partial(sync_semantic_graph, "plant.example.bridge", self.bundle,
                       shift_start="08:00", plant_timezone="UTC", shift_started_at="2026-12-03T08:00:00+00:00")
        self.source = PortSource(self.bundle, read)

    def native_outputs(self):
        execution, _, self.card = wire.ErpTests()._mes()
        self.card.update(work_order="ORD-A", operation="cut", workstation="M2")
        self.controller = wire.OpenPlcTests()
        self.controller.setUp()
        self.bind(replace(self.bundle, execution=execution, control=self.controller.plc))

    @contextmanager
    def serve(self, journal, **options):
        settings = {"runtime": {"compose_project": "iuos-auto-validation"},
                    "frepple": {"base_url": "http://127.0.0.1:38085"},
                    "erpnext": {"base_url": "http://127.0.0.1:38080"}}
        config = RuntimeConfig("plant.example.bridge", "127.0.0.1", 0, journal.parent, journal.parent / "unused.dll",
                               78.0, "08:00", settings)
        with patch("southbound_bridge.service.source_for", return_value=self.source):
            server = create_server(config, ledger_path=journal, test_order_id="ORD-A", **options)
        with server:
            thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            try:
                yield server.bridge
            finally:
                server.shutdown()
                thread.join()
