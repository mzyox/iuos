"""Transaction-capable local harness for the site-local MES service."""

import sqlite3
from datetime import datetime
from types import SimpleNamespace


class Row(dict):
    __getattr__ = dict.__getitem__


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.locks = []
        self.connection.executescript("""
        CREATE TABLE `tabIUOS Assembly Register` (name TEXT PRIMARY KEY, creation TEXT, modified TEXT,
           owner TEXT, modified_by TEXT, docstatus INTEGER, idx INTEGER, plant_namespace TEXT,
           object_key TEXT, binding_data TEXT, parent_unit TEXT, parent_visit TEXT);
        CREATE TABLE iuos_binding_event (plant TEXT, event_id TEXT, payload_hash TEXT, receipt TEXT,
           PRIMARY KEY(plant,event_id));
        CREATE TABLE iuos_binding_catalog (plant TEXT PRIMARY KEY, enrolled_by TEXT);
        CREATE TABLE `tabIUOS Dispatch Execution` (name TEXT PRIMARY KEY, plant_namespace TEXT,
           order_id TEXT, unit_id TEXT, operation_id TEXT, operation_instance_id TEXT, route_version TEXT,
           visit_index INTEGER, segment_id TEXT, state TEXT, actual_starts_at TEXT, actual_ends_at TEXT, sales_order TEXT);
        """)

    def sql(self, query, values=(), as_dict=False):
        values = tuple(x.isoformat() if isinstance(x, datetime) else x for x in values)
        if "FOR UPDATE" in query:
            self.locks.append(tuple(values))
        statement = query.replace("%s", "?").replace(" FOR UPDATE", "").replace(" LOCK IN SHARE MODE", "")
        return [Row(row) if as_dict else tuple(row) for row in self.connection.execute(statement, values)]

    def savepoint(self, name):
        self.connection.execute("SAVEPOINT " + name)

    def rollback(self, save_point):
        self.connection.execute("ROLLBACK TO " + save_point)


def site():
    db = Database()
    module = SimpleNamespace(db=db, conf={"iuos_assembly_plants": ["plant"]},
                             session=Row(user="planner"), PermissionError=PermissionError,
                             roles=["Manufacturing Manager"], allowed=True, ValidationError=ValueError)
    module.get_roles = lambda: module.roles
    module.get_meta = lambda kind: SimpleNamespace(has_field=lambda key: key == "segment_id")
    module.has_permission = lambda *args, **kwargs: module.allowed
    module.order = Row(doctype="Sales Order", name="SO-1", modified="t0", docstatus=1, custom_iuos_order_id="O",
                       custom_iuos_plant_namespace="plant", items=[Row(qty=1, custom_iuos_vehicle_id="P")])

    def document(doctype, name=None, **kwargs):
        if isinstance(doctype, dict):
            return Row(doctype)
        if doctype == "Sales Order":
            if name != module.order.name:
                raise ValueError("Missing native order")
            return module.order
        raise AssertionError(doctype)

    module.get_doc = document
    return module


def catalog(policy="soft"):
    occupied = policy != "unbound"
    slot = dict(unit_id="P", operation_id="join", operation_instance_id="visit", visit_index=1,
                route_version="r1", slot_id="left", segment_id="seg-1", order_id="O", sales_order="SO-1",
                compatible_family="door", quantity=1, binding_policy=policy, child_unit_id="old" if occupied else None)
    second = dict(slot, slot_id="right", binding_policy="unbound", child_unit_id=None)
    children = [dict(unit_id=u, family="door" if u != "wrong" else "wheel", status="normal")
                for u in ("old", "new", "other", "wrong")]
    return [slot, second], children


def request(snapshot, key="commit-1", old="old", new="new", slot="left"):
    value = dict(order_id="O", unit_id="P", operation_id="join", operation_instance_id="visit",
                 visit_index=1, route_version="r1", quantity=1, compatible_family="door", slot_id=slot,
                 binding_policy="soft" if old else "unbound", previous_child_unit_id=old, new_child_unit_id=new)
    keys = ["order:O", "assembly:visit/" + slot, "unit:" + new] + (["unit:" + old] if old else [])
    return dict(plant_namespace="plant", snapshot_id="cut", idempotency_key=key, target="assembly_binding",
                expected_revisions={k: snapshot["revisions"][k] for k in keys}, payload=value)
