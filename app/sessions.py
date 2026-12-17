"""Gufo's execution sessions: what each is doing now and its work since start.

`/slots` has one entry per session and covers every client, including those that
bypass this proxy. A session is a processing slot, not a conversation. Only the
numbers below are read; prompts and request ids are not, and nothing is stored.
"""

from __future__ import annotations

import re
from typing import Any

from .extract import as_float, as_int

MAX_SESSIONS = 64
_TOTALS = {
    "gufo_slot_prompt_tokens_total": "prompt_tokens",
    "gufo_slot_prefill_seconds_total": "prefill_seconds",
    "gufo_slot_generated_tokens_total": "generated_tokens",
    "gufo_slot_decode_seconds_total": "decode_seconds",
}
_SERIES = re.compile(r'^(gufo_slot_[a-z_]+)\{slot="(\d{1,3})"\}$')


def _rate(tokens: float | None, seconds: float | None) -> float | None:
    return tokens / seconds if tokens and seconds else None


def read_totals(samples: dict[str, float]) -> dict[int, dict[str, float]]:
    """Per-session counters from /metrics (Gufo 0.43+); empty when absent."""
    out: dict[int, dict[str, float]] = {}
    for series, value in samples.items():
        match = _SERIES.match(series)
        if match and (name := _TOTALS.get(match[1])) and value >= 0:
            out.setdefault(int(match[2]), {})[name] = value
    return out


def _current(slot: dict[str, Any]) -> dict[str, Any]:
    """The request a busy session is working on."""
    prompt = as_int(slot.get("n_prompt_tokens"))
    cached = as_int(slot.get("n_prompt_tokens_cache")) or 0
    # Gufo counts cached tokens separately from the ones it has prefilled.
    processed = as_int(slot.get("n_prompt_tokens_processed")) or 0
    tokens = slot.get("next_token")
    first = tokens[0] if isinstance(tokens, list) and tokens else None
    generated = (as_int(first.get("n_decoded")) if isinstance(first, dict) else None) or 0
    context = as_int(slot.get("n_ctx"))
    done = cached + processed
    return {
        "phase": "generating" if generated else "prefill",
        "prompt_tokens": prompt,
        "cached_tokens": cached,
        "prompt_done_tokens": done if prompt is None else min(done, prompt),
        "generated_tokens": generated,
        "context_used_pct": min(100.0, 100.0 * (done + generated) / context) if context else None,
        "prefill_tps": _rate(processed, (as_float(slot.get("prompt_ms")) or 0) / 1000),
        "decode_tps": _rate(generated, (as_float(slot.get("predicted_ms")) or 0) / 1000),
    }


def describe(slots: Any, totals: dict[int, dict[str, float]]) -> list[dict[str, Any]] | None:
    """Sessions by id, or None when the server does not report live ones."""
    if not isinstance(slots, list):
        return None
    out = []
    for slot in slots[:MAX_SESSIONS]:
        if not isinstance(slot, dict) or not isinstance(slot.get("is_processing"), bool):
            return None  # before Gufo 0.7 the entries were placeholders
        ident = as_int(slot.get("id"))
        if ident is None:
            return None
        total = totals.get(ident)
        out.append(
            {
                "id": ident,
                "context_length": as_int(slot.get("n_ctx")),
                "current": _current(slot) if slot["is_processing"] else None,
                "since_start": {
                    "prompt_tokens": as_int(total.get("prompt_tokens")),
                    "generated_tokens": as_int(total.get("generated_tokens")),
                    "prefill_tps": _rate(total.get("prompt_tokens"), total.get("prefill_seconds")),
                    "decode_tps": _rate(total.get("generated_tokens"), total.get("decode_seconds")),
                }
                if total
                else None,
            }
        )
    return out or None
