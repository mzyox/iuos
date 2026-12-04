"""ERPNext document operations shared by native stack seeders."""

import json
from urllib.parse import quote


def erp_path(kind, name=None):
    return "/api/resource/" + quote(kind, safe="") + ("/" + quote(name, safe="") if name else "")


def erp_list(http, kind, keys):
    return http.request("GET", erp_path(kind), query={
        "filters": json.dumps([[field, "=", value] for field, value in keys.items()]),
        "fields": '["name"]', "limit_page_length": 100,
    })["data"]


def erp_ensure(http, kind, keys, **fields):
    matches = erp_list(http, kind, keys)
    if len(matches) > 1:
        raise ValueError(f"Multiple ERPNext {kind} records match {keys}")
    if matches:
        return http.request("GET", erp_path(kind, matches[0]["name"]))["data"]
    return http.request("POST", erp_path(kind), body={**keys, **fields})["data"]


def erp_submit(http, kind, doc):
    if doc["docstatus"] == 0:
        doc = http.request("PUT", erp_path(kind, doc["name"]), body={"docstatus": 1})["data"]
    if doc["docstatus"] != 1:
        raise ValueError(f"Expected submitted ERPNext {kind} {doc['name']}")
    return doc["name"]
