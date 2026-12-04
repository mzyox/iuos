"""Physical batch membership and phase witnesses. No industrial write authority."""
from .physical import check
from .wire import digest

CLOCKS = ("load_start_s", "load_end_s", "start_s", "end_s", "unload_start_s", "release_s")


def check_batch(batch, path, capacity, snapshot, visits):
    c = batch["cycle"]
    ids = batch["member_instance_ids"]
    expected = digest([batch[k] for k in ("batch_id", "resource_id", "stock_uom", "recipe_family")] + [sorted(ids)])
    check(c["membership_sha256"] == expected, path + ".cycle.membership_sha256", "批成员摘要不一致")
    check(c["handling_resource_id"] in capacity and c["handling_resource_id"] != batch["resource_id"],
          path + ".cycle.handling_resource_id", "装卸资源缺失或与设备混用")
    for key in ("load_windows_s", "unload_windows_s"):
        for i, pair in enumerate(c[key]):
            check(len(pair) == 2 and pair[0] < pair[1], f"{path}.cycle.{key}[{i}]", "装卸区间无效")
    n = len(c["actual"])
    sizes = dict(formed=(0,), loading=(1,), running=(3, 4), unloading=(5,), completed=(6,), failed=range(7))
    check(n in sizes[c["state"]] and set(c["actual"]) == set(CLOCKS[:n]), path + ".cycle.actual", "批实绩前缀无效")
    if batch["stock_uom"] == "ea":
        check(c["min_load"] <= len(ids) <= c["max_load"], path + ".member_instance_ids", "整批装载数量越界")
    units = {u["unit_id"]: u for u in snapshot["units"]}
    for i, key in enumerate(ids):
        visit = visits.get(key)
        check(visit and units[visit["unit_id"]]["attributes"].get(visit["operation_id"]) == batch["recipe_family"],
              f"{path}.member_instance_ids[{i}]", "配方族与实物不一致")
