"""
config.py — Global constants, provider definitions, model TPD defaults.
All magic numbers live here.
"""

from __future__ import annotations

import os

# ── Paths ─────────────────────────────────────────────────────────────────────
CONFIG_DIR  = os.path.join(os.path.expanduser("~"), ".config", "excel-translator")
CONFIG_FILE = os.path.join(CONFIG_DIR, "keys.enc")
VAULT_MAGIC = b"EXLTR10\x00"

# ── Processing defaults ───────────────────────────────────────────────────────
FAIL_MARKER         = "[TRANSLATE_FAILED]"
DEFAULT_BATCH_SIZE  = 10
DEFAULT_TEMPERATURE = 0.1
DEFAULT_MAX_RETRIES = 3
DEFAULT_MAX_WORKERS = 8      # adaptive mode ceiling

# ── Retry delays (seconds) ────────────────────────────────────────────────────
RETRY_DELAY_503         = 45
RETRY_DELAY_ERR         = 5
RETRY_DELAY_503_PENALTY = 15   # cooldown added to key after 503

# ── Parse recovery thresholds ─────────────────────────────────────────────────
PARSE_GOOD_RATIO = 0.8   # >= 80% parsed → accept result (used in ParseRecoveryPipeline)

# ── Adaptive scheduler tuning ─────────────────────────────────────────────────
ADAPTIVE_CHECK_INTERVAL = 8.0   # seconds between scale decisions
ADAPTIVE_SCALE_UP_ERR   = 0.10  # scale up if error rate below this
ADAPTIVE_SCALE_UP_LAT   = 4.0   # scale up if avg latency below this (s)
ADAPTIVE_SCALE_DOWN_ERR = 0.40  # scale down if error rate above this

# ── TPD (tokens per day) defaults per model ───────────────────────────────────
MODEL_TPD: dict[str, int] = {
    # Groq
    "moonshotai/kimi-k2-instruct":               300_000,
    "moonshotai/kimi-k2-instruct-0905":          300_000,
    "openai/gpt-oss-120b":                       200_000,
    "openai/gpt-oss-20b":                        200_000,
    "llama-3.3-70b-versatile":                   100_000,
    "llama-3.1-8b-instant":                      500_000,
    "meta-llama/llama-4-scout-17b-16e-instruct": 500_000,
    "qwen/qwen3-32b":                            500_000,
    "allam-2-7b":                                500_000,
    # Gemini (generous free tier)
    "gemini-1.5-flash":                        1_000_000,
    "gemini-1.5-pro":                            500_000,
    "gemini-2.0-flash":                        1_000_000,
    # Cerebras
    "llama3.1-8b":                          1_000_000,
    "llama3.3-70b":                         1_000_000,
    "gpt-oss-120b":                         1_000_000,
    "qwen-3-235b-a22b-instruct-2507":       1_000_000,
    "zai-glm-4.7":                          1_000_000,
}
DEFAULT_TPD = 200_000

# ── Model rate limits (hardcoded fallback) ───────────────────────────────────
# Used when live fetch fails or times out.
# Units: rpm=requests/min, rpd=requests/day, tpm=tokens/min, tpd=tokens/day
# Source: console.groq.com/docs/rate-limits — March 2026 (free tier)

