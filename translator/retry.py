"""
retry.py — RetryExecutor + DedicatedKeyExecutor.

RetryExecutor (unchanged):
  Shared-pool executor for sequence / adaptive modes.
  Calls pool.wait_for_key() on every attempt.

DedicatedKeyExecutor (v3.2):
  Key-pinned executor for partitioned parallel mode.
  Never calls pool.wait_for_key().
  On cooldown → sleeps in-place, other workers unaffected.
  On TPD exhausted → returns None, worker stops cleanly.

Both expose provider() so the scheduler can build DedicatedKeyExecutors.
"""

from __future__ import annotations

import time

from .config import FAIL_MARKER, RETRY_DELAY_503, RETRY_DELAY_ERR
from .key_pool import UniversalKeyPool
from .models import JobConfig, KeyState, ProviderError
from .providers import BaseProvider
from .ui import log_err, log_fail, log_warn, countdown

# Max cooldown a dedicated worker will sleep inline.
# Longer cooldowns → worker exits immediately (key stays in pool as cooldown,
# next wave will skip it; other keys continue uninterrupted).
MAX_INLINE_COOLDOWN = 10   # seconds — worker exits if cooldown longer than this


def _call_generate(
    provider: BaseProvider,
    job:      JobConfig,
    key:      str,
    model:    str,
    prompt:   str,
) -> tuple[str, int, dict]:
    """
    Call provider.generate() with the correct parameters for each provider type.
    Cerebras gets response_format and max_completion_tokens.
    Groq / Gemini get only temperature + reasoning_effort (their standard interface).
    """
    from .providers import CerebrasProvider

    if isinstance(provider, CerebrasProvider):
        # Build response_format from JSON input block if prompt_format is json
        response_format = None
        if job.prompt_format == "json":
            import re as _re, json as _json
            row_nums: list[int] = []
            # JSON input block is always on one line after "Input:\n"
            m = _re.search(r'Input:\n(\{.+?\})\n\nOutput:', prompt, _re.DOTALL)
            if m:
                try:
                    obj      = _json.loads(m.group(1))
                    row_nums = sorted(int(k) for k in obj.keys() if str(k).isdigit())
                except Exception:
                    pass
            if row_nums:
                from .parser import build_json_schema
                response_format = {
                    "type": "json_schema",
                    "json_schema": {
                        "name":   "translation",
                        "strict": True,
                        "schema": build_json_schema(row_nums),
                    }
                }

        return provider.generate(
            api_key               = key,
            model                 = model,
            prompt                = prompt,
            temperature           = job.temperature,
            reasoning_effort      = job.reasoning_effort,
            response_format       = response_format,
            max_completion_tokens = job.max_completion_tokens,
        )

    # Non-Cerebras providers (Groq, Gemini) — standard interface only
    return provider.generate(
        api_key          = key,
        model            = model,
        prompt           = prompt,
        temperature      = job.temperature,
        reasoning_effort = job.reasoning_effort,
    )


# ── Shared-pool executor (sequence / adaptive) ────────────────────────────────

class RetryExecutor:
    """
    Executes one LLM request using the shared key pool.
    Used by: sequence mode, adaptive mode.
    """

    def __init__(
        self,
        pool:     UniversalKeyPool,
        provider: BaseProvider,
        job:      JobConfig,
    ) -> None:
        self._pool     = pool
        self._provider = provider
        self._job      = job

    def provider(self) -> BaseProvider:
        """Expose provider so scheduler can build DedicatedKeyExecutors."""
        return self._provider

    def execute(
        self,
        prompt:           str,
        label:            str  = "",
        use_repair_model: bool = False,
    ) -> str | None:
        model       = (self._job.effective_repair_model()
                       if use_repair_model else self._job.model)
        infinite    = self._job.retry_mode == "infinite"
        max_att     = self._job.max_attempts
        srv_delay   = self._job.retry_delay_503
        err_delay   = self._job.retry_delay_err
        temperature = self._job.temperature
        attempt     = 0

        while True:
            attempt += 1
            if not infinite and attempt > max_att:
                break

            try:
                key_state = self._pool.wait_for_key()
            except (RuntimeError, TimeoutError) as e:
                log_fail(f"[{label}] {e}")
                return None

            key = key_state.key
            t0  = time.time()
            try:
                content, tokens, headers = _call_generate(
                    self._provider, self._job, key, model, prompt
                )
                latency = time.time() - t0
                self._pool.record_success(key, tokens, headers)
                self._pool.record_latency(key, latency)
                return content

            except ProviderError as e:
                latency     = time.time() - t0
                attempt_str = (f"attempt {attempt}"
                               if not infinite else f"attempt {attempt}/∞")
                if e.is_rate_limit:
                    self._pool.record_rate_limit(
                        key, e.retry_delay,
                        is_tpd=e.is_tpd,
                        headers=e.headers,
                    )
                    ks_after = None
                    for ks_ in self._pool.iter_states():
                        if ks_.key == key:
                            ks_after = ks_
                            break
                    exhausted = ks_after and ks_after.status == "exhausted"
                    log_warn(
                        f"[{label}] {attempt_str}: key ...{key[-4:]} "
                        f"{'exhausted (RPD/TPD)' if exhausted else f'rate limit {e.retry_delay}s'} "
                        f"— switching key"
                    )
                    continue
                elif e.status_code == 503:
                    self._pool.record_503(key)
                    log_warn(f"[{label}] {attempt_str}: 503 — waiting {srv_delay}s")
                    countdown(srv_delay, "503 retry")
                else:
                    self._pool.record_error(key, latency)
                    log_err(f"[{label}] {attempt_str}: {e}")
                    countdown(err_delay, "Error retry")

            except Exception as e:
                latency = time.time() - t0
                self._pool.record_error(key, latency)
                attempt_str = (f"attempt {attempt}"
                               if not infinite else f"attempt {attempt}/∞")
                log_err(f"[{label}] {attempt_str}: unexpected: {e}")
                countdown(err_delay, "Error retry")

        log_fail(f"[{label}] failed after {attempt - 1} attempts.")
        return None


