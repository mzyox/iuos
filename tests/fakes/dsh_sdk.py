"""In-memory stdio peer for the SDK contract tests."""

import json
from queue import Queue
from subprocess import TimeoutExpired
from threading import Event


class FakeDshProcess:
    def __init__(self, command, **options):
        self.command = command
        self.options = options
        self.requests = Queue()
        self._output = Queue()
        self._exited = Event()
        self._returncode = None
        self.stdout = self._stdout()
        self.stdin = FakeStdin(self)

    def _stdout(self):
        while (line := self._output.get()) is not None:
            yield line

    def _emit(self, **payload):
        self._output.put(json.dumps({"jsonrpc": "2.0", **payload}) + "\n")

    def reply(self, request, **result):
        self._emit(id=request["id"], result=result)

    def reject(self, request, message):
        self._emit(id=request["id"], error={"code": -32000, "message": message})

    def notify(self, method, session_id, **params):
        self._emit(method=method, params={"sessionId": session_id, **params})

    def event(self, session_id, event_type, **data):
        self.notify("session.event", session_id, event={"type": event_type, "data": data})

    def poll(self):
        return self._returncode

    def wait(self, timeout):
        if not self._exited.wait(timeout):
            raise TimeoutExpired(self.command, timeout)
        return self._returncode

    def exit(self, code=1):
        if self._returncode is None:
            self._returncode = code
            self._output.put(None)
            self._exited.set()

    def terminate(self):
        self.exit()

    def kill(self):
        self.exit()


class FakeStdin:
    def __init__(self, process):
        self._process = process
        self.closed = False

    def write(self, line):
        if self.closed or self._process.poll() is not None:
            raise BrokenPipeError()
        request = json.loads(line)
        self._process.requests.put(request)
        if request["method"] == "shutdown":
            self._process.reply(request)
            self._process.exit(0)

    def flush(self):
        pass

    def close(self):
        self.closed = True
        self._process.exit(0)
