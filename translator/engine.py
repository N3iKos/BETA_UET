"""
engine.py — ProcessingEngine.

Thin orchestrator: loads data, builds tasks, runs scheduler, returns stats.
Contains NO retry logic, NO parse logic, NO write logic.
Those live in their respective modules.
"""

from __future__ import annotations

import os
import time
from datetime import datetime
from typing import TextIO

from .config import FAIL_MARKER
from .excel_io import ExcelReader, ExcelWriter
from .key_pool import UniversalKeyPool
from .models import JobConfig, ProcessStats
from .parser import (
    ParseRecoveryPipeline,
    build_repair_prompt,
    build_translate_prompt,
)
from .providers import get_provider
from .retry import RetryExecutor
from .scheduler import BatchTask, ContinuousQueueScheduler
from .ui import log_info, log_proc, log_warn, progress_bar


class ProcessingEngine:
    """
    Coordinates a full translate or repair job.

    Responsibilities:
      - Load source rows from Excel
      - Filter already-done rows (resume support)
      - Build batch tasks
      - Create scheduler and run
      - Return stats
      - Write debug log
    """

    def __init__(
        self,
        job:  JobConfig,
        pool: UniversalKeyPool,
    ) -> None:
        self._job      = job
        self._pool     = pool
        self._provider = get_provider(job.provider)
        self._executor = RetryExecutor(pool, self._provider, job)
        self._parser   = ParseRecoveryPipeline()
        self._writer   = ExcelWriter(
            job.out_path,
            mode=job.write_mode,
            buffer_size=job.buffer_size,
        )
        self._log_file: TextIO | None = self._open_log()
        self._scheduler = ContinuousQueueScheduler(
            pool=pool,
            executor=self._executor,
            parser=self._parser,
            writer=self._writer,
            job=job,
            log_fn=self.write_log if job.debug_log else None,
        )

    # ── Public entry points ───────────────────────────────────────────────────

    def run_translate(self) -> ProcessStats:
        """
        Full translate pass. Handles context mode automatically.
        Returns stats.
        """
        job = self._job

        # Load source rows
        source_rows = ExcelReader.load_column(
            job.src_path, job.src_col, job.start_row, job.num_rows
        )

        # Load context if needed
        context_map: dict[int, str] | None = None
        if job.op_mode == "translate_context" and job.ctx_col:
            ctx_rows    = ExcelReader.load_column(
                job.src_path, job.ctx_col, job.start_row, job.num_rows
            )
            context_map = {rn: txt for rn, txt in ctx_rows}

        # Split into processable + skip-empty
        to_process = [(rn, txt) for rn, txt in source_rows if txt.strip()]
        skip_rows  = [(rn, txt) for rn, txt in source_rows if not txt.strip()]
        total      = len(source_rows)

        # Resume: skip already-filled destination rows
        # Exclude [TRANSLATE_FAILED] so failed rows are always retried on re-run
        if job.skip_filled:
            from .config import FAIL_MARKER as _FM
            _all_filled = ExcelReader.filled_rows(
                job.out_path, job.dst_col, job.start_row, job.num_rows
            )
            # Load actual values to filter out FAIL markers
            _dst_vals = dict(ExcelReader.load_column(
                job.out_path, job.dst_col, job.start_row, job.num_rows
            ))
            filled = {
                rn for rn in _all_filled
                if _dst_vals.get(rn, "").strip() != _FM
            }
            skipped_resume = [(rn, txt) for rn, txt in to_process if rn in filled]
            to_process     = [(rn, txt) for rn, txt in to_process if rn not in filled]
            if skipped_resume:
                log_info(f"Resume: {len(skipped_resume)} row(s) already done — skipped.")
        else:
            filled = set()

        if not to_process:
            log_info("Nothing to process.")
            s = ProcessStats(total=total, skipped=total)
            return s

        # Build tasks
        tasks = self._make_translate_tasks(to_process, context_map)

        # Prompt builder closure
        def build_prompt(task: BatchTask) -> str:
            ctx_rows = None
            if context_map and job.op_mode == "translate_context":
                ctx_rows = [
                    (rn, context_map.get(rn, ""))
                    for rn, _ in task.rows
                ]
            return build_translate_prompt(
                rows=task.rows,
                src_lang=job.src_lang,
                tgt_lang=job.tgt_lang,
                style_prompt=job.style_prompt,
                context_rows=ctx_rows,
                global_context=job.global_context,
                custom_placeholders=job.custom_placeholders,
                prompt_format=job.prompt_format,
            )

        n_skipped = len(source_rows) - len(to_process)
        log_info(
            f"Translate: {len(to_process)} rows  |  "
            f"{len(tasks)} batches  |  "
            f"skip: {n_skipped}"
        )

        stats = self._scheduler.run(
            tasks=tasks,
            prompt_builder=build_prompt,
            dst_col=job.dst_col,
            is_repair=False,
        )
        stats.total   = total
        stats.skipped = total - len(to_process)

        # Optional inline repair phase
        if job.with_repair and job.repair_col:
            self._run_repair_phase(stats)

        self._close_log(stats)
        return stats

    def run_repair(self) -> ProcessStats:
        """
        Standalone repair pass on already-translated column.
        """
        job = self._job

        trans_rows = ExcelReader.load_column(
            job.out_path, job.dst_col, job.start_row, job.num_rows
        )

        orig_map: dict[int, str] = {}
        ctx_map:  dict[int, str] = {}

        if "compare" in job.op_mode and job.src_col:
            orig_rows = ExcelReader.load_column(
                job.out_path, job.src_col, job.start_row, job.num_rows
            )
            orig_map = {rn: txt for rn, txt in orig_rows}

        if "context" in job.op_mode and job.ctx_col:
            ctx_rows = ExcelReader.load_column(
                job.out_path, job.ctx_col, job.start_row, job.num_rows
            )
            ctx_map = {rn: txt for rn, txt in ctx_rows}

        rows_data = []
        for rn, txt in trans_rows:
            if not txt.strip():
                continue
            d: dict = {"row_num": rn, "translated": txt}
            if orig_map:
                d["original"] = orig_map.get(rn, "")
            if ctx_map:
                d["context"] = ctx_map.get(rn, "")
            rows_data.append(d)

        total = len(trans_rows)

        # Resume
        if job.skip_filled and job.repair_col:
            filled = ExcelReader.filled_rows(
                job.out_path, job.repair_col, job.start_row, job.num_rows
            )
            skipped = [d for d in rows_data if d["row_num"] in filled]
            rows_data = [d for d in rows_data if d["row_num"] not in filled]
            if skipped:
                log_info(f"Resume: {len(skipped)} repair row(s) already done — skipped.")

        if not rows_data:
            log_info("Nothing to repair.")
            return ProcessStats(total=total, skipped=total)

        tasks = self._make_repair_tasks(rows_data)

        def build_prompt(task: BatchTask) -> str:
            return build_repair_prompt(
                rows_data=task.rows,
                repair_mode=job.op_mode,
                src_lang=job.src_lang,
                tgt_lang=job.tgt_lang,
            )

        log_info(
            f"Repair: {len(rows_data)} rows  |  "
            f"{len(tasks)} batches  |  mode: {job.op_mode}"
        )

        stats = self._scheduler.run(
            tasks=tasks,
            prompt_builder=build_prompt,
            dst_col=job.repair_col,
            is_repair=True,
        )
        stats.total   = total
        stats.skipped = total - len(rows_data)

        self._close_log(stats)
        return stats

    def run_retranslate_failed(self) -> tuple[ProcessStats, list[tuple[int, str, str]]]:
        """
        Scan destination column for problematic rows, then retranslate from source.

        Problematic = any of:
          - Empty / None
          - Contains FAIL_MARKER ([TRANSLATE_FAILED])
          - Too short (< 3 chars, likely parse error)

        Returns (stats, scan_results) where scan_results is a list of
        (row_num, issue_type, source_preview) for the preview step in CLI.
        """
        job = self._job

        # Load destination column to detect problems
        dst_rows = ExcelReader.load_column(
            job.out_path, job.dst_col, job.start_row, job.num_rows
        )
        # Load source column for preview and translation
        src_rows = dict(ExcelReader.load_column(
            job.src_path, job.src_col, job.start_row, job.num_rows
        ))

        # Classify each row
        failed_rows: list[tuple[int, str]] = []   # (row_num, src_text)
        scan_results: list[tuple[int, str, str]] = []  # (row_num, issue, src_preview)

        for rn, dst_val in dst_rows:
            src_val = src_rows.get(rn, "")
            if not src_val.strip():
                continue   # skip empty source rows

            issue = None
            if dst_val is None or dst_val.strip() == "":
                issue = "empty"
            elif dst_val.strip() == FAIL_MARKER:
                issue = "TRANSLATE_FAILED"
            elif len(dst_val.strip()) < 3 and len(src_val.strip()) >= 3:
                issue = "too_short"

            if issue:
                failed_rows.append((rn, src_val))
                scan_results.append((rn, issue, src_val[:60]))

        if not failed_rows:
            log_info("No problematic rows found.")
            return ProcessStats(total=len(dst_rows), skipped=len(dst_rows)), scan_results

        log_info(
            f"Retranslate: {len(failed_rows)} problematic rows detected  |  "
            f"{len(dst_rows) - len(failed_rows)} rows OK (skipped)"
        )

        # Build tasks exactly like translate
        tasks = self._make_translate_tasks(failed_rows, context_map=None)

        def build_prompt(task: "BatchTask") -> str:
            from .parser import build_translate_prompt
            return build_translate_prompt(
                rows=task.rows,
                src_lang=job.src_lang,
                tgt_lang=job.tgt_lang,
                style_prompt=job.style_prompt,
                context_rows=None,
                global_context=job.global_context,
                custom_placeholders=job.custom_placeholders,
                prompt_format=job.prompt_format,
            )

        stats = self._scheduler.run(
            tasks=tasks,
            prompt_builder=build_prompt,
            dst_col=job.dst_col,
            is_repair=False,
        )
        stats.total = len(dst_rows)
        stats.skipped = len(dst_rows) - len(failed_rows)

        self._close_log(stats)
        return stats, scan_results

    # ── Repair phase (after translate) ───────────────────────────────────────

    def _run_repair_phase(self, translate_stats: ProcessStats) -> None:
        """
        Runs a repair pass immediately after translate completes.
        Reads from the just-written dst_col.
        """
        job = self._job
        if not job.repair_col:
            return

        log_info("Starting repair phase...")

        # Re-read translated column (just written)
        trans_rows = ExcelReader.load_column(
            job.out_path, job.dst_col, job.start_row, job.num_rows
        )
        src_map = dict(
            ExcelReader.load_column(
                job.src_path, job.src_col, job.start_row, job.num_rows
            )
        )

        rows_data = [
            {"row_num": rn, "translated": txt, "original": src_map.get(rn, "")}
            for rn, txt in trans_rows
            if txt.strip() and txt != FAIL_MARKER
        ]

        if not rows_data:
            return

        tasks = self._make_repair_tasks(rows_data)
        repair_mode = (
            "repair_compare_context" if job.ctx_col else "repair_compare"
        )

        def build_prompt(task: BatchTask) -> str:
            return build_repair_prompt(
                rows_data=task.rows,
                repair_mode=repair_mode,
                src_lang=job.src_lang,
                tgt_lang=job.tgt_lang,
            )

        self._scheduler.run(
            tasks=tasks,
            prompt_builder=build_prompt,
            dst_col=job.repair_col,
            is_repair=True,
        )

    # ── Task builders ─────────────────────────────────────────────────────────

    def _make_translate_tasks(
        self,
        rows:        list[tuple[int, str]],
        context_map: dict[int, str] | None,
    ) -> list[BatchTask]:
        batches = [
            rows[i:i + self._job.batch_size]
            for i in range(0, len(rows), self._job.batch_size)
        ]
        total = len(batches)
        return [
            BatchTask(
                batch_num=i + 1,
                total_batches=total,
                rows=batch,
                is_repair=False,
                context_map=context_map,
            )
            for i, batch in enumerate(batches)
        ]

    def _make_repair_tasks(self, rows_data: list[dict]) -> list[BatchTask]:
        batches = [
            rows_data[i:i + self._job.batch_size]
            for i in range(0, len(rows_data), self._job.batch_size)
        ]
        total = len(batches)
        return [
            BatchTask(
                batch_num=i + 1,
                total_batches=total,
                rows=batch,
                is_repair=True,
            )
            for i, batch in enumerate(batches)
        ]

    # ── Debug log ─────────────────────────────────────────────────────────────

    def _open_log(self) -> TextIO | None:
        if not self._job.debug_log or not self._job.log_path:
            return None
        try:
            log_dir = os.path.dirname(self._job.log_path)
            if log_dir:
                os.makedirs(log_dir, exist_ok=True)
            f = open(self._job.log_path, "a", encoding="utf-8")
            f.write(
                f"\n{'='*60}\n"
                f"Started: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                f"Mode: {self._job.op_mode}  Scheduler: {self._job.scheduler_mode}\n"
                f"Model: {self._job.model}\n"
                f"{'='*60}\n"
            )
            return f
        except Exception:
            return None

    def write_log(self, line: str) -> None:
        """Write a line to the debug log file (thread-safe)."""
        if self._log_file:
            try:
                from datetime import datetime as _dt
                ts = _dt.now().strftime("%H:%M:%S")
                self._log_file.write(f"[{ts}] {line}\n")
                self._log_file.flush()
            except Exception:
                pass

    def _close_log(self, stats: ProcessStats) -> None:
        if self._log_file:
            try:
                self._log_file.write(
                    f"\nEnded: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                    f"Stats: ok={stats.ok} repaired={stats.repaired} "
                    f"skipped={stats.skipped} failed={stats.failed} "
                    f"total={stats.total}\n"
                )
                self._log_file.close()
            except Exception:
                pass
