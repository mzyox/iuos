"""Newline-delimited JSON-RPC transport for the upstream SDK subprocess."""

from concurrent.futures import Future
import json
from pathlib import Path
from shutil import which
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired
from threading import Lock, Thread


class DshRpcError(RuntimeError):
    pass


def dsh_command():
    launcher = which("dsh.cmd") or which("dsh")
    if launcher is None:
        return None
    bin_js = Path(launcher).parent / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js"
    return ["node", str(bin_js)] if bin_js.is_file() else [launcher]


class DshTransport:
    def __init__(self, command, cwd, env, on_event, on_exit, process_factory=None):
        factory = Popen if process_factory is None else process_factory
        self._process = factory(
            command, cwd=cwd, env=env, stdin=PIPE, stdout=PIPE, stderr=DEVNULL,
            encoding="utf-8", errors="replace", bufsize=1,
        )
        self._on_event = on_event
        self._on_exit = on_exit
        self._lock = Lock()
        self._write_lock = Lock()
        self._pending = {}
        self._next_id = 1
        self._closed = False
        self._reader = Thread(target=self._read, name="iuos-dsh-reader", daemon=True)

    @property
    def running(self):
        with self._lock:
            return not self._closed and self._process.poll() is None

    def start(self):
        self._reader.start()

    def request(self, method, params=None):
        future = Future()
        with self._write_lock:
            with self._lock:
                if self._closed:
                    raise DshRpcError("DeepSeek Harness 进程已退出。")
                request_id = self._next_id
                self._next_id += 1
                self._pending[request_id] = future
            payload = {"jsonrpc": "2.0", "id": request_id, "method": method}
            if params is not None:
                payload["params"] = params
            try:
                self._process.stdin.write(json.dumps(payload) + "\n")
                self._process.stdin.flush()
            except (OSError, ValueError) as exc:
                with self._lock:
                    self._pending.pop(request_id, None)
                raise DshRpcError("无法向 DeepSeek Harness 进程发送请求。") from exc
        return future

    def _read(self):
        try:
            for line in self._process.stdout:
                try:
                    payload = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(payload, dict) and payload.get("jsonrpc") == "2.0":
                    self._receive(payload)
        except (OSError, ValueError):
            pass
        finally:
            with self._lock:
                self._closed = True
                pending, self._pending = self._pending, {}
            try:
                self._on_exit(self)
            finally:
                for future in pending.values():
                    future.set_exception(DshRpcError("DeepSeek Harness 进程已退出。"))

    def _receive(self, payload):
        if "id" not in payload:
            self._on_event(self, payload.get("method"), payload.get("params"))
        elif "method" not in payload and type(payload["id"]) is int:
            with self._lock:
                future = self._pending.pop(payload["id"], None)
            if future is not None:
                error = payload.get("error")
                if isinstance(error, dict):
                    future.set_exception(DshRpcError(str(error.get("message") or "DeepSeek Harness 请求失败。")))
                else:
                    future.set_result(payload.get("result"))

    def close(self):
        process = self._process
        if self.running:
            try:
                self.request("shutdown").result(timeout=0.5)
            except (DshRpcError, TimeoutError):
                pass
        with self._write_lock:
            process.stdin.close()
        try:
            process.wait(timeout=0.5)
        except TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=0.5)
            except TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
        self._reader.join(timeout=1)
        if not self._reader.is_alive():
            process.stdout.close()
