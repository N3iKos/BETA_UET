"""
excel_io.py — Excel read/write layer.

ExcelReader : load columns, preview, count filled rows.

ExcelWriter (REWORKED v3.2):
  Two modes, same public interface:

  safe (default):
    flush(results, col) → puts into AsyncWriteQueue immediately.
    A dedicated background thread drains the queue and writes to disk.
    Workers are NEVER blocked by disk I/O.

  buffered:
    flush(results, col) → accumulates in worker-local buffer until
    buffer_size batches, then pushes ONE write job to the queue.
    Fewer write ops, tiny crash window.

  Both modes use atomic write: .tmp → os.replace.
  Checkpoint every CHECKPOINT_ROWS rows for crash recovery.

Key design:
  - Workers call flush() → O(1), non-blocking (just queue.put)
  - Write thread wakes on every new job, processes sequentially
  - No worker ever waits for disk I/O
  - commit() drains queue completely before returning
"""

from __future__ import annotations

import glob
import os
import queue
import threading
from typing import Iterator

from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string, get_column_letter

# Flush checkpoint: write to disk after accumulating this many rows
CHECKPOINT_ROWS = 200


# ── Reader ────────────────────────────────────────────────────────────────────

class ExcelReader:
    """Stateless read helpers. All methods open/close workbook per call."""

    @staticmethod
    def load_column(
        filepath:  str,
        col_idx:   int,
        start_row: int,
        num_rows:  int,
    ) -> list[tuple[int, str]]:
        wb = load_workbook(filepath, data_only=True)
        ws = wb.active
        rows: list[tuple[int, str]] = []
        for r in range(start_row, start_row + num_rows):
            val = ws.cell(row=r, column=col_idx).value
            rows.append((r, str(val).strip() if val is not None else ""))
        wb.close()
        return rows

    @staticmethod
    def load_rows_at_offsets(
        filepath:  str,
        col_idx:   int,
        start_row: int,
        offsets:   list[int],
    ) -> list[tuple[int, str]]:
        """
        Load specific rows by offset in a single workbook open/close.
        More efficient than calling load_column() once per offset.
        offsets: list of 0-based offsets from start_row.
        """
        wb  = load_workbook(filepath, data_only=True)
        ws  = wb.active
        out = []
        for off in offsets:
            r   = start_row + off
            val = ws.cell(row=r, column=col_idx).value
            out.append((r, str(val).strip() if val is not None else ""))
        wb.close()
        return out

    @staticmethod
    def filled_rows(
        filepath:  str,
        col_idx:   int,
        start_row: int,
        num_rows:  int,
    ) -> set[int]:
        wb  = load_workbook(filepath, data_only=True)
        ws  = wb.active
        out = set()
        for r in range(start_row, start_row + num_rows):
            val = ws.cell(row=r, column=col_idx).value
            if val is not None and str(val).strip():
                out.add(r)
        wb.close()
        return out

    @staticmethod
    def count_filled(
        filepath:  str,
        col_idx:   int,
        start_row: int,
        num_rows:  int,
    ) -> int:
        return len(ExcelReader.filled_rows(filepath, col_idx, start_row, num_rows))

    @staticmethod
    def preview(
        filepath:   str,
        col_labels: list[tuple[int, str]],
        start_row:  int,
        n:          int = 3,
    ) -> list[dict]:
        wb   = load_workbook(filepath, data_only=True)
        ws   = wb.active
        rows = []
        for r in range(start_row, start_row + n):
            row_data: dict = {"_row": r}
            for col_idx, label in col_labels:
                val = ws.cell(row=r, column=col_idx).value
                row_data[label] = str(val).strip() if val is not None else "(empty)"
            rows.append(row_data)
        wb.close()
        return rows

    @staticmethod
    def scan_directory(directory: str = ".") -> list[str]:
        files = sorted(
            glob.glob(os.path.join(directory, "*.xlsx")) +
            glob.glob(os.path.join(directory, "*.xls"))
        )
        return [os.path.basename(f) for f in files]

    @staticmethod
    def parse_cell_ref(ref: str) -> tuple[int | None, int | None]:
        import re
        m = re.match(r'^([A-Za-z]{1,3})(\d+)$', ref.strip())
        if not m:
            return None, None
        try:
            col = column_index_from_string(m.group(1).upper())
            row = int(m.group(2))
            return (col, row) if row >= 1 else (None, None)
        except Exception:
            return None, None


# ── Async write queue ─────────────────────────────────────────────────────────

class _WriteJob:
    """A single write job: {col_idx: {row_num: text}}."""
    __slots__ = ("writes",)

    def __init__(self, writes: dict[int, dict[int, str]]) -> None:
        self.writes = writes


_SENTINEL = object()   # signals write thread to stop


