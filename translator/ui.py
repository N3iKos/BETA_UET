"""
ui.py — Shared UI helpers: logging, progress bar, input, formatting.
No business logic. Imported by any module that needs terminal output.
"""

from __future__ import annotations

import shutil
import sys
import time

from .config import (
    B, BL, C2, CY, GR, GY, MG, R, RD, WH, YL,
)

NAV_CMDS    = {"back", "b", "0"}
CANCEL_CMDS = {"cancel", "quit", "exit", "q"}


# ── Terminal helpers ──────────────────────────────────────────────────────────

def term_width() -> int:
    return min(shutil.get_terminal_size((80, 24)).columns, 88)


def divider(char: str = "─", color: str = GY) -> None:
    print(f"{color}{char * term_width()}{R}")


def print_banner() -> None:
    w = term_width()
    print(f"\n{GY}{'═' * w}{R}")
    print(f"{WH}{B}  Universal Excel Translator  v3.0{R}")
    print(f"{GY}  Powered by Gemini · Groq · Cerebras{R}")
    print(f"{GY}{'═' * w}{R}\n")


def print_step(title: str, color: str = CY) -> None:
    w = term_width()
    print(f"\n{color}{'─' * w}{R}")
    print(f"{color}{B}  {title}{R}")
    print(f"{color}{'─' * w}{R}\n")


def print_menu(options: list[str], title: str | None = None, color: str = WH) -> None:
    if title:
        print(f"  {B}{YL}{title}{R}")
    for i, opt in enumerate(options, 1):
        print(f"  {GY}[{i}]{R}  {color}{opt}{R}")
    print()


# ── Structured log ────────────────────────────────────────────────────────────

def log_info(msg: str)   -> None: print(f"  {CY}[INFO]{R}   {GY}{msg}{R}")
def log_ok(msg: str)     -> None: print(f"  {GR}[OK]{R}     {WH}{msg}{R}")
def log_warn(msg: str)   -> None: print(f"  {YL}[WARN]{R}   {YL}{msg}{R}")
def log_err(msg: str)    -> None: print(f"  {RD}[ERROR]{R}  {RD}{msg}{R}")
def log_proc(msg: str)   -> None: print(f"  {BL}[PROC]{R}   {msg}")
def log_write(msg: str)  -> None: print(f"  {GY}[WRITE]{R}  {GY}{msg}{R}")
def log_repair(msg: str) -> None: print(f"  {MG}[REPAIR]{R} {msg}")
def log_fail(msg: str)   -> None: print(f"  {RD}[FAIL]{R}   {RD}{msg}{R}")


# ── Progress bar ──────────────────────────────────────────────────────────────

def progress_bar(
    current: int,
    total:   int,
    width:   int = 36,
    label:   str = "",
    tokens:  int = 0,
) -> str:
    pct    = current / total if total > 0 else 0
    filled = int(width * pct)
    bar    = f"{GR}{'█' * filled}{GY}{'░' * (width - filled)}{R}"
    extra  = f"  {GY}{label}{R}" if label else ""
    tok_str = f"  {GY}tok:{WH}{tokens:,}{R}" if tokens > 0 else ""
    return f"  [{bar}] {WH}{current}/{total}{R} {GY}({pct:.0%}){R}{extra}{tok_str}"


# ── Text helpers ──────────────────────────────────────────────────────────────

def truncate(text: str, n: int = 42) -> str:
    text = str(text).replace("\n", "↵").replace("\t", "→")
    return text if len(text) <= n else text[:n - 1] + "…"


def mask_key(key: str) -> str:
    key = key.strip()
    if len(key) > 8:
        return f"{key[:4]}{'*' * (len(key) - 8)}{key[-4:]}"
    return "****"


def countdown(seconds: int, label: str = "Cooldown") -> None:
    """Animated countdown with progress bar."""
    total = max(int(seconds), 1)
    bar_w = 20
    frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
    for remaining in range(total, 0, -1):
        elapsed  = total - remaining
        filled   = int(bar_w * elapsed / total)
        bar      = f"{GY}{'█' * filled}{'░' * (bar_w - filled)}{R}"
        spinner  = frames[elapsed % len(frames)]
        mins, s  = divmod(remaining, 60)
        time_str = f"{mins}m{s:02d}s" if mins else f"{s}s"
        print(
            f"\r  {YL}{spinner}{R} {GY}{label}:{R} [{bar}] "
            f"{YL}{time_str}{R} remaining   ",
            end="", flush=True,
        )
        time.sleep(1)
    print(f"\r{' ' * 60}\r", end="", flush=True)


# ── Navigation input ──────────────────────────────────────────────────────────

def nav_input(prompt: str, allow_empty: bool = False) -> str:
    """
    Standard input with back/cancel handling.
    Returns: stripped string, 'BACK', or 'CANCEL'.
    """
    try:
        val = input(f"  {CY}{prompt}{R}  ")
    except (EOFError, KeyboardInterrupt):
        return "CANCEL"

    stripped = val.strip()
    lower    = stripped.lower()

    if lower in CANCEL_CMDS:
        print()
        if _confirm("Confirm cancel — all progress will be lost. [y/N]: "):
            print(f"\n  {YL}Cancelled. Goodbye.{R}\n")
            sys.exit(0)
        return nav_input(prompt, allow_empty)

    if lower in NAV_CMDS:
        return "BACK"

    if not allow_empty and stripped == "":
        log_err("Input cannot be empty.")
        return nav_input(prompt, allow_empty)

    return stripped


def nav_choose(options: list, prompt: str = "Select: ", allow_back: bool = True):
    """Choose from numbered list. Returns 0-based index, 'BACK', or 'CANCEL'."""
    while True:
        raw = nav_input(prompt)
        if raw == "BACK":
            if allow_back:
                return "BACK"
            log_err("Cannot go back at this step.")
            continue
        if raw == "CANCEL":
            return "CANCEL"
        try:
            idx = int(raw) - 1
            if 0 <= idx < len(options):
                return idx
        except ValueError:
            pass
        log_err(f"Enter a number between 1 and {len(options)}.")


def _confirm(prompt: str = "Continue? [Y/n]: ") -> bool:
    try:
        ans = input(f"  {YL}{prompt}{R}").strip().lower()
        return ans in ("", "y", "yes")
    except (EOFError, KeyboardInterrupt):
        return False
