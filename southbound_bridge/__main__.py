"""Run the local reference bridge and optionally push periodic native observations."""

import argparse
from pathlib import Path
import sys
from threading import Event, Thread

# This repository installs the IUOS package from kernel/ in production.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "kernel") not in sys.path:
    sys.path.insert(0, str(ROOT / "kernel"))

from .server import create_server
from .push import push_once


def poll(bridge, stop, interval):
    while not stop.is_set():
        try:
            push_once(bridge, bridge.receiver_url)
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"推送失败 {exc}", file=sys.stderr, flush=True)
        stop.wait(interval)


def main():
    parser = argparse.ArgumentParser(description="IUOS 原生南向参考桥")
    parser.add_argument("--config", default="iuos.toml")
    parser.add_argument("--port", type=int, default=8910)
    parser.add_argument("--ledger")
    parser.add_argument("--environment-mode", choices=("production", "validation"))
    parser.add_argument("--test-order-id", help="指定四容器验证栈内的一张空排程测试订单")
    parser.add_argument("--receiver-url", help="启动后定期向此接收器注册并推送")
    parser.add_argument("--poll-seconds", type=float, default=5)
    args = parser.parse_args()
    if args.poll_seconds <= 0:
        parser.error("--poll-seconds must be positive")
    stop = Event()
    with create_server(args.config, ledger_path=args.ledger, test_order_id=args.test_order_id,
                       environment_mode=args.environment_mode,
                       port=args.port, receiver_url=args.receiver_url) as server:
        worker = None
        if args.receiver_url:
            worker = Thread(target=poll, args=(server.bridge, stop, args.poll_seconds), daemon=True)
            worker.start()
        print(f"参考桥已启动 {server.bridge.callback_url}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            if worker:
                worker.join(5)


if __name__ == "__main__":
    main()
