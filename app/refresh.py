from __future__ import annotations

import math
import time
from collections.abc import Callable
from datetime import timedelta

# A provider may ask us to back off for at most one hour. Anything longer is
# unnecessary for this product and would make a stale cache last too long.
MAX_RETRY_AFTER_SECONDS = 3600.0


class RefreshSchedule:
    """Monotonic, single-process refresh budget for one provider."""

    def __init__(
        self,
        interval: timedelta,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if interval.total_seconds() <= 0:
            raise ValueError("Refresh interval must be positive")
        self.interval_seconds = interval.total_seconds()
        self._monotonic = monotonic
        self._next_attempt_at: float | None = None

    def due(self) -> bool:
        return self._next_attempt_at is None or self._monotonic() >= self._next_attempt_at

    def note_attempt(self) -> None:
        self._next_attempt_at = self._monotonic() + self.interval_seconds

    def defer(self, seconds: float) -> None:
        """Move the next attempt later, but never beyond the bounded backoff.

        Invalid non-finite values are ignored. They must never be able to turn
        the monotonic deadline into NaN, which compares false forever.
        """
        if not math.isfinite(seconds):
            return
        retry_at = self._monotonic() + min(max(seconds, 0.0), MAX_RETRY_AFTER_SECONDS)
        if not math.isfinite(retry_at):
            return
        if self._next_attempt_at is None:
            self._next_attempt_at = retry_at
        else:
            self._next_attempt_at = max(self._next_attempt_at, retry_at)

    def seconds_until_due(self) -> float:
        if self._next_attempt_at is None:
            return 0.0
        return max(self._next_attempt_at - self._monotonic(), 0.0)
