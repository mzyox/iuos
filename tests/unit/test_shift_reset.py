"""The reset removes dispatch-owned rows for precisely one validation plant."""

from unittest import TestCase
from unittest.mock import Mock
from urllib.parse import unquote

from iuos.domain import sha256_hex


class ShiftResetTests(TestCase):
    def test_scoped_idempotent_cleanup_even_when_server_ignores_filter(self):
        from deploy.bootstrap.reset_shift import reset_dispatches

        erp, aps = Mock(), Mock()
        def execution(plant):
            key = sha256_hex((plant, "exe"))
            return dict(name=key, dispatch_key=key, execution_id="exe", plant_namespace=plant)

        def allocation(plant, order="O"):
            key = f"{plant}:allocation-{sha256_hex((order, 'op'))}"
            return dict(reference=key, source=f"{plant}:{order}", operation=f"{plant}:op:op", demand=f"{plant}:{order}")

        mes = {row["name"]: row for row in map(execution, ("p", "p:annex"))}
        plans = {row["reference"]: row for row in (allocation("p"), allocation("p:annex"),
                                                   {**allocation("p"), "reference": "other-booking"})}
        erp.list.side_effect = lambda *_: list(mes.values())
        def reset(method, path, *, body):
            self.assertEqual((method, path), ("POST", "/api/method/iuos_mes.api.reset_validation_dispatch"))
            scoped = [key for key, row in mes.items() if row["plant_namespace"] == body["plant_namespace"]]
            for key in scoped:
                del mes[key]
        erp.request.side_effect = reset
        aps.rows.side_effect = lambda *_: list(plans.values())
        aps.request.side_effect = lambda _, path: plans.pop(unquote(path.split("/")[-2]))
        self.assertEqual(reset_dispatches(erp, aps, "p"), (1, 1))
        self.assertEqual(set(plans), {allocation("p:annex")["reference"], "other-booking"})
        self.assertEqual(set(mes), {execution("p:annex")["name"]})
        self.assertEqual(reset_dispatches(erp, aps, "p"), (0, 0))
