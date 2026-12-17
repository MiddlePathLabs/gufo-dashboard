"""Aggregations for the dashboard API (read-only, per-model aware).

Rules:
- Weighted rates are primary (tokens per second from summed tokens / summed ms).
- Rates, TTFT, cache and acceptance are only ever computed per model.
- Missing data stays null; coverage is reported as `n` / `of`.
- `range=all` sums come from `daily_rollup` (survives retention); percentiles
  only cover retained raw rows and report `percentile_window_start_ms`.
"""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import UTC, datetime
from typing import Any

from . import lora
from .db import ROLLUP_FIELDS

RANGES_MS: dict[str, int | None] = {
    "1h": 3_600_000,
    "24h": 86_400_000,
    "7d": 7 * 86_400_000,
    "30d": 30 * 86_400_000,
    "all": None,
}
MAX_TIMESERIES_BUCKETS = 10_000


class TooManyBuckets(ValueError):
    """The requested chart would exceed the response allocation limit."""


BUCKETS_MS = (
    10_000,
    30_000,
    60_000,
    120_000,
    300_000,
    600_000,
    900_000,
    1_800_000,
    3_600_000,
    7_200_000,
    10_800_000,
    21_600_000,
    43_200_000,
    86_400_000,
    7 * 86_400_000,
)
_REQUEST_SERIES_AVG = (
    "context_used_pct",
    "context_length",
    "cache_restore_bytes",
    "cache_common_prefix_tokens",
    "queue_ms",
    "mean_inter_token_ms",
    "max_inter_token_ms",
    "proxy_ttfb_ms",
    "queue_depth_at_submit",
    "client_queue_depth_at_submit",
    "resident_requests_at_admission",
    "requested_logical_concurrency",
    "physical_execution_width",
    "prefill_chunks",
)
_REQUEST_SERIES_SELECT = ", ".join(
    f"AVG({name}) AS {name}, COUNT({name}) AS {name}_n" for name in _REQUEST_SERIES_AVG
)

_COUNTED_ERROR = "(http_status >= 400 OR error_code = 'upstream_unreachable')"

# Raw-row equivalents of daily_rollup columns (see db.rollup_contribution).
AGG_SQL = {
    "requests": "COUNT(*)",
    "errors": f"SUM(CASE WHEN {_COUNTED_ERROR} THEN 1 ELSE 0 END)",
    "cancelled": "SUM(CASE WHEN finish_reason = 'client_cancelled' THEN 1 ELSE 0 END)",
    "streaming": "SUM(CASE WHEN is_streaming THEN 1 ELSE 0 END)",
    "vision": "SUM(CASE WHEN is_vision THEN 1 ELSE 0 END)",
    "prompt_tokens": "SUM(prompt_tokens)",
    "cached_tokens": "SUM(cached_tokens)",
    "completion_tokens": "SUM(completion_tokens)",
    "reasoning_tokens": "SUM(reasoning_tokens)",
    "share_cached": "SUM(CASE WHEN cached_tokens IS NOT NULL AND prompt_tokens IS NOT NULL THEN cached_tokens END)",
    "share_prompt": "SUM(CASE WHEN cached_tokens IS NOT NULL AND prompt_tokens IS NOT NULL THEN prompt_tokens END)",
    "prefill_tokens_w": "SUM(CASE WHEN prefill_tokens > 0 AND prefill_ms > 0 THEN prefill_tokens END)",
    "prefill_ms_w": "SUM(CASE WHEN prefill_tokens > 0 AND prefill_ms > 0 THEN prefill_ms END)",
    "decode_tokens_w": "SUM(CASE WHEN completion_tokens > 0 AND decode_ms > 0 THEN completion_tokens END)",
    "decode_ms_w": "SUM(CASE WHEN completion_tokens > 0 AND decode_ms > 0 THEN decode_ms END)",
    "draft_tokens": "SUM(CASE WHEN draft_tokens IS NOT NULL AND draft_tokens_accepted IS NOT NULL THEN draft_tokens END)",
    "draft_accepted": "SUM(CASE WHEN draft_tokens IS NOT NULL AND draft_tokens_accepted IS NOT NULL THEN draft_tokens_accepted END)",
    "draft_requests": "SUM(CASE WHEN draft_tokens IS NOT NULL AND draft_tokens_accepted IS NOT NULL THEN 1 ELSE 0 END)",
    "cache_hits": "SUM(CASE WHEN cache_hit = 1 THEN 1 ELSE 0 END)",
    "cache_known": "SUM(CASE WHEN cache_hit IS NOT NULL THEN 1 ELSE 0 END)",
    "restore_ms_sum": "SUM(CASE WHEN cache_hit = 1 THEN cache_restore_ms END)",
    "restore_n": "SUM(CASE WHEN cache_hit = 1 AND cache_restore_ms IS NOT NULL THEN 1 ELSE 0 END)",
    "ttft_sum": "SUM(ttft_ms)",
    "ttft_n": "COUNT(ttft_ms)",
    "ttft_proxy_n": "SUM(CASE WHEN ttft_source = 'proxy_stream' THEN 1 ELSE 0 END)",
    "latency_sum": "SUM(total_request_ms)",
    "latency_n": "COUNT(total_request_ms)",
    "latency_max": "MAX(total_request_ms)",
}
assert set(ROLLUP_FIELDS) | {"latency_max"} == set(AGG_SQL)

