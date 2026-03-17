"""
parser.py — ParseRecoveryPipeline + prompt builders.

Parse pipeline (strict → loose → merge → positional):
  Stage 1: strict  — [N] prefix regex
  Stage 2: loose   — N. or N) prefix
  Stage 3: merge   — combine stage 1+2 partial results
  Stage 4: positional fallback — line-by-line mapping

Mini-batch and solo retry are handled by the engine (they need the executor),
but the pipeline itself is a pure function — no I/O, easily testable.
"""

from __future__ import annotations

import re


# ── Placeholder tokenizer ─────────────────────────────────────────────────────
#
# Problem: LLMs auto-normalize backslash sequences like \@ → @ and \" → "
# because they treat \ as an escape character.
#
# Solution: encode problematic sequences into harmless tokens before sending
# to the LLM, then decode them back after receiving the response.
#
# Token format: [BR][XX] where BR = backslash, XX = code name.
# These tokens are safe because:
#   - Square brackets are common in the prompt format ([N] prefix) so LLM
#     knows not to translate them
#   - The combinations [BR][AT] etc. never appear naturally in game text
#
# Only backslash-combinations are tokenized — standalone symbols like
# commas, dots, quotes are left as-is so the LLM can read the text normally.

# Order matters: longer patterns first to avoid partial matches.
# e.g. \\ must come before \ to avoid double-encoding.
_ENCODE_MAP: list[tuple[str, str]] = [
    # Backslash combinations (most important — these are what LLMs normalize)
    ("\\\\", "[BR][BR]"),   # literal backslash — must be first
    ("\\n",  "[BR][NL]"),   # newline
    ("\\t",  "[BR][TB]"),   # tab
    ("\\r",  "[BR][CR]"),   # carriage return
    ("\\@",  "[BR][AT]"),   # AliceSoft: clear dialog box
    ("\\!",  "[BR][EX]"),   # AliceSoft: pause/wait input
    ("\\\"", "[BR][DQ]"),   # escaped double quote
    ("\\'",  "[BR][SQ]"),   # escaped single quote
    ("\\[",  "[BR][LB]"),   # escaped left bracket
    ("\\]",  "[BR][RB]"),   # escaped right bracket
]

# Decode map is the reverse — built automatically
_DECODE_MAP: list[tuple[str, str]] = [(tok, orig) for orig, tok in reversed(_ENCODE_MAP)]


def encode_placeholders(text: str) -> str:
    """
    Replace backslash sequences with safe tokens before sending to LLM.
    Example: 'Hello\\@World' → 'Hello[BR][AT]World'
    """
    for original, token in _ENCODE_MAP:
        text = text.replace(original, token)
    return text


def decode_placeholders(text: str) -> str:
    """
    Restore tokens back to original backslash sequences after LLM response.
    Example: 'Halo[BR][AT]Dunia' → 'Halo\\@Dunia'
    """
    for token, original in _DECODE_MAP:
        text = text.replace(token, original)
    return text


# ── System prompts ─────────────────────────────────────────────────────────────

_TRANSLATE_SYS = (
    "You are a professional translator. "
    "Output ONLY the translated lines with their [N] prefix — "
    "no explanations, no notes, no reasoning, no commentary."
)

_REPAIR_SYS = (
    "You are a professional translation editor. "
    "Your ONLY job is to correct the TRANSLATED text — never the original. "
    "OUTPUT LANGUAGE must exactly match the Translated text language. "
    "CRITICAL: Do NOT translate the text into another language. "
    "CRITICAL: Do NOT output the source/original language. "
    "CRITICAL: If the Translated text is already correct, return it unchanged. "
    "Return ONLY the corrected numbered lines with [N] prefix. "
    "Do NOT explain, do NOT comment."
)


# ── Prompt builders ───────────────────────────────────────────────────────────

