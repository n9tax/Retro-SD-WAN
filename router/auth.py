"""Sign-in to this web app: rate limiting for the shared password."""
import threading
import time


class LoginLimiter:
    """Stops someone guessing the password: after max_failures wrong ones
    from an address it has to wait until the oldest is window_sec old."""

    def __init__(self, max_failures=5, window_sec=300):
        self.max, self.window = max_failures, window_sec
        self._fails = {}
        self._lock = threading.Lock()

    def _recent(self, key, now):
        return [t for t in self._fails.get(key, []) if now - t < self.window]

    def blocked(self, *keys):
        now = time.time()
        with self._lock:
            waits = []
            for k in keys:
                r = self._recent(k, now)
                self._fails[k] = r
                if len(r) >= self.max:
                    waits.append(int(self.window - (now - r[0])) + 1)
            return max(waits) if waits else 0

    def fail(self, *keys):
        now = time.time()
        with self._lock:
            for k in keys:
                self._fails.setdefault(k, []).append(now)

    def clear(self, *keys):
        with self._lock:
            for k in keys:
                self._fails.pop(k, None)