_AGG_SELECT = ", ".join(f"{sql} AS {name}" for name, sql in AGG_SQL.items())
_ROLLUP_SELECT = (
    ", ".join(f"SUM({f}) AS {f}" for f in ROLLUP_FIELDS) + ", MAX(latency_max) AS latency_max"
)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def percentile(values: list[float], p: float) -> float | None:
    """Linear-interpolated percentile (p in 0..100)."""
    return _sorted_percentile(sorted(values), p)


def _sorted_percentile(s: list[float], p: float) -> float | None:
    if not s:
        return None
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * p / 100.0
    lo = math.floor(k)
    hi = math.ceil(k)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def _ratio(num: float | None, den: float | None, scale: float = 1.0) -> float | None:
    if num is None or not den:
        return None
    return scale * num / den


def _i(v: Any) -> int:
    return int(v or 0)


def resolve_range(range_: str, now: int) -> tuple[int | None, int]:
    if range_ not in RANGES_MS:
        raise ValueError("invalid range")
    span = RANGES_MS[range_]
    return (None if span is None else now - span), now


def _where(start: int | None, end: int | None, model: str | None) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if start is not None:
        clauses.append("completed_at_ms >= ?")
        params.append(start)
    if end is not None:
        clauses.append("completed_at_ms <= ?")
        params.append(end)
    if model == "":  # rows whose model is unknown (rollup key '')
        clauses.append("model IS NULL")
    elif model is not None:
        clauses.append("model = ?")
        params.append(model)
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def counts_block(a: dict[str, Any]) -> dict[str, Any]:
    """Counts and token totals: safe to aggregate across models."""
    requests = _i(a.get("requests"))
    errors = _i(a.get("errors"))
    return {
        "requests": requests,
        "errors": errors,
        "error_rate": _ratio(errors, requests),
        "cancelled": _i(a.get("cancelled")),
        "streaming": _i(a.get("streaming")),
        "vision": _i(a.get("vision")),
        "prompt_tokens": _i(a.get("prompt_tokens")),
        "cached_tokens": _i(a.get("cached_tokens")),
        "generated_tokens": _i(a.get("completion_tokens")),
        "reasoning_tokens": _i(a.get("reasoning_tokens")),
        "latency_avg_ms": _ratio(a.get("latency_sum"), a.get("latency_n")),
        "latency_max_ms": a.get("latency_max"),
    }


def rates_block(a: dict[str, Any]) -> dict[str, Any]:
    """Per-model only: never call this on sums spanning several models."""
    prefill_tps = _ratio(a.get("prefill_tokens_w"), a.get("prefill_ms_w"), 1000.0)
    return {
        "decode_tps_weighted": _ratio(a.get("decode_tokens_w"), a.get("decode_ms_w"), 1000.0),
        "prefill_tps_weighted": prefill_tps,
        "ttft_avg_ms": _ratio(a.get("ttft_sum"), a.get("ttft_n")),
        "ttft_n": _i(a.get("ttft_n")),
        "ttft_proxy_stream_n": _i(a.get("ttft_proxy_n")),
        "cache_hits": _i(a.get("cache_hits")),
        "cache_misses": _i(a.get("cache_known")) - _i(a.get("cache_hits")),
        "cache_known_n": _i(a.get("cache_known")),
        "cache_hit_rate": _ratio(a.get("cache_hits"), a.get("cache_known")),
        "cached_token_share": _ratio(a.get("share_cached"), a.get("share_prompt")),
        "cache_restore_avg_ms": _ratio(a.get("restore_ms_sum"), a.get("restore_n")),
        "saved_prefill_s_estimate": (
            _ratio(a.get("cached_tokens"), prefill_tps)
            if prefill_tps and a.get("cached_tokens")
            else None
        ),
        "draft_tokens": _i(a.get("draft_tokens")),
        "draft_accepted": _i(a.get("draft_accepted")),
        "draft_requests": _i(a.get("draft_requests")),
        "draft_acceptance": _ratio(a.get("draft_accepted"), a.get("draft_tokens")),
    }


def _agg_raw(
    conn: sqlite3.Connection, start: int | None, end: int | None, model: str | None
) -> dict[str, dict[str, Any]]:
    where, params = _where(start, end, model)
    rows = conn.execute(
        f"SELECT model, {_AGG_SELECT} FROM request_stats{where} GROUP BY model", params
    ).fetchall()
    return {(r["model"] or ""): dict(r) for r in rows}


def _agg_rollup(conn: sqlite3.Connection, model: str | None) -> dict[str, dict[str, Any]]:
    where, params = ("", []) if model is None else (" WHERE model = ?", [model])
    rows = conn.execute(
        f"SELECT model, {_ROLLUP_SELECT} FROM daily_rollup{where} GROUP BY model", params
    ).fetchall()
    return {r["model"]: dict(r) for r in rows}