def build_translate_prompt(
    rows:                list[tuple[int, str]],
    src_lang:            str,
    tgt_lang:            str,
    style_prompt:        str,
    context_rows:        list[tuple[int, str]] | None = None,
    global_context:      str = "",
    custom_placeholders: str = "",
    prompt_format:       str = "plain",   # "plain" | "json"
) -> str:
    import json as _json
    n = len(rows)

    # Encode placeholders in each row before building the prompt
    encoded_rows = [(rn, encode_placeholders(txt)) for rn, txt in rows]

    ctx_block = ""
    if global_context.strip():
        ctx_block += f"\nGlobal context (applies to all lines):\n{global_context.strip()}\n"
    if context_rows:
        ctx_lines  = "\n".join(f"[{rn}] {encode_placeholders(ctx)}" for rn, ctx in context_rows)
        ctx_block += f"\nPer-row context (same row numbers):\n{ctx_lines}\n"

    ph_note = ""
    if custom_placeholders.strip():
        ph_note = f"\nAdditional placeholders to preserve exactly: {custom_placeholders.strip()}"

    lang_note = ""
    if src_lang and src_lang.lower() not in ("auto", "detect", ""):
        lang_note = (
            f"- Source language is {src_lang} ONLY. "
            f"If a line is NOT in {src_lang}, copy it EXACTLY character by character — "
            f"do NOT translate it.\n"
        )

    rules = (
        f"RULES:\n"
        f"- Output EXACTLY {n} lines in the same order\n"
        f"- Each line is COMPLETELY INDEPENDENT — translate it exactly as-is\n"
        f"- Do NOT complete, fix, or extend incomplete lines — "
        f"if the source has no closing quote, the output must not have one either\n"
        f"- Do NOT add punctuation (! . ? etc.) that does not exist in the source line\n"
        f"- [BR][XX] tokens are engine codes — copy them byte-for-byte at the same position\n"
        f"- Do NOT add or remove [BR][DQ] tokens — only copy what is in that line\n"
        f"- Japanese quotation marks 「」『』— preserve them EXACTLY, "
        f"never replace with \" \" « » ( ) or any other characters\n"
        f"{lang_note}"
        f"- Format codes (%s %d %f %02d), brace tokens ({{0}} {{name}}), "
        f"tags ([tag] <tag>) — copy as-is\n"
    )

    if prompt_format == "json":
        # JSON mode: input as JSON object, output must be JSON object with same keys
        input_obj = {str(rn): txt for rn, txt in encoded_rows}
        input_json = _json.dumps(input_obj, ensure_ascii=False, indent=None)
        return (
            f"{_TRANSLATE_SYS}\n\n"
            f"Translate {n} line(s) from {src_lang} to {tgt_lang}.\n"
            f"Style: {style_prompt}\n"
            f"{ctx_block}{ph_note}\n"
            f"{rules}"
            f"- Input and output are JSON objects with the same numeric string keys\n"
            f"- Output ONLY the JSON object — no explanation, no markdown\n\n"
            f"Input:\n{input_json}\n\nOutput:"
        )
    else:
        # Plain text mode (default)
        numbered = "\n".join(f"[{rn}] {txt}" for rn, txt in encoded_rows)
        return (
            f"{_TRANSLATE_SYS}\n\n"
            f"Translate {n} line(s) from {src_lang} to {tgt_lang}.\n"
            f"Style: {style_prompt}\n"
            f"{ctx_block}{ph_note}\n"
            f"{rules}"
            f"- Every output line MUST begin with its original [N] prefix\n\n"
            f"Input:\n{numbered}\n\nOutput:"
        )


def build_translate_solo_prompt(
    text:                str,
    src_lang:            str,
    tgt_lang:            str,
    style_prompt:        str,
    context:             str = "",
    global_context:      str = "",
    custom_placeholders: str = "",
) -> str:
    encoded_text = encode_placeholders(text)
    ctx = ""
    if global_context.strip():
        ctx += f"Global context: {global_context.strip()}\n"
    if context.strip():
        ctx += f"Row context: {context.strip()}\n"
    ph_note = ""
    if custom_placeholders.strip():
        ph_note = f"Preserve these placeholders exactly: {custom_placeholders.strip()}\n"
    lang_note = ""
    if src_lang and src_lang.lower() not in ("auto", "detect", ""):
        lang_note = (
            f"If the text is NOT in {src_lang}, return it EXACTLY character by character unchanged.\n"
        )
    return (
        f"You are a professional translator.\n"
        f"Translate from {src_lang} to {tgt_lang}.\n"
        f"Style: {style_prompt}\n"
        f"{ctx}{ph_note}"
        f"{lang_note}"
        "Copy [BR][XX] engine tokens, format codes (%s %d %f), and brace tokens ({0} {name}) exactly as-is.\n"
        "Preserve Japanese quotation marks 「」『』 exactly — never replace them with other characters.\n"
        "Do NOT add punctuation that does not exist in the source.\n"
        f"Return ONLY the translated text — no explanation, no prefix.\n\n"
        f"Text: {encoded_text}\n\nTranslation:"
    )


