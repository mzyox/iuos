"""Encode unchanged snapshot sections once for high-volume cockpit readers."""

from threading import Lock

from southbound_kit.mock_receiver.wire import encode


class LiveEncoder:
    def __init__(self):
        self.lock = Lock()
        self.sections = {}
        self.cached = None

    def response(self, mirror, reply):
        at = reply["at"]
        with self.lock:
            if self.cached and self.cached[:2] == (mirror, at):
                return self.cached[2]
            fields = []
            for key, value in reply["state"].items():
                saved = self.sections.get(key)
                if saved is None or saved[0] is not value:
                    saved = (value, encode(key) + b":" + encode(value))
                    self.sections[key] = saved
                fields.append(saved[1])
            envelope = encode({k: v for k, v in reply.items() if k != "state"})
            data = envelope[:-1] + b',"state":{' + b",".join(fields) + b"}}"
            self.cached = mirror, at, data
            return data
