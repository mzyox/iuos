"""Isolated mapped controller fixture for the bounded scan proof."""


def machine_spec(resource_id="mill", group=None):
    group = sorted(group or [resource_id])
    index = group.index(resource_id)
    flags = ("MachineReady", "InterlockOk", "StopOk", "Connected", "Request", "Reset", "Standby")
    inputs = {name: dict(source=f"%MX{index}.{i}", polarity="active_high") for i, name in enumerate(flags)}
    inputs.update(TempDeciC=dict(source=f"%MW{2*index}", polarity="direct"),
                  AgeMs=dict(source=f"%MW{2*index+1}", polarity="direct"))
    outputs = {name: f"%QX{index}.{i}" for i, name in enumerate(("LoadCmd", "StartCycle", "UnloadCmd"))}
    return dict(version="iuos.st.machine.v1", resource_id=resource_id, group=group, scan_ms=20,
                inputs=inputs, outputs=outputs, initial="IDLE", max_temp_deci_c=780, stale_ms=500,
                load_ms=40, run_ms=60, unload_ms=40)