def build_repair_prompt(
    rows_data:   list[dict],
    repair_mode: str,
    src_lang:    str = "",
    tgt_lang:    str = "",
) -> str:
    n        = len(rows_data)
    row_nums = [d["row_num"] for d in rows_data]
    example  = row_nums[0]
    lang_note = (
        f"Translation language: {tgt_lang}. Source language: {src_lang}. "
        if tgt_lang else ""
    )

    if repair_mode == "repair":
        instruction = (
            f"{lang_note}"
            f"Review each TRANSLATED line for typos, grammar errors, and unnatural phrasing. "
            f"Output must be in {tgt_lang or 'the same language as the translation'}. "
            f"Do NOT translate back to the source language."
        )
        lines = [f"[{d['row_num']}] {encode_placeholders(d['translated'])}" for d in rows_data]

    elif repair_mode == "repair_compare":
        instruction = (
            f"{lang_note}"
            f"The 'Original' is the SOURCE text. The 'Translated' is the TARGET text in "
            f"{tgt_lang or 'target language'}. "
            f"Compare them for meaning accuracy, then fix typos and unnatural phrasing "
            f"in the TRANSLATED text. "
            f"Your output MUST be in {tgt_lang or 'the translation language'} — "
            f"never in the source language."
        )
        lines = [
            f"[{d['row_num']}]\n"
            f"  Original   : {encode_placeholders(d.get('original',''))}\n"
            f"  Translated : {encode_placeholders(d['translated'])}"
            for d in rows_data
        ]

    else:  # repair_compare_context
        instruction = (
            f"{lang_note}"
            f"The 'Original' is SOURCE text. The 'Translated' is the TARGET text in "
            f"{tgt_lang or 'target language'}. "
            f"Use the Context and Original to verify meaning accuracy, then fix any errors "
            f"in the TRANSLATED text. "
            f"Your output MUST be in {tgt_lang or 'the translation language'} — "
            f"never in the source language."
        )
        lines = [
            f"[{d['row_num']}]\n"
            f"  Context    : {encode_placeholders(d.get('context',''))}\n"
            f"  Original   : {encode_placeholders(d.get('original',''))}\n"
            f"  Translated : {encode_placeholders(d['translated'])}"
            for d in rows_data
        ]

    numbered = "\n".join(lines)
    nums_str = ", ".join(str(r) for r in row_nums)
    return (
        f"{_REPAIR_SYS}\n\n"
        f"{instruction}\n\n"
        f"CRITICAL OUTPUT FORMAT:\n"
        f"- You MUST output EXACTLY {n} line(s) with [N] prefix\n"
        f"- Row numbers to output (in order): {nums_str}\n"
        f"- Format each line EXACTLY as: [ROW_NUMBER] corrected text here\n"
        f"- Example: [{example}] Corrected translation in "
        f"{tgt_lang or 'target language'} here.\n"
        f"- Do NOT skip the [N] prefix — it is required for parsing\n"
        f"- Do NOT output the Original — output ONLY the corrected Translated text\n"
        f"- If a translation is already correct, return it unchanged with the [N] prefix\n"
        f"- Preserve all placeholder patterns exactly (e.g. {{0}}, %s, \\n)\n\n"
        f"Input:\n{numbered}\n\nOutput:"
    )


def build_repair_solo_prompt(
    translated:  str,
    repair_mode: str,
    original:    str = "",
    context:     str = "",
    src_lang:    str = "",
    tgt_lang:    str = "",
) -> str:
    lang_note = (
        f"Output language: {tgt_lang}. Do NOT output in {src_lang}.\n"
        if tgt_lang else ""
    )
    # Encode before building body — safe, no risk of double-encode
    enc_translated = encode_placeholders(translated)
    enc_original   = encode_placeholders(original)
    enc_context    = encode_placeholders(context)

    if repair_mode == "repair":
        instruction = (
            f"{lang_note}"
            f"Fix typos, grammar errors, and unnatural phrasing in this translation. "
            f"Output must be in {tgt_lang or 'the same language as the translation'}."
        )
        body = f"Translation: {enc_translated}"
    elif repair_mode == "repair_compare":
        instruction = (
            f"{lang_note}"
            f"The Original is the SOURCE. The Translation is in "
            f"{tgt_lang or 'target language'}. "
            f"Fix inaccuracies and unnatural phrasing in the Translation. "
            f"Output ONLY the corrected Translation in {tgt_lang or 'target language'}."
        )
        body = f"Original   : {enc_original}\nTranslation: {enc_translated}"
    else:
        instruction = (
            f"{lang_note}"
            f"The Original is the SOURCE. The Translation is in "
            f"{tgt_lang or 'target language'}. "
            f"Use Context and Original to verify meaning, then fix the Translation. "
            f"Output ONLY the corrected Translation in {tgt_lang or 'target language'}."
        )
        body = f"Context    : {enc_context}\nOriginal   : {enc_original}\nTranslation: {enc_translated}"

    return (
        f"You are a professional translation editor.\n"
        f"{instruction}\n\n"
        f"{body}\n\n"
        f"Return ONLY the corrected translation — nothing else.\n\nCorrected:"
    )


