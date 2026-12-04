"""Read deployment column mappings for native shift imports and replay."""

import json
from pathlib import Path
import sys

from .canonical import _freeze_payload


def load_schema(name):
    source = Path(__file__).resolve().parents[3] / "deploy/scenarios" / name
    if not source.is_file():
        source = Path(sys.prefix) / "share/iuos/scenarios" / name
    return _freeze_payload(json.loads(source.read_text(encoding="utf-8")))


COLUMNS = load_schema("flow_columns.json")
