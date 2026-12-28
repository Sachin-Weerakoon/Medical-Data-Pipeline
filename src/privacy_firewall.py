"""Composition/differencing-attack firewall for count-only clinical queries.

Tracks query shapes per principal in bounded time windows and, in ``hardened``
mode, returns deterministic bucketed counts plus bounded sticky noise so that
repeating or slightly varying a query cannot be averaged to recover small cells.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import threading
import time
from collections import deque
from dataclasses import dataclass

from src.queries import K_ANONYMITY_THRESHOLD, SuppressedResultError

VALID_MODES = frozenset({"strict", "hardened"})
DEFAULT_BUCKET_SIZE = 5
DEFAULT_STICKY_NOISE_BOUND = 2


def canonical_shape(endpoint: str, params: dict[str, str]) -> str:
    """Canonicalize a query shape without embedding any free-text patient values."""
    normalized: list[str] = []
    for key in sorted(params):
        value = str(params[key]).strip()
        if not value:
            continue
        if key == "gt":
            try:
                value = format(float(value), ".12g")
            except ValueError:
                pass
        else:
            value = value.lower()
        normalized.append(f"{key.lower()}={value}")
    return endpoint.strip().lower() + ("?" + "&".join(normalized) if normalized else "")


def shape_hmac(key: bytes, canonical: str) -> str:
    """Domain-separated HMAC of a canonical query shape (no plaintext shape in logs)."""
    return hmac.new(key, f"shape:{canonical}".encode("utf-8"), hashlib.sha256).hexdigest()


def principal_hmac(key: bytes, principal_id: str) -> str:
    """Domain-separated, truncated HMAC of a principal identifier (no raw IP/key stored)."""
    return hmac.new(key, f"principal:{principal_id}".encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def sticky_noise(
    key: bytes,
    shape_token: str,
    day_bucket: str,
    bound: int = DEFAULT_STICKY_NOISE_BOUND,
) -> int:
    """Deterministic bounded noise in [-bound, +bound] for the same query/day."""
    digest = hmac.new(
        key,
        f"noise:{day_bucket}:{shape_token}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return (int.from_bytes(digest[:8], "big") % (2 * bound + 1)) - bound


def bucket_count(
    raw_count: int,
    *,
    k: int = K_ANONYMITY_THRESHOLD,
    bucket_size: int = DEFAULT_BUCKET_SIZE,
    noise: int = 0,
) -> int:
    """Suppress counts < k; otherwise round to a >= k multiple of bucket_size."""
    if raw_count < k:
        raise SuppressedResultError(k)
    minimum = ((k + bucket_size - 1) // bucket_size) * bucket_size
    adjusted = max(0, int(raw_count) + int(noise))
    rounded = ((adjusted + bucket_size // 2) // bucket_size) * bucket_size
    return max(minimum, rounded)


@dataclass(frozen=True)
class FirewallDecision:
    allowed: bool
    principal_token: str
    shape_token: str
    reason: str
    retry_after: int | None = None


class QueryFirewall:
    """Thread-safe in-memory per-principal budget and distinct-shape guard."""

    def __init__(
        self,
        key: bytes,
        *,
        mode: str = "strict",
        budget_per_minute: int = 60,
        max_distinct_shapes: int = 30,
        window_seconds: float = 60.0,
    ) -> None:
        if mode not in VALID_MODES:
            raise ValueError(f"PRIVACY_MODE must be one of {sorted(VALID_MODES)}")
        if budget_per_minute < 0 or max_distinct_shapes < 0:
            raise ValueError("Firewall limits must be non-negative")
        self._key = key
        self.mode = mode
        self.budget_per_minute = budget_per_minute
        self.max_distinct_shapes = max_distinct_shapes
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._shapes: dict[str, deque[tuple[float, str]]] = {}
        self._lock = threading.Lock()

    def check(self, principal_id: str, canonical: str, *, now: float | None = None) -> FirewallDecision:
        now = time.monotonic() if now is None else now
        principal_token = principal_hmac(self._key, principal_id)
        shape_token = shape_hmac(self._key, canonical)
        cutoff = now - self.window_seconds

        with self._lock:
            hits = self._hits.setdefault(principal_token, deque())
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if self.budget_per_minute and len(hits) >= self.budget_per_minute:
                retry_after = max(1, math.ceil(hits[0] + self.window_seconds - now))
                return FirewallDecision(
                    False, principal_token, shape_token, "budget_exceeded", retry_after
                )

            shapes = self._shapes.setdefault(principal_token, deque())
            while shapes and shapes[0][0] <= cutoff:
                shapes.popleft()
            active_tokens = {token for _, token in shapes}
            if self.max_distinct_shapes and shape_token not in active_tokens:
                if len(active_tokens) >= self.max_distinct_shapes:
                    retry_after = max(1, math.ceil(shapes[0][0] + self.window_seconds - now))
                    return FirewallDecision(
                        False, principal_token, shape_token, "distinct_shape_limit", retry_after
                    )
                shapes.append((now, shape_token))
            hits.append(now)

        return FirewallDecision(True, principal_token, shape_token, "allowed")

    def count_for_decision(
        self,
        raw_count: int,
        shape_token: str,
        *,
        day_bucket: str,
    ) -> tuple[int, bool]:
        """Apply response policy: exact count in strict mode, bucketed+sticky in hardened."""
        if raw_count < K_ANONYMITY_THRESHOLD:
            raise SuppressedResultError(K_ANONYMITY_THRESHOLD)
        if self.mode == "strict":
            return int(raw_count), False
        noise = sticky_noise(self._key, shape_token, day_bucket)
        return (
            bucket_count(raw_count, noise=noise),
            True,
        )