# ── Parse recovery pipeline ───────────────────────────────────────────────────

class ParseRecoveryPipeline:
    """
    Stateless parse pipeline.
    Input:  raw LLM text + list of expected row numbers
    Output: dict[row_num → translated_str]

    Stages run in order; each stage short-circuits if result is good enough.
    """

    GOOD_RATIO = 0.8   # ≥80% parsed = accept

    def recover(
        self,
        text:              str,
        expected_row_nums: list[int],
    ) -> dict[int, str]:
        """Run full pipeline and return best result."""
        n = len(expected_row_nums)
        if n == 0:
            return {}

        # Stage 1: strict [N] prefix
        s1 = self._parse_strict(text)
        if self._good(s1, n):
            return s1

        # Stage 2: loose N. or N) prefix
        s2 = self._parse_loose(text, expected_row_nums)
        if self._good(s2, n):
            return s2

        # Stage 3: merge s1 + s2
        merged = {**s2, **s1}   # s1 wins on conflict (stricter format)
        if self._good(merged, n):
            return merged

        # Stage 4: positional fallback
        return self._parse_positional(text, expected_row_nums)

    def missing_rows(
        self,
        parsed:   dict[int, str],
        expected: list[int],
    ) -> list[int]:
        return [rn for rn in expected if not parsed.get(rn, "").strip()]

    # ── Stage implementations ─────────────────────────────────────────────────

    def _parse_strict(self, text: str) -> dict[int, str]:
        """Match [N] text patterns."""
        result = {}
        for m in re.finditer(
            r'\[(\d+)\]\s*(.*?)(?=\n\s*\[\d+\]|\Z)', text, re.DOTALL
        ):
            rn  = int(m.group(1))
            val = self._clean(m.group(2))
            if val:
                result[rn] = decode_placeholders(val)
        return result

    def _parse_loose(self, text: str, expected: list[int]) -> dict[int, str]:
        """Match N. or N) patterns where N is an expected row number."""
        result  = {}
        exp_set = set(expected)
        for m in re.finditer(r'^\s*(\d+)[.)]\s+(.*)', text, re.MULTILINE):
            rn  = int(m.group(1))
            val = self._clean(m.group(2))
            if rn in exp_set and val:
                result[rn] = decode_placeholders(val)
        return result

    def _parse_positional(self, text: str, expected: list[int]) -> dict[int, str]:
        """Last resort: map non-empty lines to expected row numbers by position."""
        lines  = [l.strip() for l in text.strip().split("\n") if l.strip()]
        result = {}
        for i, rn in enumerate(expected):
            if i < len(lines):
                result[rn] = decode_placeholders(self._clean(lines[i]))
        return result

    def _clean(self, val: str) -> str:
        """Strip leaked [N] prefixes and N./N) from value."""
        val = val.strip()
        val = re.sub(r'^(\[[\dN]+\]\s*)+', '', val).strip()
        val = re.sub(r'^\d+[.)]\s+', '', val).strip()
        return val

    def _good(self, result: dict[int, str], n: int) -> bool:
        return len(result) >= n * self.GOOD_RATIO


# ── JSON schema builder ───────────────────────────────────────────────────────

def build_json_schema(row_numbers: list[int]) -> dict:
    """
    Build a strict JSON schema for Cerebras structured output.
    Keys are string row numbers e.g. "390", "391", ...
    All keys required, no additional properties allowed.

    Usage:
        schema = build_json_schema([390, 391, 392])
        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": "translation",
                "strict": True,
                "schema": schema,
            }
        }
    """
    keys = [str(rn) for rn in row_numbers]
    return {
        "type": "object",
        "properties": {k: {"type": "string"} for k in keys},
        "required": keys,
        "additionalProperties": False,
    }


def parse_json_response(
    text:              str,
    expected_row_nums: list[int],
) -> dict[int, str]:
    """
    Parse a JSON response from Cerebras structured output.
    Falls back to plain-text pipeline on any JSON error.

    Returns dict[row_num → translated_str] with decode_placeholders applied.
    """
    import json as _json

    text = text.strip()

    # Strip markdown fences if model wrapped in ```json ... ```
    if text.startswith("```"):
        lines = text.splitlines()
        text  = "\n".join(
            l for l in lines
            if not l.strip().startswith("```")
        ).strip()

    try:
        data = _json.loads(text)
        result: dict[int, str] = {}
        for rn in expected_row_nums:
            val = data.get(str(rn), "").strip()
            if val:
                result[rn] = decode_placeholders(val)
        return result
    except (_json.JSONDecodeError, AttributeError):
        # Fallback: try plain-text pipeline
        pipeline = ParseRecoveryPipeline()
        return pipeline.recover(text, expected_row_nums)
