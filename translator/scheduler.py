"""
scheduler.py — ContinuousQueueScheduler  (v3.2 full rework)

Modes
─────
  sequence : 1 worker, shared pool        → simple, crash-safe
  adaptive : auto-scales 1→max_workers    → self-tuning
  parallel : 20 dedicated workers         → maximum throughput

v3.2 architecture (parallel mode)
──────────────────────────────────

  ┌──────────────────────────────────────────────────────────────┐
  │  tasks split N ways (round-robin)                            │
  │                                                              │
  │  Worker-0  ──→  DedicatedKeyExecutor(key[0])  ──┐           │
  │  Worker-1  ──→  DedicatedKeyExecutor(key[1])  ──┤           │
  │  ...                                            ├──→  AsyncExcelWriter  │
  │  Worker-19 ──→  DedicatedKeyExecutor(key[19]) ──┘  (background thread) │
  │                                                              │
  │  Workers are NEVER blocked by disk I/O                       │
  │  Write thread accumulates + flushes every CHECKPOINT_ROWS    │
  └──────────────────────────────────────────────────────────────┘

Why this solves the wave problem
─────────────────────────────────
  Old: worker finishes API → calls writer.flush() → waits for disk
       → ALL 20 workers queue behind the same file lock
       → wave 2 starts one-by-one as writes complete

  New: worker finishes API → calls writer.flush() → O(1) queue.put
       → immediately starts next batch (wave 2 starts NOW)
       → write thread handles disk in background, never blocks workers

Thread safety
─────────────
  StatsAccumulator  : internal Lock
  AsyncExcelWriter  : single write thread, no contention
  DedicatedKeyExecutor : no shared state between workers
  print_lock        : one Lock for clean console output

Complexity
──────────
  Task partitioning  O(T)   one-time at startup
  Key selection      O(1)   per request (no pool scan)
  flush() for worker O(1)   just queue.put
  Disk write         O(R)   R = pending rows, done async
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from typing import Callable

from .config import (
    ADAPTIVE_CHECK_INTERVAL,
    ADAPTIVE_SCALE_DOWN_ERR,
    ADAPTIVE_SCALE_UP_ERR,
    ADAPTIVE_SCALE_UP_LAT,
    FAIL_MARKER,
)
from .excel_io import ExcelWriter
from .key_pool import UniversalKeyPool
from .models import JobConfig, ProcessStats
from .parser import ParseRecoveryPipeline
from .retry import DedicatedKeyExecutor, RetryExecutor
from .ui import (
    countdown,
    log_err, log_info, log_ok, log_proc, log_repair,
    log_warn, log_write, progress_bar, truncate,
)


# ── BatchTask ─────────────────────────────────────────────────────────────────

@dataclass
class BatchTask:
    """One unit of work. Placed in a worker's private queue."""
    batch_num:     int
    total_batches: int
    rows:          list          # list[tuple[int,str]] or list[dict]
    is_repair:     bool = False
    context_map:   dict[int, str] | None = None


# ── StatsAccumulator ─────────────────────────────────────────────────────────

class StatsAccumulator:
    """Thread-safe running stats shared by all workers."""

    def __init__(self, total: int) -> None:
        self._lock    = threading.Lock()
        self.total    = total
        self.ok       = 0
        self.repaired = 0
        self.skipped  = 0
        self.failed   = 0
        self.tokens   = 0   # total tokens consumed across all workers
        self._window:      list[tuple[bool, float]] = []
        self._window_size: int = 20

    def add(self, success: bool, latency: float, repaired: bool = False, tokens: int = 0) -> None:
        with self._lock:
            if success:
                self.ok += 1
                if repaired:
                    self.repaired += 1
            else:
                self.failed += 1
            self.tokens += tokens
            self._window.append((success, latency))
            if len(self._window) > self._window_size:
                self._window.pop(0)

    def add_skipped(self, n: int) -> None:
        with self._lock:
            self.skipped += n

    def add_tokens(self, tokens: int) -> None:
        """Add tokens from a batch response (called once per batch, not per row)."""
        with self._lock:
            self.tokens += tokens

    def done(self) -> int:
        with self._lock:
            return self.ok + self.failed + self.skipped

    def recent_error_rate(self) -> float:
        with self._lock:
            if not self._window:
                return 0.0
            return sum(1 for ok, _ in self._window if not ok) / len(self._window)

    def recent_avg_latency(self) -> float:
        with self._lock:
            lats = [lat for _, lat in self._window if lat > 0]
            return sum(lats) / len(lats) if lats else 0.0

    def to_process_stats(self) -> ProcessStats:
        with self._lock:
            return ProcessStats(
                total=self.total,
                ok=self.ok,
                repaired=self.repaired,
                skipped=self.skipped,
                failed=self.failed,
                tokens_consumed=self.tokens,
            )


# ── _PartitionedWorker ────────────────────────────────────────────────────────

