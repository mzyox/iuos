"""Repeatable mixed-model assembly line with an explicit integer-second clock."""

from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
from random import Random

from .flow import tick


EXAMPLES = Path(__file__).resolve().parents[3] / "southbound_kit/examples"
CASES = ("normal_shift", "rush_order", "machine_outage", "material_delay", "buffer_full",
         "marriage_shortage", "network_drop_and_retransmit")
ROUTES = {"telemetry": "ingest/telemetry", "station_event": "ingest/station-events",
          "domain_event": "ingest/domain-events"}


def example(name):
    return json.loads((EXAMPLES / (name + ".json")).read_text(encoding="utf-8"))


def fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class AutomotiveEmitter:
    def __init__(self, seed=0, scenario="normal_shift", units=2, *, legacy=False):
        if scenario not in CASES or type(units) != int or units < 2:
            raise ValueError("unknown scenario or fewer than two primary units")
        self.seed, self.scenario, self.rng = seed, scenario, Random(seed)
        self.state, self.push = example("automotive"), example("push")
        self.origin = datetime.fromisoformat(self.state["plant"]["shift_start"])
        self.seconds, self.history = 0, []
        if not legacy:
            ns = f"simulation.automotive.{scenario}.{seed}"
            self.state["plant_namespace"] = self.state["plant"]["plant_namespace"] = ns
            for packet in self.push.values():
                packet["plant_namespace"] = ns
            self._line(units)
            self._disturb()
            self.push["register"]["declared_capabilities"]["mes_execution"] = dict.fromkeys(
                ("read", "write", "version_conflict", "compensate"), True)
            self.state["conformance"]["execution"] = dict(execution_id="TEST-MES", order_id="ORDER-A",
                operation_id="weld", state="scheduled", completed_quantity=0, resource_id="W2", unit_id="VIN-02")
        self.index = {u["unit_id"]:u for u in self.state["units"]}
        self.in_progress, self.next_step = {}, dict.fromkeys(self.index,0)
        for b in self.state["buffers"]:
            b["opening_occupants"] = list(b["occupants"])
        self.state["event_watermarks"] = {}
        for name in ROUTES:
            self.record(name, self.push[name])
        self.advance(1)
        self.advance(1)

    def _line(self, count):
        s = self.state
        s["orders"][0]["quantity"] = count
        for resource in s["resources"]:
            resource["shift_quota"] = max(resource["shift_quota"], count)
        sample = s["units"][1]
        for i in range(3, count + 1):
            s["units"].append(dict(deepcopy(sample), unit_id=f"VIN-{i:02}"))
        for step in ("battery", "chassis"):
            res = deepcopy(s["resources"][0])
            rid = step.upper()
            res.update(role=step, resource_id=rid, capabilities=[step])
            res["layout"].update(zone=step, downstream_ids=["A1", "A2"])
            for dest in s["resources"]:
                if dest["resource_id"] in ("A1", "A2"):
                    dest["layout"]["upstream_ids"].append(rid)
            s["resources"].append(res)
            op = dict(deepcopy(s["processes"]["operations"][0]), operation_id=step,
                      predecessor_ids=[], required_roles=[step], required_capabilities=[step])
            s["processes"]["operations"].append(op)
            s["processes"]["operations"][2]["predecessor_ids"].append(step)
        for parent in list(s["units"]):
            slots = []
            for step in ("battery", "chassis"):
                uid = step + "-" + parent["unit_id"]
                child = dict(deepcopy(parent), unit_kind="subassembly", parent_unit_id=parent["unit_id"],
                             unit_id=uid, route=[step], current_position=None, attributes={"item_id": step})
                s["units"].append(child)
                slots.append(dict(slot_id=step, quantity=1, compatible_types=[step, step+"-v2"], bound_unit_ids=[uid]))
            s["assemblies"].append(dict(parent_unit_id=parent["unit_id"], operation_id="assembly",
                                        slots=slots, kitting_ready=True))

    def _disturb(self):
        s, case = self.state, self.scenario
        if case == "rush_order":
            s["orders"].append(dict(s["orders"][0], order_id="RUSH", quantity=1, due_s=600,
                                    due_at=self.time(600), tardiness_weight=10))
            s["units"].append(dict(deepcopy(s["units"][1]), unit_id="RUSH-01", order_id="RUSH"))
        elif case == "machine_outage":
            s["resources"][2]["state"] = "fault"
            self.push["telemetry"]["samples"][0].update(state="fault", alarm_code="maintenance")
        elif case == "material_delay":
            s["materials"]["supplies"][0].update(available_s=3600, available_at=self.time(3600))
        elif case == "buffer_full":
            b = s["buffers"][1]
            s["units"][1]["route"] = ["assembly"]
            b["kind"] = "fifo_lane"
            b["capacity"] = b["initial_occupancy"] = 1
            b["occupants"] = ["VIN-02"]
            b["lanes"][0].update(capacity=1, units=[dict(unit_id="VIN-02", position_index=0, entered_at=self.time())])
            s["units"][1]["current_position"] = dict(kind="buffer", ref_id="PBS", lane_id="L1", position_index=0)
        elif case == "marriage_shortage":
            slot = s["assemblies"][0]["slots"][0]
            child = next(u for u in s["units"] if u["unit_id"] == slot["bound_unit_ids"][0])
            child["parent_unit_id"] = None
            child["status"] = "hold"
            slot["bound_unit_ids"] = []
            s["assemblies"][0]["kitting_ready"] = False

    def time(self, seconds=None):
        return (self.origin + timedelta(seconds=self.seconds if seconds is None else seconds)).isoformat()

    def record(self, name, packet):
        body = deepcopy(packet)
        water = self.state["event_watermarks"]
        stream = body["stream_id"]
        n = water.get(stream, 0) + 1
        body.update(source_id=self.state["plant_namespace"], sequence_no=n, occurred_at=self.time(),
                    event_id=f"{self.state['plant_namespace']}/{stream}/{n}")
        water[stream] = n
        self.history.append(dict(route=ROUTES[name], body=body))
        self.push[name] = deepcopy(body)
        self.state.update(as_of=self.time(), captured_at=self.time(), snapshot_id=fingerprint(
            [self.state["plant_namespace"], self.seconds, self.state["revisions"], water]))

    def advance(self, seconds=1):
        if type(seconds) is not int or seconds < 1:
            raise ValueError("positive whole seconds required")
        end = self.seconds+seconds
        for at in range(10*(self.seconds//10+1),end+1,10):
            self.seconds = at
            tick(self)
        self.seconds = end
        event = deepcopy(self.push["telemetry"])
        sample = event["samples"][0]
        machine = next(r for r in self.state["resources"] if r["resource_id"] == sample["resource_id"])
        sample.update(state=machine["state"], observed_at=self.time(), cycle_elapsed_s=self.seconds)
        sample["metrics"]["power_kw"] = round(self.rng.uniform(1, 3), 2) if sample["state"] != "fault" else 0
        self.state["telemetry"] = [deepcopy(sample)]
        self.state["revisions"]["telemetry:"+sample["resource_id"]] = fingerprint(sample)
        self.record("telemetry", event)
        return deepcopy(self.history[-1])

    def transmission(self):
        if self.scenario != "network_drop_and_retransmit":
            return deepcopy(self.history)
        # The missing second telemetry packet is retained by /events for retransmission.
        return deepcopy([r for r in self.history if r["route"] != ROUTES["telemetry"]]
                        + [self.history[-1], self.history[0], self.history[-1]])

