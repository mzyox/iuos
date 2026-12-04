"""Pinned, read-only Plane B client. Adapter registration cannot redirect it."""

from urllib.parse import urlencode
from urllib.error import URLError
from southbound_kit.mock_receiver.topology import validate_topology
from southbound_kit.mock_receiver.validation import validate
from southbound_kit.mock_receiver.wire import PLANE_B, base_url, request
from twin_hub.common import HubError


class Reader:
    def __init__(self, plant, url):
        self.plant = plant
        self.url = base_url(url).removesuffix(PLANE_B.rstrip("/"))

    def _get(self, endpoint):
        try:
            return request(self.url + PLANE_B + endpoint, timeout=30)
        except (OSError, URLError) as exc:
            raise HubError(503, "ADAPTER_UNAVAILABLE", "无法读取已绑定的南向适配器") from exc

    def snapshot(self):
        status, view = self._get("snapshot?bypass_cache=true")
        if status != 200:
            raise HubError(status, "SNAPSHOT_UNAVAILABLE", "南向适配器未返回快照")
        validate("snapshot", view)
        validate_topology(view, require_business_evidence=False)
        if view["plant_namespace"] != self.plant or view["consistency"] != "revision_checked":
            raise HubError(409, "SNAPSHOT_DRIFT", "需要同厂区的 revision_checked 全量快照")
        return view

    def page(self, source, stream, after):
        query = urlencode(dict(source_id=source, stream_id=stream, after_sequence_no=after))
        status, payload = self._get("events?" + query)
        if status == 410:
            return None
        if status != 200 or not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
            raise HubError(503, "EVENTS_UNAVAILABLE", "无法读取断点补拉页")
        return payload["events"]
