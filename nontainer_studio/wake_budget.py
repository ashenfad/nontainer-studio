"""Rolling limits for host-selected sessions. Independent of workspace history."""

import math
import time
from dataclasses import dataclass

DAY = 24 * 60 * 60


def now() -> float:
    return time.time()


@dataclass
class ScheduledWakeBudget:
    """One timestamp per automatic scheduled turn, including fresh retries.

    The owning session serializes turns. Keep an immutable snapshot for readers
    and publish it only after the registry has saved the reservation.
    """

    limit: int
    starts: tuple[float, ...] = ()
    shared: bool = False
    """Also debit the ordinary allowance replenished by human messages."""

    def __post_init__(self):
        if type(self.limit) is not int or self.limit < 1:
            raise ValueError("Scheduled wake limits must be positive integers")
        if not all(
            isinstance(t, (int, float)) and math.isfinite(t) for t in self.starts
        ):
            raise ValueError("Invalid scheduled wake history")

    def retry_at(self) -> float | None:
        # A host can lower its limit while old starts are still outstanding.
        starts = self.starts
        if len(starts) >= self.limit:
            ready = starts[-self.limit] + DAY
            if ready > now():
                return ready
        return None

    def reserve(self) -> tuple[float, ...]:
        """Compute the next durable state. Must be saved before starting work."""
        at = now()
        recent = [t for t in self.starts if t > at - DAY]
        if len(recent) >= self.limit:
            raise RuntimeError("Scheduled wake budget exhausted")
        return tuple(sorted([*recent, at]))

    def status(self) -> dict:
        at = now()
        recent = [t for t in self.starts if t > at - DAY]
        return {
            "limit": self.limit,
            "remaining": max(0, self.limit - len(recent)),
            "next_eligible_at": recent[-self.limit] + DAY
            if len(recent) >= self.limit
            else None,
        }