class _PartitionedWorker:
    """
    One worker bound to one API key and one private task queue.

    Core loop:
      1. Get next task from private queue  (no sharing with other workers)
      2. Call DedicatedKeyExecutor.execute()  (no pool.wait_for_key())
      3. Call writer.flush()               (O(1), non-blocking)
      4. Repeat until queue empty or key exhausted

    On cooldown  → sleep in-place, 19 others continue
    On exhausted → log and exit cleanly
    """

    def __init__(
        self,
        worker_id:      int,
        key:            str,
        task_queue:     queue.Queue,
        stats:          StatsAccumulator,
        executor:       DedicatedKeyExecutor,
        parser:         ParseRecoveryPipeline,
        writer:         ExcelWriter,
        job:            JobConfig,
        prompt_builder: Callable[[BatchTask], str],
        dst_col:        int,
        is_repair:      bool,
        print_lock:     threading.Lock,
    ) -> None:
        self._id             = worker_id
        self._key            = key
        self._key_tag        = f"...{key[-4:]}"
        self._q              = task_queue
        self._stats          = stats
        self._executor       = executor
        self._parser         = parser
        self._writer         = writer
        self._job            = job
        self._prompt_builder = prompt_builder
        self._dst_col        = dst_col
        self._is_repair      = is_repair
        self._print_lock     = print_lock

    def run(self) -> None:
        """Thread entry point."""
        while True:
            try:
                # Short timeout: queue is pre-filled at startup → empty = done
                task = self._q.get(timeout=0.1)
            except queue.Empty:
                break

            ks = self._executor.key_state()
            if ks.status == "exhausted":
                with self._print_lock:
                    log_warn(
                        f"[Key {self._key_tag}] exhausted "
                        f"({ks.tpd_used:,}/{ks.tpd_limit:,} tokens) — stopping"
                    )
                self._q.put(task)
                self._q.task_done()
                break

            self._process_task(task)
            self._q.task_done()

            # Rate-limit protection: configurable delay between batches
            if self._job.batch_delay > 0:
                with self._print_lock:
                    pass  # let countdown print without lock
                countdown(int(self._job.batch_delay), "Batch delay")

            done  = self._stats.done()
            total = self._stats.total
            with self._print_lock:
                print(
                    progress_bar(
                        done, total,
                        label=(
                            f"ok:{self._stats.ok} "
                            f"fail:{self._stats.failed} "
                            f"skip:{self._stats.skipped}"
                        ),
                    ),
                    end="\r", flush=True,
                )

        print()

    def _process_task(self, task: BatchTask) -> None:
        is_repair = self._is_repair
        key_tag   = self._key_tag
        label     = (
            f"{'Repair' if is_repair else 'Batch'} "
            f"{task.batch_num}/{task.total_batches}"
        )
        expected = (
            [d["row_num"] for d in task.rows]
            if is_repair else
            [rn for rn, _ in task.rows]
        )

        with self._print_lock:
            if is_repair:
                log_repair(
                    f"[Key {key_tag}] [{label}]  "
                    f"rows {task.rows[0]['row_num']}-{task.rows[-1]['row_num']}"
                )
            else:
                log_proc(
                    f"[Key {key_tag}] [{label}]  "
                    f"rows {task.rows[0][0]}-{task.rows[-1][0]}"
                    f"  ({len(task.rows)} rows)"
                )

        # API call — non-blocking for write layer
        prompt  = self._prompt_builder(task)
        t0      = time.time()
        raw     = self._executor.execute(
            prompt, label=label, use_repair_model=is_repair
        )
        latency = time.time() - t0

        if raw is None:
            for rn in expected:
                self._stats.add(success=False, latency=latency)
            # O(1): enqueued to write thread, worker continues immediately
            self._writer.flush({rn: FAIL_MARKER for rn in expected}, self._dst_col)
            with self._print_lock:
                log_err(
                    f"[Key {key_tag}] [{label}] permanent failure — "
                    f"{len(expected)} rows marked FAIL"
                )
            return

        parsed  = self._parse_raw(raw, expected, is_repair)
        missing = self._parser.missing_rows(parsed, expected)

        if missing and self._job.debug_log:
            with self._print_lock:
                log_warn(
                    f"[Key {key_tag}] [{label}] parse partial "
                    f"{len(parsed)}/{len(expected)}"
                )
                for line in raw[:800].splitlines():
                    print(f"  \033[90m│\033[0m {line}")

        if missing:
            with self._print_lock:
                log_warn(
                    f"[Key {key_tag}] [{label}] "
                    f"{len(missing)} missing → mini-batch retry"
                )
            mini_rows = (
                [d for d in task.rows if d["row_num"] in missing]
                if is_repair else
                [(rn, txt) for rn, txt in task.rows if rn in missing]
            )
            mini_task = BatchTask(
                batch_num=task.batch_num,
                total_batches=task.total_batches,
                rows=mini_rows,
                is_repair=is_repair,
                context_map=task.context_map,
            )
            mini_raw = self._executor.execute(
                self._prompt_builder(mini_task),
                label=f"Mini-{label}",
                use_repair_model=is_repair,
            )
            if mini_raw:
                mini_parsed   = self._parse_raw(mini_raw, missing, is_repair)
                parsed.update(mini_parsed)
                still_missing = self._parser.missing_rows(parsed, expected)
                if not still_missing:
                    with self._print_lock:
                        log_ok(
                            f"[Key {key_tag}] [{label}] "
                            f"mini-batch recovered {len(missing)} rows"
                        )
                else:
                    missing = still_missing

        row_map: dict = (
            {d["row_num"]: d for d in task.rows}
            if is_repair else
            {rn: txt for rn, txt in task.rows}
        )

        result:            dict[int, str] = {}
        remaining_missing: set[int]       = self._parser.missing_rows(parsed, expected)
        row_lines:         list[str]      = []   # collect first, print once

        for rn in expected:
            val = parsed.get(rn, "").strip()
            if val:
                result[rn] = val
                self._stats.add(
                    success=True,
                    latency=latency / max(len(expected), 1),
                    repaired=is_repair,
                )
                if not is_repair:
                    src_txt = row_map.get(rn, "")
                    row_lines.append(
                        f"  \033[90mRow {rn:>5}\033[0m  "
                        f"\033[36m{truncate(src_txt, 32)}\033[0m  "
                        f"\033[90m→\033[0m  "
                        f"\033[92m{truncate(val, 32)}\033[0m"
                    )
            elif rn in remaining_missing:
                solo_val = self._solo_retry(rn, row_map, task)
                result[rn] = solo_val
                success    = solo_val != FAIL_MARKER
                self._stats.add(
                    success=success,
                    latency=0.0,
                    repaired=is_repair and success,
                )

        if result:
            # O(1): enqueued to write thread, worker does NOT wait for disk
            self._writer.flush(result, self._dst_col)
            with self._print_lock:
                if row_lines:
                    print("\n".join(row_lines))
                log_write(
                    f"{'Repair' if is_repair else 'Translate'} → "
                    f"col {self._writer.col_letter(self._dst_col)}  "
                    f"rows {expected[0]}-{expected[-1]}"
                )

    def _solo_retry(self, row_num: int, row_map: dict, task: BatchTask) -> str:
        from .parser import build_repair_solo_prompt, build_translate_solo_prompt
        job     = self._job
        key_tag = self._key_tag

        with self._print_lock:
            log_warn(f"[Key {key_tag}] Row {row_num}: parse error → solo retry")

        if self._is_repair:
            d      = row_map.get(row_num, {})
            prompt = build_repair_solo_prompt(
                translated=d.get("translated", ""),
                repair_mode=job.op_mode,
                original=d.get("original", ""),
                context=d.get("context", ""),
                src_lang=job.src_lang,
                tgt_lang=job.tgt_lang,
            )
        else:
            text    = row_map.get(row_num, "")
            context = task.context_map.get(row_num, "") if task.context_map else ""
            prompt  = build_translate_solo_prompt(
                text=text,
                src_lang=job.src_lang,
                tgt_lang=job.tgt_lang,
                style_prompt=job.style_prompt,
                context=context,
                global_context=job.global_context,
                custom_placeholders=job.custom_placeholders,
            )

        response = self._executor.execute(
            prompt, label=f"Solo {row_num}", use_repair_model=self._is_repair
        )
        if response:
            import re
            result = response.strip().split("\n")[0].strip()
            result = re.sub(r'^\[?\d+\]?\s*', '', result)
            with self._print_lock:
                log_ok(
                    f"[Key {key_tag}] Row {row_num}: "
                    f"solo → {truncate(result, 40)}"
                )
            return result

        with self._print_lock:
            from .ui import log_fail
            log_fail(f"[Key {key_tag}] Row {row_num}: solo failed → {FAIL_MARKER}")
        return FAIL_MARKER


