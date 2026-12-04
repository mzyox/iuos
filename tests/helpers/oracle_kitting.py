"""Physical unit and slot checks for bounded, exhaustively enumerated assembly schedules."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from graphlib import CycleError, TopologicalSorter
from itertools import combinations, product


@dataclass(frozen=True)
class MarriageSlot:
    parent: str
    operation: str
    count: int
    accepted_items: tuple[str, ...]
    components: tuple[str, ...]
    lag: int = 0
    max_wait: int | None = None
    buffer: str | None = None
    policy: str | None = None
    started: bool = False


@dataclass(frozen=True)
class StaticKit:
    slots: tuple[MarriageSlot, ...]
    final_tasks: Mapping[str, str]

    def __call__(self, units, tasks):
        if evidence := self.check(units, tasks):
            yield units, *evidence

    def check(self, units, tasks):
        components = {u.id: u for u in units}
        by_task = {t.id: t.unit for t in tasks}
        ancestry = {u.id: (u.parent,) if u.parent else () for u in units}
        if any(u.parent and u.parent not in components for u in units):
            return None
        try:
            tuple(TopologicalSorter(ancestry).static_order())
        except CycleError:
            return None
        assigned, arcs, opening = set(), [], []
        for slot in self.slots:
            if slot.count < 1 or len(slot.components) != slot.count or by_task.get(slot.operation) != slot.parent:
                return None
            for uid in slot.components:
                child = components.get(uid)
                if (uid in assigned or not child or child.status != "normal" or child.parent != slot.parent
                        or child.item not in slot.accepted_items):
                    return None
                assigned.add(uid)
                last = self.final_tasks.get(uid)
                if last is None:
                    if uid in by_task.values():
                        return None
                    opening.append(slot)
                elif by_task.get(last) != uid:
                    return None
                else:
                    arcs.append((last, slot.operation, slot.lag, slot.max_wait, slot.buffer))

        def ready(schedule):
            return all(slot.operation not in schedule or (schedule[slot.operation].start >= slot.lag and
                       (slot.max_wait is None or schedule[slot.operation].start <= slot.max_wait)) for slot in opening)

        return arcs, ready


class SubstituteKit(StaticKit):
    """Enumerate disjoint slot memberships, then evaluate each physical schedule separately."""

    def __call__(self, units, tasks):
        source = {u.id: u for u in units}
        used = {uid for slot in self.slots for uid in slot.components}
        pool = [u for u in units if u.subassembly and not u.parent and u.id not in used and u.status == "normal"]
        alternatives = []
        for slot in self.slots:
            if any(uid not in source or source[uid].parent != slot.parent for uid in slot.components):
                return
            fixed = tuple(uid for uid in slot.components if source[uid].status == "normal")
            required = slot.count - len(fixed)
            locked = slot.started or (slot.policy or ("locked" if slot.components else "rebindable")) == "locked"
            if required < 0 or locked and required:
                return
            eligible = (u.id for u in pool if u.item in slot.accepted_items)
            alternatives.append([fixed + ids for ids in combinations(eligible, required)])
        for choices in product(*alternatives):
            selected = [uid for group in choices for uid in group]
            if len(selected) != len(set(selected)):
                continue
            slots = tuple(replace(s, components=ids) for s, ids in zip(self.slots, choices, strict=True))
            parents = {uid: s.parent for s in slots for uid in s.components}
            proposed = tuple(replace(u, parent=parents.get(u.id, u.parent)) for u in units)
            yield from StaticKit(slots, self.final_tasks)(proposed, tasks)
