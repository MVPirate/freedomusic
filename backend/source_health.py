import logging
import time
from threading import Lock, local


logger = logging.getLogger(__name__)


class SourceCircuitBreaker:
    def __init__(self, source_name: str, failure_threshold: int = 3, recovery_timeout: int = 300):
        self.source_name = source_name
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self._lock = Lock()
        self._request = local()
        self._generation = 0
        self._state = "CLOSED"
        self._failure_count = 0
        self._opened_at = 0.0
        self._last_failure = None

    def _transition(self, state):
        logger.info("[%s] Circuit breaker %s → %s", self.source_name, self._state, state)
        self._state = state
        self._generation += 1

    def can_execute(self) -> bool:
        with self._lock:
            if self._state == "HALF_OPEN":
                return False
            if self._state == "OPEN":
                if time.monotonic() - self._opened_at < self.recovery_timeout:
                    return False
                self._transition("HALF_OPEN")
            self._request.generation = self._generation
            return True

    def record_success(self):
        self._record(False)

    def record_failure(self):
        self._record(True)

    def record_neutral(self):
        self._record(None)

    def _record(self, failed):
        with self._lock:
            generation = getattr(self._request, "generation", None)
            self._request.generation = None
            if generation != self._generation:
                return
            if failed:
                self._failure_count += 1
                self._last_failure = time.time()
                if self._state == "HALF_OPEN" or self._failure_count >= self.failure_threshold:
                    self._opened_at = time.monotonic()
                    self._transition("OPEN")
            elif failed is False:
                self._failure_count = 0
                if self._state == "HALF_OPEN":
                    self._transition("CLOSED")
            elif self._state == "HALF_OPEN":
                # Release an inconclusive probe so the next request can take it.
                self._transition("OPEN")

    def get_status(self) -> dict:
        with self._lock:
            return {
                "source": self.source_name,
                "state": self._state,
                "failure_count": self._failure_count,
                "last_failure": self._last_failure,
            }

    def blocks_retry(self) -> bool:
        with self._lock:
            return self._state == "HALF_OPEN" or (
                self._state == "OPEN" and time.monotonic() - self._opened_at < self.recovery_timeout
            )
