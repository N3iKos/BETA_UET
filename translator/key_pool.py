"""
key_pool.py — UniversalKeyPool: single thread-safe key pool for all scheduler modes.

Rules:
  - active:    key is available, TPD not exhausted
  - cooldown:  key hit rate limit; available again after cooldown_until
  - exhausted: TPD/RPD exhausted; not available until manually reset

Worker flow:
  1. call pool.wait_for_key()          → blocks until a key is available
  2. use key_state.key to make request
  3. call record_success / record_rate_limit / record_503 / record_error
"""

from __future__ import annotations

import threading
import time
from typing import Iterator

from .config import (
    DEFAULT_TPD,
    MODEL_TPD,
    RETRY_DELAY_503_PENALTY,
)
from .models import KeyState, KeyStatus


class UniversalKeyPool:
    """
    Thread-safe key pool. One pool instance shared by all workers.

    Design decisions:
      - Keys are NOT pinned to workers — any worker can use any key.
      - Worker count is fully independent of key count.
      - 503 adds a short cooldown penalty (not exhaustion).
      - TPD exhausted keys are disabled for the session.
      - wait_for_key() blocks and returns the best available key.
    """

    def __init__(
        self,
        keys:      list[str],
        model:     str = "",
        tpd_limit: int | None = None,
    ) -> None:
        self._lock   = threading.Lock()
        self._event  = threading.Event()   # signalled when a key becomes available
        tpd = tpd_limit or MODEL_TPD.get(model, DEFAULT_TPD)

        self._states: dict[str, KeyState] = {
            k: KeyState(key=k, tpd_limit=tpd)
            for k in keys
        }

    # ── Public interface ──────────────────────────────────────────────────────

    def wait_for_key(self, timeout: float = 600.0) -> KeyState:
        """
        Block until a key is available, then return it.
        Raises RuntimeError if all keys are exhausted.
        Raises TimeoutError if no key becomes available within `timeout` seconds.
        """
        deadline = time.time() + timeout

        while True:
            with self._lock:
                self._refresh_cooldowns()

                # Permanently exhausted — no point waiting
                if self._all_exhausted():
                    raise RuntimeError(
                        "All API keys exhausted (TPD/RPD limit reached). "
                        "Add more keys or wait until tomorrow."
                    )

                ks = self._best_active_key()
                if ks is not None:
                    ks.last_used = time.time()
                    self._event.clear()
                    return ks

                # Calculate wait time for soonest cooldown
                wait = self._soonest_cooldown_wait()

            # Wait for either the event (key freed) or the cooldown timer
            remaining = deadline - time.time()
            if remaining <= 0:
                raise TimeoutError("No API key became available within timeout.")

            wait_for = min(wait, remaining, 2.0)
            self._event.wait(timeout=wait_for)

    def record_success(
        self,
        key:     str,
        tokens:  int,
        headers: dict | None = None,
    ) -> None:
        with self._lock:
            ks = self._states.get(key)
            if ks is None:
                return
            ks.tpd_used       += tokens
            ks.requests_ok    += 1
            ks.last_error_type = None

            # ── Update limits from response headers (universal) ───────────────
            # Read RPD remaining — try both Cerebras and Groq header names
            if headers:
                rpd_rem = self._read_header_int(headers, [
                    "x-ratelimit-remaining-requests-day",   # Cerebras
                    "x-ratelimit-remaining-requests",        # Groq
                ])
                if rpd_rem >= 0:
                    ks.rpd_remaining = rpd_rem

                # Cerebras: also read TPM reset time for smarter cooldown
                tpm_reset = self._read_header_int(headers, [
                    "x-ratelimit-reset-tokens-minute",       # Cerebras (seconds)
                ])
                if tpm_reset > 0:
                    ks.tpm_reset_in = tpm_reset

            # Auto-exhaust if near TPD ceiling
            if ks.tpd_exhausted:
                ks.status = "exhausted"
                self._log_exhausted(ks)
                return

            # Auto-exhaust if RPD is zero (header-based, more reliable than 429 parse)
            if ks.rpd_remaining == 0:
                ks.status = "exhausted"
                self._log_exhausted(ks, reason="RPD 0")

    def record_rate_limit(
        self,
        key:      str,
        delay:    int,
        is_tpd:   bool = False,
        is_rpd:   bool = False,
        headers:  dict | None = None,
    ) -> None:
        with self._lock:
            ks = self._states.get(key)
            if ks is None:
                return
            ks.requests_fail   += 1

            # ── Classify the 429 ─────────────────────────────────────────────
            # Priority: header-based detection > caller hint
            # RPD exhausted  → permanently exhausted for today
            # TPD exhausted  → permanently exhausted for today
            # TPM rate limit → temporary cooldown

            # Check headers first (most reliable)
            if headers:
                rpd_rem = self._read_header_int(headers, [
                    "x-ratelimit-remaining-requests-day",
                    "x-ratelimit-remaining-requests",
                ])
                if rpd_rem == 0:
                    is_rpd = True

                # Use header reset time for more accurate cooldown
                tpm_reset = self._read_header_int(headers, [
                    "x-ratelimit-reset-tokens-minute",
                ])
                if tpm_reset > 0 and not is_tpd and not is_rpd:
                    delay = max(delay, tpm_reset + 1)

            if is_tpd or is_rpd:
                reason = "RPD 429" if is_rpd else "TPD 429"
                ks.last_error_type = "rpd" if is_rpd else "tpd"
                ks.status          = "exhausted"
                self._log_exhausted(ks, reason=reason)
            else:
                ks.last_error_type = "rate_limit"
                ks.status          = "cooldown"
                ks.cooldown_until  = time.time() + delay
                active = self._count_active()
                print(
                    f"\n  \033[93m[POOL]\033[0m "
                    f"Key ...{ks.key[-4:]} cooldown {delay}s "
                    f"(active keys: {active})"
                )
        self._event.set()   # wake waiters so they re-evaluate

    def record_503(self, key: str) -> None:
        """Short penalty cooldown — not treated as TPD exhaustion."""
        with self._lock:
            ks = self._states.get(key)
            if ks is None:
                return
            ks.requests_fail   += 1
            ks.last_error_type  = "503"
            ks.status           = "cooldown"
            ks.cooldown_until   = time.time() + RETRY_DELAY_503_PENALTY
        self._event.set()

    def record_error(self, key: str, latency: float = 0.0) -> None:
        """Non-rate-limit error — keep key active, just track the failure."""
        with self._lock:
            ks = self._states.get(key)
            if ks is None:
                return
            ks.requests_fail   += 1
            ks.total_latency   += latency
            ks.last_error_type  = "error"

    def record_latency(self, key: str, latency: float) -> None:
        with self._lock:
            ks = self._states.get(key)
            if ks:
                ks.total_latency += latency

    def all_keys(self) -> list[str]:
        return list(self._states.keys())

    def total_tokens_consumed(self) -> int:
        """Return sum of tpd_used across all keys — total tokens consumed this session."""
        with self._lock:
            return sum(ks.tpd_used for ks in self._states.values())

    def active_count(self) -> int:
        with self._lock:
            self._refresh_cooldowns()
            return self._count_active()

    def status_summary(self) -> str:
        with self._lock:
            lines = []
            for ks in self._states.values():
                pct  = ks.tpd_used / ks.tpd_limit * 100 if ks.tpd_limit else 0
                stat = ks.status.upper()
                avg  = f"{ks.avg_latency:.1f}s" if ks.avg_latency > 0 else "-"
                lines.append(
                    f"  ...{ks.key[-4:]}  {stat:<10}  "
                    f"TPD {ks.tpd_used:>7,}/{ks.tpd_limit:>7,}  ({pct:.1f}%)  "
                    f"ok:{ks.requests_ok}  fail:{ks.requests_fail}  lat:{avg}"
                )
            return "\n".join(lines)

    def iter_states(self) -> Iterator[KeyState]:
        with self._lock:
            yield from self._states.values()

    def force_refresh_key(self, key: str) -> None:
        """
        Force-refresh cooldown status for a specific key.
        Called by DedicatedKeyExecutor to fix cooldown-0s loop in parallel mode.
        _refresh_cooldowns only runs inside wait_for_key() which is NOT called
        in parallel/dedicated mode — so we need this explicit trigger.
        """
        with self._lock:
            ks = self._states.get(key)
            if ks and ks.status == "cooldown":
                if time.time() >= ks.cooldown_until:
                    ks.status = "active"
                    self._event.set()

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _refresh_cooldowns(self) -> None:
        """Promote expired cooldown keys back to active. Must hold lock."""
        now = time.time()
        freed = False
        for ks in self._states.values():
            if ks.status == "cooldown" and now >= ks.cooldown_until:
                ks.status = "active"
                freed = True
        if freed:
            self._event.set()

    def _read_header_int(self, headers: dict, keys: list[str]) -> int:
        """
        Read first matching header as int. Returns -1 if not found or invalid.
        Handles both string and numeric header values.
        """
        for k in keys:
            v = headers.get(k) or headers.get(k.lower()) or ""
            v = str(v).strip().replace(",", "")
            if v.isdigit():
                return int(v)
            try:
                return int(float(v))
            except (ValueError, TypeError):
                continue
        return -1

    def _best_active_key(self) -> KeyState | None:
        """Return active key with lowest TPD usage. Must hold lock."""
        candidates = [
            ks for ks in self._states.values()
            if ks.status == "active"
            and not ks.tpd_exhausted
            and ks.rpd_remaining > 0
        ]
        if not candidates:
            return None
        # Primary sort: lowest tpd_used (spread load evenly across keys)
        # Secondary sort: lowest avg_latency (prefer faster keys when tied)
        return min(candidates, key=lambda k: (k.tpd_used, k.avg_latency))

    def _count_active(self) -> int:
        return sum(
            1 for ks in self._states.values()
            if ks.status == "active" and not ks.tpd_exhausted
        )

    def _all_exhausted(self) -> bool:
        """
        True only if every key is permanently exhausted (TPD/RPD hit).
        Keys on temporary cooldown are NOT exhausted — they'll recover.
        """
        return all(
            ks.status == "exhausted"
            for ks in self._states.values()
        )

    def _all_unavailable(self) -> bool:
        """True if every key is either exhausted or on cooldown."""
        return all(
            ks.status in ("exhausted", "cooldown")
            for ks in self._states.values()
        )

    def _soonest_cooldown_wait(self) -> float:
        """Seconds until the next cooldown expires. Must hold lock."""
        cooldown_keys = [
            ks for ks in self._states.values()
            if ks.status == "cooldown"
        ]
        if not cooldown_keys:
            return 2.0
        soonest = min(ks.cooldown_until for ks in cooldown_keys)
        return max(0.1, soonest - time.time())

    def _log_exhausted(self, ks: KeyState, reason: str = "TPD 95%") -> None:
        print(
            f"\n  \033[91m[POOL]\033[0m "
            f"Key ...{ks.key[-4:]} exhausted "
            f"({ks.tpd_used:,}/{ks.tpd_limit:,} tokens, {reason}) — disabled."
        )
