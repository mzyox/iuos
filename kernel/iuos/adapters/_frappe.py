"""Frappe resource queries and document envelopes."""

import json
from urllib.parse import quote

from .http_client import HttpClient, erpnext_headers


class FrappeClient(HttpClient):
    def __init__(self, base_url, api_key, api_secret, site_host, transport):
        super().__init__(base_url, erpnext_headers(api_key, api_secret, site_host), transport)

    def ping(self):
        return self.health("/api/method/ping")

    def list(self, doctype, fields, filters=()):
        path = "/api/resource/" + quote(doctype, safe="")
        query = {"fields": json.dumps(fields), "filters": json.dumps(filters),
                 "limit_page_length": 100, "order_by": "name asc", "limit_start": 0}
        while True:
            rows = self.request("GET", path, query=query)["data"]
            yield from rows
            if len(rows) < query["limit_page_length"]:
                return
            query["limit_start"] += len(rows)

    def document(self, method, doctype, name, body=None):
        path = f"/api/resource/{quote(doctype, safe='')}/{quote(name, safe='')}"
        result = self.request(method, path, body=body)
        return result["data"] if result else None


def id_filter(field, ids):
    return () if ids is None else ((field, "in", list(ids)),)
