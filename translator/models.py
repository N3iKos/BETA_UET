"""
models.py — Core dataclasses. No logic, no imports from sibling modules.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


# ── Key state ─────────────────────────────────────────────────────────────────

KeyStatus = Literal["active", "cooldown", "exhausted"]


@dataclass
class KeyState:
    key:             str
    tpd_limit:       int
    status:          KeyStatus = "active"
    cooldown_until:  float     = 0.0
    tpd_used:        int       = 0
    rpd_remaining:   int       = 999_999
    requests_ok:     int       = 0
    requests_fail:   int       = 0
    total_latency:   float     = 0.0
    last_used:       float     = 0.0
    last_error_type: str | None = None
    tpm_reset_in:    int       = 0    # seconds until TPM resets (from Cerebras header)

    @property
    def avg_latency(self) -> float:
        calls = self.requests_ok + self.requests_fail
        return self.total_latency / calls if calls > 0 else 0.0

    @property
    def tpd_exhausted(self) -> bool:
        return self.tpd_used >= self.tpd_limit * 0.95

    def masked(self) -> str:
        k = self.key.strip()
        if len(k) > 8:
            return f"{k[:4]}{'*' * (len(k) - 8)}{k[-4:]}"
        return "****"


# ── Job configuration ─────────────────────────────────────────────────────────

SchedulerMode = Literal["sequence", "parallel", "adaptive"]
WriteMode     = Literal["safe", "buffered"]
OpMode        = Literal["translate", "translate_context", "repair",
                         "repair_compare", "repair_compare_context",
                         "retranslate_failed"]


@dataclass
class JobConfig:
    # Provider / model
    provider:      str
    model:         str
    repair_model:  str = ""          # empty = same as model

    # File paths
    src_path:      str = ""
    out_path:      str = ""

    # Column indices (1-based)
    src_col:       int = 0
    dst_col:       int = 0
    repair_col:    int = 0
    ctx_col:       int = 0

    # Range
    start_row:     int = 2
    num_rows:      int = 0
    batch_size:    int = 10

    # Language / style
    src_lang:            str = "auto"
    tgt_lang:            str = ""
    style_prompt:        str = ""
    global_context:      str = ""
    custom_placeholders: str = ""

    # Processing mode
    op_mode:        OpMode        = "translate"
    scheduler_mode: SchedulerMode = "sequence"
    n_workers:      int           = 1
    max_workers:    int           = 8   # adaptive ceiling

    # Retry
    max_attempts:    int   = 3
    retry_mode:      str   = "cooldown"   # "cooldown" | "infinite"
    retry_delay_503: int   = 45
    retry_delay_err: int   = 5

    # Write
    write_mode:   WriteMode = "safe"
    buffer_size:  int       = 5       # batches before buffered flush

    # Misc
    temperature:           float = 0.1
    batch_delay:           float = 0.5   # seconds between batches
    wave_delay:            float = 1.0   # seconds between waves (parallel mode)
    reasoning_effort:      str   = ""    # "" = disabled, else "low"/"medium"/"high"/etc
    prompt_format:         str   = "plain"  # "plain" | "json"
    max_completion_tokens: int   = 0     # 0 = let provider decide
    skip_filled:  bool  = True
    with_repair:  bool  = False
    debug_log:    bool  = False
    log_path:     str   = ""

    def effective_repair_model(self) -> str:
        return self.repair_model or self.model


# ── Per-batch result ──────────────────────────────────────────────────────────

@dataclass
class BatchResult:
    results:     dict[int, str]  = field(default_factory=dict)
    failed_rows: list[int]       = field(default_factory=list)


# ── Aggregate stats ───────────────────────────────────────────────────────────

@dataclass
class ProcessStats:
    total:    int = 0
    ok:       int = 0
    repaired: int = 0
    skipped:  int = 0
    failed:   int = 0
    elapsed:  float = 0.0
    tokens_consumed: int = 0   # total tokens used across all keys

    def update(self, result: BatchResult, is_repair: bool = False) -> None:
        for row_num, text in result.results.items():
            if text and text != "[TRANSLATE_FAILED]":
                self.ok += 1
                if is_repair:
                    self.repaired += 1
            else:
                self.failed += 1
        self.failed += len(result.failed_rows)


# ── Provider error ────────────────────────────────────────────────────────────

class ProviderError(Exception):
    def __init__(
        self,
        msg:           str,
        status_code:   int   = 0,
        is_rate_limit: bool  = False,
        is_tpd:        bool  = False,
        retry_delay:   int   = 5,
        response_text: str   = "",
        headers:       dict  | None = None,
    ):
        super().__init__(msg)
        self.status_code   = status_code
        self.is_rate_limit = is_rate_limit
        self.is_tpd        = is_tpd
        self.retry_delay   = retry_delay
        self.response_text = response_text
        self.headers:  dict = headers or {}