MODEL_LIMITS: dict[str, dict] = {
    # ── Groq free tier ────────────────────────────────────────────────────────
    "openai/gpt-oss-120b":                       {"rpm": 30,  "rpd": 1_000,  "tpm": 8_000,   "tpd": 200_000},
    "openai/gpt-oss-20b":                        {"rpm": 30,  "rpd": 1_000,  "tpm": 8_000,   "tpd": 200_000},
    "qwen/qwen3-32b":                            {"rpm": 60,  "rpd": 1_000,  "tpm": 6_000,   "tpd": 500_000},
    "moonshotai/kimi-k2-instruct":               {"rpm": 60,  "rpd": 1_000,  "tpm": 10_000,  "tpd": 300_000},
    "moonshotai/kimi-k2-instruct-0905":          {"rpm": 60,  "rpd": 1_000,  "tpm": 10_000,  "tpd": 300_000},
    "llama-3.3-70b-versatile":                   {"rpm": 30,  "rpd": 1_000,  "tpm": 12_000,  "tpd": 100_000},
    "llama-3.1-8b-instant":                      {"rpm": 30,  "rpd": 14_400, "tpm": 6_000,   "tpd": 500_000},
    "meta-llama/llama-4-scout-17b-16e-instruct": {"rpm": 30,  "rpd": 1_000,  "tpm": 30_000,  "tpd": 500_000},
    "allam-2-7b":                                {"rpm": 30,  "rpd": 7_000,  "tpm": 6_000,   "tpd": 500_000},
    # ── Gemini free tier (per project, not per key!) ──────────────────────────
    "gemini-2.5-pro":        {"rpm": 5,  "rpd": 100,   "tpm": 250_000, "tpd": 0, "shared_quota": True},
    "gemini-2.5-flash":      {"rpm": 10, "rpd": 250,   "tpm": 250_000, "tpd": 0, "shared_quota": True},
    "gemini-2.5-flash-lite": {"rpm": 15, "rpd": 1_000, "tpm": 250_000, "tpd": 0, "shared_quota": True},
    "gemini-2.0-flash":      {"rpm": 10, "rpd": 1_500, "tpm": 250_000, "tpd": 0, "shared_quota": True},
    "gemini-1.5-flash":      {"rpm": 15, "rpd": 1_500, "tpm": 250_000, "tpd": 0, "shared_quota": True},
    "gemini-1.5-pro":        {"rpm": 2,  "rpd": 50,    "tpm": 32_000,  "tpd": 0, "shared_quota": True},
    # ── Cerebras free tier ────────────────────────────────────────────────────
    # Source: Cerebras docs — March 2026
    # RPH/TPH also exist but UET uses RPM/TPM/RPD/TPD only
    "llama3.1-8b":                       {"rpm": 30, "rpd": 14_400, "tpm": 60_000, "tpd": 1_000_000},
    "llama3.3-70b":                      {"rpm": 30, "rpd": 14_400, "tpm": 60_000, "tpd": 1_000_000},
    "gpt-oss-120b":                      {"rpm": 30, "rpd": 14_400, "tpm": 64_000, "tpd": 1_000_000},
    "qwen-3-235b-a22b-instruct-2507":    {"rpm": 30, "rpd": 14_400, "tpm": 30_000, "tpd": 1_000_000},
    "zai-glm-4.7":                       {"rpm": 10, "rpd":    100, "tpm": 60_000, "tpd": 1_000_000},
}

# Default fallback when model not in MODEL_LIMITS
MODEL_LIMITS_DEFAULT = {"rpm": 20, "rpd": 1_000, "tpm": 6_000, "tpd": 200_000}

# ── Reasoning support per model ───────────────────────────────────────────────
# Maps model_id → list of supported reasoning options.
# Key is model string as returned by list_models().
# Type "effort"  → sent as reasoning_effort in request body (Groq/Cerebras)
# Type "budget"  → sent as thinking_config.thinking_budget (Gemini)
# If model not present here → no reasoning step shown in CLI.

REASONING_SUPPORT: dict[str, dict] = {
    # Groq — effort-based
    # quick_default = used by quick mode (saves tokens vs full reasoning)
    "openai/gpt-oss-120b": {
        "type":          "effort",
        "options":       ["low", "medium", "high"],
        "default":       "medium",
        "quick_default": "low",    # ~60% less tokens than medium, same quality for translation
    },
    "openai/gpt-oss-20b": {
        "type":          "effort",
        "options":       ["low", "medium", "high"],
        "default":       "medium",
        "quick_default": "low",
    },
    "qwen/qwen3-32b": {
        "type":          "effort",
        "options":       ["none", "default"],
        "default":       "default",
        "quick_default": "none",   # disable reasoning entirely for translation
    },
    # Gemini — budget-based (option label → token count)
    "gemini-2.5-pro": {
        "type":    "budget",
        "options": ["off", "auto", "low", "medium", "high"],
        "default": "auto",
        "budget_map": {"off": 0, "auto": -1, "low": 1024, "medium": 8192, "high": 24576},
    },
    "gemini-2.5-flash": {
        "type":    "budget",
        "options": ["off", "auto", "low", "medium", "high"],
        "default": "auto",
        "budget_map": {"off": 0, "auto": -1, "low": 512, "medium": 8192, "high": 24576},
    },
    "gemini-2.5-flash-lite": {
        "type":    "budget",
        "options": ["off", "auto", "low", "medium"],
        "default": "off",
        "budget_map": {"off": 0, "auto": -1, "low": 512, "medium": 4096},
    },
    # Cerebras — effort-based (gpt-oss-120b only)
    "gpt-oss-120b": {
        "type":          "effort",
        "options":       ["low", "medium", "high"],
        "default":       "medium",
        "quick_default": "low",
    },
    # Cerebras — Qwen3 supports enable/disable reasoning via effort
    "qwen-3-235b-a22b-instruct-2507": {
        "type":          "effort",
        "options":       ["none", "default"],
        "default":       "none",    # translation doesn't need reasoning
        "quick_default": "none",
    },
    # Cerebras — GLM uses disable_reasoning flag (not effort)
    "zai-glm-4.7": {
        "type":          "disable",   # handled separately in CerebrasProvider
        "options":       ["on", "off"],
        "default":       "off",       # reasoning off by default for translation
        "quick_default": "off",
    },
}