# ── Dedicated-key executor (partitioned parallel mode) ────────────────────────

class DedicatedKeyExecutor:
    """
    Key-pinned executor. Never calls pool.wait_for_key().

    Cooldown handling:
      429 rate-limit → sleep cooldown_delay in this worker only
      TPD exhausted  → return None (worker stops)
      503            → sleep RETRY_DELAY_503, retry same key
      other error    → sleep retry_delay_err, retry same key

    Pool still receives all record_* calls for stats accuracy.
    Contention: ZERO — no shared lock competition with other workers.
    """

    def __init__(
        self,
        pool:     UniversalKeyPool,
        provider: BaseProvider,
        job:      JobConfig,
        key:      str,
    ) -> None:
        self._pool     = pool
        self._provider = provider
        self._job      = job
        self._key      = key

    def key_state(self) -> KeyState:
        for ks in self._pool.iter_states():
            if ks.key == self._key:
                return ks
        raise RuntimeError(f"Key ...{self._key[-4:]} not found in pool")

    def provider(self) -> BaseProvider:
        return self._provider

    def execute(
        self,
        prompt:           str,
        label:            str  = "",
        use_repair_model: bool = False,
    ) -> str | None:
        model       = (self._job.effective_repair_model()
                       if use_repair_model else self._job.model)
        infinite    = self._job.retry_mode == "infinite"
        max_att     = self._job.max_attempts
        srv_delay   = self._job.retry_delay_503
        err_delay   = self._job.retry_delay_err
        temperature = self._job.temperature
        key         = self._key
        key_tag     = f"...{key[-4:]}"
        attempt     = 0

        while True:
            attempt += 1
            if not infinite and attempt > max_att:
                break

            ks = self.key_state()

            if ks.status == "exhausted":
                log_fail(
                    f"[{label}] key {key_tag} exhausted "
                    f"({ks.tpd_used:,}/{ks.tpd_limit:,} tokens) — worker stopping"
                )
                return None

            if ks.status == "cooldown":
                # Force-refresh first — in parallel mode _refresh_cooldowns
                # never runs automatically, causing the cooldown-0s loop bug
                self._pool.force_refresh_key(key)
                ks = self.key_state()   # re-read after potential refresh

                if ks.status == "cooldown":
                    wait = ks.cooldown_until - time.time()
                    if wait <= 0:
                        # Cooldown expired but pool hasn't refreshed yet
                        # Force active directly to break the loop
                        self._pool.force_refresh_key(key)
                        continue
                    if wait > MAX_INLINE_COOLDOWN:
                        log_warn(
                            f"[{label}] key {key_tag} cooldown {wait:.0f}s "
                            f"(>{MAX_INLINE_COOLDOWN}s) — worker exiting, "
                            f"other keys unaffected"
                        )
                        return None
                    log_warn(
                        f"[{label}] key {key_tag} cooldown "
                        f"{wait:.0f}s — pausing briefly"
                    )
                    countdown(int(wait) + 1, f"Key {key_tag} cooldown")
                continue

            t0 = time.time()
            try:
                content, tokens, headers = _call_generate(
                    self._provider, self._job, key, model, prompt
                )
                latency = time.time() - t0
                self._pool.record_success(key, tokens, headers)
                self._pool.record_latency(key, latency)
                return content

            except ProviderError as e:
                latency     = time.time() - t0
                attempt_str = (f"attempt {attempt}"
                               if not infinite else f"attempt {attempt}/∞")

                if e.is_rate_limit:
                    # Pass headers so pool can do header-based RPD/TPM detection
                    self._pool.record_rate_limit(
                        key, e.retry_delay,
                        is_tpd=e.is_tpd,
                        headers=e.headers,
                    )
                    # Re-read key state after pool update
                    ks_after = self.key_state()
                    if ks_after.status == "exhausted":
                        log_warn(
                            f"[{label}] {attempt_str}: key {key_tag} "
                            f"exhausted (RPD/TPD) — worker stopping"
                        )
                        return None
                    if e.retry_delay > MAX_INLINE_COOLDOWN:
                        log_warn(
                            f"[{label}] {attempt_str}: key {key_tag} "
                            f"rate limit {e.retry_delay}s "
                            f"(>{MAX_INLINE_COOLDOWN}s) — worker exiting, "
                            f"other keys continue"
                        )
                        return None
                    log_warn(
                        f"[{label}] {attempt_str}: key {key_tag} "
                        f"rate limit {e.retry_delay}s — pausing briefly"
                    )
                    countdown(e.retry_delay, "Rate limit")
                    continue

                elif e.status_code == 503:
                    self._pool.record_503(key)
                    log_warn(f"[{label}] {attempt_str}: 503 — waiting {srv_delay}s")
                    countdown(srv_delay, "503 retry")

                else:
                    self._pool.record_error(key, latency)
                    log_err(f"[{label}] {attempt_str}: {e}")
                    countdown(err_delay, "Error retry")

            except Exception as e:
                latency = time.time() - t0
                self._pool.record_error(key, latency)
                attempt_str = (f"attempt {attempt}"
                               if not infinite else f"attempt {attempt}/∞")
                log_err(f"[{label}] {attempt_str}: unexpected: {e}")
                countdown(err_delay, "Error retry")

        log_fail(f"[{label}] key {key_tag} failed after {attempt - 1} attempts.")
        return None
