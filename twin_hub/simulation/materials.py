"""Per-track material receipts, time-phased WIP claims and atomic operation issues."""

from collections import Counter, defaultdict
from copy import copy, deepcopy

from twin_hub.common import second

from .material_matching import _allocate, _shortages
from .routing import delegated_visits, route_bindings


_SELECTORS = ("supply_id", "item_id", "warehouse_id", "source_doc", "order_id", "operation_id")


def _delays(raw):
    if isinstance(raw, dict):
        raw = [dict(supply_id=sid, delay_s=delay) for sid, delay in raw.items()]
    if not isinstance(raw, (list, tuple)):
        raise ValueError("material_delays requires a list of stock delays or a supply_id to seconds mapping")
    for rule in raw:
        if not isinstance(rule, dict) or not any(rule.get(k) for k in _SELECTORS):
            raise ValueError("A material delay requires a stock selector")
        if "delay_s" in rule and (type(rule["delay_s"]) is not int or rule["delay_s"] < 0):
            raise ValueError("Material delay_s must be a nonnegative integer")
        if "available_s" in rule and type(rule["available_s"]) is not int:
            raise ValueError("Material available_s must be an integer shift offset")
        if not rule.keys() & {"delay_s", "available_at", "available_s"}:
            raise ValueError("A material delay requires delay_s, available_s or available_at")
        yield rule


def _arrival(lot, rules, origin, shift):
    arrival = (second(lot["available_at"]) if lot.get("available_at") else shift + lot.get("available_s", 0))
    at = arrival
    for rule in rules:
        if any(rule[k] != lot.get(k) for k in _SELECTORS if k in rule):
            continue
        at = max(at, arrival + rule.get("delay_s", 0))
        if "available_s" in rule:
            at = max(at, shift + rule["available_s"])
        if "available_at" in rule:
            at = max(at, second(rule["available_at"]))
    return at - origin


def _net_balance(row):
    physical = row["on_hand"] - row["reserved"] - row["blocked"]
    if row["warehouse_kind"] == "source":
        return min(max(0, physical + row.get("incoming_quantity", 0)), row["available"])
    if row["warehouse_kind"] == "wip":
        return min(max(0, physical), row["issued_unconsumed"])
    return 0


def _wip_claims(row):
    claims = Counter()
    for line in row.get("wip_claims", ()):
        claims[line["supply_id"]] += line["quantity"]
    return claims


class OrderDemand:
    """Divide indivisible order BOM quantities over its physical operation starts."""

    def __init__(self, row, participants):
        self.units = max(1, len(participants))
        self.source = row["quantity"]
        self.claims = _wip_claims(row)
        self.consumed = row.get("satisfied_quantity", 0) - sum(self.claims.values())

    def share(self):
        remaining = self.source + self.consumed + sum(self.claims.values())
        amount = (remaining + self.units - 1) // self.units if self.units else 0
        consumed = min(self.consumed, amount)
        amount -= consumed
        claims = {}
        for sid, quantity in self.claims.items():
            if amount and quantity:
                claims[sid] = min(quantity, amount)
                amount -= claims[sid]
        return amount, consumed, claims

    def take(self, share):
        source, consumed, claims = share
        self.units -= 1
        self.source -= source
        self.consumed -= consumed
        for sid, qty in claims.items():
            self.claims[sid] -= qty


def _participants(snapshot):
    definitions = snapshot.get("_definitions", {})
    instances = snapshot.get("_instances", {})
    units = {u["unit_id"]: u for u in snapshot.get("units", ())}
    delegated = delegated_visits(snapshot, units)
    groups = defaultdict(list)
    for uid, unit in units.items():
        for token in unit["route"]:
            op = definitions.get(token, token)
            if (uid, token) not in delegated:
                groups[unit["order_id"], op].append(uid)
                if token in instances and instances[token] != op:
                    groups[unit["order_id"], instances[token]].append(uid)
    return groups


def _applies(row, unit):
    if row.get("order_id") not in (None, unit["order_id"]) or row.get("unit_id") not in (None, unit["unit_id"]):
        return False
    option = row.get("option_code")
    return not option or option in unit.get("options", ())


