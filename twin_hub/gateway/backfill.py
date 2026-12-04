"""Collect retained, contiguous history before replacing an authoritative cut."""

from twin_hub.common import HubError


def records_to_cut(hub, snapshot, incoming, expired):
    source = snapshot.get("source_id", hub.plant)
    for stream, mark in sorted(snapshot["event_watermarks"].items()):
        cursor = hub.store.offset(source, stream)[0]
        if stream == expired:
            continue
        while cursor < mark:
            pending = incoming and incoming[1]
            if pending and (pending["source_id"], pending["stream_id"], pending["sequence_no"]) == (
                    source, stream, cursor + 1):
                yield incoming
                cursor += 1
                continue
            page = hub.reader.page(source, stream, cursor)
            if page is None:
                break  # 410; the journal records every range still missing at the cut.
            previous = cursor
            for record in page:
                route, body = checked_record(hub, record, source, stream, cursor)
                if body["sequence_no"] > mark:
                    break
                yield route, body
                cursor += 1
                if cursor == mark:
                    break
            if cursor == previous:
                raise HubError(503, "SEQUENCE_GAP", "补拉页没有提供下一连续记录，保留先前基线")


def checked_record(hub, record, source, stream, cursor):
    if not isinstance(record, dict) or not isinstance(record.get("body"), dict):
        raise HubError(409, "SEQUENCE_GAP", "补拉页包含无效记录")
    route, body = record.get("route"), record["body"]
    hub._check(route, body)
    if route == "register" or (body["source_id"], body["stream_id"]) != (source, stream):
        raise HubError(409, "SCOPE_MISMATCH", "补拉记录来源或流不一致")
    if body["sequence_no"] != cursor + 1:
        raise HubError(409, "SEQUENCE_GAP", "补拉记录不连续")
    return route, body
