"""
providers.py — Provider abstraction layer.
Each provider is a clean adapter behind a common interface.
Engine/retry code never deals with HTTP directly.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod

import requests

from .config import PROVIDERS
from .models import ProviderError


# ── Retry delay parser ─────────────────────────────────────────────────────────

def _parse_time_str(s: str) -> int:
    """'59s' | '1m30s' | '1m30.5s' | '90' → seconds (int, min 1)."""
    s = str(s).strip()
    m = re.match(r'^(?:(\d+)m)?(?:([\d.]+)s)?$', s)
    if m and (m.group(1) or m.group(2)):
        return max(1, int(int(m.group(1) or 0) * 60 + float(m.group(2) or 0)))
    try:
        return max(1, int(float(s)))
    except ValueError:
        return 5


def parse_retry_delay(response_text: str, headers: dict) -> int:
    """
    Extract retry delay (seconds) from API error response + headers.
    Priority: Gemini RetryInfo > Retry-After > TPM reset header > message body.

    NOTE: RPD reset headers (x-ratelimit-reset-requests-day) are intentionally
    excluded — they represent time until tomorrow's reset (86400s+) which is
    not a useful cooldown value. RPD exhaustion is handled separately via
    is_rpd flag in ProviderError.
    """
    delay = 5

    # 1. Gemini RetryInfo in error details
    try:
        data = json.loads(response_text)
        for d in data.get("error", {}).get("details", []):
            if "RetryInfo" in d.get("@type", "") and "retryDelay" in d:
                return max(delay, _parse_time_str(d["retryDelay"]))
    except Exception:
        pass

    # 2. Standard Retry-After header
    ra = (headers.get("retry-after") or headers.get("Retry-After", "")).strip()
    if ra:
        try:
            delay = max(delay, int(float(ra)))
        except ValueError:
            pass

    # 3. TPM reset headers only (not RPD — RPD reset is 86400s, not useful here)
    for hdr in (
        "x-ratelimit-reset-tokens-minute",   # Cerebras: seconds until TPM resets
        "x-ratelimit-reset-tokens",           # Groq
        "x-ratelimit-reset-requests",         # Groq RPM (not RPD)
    ):
        val = (headers.get(hdr) or "").strip()
        if val:
            parsed = _parse_time_str(val) + 1
            # Cap at 120s — anything longer is likely an RPD reset misread
            if parsed <= 120:
                delay = max(delay, parsed)

    # 4. Groq message fallback: "try again in 46.72s"
    try:
        msg = json.loads(response_text).get("error", {}).get("message", "")
        m   = re.search(r'try again in ([\d.]+)s', msg, re.IGNORECASE)
        if m:
            delay = max(delay, int(float(m.group(1))) + 1)
    except Exception:
        pass

    return delay


def _parse_header_int(headers: dict, keys: list[str]) -> int:
    """Extract integer value from first matching header key."""
    for k in keys:
        v = headers.get(k) or headers.get(k.lower()) or ""
        v = str(v).strip().replace(",", "")
        if v.isdigit():
            return int(v)
        try:
            return int(float(v))
        except (ValueError, TypeError):
            continue
    return 0


# ── Base provider ─────────────────────────────────────────────────────────────

class BaseProvider(ABC):
    """Common interface all provider adapters must implement."""

    @property
    @abstractmethod
    def key(self) -> str:
        """Provider identifier, e.g. 'gemini'."""

    @abstractmethod
    def list_models(self, api_key: str) -> list[str]:
        """Return sorted list of available model IDs."""

    @abstractmethod
    def generate(
        self,
        api_key:          str,
        model:            str,
        prompt:           str,
        temperature:      float = 0.1,
        reasoning_effort: str   = "",   # "" = disabled
    ) -> tuple[str, int, dict]:
        """
        Returns (content, tokens_used, response_headers).
        Raises ProviderError on any failure.
        reasoning_effort: provider-specific reasoning control string.
        """

    def fetch_limits(
        self,
        api_key: str,
        model:   str,
        timeout: float = 3.0,
    ) -> dict | None:
        """
        Try to fetch live rate limits from API response headers.
        Returns dict with rpm/rpd/tpm/tpd keys, or None on failure.
        Default implementation: make a minimal chat request and read headers.
        Override in subclasses for provider-specific logic.
        """
        return None


# ── Gemini ────────────────────────────────────────────────────────────────────

class GeminiProvider(BaseProvider):

    _cfg = next(p for p in PROVIDERS if p['key'] == 'gemini')

    @property
    def key(self) -> str:
        return "gemini"

    def list_models(self, api_key: str) -> list[str]:
        resp = requests.get(
            self._cfg["url_models"],
            params={"key": api_key},
            timeout=15,
        )
        if resp.status_code != 200:
            raise ProviderError(
                f"HTTP {resp.status_code}: {resp.text[:200]}",
                status_code=resp.status_code,
            )
        models = []
        for m in resp.json().get("models", []):
            name    = m.get("name", "")
            methods = m.get("supportedGenerationMethods", [])
            if "generateContent" in methods and name.startswith("models/"):
                models.append(name[len("models/"):])
        return sorted(models)

    def generate(
        self,
        api_key:          str,
        model:            str,
        prompt:           str,
        temperature:      float = 0.1,
        reasoning_effort: str   = "",
    ) -> tuple[str, int, dict]:
        from .config import REASONING_SUPPORT
        url             = self._cfg["url_generate"].format(model=model)
        gen_config: dict = {"temperature": temperature}

        # Inject thinking_config if model supports budget-based reasoning
        if reasoning_effort:
            r_cfg = REASONING_SUPPORT.get(model, {})
            if r_cfg.get("type") == "budget":
                budget = r_cfg.get("budget_map", {}).get(reasoning_effort)
                if budget is not None:
                    gen_config["thinking_config"] = {"thinking_budget": budget}

        resp = requests.post(
            url,
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json={
                "contents":         [{"parts": [{"text": prompt}]}],
                "generationConfig": gen_config,
            },
            timeout=120,
        )
        hdrs, text = dict(resp.headers), resp.text

        if resp.status_code == 429:
            delay = parse_retry_delay(text, hdrs)
            raise ProviderError(
                f"Rate limit (429) — retry in {delay}s",
                status_code=429, is_rate_limit=True,
                retry_delay=delay, response_text=text, headers=hdrs,
            )
        if resp.status_code == 503:
            raise ProviderError(
                "Service unavailable (503)",
                status_code=503, response_text=text, headers=hdrs,
            )
        if resp.status_code != 200:
            raise ProviderError(
                f"HTTP {resp.status_code}: {text[:300]}",
                status_code=resp.status_code, response_text=text, headers=hdrs,
            )

        try:
            body    = resp.json()
            content = body["candidates"][0]["content"]["parts"][0]["text"]
            tokens  = body.get("usageMetadata", {}).get("totalTokenCount", 0)
            return content, tokens, hdrs
        except (KeyError, IndexError):
            raise ProviderError(f"Unexpected Gemini response: {text[:300]}")

    def fetch_limits(self, api_key: str, model: str, timeout: float = 3.0) -> dict | None:
        """Gemini: limits in x-ratelimit-* headers. Use model list endpoint as ping."""
        try:
            resp = requests.get(
                self._cfg["url_models"],
                params={"key": api_key},
                timeout=timeout,
            )
            hdrs = dict(resp.headers)
            # Gemini uses x-ratelimit-limit-requests and x-ratelimit-limit-tokens
            rpm = _parse_header_int(hdrs, ["x-ratelimit-limit-requests"])
            tpm = _parse_header_int(hdrs, ["x-ratelimit-limit-tokens"])
            if rpm or tpm:
                return {
                    "rpm": rpm or 0,
                    "rpd": 0,
                    "tpm": tpm or 0,
                    "tpd": 0,
                    "source": "live",
                }
        except Exception:
            pass
        return None


# ── OpenAI-compatible (Groq + Cerebras) ──────────────────────────────────────

class OpenAICompatProvider(BaseProvider):
    """Shared adapter for any OpenAI-compatible endpoint."""

    def __init__(self, provider_key: str, models_url: str, generate_url: str):
        self._key          = provider_key
        self._models_url   = models_url
        self._generate_url = generate_url

    @property
    def key(self) -> str:
        return self._key

    def list_models(self, api_key: str) -> list[str]:
        resp = requests.get(
            self._models_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=15,
        )
        if resp.status_code != 200:
            raise ProviderError(
                f"HTTP {resp.status_code}: {resp.text[:200]}",
                status_code=resp.status_code,
            )
        return sorted(
            m["id"] for m in resp.json().get("data", [])
            if isinstance(m.get("id"), str)
        )

    def generate(
        self,
        api_key:          str,
        model:            str,
        prompt:           str,
        temperature:      float = 0.1,
        reasoning_effort: str   = "",
    ) -> tuple[str, int, dict]:
        body: dict = {
            "model":       model,
            "messages":    [{"role": "user", "content": prompt}],
            "temperature": temperature,
        }
        # Inject reasoning_effort if provided and model supports it
        if reasoning_effort:
            from .config import REASONING_SUPPORT
            r_cfg = REASONING_SUPPORT.get(model, {})
            if r_cfg.get("type") == "effort":
                body["reasoning_effort"] = reasoning_effort

        resp = requests.post(
            self._generate_url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type":  "application/json",
            },
            json=body,
            timeout=120,
        )
        hdrs, text = dict(resp.headers), resp.text

        if resp.status_code == 429:
            delay  = parse_retry_delay(text, hdrs)

            # ── Header-based exhaustion detection (universal, reliable) ───────
            # Check remaining requests/day header — works for both Groq and Cerebras
            rpd_remaining = -1
            for hdr in ("x-ratelimit-remaining-requests-day",
                        "x-ratelimit-remaining-requests"):
                v = hdrs.get(hdr, "").strip()
                if v.isdigit():
                    rpd_remaining = int(v)
                    break

            tpm_remaining = -1
            for hdr in ("x-ratelimit-remaining-tokens-minute",
                        "x-ratelimit-remaining-tokens"):
                v = hdrs.get(hdr, "").strip()
                if v.isdigit():
                    tpm_remaining = int(v)
                    break

            # Header says RPD = 0 → definitively RPD exhausted
            is_rpd = (rpd_remaining == 0)

            # Header says TPM = 0 → TPM rate limit (temporary)
            # Fallback: parse message body if headers not available
            if not is_rpd:
                is_rpd = is_rpd or bool(re.search(
                    r'requests?\s+per\s+day|requests?\s+limit|req.*day',
                    text, re.IGNORECASE
                ))

            is_tpd = (not is_rpd) and bool(re.search(
                r'tokens?\s+per\s+day|token.*limit|TPD',
                text, re.IGNORECASE
            ))

            # For TPM rate limit, use reset header for accurate delay
            if not is_rpd and not is_tpd and tpm_remaining == 0:
                tpm_reset = hdrs.get("x-ratelimit-reset-tokens-minute", "").strip()
                if tpm_reset.isdigit():
                    delay = max(delay, int(tpm_reset) + 1)

            raise ProviderError(
                f"Rate limit (429) — retry in {delay}s",
                status_code=429, is_rate_limit=True,
                is_tpd=(is_tpd or is_rpd),   # both treated as exhausted in pool
                retry_delay=delay, response_text=text, headers=hdrs,
            )
        if resp.status_code == 503:
            raise ProviderError(
                "Service unavailable (503)",
                status_code=503, response_text=text, headers=hdrs,
            )
        if resp.status_code != 200:
            raise ProviderError(
                f"HTTP {resp.status_code}: {text[:300]}",
                status_code=resp.status_code, response_text=text, headers=hdrs,
            )

        try:
            body    = resp.json()
            content = body["choices"][0]["message"]["content"]
            tokens  = body.get("usage", {}).get("total_tokens", 0)
            return content, tokens, hdrs
        except (KeyError, IndexError, ValueError) as e:
            raise ProviderError(
                f"Malformed response: {e} — {text[:200]}",
                status_code=resp.status_code, response_text=text, headers=hdrs,
            )

    def fetch_limits(self, api_key: str, model: str, timeout: float = 3.0) -> dict | None:
        """Groq/Cerebras: rate limit headers included in every response."""
        try:
            resp = requests.post(
                self._generate_url,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type":  "application/json",
                },
                json={
                    "model":    model,
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 1,
                },
                timeout=timeout,
            )
            hdrs = dict(resp.headers)
            rpm = _parse_header_int(hdrs, [
                "x-ratelimit-limit-requests",
                "x-ratelimit-limit-requests-minute",
            ])
            rpd = _parse_header_int(hdrs, [
                "x-ratelimit-limit-requests-day",
                "x-ratelimit-limit-requests-daily",
            ])
            tpm = _parse_header_int(hdrs, [
                "x-ratelimit-limit-tokens",
                "x-ratelimit-limit-tokens-minute",
            ])
            tpd = _parse_header_int(hdrs, [
                "x-ratelimit-limit-tokens-day",
                "x-ratelimit-limit-tokens-daily",
            ])
            if any([rpm, rpd, tpm, tpd]):
                return {
                    "rpm": rpm or 0,
                    "rpd": rpd or 0,
                    "tpm": tpm or 0,
                    "tpd": tpd or 0,
                    "source": "live",
                }
        except Exception:
            pass
        return None


# ── Provider registry ─────────────────────────────────────────────────────────

def _get_provider_cfg(key: str) -> dict:
    return next(p for p in PROVIDERS if p["key"] == key)


# ── Cerebras-specific provider ────────────────────────────────────────────────

class CerebrasProvider(OpenAICompatProvider):
    """
    Cerebras adapter — extends OpenAICompatProvider with:
    - JSON schema structured output (response_format)
    - max_completion_tokens to avoid over-estimation by Cerebras
    - cached_tokens extraction from usage.prompt_tokens_details
    - real-time rate limit headers (x-ratelimit-reset-tokens-minute)
    - GLM disable_reasoning support (separate from reasoning_effort)
    """

    def generate(
        self,
        api_key:               str,
        model:                 str,
        prompt:                str,
        temperature:           float = 0.1,
        reasoning_effort:      str   = "",
        response_format:       dict  | None = None,
        max_completion_tokens: int   = 0,
    ) -> tuple[str, int, dict]:
        from .config import REASONING_SUPPORT

        body: dict = {
            "model":       model,
            "messages":    [{"role": "user", "content": prompt}],
            "temperature": temperature,
        }

        # max_completion_tokens — critical for Cerebras to avoid over-estimation
        # Without this, Cerebras assumes full MSL and triggers rate limits early
        if max_completion_tokens > 0:
            body["max_completion_tokens"] = max_completion_tokens

        # Structured output (JSON schema or JSON object)
        if response_format:
            body["response_format"] = response_format

        # Reasoning control — model-specific
        if reasoning_effort:
            r_cfg = REASONING_SUPPORT.get(model, {})
            r_type = r_cfg.get("type", "")

            if r_type == "effort" and reasoning_effort not in ("none", "off", ""):
                # gpt-oss-120b and qwen-3-235b use reasoning_effort
                body["reasoning_effort"] = reasoning_effort

            elif r_type == "disable":
                # zai-glm-4.7 uses disable_reasoning flag
                # "off" = reasoning disabled, "on" = reasoning enabled
                body["disable_reasoning"] = (reasoning_effort == "off")

        resp = requests.post(
            self._generate_url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type":  "application/json",
            },
            json=body,
            timeout=120,
        )
        hdrs, text = dict(resp.headers), resp.text

        if resp.status_code == 429:
            delay = parse_retry_delay(text, hdrs)

            # ── Header-based detection (Cerebras provides all rate limit headers) ─
            rpd_remaining = -1
            for hdr in ("x-ratelimit-remaining-requests-day",
                        "x-ratelimit-remaining-requests"):
                v = hdrs.get(hdr, "").strip()
                if v.isdigit():
                    rpd_remaining = int(v)
                    break

            tpm_remaining = -1
            for hdr in ("x-ratelimit-remaining-tokens-minute",
                        "x-ratelimit-remaining-tokens"):
                v = hdrs.get(hdr, "").strip()
                if v.isdigit():
                    tpm_remaining = int(v)
                    break

            # RPD == 0 from header → definitively exhausted for today
            is_rpd = (rpd_remaining == 0)

            # TPD from message body (Cerebras-specific wording)
            is_tpd = (not is_rpd) and bool(re.search(
                r'tokens?\s+per\s+day|token.*limit|TPD',
                text, re.IGNORECASE
            ))

            # For pure TPM rate limit, use reset header for accurate delay
            if not is_rpd and not is_tpd:
                tpm_reset = hdrs.get("x-ratelimit-reset-tokens-minute", "").strip()
                if tpm_reset.isdigit():
                    delay = max(delay, int(tpm_reset) + 1)

            raise ProviderError(
                f"Rate limit (429) — retry in {delay}s",
                status_code=429, is_rate_limit=True,
                is_tpd=(is_tpd or is_rpd),
                retry_delay=delay, response_text=text, headers=hdrs,
            )
        if resp.status_code == 503:
            raise ProviderError(
                "Service unavailable (503)",
                status_code=503, response_text=text, headers=hdrs,
            )
        if resp.status_code != 200:
            raise ProviderError(
                f"HTTP {resp.status_code}: {text[:300]}",
                status_code=resp.status_code, response_text=text, headers=hdrs,
            )

        try:
            data    = resp.json()
            content = data["choices"][0]["message"]["content"]

            # Extract token usage — prefer fresh tokens (exclude cached)
            usage         = data.get("usage", {})
            total_tokens  = usage.get("total_tokens", 0)
            cached_tokens = (
                usage.get("prompt_tokens_details", {}).get("cached_tokens", 0)
            )
            fresh_tokens  = total_tokens - cached_tokens

            # Inject useful fields into headers dict for scheduler
            hdrs["_cached_tokens"]      = str(cached_tokens)
            hdrs["_fresh_tokens"]       = str(fresh_tokens)
            hdrs["_total_tokens"]       = str(total_tokens)

            return content, fresh_tokens, hdrs
        except (KeyError, IndexError, ValueError) as e:
            raise ProviderError(
                f"Malformed response: {e} — {text[:200]}",
                status_code=resp.status_code, response_text=text, headers=hdrs,
            )

    def fetch_limits(self, api_key: str, model: str, timeout: float = 3.0) -> dict | None:
        """Cerebras: rate limit headers in every response."""
        try:
            resp = requests.post(
                self._generate_url,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type":  "application/json",
                },
                json={
                    "model":                model,
                    "messages":             [{"role": "user", "content": "hi"}],
                    "max_completion_tokens": 1,
                },
                timeout=timeout,
            )
            hdrs = dict(resp.headers)
            rpm = _parse_header_int(hdrs, [
                "x-ratelimit-limit-requests",
                "x-ratelimit-limit-requests-minute",
            ])
            rpd = _parse_header_int(hdrs, [
                "x-ratelimit-limit-requests-day",
            ])
            tpm = _parse_header_int(hdrs, [
                "x-ratelimit-limit-tokens",
                "x-ratelimit-limit-tokens-minute",
            ])
            tpd = _parse_header_int(hdrs, [
                "x-ratelimit-limit-tokens-day",
            ])
            if any([rpm, rpd, tpm, tpd]):
                return {
                    "rpm": rpm or 0,
                    "rpd": rpd or 0,
                    "tpm": tpm or 0,
                    "tpd": tpd or 0,
                    "source": "live",
                }
        except Exception:
            pass
        return None

_REGISTRY: dict[str, BaseProvider] = {
    "gemini":   GeminiProvider(),
    "groq":     OpenAICompatProvider(
                    "groq",
                    _get_provider_cfg("groq")["url_models"],
                    _get_provider_cfg("groq")["url_generate"],
                ),
    "cerebras": CerebrasProvider(
                    "cerebras",
                    _get_provider_cfg("cerebras")["url_models"],
                    _get_provider_cfg("cerebras")["url_generate"],
                ),
}


def get_provider(provider_key: str) -> BaseProvider:
    p = _REGISTRY.get(provider_key)
    if p is None:
        raise ValueError(f"Unknown provider: {provider_key!r}")
    return p


def list_provider_keys() -> list[str]:
    return list(_REGISTRY.keys())