def _sum_aggs(aggs: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for a in aggs:
        for k, v in a.items():
            if k == "model" or v is None:
                continue
            if k == "latency_max":
                out[k] = max(out.get(k) or 0, v)
            else:
                out[k] = (out.get(k) or 0) + v
    return out


def _percentiles(
    conn: sqlite3.Connection, start: int | None, end: int | None, model: str
) -> dict[str, Any]:
    where, params = _where(start, end, model)
    rows = conn.execute(
        f"SELECT ttft_ms, completion_tokens_per_second, prompt_tokens_per_second "
        f"FROM request_stats{where}",
        params,
    ).fetchall()
    ttft = [r[0] for r in rows if r[0] is not None]
    dec = [r[1] for r in rows if r[1] is not None]
    pre = [r[2] for r in rows if r[2] is not None]
    return {
        "ttft_p50_ms": percentile(ttft, 50),
        "ttft_p95_ms": percentile(ttft, 95),
        "decode_tps_p50": percentile(dec, 50),
        "decode_tps_p95": percentile(dec, 95),
        "decode_n": len(dec),
        "prefill_tps_p50": percentile(pre, 50),
        "prefill_tps_p95": percentile(pre, 95),
        "prefill_n": len(pre),
    }


def _window_start(conn: sqlite3.Connection, model: str | None) -> int | None:
    where, params = _where(None, None, model)
    row = conn.execute(f"SELECT MIN(completed_at_ms) FROM request_stats{where}", params).fetchone()
    return row[0] if row else None


def _model_aggs(
    conn: sqlite3.Connection, range_: str, model: str | None, now: int
) -> tuple[int | None, int, dict[str, dict[str, Any]]]:
    start, end = resolve_range(range_, now)
    if range_ == "all":
        return start, end, _agg_rollup(conn, model)
    return start, end, _agg_raw(conn, start, end, model)


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #


def summary(conn: sqlite3.Connection, range_: str, model: str | None, now: int) -> dict[str, Any]:
    start, end, aggs = _model_aggs(conn, range_, model, now)
    pct_start = start if range_ != "all" else None
    out: dict[str, Any] = {
        "range": range_,
        "model": model,
        "start_ms": start,
        "end_ms": end,
        **counts_block(_sum_aggs(list(aggs.values()))),
        "percentile_window_start_ms": (_window_start(conn, model) if range_ == "all" else start),
        "per_model": [],
    }
    for name, agg in sorted(aggs.items()):
        block = {
            "model": name or None,
            **counts_block(agg),
            **rates_block(agg),
            **_percentiles(conn, pct_start, end if range_ != "all" else None, name),
        }
        out["per_model"].append(block)
    if model is not None:
        single = (
            out["per_model"][0]
            if out["per_model"]
            else {
                "model": model,
                **counts_block({}),
                **rates_block({}),
                **_percentiles(conn, pct_start, None, model),
            }
        )
        out.update({k: v for k, v in single.items() if k != "model"})
    return out


def pick_bucket(span_ms: int, bucket: str) -> int:
    if bucket != "auto":
        size = int(bucket)
        if size < 1000:
            raise ValueError("bucket too small")
        return size
    for size in BUCKETS_MS:
        if span_ms / size <= 120:
            return size
    return BUCKETS_MS[-1]


def timeseries(
    conn: sqlite3.Connection,
    range_: str,
    model: str | None,
    now: int,
    bucket: str = "auto",
    *,
    window: tuple[int, int] | None = None,
) -> dict[str, Any]:
    start, end = window or resolve_range(range_, now)
    first_raw = _window_start(conn, model)
    rollup_where, rollup_params = ("", []) if model is None else (" WHERE model = ?", [model])
    first_rollup, last_rollup = conn.execute(
        f"SELECT MIN(first_ms), MAX(last_ms) FROM daily_rollup{rollup_where}", rollup_params
    ).fetchone()
    archived = first_rollup is not None and (first_raw is None or first_rollup < first_raw)
    source = "raw"
    if start is None:
        if archived:
            source = "rollup"  # raw rows were pruned: fall back to daily sums
        start = first_rollup if archived else first_raw
        if start is None:
            start = now - 3_600_000
    size = 86_400_000 if source == "rollup" else pick_bucket(max(end - start, 1), bucket)
    if source == "raw" and bucket == "auto" and (end - start) // size > 240:
        size = math.ceil((end - start) / 240)
    t0 = (start // size) * size
    last = end - 1 if window else end
    n = (last - t0) // size + 1
    if n > MAX_TIMESERIES_BUCKETS:
        raise TooManyBuckets(
            f"time series exceeds {MAX_TIMESERIES_BUCKETS} buckets; "
            "use a larger bucket, auto bucketing, or a shorter window"
        )
    xs = [t0 + i * size for i in range(n)]

    per_model: dict[str, dict[int, dict[str, Any]]] = {}
    ttft_vals: dict[tuple[str, int], list[float]] = {}
    decode_vals: dict[tuple[str, int], list[float]] = {}
    if source == "raw":
        where, params = _where(start, last, model)
        for r in conn.execute(
            f"SELECT model, (completed_at_ms - ?) / ? AS b, {_AGG_SELECT}, "
            "COUNT(completion_tokens) AS generated_n, COUNT(prompt_tokens) AS prompt_n, "
            "COUNT(cached_tokens) AS cached_n, COUNT(reasoning_tokens) AS reasoning_n, "
            "COUNT(CASE WHEN prompt_tokens > 0 AND cached_tokens IS NOT NULL THEN 1 END) AS cache_share_n, "
            "COUNT(CASE WHEN completion_tokens > 0 AND decode_ms > 0 THEN 1 END) AS weighted_decode_n, "
            "COUNT(CASE WHEN prefill_tokens > 0 AND prefill_ms > 0 THEN 1 END) AS prefill_n, "
            "COUNT(CASE WHEN draft_tokens > 0 AND draft_tokens_accepted IS NOT NULL THEN 1 END) AS acceptance_n, "
            f"{_REQUEST_SERIES_SELECT} "
            f"FROM request_stats{where} GROUP BY model, b",
            [t0, size, *params],
        ):
            per_model.setdefault(r["model"] or "", {})[int(r["b"])] = dict(r)
        for r in conn.execute(
            f"SELECT model, (completed_at_ms - ?) / ? AS b, ttft_ms, completion_tokens_per_second "
            f"FROM request_stats{where} AND (ttft_ms IS NOT NULL OR completion_tokens_per_second IS NOT NULL)",
            [t0, size, *params],
        ):
            measurement_key = (r["model"] or "", int(r["b"]))
            if r["ttft_ms"] is not None:
                ttft_vals.setdefault(measurement_key, []).append(r["ttft_ms"])
            if r["completion_tokens_per_second"] is not None:
                decode_vals.setdefault(measurement_key, []).append(
                    r["completion_tokens_per_second"]
                )
    else:
        rows = conn.execute(
            f"SELECT day, model, {', '.join(ROLLUP_FIELDS)}, latency_max FROM daily_rollup{rollup_where}",
            rollup_params,
        ).fetchall()
        for r in rows:
            day_ms = _day_ms(r["day"])
            b = int((day_ms - t0) // size)
            if 0 <= b < n:
                per_model.setdefault(r["model"], {})[b] = dict(r)

    totals = {
        k: [0] * n
        for k in (
            "requests",
            "errors",
            "cancelled",
            "streaming",
            "vision",
            "prompt_tokens",
            "generated_tokens",
            "cached_tokens",
            "reasoning_tokens",
        )
    }
    coverage = (
        {k: [0] * n for k in ("generated_n", "prompt_n", "cached_n", "reasoning_n")}
        if source == "raw"
        else {}
    )
    series: dict[str, dict[str, list[float | None]]] = {}
    for name, buckets in per_model.items():
        s: dict[str, list[float | None]] = {
            k: [None] * n
            for k in (
                "requests",
                "decode_tps",
                "prefill_tps",
                "ttft_avg_ms",
                "ttft_p50_ms",
                "ttft_p95_ms",
                "ttft_n",
                "ttft_proxy_n",
                "decode_tps_p10",
                "decode_tps_p50",
                "decode_tps_p90",
                "decode_n",
                "weighted_decode_n",
                "prefill_n",
                "draft_acceptance",
                "acceptance_n",
                "draft_tokens",
                "draft_accepted",
                "draft_requests",
                "cache_hit_rate",
                "cached_token_share",
                "cache_share_n",
                "cache_known",
                "cache_hits",
                "cache_restore_avg_ms",
                "restore_n",
                "latency_avg_ms",
                "latency_n",
                *_REQUEST_SERIES_AVG,
                *(f"{field}_n" for field in _REQUEST_SERIES_AVG),
            )
        }
        for b, a in buckets.items():
            if not 0 <= b < n:
                continue
            c = counts_block(a)
            rt = rates_block(a)
            for key, counts in totals.items():
                counts[b] += c[key]
            for key, counts in coverage.items():
                counts[b] += a[key]
            s["requests"][b] = c["requests"]
            s["decode_tps"][b] = rt["decode_tps_weighted"]
            s["prefill_tps"][b] = rt["prefill_tps_weighted"]
            s["ttft_avg_ms"][b] = rt["ttft_avg_ms"]
            ttft = sorted(ttft_vals.get((name, b), []))
            decode = sorted(decode_vals.get((name, b), []))
            for p in (50, 95):
                s[f"ttft_p{p}_ms"][b] = _sorted_percentile(ttft, p)
            for p in (10, 50, 90):
                s[f"decode_tps_p{p}"][b] = _sorted_percentile(decode, p)
            s["decode_n"][b] = len(decode)
            s["draft_acceptance"][b] = rt["draft_acceptance"]
            s["cache_hit_rate"][b] = rt["cache_hit_rate"]
            s["cached_token_share"][b] = rt["cached_token_share"]
            s["cache_restore_avg_ms"][b] = rt["cache_restore_avg_ms"]
            s["latency_avg_ms"][b] = c["latency_avg_ms"]
            for key in (
                "ttft_n",
                "ttft_proxy_n",
                "prefill_n",
                "acceptance_n",
                "draft_tokens",
                "draft_accepted",
                "draft_requests",
                "cache_known",
                "cache_share_n",
                "cache_hits",
                "restore_n",
                "latency_n",
                "weighted_decode_n",
                *_REQUEST_SERIES_AVG,
                *(f"{field}_n" for field in _REQUEST_SERIES_AVG),
            ):
                s[key][b] = a.get(key)
        series[name or "(unknown)"] = s
    return {
        "range": range_,
        "model": model,
        "source": source,
        "bucket_ms": size,
        "start_ms": t0,
        "window_start_ms": start,
        "window_end_ms": last + 1,
        "retained_from_ms": (first_raw if first_raw is not None else last_rollup + 1)
        if archived
        else None,
        "end_ms": end,
        "t": xs,
        **totals,
        "error_rate": [
            _ratio(errors, requests)
            for errors, requests in zip(totals["errors"], totals["requests"], strict=True)
        ],
        **coverage,
        "per_model": series,
    }


def _day_ms(day: str) -> int:
    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC).timestamp() * 1000)


def diagnostic_requests(
    conn: sqlite3.Connection, start: int, end: int, model: str | None, limit: int
) -> dict[str, Any]:
    """Return metadata from an evenly spaced sample of retained requests."""
    where, params = _where(start, end - 1, model)
    rows = conn.execute(
        f"""
        WITH ordered AS (
            SELECT id, completed_at_ms, model, projection, lora, http_status, error_code,
                   prompt_tokens, completion_tokens, draft_tokens, draft_tokens_accepted,
                   cache_hit, context_length, context_used_pct, cache_restore_bytes,
                   cache_restore_ms, cached_tokens, ttft_ms, ttft_source, total_request_ms,
                   completion_tokens_per_second, prompt_tokens_per_second,
                   queue_ms, mean_inter_token_ms, max_inter_token_ms, proxy_ttfb_ms,
                   cache_common_prefix_tokens, queue_depth_at_submit, client_queue_depth_at_submit,
                   resident_requests_at_admission, requested_logical_concurrency,
                   physical_execution_width, prefill_chunks,
                   ROW_NUMBER() OVER (ORDER BY completed_at_ms, id) AS row_number,
                   COUNT(*) OVER () AS total
            FROM request_stats{where}
        )
        SELECT * FROM ordered
        WHERE total <= ? OR row_number = 1
            OR (row_number - 1) * (? - 1) / (total - 1)
                > (row_number - 2) * (? - 1) / (total - 1)
        ORDER BY completed_at_ms, id
        """,
        [*params, limit, limit, limit],
    ).fetchall()
    items = [dict(row) for row in rows]
    total = items[0]["total"] if items else 0
    for item in items:
        del item["total"], item["row_number"]
        item["lora"] = lora.decode(item["lora"])
    return {"total": total, "items": items}


# -- activity feed ----------------------------------------------------------- #

_REQUEST_LIST_COLS = (
    "id, completed_at_ms, started_at_ms, endpoint, model, is_streaming, is_vision, image_count, projection, "
    "lora, lora_source, http_status, error_code, finish_reason, prompt_tokens, cached_tokens, completion_tokens, "
    "completion_tokens_per_second, total_request_ms, cache_hit, ttft_ms, ttft_source"
)
_FILTERS = {
    "content": " AND EXISTS (SELECT 1 FROM request_content c WHERE c.request_id=request_stats.id AND (c.question IS NOT NULL OR c.answer IS NOT NULL))",
    "partial": " AND EXISTS (SELECT 1 FROM request_content c WHERE c.request_id=request_stats.id AND (c.status='partial' OR c.question_truncated=1 OR c.answer_truncated=1) AND (c.question IS NOT NULL OR c.answer IS NOT NULL))",
    "all": "",
    "errors": " AND (http_status >= 400 OR error_code IS NOT NULL)",
    "vision": " AND is_vision = 1",
    "streaming": " AND is_streaming = 1",
    "projection": " AND projection = 1",
    "lora": " AND COALESCE(lora, '[]') != '[]'",
    "cancelled": " AND finish_reason = 'client_cancelled'",
}
ACTIVITY_CONTRIBUTORS = {
    "requests": "1=1",
    "errors": _COUNTED_ERROR,
    "error_rate": _COUNTED_ERROR,
    "cancelled": "finish_reason = 'client_cancelled'",
    "streaming": "is_streaming = 1",
    "vision": "is_vision = 1",
    "decode_tps": "completion_tokens > 0 AND decode_ms > 0",
    "decode_tps_p50": "completion_tokens_per_second IS NOT NULL",
    "prefill_tps": "prefill_tokens > 0 AND prefill_ms > 0",
    **dict.fromkeys(("ttft_p50_ms", "ttft_p95_ms", "ttft_avg_ms"), "ttft_ms IS NOT NULL"),
    "latency_avg_ms": "total_request_ms IS NOT NULL",
    "draft_acceptance": "draft_tokens > 0 AND draft_tokens_accepted IS NOT NULL",
    **dict.fromkeys(
        ("draft_tokens", "draft_accepted"),
        "draft_tokens IS NOT NULL AND draft_tokens_accepted IS NOT NULL",
    ),
    "cache_hit_rate": "cache_hit IS NOT NULL",
    "cached_token_share": "prompt_tokens > 0 AND cached_tokens IS NOT NULL",
    "cache_hits": "cache_hit = 1",
    "cache_restore_avg_ms": "cache_hit = 1 AND cache_restore_ms IS NOT NULL",
    "generated_tokens": "completion_tokens IS NOT NULL",
    **{
        key: f"{key} IS NOT NULL"
        for key in (*_REQUEST_SERIES_AVG, "prompt_tokens", "cached_tokens", "reasoning_tokens")
    },
}


def parse_cursor(cursor: str) -> tuple[int, str, int]:
    ts, typ, ident = cursor.split(":")
    if typ not in ("request", "event"):
        raise ValueError("bad cursor")
    return int(ts), typ, int(ident)


def _cursor(ts: int, typ: str, ident: int) -> str:
    return f"{ts}:{typ}:{ident}"


def activity(
    conn: sqlite3.Connection,
    *,
    limit: int = 100,
    before: str | None = None,
    after: str | None = None,
    model: str | None = None,
    filter_: str = "all",
    content_cutoff_ms: int | None = None,
    window: tuple[int, int] | None = None,
    contributor: str | None = None,
    series_model: str | None = None,
    request_id: int | None = None,
    ttft_over_ms: float | None = None,
) -> dict[str, Any]:
    """Merged request + event feed ordered by (ts, type, id) descending.

    `before` pages backwards. `after` returns up to `limit` of the *oldest*
    items newer than the cursor (still newest-first), so repeated polling
    never skips anything; `has_more` says whether to poll again right away.
    """
    if filter_ not in _FILTERS:
        raise ValueError("invalid filter")
    limit = max(1, min(limit, 500))
    newer = after is not None
    raw_cursor = after if after is not None else before
    cur = parse_cursor(raw_cursor) if raw_cursor else None
    cmp_ = ">" if newer else "<"
    order = "ASC" if newer else "DESC"

    items: list[tuple[tuple[int, str, int], dict[str, Any]]] = []

    rq_where = " WHERE 1=1" + _FILTERS[filter_]
    rq_params: list[Any] = []
    if filter_ in ("content", "partial") and content_cutoff_ms is not None:
        rq_where += " AND EXISTS (SELECT 1 FROM request_content c WHERE c.request_id=request_stats.id AND c.captured_at_ms >= ?)"
        rq_params.append(content_cutoff_ms)
    if model is not None:
        rq_where += " AND model = ?"
        rq_params.append(model)
    if window:
        rq_where += " AND completed_at_ms >= ? AND completed_at_ms < ?"
        rq_params.extend(window)
    if contributor is not None:
        rq_where += f" AND ({ACTIVITY_CONTRIBUTORS[contributor]})"
    if series_model == "":
        rq_where += " AND model IS NULL"
    elif series_model is not None:
        rq_where += " AND model = ?"
        rq_params.append(series_model)
    if request_id is not None:
        rq_where += " AND id = ?"
        rq_params.append(request_id)
    if ttft_over_ms is not None:
        rq_where += " AND ttft_ms > ?"
        rq_params.append(ttft_over_ms)
    if cur is not None:
        rq_where += f" AND (completed_at_ms, 'request', id) {cmp_} (?, ?, ?)"
        rq_params += list(cur)
    for r in conn.execute(
        f"SELECT {_REQUEST_LIST_COLS} FROM request_stats{rq_where} "
        f"ORDER BY completed_at_ms {order}, id {order} LIMIT ?",
        [*rq_params, limit + 1],
    ):
        d = dict(r)
        d["lora"] = lora.decode(d["lora"])
        key = (d["completed_at_ms"], "request", d["id"])
        items.append((key, {"type": "request", "cursor": _cursor(*key), **d}))

    ev_where = (
        " WHERE 0=1"
        if any(v is not None for v in (contributor, series_model, request_id, ttft_over_ms))
        else " WHERE 1=1"
    )
    ev_params: list[Any] = []
    if model is not None:
        ev_where += " AND (model IS NULL OR model = ?)"
        ev_params.append(model)
    if window:
        ev_where += " AND ts >= ? AND ts < ?"
        ev_params.extend(window)
    if cur is not None:
        ev_where += f" AND (ts, 'event', id) {cmp_} (?, ?, ?)"
        ev_params += list(cur)
    for r in conn.execute(
        f"SELECT id, ts, kind, model, detail FROM events{ev_where} "
        f"ORDER BY ts {order}, id {order} LIMIT ?",
        [*ev_params, limit + 1],
    ):
        d = dict(r)
        key = (d["ts"], "event", d["id"])
        items.append((key, {"type": "event", "cursor": _cursor(*key), **d}))

    items.sort(key=lambda kv: kv[0], reverse=not newer)
    has_more = len(items) > limit
    page = [v for _, v in items[:limit]]
    if newer:
        page.reverse()
    return {"items": page, "has_more": has_more}


def request_detail(conn: sqlite3.Connection, ident: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM request_stats WHERE id = ?", (ident,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    try:
        d["extra_metrics"] = json.loads(d["extra_metrics"]) if d["extra_metrics"] else {}
    except ValueError:
        d["extra_metrics"] = {}
    d["lora"] = lora.decode(d["lora"])
    # Stored 2: the projection port left a natively uncensored model unsteered.
    d["projection_native"] = d["projection"] == 2
    if d["projection_native"]:
        d["projection"] = 0
    for k in ("is_streaming", "is_vision", "projection", "cache_hit"):
        if d.get(k) is not None:
            d[k] = bool(d[k])
    return d


def models(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT model FROM request_stats WHERE model IS NOT NULL "
        "UNION SELECT model FROM daily_rollup WHERE model != '' ORDER BY 1"
    ).fetchall()
    return [r[0] for r in rows]


def device_losses(conn: sqlite3.Connection, since: int) -> list[dict[str, Any]]:
    """GPU context losses since `since`, newest first."""
    rows = conn.execute(
        "SELECT ts, model, detail FROM events WHERE ts >= ? AND kind = 'device_lost' "
        "ORDER BY ts DESC LIMIT 50",
        (since,),
    )
    return [dict(r) for r in rows]


def events(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, ts, kind, model, detail FROM events ORDER BY ts DESC, id DESC LIMIT ?",
        (max(1, min(limit, 500)),),
    ).fetchall()
    return [dict(r) for r in rows]


def speculative(
    conn: sqlite3.Connection, range_: str, model: str | None, now: int
) -> dict[str, Any]:
    _, _, aggs = _model_aggs(conn, range_, model, now)
    out = []
    for name, a in sorted(aggs.items()):
        r = rates_block(a)
        out.append(
            {
                "model": name or None,
                "requests": _i(a.get("requests")),
                "draft_requests": r["draft_requests"],
                "draft_tokens": r["draft_tokens"],
                "draft_accepted": r["draft_accepted"],
                "draft_acceptance": r["draft_acceptance"],
                "decode_tps_weighted": r["decode_tps_weighted"],
            }
        )
    return {"range": range_, "model": model, "per_model": out}


def _compare(
    conn: sqlite3.Connection, where: str, params: list[Any], key: str
) -> dict[tuple[str, Any], dict[str, Any]]:
    """Counts, rates and medians per (model, value of the SQL expression `key`)."""
    groups = {
        (r["model"] or "", r["variant"]): dict(r)
        for r in conn.execute(
            f"SELECT model, {key} AS variant, {_AGG_SELECT} "
            f"FROM request_stats{where} GROUP BY model, variant",
            params,
        )
    }
    samples: dict[tuple[str, Any], tuple[list[float], list[float]]] = {}
    for r in conn.execute(
        f"SELECT model, {key}, ttft_ms, completion_tokens_per_second FROM request_stats{where}",
        params,
    ):
        ttft, dec = samples.setdefault((r[0] or "", r[1]), ([], []))
        if r[2] is not None:
            ttft.append(r[2])
        if r[3] is not None:
            dec.append(r[3])
    out = {}
    for ident, agg in groups.items():
        ttft, dec = samples.get(ident, ([], []))
        counts = counts_block(agg)
        out[ident] = {
            **counts,
            **rates_block(agg),
            "generated_avg": _ratio(counts["generated_tokens"], counts["requests"]),
            "ttft_p50_ms": percentile(ttft, 50),
            "decode_tps_p50": percentile(dec, 50),
        }
    return out


def projection(
    conn: sqlite3.Connection, range_: str, model: str | None, now: int
) -> dict[str, Any]:
    """Plain versus projected traffic, per model, from retained raw rows.

    Projected means the forwarded body set `"projection": true`; requests
    that left it unset or set it false count as plain. Requests that ran with
    a text adapter are left out of both (see `lora_variants`), so they never
    blur the pair. The daily rollup has no projection dimension, so `all`
    covers retained rows only.
    """
    start, end = resolve_range(range_, now)
    where, params = _where(start, end, model)
    unadapted = f"{where}{' AND' if where else ' WHERE'} COALESCE(lora, '[]') = '[]'"
    blocks = _compare(conn, unadapted, params, "COALESCE(projection, 0) = 1")
    return {
        "range": range_,
        "model": model,
        "window_start_ms": _window_start(conn, model) if range_ == "all" else start,
        "per_model": [
            {
                "model": name or None,
                "plain": blocks.get((name, 0)),
                "projected": blocks.get((name, 1)),
            }
            for name in sorted({name for name, _ in blocks})
        ],
    }


MAX_LORA_VARIANTS = 6


def lora_variants(
    conn: sqlite3.Connection, range_: str, model: str | None, now: int
) -> dict[str, Any]:
    """Traffic per adapter selection, for models that ran with any.

    Each variant is one (selection, projected) pair. Those without an adapter
    come first, plain then projected, followed by the most used selections.
    Rows with no recorded selection count as running without one.
    """
    start, end = resolve_range(range_, now)
    where, params = _where(start, end, model)
    blocks = _compare(conn, where, params, "COALESCE(lora, '[]') || (COALESCE(projection, 0) = 1)")
    per_model = []
    for name in sorted({name for name, key in blocks if key[:-1] != "[]"}):
        variants = [
            {"lora": lora.decode(key[:-1]) or [], "projected": key[-1] == "1", **block}
            for (owner, key), block in blocks.items()
            if owner == name
        ]
        base = sorted((v for v in variants if not v["lora"]), key=lambda v: v["projected"])
        adapted = sorted((v for v in variants if v["lora"]), key=lambda v: -v["requests"])
        per_model.append(
            {
                "model": name or None,
                "variants": base + adapted[:MAX_LORA_VARIANTS],
                "omitted": max(0, len(adapted) - MAX_LORA_VARIANTS),
            }
        )
    return {
        "range": range_,
        "model": model,
        "window_start_ms": _window_start(conn, model) if range_ == "all" else start,
        "per_model": per_model,
    }


# Prompt-size bands for like-for-like hit/miss TTFT comparison: medians are
# only ever compared within one band, so short prompts never average against
# long ones. Bands with no qualifying request are omitted, not zero-filled.
TTFT_BAND_EDGES: tuple[tuple[int, int | None, str], ...] = (
    (0, 1_000, "<1k"),
    (1_000, 4_000, "1k-4k"),
    (4_000, 16_000, "4k-16k"),
    (16_000, 64_000, "16k-64k"),
    (64_000, None, "64k+"),
)


def _ttft_bands(
    conn: sqlite3.Connection, where: str, params: list[Any]
) -> dict[str, list[dict[str, Any]]]:
    """Per-model median TTFT for cache hits vs misses, banded by prompt size.

    Only rows with a cache verdict, a TTFT and a prompt size count; each
    median reports its own n so single-request medians stay visible.
    """
    vals: dict[tuple[str, int], dict[int, list[float]]] = {}
    for r in conn.execute(
        f"SELECT model, prompt_tokens, cache_hit, ttft_ms FROM request_stats{where}"
        + (" AND" if where else " WHERE")
        + " cache_hit IS NOT NULL AND ttft_ms IS NOT NULL AND prompt_tokens IS NOT NULL",
        params,
    ):
        for i, (lo, hi, _label) in enumerate(TTFT_BAND_EDGES):
            if r["prompt_tokens"] >= lo and (hi is None or r["prompt_tokens"] < hi):
                by_verdict = vals.setdefault((r["model"] or "", i), {0: [], 1: []})
                by_verdict[r["cache_hit"]].append(r["ttft_ms"])
                break
    bands: dict[str, list[dict[str, Any]]] = {}
    for (name, i), by_verdict in sorted(vals.items()):
        hits, misses = by_verdict[1], by_verdict[0]
        bands.setdefault(name, []).append(
            {
                "label": TTFT_BAND_EDGES[i][2],
                "hit_ms": percentile(hits, 50),
                "hit_n": len(hits),
                "miss_ms": percentile(misses, 50),
                "miss_n": len(misses),
            }
        )
    return bands


def cache(conn: sqlite3.Connection, range_: str, model: str | None, now: int) -> dict[str, Any]:
    start, end, aggs = _model_aggs(conn, range_, model, now)
    where, params = _where(start, end, model)
    reasons: dict[str, dict[str, int]] = {}
    for r in conn.execute(
        f"SELECT model, cache_miss_reason, COUNT(*) FROM request_stats{where}"
        + (" AND" if where else " WHERE")
        + " cache_hit = 0 GROUP BY model, cache_miss_reason",
        params,
    ):
        reasons.setdefault(r[0] or "", {})[r[1] or "unknown"] = r[2]
    bands = _ttft_bands(conn, where, params)
    out = []
    for name, a in sorted(aggs.items()):
        r = rates_block(a)
        out.append(
            {
                "model": name or None,
                "requests": _i(a.get("requests")),
                "hits": r["cache_hits"],
                "misses": r["cache_misses"],
                "known_n": r["cache_known_n"],
                "hit_rate": r["cache_hit_rate"],
                "cached_tokens": _i(a.get("cached_tokens")),
                "cached_token_share": r["cached_token_share"],
                "restore_avg_ms": r["cache_restore_avg_ms"],
                "prefill_tps_weighted": r["prefill_tps_weighted"],
                "saved_prefill_s_estimate": r["saved_prefill_s_estimate"],
                "miss_reasons": reasons.get(name, {}),
                "ttft_bands": bands.get(name, []),
            }
        )
    return {
        "range": range_,
        "model": model,
        "miss_reasons_window_start_ms": _window_start(conn, model) if range_ == "all" else start,
        "per_model": out,
    }


def unattributed_window(
    conn: sqlite3.Connection,
    start_ms: int,
    end_ms: int,
    *,
    prompt_excludes_cached: bool = False,
) -> dict[str, int]:
    prompt = (
        "COALESCE(prefill_tokens, MAX(0, prompt_tokens - cached_tokens))"
        if prompt_excludes_cached
        else "prompt_tokens"
    )
    row = conn.execute(
        f"SELECT SUM({prompt}), SUM(completion_tokens), "
        "SUM(CASE WHEN finish_reason = 'client_cancelled' THEN 1 ELSE 0 END), COUNT(*) "
        "FROM request_stats WHERE completed_at_ms >= ? AND completed_at_ms <= ?",
        (start_ms, end_ms),
    ).fetchone()
    return {
        "prompt_tokens": _i(row[0]),
        "completion_tokens": _i(row[1]),
        "cancelled": _i(row[2]),
        "rows": _i(row[3]),
    }
