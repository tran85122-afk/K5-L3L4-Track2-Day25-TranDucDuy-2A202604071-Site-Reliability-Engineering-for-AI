"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # serve from the small model when main-large is down
    "max_attempts": 3,               # total tries per model (1 = no retry); 3 = up to 2 retries
    "request_timeout_s": 10.0,       # per provider call
    "max_inflight": 15,              # 6 decode slots + k=9 queued: (9/6)*0.368s + first token < 800 ms (C/D)
    "tenant_rate_per_s": 10.0,       # > shop's 8 req/s (chaos), noisy 10 + shop 5 <= ~16 req/s capacity (C)
    "tenant_burst": 10,              # absorbs shop's Poisson clumps; a noisy dump of 10 waits ~0.6 s (C)
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 2.0,          # how long the breaker stays open (B)
}

# --------------------------------------------------------------------------
# Retry envelope for B1 (kept out of CONFIG because the lab tunes CONFIG).
# base doubles each attempt, full jitter spreads retries over [0, ceiling],
# and the cap stops any single retry from dominating the TTFT SLO (Part A).
# --------------------------------------------------------------------------
_BACKOFF_BASE_S = 0.1    # ceiling for the first retry
_BACKOFF_CAP_S = 2.0     # hard ceiling for any single retry's wait

# Latency guard for C2. None = shed on inflight only. Set it to your measured
# TTFT SLO (ms) so the gateway fails fast when it is already missing the SLO.
_SHED_P95_TTFT_MS: float | None = None


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    `retry_after_s` is the provider's `retry-after` header when it sent a 429,
    else None. TODO: exponential backoff with full jitter, honour retry-after,
    and cap the delay so a retry never blows the TTFT SLO on its own.
    """
    if attempt < 1:
        attempt = 1

    # Full jitter (AWS-style): uniform in [0, ceiling] so retries from many
    # clients spread out instead of re-synchronising into a fresh spike.
    ceiling = min(_BACKOFF_CAP_S, _BACKOFF_BASE_S * (2 ** (attempt - 1)))
    delay = rng.uniform(0.0, ceiling)

    # Honour retry-after (sent with a 429) but never above the cap: obeying a
    # large retry-after verbatim would blow the TTFT SLO on this request alone.
    if retry_after_s is not None and retry_after_s > 0.0:
        hinted = min(retry_after_s, _BACKOFF_CAP_S)
        delay = min(_BACKOFF_CAP_S, hinted + rng.uniform(0.0, _BACKOFF_BASE_S))

    return delay


def is_retryable(status: int) -> bool:
    """Which provider statuses are worth retrying? TODO: decide and justify."""
    # 408 (timeout) and 5xx are transient server / gateway faults a retry can
    # get through. 429 is NOT retried: the provider's retry-after is >= 1 s, so
    # a request that waits it out already misses the 800 ms TTFT SLO, and
    # retrying sooner just collects more 429s and trips the breaker
    # (measured in results/b3-*). 4xx client errors (400/401/403/404/422) are
    # deterministic: retrying them only burns the error budget and amplifies load.
    if status == 408:
        return True
    return 500 <= status <= 599


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """TODO: closed -> open after N consecutive failures -> half-open after
    `reset_s` (let one probe through) -> closed on success / open on failure.
    The starter never opens, so every request keeps hammering a dead model."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"          # "closed" | "open" | "half-open"
        self._failures = 0             # consecutive failures while closed
        self._opened_at = 0.0          # monotonic time the breaker last opened
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            if self.state == "open":
                # Stay open until the cooldown elapses, then let ONE probe
                # through (half-open). Everyone else is rejected meanwhile.
                if now() - self._opened_at >= self.reset_s:
                    self.state = "half-open"
                    return True
                return False
            if self.state == "half-open":
                # A probe is already in flight; hold the rest back.
                return False
            return True  # closed

    def record(self, success: bool) -> None:
        with self._lock:
            if self.state == "open":
                # Results from calls admitted before the breaker opened (or the
                # probe's own later retries) arrive late. Ignore them: a late
                # failure must not push the cooldown back, and a late success
                # must not skip the half-open probe.
                return
            if success:
                # Any success closes the breaker and clears the failure run.
                self._failures = 0
                self.state = "closed"
            elif self.state == "half-open":
                # The probe failed: reopen and restart the cooldown timer.
                self.state = "open"
                self._opened_at = now()
            else:
                self._failures += 1
                if self._failures >= self.failure_threshold:
                    self.state = "open"
                    self._opened_at = now()


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant. The starter allows everything.
    TODO: refill `rate_per_s` tokens per second up to `burst`; take one per
    request; must be thread-safe (the gateway is multi-threaded)."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.lock = threading.Lock()
        self._tokens = float(burst)    # start full so a fresh tenant may burst
        self._last = now()             # last refill timestamp (monotonic)

    def allow(self) -> bool:
        with self.lock:
            t = now()
            # Lazy refill: credit the tokens that accrued since the last call,
            # clamped to capacity, then try to spend one.
            self._tokens = min(
                float(self.burst),
                self._tokens + (t - self._last) * self.rate_per_s,
            )
            self._last = t
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Called before a request is admitted. Return True to answer 503 now
    (fast failure) instead of queueing a request that will miss the SLO anyway.
    `inflight` = requests currently inside the gateway; `recent_p95_ttft_ms` =
    p95 TTFT of the last ~50 completed requests (None until enough data).
    TODO: shed on CONFIG["max_inflight"] and/or on latency."""
    # Hard concurrency cap: beyond this many in-flight requests a new one would
    # only queue and miss its SLO, so fail it fast with a 503.
    if inflight >= CONFIG["max_inflight"]:
        return True

    # Latency guard (opt-in): if recent p95 TTFT is already past the SLO the
    # gateway is overloaded; shedding lets the queue drain instead of growing.
    # The p95 window only refreshes when a request completes, so with nothing
    # in flight it is stale history, not current load: admit the request so the
    # window can recover. Without this the guard latches and sheds forever.
    if (
        _SHED_P95_TTFT_MS is not None
        and inflight > 0
        and recent_p95_ttft_ms is not None
        and recent_p95_ttft_ms > _SHED_P95_TTFT_MS
    ):
        return True

    return False


def now() -> float:
    return time.monotonic()