# ── ContinuousQueueScheduler ──────────────────────────────────────────────────

class ContinuousQueueScheduler:
    """
    Unified scheduler. Public interface 100% backward-compatible.

    Routing:
      parallel + ≥2 keys → _partitioned_run()    (v3.2, non-blocking write)
      sequence / adaptive → _shared_queue_run()   (original)

    Usage (unchanged):
        scheduler = ContinuousQueueScheduler(pool, executor, parser, writer, job)
        stats = scheduler.run(tasks, build_prompt, job.dst_col)
    """

    def __init__(
        self,
        pool:     UniversalKeyPool,
        executor: RetryExecutor,
        parser:   ParseRecoveryPipeline,
        writer:   ExcelWriter,
        job:      JobConfig,
        log_fn:   Callable[[str], None] | None = None,
    ) -> None:
        self._pool       = pool
        self._executor   = executor
        self._parser     = parser
        self._writer     = writer
        self._job        = job
        self._print_lock = threading.Lock()
        self._log_fn     = log_fn  # optional debug log callback

    def _parse_raw(
        self,
        raw:      str,
        expected: list[int],
        is_repair: bool = False,
    ) -> dict[int, str]:
        """
        Parse LLM response into {row_num: text} dict.
        Routes to JSON parser or plain-text pipeline based on job.prompt_format.
        Repair mode always uses plain-text pipeline (repair prompts are never JSON).
        """
        if not is_repair and self._job.prompt_format == "json":
            from .parser import parse_json_response
            return parse_json_response(raw, expected)
        return self._parser.recover(raw, expected)

    def run(
        self,
        tasks:          list[BatchTask],
        prompt_builder: Callable[[BatchTask], str],
        dst_col:        int,
        is_repair:      bool = False,
    ) -> ProcessStats:
        if not tasks:
            return ProcessStats()

        mode     = self._job.scheduler_mode
        all_keys = self._pool.all_keys()

        if mode == "parallel" and len(all_keys) >= 2:
            return self._partitioned_run(tasks, prompt_builder, dst_col, is_repair)
        else:
            return self._shared_queue_run(tasks, prompt_builder, dst_col, is_repair)

    # ── Partitioned run (parallel mode, wave-based, shared queue) ────────────

    def _partitioned_run(
        self,
        tasks:          list[BatchTask],
        prompt_builder: Callable[[BatchTask], str],
        dst_col:        int,
        is_repair:      bool,
    ) -> ProcessStats:
        """
        Wave-based parallel execution with shared task queue.

        Architecture (v3.6):
        ─────────────────────
          ALL keys get a DedicatedKeyExecutor.
          Tasks go into ONE shared queue.
          Each wave: spawn N workers (all keys), each pulls 1 task from queue.
          Keys that are exhausted/cooldown skip their slot silently.
          Remaining active keys pick up extra tasks from queue.

        This means:
          - Key 11-20 are always ready to work (not left idle)
          - When key 1 exhausts, key 11 picks up its tasks automatically
          - No task is wasted due to static pre-assignment

        Wave lifecycle:
          1. Spawn N threads (one per key, all keys)
          2. Each thread: check key health → pull task from queue → process
          3. Wait all threads join
          4. Print all row results at once (block print)
          5. Auto-retry failed rows with active keys
          6. Wave delay → next wave
        """
        all_keys   = self._pool.all_keys()
        n_workers  = min(len(all_keys), self._job.n_workers)
        total_rows = sum(len(t.rows) for t in tasks)
        wave_delay = getattr(self._job, 'wave_delay', 1.0)
        stats      = StatsAccumulator(total=total_rows)

        # Shared task queue — ALL workers pull from here
        task_q: queue.Queue = queue.Queue()
        for t in tasks:
            task_q.put(t)

        # Source text map: row_num → original text (for retry tasks)
        # Built from all tasks upfront so retry can reconstruct prompt correctly
        _src_map: dict[int, str] = {}
        for t in tasks:
            if not t.is_repair:
                for rn, txt in t.rows:
                    _src_map[rn] = txt

        n_total_batches = len(tasks)

        log_info(
            f"Scheduler: wave-parallel  |  "
            f"workers: {n_workers}  |  "
            f"batches: {n_total_batches}  |  "
            f"keys: {len(all_keys)}  |  "
            f"wave_delay: {wave_delay}s"
        )

        provider = self._executor.provider()

        # Build one DedicatedKeyExecutor per key (ALL keys, not just n_workers)
        ded_execs: dict[str, DedicatedKeyExecutor] = {
            key: DedicatedKeyExecutor(
                pool=self._pool,
                provider=provider,
                job=self._job,
                key=key,
            )
            for key in all_keys
        }

        # Shared collectors reset each wave
        wave_row_lines:  list[str] = []
        wave_failed_rows: set[int] = set()
        wave_lock      = threading.Lock()
        wave_fail_lock = threading.Lock()

        wave_num = 0
        while not task_q.empty():
            wave_num += 1

            # Reset per-wave collectors
            wave_row_lines   = []
            wave_failed_rows = set()

            # Refresh pool states so we know which keys are active
            self._pool.active_count()  # triggers _refresh_cooldowns internally

            # Pick workers for this wave: active keys up to n_workers
            active_keys = [
                k for k in all_keys
                if self._is_key_usable(ded_execs[k])
            ]
            if not active_keys:
                # Force refresh all cooldowns first
                for k in all_keys:
                    self._pool.force_refresh_key(k)

                # Re-check after refresh
                active_keys = [
                    k for k in all_keys
                    if self._is_key_usable(ded_execs[k])
                ]

                if active_keys:
                    # Keys recovered after refresh — continue normally
                    with self._print_lock:
                        log_ok(f"{len(active_keys)} key(s) recovered from cooldown")
                    # Don't continue — fall through to wave processing below
                else:
                    # Still no active keys — check if truly exhausted or just cooldown
                    all_exhausted = all(
                        ded_execs[k].key_state().status == "exhausted"
                        for k in all_keys
                    )
                    if all_exhausted:
                        with self._print_lock:
                            log_warn(
                                "All keys exhausted (RPD/TPD limit reached). "
                                "Stopping — use Retry tomorrow or add more keys."
                            )
                        break

                    # Some keys still on cooldown — wait for soonest one
                    soonest = self._pool._soonest_cooldown_wait()
                    wait_s  = max(1, int(soonest))
                    with self._print_lock:
                        log_warn(f"No active keys — waiting {wait_s}s for cooldown...")
                    countdown(wait_s, "Waiting for key")
                    continue

            # This wave: each active worker pulls 1 task from shared queue
            wave_tasks_preview: list[tuple[str, BatchTask]] = []

            for key in active_keys[:n_workers]:
                if task_q.empty():
                    break
                try:
                    task = task_q.get_nowait()
                    wave_tasks_preview.append((key, task))
                except queue.Empty:
                    break

            if not wave_tasks_preview:
                break

            actual_workers = len(wave_tasks_preview)

            # Log PROC for all tasks before spawning
            with self._print_lock:
                for key, task in wave_tasks_preview:
                    key_tag = f"...{key[-4:]}"
                    if is_repair:
                        log_repair(
                            f"[Key {key_tag}] [Batch {task.batch_num}/{n_total_batches}]  "
                            f"rows {task.rows[0]['row_num']}-{task.rows[-1]['row_num']}"
                        )
                    else:
                        log_proc(
                            f"[Key {key_tag}] [Batch {task.batch_num}/{n_total_batches}]  "
                            f"rows {task.rows[0][0]}-{task.rows[-1][0]}"
                            f"  ({len(task.rows)} rows)"
                        )

            # Spawn all workers for this wave
            def make_wave_worker(wkey: str, wtask: BatchTask):
                exec_   = ded_execs[wkey]
                key_tag = f"...{wkey[-4:]}"
                label   = (
                    f"{'Repair' if is_repair else 'Batch'} "
                    f"{wtask.batch_num}/{n_total_batches}"
                )
                expected = (
                    [d["row_num"] for d in wtask.rows]
                    if is_repair else
                    [rn for rn, _ in wtask.rows]
                )

                def _run():
                    # Check key health before starting
                    if not self._is_key_usable(exec_):
                        ks = exec_.key_state()
                        with self._print_lock:
                            log_warn(
                                f"[Key {key_tag}] {ks.status} "
                                f"— returning task to queue"
                            )
                        # Return task to global queue for other keys
                        task_q.put(wtask)
                        return

                    # API call
                    prompt  = prompt_builder(wtask)
                    t0      = time.time()
                    raw     = exec_.execute(
                        prompt, label=label, use_repair_model=is_repair
                    )
                    latency = time.time() - t0

                    if raw is None:
                        for rn in expected:
                            stats.add(success=False, latency=latency)
                        self._writer.flush(
                            {rn: FAIL_MARKER for rn in expected}, dst_col
                        )
                        with wave_fail_lock:
                            wave_failed_rows.update(expected)
                        with self._print_lock:
                            log_err(
                                f"[Key {key_tag}] [{label}] permanent failure — "
                                f"{len(expected)} rows marked FAIL"
                            )
                        return

                    # Parse
                    parsed  = self._parse_raw(raw, expected, is_repair)
                    missing = self._parser.missing_rows(parsed, expected)

                    if missing:
                        with self._print_lock:
                            log_warn(
                                f"[Key {key_tag}] [{label}] parse partial "
                                f"{len(parsed)}/{len(expected)}"
                            )
                            if self._job.debug_log:
                                for line in raw[:800].splitlines():
                                    print(f"  \033[90m│\033[0m {line}")

                    # Mini-batch retry for missing rows
                    if missing:
                        mini_rows = (
                            [d for d in wtask.rows if d["row_num"] in missing]
                            if is_repair else
                            [(rn, txt) for rn, txt in wtask.rows if rn in missing]
                        )
                        mini_task = BatchTask(
                            batch_num=wtask.batch_num,
                            total_batches=n_total_batches,
                            rows=mini_rows,
                            is_repair=is_repair,
                            context_map=wtask.context_map,
                        )
                        mini_raw = exec_.execute(
                            prompt_builder(mini_task),
                            label=f"Mini-{label}",
                            use_repair_model=is_repair,
                        )
                        if mini_raw:
                            mini_parsed = self._parse_raw(mini_raw, missing, is_repair)
                            parsed.update(mini_parsed)
                            still_miss  = self._parser.missing_rows(parsed, expected)
                            missing     = list(still_miss) if still_miss else []

                    row_map: dict = (
                        {d["row_num"]: d for d in wtask.rows}
                        if is_repair else
                        {rn: txt for rn, txt in wtask.rows}
                    )
                    result:      dict[int, str] = {}
                    rem_missing: set[int]       = self._parser.missing_rows(parsed, expected)
                    local_lines: list[str]      = []

                    # Track tokens consumed by this batch
                    # Read from key_pool which gets updated by record_success
                    batch_tokens = 0
                    try:
                        ks = exec_.key_state()
                        # Estimate batch tokens from key's incremental tpd_used
                        # This is approximate but good enough for display
                        batch_tokens = ks.tpd_used
                    except Exception:
                        pass

                    for rn in expected:
                        val = parsed.get(rn, "").strip()
                        if val:
                            result[rn] = val
                            stats.add(
                                success=True,
                                latency=latency / max(len(expected), 1),
                                repaired=is_repair,
                            )
                            if not is_repair:
                                src_txt = row_map.get(rn, "")
                                local_lines.append(
                                    f"  \033[90mRow {rn:>5}\033[0m  "
                                    f"\033[36m{truncate(src_txt, 32)}\033[0m  "
                                    f"\033[90m→\033[0m  "
                                    f"\033[92m{truncate(val, 32)}\033[0m"
                                )
                        elif rn in rem_missing:
                            solo_val = self._solo_retry_inline(
                                rn, row_map, wtask, is_repair, exec_, key_tag
                            )
                            result[rn] = solo_val
                            success    = solo_val != FAIL_MARKER
                            stats.add(
                                success=success, latency=0.0,
                                repaired=is_repair and success,
                            )

                    if result:
                        self._writer.flush(result, dst_col)
                        # Debug log
                        if self._log_fn:
                            for rn2, val2 in result.items():
                                self._log_fn(
                                    f"[{label}] Row {rn2}: {truncate(val2, 80)}"
                                )
                    if local_lines:
                        with wave_lock:
                            wave_row_lines.extend(local_lines)

                return _run

            # Spawn all workers for this wave
            threads: list[threading.Thread] = []
            for wkey, wtask in wave_tasks_preview:
                fn = make_wave_worker(wkey, wtask)
                t  = threading.Thread(
                    target=fn, daemon=True,
                    name=f"w{wave_num}-{wkey[-4:]}"
                )
                t.start()
                threads.append(t)

            # Wait for all workers in this wave
            for t in threads:
                t.join()

            # Print ALL row results from this wave at once
            estimated_total_waves = max(wave_num, (n_total_batches + n_workers - 1) // n_workers)
            with self._print_lock:
                if wave_row_lines:
                    print("\n".join(wave_row_lines))
                done        = stats.done()
                total       = stats.total
                total_toks  = self._pool.total_tokens_consumed()
                print(
                    progress_bar(
                        done, total,
                        label=(
                            f"ok:{stats.ok} "
                            f"fail:{stats.failed} "
                            f"skip:{stats.skipped}"
                        ),
                        tokens=total_toks,
                    )
                )
                remaining_in_q = task_q.qsize()
                log_write(
                    f"Wave {wave_num} complete  "
                    f"({actual_workers} batches)  "
                    f"queue: {remaining_in_q} remaining  "
                    f"tok: {total_toks:,}  "
                    f"→ col {self._writer.col_letter(dst_col)}"
                )

            # Auto-retry failed rows with active keys
            if wave_failed_rows:
                active_for_retry = [
                    k for k in all_keys
                    if self._is_key_usable(ded_execs[k])
                ]
                if active_for_retry:
                    with self._print_lock:
                        log_warn(
                            f"Wave {wave_num} retry: {len(wave_failed_rows)} failed rows "
                            f"→ {len(active_for_retry)} active key(s)"
                        )

                    # Build retry tasks — group into batches of batch_size
                    # so other keys can pick them up naturally in the next wave
                    failed_sorted = sorted(wave_failed_rows)
                    bs = self._job.batch_size
                    retry_batches = [
                        failed_sorted[i:i+bs]
                        for i in range(0, len(failed_sorted), bs)
                    ]
                    retry_tasks_prio = [
                        BatchTask(
                            batch_num=wave_num * 1000 + i + 1,
                            total_batches=n_total_batches,
                            rows=(
                                [(rn, _src_map.get(rn, "")) for rn in batch]
                                if not is_repair else
                                [{"row_num": rn} for rn in batch]
                            ),
                            is_repair=is_repair,
                        )
                        for i, batch in enumerate(retry_batches)
                    ]

                    # Re-inject into FRONT of queue (priority)
                    # Python queue.Queue has no priority, so we drain + refill
                    remaining_tasks: list[BatchTask] = []
                    while not task_q.empty():
                        try:
                            remaining_tasks.append(task_q.get_nowait())
                        except queue.Empty:
                            break

                    # Priority tasks first, then remaining normal tasks
                    for pt in retry_tasks_prio:
                        task_q.put(pt)
                    for nt in remaining_tasks:
                        task_q.put(nt)

                    with self._print_lock:
                        log_ok(
                            f"Wave {wave_num} retry: {len(wave_failed_rows)} rows "
                            f"re-queued as {len(retry_batches)} priority batch(es) "
                            f"→ will be picked up next wave"
                        )
                else:
                    with self._print_lock:
                        log_warn(
                            f"Wave {wave_num}: {len(wave_failed_rows)} rows failed, "
                            f"no active keys for retry"
                        )

            # Wave delay (only if more tasks remain)
            if not task_q.empty() and wave_delay > 0:
                from .ui import countdown as _cd
                with self._print_lock:
                    log_info(f"Wave delay {wave_delay}s before next wave...")
                _cd(int(wave_delay), "Wave delay")

        # Drain write queue
        self._writer.commit()
        return stats.to_process_stats()

    def _is_key_usable(self, exec_: "DedicatedKeyExecutor") -> bool:
        """Return True if key is active and not exhausted/cooldown."""
        try:
            # Force refresh cooldown status first — in parallel mode
            # _refresh_cooldowns never runs automatically, so expired cooldowns
            # stay as "cooldown" forever causing the "no active keys" loop bug
            self._pool.force_refresh_key(exec_._key)

            ks = exec_.key_state()
            if ks.status == "exhausted":
                return False
            if ks.status == "cooldown":
                # Double-check: maybe cooldown just expired
                import time
                if time.time() >= ks.cooldown_until:
                    self._pool.force_refresh_key(exec_._key)
                    ks = exec_.key_state()
                    if ks.status != "cooldown":
                        return True
                return False
            if ks.tpd_exhausted:
                return False
            return True
        except Exception:
            return False


    def _solo_retry_inline(
        self,
        row_num:   int,
        row_map:   dict,
        task:      BatchTask,
        is_repair: bool,
        executor:  "DedicatedKeyExecutor",
        key_tag:   str,
    ) -> str:
        """Solo retry using the worker's own dedicated executor."""
        from .parser import build_repair_solo_prompt, build_translate_solo_prompt
        from .ui import log_fail
        job = self._job

        # Skip immediately if key is exhausted — avoid pointless API attempts
        try:
            ks = executor.key_state()
            if ks.status == "exhausted" or ks.tpd_exhausted:
                with self._print_lock:
                    log_fail(
                        f"[Solo {row_num}] key {key_tag} exhausted "
                        f"({ks.tpd_used:,}/{ks.tpd_limit:,} tokens) — worker stopping"
                    )
                return FAIL_MARKER
        except Exception:
            pass

        with self._print_lock:
            log_warn(f"[Key {key_tag}] Row {row_num}: parse error → solo retry")

        if is_repair:
            d      = row_map.get(row_num, {})
            prompt = build_repair_solo_prompt(
                translated=d.get("translated", ""),
                repair_mode=job.op_mode,
                original=d.get("original", ""),
                context=d.get("context", ""),
                src_lang=job.src_lang,
                tgt_lang=job.tgt_lang,
            )
        else:
            text    = row_map.get(row_num, "")
            context = task.context_map.get(row_num, "") if task.context_map else ""
            prompt  = build_translate_solo_prompt(
                text=text,
                src_lang=job.src_lang,
                tgt_lang=job.tgt_lang,
                style_prompt=job.style_prompt,
                context=context,
                global_context=job.global_context,
                custom_placeholders=job.custom_placeholders,
            )

        response = executor.execute(
            prompt, label=f"Solo {row_num}", use_repair_model=is_repair
        )
        if response:
            import re
            result = response.strip().split("\n")[0].strip()
            result = re.sub(r'^\[?\d+\]?\s*', '', result)
            with self._print_lock:
                log_ok(
                    f"[Key {key_tag}] Row {row_num}: "
                    f"solo → {truncate(result, 40)}"
                )
            return result

        with self._print_lock:
            from .ui import log_fail
            log_fail(f"[Key {key_tag}] Row {row_num}: solo failed → {FAIL_MARKER}")
        return FAIL_MARKER

    # ── Shared-queue run (sequence / adaptive) ────────────────────────────────

    def _shared_queue_run(
        self,
        tasks:          list[BatchTask],
        prompt_builder: Callable[[BatchTask], str],
        dst_col:        int,
        is_repair:      bool,
    ) -> ProcessStats:
        stats    = StatsAccumulator(total=sum(len(t.rows) for t in tasks))
        q: queue.Queue[BatchTask | None] = queue.Queue()
        for task in tasks:
            q.put(task)

        mode = self._job.scheduler_mode
        n    = 1 if mode == "sequence" else self._job.n_workers

        log_info(
            f"Scheduler: {mode}  |  "
            f"workers: {n}  |  "
            f"batches: {len(tasks)}  |  "
            f"keys: {len(self._pool.all_keys())}"
        )

        worker_fn = lambda: self._worker_loop(
            q, stats, prompt_builder, dst_col, is_repair
        )

        threads: list[threading.Thread] = []
        for _ in range(n):
            t = threading.Thread(target=worker_fn, daemon=True)
            t.start()
            threads.append(t)

        if mode == "adaptive":
            self._adaptive_monitor(threads, q, stats, worker_fn)

        for t in threads:
            t.join()

        self._writer.commit()
        return stats.to_process_stats()

    # ── Worker loop (shared-queue path) ──────────────────────────────────────

    def _worker_loop(
        self,
        q:              queue.Queue,
        stats:          StatsAccumulator,
        prompt_builder: Callable[[BatchTask], str],
        dst_col:        int,
        is_repair:      bool,
    ) -> None:
        while True:
            try:
                task = q.get(timeout=2.0)
            except queue.Empty:
                break

            self._process_task(task, stats, prompt_builder, dst_col, is_repair)
            q.task_done()

            # Rate-limit protection: configurable delay between batches
            if self._job.batch_delay > 0:
                countdown(int(self._job.batch_delay), "Batch delay")

            done  = stats.done()
            total = stats.total
            with self._print_lock:
                print(
                    progress_bar(
                        done, total,
                        label=(
                            f"ok:{stats.ok} "
                            f"fail:{stats.failed} "
                            f"skip:{stats.skipped}"
                        ),
                    ),
                    end="\r", flush=True,
                )

        print()

    def _process_task(
        self,
        task:           BatchTask,
        stats:          StatsAccumulator,
        prompt_builder: Callable[[BatchTask], str],
        dst_col:        int,
        is_repair:      bool,
    ) -> None:
        label    = f"{'Repair' if is_repair else 'Batch'} {task.batch_num}/{task.total_batches}"
        expected = (
            [d["row_num"] for d in task.rows]
            if is_repair else
            [rn for rn, _ in task.rows]
        )

        with self._print_lock:
            if is_repair:
                log_repair(
                    f"[{label}]  rows {task.rows[0]['row_num']}-{task.rows[-1]['row_num']}"
                )
            else:
                log_proc(
                    f"[{label}]  rows {task.rows[0][0]}-{task.rows[-1][0]}"
                    f"  ({len(task.rows)} rows)"
                )

        prompt  = prompt_builder(task)
        t0      = time.time()
        raw     = self._executor.execute(prompt, label=label, use_repair_model=is_repair)
        latency = time.time() - t0

        if raw is None:
            for rn in expected:
                stats.add(success=False, latency=latency)
            self._writer.flush({rn: FAIL_MARKER for rn in expected}, dst_col)
            with self._print_lock:
                log_err(f"[{label}] permanent failure — {len(expected)} rows marked FAIL")
            return

        parsed  = self._parse_raw(raw, expected, is_repair)
        missing = self._parser.missing_rows(parsed, expected)

        if missing:
            with self._print_lock:
                log_warn(f"[{label}] parse partial {len(parsed)}/{len(expected)}")
                if self._job.debug_log:
                    for line in raw[:800].splitlines():
                        print(f"  \033[90m│\033[0m {line}")
                log_warn(f"[{label}] {len(missing)} missing → mini-batch retry")
            mini_rows = (
                [d for d in task.rows if d["row_num"] in missing]
                if is_repair else
                [(rn, txt) for rn, txt in task.rows if rn in missing]
            )
            mini_task = BatchTask(
                batch_num=task.batch_num,
                total_batches=task.total_batches,
                rows=mini_rows,
                is_repair=is_repair,
                context_map=task.context_map,
            )
            mini_raw = self._executor.execute(
                prompt_builder(mini_task),
                label=f"Mini-{label}",
                use_repair_model=is_repair,
            )
            if mini_raw:
                mini_parsed   = self._parse_raw(mini_raw, missing, is_repair)
                parsed.update(mini_parsed)
                still_missing = self._parser.missing_rows(parsed, expected)
                if not still_missing:
                    with self._print_lock:
                        log_ok(f"[{label}] mini-batch recovered {len(missing)} rows")
                else:
                    missing = still_missing

        row_map: dict = (
            {d["row_num"]: d for d in task.rows}
            if is_repair else
            {rn: txt for rn, txt in task.rows}
        )

        result:            dict[int, str] = {}
        remaining_missing: set[int]       = self._parser.missing_rows(parsed, expected)
        row_lines:         list[str]      = []

        for rn in expected:
            val = parsed.get(rn, "").strip()
            if val:
                result[rn] = val
                stats.add(
                    success=True,
                    latency=latency / max(len(expected), 1),
                    repaired=is_repair,
                )
                if not is_repair:
                    src_txt = row_map.get(rn, "")
                    row_lines.append(
                        f"  \033[90mRow {rn:>5}\033[0m  "
                        f"\033[36m{truncate(src_txt, 32)}\033[0m  "
                        f"\033[90m→\033[0m  "
                        f"\033[92m{truncate(val, 32)}\033[0m"
                    )
            elif rn in remaining_missing:
                solo_val = self._solo_retry(rn, row_map, task, is_repair, label)
                result[rn] = solo_val
                success    = solo_val != FAIL_MARKER
                stats.add(
                    success=success,
                    latency=0.0,
                    repaired=is_repair and success,
                )

        if result:
            self._writer.flush(result, dst_col)
            with self._print_lock:
                if row_lines:
                    print("\n".join(row_lines))
                log_write(
                    f"{'Repair' if is_repair else 'Translate'} → "
                    f"col {self._writer.col_letter(dst_col)}  "
                    f"rows {expected[0]}-{expected[-1]}"
                )

    def _solo_retry(
        self,
        row_num:   int,
        row_map:   dict,
        task:      BatchTask,
        is_repair: bool,
        label:     str,
    ) -> str:
        from .parser import build_repair_solo_prompt, build_translate_solo_prompt
        job = self._job

        with self._print_lock:
            log_warn(f"Row {row_num}: parse error → solo retry")

        if is_repair:
            d      = row_map.get(row_num, {})
            prompt = build_repair_solo_prompt(
                translated=d.get("translated", ""),
                repair_mode=job.op_mode,
                original=d.get("original", ""),
                context=d.get("context", ""),
                src_lang=job.src_lang,
                tgt_lang=job.tgt_lang,
            )
        else:
            text    = row_map.get(row_num, "")
            context = task.context_map.get(row_num, "") if task.context_map else ""
            prompt  = build_translate_solo_prompt(
                text=text,
                src_lang=job.src_lang,
                tgt_lang=job.tgt_lang,
                style_prompt=job.style_prompt,
                context=context,
                global_context=job.global_context,
                custom_placeholders=job.custom_placeholders,
            )

        response = self._executor.execute(
            prompt, label=f"Solo {row_num}", use_repair_model=is_repair
        )
        if response:
            import re
            result = response.strip().split("\n")[0].strip()
            result = re.sub(r'^\[?\d+\]?\s*', '', result)
            with self._print_lock:
                log_ok(f"Row {row_num}: solo retry success → {truncate(result, 40)}")
            return result

        with self._print_lock:
            from .ui import log_fail
            log_fail(f"Row {row_num}: solo retry failed → {FAIL_MARKER}")
        return FAIL_MARKER

    # ── Adaptive monitor ──────────────────────────────────────────────────────

    def _adaptive_monitor(
        self,
        threads:   list[threading.Thread],
        q:         queue.Queue,
        stats:     StatsAccumulator,
        worker_fn: Callable,
    ) -> None:
        max_w = self._job.max_workers

        while not q.empty() or any(t.is_alive() for t in threads):
            # Poll every second for responsiveness; show live stats
            elapsed = 0
            interval = int(ADAPTIVE_CHECK_INTERVAL)
            while elapsed < interval:
                time.sleep(1)
                elapsed += 1
                if q.empty() and not any(t.is_alive() for t in threads):
                    break
                # Print live adaptive status on same line
                err_rate_live = stats.recent_error_rate()
                avg_lat_live  = stats.recent_avg_latency()
                active_live   = sum(1 for t in threads if t.is_alive())
                print(
                    f"\r  \033[90m[ADAPTIVE]\033[0m  "
                    f"workers:\033[97m{active_live}\033[0m  "
                    f"err:\033[93m{err_rate_live:.0%}\033[0m  "
                    f"lat:\033[96m{avg_lat_live:.1f}s\033[0m  "
                    f"check in \033[90m{interval-elapsed}s\033[0m   ",
                    end="", flush=True,
                )
            print(f"\r{' ' * 70}\r", end="", flush=True)
            err_rate = stats.recent_error_rate()
            avg_lat  = stats.recent_avg_latency()
            active   = sum(1 for t in threads if t.is_alive())

            if (
                err_rate < ADAPTIVE_SCALE_UP_ERR
                and avg_lat  < ADAPTIVE_SCALE_UP_LAT
                and active   < max_w
                and not q.empty()
            ):
                t = threading.Thread(target=worker_fn, daemon=True)
                t.start()
                threads.append(t)
                with self._print_lock:
                    log_info(
                        f"Adaptive: scale UP → {active + 1} workers "
                        f"(err:{err_rate:.0%} lat:{avg_lat:.1f}s)"
                    )
            elif err_rate > ADAPTIVE_SCALE_DOWN_ERR and active > 1:
                with self._print_lock:
                    log_warn(
                        f"Adaptive: scale DOWN signal — {active} workers "
                        f"(err:{err_rate:.0%})"
                    )