class Materials:
    def __init__(self, snapshot, assumptions, tasks=None, reservations=None):
        rows = snapshot.get("materials", {})
        self.definitions = snapshot.get("_definitions", {})
        self.instances = snapshot.get("_instances", {})
        self.requirements, self.by_item = defaultdict(list), defaultdict(list)
        self.lots, self.balances, self.available_s = {}, {}, {}
        self.issued, self.credited, self.orders = set(), set(), {}
        self.reservations = deepcopy(reservations or {})
        self.issues = []
        origin = second(snapshot["as_of"])
        shift = second(snapshot.get("plant", {}).get("shift_start", snapshot["as_of"]))
        self.shift = shift - origin
        rules = tuple(_delays(assumptions.get("material_delays", ())))
        for row in rows.get("supplies", ()):
            sid = row["supply_id"]
            self.lots[sid] = row
            self.balances[sid] = _net_balance(row)
            self.available_s[sid] = _arrival(row, rules, origin, shift)
            self.by_item[row["item_id"]].append(sid)
        for ids in self.by_item.values():
            ids.sort(key=lambda sid: (not self.lots[sid].get("order_id"), not self.lots[sid].get("operation_id"),
                                      self.available_s[sid], sid))
        self.arrivals = tuple(sorted({at for sid, at in self.available_s.items() if at > 0 and self.balances[sid]}))
        groups = _participants(snapshot)
        for row in rows.get("requirements", ()):
            self.requirements[row["operation_id"]].append(row)
            if row.get("order_id") and not row.get("option_code") and not row.get("unit_id"):
                ids = groups[row["order_id"], row["operation_id"]]
                d = self.orders[row["demand_id"]] = OrderDemand(row, ids)
                self._frozen_issues(snapshot, row, ids, d)
        if snapshot.get("executions") and any(row.get("option_code") for row in rows.get("requirements", ())):
            self._frozen_options(snapshot, tasks)

    def _frozen_options(self, snapshot, tasks):
        units = {u["unit_id"]: u for u in snapshot["units"]}
        if tasks is None:
            ops = {op["operation_id"]: op for op in snapshot["processes"]["operations"]}
            _, _, bindings = route_bindings(snapshot, units, ops)
            actuals = ((location, row["state"]) for location, (_, row) in bindings.items())
        else:
            actuals = ((task.location, task.actual["state"]) for task in tasks.values() if task.actual)
        for (uid, op), state in actuals:
            for row in self._requirements(op):
                if not row.get("option_code") or not _applies(row, units[uid]) or (row.get("consume_at") == "end" and state == "running"):
                    continue
                did = row["demand_id"]
                self.issued.add((did, uid, op))
                if did not in self.credited:
                    self.credited.add(did)
                    self._retire_wip(_wip_claims(row))

    def _retire_wip(self, claims):
        for sid, qty in claims.items():
            self.balances[sid] = max(0, self.balances[sid] - qty)

    def _frozen_issues(self, snapshot, row, participants, demand):
        # MES already issued these components before the cut. Source balances are net at as_of.
        for actual in snapshot.get("executions", ()):
            if row.get("consume_at") == "end" and actual["state"] == "running":
                continue
            if (actual["state"] not in ("completed", "running") or actual["order_id"] != row["order_id"]
                    or row["operation_id"] not in (self.definitions.get(actual["operation_id"], actual["operation_id"]),
                                                   self.instances.get(actual["operation_id"]))):
                continue
            uid = actual.get("unit_id")
            batch = actual.get("quantity") or actual.get("completed_quantity") or demand.units
            count = int(uid in participants) if uid else min(demand.units, batch)
            for _ in range(count):
                share = demand.share()
                demand.take(share)
                self._retire_wip(share[2])
            if uid:
                self.issued.add((row["demand_id"], uid, actual["operation_id"]))

    def _choices(self, row, unit, now, operation, claim=None):
        choices = []
        for sid in self.by_item[row["item_id"]]:
            lot = self.lots[sid]
            if self.available_s[sid] > now or not self.balances[sid]:
                continue
            if (lot.get("order_id") not in (None, "", unit["order_id"])
                    or lot.get("operation_id") not in (None, "", self.definitions.get(operation, operation))
                    or lot["stock_uom"] != row["stock_uom"]):
                continue
            if claim:
                if sid == claim and lot["warehouse_kind"] == "wip":
                    choices.append(sid)
            elif lot["warehouse_kind"] == "source" and lot["warehouse_id"] in row["allowed_warehouse_ids"]:
                choices.append(sid)
        return choices

    def _requirements(self, operation):
        definition = self.definitions.get(operation, operation)
        rows = self.requirements.get(definition, ())
        ident = self.instances.get(operation)
        if ident and ident != definition:
            return (*rows, *self.requirements.get(ident, ()))
        return rows

    def _reservation(self, row, unit, operation, *, pooled=True):
        key = row["demand_id"], unit["order_id"], unit["unit_id"]
        visit = (*key, self.instances.get(operation, operation))
        batch = self.reservations.get((*key[:2], "")) if pooled else None
        return self.reservations.get(visit, self.reservations.get(key, batch))

    def _source_requests(self, row, unit, quantity, now, operation):
        choices = self._choices(row, unit, now, operation)
        pins = self._reservation(row, unit, operation)
        if pins is None:
            yield row, quantity, choices
            return
        for sid in sorted(pins, key=lambda sid: (self.available_s[sid], sid)):
            take = min(quantity, pins[sid])
            if take:
                yield row, take, [sid] if sid in choices else []
                quantity -= take
        if quantity:
            yield row, quantity, []

    def _needs(self, unit, operation_id, now, when=None):
        keys, requests, shares = [], [], {}
        for row in self._requirements(operation_id):
            if not _applies(row, unit) or (when is not None and row.get("consume_at", "start") != when):
                continue
            key = (row["demand_id"], unit["unit_id"], operation_id)
            if key in self.issued:
                continue
            keys.append(key)
            quantity = row["quantity"]
            if (demand := self.orders.get(row["demand_id"])) is not None:
                quantity, credit, claims = demand.share()
                pin = self._reservation(row, unit, operation_id, pooled=False)
                if pin is not None:
                    quantity = sum(pin.values())
                shares[row["demand_id"]] = (quantity, credit, claims)
            elif row["demand_id"] in self.credited:
                quantity = row["gross_quantity"]
                claims = {}
            else:
                claims = _wip_claims(row)
            for sid, qty in claims.items():
                requests.append((row, qty, self._choices(row, unit, now, operation_id, sid)))
            if quantity:
                requests.extend(self._source_requests(row, unit, quantity, now, operation_id))
        return keys, requests, shares

    def _issue(self, unit, operation_id, now, commit, when):
        keys, requests, shares = self._needs(unit, operation_id, now, when)
        if not keys:
            return []
        missing, issued = _allocate(requests, self.balances)
        if missing:
            return _shortages(missing, unit)
        if commit:
            self._record(keys, shares)
            for row, sid, qty in issued:
                self.balances[sid] -= qty
                pins = self._reservation(row, unit, operation_id)
                if pins is not None and sid in pins:
                    pins[sid] -= qty
                self.issues.append(dict(demand_id=row["demand_id"], supply_id=sid, item_id=row["item_id"],
                                        warehouse_id=self.lots[sid]["warehouse_id"], allocated_quantity=qty,
                                        consume_at=when, consume_s=now-self.shift, order_id=unit["order_id"],
                                        unit_id=unit["unit_id"], operation_id=self.definitions.get(operation_id, operation_id),
                                        **({"operation_instance_id": self.instances[operation_id]} if operation_id in self.instances else {})))
        return []

    def _record(self, keys, shares):
        self.issued.update(keys)
        self.credited.update(key[0] for key in keys)
        for did, share in shares.items():
            self.orders[did].take(share)

    def unmet(self, pending, now):
        """Jointly match all outstanding demand to stock present at the horizon, without issuing it."""
        shadow = copy(self)
        shadow.issued, shadow.credited = set(self.issued), set(self.credited)
        shadow.orders = deepcopy(self.orders)
        all_requests = []
        for unit, op in pending:
            keys, requests, shares = shadow._needs(unit, op, now)
            for row, quantity, choices in requests:
                demand = dict(row, unit_id=unit["unit_id"], order_id=unit["order_id"])
                all_requests.append((demand, quantity, choices))
            shadow._record(keys, shares)
        missing, _ = _allocate(all_requests, self.balances)
        return _shortages(missing)

    def check(self, unit, operation_id, now, when="start"):
        return self._issue(unit, operation_id, now, False, when)

    def consume(self, unit, operation_id, now, when="start"):
        missing = self._issue(unit, operation_id, now, True, when)
        if missing:
            raise ValueError(f"Insufficient stock at operation {when}: {missing}")
