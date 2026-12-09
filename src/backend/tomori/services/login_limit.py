"""Per-process login throttling; shared enforcement belongs at the trusted edge."""

from collections import OrderedDict
from math import ceil
from time import monotonic


class LoginLimiter:
    def __init__(self, limit: int = 30, window: float = 60, capacity: int = 4096):
        self.limit = limit
        self.window = window
        self.capacity = capacity
        self._clients: OrderedDict[str, list[float]] = OrderedDict()

    def check(self, client: str) -> int:
        now = monotonic()
        cutoff = now - self.window
        for key, stamps in list(self._clients.items()):
            if stamps[-1] <= cutoff:
                del self._clients[key]
        attempts = self._clients.get(client)
        if attempts is None:
            if len(self._clients) >= self.capacity:
                return max(1, ceil(min(v[-1] for v in self._clients.values()) - cutoff))
            attempts = self._clients[client] = []
        attempts[:] = [attempt for attempt in attempts if attempt > cutoff]
        if len(attempts) >= self.limit:
            return max(1, ceil(attempts[0] - cutoff))
        attempts.append(now)
        return 0
