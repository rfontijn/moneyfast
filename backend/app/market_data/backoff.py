"""Reconnect delay policy: exponential backoff with jitter and a cap."""

import random
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class BackoffPolicy:
    initial_delay: float = 1.0
    max_delay: float = 60.0
    multiplier: float = 2.0

    def __post_init__(self) -> None:
        if self.initial_delay <= 0 or self.max_delay < self.initial_delay or self.multiplier < 1:
            raise ValueError("invalid backoff policy")


class ExponentialBackoff:
    """Equal-jitter backoff: each delay lies in [base / 2, base], base = capped exponent.

    The lower bound guarantees a minimum pause, so a server that drops every
    connection immediately cannot cause a rapid reconnect loop.
    """

    def __init__(
        self, policy: BackoffPolicy, random_fn: Callable[[], float] = random.random
    ) -> None:
        self._policy = policy
        self._random = random_fn
        self.attempt = 0

    def next_delay(self) -> float:
        base = min(
            self._policy.max_delay,
            self._policy.initial_delay * self._policy.multiplier**self.attempt,
        )
        self.attempt += 1
        return base / 2 + base / 2 * self._random()

    def reset(self) -> None:
        self.attempt = 0
