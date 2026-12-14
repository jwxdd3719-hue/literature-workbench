"""Volatile page payloads owned by one open library. Never cache searches."""
from collections import OrderedDict
from threading import Lock


class PageCache:
    def __init__(self, budget=24 * 1024 * 1024):
        self.budget = budget
        self.size = 0
        self.entries = OrderedDict()
        self.lock = Lock()

    def get(self, key, load):
        with self.lock:
            if key in self.entries:
                self.entries.move_to_end(key)
                return self.entries[key]
        payload = load()  # Do not hold the lock while running the PDF subprocess.
        with self.lock:
            if key not in self.entries and len(payload) <= self.budget:
                self.entries[key] = payload
                self.size += len(payload)
                while self.size > self.budget or len(self.entries) > 96:
                    self.size -= len(self.entries.popitem(last=False)[1])
        return payload