class _AsyncWriteThread(threading.Thread):
    """
    Background thread that owns all disk writes.

    Workers never wait for this thread — they just enqueue jobs.
    This thread drains the queue sequentially, accumulating rows
    in memory and flushing to disk every CHECKPOINT_ROWS rows.

    Design:
      - Accumulate {col: {row: text}} in self._pending
      - Count pending rows; flush when >= CHECKPOINT_ROWS
      - On _SENTINEL: flush remaining and exit
    """

    def __init__(self, filepath: str) -> None:
        super().__init__(daemon=True, name="excel-writer")
        self._filepath = filepath
        self._queue: queue.Queue = queue.Queue()
        self._pending: dict[int, dict[int, str]] = {}
        self._pending_rows: int = 0
        self._error: Exception | None = None

    def enqueue(self, writes: dict[int, dict[int, str]]) -> None:
        """Non-blocking. Called by worker threads."""
        self._queue.put(_WriteJob(writes))

    def stop_and_join(self) -> None:
        """
        Signal stop, wait until all queued jobs are written, then join.
        Called by commit().
        """
        self._queue.put(_SENTINEL)
        self.join()
        if self._error:
            raise self._error

    def run(self) -> None:
        """Drain queue → accumulate → flush when checkpoint reached."""
        try:
            while True:
                try:
                    item = self._queue.get(timeout=0.5)
                except queue.Empty:
                    # Flush any partial checkpoint if queue has been idle
                    if self._pending_rows > 0:
                        self._flush_to_disk()
                    continue

                if item is _SENTINEL:
                    # Final flush before exit
                    if self._pending_rows > 0:
                        self._flush_to_disk()
                    break

                # Merge job into pending buffer
                job: _WriteJob = item
                for col_idx, results in job.writes.items():
                    if col_idx not in self._pending:
                        self._pending[col_idx] = {}
                    self._pending[col_idx].update(results)
                    self._pending_rows += len(results)

                # Checkpoint flush
                if self._pending_rows >= CHECKPOINT_ROWS:
                    self._flush_to_disk()

        except Exception as e:
            self._error = e

    def _flush_to_disk(self) -> None:
        """Atomic write: load → patch → save .tmp → replace."""
        if not self._pending:
            return
        tmp = self._filepath + ".tmp"
        try:
            wb = load_workbook(self._filepath)
            ws = wb.active
            for col_idx, results in self._pending.items():
                for row_num, text in results.items():
                    ws.cell(row=row_num, column=col_idx, value=text)
            wb.save(tmp)
            wb.close()
            os.replace(tmp, self._filepath)
        except Exception:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            raise
        finally:
            self._pending.clear()
            self._pending_rows = 0


# ── Writer (public API — unchanged interface) ─────────────────────────────────

class ExcelWriter:
    """
    Thread-safe Excel writer backed by an async write thread.

    REWORKED v3.2:
      flush() is now O(1) non-blocking for worker threads.
      A dedicated background thread handles all disk writes.
      Workers never wait for I/O → true 20-parallel processing.

    Public interface unchanged from v3.0/v3.1.
    """

    def __init__(
        self,
        filepath:    str,
        mode:        str = "safe",
        buffer_size: int = 5,
    ) -> None:
        self._filepath    = filepath
        self._mode        = mode
        self._buffer_size = buffer_size
        self._lock        = threading.Lock()

        # Per-instance write thread (started on first flush or at init)
        self._writer = _AsyncWriteThread(filepath)
        self._writer.start()

        # Buffered mode state (per-writer accumulator, not per-worker)
        self._buffer:      dict[int, dict[int, str]] = {}
        self._batch_count: int = 0

    # ── Public interface ──────────────────────────────────────────────────────

    def flush(self, results: dict[int, str], col_idx: int) -> None:
        """
        Non-blocking for worker threads.
        Enqueues write job to background thread immediately (safe mode)
        or accumulates until buffer_size batches (buffered mode).
        """
        if not results:
            return

        if self._mode == "safe":
            # O(1): just enqueue — worker never blocked
            self._writer.enqueue({col_idx: results})
        else:
            with self._lock:
                if col_idx not in self._buffer:
                    self._buffer[col_idx] = {}
                self._buffer[col_idx].update(results)
                self._batch_count += 1
                if self._batch_count >= self._buffer_size:
                    self._writer.enqueue(dict(self._buffer))
                    self._buffer.clear()
                    self._batch_count = 0

    def flush_multi(self, writes: dict[int, dict[int, str]]) -> None:
        """Batch write: {col_idx: {row_num: text}}."""
        if not writes:
            return
        if self._mode == "safe":
            self._writer.enqueue(writes)
        else:
            with self._lock:
                for col_idx, results in writes.items():
                    if col_idx not in self._buffer:
                        self._buffer[col_idx] = {}
                    self._buffer[col_idx].update(results)
                self._batch_count += 1
                if self._batch_count >= self._buffer_size:
                    self._writer.enqueue(dict(self._buffer))
                    self._buffer.clear()
                    self._batch_count = 0

    def commit(self) -> None:
        """
        Flush all remaining buffered data and wait for write thread to finish.
        Must be called at end of job.
        """
        with self._lock:
            if self._buffer:
                self._writer.enqueue(dict(self._buffer))
                self._buffer.clear()
                self._batch_count = 0

        # Signal write thread to drain and exit, then wait
        self._writer.stop_and_join()

    def col_letter(self, col_idx: int) -> str:
        return get_column_letter(col_idx)
