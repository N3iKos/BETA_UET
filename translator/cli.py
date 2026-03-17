"""
cli.py — WorkflowManager with quick-mode and full-mode.

Quick-mode:  provider + key + model + file + col + language + preset → run
             Skips: batch size, worker count, retry config, write mode, debug log
             All skipped options use sensible defaults from JobConfig.

Full-mode:   all options configurable

Both modes share the same step functions — quick-mode just skips optional steps.
"""

from __future__ import annotations

import os
import shutil
import signal
import sys
import time

from .config import DEFAULT_BATCH_SIZE, PRESETS, PROVIDERS
from .engine import ProcessingEngine
from .excel_io import ExcelReader, ExcelWriter
from .key_pool import UniversalKeyPool
from .models import JobConfig
from .providers import get_provider
from .ui import (
    _confirm,
    divider,
    log_err,
    log_info,
    log_ok,
    log_warn,
    mask_key,
    nav_choose,
    nav_input,
    print_banner,
    print_menu,
    print_step,
    progress_bar,
    truncate,
)
from .vault import VaultManager

from .config import B, C2, GR, GY, MG, R, RD, WH, YL, CY


class WorkflowManager:
    """
    Manages the interactive CLI session.
    Supports quick-mode (minimal questions) and full-mode (all options).
    """

    def __init__(self) -> None:
        self.session: dict = {
            "provider_idx": None,
            "keys":         [],
            "model":        None,
            "repair_model": None,
            "cli_mode":     None,   # "quick" | "full"
        }
        self.job: dict = {}

    # ── Session helpers ───────────────────────────────────────────────────────

    def _provider(self) -> dict:
        return PROVIDERS[self.session["provider_idx"]]

    def _is_quick(self) -> bool:
        return self.session.get("cli_mode") == "quick"

    # ── Step: CLI mode ────────────────────────────────────────────────────────

    def step_cli_mode(self):
        print_step("Select Mode")
        print(f"  {GY}Quick mode{R}  — provider + key + model + file + col + language + preset\n"
              f"             All other options use defaults.\n")
        print(f"  {WH}Full mode{R}   — configure everything: batch size, workers, retry, write mode, etc.\n")
        print_menu(["Quick mode", "Full mode"], title="CLI Mode:")
        choice = nav_choose(["quick", "full"], "Mode [1-2]: ", allow_back=False)
        if choice == "CANCEL":
            return "CANCEL"
        self.session["cli_mode"] = "quick" if choice == 0 else "full"
        log_ok(f"Mode: {'Quick' if self._is_quick() else 'Full'}")
        return "OK"

    # ── Step: Provider ────────────────────────────────────────────────────────

    def step_provider(self):
        print_step("Select Provider")
        labels = [p["label"] for p in PROVIDERS]
        print_menu(labels, title="Available providers:")
        result = nav_choose(PROVIDERS, "Provider [1-3]: ", allow_back=False)
        if result in ("BACK", "CANCEL"):
            return result
        self.session["provider_idx"] = result
        log_ok(f"Provider: {PROVIDERS[result]['label']}")
        return "OK"

    # ── Step: API Keys ────────────────────────────────────────────────────────

    def step_apikeys(self):
        print_step("API Keys")
        p = self._provider()
        log_info(f"Provider: {p['label']}   Key format: {p['api_key_hint']}")
        vault_status = "found" if VaultManager.exists() else "not found"
        log_info(f"Vault: [{vault_status}]")
        print()
        print_menu(["Load from vault", "Input manually", "Manage vault"], title="Options:")
        choice = nav_choose(["load", "manual", "manage"], "Select [1-3]: ")
        if choice in ("BACK", "CANCEL"):
            return choice

        if choice == 0:
            return self._vault_load()
        elif choice == 1:
            return self._keys_manual()
        else:
            self._vault_manage()
            return "BACK"

    def _vault_load(self):
        for attempt in range(1, 4):
            pw = nav_input(f"Master password (attempt {attempt}/3): ")
            if pw in ("BACK", "CANCEL"):
                return pw
            keys = VaultManager.load_keys(self._provider()["key"], pw)
            if keys is None:
                log_err("Wrong password.")
                if attempt == 3:
                    log_warn("Too many failed attempts.")
                    return "BACK"
            elif not keys:
                log_warn(f"No keys saved for {self._provider()['label']}.")
                return "BACK"
            else:
                for i, k in enumerate(keys, 1):
                    log_ok(f"Key #{i}: {mask_key(k)}")
                self.session["keys"] = keys
                log_ok(f"{len(keys)} key(s) loaded.")
                return "OK"
        return "BACK"

    def _keys_manual(self):
        log_info("Enter keys one per line. Leave empty to finish.")
        keys, idx = [], 1
        while True:
            raw = nav_input(f"Key #{idx} (empty = done): ", allow_empty=True)
            if raw == "BACK":
                if keys:
                    break
                return "BACK"
            if raw == "CANCEL":
                return "CANCEL"
            if raw == "":
                if not keys:
                    log_err("Enter at least one key.")
                    continue
                break
            keys.append(raw)
            log_ok(f"Added: {mask_key(raw)}")
            idx += 1

        if _confirm("Save keys to vault? [y/N]: "):
            pw = nav_input("Master password: ")
            if pw not in ("BACK", "CANCEL"):
                ok = VaultManager.save_keys(self._provider()["key"], keys, pw)
                log_ok("Saved.") if ok else log_err("Wrong password — not saved.")

        self.session["keys"] = keys
        log_ok(f"{len(keys)} key(s) ready.")
        return "OK"

    def _vault_manage(self):
        if not VaultManager.exists():
            log_warn("No vault file found.")
            return
        pw = nav_input("Master password: ")
        if pw in ("BACK", "CANCEL"):
            return
        data = VaultManager.load_all(pw)
        if data is None:
            log_err("Wrong password.")
            return

        while True:
            print()
            print_menu(
                ["Show all keys", "Add keys", "Delete provider keys",
                 "Check key capacity", "Change master password", "Back"],
                title="Vault Manager"
            )
            choice = nav_choose(
                ["show", "add", "delete", "check", "change", "back"], "Select: "
            )
            if choice in ("BACK", "CANCEL", 5):
                break
            if choice == 0:
                print()
                for prov in PROVIDERS:
                    keys   = data.get(prov["key"], [])
                    masked = ", ".join(mask_key(k) for k in keys) if keys else "(none)"
                    print(f"  {GY}{prov['label']:<16}{R}  {WH}{masked}{R}")
                print()
            elif choice == 1:
                labels = [p["label"] for p in PROVIDERS]
                print_menu(labels, title="Select provider:")
                pi = nav_choose(PROVIDERS, "Provider: ")
                if pi in ("BACK", "CANCEL"):
                    continue
                pkey, new_keys = PROVIDERS[pi]["key"], data.get(PROVIDERS[pi]["key"], [])
                idx = len(new_keys) + 1
                while True:
                    k = nav_input(f"Key #{idx} (empty = done): ", allow_empty=True)
                    if k in ("BACK", "CANCEL") or k == "":
                        break
                    new_keys.append(k)
                    log_ok(f"Added: {mask_key(k)}")
                    idx += 1
                data[pkey] = new_keys
                VaultManager.save_all(data, pw)
                log_ok("Vault updated.")
            elif choice == 2:
                labels = [p["label"] for p in PROVIDERS]
                print_menu(labels, title="Select provider to delete:")
                pi = nav_choose(PROVIDERS, "Provider: ")
                if pi in ("BACK", "CANCEL"):
                    continue
                pkey = PROVIDERS[pi]["key"]
                if _confirm(f"Delete all keys for {PROVIDERS[pi]['label']}? [y/N]: "):
                    data.pop(pkey, None)
                    VaultManager.save_all(data, pw)
                    log_ok("Deleted.")
            elif choice == 3:
                # Check key capacity — Cerebras only for now
                labels = [p["label"] for p in PROVIDERS]
                print_menu(labels, title="Select provider to check:")
                pi = nav_choose(PROVIDERS, "Provider: ")
                if pi in ("BACK", "CANCEL"):
                    continue
                prov    = PROVIDERS[pi]
                pkey    = prov["key"]
                keys    = data.get(pkey, [])
                if not keys:
                    log_warn(f"No keys found for {prov['label']}.")
                    continue
                self._check_key_capacity(pkey, keys)
            elif choice == 4:
                new_pw = nav_input("New password: ")
                if new_pw in ("BACK", "CANCEL"):
                    continue
                conf = nav_input("Confirm: ")
                if conf in ("BACK", "CANCEL"):
                    continue
                if new_pw != conf:
                    log_err("Passwords do not match.")
                    continue
                VaultManager.save_all(data, new_pw)
                pw = new_pw
                log_ok("Password changed.")

    def _check_key_capacity(self, provider_key: str, keys: list) -> None:
        """
        Check RPD/TPM remaining for all keys of a provider.
        Shows a table with remaining capacity and estimates.
        """
        import requests as _req
        from .config import PROVIDERS, MODEL_LIMITS, MODEL_LIMITS_DEFAULT

        try:
            cfg = next(p for p in PROVIDERS if p["key"] == provider_key)
        except StopIteration:
            log_err(f"Provider {provider_key} not found.")
            return

        url   = cfg["url_generate"]
        model = self.session.get("model", "")

        # Pick a small model for the ping if current model unknown
        if not model:
            if provider_key == "cerebras":
                model = "llama3.1-8b"
            else:
                model = ""

        limits    = MODEL_LIMITS.get(model, MODEL_LIMITS_DEFAULT)
        rpd_limit = limits.get("rpd", 14_400)
        tpm_limit = limits.get("tpm", 30_000)

        print()
        print_step(f"Key Capacity — {cfg['label']}")
        log_info(f"Checking {len(keys)} key(s)...")
        print()

        total_rpd = 0
        active    = 0

        for key in keys:
            tag = f"...{key[-4:]}"
            try:
                resp = _req.post(
                    url,
                    headers={"Authorization": f"Bearer {key}",
                             "Content-Type": "application/json"},
                    json={"model": model,
                          "messages": [{"role": "user", "content": "hi"}],
                          "max_completion_tokens": 1},
                    timeout=10,
                )
                hdrs = dict(resp.headers)

                def hdr_int(names):
                    for n in names:
                        v = hdrs.get(n, "").strip()
                        if v.isdigit():
                            return int(v)
                    return -1

                rpd_rem = hdr_int(["x-ratelimit-remaining-requests-day",
                                   "x-ratelimit-remaining-requests"])
                tpm_rem = hdr_int(["x-ratelimit-remaining-tokens-minute",
                                   "x-ratelimit-remaining-tokens"])
                tpm_rst = hdr_int(["x-ratelimit-reset-tokens-minute"])

                ok = resp.status_code in (200, 429)
                if ok and rpd_rem >= 0:
                    total_rpd += rpd_rem
                    active    += 1

                rpd_pct = rpd_rem / max(rpd_limit, 1) * 100 if rpd_rem >= 0 else 0
                tpm_pct = tpm_rem / max(tpm_limit, 1) * 100 if tpm_rem >= 0 else 0

                rpd_col = GR if rpd_pct > 20 else YL if rpd_pct > 5 else RD
                tpm_col = GR if tpm_pct > 20 else YL if tpm_pct > 5 else RD
                sta_col = GR if ok else RD
                sta_str = "✓" if ok else "✗"

                rpd_str = f"{rpd_col}{rpd_rem:>6,}{R}/{rpd_limit:,}" if rpd_rem >= 0 else f"{GY}{'?':>6}{R}"
                tpm_str = f"{tpm_col}{tpm_rem:>6,}{R}/{tpm_limit:,}" if tpm_rem >= 0 else f"{GY}{'?':>6}{R}"
                rst_str = f"  {GY}(reset {tpm_rst}s){R}" if tpm_rst > 0 else ""

                print(f"  {sta_col}{sta_str}{R}  {GY}{tag}{R}  "
                      f"RPD: {rpd_str}  "
                      f"TPM: {tpm_str}{rst_str}")

            except Exception as e:
                print(f"  {RD}✗{R}  {GY}{tag}{R}  {RD}Error: {e}{R}")

        # Summary
        print()
        print(f"  {GY}{'─'*50}{R}")
        print(f"  Active keys      : {GR if active > 0 else RD}{active}/{len(keys)}{R}")
        print(f"  Total RPD remain : {WH}{total_rpd:,}{R}")

        if total_rpd > 0:
            # Estimate based on actual tok/row from last session or fallback
            tok_per_row = 104   # from actual benchmark
            batch_size  = 50
            est_requests = total_rpd
            est_rows     = est_requests * batch_size
            print(f"  Est. rows today  : {WH}~{est_rows:,}{R} {GY}(batch {batch_size}, ~{tok_per_row} tok/row){R}")
        print()

    # ── Step: Model ───────────────────────────────────────────────────────────

    def step_model(self):
        print_step("Select Model")
        p   = self._provider()
        key = self.session["keys"][0]
        log_info("Fetching available models...")
        try:
            provider = get_provider(p["key"])
            models   = provider.list_models(key)
        except Exception as e:
            log_err(f"Failed to fetch models: {e}")
            log_info("Enter model name manually.")
            models = []

        if models:
            print_menu(models[:30], title="Available models (first 30):")
            raw = nav_input("Model name or number: ")
            if raw in ("BACK", "CANCEL"):
                return raw
            try:
                idx = int(raw) - 1
                if 0 <= idx < len(models):
                    self.session["model"] = models[idx]
                else:
                    self.session["model"] = raw
            except ValueError:
                self.session["model"] = raw
        else:
            raw = nav_input("Model name: ")
            if raw in ("BACK", "CANCEL"):
                return raw
            self.session["model"] = raw

        log_ok(f"Translate model: {self.session['model']}")

        # Fetch and display model limits
        self._display_model_limits()
        return "OK"

    def _get_limits(self, model: str) -> tuple[dict, str]:
        """
        Returns (limits_dict, source) where source is 'live' or 'hardcoded'.
        Live fetch with 3s timeout, fallback to hardcoded.
        """
        from .config import MODEL_LIMITS, MODEL_LIMITS_DEFAULT
        from .providers import get_provider

        p_key   = self._provider()["key"]
        api_key = self.session["keys"][0]

        # Try live fetch first
        try:
            provider = get_provider(p_key)
            live = provider.fetch_limits(api_key, model, timeout=3.0)
            if live and any(live.get(k, 0) > 0 for k in ("rpm", "tpm")):
                # Merge with hardcoded for any missing fields
                base = MODEL_LIMITS.get(model, MODEL_LIMITS_DEFAULT).copy()
                base.update({k: v for k, v in live.items() if v > 0})
                return base, "live"
        except Exception:
            pass

        # Fallback to hardcoded
        limits = MODEL_LIMITS.get(model, MODEL_LIMITS_DEFAULT).copy()
        return limits, "hardcoded"

    def _display_model_limits(self) -> None:
        """Fetch and display model limits box after model selection."""
        model   = self.session.get("model", "")
        n_keys  = len(self.session.get("keys", []))
        if not model or n_keys == 0:
            return

        limits, source = self._get_limits(model)
        src_tag = f"{GR}[live ✓]{R}" if source == "live" else f"{GY}[estimated]{R}"
        shared  = limits.get("shared_quota", False)

        rpm = limits.get("rpm", 0)
        rpd = limits.get("rpd", 0)
        tpm = limits.get("tpm", 0)
        tpd = limits.get("tpd", 0)

        def fmt(n: int) -> str:
            if n == 0:     return f"{GY}—{R}"
            if n >= 1_000_000: return f"{WH}{n/1_000_000:.1f}M{R}"
            if n >= 1_000:     return f"{WH}{n//1_000}K{R}"
            return f"{WH}{n}{R}"

        W = 54
        line  = f"  {GY}{'─'*W}{R}"
        print()
        print(f"  {GY}┌{'─'*W}┐{R}")
        print(f"  {GY}│{R}  {CY}Model Limits:{R} {WH}{model[:30]}{R}  {src_tag}")
        if shared:
            print(f"  {GY}│{R}  {YL}⚠ Gemini: limits shared per project, not per key{R}")
        print(line.replace("─", "─"))
        print(f"  {GY}│{R}  {GY}{'Per Key':<22}{'Requests':>12}    {'Tokens':>12}{R}")
        print(f"  {GY}│{R}  {'':22}  {fmt(rpm):>12}  /min  {fmt(tpm):>12}  /min")
        print(f"  {GY}│{R}  {'':22}  {fmt(rpd):>12}  /day  {fmt(tpd):>12}  /day")
        print(f"  {GY}│{R}")

        if not shared and n_keys > 1:
            mul = n_keys
            print(f"  {GY}│{R}  {GY}{'With '+str(n_keys)+' keys':<22}{'Requests':>12}    {'Tokens':>12}{R}")
            print(f"  {GY}│{R}  {'':22}  {fmt(rpm*mul):>12}  /min  {fmt(tpm*mul):>12}  /min")
            print(f"  {GY}│{R}  {'':22}  {fmt(rpd*mul):>12}  /day  {fmt(tpd*mul):>12}  /day")
        elif shared and n_keys > 1:
            print(f"  {GY}│{R}  {GY}{'With '+str(n_keys)+' keys':<22}  (shared quota — no multiplication){R}")

        print(f"  {GY}└{'─'*W}┘{R}")
        print()

        # Cache limits for Smart Quick Mode
        self.session["_limits"] = limits

    # ── Step: Reasoning control ──────────────────────────────────────────────

    def step_reasoning(self):
        """Show reasoning options only if selected model supports it."""
        from .config import REASONING_SUPPORT
        model = self.session.get("model", "")
        r_cfg = REASONING_SUPPORT.get(model)

        if not r_cfg:
            self.session["reasoning_effort"] = ""
            return "SKIP"

        # Quick mode: auto-apply the optimal low-effort setting
        if self._is_quick():
            effort = r_cfg.get("quick_default", "")
            self.session["reasoning_effort"] = effort
            if effort:
                log_ok(f"Reasoning: {effort}  (quick mode — minimal tokens)")
            return "SKIP"

        print_step("Reasoning Mode")
        r_type   = r_cfg["type"]
        options  = r_cfg["options"]
        default  = r_cfg.get("default", options[0])
        def_idx  = options.index(default) + 1 if default in options else 1

        log_info(f"Model {model} supports reasoning control ({r_type}-based).")
        print()
        if r_type == "effort":
            print(f"  {GY}Reasoning effort controls thinking depth:{R}")
            print(f"  {GY}Higher = better quality, slower, more tokens.{R}")
        else:
            bmap = r_cfg.get("budget_map", {})
            print(f"  {GY}Reasoning budget controls thinking tokens:{R}")
            for k, v in bmap.items():
                label = "disabled" if v == 0 else ("auto" if v == -1 else f"{v:,} tokens")
                print(f"  {GY}  {k:<8} → {label}{R}")
        print()

        print_menu(options, title="Reasoning options:")
        raw = nav_input(
            f"Select [1-{len(options)}] (default {def_idx}={default}, Enter=use default): ",
            allow_empty=True,
        )
        if raw in ("BACK", "CANCEL"):
            return raw

        if raw.strip() == "":
            chosen = default
        else:
            try:
                idx = int(raw) - 1
                chosen = options[idx] if 0 <= idx < len(options) else default
            except ValueError:
                chosen = default

        self.session["reasoning_effort"] = chosen
        log_ok(f"Reasoning: {chosen}")
        return "OK"

    # ── Step: Operation mode ──────────────────────────────────────────────────

    def step_op_mode(self):
        print_step("Operation Mode")
        ops = [
            ("translate",               "Translate"),
            ("translate_context",       "Translate with context column"),
            ("repair",                  "Repair only"),
            ("repair_compare",          "Repair + compare with original"),
            ("repair_compare_context",  "Repair + compare + context"),
            ("retranslate_failed",      "Retranslate Failed/Empty/Short rows"),
        ]
        print_menu([label for _, label in ops], title="Mode:")
        choice = nav_choose(ops, "Mode [1-6]: ")
        if choice in ("BACK", "CANCEL"):
            return choice
        self.job["op_mode"] = ops[choice][0]
        log_ok(f"Mode: {ops[choice][1]}")
        return "OK"

    # ── Step: Repair model (full mode only) ───────────────────────────────────

    def step_repair_model(self):
        if self._is_quick():
            self.session["repair_model"] = ""
            return "SKIP"
        if "repair" not in self.job.get("op_mode", "") and not self.job.get("with_repair"):
            self.session["repair_model"] = ""
            return "SKIP"

        print_step("Repair Model")
        log_info(f"Translate model: {self.session['model']}")
        log_info("Leave empty to use same model for repair.")
        raw = nav_input("Repair model (empty = same): ", allow_empty=True)
        if raw in ("BACK", "CANCEL"):
            return raw
        self.session["repair_model"] = raw.strip()
        if raw.strip():
            log_ok(f"Repair model: {raw.strip()}")
        else:
            log_ok(f"Repair model: (same as translate model)")
        return "OK"

    # ── Step: File ────────────────────────────────────────────────────────────

    def step_file(self):
        print_step("Select File")
        xlsx_files = ExcelReader.scan_directory(".")
        if xlsx_files:
            print_menu(xlsx_files, title="Excel files in current directory:")
        raw = nav_input("Filename or path: ")
        if raw in ("BACK", "CANCEL"):
            return raw
        # Try numbered selection
        try:
            idx = int(raw) - 1
            if 0 <= idx < len(xlsx_files):
                raw = xlsx_files[idx]
        except ValueError:
            pass
        if not os.path.isfile(raw):
            log_err(f"File not found: {raw}")
            return "BACK"
        self.job["src_path"] = raw

        # Output path
        base, ext = os.path.splitext(raw)
        default_out = f"{base}_translated{ext}"
        log_info(f"Default output: {default_out}")
        out_raw = nav_input(f"Output file (empty = {default_out}): ", allow_empty=True)
        if out_raw in ("BACK", "CANCEL"):
            return out_raw
        out_path = out_raw.strip() or default_out

        # Copy source to output if not exists
        if not os.path.isfile(out_path):
            shutil.copy2(raw, out_path)
            log_ok(f"Created: {out_path}")
        self.job["out_path"] = out_path
        log_ok(f"Source: {raw}  →  Output: {out_path}")
        return "OK"

    # ── Step: Columns ─────────────────────────────────────────────────────────

    def step_columns(self):
        print_step("Columns & Range")

        # Preview
        try:
            wb   = __import__("openpyxl").load_workbook(self.job["src_path"], data_only=True)
            ws   = wb.active
            headers = [ws.cell(row=1, column=c).value for c in range(1, min(ws.max_column + 1, 20))]
            wb.close()
            log_info("Row 1 headers: " + "  |  ".join(
                f"{i+1}:{str(h)[:12]}" for i, h in enumerate(headers) if h
            ))
        except Exception:
            pass

        detected_start_row = [None]  # mutable container for nonlocal-like behavior

        def get_col(prompt: str, allow_empty: bool = False):
            """
            Accept: D (letter), 4 (number), D15217 (cell ref).
            If cell ref given, auto-extracts row number as start_row.
            """
            while True:
                raw = nav_input(prompt, allow_empty=allow_empty)
                if raw in ("BACK", "CANCEL"):
                    return raw
                if allow_empty and raw.strip() == "":
                    return 0

                # Try full cell reference: D15217, E2, etc.
                col, row = ExcelReader.parse_cell_ref(raw)
                if col:
                    if row and row >= 1:
                        detected_start_row[0] = row
                        log_info(f"Auto-detected start row from cell ref: {row}")
                    return col

                # Plain number = column index
                try:
                    n = int(raw)
                    if n >= 1:
                        return n
                except ValueError:
                    pass

                log_err("Enter column letter (D), number (4), or cell ref (D15217).")

        src_col = get_col("Source column (e.g. D  or  D15217): ")
        if src_col in ("BACK", "CANCEL"):
            return src_col
        self.job["src_col"] = src_col
        auto_start = detected_start_row[0]
        detected_start_row[0] = None

        dst_col = get_col("Destination column (e.g. E  or  E15217): ")
        if dst_col in ("BACK", "CANCEL"):
            return dst_col
        self.job["dst_col"] = dst_col
        if not auto_start and detected_start_row[0]:
            auto_start = detected_start_row[0]
        detected_start_row[0] = None

        # Context column (optional)
        if "context" in self.job.get("op_mode", ""):
            ctx_col = get_col("Context column (empty = skip): ", allow_empty=True)
            if ctx_col in ("BACK", "CANCEL"):
                return ctx_col
            self.job["ctx_col"] = ctx_col or 0
        else:
            self.job["ctx_col"] = 0

        # Repair column
        if "repair" in self.job.get("op_mode", "") or self.job.get("with_repair"):
            repair_col = get_col("Repair output column (empty = skip): ", allow_empty=True)
            if repair_col in ("BACK", "CANCEL"):
                return repair_col
            self.job["repair_col"] = repair_col or 0
        else:
            self.job["repair_col"] = 0

        # Start row — pre-filled if cell ref was used
        default_start = auto_start or 2
        start_raw = nav_input(f"Start row (default {default_start}): ", allow_empty=True)
        if start_raw in ("BACK", "CANCEL"):
            return start_raw
        self.job["start_row"] = int(start_raw) if start_raw.strip().isdigit() else default_start

        # Num rows
        num_raw = nav_input("Number of rows (empty = all): ", allow_empty=True)
        if num_raw in ("BACK", "CANCEL"):
            return num_raw
        if num_raw.strip().isdigit():
            self.job["num_rows"] = int(num_raw)
        else:
            try:
                wb = __import__("openpyxl").load_workbook(self.job["src_path"], data_only=True)
                ws = wb.active
                self.job["num_rows"] = ws.max_row - self.job["start_row"] + 1
                wb.close()
                log_info(f"Auto-detected: {self.job['num_rows']} rows from row {self.job['start_row']}")
            except Exception:
                self.job["num_rows"] = 1000

        log_ok(
            f"src=col{self.job['src_col']}  dst=col{self.job['dst_col']}  "
            f"start_row={self.job['start_row']}  num_rows={self.job['num_rows']}"
        )
        return "OK"

    # ── Step: Language ────────────────────────────────────────────────────────

    def step_language(self):
        print_step("Language")
        src = nav_input("Source language (e.g. English, auto): ")
        if src in ("BACK", "CANCEL"):
            return src
        tgt = nav_input("Target language (e.g. Indonesian): ")
        if tgt in ("BACK", "CANCEL"):
            return tgt
        self.job["src_lang"] = src
        self.job["tgt_lang"] = tgt
        log_ok(f"{src} → {tgt}")
        return "OK"

    # ── Step: Preset ──────────────────────────────────────────────────────────

    def step_preset(self):
        print_step("Translation Style")
        labels = [p["label"] for p in PRESETS]
        print_menu(labels, title="Style presets:")
        choice = nav_choose(PRESETS, "Style [1-8]: ")
        if choice in ("BACK", "CANCEL"):
            return choice
        preset = PRESETS[choice]
        if preset["key"] == "custom":
            raw = nav_input("Custom style prompt: ")
            if raw in ("BACK", "CANCEL"):
                return raw
            self.job["style_prompt"] = raw
        else:
            self.job["style_prompt"] = preset["prompt"]
        log_ok(f"Style: {preset['label']}")
        return "OK"

    def step_prompt_format(self):
        """
        Choose prompt format: plain text [N] or JSON schema (Cerebras only).

        Quick mode: auto-selects JSON for Cerebras, plain for others → SKIP.
        Full mode:  shows option only if provider is Cerebras.
                    Other providers always use plain → SKIP.
        """
        p_key = self._provider()["key"]

        # Quick mode — auto-select
        if self._is_quick():
            if p_key == "cerebras":
                self.job["prompt_format"] = "json"
                log_ok("Prompt format: JSON schema (auto, Cerebras)")
            else:
                self.job["prompt_format"] = "plain"
            return "SKIP"

        # Full mode — only show option for Cerebras
        if p_key != "cerebras":
            self.job["prompt_format"] = "plain"
            return "SKIP"

        print_step("Prompt Format")
        options = [
            ("plain", "Plain text  [N]      — compatible with all providers, regex parse"),
            ("json",  "JSON schema          — Cerebras only, parse failure = 0 (recommended)"),
        ]
        print_menu([label for _, label in options], title="Format:")
        choice = nav_choose(options, "Format [1-2]: ")
        if choice in ("BACK", "CANCEL"):
            return choice

        fmt = options[choice][0]
        self.job["prompt_format"] = fmt
        log_ok(f"Prompt format: {options[choice][1].split('—')[0].strip()}")
        return "OK"

    def _sample_tokens_per_row(self) -> int:
        """
        Estimate TOTAL tokens per row (input + output) by sending a real
        sample request and reading usage.total_tokens from the response.

        Using total_tokens is correct because:
        - Cerebras TPM counts both input AND output tokens
        - wave_delay must account for total token consumption
        - output tokens are ~0.83x input for JP→ID game dialog (from benchmark)

        Formula: tok_per_row = total_tokens / n_sampled_rows

        Samples 20 rows spread across beginning, middle, and end of the file.
        Falls back to 50 (benchmark default for JP dialog) if anything fails.
        """
        FALLBACK  = 50   # from benchmark: 25 JP dialog rows = 1,257 tok → 50 tok/row
        SAMPLE_N  = 20
        TIMEOUT_S = 20   # longer timeout — we need actual output now
        try:
            from .excel_io import ExcelReader
            from .providers import get_provider as _get_prov

            src_path  = self.job.get("src_path", "")
            src_col   = self.job.get("src_col", 0)
            start_row = self.job.get("start_row", 2)
            num_rows  = self.job.get("num_rows", 0)
            if not src_path or not src_col or num_rows < 1:
                return FALLBACK

            # Sample from beginning, middle, and end
            zone    = max(1, num_rows // 3)
            offsets = (
                list(range(0, min(zone, SAMPLE_N // 3)))
                + list(range(zone, zone + SAMPLE_N // 3))
                + list(range(num_rows - SAMPLE_N // 3, num_rows))
            )
            offsets = sorted(set(max(0, o) for o in offsets))[:SAMPLE_N]

            all_samples = ExcelReader.load_rows_at_offsets(
                src_path, src_col, start_row, offsets
            )
            sampled = [(rn, txt) for rn, txt in all_samples if txt.strip()]
            if not sampled:
                return FALLBACK

            from .parser import build_translate_prompt
            prompt = build_translate_prompt(
                rows=sampled,
                src_lang=self.job.get("src_lang", "auto"),
                tgt_lang=self.job.get("tgt_lang", "Indonesian"),
                style_prompt=self.job.get("style_prompt", "Translate accurately."),
                context_rows=None,
                global_context="",
                custom_placeholders="",
                prompt_format="plain",
            )

            model  = self.session.get("model", "")
            keys   = self.session.get("keys", [])
            p_key  = self._provider()["key"]

            import threading

            for key in keys[:3]:
                result_box: list = []
                error_box:  list = []

                def _call(k=key):
                    try:
                        import requests as _req
                        from .config import PROVIDERS
                        cfg = next(p for p in PROVIDERS if p["key"] == p_key)

                        req_body = {
                            "model":       model,
                            "messages":    [{"role": "user", "content": prompt}],
                            "temperature": 0.1,
                        }
                        # Cerebras: set max_completion_tokens to get real output
                        # but cap at reasonable limit to keep sample fast
                        if p_key == "cerebras":
                            req_body["max_completion_tokens"] = len(sampled) * 40

                        resp = _req.post(
                            cfg["url_generate"],
                            headers={
                                "Authorization": f"Bearer {k}",
                                "Content-Type":  "application/json",
                            },
                            json=req_body,
                            timeout=TIMEOUT_S,
                        )
                        if resp.status_code == 200:
                            data        = resp.json()
                            usage       = data.get("usage", {})
                            total_toks  = usage.get("total_tokens", 0)
                            # For Cerebras: subtract cached tokens for accuracy
                            cached_toks = usage.get("prompt_tokens_details", {}).get("cached_tokens", 0)
                            fresh_toks  = total_toks - cached_toks
                            result_box.append(fresh_toks if fresh_toks > 0 else total_toks)
                        else:
                            error_box.append(resp.status_code)
                    except Exception as e:
                        error_box.append(e)

                t = threading.Thread(target=_call, daemon=True)
                t.start()
                t.join(timeout=TIMEOUT_S + 3)

                if t.is_alive():
                    log_warn(f"Sample timeout on key ...{key[-4:]} — trying next key")
                    continue
                if result_box and result_box[0] > 0:
                    total_toks  = result_box[0]
                    n           = len(sampled)
                    tok_per_row = max(10, total_toks // n)
                    return tok_per_row
        except Exception:
            pass
        return FALLBACK

    def _build_option(
        self,
        label:          str,
        batch_size:     int,
        tok_per_row:    int,
        rpm:            int,
        rpd:            int,
        tpm:            int,
        tpd:            int,
        n_keys:         int,
        n_rows:         int,
        reasoning:      str,
    ) -> dict:
        """
        Build a single settings option dict given a batch_size.
        All wave_delay and throughput math is centralised here.
        """
        OVERHEAD     = 300    # fixed prompt overhead tokens per batch
        API_LATENCY  = 2.0    # avg response time (s)

        # Per-provider safety config — Cerebras uses token bucketing so flat
        # buffer is minimal; Groq/Gemini need larger flat buffer for jitter
        from .config import PROVIDER_WAVE_CONFIG
        p_key      = self._provider()["key"]
        wave_cfg   = PROVIDER_WAVE_CONFIG.get(p_key, {"safety_mul": 1.2, "safety_buf": 3.0})
        SAFETY_MUL = wave_cfg["safety_mul"]
        SAFETY_BUF = wave_cfg["safety_buf"]

        # Reasoning multiplier: models with reasoning enabled generate extra
        # thinking tokens on top of the sampled tok_per_row.
        # low effort  ≈ +35% tokens above base
        # medium      ≈ +80%
        # high        ≈ +150%
        # none / off  ≈ +0%
        from .config import REASONING_SUPPORT
        model_  = self.session.get("model", "")
        r_cfg_  = REASONING_SUPPORT.get(model_, {})
        effort_ = r_cfg_.get("quick_default", "") if not reasoning else reasoning
        _REASONING_MUL = {"low": 1.35, "medium": 1.80, "high": 2.50}
        reasoning_mul  = _REASONING_MUL.get(effort_, 1.0)

        # Apply reasoning multiplier to effective token count
        effective_tok_per_row = int(tok_per_row * reasoning_mul)

        # tok_per_batch = total tokens per request (input + output combined)
        # tok_per_row from _sample_tokens_per_row already includes both input
        # and output tokens — no OUTPUT_RATIO needed anymore.
        # OVERHEAD covers system prompt + instruction overhead per batch.
        OVERHEAD      = 300
        tok_per_batch = OVERHEAD + batch_size * effective_tok_per_row

        rpm_delay  = 60.0 / max(rpm, 1)
        tpm_delay  = (60.0 * tok_per_batch / max(tpm, 1)) - API_LATENCY
        wave_delay = round(max(1.0, max(rpm_delay, tpm_delay) * SAFETY_MUL) + SAFETY_BUF, 1)

        n_workers      = n_keys
        time_per_wave  = API_LATENCY + wave_delay
        rows_per_wave  = n_workers * batch_size
        waves_per_hour = int(3600 / time_per_wave)
        rows_per_hour  = rows_per_wave * waves_per_hour

        # Finish time for the actual file
        finish_min = (n_rows / rows_per_hour * 60) if rows_per_hour > 0 else 0

        # Token rate verification
        tok_per_min    = (60.0 / time_per_wave) * tok_per_batch

        # Daily capacity
        requests_needed = -(-n_rows // batch_size)       # ceiling division
        requests_avail  = rpd * n_keys
        tokens_needed   = n_rows * tok_per_row
        tokens_avail    = tpd * n_keys if tpd > 0 else 0

        rpd_ok  = requests_needed <= requests_avail
        tpd_ok  = (tokens_avail == 0) or (tokens_needed <= tokens_avail)
        fits_today = rpd_ok and tpd_ok

        rpd_pct = requests_needed / max(requests_avail, 1) * 100
        tpd_pct = tokens_needed / max(tokens_avail, 1) * 100 if tokens_avail > 0 else 0

        max_attempts = 5 if (rpd == 0 or rpd * n_keys >= 10_000) else 3

        from .config import REASONING_SUPPORT
        model   = self.session.get("model", "")
        r_cfg   = REASONING_SUPPORT.get(model, {})
        r_effort = r_cfg.get("quick_default", "") if not reasoning else reasoning

        return {
            # Job config keys
            "scheduler_mode":  "parallel",
            "n_workers":        n_workers,
            "max_workers":      n_workers,
            "batch_size":       batch_size,
            "wave_delay":       wave_delay,
            "max_attempts":     max_attempts,
            "batch_delay":      0.0,
            "retry_mode":       "cooldown",
            "write_mode":       "safe",
            "buffer_size":      5,
            "temperature":      0.1,
            "reasoning_effort": r_effort,
            # Display metadata
            "_label":           label,
            "_tok_per_row":     tok_per_row,
            "_tok_per_batch":   tok_per_batch,
            "_tok_per_min":     round(tok_per_min, 0),
            "_rows_per_wave":   rows_per_wave,
            "_waves_per_hour":  waves_per_hour,
            "_rows_per_hour":   rows_per_hour,
            "_finish_min":      finish_min,
            "_requests_needed": requests_needed,
            "_requests_avail":  requests_avail,
            "_rpd_pct":         rpd_pct,
            "_tokens_needed":   tokens_needed,
            "_tokens_avail":    tokens_avail,
            "_tpd_pct":         tpd_pct,
            "_fits_today":      fits_today,
            "_rpm":             rpm,
            "_tpm":             tpm,
            "_rpd":             rpd,
            "_reasoning":       r_effort or "off",
            "_rpm_delay":       round(rpm_delay, 1),
            "_tpm_delay":       round(tpm_delay, 1),
        }

    def _calc_smart_settings(self) -> tuple[dict, dict, int]:
        """
        Calculate two preset options (Speed / Stability) based on:
          - Model rate limits
          - Number of API keys
          - Actual row count from file
          - Sampled tokens per row from the file itself

        Returns (speed_option, stability_option, tok_per_row).
        """
        from .config import MODEL_LIMITS, MODEL_LIMITS_DEFAULT

        model  = self.session.get("model", "")
        n_keys = len(self.session.get("keys", []))
        limits = self.session.get("_limits") or MODEL_LIMITS.get(model, MODEL_LIMITS_DEFAULT)

        rpm = limits.get("rpm", 20) or 20
        rpd = limits.get("rpd", 1000) or 1000
        tpm = limits.get("tpm", 6000) or 6000
        tpd = limits.get("tpd", 0)

        n_rows = self.job.get("num_rows", 1000)

        # Sample actual tokens per row from the file
        log_info("Sampling token usage from file (20 rows across start/mid/end)...")
        tok_per_row = self._sample_tokens_per_row()
        log_ok(f"Sample result: ~{tok_per_row} tokens/row")

        # ── Batch size selection ─────────────────────────────────────────────
        # Strategy:
        #   Speed     = largest batch where wave_delay <= MAX_WAVE_DELAY
        #   Stability = half of Speed batch (minimum 5)
        #   Both always differ by at least MIN_DIFF rows.
        #
        # MAX_WAVE_DELAY adapts to tok_per_row so that high-token files
        # (e.g. 150 tok/row) still get two meaningfully different options.
        # We allow up to 45s so speed mode is not artificially capped.

        from .config import PROVIDER_WAVE_CONFIG
        p_key_    = self._provider()["key"]
        wave_cfg_ = PROVIDER_WAVE_CONFIG.get(p_key_, {"safety_mul": 1.2, "safety_buf": 3.0})
        S_MUL     = wave_cfg_["safety_mul"]
        S_BUF     = wave_cfg_["safety_buf"]
        OVERHEAD  = 300
        MAX_WAVE_DELAY = 45.0
        MIN_DIFF       = 5

        def _wave_delay(bs: int) -> float:
            # tok_per_row is already total (input+output) from new sampling
            tok_b = OVERHEAD + bs * tok_per_row
            tpm_d = (60.0 * tok_b / max(tpm, 1)) - 2.0
            rpm_d = 60.0 / max(rpm, 1)
            return round(max(1.0, max(tpm_d, rpm_d) * S_MUL) + S_BUF, 1)

        # Speed: largest batch (5..50) where wave_delay <= MAX_WAVE_DELAY
        best_speed_bs = 5
        for bs in range(50, 4, -1):
            if _wave_delay(bs) <= MAX_WAVE_DELAY:
                best_speed_bs = bs
                break

        # Stability: half of Speed (more conservative batch = fewer parse errors)
        best_stable_bs = max(5, best_speed_bs // 2)

        # Guarantee the two options are always distinct
        if best_stable_bs >= best_speed_bs:
            best_stable_bs = max(5, best_speed_bs - MIN_DIFF)
        if best_stable_bs == best_speed_bs:
            best_stable_bs = max(5, best_speed_bs - MIN_DIFF)

        speed = self._build_option(
            label="Speed", batch_size=best_speed_bs,
            tok_per_row=tok_per_row, rpm=rpm, rpd=rpd,
            tpm=tpm, tpd=tpd, n_keys=n_keys, n_rows=n_rows,
            reasoning="",
        )
        stability = self._build_option(
            label="Stability", batch_size=best_stable_bs,
            tok_per_row=tok_per_row, rpm=rpm, rpd=rpd,
            tpm=tpm, tpd=tpd, n_keys=n_keys, n_rows=n_rows,
            reasoning="",
        )

        return speed, stability, tok_per_row

    def _show_smart_summary(
        self,
        speed:       dict,
        stability:   dict,
        tok_per_row: int,
    ) -> dict | None:
        """
        Display a side-by-side comparison table of Speed vs Stability options.
        Returns the chosen option dict, or None if user picks Custom (full mode).
        """
        model  = self.session.get("model", "")
        n_keys = len(self.session.get("keys", []))
        n_rows = self.job.get("num_rows", 0)

        rpm = speed.get("_rpm", 0)
        tpm = speed.get("_tpm", 0)
        rpd = speed.get("_rpd", 0)

        print_step("Quick Mode — Select Processing Profile")

        # Header info
        print(f"  {GY}Model   :{R}  {WH}{model}{R}")
        print(f"  {GY}Keys    :{R}  {WH}{n_keys}{R}  "
              f"{GY}({rpm} RPM  {tpm//1000}K TPM  {rpd}K RPD  per key){R}")
        print(f"  {GY}File    :{R}  {WH}{n_rows:,}{R} {GY}rows  "
              f"(~{tok_per_row} tok/row  sampled){R}")
        print()

        # Column widths
        W0, W1, W2 = 20, 20, 20

        def row(label: str, v1: str, v2: str, hi1: bool = False, hi2: bool = False) -> None:
            c1 = WH if hi1 else GY
            c2 = WH if hi2 else GY
            print(
                f"  {GY}{label:<{W0}}{R}"
                f"{c1}{v1:<{W2}}{R}"
                f"{c2}{v2:<{W2}}{R}"
            )

        def fits(opt: dict) -> str:
            return "fits today" if opt["_fits_today"] else "may need 2 days"

        # Table
        print(f"  {GY}{'':>{W0}}{'[1] Speed':<{W1}}{'[2] Stability':<{W2}}{R}")
        print(f"  {GY}{'─' * (W0 + W1 + W2 + 2)}{R}")

        row("batch_size",
            str(speed["batch_size"]),
            str(stability["batch_size"]))
        row("wave_delay",
            f"{speed['wave_delay']}s",
            f"{stability['wave_delay']}s")
        row("tok/request",
            f"~{speed['_tok_per_batch']}",
            f"~{stability['_tok_per_batch']}")
        row("reasoning",
            speed["_reasoning"] or "off",
            stability["_reasoning"] or "off")
        row("n_workers",
            str(speed["n_workers"]),
            str(stability["n_workers"]))

        print(f"  {GY}{'─' * (W0 + W1 + W2 + 2)}{R}")

        # Finish time
        fm_s = speed["_finish_min"]
        fm_t = stability["_finish_min"]
        row("finish time",
            f"~{fm_s:.0f} min" if fm_s < 60 else f"~{fm_s/60:.1f} hr",
            f"~{fm_t:.0f} min" if fm_t < 60 else f"~{fm_t/60:.1f} hr",
            hi1=True, hi2=True)
        row("rows/hour",
            f"{speed['_rows_per_hour']:,}",
            f"{stability['_rows_per_hour']:,}")

        print(f"  {GY}{'─' * (W0 + W1 + W2 + 2)}{R}")

        # RPD usage
        rn_s = speed["_requests_needed"]
        ra   = speed["_requests_avail"]
        rn_t = stability["_requests_needed"]
        row("requests used",
            f"{rn_s:,} / {ra:,}  ({speed['_rpd_pct']:.0f}%)",
            f"{rn_t:,} / {ra:,}  ({stability['_rpd_pct']:.0f}%)")

        # TPD usage
        if speed["_tokens_avail"] > 0:
            row("tokens used",
                f"{speed['_tokens_needed']:,}  ({speed['_tpd_pct']:.0f}%)",
                f"{stability['_tokens_needed']:,}  ({stability['_tpd_pct']:.0f}%)")

        # Fits today
        c_s = GR if speed["_fits_today"] else YL
        c_t = GR if stability["_fits_today"] else YL
        print(
            f"  {GY}{'daily capacity':<{W0}}{R}"
            f"{c_s}{fits(speed):<{W1}}{R}"
            f"{c_t}{fits(stability):<{W2}}{R}"
        )

        print()
        print(f"  {GY}[3]  Custom — configure all settings manually{R}")
        print()

        raw = nav_input("Select profile [1/2/3]: ")
        if raw in ("BACK", "CANCEL"):
            return None

        if raw.strip() == "1":
            log_ok(f"Profile: Speed  (batch={speed['batch_size']}, delay={speed['wave_delay']}s)")
            return speed
        elif raw.strip() == "2":
            log_ok(f"Profile: Stability  (batch={stability['batch_size']}, delay={stability['wave_delay']}s)")
            return stability
        else:
            # Custom → fall through to full mode
            return None

    # ── Step: Scheduler (full mode only) ─────────────────────────────────────

    def step_scheduler(self):
        if self._is_quick():
            # Quick Mode: sample tokens, compute Speed + Stability options,
            # show side-by-side table, let user pick.
            speed, stability, tok_per_row = self._calc_smart_settings()
            chosen = self._show_smart_summary(speed, stability, tok_per_row)

            if chosen is not None:
                # User picked Speed or Stability
                self.job.update({
                    "scheduler_mode": chosen["scheduler_mode"],
                    "n_workers":      chosen["n_workers"],
                    "max_workers":    chosen["max_workers"],
                    "batch_size":     chosen["batch_size"],
                    "wave_delay":     chosen["wave_delay"],
                    "max_attempts":   chosen["max_attempts"],
                    "batch_delay":    chosen["batch_delay"],
                    "retry_mode":     chosen["retry_mode"],
                    "write_mode":     chosen["write_mode"],
                    "buffer_size":    chosen["buffer_size"],
                    "temperature":    chosen["temperature"],
                })
                if chosen.get("reasoning_effort") is not None:
                    self.session["reasoning_effort"] = chosen["reasoning_effort"]

                # max_completion_tokens — MUST be set for Cerebras to prevent
                # runaway generation (model can output 32K+ tokens without limit).
                # Formula: batch_size × 60 tok/row output + 500 buffer
                # Covers worst-case long narrative lines with JSON key overhead.
                # Too small → truncation. Too large → wastes TPD on runaway output.
                if self._provider()["key"] == "cerebras":
                    self.job["max_completion_tokens"] = chosen["batch_size"] * 60 + 500

                log_ok(
                    f"Profile [{chosen['_label']}] applied: "
                    f"batch={chosen['batch_size']}, "
                    f"delay={chosen['wave_delay']}s, "
                    f"reasoning={chosen['_reasoning']}"
                )
                return "SKIP"
            else:
                # User picked Custom → switch to full mode
                log_info("Switching to full mode for manual configuration.")
                self.session["cli_mode"] = "full"
                # Fall through to full mode scheduler below

        print_step("Processing Mode")
        modes = [
            ("sequence", "Base Sequence      — 1 worker, simple & crash-safe"),
            ("parallel", "Parallel Smart Pool — N workers, fixed concurrency"),
            ("adaptive", "Adaptive Dynamic   — starts at 1, auto-scales up"),
        ]
        print_menu([label for _, label in modes], title="Mode:")
        choice = nav_choose(modes, "Mode [1-3]: ")
        if choice in ("BACK", "CANCEL"):
            return choice
        mode = modes[choice][0]
        self.job["scheduler_mode"] = mode

        if mode == "sequence":
            self.job["n_workers"] = 1
            self.job["max_workers"] = 1
        elif mode == "parallel":
            raw = nav_input("Number of workers (default 3): ", allow_empty=True)
            if raw in ("BACK", "CANCEL"):
                return raw
            self.job["n_workers"]  = int(raw) if raw.isdigit() else 3
            self.job["max_workers"] = self.job["n_workers"]
        else:  # adaptive
            raw = nav_input("Max workers ceiling (default 6): ", allow_empty=True)
            if raw in ("BACK", "CANCEL"):
                return raw
            self.job["n_workers"]   = 1
            self.job["max_workers"] = int(raw) if raw.isdigit() else 6

        log_ok(
            f"Scheduler: {mode}  "
            f"workers: {self.job['n_workers']}  "
            f"max: {self.job['max_workers']}"
        )
        return "OK"

    # ── Step: Batch config (full mode only) ───────────────────────────────────

    def step_batch_config(self):
        if self._is_quick():
            # Smart quick mode already set everything in step_scheduler
            # Only set defaults if not already set (fallback safety)
            if "batch_size" not in self.job:
                self.job["batch_size"]  = DEFAULT_BATCH_SIZE
            if "batch_delay" not in self.job:
                self.job["batch_delay"] = 0.5
            if "wave_delay" not in self.job:
                self.job["wave_delay"]  = 1.0
            return "SKIP"

        print_step("Batch & Retry Config")
        raw = nav_input(f"Batch size (default {DEFAULT_BATCH_SIZE}): ", allow_empty=True)
        if raw in ("BACK", "CANCEL"):
            return raw
        self.job["batch_size"] = int(raw) if raw.isdigit() else DEFAULT_BATCH_SIZE

        raw = nav_input("Max retry attempts (default 3): ", allow_empty=True)
        if raw in ("BACK", "CANCEL"):
            return raw
        self.job["max_attempts"] = int(raw) if raw.isdigit() else 3

        print_menu(["Cooldown (default)", "Infinite retry"], title="Retry mode:")
        choice = nav_choose(["cooldown", "infinite"], "Retry mode [1-2]: ")
        if choice in ("BACK", "CANCEL"):
            return choice
        self.job["retry_mode"] = "infinite" if choice == 1 else "cooldown"

        # Batch delay
        raw = nav_input("Delay between batches in seconds (default 0.5): ", allow_empty=True)
        if raw in ("BACK", "CANCEL"):
            return raw
        try:
            self.job["batch_delay"] = float(raw) if raw.strip() else 0.5
        except ValueError:
            self.job["batch_delay"] = 0.5

        # Wave delay (parallel mode only)
        if self.job.get("scheduler_mode") == "parallel":
            print()
            log_info("Wave delay: pause between each wave of 20 parallel batches.")
            log_info("  0.5s = faster but more rate-limit risk")
            log_info("  1.0s = default, balanced")
            log_info("  2.0s = safer, less 429 errors")
            raw = nav_input("Wave delay in seconds (default 1.0, Enter = use default): ", allow_empty=True)
            if raw in ("BACK", "CANCEL"):
                return raw
            try:
                self.job["wave_delay"] = float(raw) if raw.strip() else 1.0
            except ValueError:
                self.job["wave_delay"] = 1.0
            log_ok(f"Wave delay: {self.job['wave_delay']}s between waves")
        else:
            self.job["wave_delay"] = 1.0

        log_ok(
            f"batch={self.job['batch_size']}  "
            f"max_attempts={self.job['max_attempts']}  "
            f"retry={self.job['retry_mode']}  "
            f"delay={self.job['batch_delay']}s"
        )
        return "OK"

    # ── Step: Write mode (full mode only) ─────────────────────────────────────

    def step_write_mode(self):
        if self._is_quick():
            if "write_mode" not in self.job:
                self.job["write_mode"]  = "safe"
            if "buffer_size" not in self.job:
                self.job["buffer_size"] = 5
            return "SKIP"

        print_step("Write Mode")
        print(f"  {WH}safe{R}      — async write thread, checkpoint every 200 rows (recommended)\n"
              f"  {WH}buffered{R}  — accumulate N batches in memory, then write (fewer I/O ops)\n")
        print_menu(["safe (default)", "buffered"], title="Write mode:")
        choice = nav_choose(["safe", "buffered"], "Mode [1-2]: ")
        if choice in ("BACK", "CANCEL"):
            return choice
        if choice == 0:
            self.job["write_mode"]  = "safe"
            self.job["buffer_size"] = 5
        else:
            self.job["write_mode"] = "buffered"
            raw = nav_input("Flush every N batches (default 5): ", allow_empty=True)
            if raw in ("BACK", "CANCEL"):
                return raw
            self.job["buffer_size"] = int(raw) if raw.isdigit() else 5

        log_ok(f"Write mode: {self.job['write_mode']}  buffer: {self.job['buffer_size']}")
        return "OK"

    # ── Step: Temperature (full mode only) ────────────────────────────────────

    def step_temperature(self):
        if self._is_quick():
            if "temperature" not in self.job:
                self.job["temperature"] = 0.1
            return "SKIP"

        print_step("Temperature")
        log_info("0.0 = deterministic, 1.0 = creative. Recommended: 0.1")
        raw = nav_input("Temperature (default 0.1): ", allow_empty=True)
        if raw in ("BACK", "CANCEL"):
            return raw
        try:
            self.job["temperature"] = float(raw) if raw else 0.1
        except ValueError:
            self.job["temperature"] = 0.1
        log_ok(f"Temperature: {self.job['temperature']}")
        return "OK"

    # ── Step: Debug log (full mode only) ──────────────────────────────────────

    def step_debug_log(self):
        if self._is_quick():
            # Auto-enable log in quick mode — named after output file
            out_path = self.job.get("out_path", "output.xlsx")
            log_path = os.path.splitext(out_path)[0] + "_debug.log"
            self.job["debug_log"] = True
            self.job["log_path"]  = log_path
            log_ok(f"Debug log: {log_path}")
            return "SKIP"

        print_step("Debug Log")
        if not _confirm("Enable debug log to file? [y/N]: "):
            self.job["debug_log"] = False
            self.job["log_path"]  = ""
            return "OK"

        default_log = os.path.splitext(self.job.get("out_path", "output.xlsx"))[0] + "_debug.log"
        raw = nav_input(f"Log file (default {default_log}): ", allow_empty=True)
        if raw in ("BACK", "CANCEL"):
            return raw
        self.job["debug_log"] = True
        self.job["log_path"]  = raw.strip() or default_log
        log_ok(f"Debug log: {self.job['log_path']}")
        return "OK"

    # ── Step: Preview failed rows (retranslate_failed mode only) ────────────

    def step_preview_failed(self):
        """Scan destination column, show problematic rows, ask confirmation."""
        if self.job.get("op_mode") != "retranslate_failed":
            return "SKIP"

        print_step("Scan: Problematic Rows")

        from .excel_io import ExcelReader
        from .config import FAIL_MARKER

        src_col = self.job.get("src_col", 0)
        dst_col = self.job.get("dst_col", 0)
        out_path = self.job.get("out_path", "")
        src_path = self.job.get("src_path", "")
        start_row = self.job.get("start_row", 2)
        num_rows  = self.job.get("num_rows", 0)

        log_info("Scanning destination column for problematic rows...")

        try:
            dst_rows = ExcelReader.load_column(out_path, dst_col, start_row, num_rows)
            src_vals = dict(ExcelReader.load_column(src_path, src_col, start_row, num_rows))
        except Exception as e:
            log_err(f"Scan failed: {e}")
            return "BACK"

        problems: list[tuple[int, str, str]] = []
        for rn, dst_val in dst_rows:
            src_val = src_vals.get(rn, "")
            if not src_val.strip():
                continue
            if dst_val is None or dst_val.strip() == "":
                problems.append((rn, "empty", src_val[:50]))
            elif dst_val.strip() == FAIL_MARKER:
                problems.append((rn, "TRANSLATE_FAILED", src_val[:50]))
            elif len(dst_val.strip()) < 3 and len(src_val.strip()) >= 3:
                problems.append((rn, "too_short", src_val[:50]))

        if not problems:
            log_ok("No problematic rows found. Nothing to retranslate.")
            return "BACK"

        # Count by type
        counts = {}
        for _, issue, _ in problems:
            counts[issue] = counts.get(issue, 0) + 1

        print()
        log_info(f"Found {len(problems)} problematic rows:")
        for issue, count in sorted(counts.items()):
            print(f"    {GY}•{R}  {YL}{issue:<20}{R}  {WH}{count} rows{R}")
        print()

        # Show first 20 as preview
        show = problems[:20]
        print(f"  {GY}Preview (first {len(show)} of {len(problems)}):{R}")
        print(f"  {GY}{'Row':<8}  {'Issue':<20}  Source preview{R}")
        print(f"  {GY}{'─'*60}{R}")
        for rn, issue, src in show:
            issue_color = RD if issue == "TRANSLATE_FAILED" else YL
            print(
                f"  {GY}Row {rn:<6}{R}  "
                f"{issue_color}{issue:<20}{R}  "
                f"{C2}{src[:40]}{R}"
            )
        if len(problems) > 20:
            print(f"  {GY}  ... and {len(problems)-20} more rows{R}")
        print()

        if not _confirm(f"Retranslate {len(problems)} rows? [Y/n]: "):
            return "BACK"

        # Store count for summary
        self.job["retranslate_count"] = len(problems)
        return "OK"

    # ── Step: Preview ─────────────────────────────────────────────────────────

    def step_preview(self):
        print_step("Preview")
        try:
            col_labels = [(self.job["src_col"], "Source")]
            if self.job.get("ctx_col"):
                col_labels.append((self.job["ctx_col"], "Context"))
            rows = ExcelReader.preview(
                self.job["src_path"], col_labels, self.job["start_row"], n=3
            )
            for row in rows:
                print(f"  {GY}Row {row['_row']:>4}{R}  ", end="")
                for _, label in col_labels:
                    print(f"{C2}{truncate(row[label], 50)}{R}  ", end="")
                print()
        except Exception as e:
            log_warn(f"Preview failed: {e}")
        print()
        if not _confirm("Proceed? [Y/n]: "):
            return "BACK"
        return "OK"

    # ── Step: Process ─────────────────────────────────────────────────────────

    def step_process(self):
        print_step("Processing")

        job_cfg = JobConfig(
            provider      = self._provider()["key"],
            model         = self.session["model"],
            repair_model  = self.session.get("repair_model", ""),
            src_path      = self.job.get("src_path", ""),
            out_path      = self.job.get("out_path", ""),
            src_col       = self.job.get("src_col", 0),
            dst_col       = self.job.get("dst_col", 0),
            repair_col    = self.job.get("repair_col", 0),
            ctx_col       = self.job.get("ctx_col", 0),
            start_row     = self.job.get("start_row", 2),
            num_rows      = self.job.get("num_rows", 0),
            batch_size    = self.job.get("batch_size", DEFAULT_BATCH_SIZE),
            src_lang      = self.job.get("src_lang", "auto"),
            tgt_lang      = self.job.get("tgt_lang", ""),
            style_prompt  = self.job.get("style_prompt", ""),
            op_mode       = self.job.get("op_mode", "translate"),
            scheduler_mode= self.job.get("scheduler_mode", "sequence"),
            n_workers     = self.job.get("n_workers", 1),
            max_workers   = self.job.get("max_workers", 1),
            max_attempts  = self.job.get("max_attempts", 3),
            retry_mode    = self.job.get("retry_mode", "cooldown"),
            retry_delay_503 = self.job.get("retry_delay_503", 45),
            retry_delay_err = self.job.get("retry_delay_err", 5),
            write_mode    = self.job.get("write_mode", "safe"),
            buffer_size   = self.job.get("buffer_size", 5),
            temperature           = self.job.get("temperature", 0.1),
            batch_delay           = self.job.get("batch_delay", 0.5),
            wave_delay            = self.job.get("wave_delay", 1.0),
            reasoning_effort      = self.session.get("reasoning_effort", ""),
            prompt_format         = self.job.get("prompt_format", "plain"),
            max_completion_tokens = self.job.get("max_completion_tokens", 0),
            skip_filled       = True,
            debug_log     = self.job.get("debug_log", False),
            log_path      = self.job.get("log_path", ""),
        )

        pool = UniversalKeyPool(
            keys=self.session["keys"],
            model=job_cfg.model,
        )

        # Print config summary
        divider("─")
        log_info(f"Provider       : {self._provider()['label']}")
        log_info(f"Model          : {job_cfg.model}")
        log_info(f"Keys           : {len(self.session['keys'])}")
        log_info(f"Scheduler      : {job_cfg.scheduler_mode}  workers={job_cfg.n_workers}")
        log_info(f"Source         : {job_cfg.src_path}  col={job_cfg.src_col}")
        log_info(f"Output         : {job_cfg.out_path}  col={job_cfg.dst_col}")
        log_info(f"Rows           : {job_cfg.start_row} → {job_cfg.start_row + job_cfg.num_rows - 1}")
        log_info(f"Language       : {job_cfg.src_lang} → {job_cfg.tgt_lang}")
        log_info(f"Batch size     : {job_cfg.batch_size}  write={job_cfg.write_mode}  delay={job_cfg.batch_delay}s")
        if job_cfg.scheduler_mode == "parallel":
            log_info(f"Wave delay     : {job_cfg.wave_delay}s between waves")
        if job_cfg.reasoning_effort:
            log_info(f"Reasoning      : {job_cfg.reasoning_effort}")
        if job_cfg.prompt_format == "json":
            log_info(f"Prompt format  : JSON schema (structured output)")
        divider("─")
        print()

        engine  = ProcessingEngine(job=job_cfg, pool=pool)
        t_start = time.time()

        try:
            op = job_cfg.op_mode
            if op == "retranslate_failed":
                stats, _ = engine.run_retranslate_failed()
            elif "repair" in op and "translate" not in op:
                stats = engine.run_repair()
            else:
                stats = engine.run_translate()
        except RuntimeError as e:
            # All keys exhausted mid-run — show paused screen
            if "exhausted" in str(e).lower():
                stats = engine._scheduler._get_partial_stats() if hasattr(engine, '_scheduler') else None
                self._show_paused_screen(pool, stats, job_cfg)
                return "BACK"
            log_err(f"Processing error: {e}")
            import traceback; traceback.print_exc()
            return "BACK"
        except Exception as e:
            log_err(f"Processing error: {e}")
            import traceback; traceback.print_exc()
            return "BACK"

        stats.elapsed = time.time() - t_start
        # Attach pool token consumption to stats
        stats.tokens_consumed = pool.total_tokens_consumed()
        self.job["stats"]   = stats
        self.job["elapsed"] = stats.elapsed

        # Key pool summary
        print()
        log_info("Key pool summary:")
        print(pool.status_summary())
        print()

        return "OK"

    # ── Step: Summary ─────────────────────────────────────────────────────────

    def _preflight_check(self, job_cfg, keys: list) -> None:
        """
        Check RPD remaining for all keys before starting translate.
        Warns if estimated capacity might not cover the file.
        Only runs for Cerebras — other providers don't expose RPD headers reliably.
        """
        import requests as _req
        from .config import PROVIDERS

        try:
            cfg = next(p for p in PROVIDERS if p["key"] == "cerebras")
            url = cfg["url_generate"]
        except StopIteration:
            return

        log_info("Checking key capacity...")
        total_rpd = 0
        results   = []

        for key in keys:
            try:
                resp = _req.post(
                    url,
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    json={"model": job_cfg.model, "messages": [{"role": "user", "content": "hi"}],
                          "max_completion_tokens": 1},
                    timeout=8,
                )
                hdrs = dict(resp.headers)
                rpd_rem = 0
                for h in ("x-ratelimit-remaining-requests-day", "x-ratelimit-remaining-requests"):
                    v = hdrs.get(h, "").strip()
                    if v.isdigit():
                        rpd_rem = int(v)
                        break
                rpd_lim = 14_400
                for h in ("x-ratelimit-limit-requests-day",):
                    v = hdrs.get(h, "").strip()
                    if v.isdigit():
                        rpd_lim = int(v)
                        break

                pct = rpd_rem / max(rpd_lim, 1) * 100
                color = GR if pct > 20 else YL if pct > 5 else RD
                tag   = f"...{key[-4:]}"
                print(f"  {GY}  {tag}{R}  RPD: {color}{rpd_rem:,}/{rpd_lim:,}{R} {GY}({pct:.0f}%){R}")
                total_rpd += rpd_rem
                results.append(rpd_rem)
            except Exception:
                print(f"  {GY}  ...{key[-4:]}{R}  {YL}(could not check){R}")

        if results:
            req_needed = -(-job_cfg.num_rows // job_cfg.batch_size)
            est_rows   = total_rpd * job_cfg.batch_size
            color      = GR if est_rows >= job_cfg.num_rows else YL if est_rows >= job_cfg.num_rows * 0.8 else RD
            print(f"\n  {GY}Total RPD remaining :{R}  {color}{total_rpd:,}{R} requests")
            print(f"  {GY}Est. rows capacity  :{R}  {color}~{est_rows:,}{R} rows")
            print(f"  {GY}File needs          :{R}  {WH}{req_needed:,}{R} requests ({job_cfg.num_rows:,} rows)")

            if est_rows < job_cfg.num_rows:
                print(f"\n  {YL}⚠  Keys may not have enough RPD to finish today.{R}")
                print(f"  {YL}   Will translate as far as possible and save progress.{R}")
            print()

    def _show_paused_screen(self, pool, stats, job_cfg) -> None:
        """
        Show paused screen when all keys exhausted mid-run.
        Equivalent to a normal summary but with 'Paused' status.
        """
        divider("═")
        print()
        print(f"  {B}{YL}Translate paused — all keys exhausted.{R}\n")
        print(f"  {GY}Progress was saved. You can continue tomorrow{R}")
        print(f"  {GY}by running UET again with the same output file.{R}")
        print(f"  {GY}(skip_filled=True will skip already-translated rows){R}\n")

        if stats:
            rows = [
                (GR, "Translated", stats.ok),
                (RD, "Failed",     stats.failed),
                (YL, "Skipped",    stats.skipped),
                (WH, "Total",      stats.total),
            ]
            for color, label, val in rows:
                bar = f"{GY}{'█' * min(val, 28)}{R}"
                print(f"  {color}{label:<12}{R}  {color}{val:>5}{R}  {bar}")

        tok = pool.total_tokens_consumed()
        if tok > 0:
            print(f"\n  {GY}Tokens consumed :{R}  {WH}{tok:,}{R}")

        print(f"\n  {GY}Output          :{R}  {WH}{job_cfg.out_path}{R}")
        print()
        print(f"  {GY}Key status:{R}")
        print(pool.status_summary())
        print()
        divider("═")

    def step_summary(self):
        print_step("Summary")
        stats   = self.job.get("stats")
        elapsed = self.job.get("elapsed", 0)
        m, s    = divmod(int(elapsed), 60)
        t_str   = f"{m}m {s}s" if m else f"{s}s"

        divider("═")
        print()
        print(f"  {B}{GR}Processing complete.{R}\n")

        if stats:
            rows = [
                (GR, "OK",       stats.ok),
                (MG, "Repaired", stats.repaired),
                (YL, "Skipped",  stats.skipped),
                (RD, "Failed",   stats.failed),
                (WH, "Total",    stats.total),
            ]
            for color, label, val in rows:
                bar = f"{GY}{'█' * min(val, 28)}{R}"
                print(f"  {color}{label:<12}{R}  {color}{val:>5}{R}  {bar}")

        print(f"\n  {GY}Time  :{R}  {WH}{t_str}{R}")
        if stats and stats.tokens_consumed > 0:
            print(f"  {GY}Tokens:{R}  {WH}{stats.tokens_consumed:,}{R} consumed this session")
        print(f"  {GY}Output:{R}  {WH}{self.job.get('out_path', '-')}{R}")
        print()
        divider("═")
        return "OK"

    # ── Main run loop ─────────────────────────────────────────────────────────

    def run(self) -> None:
        print_banner()
        first_run = True

        while True:
            self.job = {}

            # Determine where to start
            if first_run or not self.session.get("keys"):
                start_at = "cli_mode"
            else:
                p = self._provider()
                log_info(
                    f"Active session: {p['label']} / "
                    f"{self.session['model']} / "
                    f"{len(self.session['keys'])} key(s)"
                )
                start_at = "op_mode" if _confirm(
                    "Reuse provider / model / keys? [Y/n]: "
                ) else "cli_mode"

            first_run = False

            all_steps = [
                ("cli_mode",     self.step_cli_mode),
                ("provider",     self.step_provider),
                ("apikeys",      self.step_apikeys),
                ("model",        self.step_model),
                ("reasoning",    self.step_reasoning),
                ("op_mode",      self.step_op_mode),
                ("repair_model", self.step_repair_model),
                ("file",         self.step_file),
                ("columns",      self.step_columns),
                ("language",     self.step_language),
                ("preset",       self.step_preset),
                ("prompt_format", self.step_prompt_format),
                ("scheduler",    self.step_scheduler),
                ("batch_config", self.step_batch_config),
                ("write_mode",   self.step_write_mode),
                ("temperature",  self.step_temperature),
                ("debug_log",    self.step_debug_log),
                ("preview_failed", self.step_preview_failed),
                ("preview",      self.step_preview),
                ("process",      self.step_process),
                ("summary",      self.step_summary),
            ]

            start_idx = next(
                (i for i, (sid, _) in enumerate(all_steps) if sid == start_at), 0
            )

            stack: list[int] = []
            i = start_idx

            while i < len(all_steps):
                step_id, step_fn = all_steps[i]
                result = step_fn()

                if result == "SKIP":
                    i += 1
                elif result == "OK":
                    stack.append(i)
                    i += 1
                elif result == "BACK":
                    if stack:
                        i = stack.pop()
                    elif i > start_idx:
                        i = start_idx
                    else:
                        log_warn("Already at first step.")
                        i += 1
                elif result == "CANCEL":
                    sys.exit(0)
                else:
                    i += 1

            print()
            if not _confirm("Process another file? [y/N]: "):
                print(f"\n  {GR}Thank you for using Universal Excel Translator.{R}")
                print(f"  {GY}Powered by Gemini · Groq · Cerebras{R}\n")
                break