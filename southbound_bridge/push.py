"""Deliver the durable event history and persist per-receiver acknowledgements."""

from urllib.parse import urlsplit

from southbound_kit.mock_receiver.wire import PLANE_A, base_url, expect

from .events import page


def push_once(service, receiver_url, *, replay=False, probe=False):
    with service.push_lock:
        return _deliver(service, receiver_url, replay, probe)


def _deliver(service, receiver_url, replay, probe):
    url = base_url(receiver_url)
    if not (url == service.receiver_url or
            (urlsplit(url).hostname in ("127.0.0.1", "::1", "localhost") and urlsplit(url).path in ("", "/"))):
        raise PermissionError("推送接收器需要由启动参数指定，临时验收只接受本地地址")
    base = url + PLANE_A
    with service.lock:
        view = service.snapshot(publish_samples=True)
    plant = view["plant"]
    register = {k: plant[k] for k in ("plant_namespace", "plant_timezone", "shift_start", "planning_model")}
    caps = ["snapshot", "revisions", "station-events", "domain-events", "push-once", "events"]
    if view["telemetry"]:
        caps.append("telemetry")
    if service.test_order_id:
        caps.append("conformance-schedule")
    expect(base + "register", {**register, **service.declaration(), "adapter_name": "IUOS native reference bridge",
                               "callback_base_url": service.callback_url, "capabilities": caps}, probe=probe)
    counts = dict(telemetry=0, station_events=0, domain_events=0)
    # Deliver MES facts at their occurred_at before a domain notification requests a newer full cut.
    streams = sorted(view["event_watermarks"], key=lambda stream: (stream not in ("mes", "telemetry"), stream))
    for stream in streams:
        end = view["event_watermarks"][stream]
        after = 0 if replay else int(service.ledger.last(url, "ack", stream) or 0)
        while after < end:
            records = page(service.ledger, stream, after)
            if not records:
                raise ValueError(f"Durable stream {stream} is missing data after {after}")
            for record in records:
                route, body = record["route"], record["body"]
                if body["sequence_no"] != after + 1:
                    raise ValueError(f"Discontinuous native stream {stream} after {after}")
                if body["sequence_no"] > end:
                    break
                expect(base + route, body, probe=probe)
                after = body["sequence_no"]
                service.ledger.delivered(url, "ack", stream, str(after))
                counts[route.split("/")[1].replace("-", "_")] += 1
    return counts
