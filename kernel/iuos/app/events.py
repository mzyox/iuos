"""Thread-safe fan-out of application events to active subscribers."""

from contextlib import contextmanager
from queue import Queue
from threading import Lock


class EventBus:
    def __init__(self):
        self._lock = Lock()
        self._subscribers = set()

    def publish(self, event_type, data):
        with self._lock:
            for subscriber in self._subscribers:
                subscriber.put_nowait((event_type, data))

    @contextmanager
    def subscribe(self):
        subscriber = Queue()
        with self._lock:
            self._subscribers.add(subscriber)
        try:
            yield subscriber
        finally:
            with self._lock:
                self._subscribers.remove(subscriber)
