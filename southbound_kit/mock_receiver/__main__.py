"""Run with python -m mock_receiver from the extracted kit."""

import argparse
import json
import os
from pathlib import Path
from runpy import run_path
from tempfile import NamedTemporaryFile
from threading import Event

from .runner import run_conformance
from .server import running_receiver


def save_report(path, report):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8", delete=False, dir=path.parent) as stream:
            temp = Path(stream.name)
            json.dump(report, stream, indent=2, ensure_ascii=False, allow_nan=False)
            stream.write("\n")
        os.replace(temp, path)
    finally:
        if temp:
            temp.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="IUOS 南向接口 v1 联调接收器")
    commands = parser.add_subparsers(dest="mode")
    serve = commands.add_parser("serve", help="启动联调看板")
    verify = commands.add_parser("verify", help="执行六关验收并保存报告")
    for command, port in ((serve, 8900), (verify, 0)):
        command.add_argument("--host", default="127.0.0.1")
        command.add_argument("--port", type=int, default=port)
        command.add_argument("--receiver-url", help="适配器可达的接收器 URL")
        command.add_argument("--db", "--db-path", default=".tmp/receiver.sqlite3", help="持久化 SQLite 账本路径")
        command.add_argument("--witness-file", type=Path, help="操作员信任的本地 Python 验收见证程序")
        command.add_argument("--strict-unknown-fields", action="store_true", help="报告未声明扩展字段及路径")
        command.add_argument("--push-timeout", type=float, default=12, help="等待厂区主动推送的秒数")
    verify.add_argument("--adapter-url", required=True)
    verify.add_argument("--output", default="certificate.json")
    args = parser.parse_args(argv)
    if args.mode is None:
        args = parser.parse_args(["serve"])
    try:
        witness = None
        if args.witness_file:
            witness = run_path(str(args.witness_file)).get("witness")
            if not callable(witness):
                raise ValueError("见证程序应定义 witness(kind, context)")
        with running_receiver(args.host, args.port, public_url=args.receiver_url,
                              push_timeout=args.push_timeout, db_path=args.db, witness=witness,
                              strict_unknown_fields=args.strict_unknown_fields) as server:
            print(server.base_url, flush=True)
            if args.mode == "serve":
                Event().wait()
            else:
                result = run_conformance(args.adapter_url, server)
                save_report(args.output, result)
                for gate in result["gates"]:
                    print(f'{gate["gate"]} {gate["status"]} {gate["name"]} {gate["duration_ms"]} ms', flush=True)
                return 0 if result["passed"] else 1
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