# ── Provider wave delay config ────────────────────────────────────────────────
# safety_mul: multiplier on max(rpm_delay, tpm_delay)
# safety_buf: flat buffer seconds added after multiplier
#
# Cerebras uses token bucketing (continuous replenishment).
# safety_mul=2.0 ensures TPM is never exceeded even with variable output length.
# From benchmark: actual tok/row can be 2x the sampled average for long narratives.
# With safety_mul=2.0 → wave_delay accounts for worst-case token consumption.
PROVIDER_WAVE_CONFIG: dict[str, dict] = {
    "groq":     {"safety_mul": 1.2, "safety_buf": 3.0},
    "gemini":   {"safety_mul": 1.2, "safety_buf": 3.0},
    "cerebras": {"safety_mul": 2.0, "safety_buf": 0.5},
}

# ── Provider registry ─────────────────────────────────────────────────────────
PROVIDERS: list[dict] = [
    {
        "key":          "gemini",
        "label":        "Google Gemini",
        "url_models":   "https://generativelanguage.googleapis.com/v1beta/models",
        "url_generate": "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        "api_key_hint": "AIza...",
    },
    {
        "key":          "groq",
        "label":        "Groq",
        "url_models":   "https://api.groq.com/openai/v1/models",
        "url_generate": "https://api.groq.com/openai/v1/chat/completions",
        "api_key_hint": "gsk_...",
    },
    {
        "key":          "cerebras",
        "label":        "Cerebras",
        "url_models":   "https://api.cerebras.ai/v1/models",
        "url_generate": "https://api.cerebras.ai/v1/chat/completions",
        "api_key_hint": "csk-...",
    },
]

# ── Translation presets ───────────────────────────────────────────────────────
PRESETS: list[dict] = [
    {
        "key":    "formal",
        "label":  "Formal / Resmi",
        "prompt": (
            "Translate into a formal, professional tone. "
            "Use proper grammar and honorifics where appropriate. "
            "Avoid slang or colloquial expressions."
        ),
    },
    {
        "key":    "casual",
        "label":  "Natural / Casual",
        "prompt": (
            "Translate in a natural, conversational tone. "
            "Use everyday language that sounds natural to native speakers. "
            "Contractions and informal expressions are acceptable."
        ),
    },
    {
        "key":    "game_formal",
        "label":  "Game Translator — Formal",
        "prompt": (
            "Translate game text formally. "
            "Use formal language suitable for game UI and menus."
        ),
    },
    {
        "key":    "game_casual",
        "label":  "Game Translator — Casual",
        "prompt": (
            "Translate game text casually and engagingly. "
            "Use natural, engaging language for game dialogue."
        ),
    },
    {
        "key":    "technical",
        "label":  "Technical / IT",
        "prompt": (
            "Translate technical/IT content accurately. "
            "Preserve technical terms, acronyms, code snippets, and product names. "
            "Use industry-standard terminology."
        ),
    },
    {
        "key":    "subtitle",
        "label":  "Subtitle / Dialogue",
        "prompt": (
            "Translate as subtitle/dialogue. "
            "Keep translations concise and natural-sounding when spoken. "
            "Match the emotional tone of the original."
        ),
    },
    {
        "key":    "ecommerce",
        "label":  "E-Commerce / Product",
        "prompt": (
            "Translate product descriptions for e-commerce. "
            "Make text compelling and marketable. "
            "Preserve product names, specifications, and numbers."
        ),
    },
    {
        "key":    "custom",
        "label":  "Custom Prompt",
        "prompt": None,
    },
]

# ── ANSI colors ───────────────────────────────────────────────────────────────
R  = "\033[0m"
B  = "\033[1m"
CY = "\033[96m"
GR = "\033[92m"
YL = "\033[93m"
RD = "\033[91m"
BL = "\033[94m"
MG = "\033[95m"
WH = "\033[97m"
GY = "\033[90m"
C2 = "\033[36m"
