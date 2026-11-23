"""How long to wait before trying an upstream again."""

import random
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3  # per target, including the first try
    base_seconds: float = 0.2
    cap_seconds: float = 2.0


def backoff_delay(
    policy: RetryPolicy, attempt: int, rand: Callable[[], float] = random.random
) -> float:
    """Delay before the next try, after ``attempt`` failed tries ("full jitter").

    The ceiling doubles each time (0.2 s, 0.4 s, 0.8 s, ...) up to ``cap_seconds``, and the actual
    wait is a random point below it. Randomness spreads out retries from many clients that failed
    at the same moment, so they don't hit a recovering upstream all at once.
    """
    ceiling = min(policy.cap_seconds, policy.base_seconds * 2.0 ** (attempt - 1))
    return rand() * ceiling
