"""Validate a single negotiated message offline, with no kernel or site packages."""

import argparse
from pathlib import Path

from .validation import negotiate, ready_for, validate_wire
from .wire import MAX_BODY, decode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", choices=("1.0", "1.1"))
    parser.add_argument("message")
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    try:
        with args.file.open("rb") as source:
            data = source.read(MAX_BODY + 1)
        if len(data) > MAX_BODY:
            raise ValueError("报文超出 8 MiB")
        validate_wire(args.version, args.message, decode(data))
    except (ValueError, OSError) as exc:
        parser.exit(1, f"{exc}\n")
    print(f"PASS {args.version} {args.message}")


if __name__ == "__main__":
    main()
