"""Engine-wide reranker counters, independent of proxied LLM requests."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from typing import Any

STATUSES = ("ok", "error", "cancelled", "invalid", "device_lost")
COUNTERS = (*STATUSES, "documents", "input_tokens", "seconds_sum", "seconds_count")
_BUCKET = re.compile(r'^gufo_rerank_request_seconds_bucket\{le="([^"]+)"\}$')


def read(samples: dict[str, float]) -> dict[str, Any] | None:
    values = {
        status: samples.get(f'gufo_rerank_requests_total{{status="{status}"}}')
        for status in STATUSES
    }
    values.update(
        {
            key: samples.get(f"gufo_rerank_{metric}")
            for key, metric in (
                ("documents", "documents_total"),
                ("input_tokens", "input_tokens_total"),
                ("seconds_sum", "request_seconds_sum"),
                ("seconds_count", "request_seconds_count"),
            )
        }
    )
    values["in_flight"] = samples.get("gufo_rerank_requests_in_flight")
    if any(v is None or not math.isfinite(v) or v < 0 for v in values.values()):
        return None
    buckets = {}
    for key, value in samples.items():
        match = _BUCKET.match(key)
        if match and math.isfinite(value) and value >= 0:
            buckets[match[1]] = value
    return {**values, "buckets": buckets}


def difference(current: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any] | None:
    if any(current[k] < previous[k] for k in COUNTERS):
        return None
    if current["buckets"].keys() != previous["buckets"].keys():
        return None
    if any(v < previous["buckets"][k] for k, v in current["buckets"].items()):
        return None
    return {
        **{k: current[k] - previous[k] for k in COUNTERS},
        "buckets": {k: v - previous["buckets"][k] for k, v in current["buckets"].items()},
    }


def describe(values: dict[str, Any]) -> dict[str, Any]:
    requests = sum(values.get(k, 0) for k in STATUSES)
    count = values.get("seconds_count", 0)
    return {
        **values,
        "requests": requests,
        "failed": values.get("error", 0) + values.get("device_lost", 0),
        "mean_ms": 1000 * values["seconds_sum"] / count if count else None,
    }


def summary(conn: sqlite3.Connection, start: int, end: int) -> dict[str, Any]:
    # Keep complete observed intervals. Never distribute a counter change
    # proportionally across a requested boundary or invent pre-baseline history.
    rows = conn.execute(
        "SELECT model, start_ms, end_ms, payload FROM rerank_intervals "
        "WHERE start_ms >= ? AND end_ms <= ? ORDER BY end_ms",
        (start, end),
    )
    models: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = models.setdefault(
            row["model"],
            {
                **dict.fromkeys(COUNTERS, 0),
                "buckets": {},
                "model": row["model"],
                "observed_start_ms": row["start_ms"],
                "observed_end_ms": row["end_ms"],
                "intervals": 0,
            },
        )
        payload = json.loads(row["payload"])
        item["observed_end_ms"] = row["end_ms"]
        item["intervals"] += 1
        for key in COUNTERS:
            item[key] += payload[key]
        for bound, count in payload["buckets"].items():
            item["buckets"][bound] = item["buckets"].get(bound, 0) + count
    return {
        "start_ms": start,
        "end_ms": end,
        "per_model": [describe(v) for v in models.values()],
        "scope": "complete_observed_intervals",
    }
