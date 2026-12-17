/* Time-series explorer and request diagnostics for the History view. */
"use strict";

const gufoChartModel = {
  tailSamples: { ttft_p95_ms: 20, decodeBand: 10 },
  families: {
    decode_tps_p50: "Decode throughput", decode_tps: "Decode throughput", prefill_tps: "Prefill throughput",
    ttft_p50_ms: "Time to first token", ttft_p95_ms: "Time to first token", ttft_avg_ms: "Time to first token",
    latency_avg_ms: "Request duration", queue_ms: "Queue latency", proxy_ttfb_ms: "Proxy first byte",
    mean_inter_token_ms: "Inter-token latency", max_inter_token_ms: "Inter-token latency",
    cache_restore_avg_ms: "Cache restore latency", context_length: "Context capacity",
    cache_common_prefix_tokens: "Cache prefix", context_used_pct: "Context utilization",
    draft_tokens: "Draft tokens", draft_accepted: "Draft tokens", draft_acceptance: "Draft acceptance",
    cache_hit_rate: "Cache rates", cached_token_share: "Cache rates", error_rate: "Error rate",
    errors: "Errors", cancelled: "Client cancellations", cache_hits: "Cache hits",
    streaming: "Streaming requests", vision: "Vision requests", reasoning_tokens: "Reasoning tokens",
  },
  family(key, unit, label) {
    return this.families[key] || { bytes: "Cache transfer size", tokens: "Prompt tokens", count: "Scheduler and execution" }[unit] || label;
  },
  quantile(sorted, p) {
    if (!sorted.length) return null;
    const i = (sorted.length - 1) * p;
    return sorted[Math.floor(i)] + (sorted[Math.ceil(i)] - sorted[Math.floor(i)]) * (i % 1);
  },
  hasSamples(n, min) { return Number.isFinite(n) && n >= min; },
  measurement(key, value, samples) {
    const min = this.tailSamples[key];
    return Number.isFinite(value) && (!min || this.hasSamples(samples, min)) ? value : null;
  },
  typicalTtftCeiling(reference, values) {
    const typical = this.quantile(reference.filter((v) => Number.isFinite(v) && v >= 0).sort((a, b) => a - b), .9);
    if (!(typical > 0) || !values.some((v) => v > 4 * typical)) return null;
    const target = 2 * typical;
    const magnitude = 10 ** Math.floor(Math.log10(target));
    return Math.ceil(target / magnitude) * magnitude;
  },
  plotValue(value, ceiling) {
    return Number.isFinite(value) && (ceiling === null || value <= ceiling) ? value : null;
  },
  domain(values, minimumSpan = 1) {
    let low = Infinity, high = -Infinity;
    for (const v of values) {
      if (!Number.isFinite(v)) continue;
      low = Math.min(low, v);
      high = Math.max(high, v);
    }
    if (!Number.isFinite(low)) return {};
    const padding = low === high ? Math.max(high * .06, minimumSpan) : (high - low) * .06;
    return { min: Math.max(0, low - padding), max: high + padding };
  },
  selectPoints(rows, getX, getY, bounds = null) {
    return rows.filter((r) => {
      const x = getX(r), y = getY(r);
      return Number.isFinite(x) && Number.isFinite(y) && x >= 0 && y >= 0
        && (!bounds || (x >= bounds.left && x <= bounds.right && y >= bounds.bottom && y <= bounds.top));
    });
  },
};

window.createObservability = function ({
  api, store, esc, isNum, fInt, fCompact, fPct, fTps, fMs, fBytes, fAxisTime, fDateTime,
  cv, colors, onWindow, onRequest,
}) {
  const $ = (id) => document.getElementById(id);
  const format = {
    requests: fInt, tokens: fInt, "tok/s": (v) => fTps(v) + " tok/s",
    ms: fMs, "%": fPct, bytes: fBytes, count: fTps,
  };
  const metric = (label, unit, count, request, extra = {}) => ({ label, unit, count, request, ...extra });
  const average = (label, unit, key, request = key) => metric(label, unit, key + "_n", request);
  const acceptance = (r) => r.draft_tokens > 0 && isNum(r.draft_tokens_accepted)
    ? r.draft_tokens_accepted / r.draft_tokens : null;
  const metrics = {
    decode_tps_p50: metric("Decode p50", "tok/s", "decode_n", "completion_tokens_per_second", { band: ["decode_tps_p10", "decode_tps_p90"] }),
    decode_tps: metric("Weighted decode", "tok/s", "weighted_decode_n", "completion_tokens_per_second"),
    prefill_tps: metric("Weighted prefill", "tok/s", "prefill_n", "prompt_tokens_per_second"),
    ttft_p50_ms: metric("TTFT p50", "ms", "ttft_n", "ttft_ms"),
    ttft_p95_ms: metric("TTFT p95", "ms", "ttft_n", "ttft_ms"),
    ttft_avg_ms: metric("Mean TTFT", "ms", "ttft_n", "ttft_ms"),
    latency_avg_ms: metric("Mean request duration", "ms", "latency_n", "total_request_ms"),
    queue_ms: average("Mean queue time", "ms", "queue_ms"),
    mean_inter_token_ms: average("Mean inter-token latency", "ms", "mean_inter_token_ms"),
    max_inter_token_ms: average("Mean request max inter-token latency", "ms", "max_inter_token_ms"),
    proxy_ttfb_ms: average("Mean proxy TTFB", "ms", "proxy_ttfb_ms"),
    draft_acceptance: metric("Draft acceptance", "%", "acceptance_n", acceptance),
    draft_tokens: metric("Draft tokens", "tokens", "draft_requests", "draft_tokens"),
    draft_accepted: metric("Accepted draft tokens", "tokens", "draft_requests", "draft_tokens_accepted"),
    cache_hit_rate: metric("Cache hit rate", "%", "cache_known", (r) => r.cache_hit),
    cached_token_share: metric("Cached prompt share", "%", "cache_share_n", (r) =>
      r.prompt_tokens > 0 && isNum(r.cached_tokens) ? r.cached_tokens / r.prompt_tokens : null),
    cache_hits: metric("Cache hits", "requests", "cache_known"),
    cache_restore_avg_ms: metric("Mean cache restore time", "ms", "restore_n", "cache_restore_ms"),
    cache_restore_bytes: average("Mean cache restore bytes", "bytes", "cache_restore_bytes"),
    cache_common_prefix_tokens: average("Mean cache prefix", "tokens", "cache_common_prefix_tokens"),
    context_used_pct: metric("Mean context used", "%", "context_used_pct_n", (r) => isNum(r.context_used_pct) ? r.context_used_pct / 100 : null),
    context_length: average("Mean context capacity", "tokens", "context_length"),
    queue_depth_at_submit: average("Mean queue depth", "count", "queue_depth_at_submit"),
    client_queue_depth_at_submit: average("Mean client queue depth", "count", "client_queue_depth_at_submit"),
    resident_requests_at_admission: average("Mean resident requests", "count", "resident_requests_at_admission"),
    requested_logical_concurrency: average("Mean logical concurrency", "count", "requested_logical_concurrency"),
    physical_execution_width: average("Mean physical execution width", "count", "physical_execution_width"),
    prefill_chunks: average("Mean prefill chunks", "count", "prefill_chunks"),
    prompt_tokens: metric("Prompt tokens", "tokens", "prompt_n", "prompt_tokens", { total: true }),
    cached_tokens: metric("Cached tokens", "tokens", "cached_n", "cached_tokens", { total: true }),
    reasoning_tokens: metric("Reasoning tokens", "tokens", "reasoning_n", null, { total: true }),
    streaming: metric("Streaming requests", "requests", null, null, { total: true, bar: true }),
    vision: metric("Vision requests", "requests", null, null, { total: true, bar: true }),
    errors: metric("Errors", "requests", null, null, { total: true, bar: true, error: true }),
    cancelled: metric("Client cancellations", "requests", null, null, { total: true, bar: true }),
    error_rate: metric("Error rate", "%", null, null, { total: true, error: true }),
  };
  const presets = {
    performance: ["decode_tps_p50", "prefill_tps", "ttft_p50_ms", "ttft_p95_ms", "latency_avg_ms"],
    speculation: ["draft_acceptance", "draft_tokens", "draft_accepted", "decode_tps_p50"],
    cache: ["cache_hit_rate", "cached_token_share", "cache_hits", "cache_restore_avg_ms", "cache_restore_bytes", "cache_common_prefix_tokens"],
    memory: ["context_used_pct", "context_length", "cache_restore_bytes", "resident_requests_at_admission"],
    errors: ["errors", "cancelled", "error_rate"],
  };
  const traffic = {
    requests: metric("Requests", "requests", null, null, { total: true, bar: true }),
    generated_tokens: metric("Generated tokens", "tokens", "generated_n", "completion_tokens", { total: true, area: true }),
  };
  const SIMPLE_PANELS = [
    ["decode", "Decode throughput", ["decode_tps_p50"]],
    ["ttft", "Time to first token", ["ttft_p50_ms", "ttft_p95_ms"]],
  ];
  const SCATTER_METRICS = {
    decode: ["Context used (tokens)", "Decode throughput (tok/s)", contextTokens, (r) => r.completion_tokens_per_second, format["tok/s"]],
    draft: ["Context used (tokens)", "Draft acceptance (%)", contextTokens, acceptance, fPct],
    ttft: ["Prompt length (tokens)", "TTFT (ms)", (r) => r.prompt_tokens, (r) => r.ttft_ms, fMs],
    cache: ["Cache state", "TTFT (ms)", (r) => r.cache_hit, (r) => r.ttft_ms, fMs],
  };
  const SHAPES = ["circle", "triangle", "rect", "rectRot", "crossRot", "star"];
  const DASHES = [[], [5, 3], [2, 3], [7, 2, 2, 2]];
  const advanced = () => config.mode === "advanced";
  let saved;
  try { saved = JSON.parse(store.get("chartConfig", "{}")); } catch { saved = null; }
  const savedMetrics = (list) => Array.isArray(list)
    ? [...new Set(list.filter((key) => Object.hasOwn(metrics, key)))] : null;
  const preset = saved?.preset === "custom" || Object.hasOwn(presets, saved?.preset) ? saved.preset : "performance";
  const customMetrics = savedMetrics(saved?.customMetrics) || (preset === "custom" ? savedMetrics(saved?.metrics) : null);
  const config = {
    mode: saved?.mode === "advanced" ? "advanced" : "simple",
    preset,
    customMetrics,
    metrics: (preset === "custom" ? customMetrics : presets[preset]) || presets.performance,
    points: saved?.points === true,
    compact: saved?.compact === true,
    trend: saved?.trend === true,
    scatter: Object.hasOwn(SCATTER_METRICS, saved?.scatter) ? saved.scatter : "decode",
    group: ["none", "model", "projection", "lora", "cache", "draft", "context"].includes(saved?.group) ? saved.group : "model",
  };
  const panels = new Map();
  let ts = null, window = null, drilldown = null, hover = null, brush = null;
  let focused = null, focusInterval = null, selectionPending = false;
  let scatterGroup = "", scatterBounds = null;
  let pointData = null, pointRequest = null, pointFailure = false, scatter = null;
  let outliers = new Map();
  let plottedPoints = [];
  const diagnostics = $("request-diagnostics");
  const timezone = new Intl.DateTimeFormat(undefined, { timeZoneName: "short" });
  const zone = (time) => timezone.formatToParts(time).find((part) => part.type === "timeZoneName")?.value || "";
  const fullTime = (time) => fDateTime(time) + " " + zone(time);

  function contextTokens(r) {
    return isNum(r.prompt_tokens) && isNum(r.completion_tokens) ? r.prompt_tokens + r.completion_tokens : null;
  }
  function requestMetric(field, r) { return typeof field === "function" ? field(r) : r[field]; }
  function sortedValues(rows, get) { return rows.map(get).filter(isNum).sort((a, b) => a - b); }
  const quantile = gufoChartModel.quantile;
  const { tailSamples, hasSamples } = gufoChartModel;
  function groupRows(rows, key) {
    const groups = new Map();
    for (const row of rows) {
      const name = key(row);
      if (!groups.has(name)) groups.set(name, []);
      groups.get(name).push(row);
    }
    return groups;
  }
  function findOutliers(rows) {
    const flags = new Map();
    for (const modelRows of groupRows(rows, (r) => r.model).values()) {
      // Tukey outer fences within each known model. Zero IQR gives no useful fence.
      if (!modelRows[0].model) continue;
      for (const [field, label, direction] of [
        ["ttft_ms", "High TTFT", 1], ["completion_tokens_per_second", "Low decode throughput", -1],
      ]) {
        // Keep Gufo TTFT and proxy-measured TTFT in separate cohorts.
        const cohorts = field === "ttft_ms" ? groupRows(modelRows, (r) => r.ttft_source).values() : [modelRows];
        for (const rows of cohorts) {
          const values = sortedValues(rows, (r) => r[field]);
          if (values.length < 20) continue;
          const low = quantile(values, .25), high = quantile(values, .75);
          const iqr = high - low;
          if (!iqr) continue;
          for (const r of rows) {
            if (!isNum(r[field]) || (direction > 0 ? r[field] <= high + 3 * iqr : r[field] >= low - 3 * iqr)) continue;
            flags.set(r.id, [...(flags.get(r.id) || []), label]);
          }
        }
      }
    }
    return flags;
  }

  function pointValue(series, i) {
    if (outsideRetention(i)) return null;
    const v = gufoChartModel.measurement(series.key, series.values?.[i], series.samples?.[i]);
    if (series.key === "context_used_pct" && isNum(v)) return v / 100;
    if (series.def.count && series.samples?.[i] === 0 && series.def.total && ts.requests[i]) return null;
    return v ?? null;
  }
  function sparseTail(series, i) {
    const n = series.samples?.[i];
    return series.key === "ttft_p95_ms" && n > 0 && !hasSamples(n, tailSamples.ttft_p95_ms);
  }
  function outsideRetention(i) {
    return ts.source === "raw" && isNum(ts.retained_from_ms) && ts.buckets[i]?.end <= ts.retained_from_ms;
  }
  function chartSeries(keys) {
    const models = Object.keys(ts.per_model).sort();
    const many = models.length > 1 || (models.length === 1 && !ts.model);
    return keys.flatMap((key, metricIndex) => {
      const def = metrics[key] || traffic[key];
      const entries = def.total ? [[null, ts]] : (models.length ? models.map((m) => [m, ts.per_model[m]]) : [[null, {}]]);
      return entries.map(([model, data], i) => {
        return {
          key, def, model, data, values: data[key], samples: data[def.count],
          label: def.label + (many && model ? " · " + model : ""),
          color: def.error ? cv("--bad") : key === "generated_tokens" ? colors[1] : colors[(i + metricIndex) % colors.length],
          dash: DASHES[(metricIndex + Math.floor(i / colors.length)) % DASHES.length],
          shape: SHAPES[(i + metricIndex) % SHAPES.length],
        };
      });
    });
  }
  function intervalStatus(series, i) {
    if (outsideRetention(i)) return "Outside retained history";
    const v = pointValue(series, i);
    const requests = series.data.requests?.[i] || 0;
    if (!requests) return series.def.total && v === 0 ? "0 · idle" : "Idle";
    const n = series.samples?.[i];
    const insufficient = (min) => `Insufficient samples (${fInt(n)}/${min})`;
    if (sparseTail(series, i)) return insufficient(tailSamples.ttft_p95_ms);
    if (!isNum(v)) return "Missing metric";
    const count = isNum(n) ? " · n=" + fInt(n) + "/" + fInt(requests) : "";
    const band = series.def.band?.map((key) => series.data[key]?.[i]);
    const spread = band?.every(isNum) && hasSamples(n, tailSamples.decodeBand)
      ? " · p10–p90 " + band.map(fTps).join("–")
      : series.def.band && n > 0 ? " · p10–p90 needs " + tailSamples.decodeBand + " samples" : "";
    let coverage = "";
    if (series.key.startsWith("ttft_") && series.data.ttft_proxy_n?.[i]) coverage = " · " + fInt(series.data.ttft_proxy_n[i]) + " proxy";
    if (series.def.total && series.def.count && !series.samples) coverage = " · coverage unavailable";
    return format[series.def.unit](v) + count + spread + coverage;
  }
  function bucketAt(time) {
    return Math.max(0, Math.min(ts.buckets.length - 1, Math.floor((time - ts.start_ms) / ts.bucket_ms)));
  }

  function axis(title, tick, x = false) {
    return {
      type: "linear", beginAtZero: !x, bounds: "ticks", offset: false,
      grid: { color: cv("--chart-grid"), drawTicks: false },
      border: { color: cv("--border") },
      title: { display: !!title, text: title, color: cv("--muted") },
      ticks: { color: cv("--muted"), maxRotation: 0, maxTicksLimit: x ? 6 : 5, padding: 5, callback: tick },
    };
  }
  const axisNumber = (v) => Math.abs(v) < 10_000 && !Number.isInteger(v)
    ? v.toLocaleString(undefined, { maximumSignificantDigits: 6 }) : fCompact(v);
  const axisPercent = (v) => axisNumber(v * 100) + "%";
  function timeLabel(value) {
    const span = ts.end - ts.start;
    if (span < 4000) return new Date(value).toLocaleTimeString(undefined, {
      hour: "2-digit", minute: "2-digit", second: "2-digit", fractionalSecondDigits: 1, hourCycle: "h23",
    });
    return span < 300000 ? new Date(value).toLocaleTimeString() : fAxisTime(value, span);
  }
  function panelData(panel) {
    const ds = [];
    const requestSeries = new Set();
    for (const s of panel.series) {
      const points = (value) => ts.buckets.map((b, i) => ({ x: b.x, y: value(i), bucket: i }));
      const spread = (i) => hasSamples(s.samples?.[i], tailSamples.decodeBand);
      const shade = (color, amount) => `color-mix(in srgb, ${color} ${amount}%, transparent)`;
      if (s.def.band) {
        s.def.band.forEach((key, i) => ds.push({
          type: "line", data: points((j) => spread(j) ? s.data[key]?.[j] ?? null : null),
          borderColor: shade(s.color, 48), borderWidth: 1, pointRadius: 0,
          backgroundColor: shade(s.color, 15), fill: i ? "-1" : false, order: 2,
        }));
      }
      const value = (i) => s.def.total && !ts.requests[i] && s.key !== "generated_tokens" ? null : pointValue(s, i);
      const common = { data: points(value), label: s.label, borderColor: s.color, order: 1, series: s };
      ds.push(s.def.bar ? {
        ...common, type: "bar", backgroundColor: shade(s.color, 55), borderWidth: 1,
        barThickness: "flex", maxBarThickness: 48, minBarLength: 2,
      } : {
        ...common, type: "line", borderWidth: 1.6, borderDash: s.dash,
        pointStyle: (ctx) => s.def.count && s.samples?.[ctx.dataIndex] === 1 ? "rectRot" : s.shape,
        pointBackgroundColor: s.color, pointHitRadius: 5,
        pointRadius: (ctx) => {
          const i = ctx.dataIndex;
          if (s.def.area && ts.requests[i] && value(i) === 0) return 3;
          return isNum(value(i - 1)) || isNum(value(i + 1)) ? (s.def.area ? 0 : 2) : 3;
        },
        backgroundColor: shade(s.color, 13), fill: s.def.area ? "origin" : false,
      });
      if (s.key === "requests" && ts.errors.some(Boolean)) {
        ds.push({
          type: "scatter", order: 0, label: "Errors in interval", pointStyle: "triangle",
          pointRadius: 4, pointHitRadius: 6, pointBackgroundColor: cv("--bad"), pointBorderWidth: 0,
          data: points((i) => ts.errors[i] ? ts.requests[i] : null), errors: true,
        });
      }
      if ((focused !== panel.el.dataset.panel && (!advanced() || !config.points)) || !pointData
        || !s.def.request || s.def.total || s.key === "draft_tokens" || s.key === "draft_accepted") continue;
      const field = s.def.request;
      if (typeof field === "string" && requestSeries.has(field + "|" + s.model)) continue;
      if (typeof field === "string") requestSeries.add(field + "|" + s.model);
      const items = pointData.items.filter((r) => r.completed_at_ms >= ts.start && r.completed_at_ms < ts.end
        && (s.model === null || (r.model || "(unknown)") === s.model) && isNum(requestMetric(field, r)));
      ds.push({
        type: "scatter", order: 0, pointRadius: (ctx) => ctx.raw && requestOutlier(ctx.raw.request, s.key) ? 4 : 2.1, pointHitRadius: 4,
        pointStyle: (ctx) => ctx.raw && requestOutlier(ctx.raw.request, s.key) ? "crossRot" : s.shape,
        pointBackgroundColor: shade(s.color, 72), pointBorderColor: s.color, pointBorderWidth: .5,
        label: s.label + " · request",
        series: s, data: items.map((r) => ({ x: r.completed_at_ms, y: requestMetric(field, r), id: r.id, request: r })),
      });
    }
    return ds;
  }

  function scaleTimeData(panel, data) {
    panel.ceiling = null;
    panel.suggestedCeiling = null;
    if (!panel.series.some((s) => s.key.startsWith("ttft_"))) return data;
    const medians = panel.series.flatMap((s) => s.data.ttft_p50_ms || []);
    const values = data.flatMap((ds) => ds.data.map((p) => p.y));
    const ceiling = gufoChartModel.typicalTtftCeiling(medians, values);
    panel.suggestedCeiling = ceiling;
    if (!ceiling || panel.fullScale) return data;
    panel.ceiling = ceiling;
    const markers = [];
    for (const ds of data) {
      const above = ds.data.filter((p) => p.y > ceiling);
      if (!above.length) continue;
      ds.data = ds.data.map((p) => ({ ...p, y: gufoChartModel.plotValue(p.y, ceiling) }));
      markers.push({
        type: "scatter", order: -1, series: ds.series, label: ds.label,
        pointStyle: "triangle", pointRadius: 4, pointHitRadius: 7, pointBorderWidth: 1.2,
        pointBorderColor: ds.borderColor || cv("--muted"), pointBackgroundColor: cv("--panel"),
        clip: 7, data: above.map((p) => ({ ...p, y: ceiling, actualY: p.y })),
      });
    }
    return [...data, ...markers];
  }

  const timeDecorations = {
    id: "gufoTimeDecorations",
    beforeDatasetsDraw(chart) {
      const { ctx, chartArea: a, scales: { x } } = chart;
      if (!a || ts?.source !== "raw" || !isNum(ts.retained_from_ms) || ts.retained_from_ms <= ts.start) return;
      ctx.fillStyle = cv("--chart-grid");
      const right = Math.min(a.right, x.getPixelForValue(ts.retained_from_ms));
      ctx.fillRect(a.left, a.top, right - a.left, a.height);
    },
    afterDatasetsDraw(chart, _args, options) {
      const { ctx, chartArea: a, scales: { x, y } } = chart;
      if (!a || !ts) return;
      const panel = panels.get(options.panel);
      ctx.save();
      ctx.beginPath();
      ctx.rect(a.left, a.top, a.width, a.height);
      ctx.clip();
      // A short dashed baseline mark means traffic existed but this panel has no measurement.
      ctx.strokeStyle = cv("--muted");
      ctx.setLineDash([2, 2]);
      ctx.beginPath();
      ts.buckets.forEach((b, i) => {
        if (!ts.requests[i] || panel?.series.some((s) => isNum(pointValue(s, i)) || sparseTail(s, i))) return;
        const px = x.getPixelForValue(b.x);
        ctx.moveTo(px - 3, a.bottom - 3);
        ctx.lineTo(px + 3, a.bottom - 3);
      });
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.beginPath();
      ts.buckets.forEach((b, i) => {
        if (!panel?.series.some((s) => sparseTail(s, i)) || panel.series.some((s) => isNum(pointValue(s, i)))) return;
        const px = x.getPixelForValue(b.x), py = a.bottom - 5;
        ctx.moveTo(px, py - 3);
        ctx.lineTo(px + 3, py); ctx.lineTo(px, py + 3); ctx.lineTo(px - 3, py);
        ctx.closePath();
      });
      ctx.stroke();
      for (const s of panel?.series || []) {
        if (!s.def.band) continue;
        const spread = (i) => hasSamples(s.samples?.[i], tailSamples.decodeBand);
        const [lo, hi] = s.def.band.map((field) => s.data[field]);
        ctx.strokeStyle = s.color;
        ctx.globalAlpha = .55;
        ctx.setLineDash([]);
        ctx.beginPath();
        ts.buckets.forEach((b, i) => {
          if (!spread(i) || spread(i - 1) || spread(i + 1)) return;
          const px = x.getPixelForValue(b.x);
          const low = y.getPixelForValue(lo[i]), high = y.getPixelForValue(hi[i]);
          ctx.moveTo(px, low); ctx.lineTo(px, high);
          ctx.moveTo(px - 3, low); ctx.lineTo(px + 3, low);
          ctx.moveTo(px - 3, high); ctx.lineTo(px + 3, high);
        });
        ctx.stroke();
      }
      ctx.restore();
    },
  };
  function createPanel(key, title) {
    const el = document.createElement("section");
    el.className = "time-panel";
    el.dataset.panel = key;
    el.innerHTML = `<div class="time-panel-head"><h3></h3><div class="chart-panel-actions">
      <button class="btn chart-scale" type="button" hidden></button><button class="btn chart-focus" type="button">Focus</button></div>
      <div class="legend"></div></div>
      <div class="chart-box"><canvas role="img" tabindex="0" aria-describedby="chart-instructions"></canvas>
      <span class="chart-crosshair" aria-hidden="true" hidden></span><span class="chart-brush" aria-hidden="true" hidden></span>
      <span class="chart-empty muted" hidden></span><div class="chart-tooltip" hidden></div></div>
      <div class="focus-tools" hidden>
        <span class="muted focus-interval"></span>
        <button class="btn focus-activity" type="button">View interval in Activity</button>
        <button class="btn focus-reset" type="button">Reset time zoom</button>
        <label class="select"><span>Inspect request</span><select class="focus-request"></select></label>
        <button class="btn focus-request-open" type="button">Open details</button>
      </div>`;
    el.querySelector("h3").textContent = title;
    const canvas = el.querySelector("canvas");
    canvas.setAttribute("aria-label", title + " over time");
    const chart = new Chart(canvas, {
      type: "line", data: { datasets: [] },
      options: {
        responsive: true, maintainAspectRatio: false, animation: false, parsing: false, spanGaps: false, events: [],
        plugins: { legend: { display: false }, tooltip: { enabled: false }, gufoTimeDecorations: { panel: key } },
        scales: { x: axis("", timeLabel, true), y: axis("", fCompact) },
      },
      plugins: [timeDecorations],
    });
    const panel = {
      el, chart, canvas, series: [], tip: el.querySelector(".chart-tooltip"),
      crosshair: el.querySelector(".chart-crosshair"), selection: el.querySelector(".chart-brush"),
      focusButton: el.querySelector(".chart-focus"), scaleButton: el.querySelector(".chart-scale"),
      requestPicker: el.querySelector(".focus-request"), requestButton: el.querySelector(".focus-request-open"),
    };
    panel.focusButton.addEventListener("click", () => toggleFocus(key));
    panel.scaleButton.addEventListener("click", () => {
      panel.fullScale = !panel.fullScale;
      renderTime();
    });
    el.querySelector(".focus-activity").addEventListener("click", () => {
      const i = focusBucket();
      if (i !== null && !selectionPending) {
        const series = panel.series.length === 1 && isNum(pointValue(panel.series[0], i)) ? panel.series[0] : null;
        inspectBucket(i, series);
      }
    });
    el.querySelector(".focus-reset").addEventListener("click", () => setWindow(null, null));
    panel.requestPicker.addEventListener("change", () => { panel.requestButton.disabled = !panel.requestPicker.value; });
    panel.requestButton.addEventListener("click", () => {
      if (panel.requestPicker.value) openRequest(Number(panel.requestPicker.value), panel.requestPicker);
    });
    bindTimePanel(panel);
    return panel;
  }
  function renderTime() {
    if (!ts) return;
    const inspected = [...panels.values()].find((panel) => !panel.tip.hidden);
    const visible = [...Object.keys(traffic).map((key) => [key, traffic[key].label, [key]])];
    if (advanced()) {
      for (const [family, keys] of groupRows(config.metrics, (key) =>
        gufoChartModel.family(key, metrics[key].unit, metrics[key].label))) {
        const title = keys.length === 1 && !gufoChartModel.families[keys[0]] ? metrics[keys[0]].label : family;
        visible.push(["advanced-" + family.toLowerCase().replaceAll(/[^a-z0-9]+/g, "-"), title, keys]);
      }
    } else visible.push(...(ts.source === "rollup" ? [
      ["decode", "Weighted decode", ["decode_tps"]],
      ["ttft", "Mean TTFT", ["ttft_avg_ms"]],
    ] : SIMPLE_PANELS));
    const active = new Set(visible.map(([key]) => key));
    if (focused && focused !== "scatter" && !active.has(focused)) {
      focused = focusInterval = null;
    }
    for (const [key, panel] of panels) {
      if (active.has(key)) continue;
      panel.chart.destroy();
      panel.el.remove();
      panels.delete(key);
    }
    const container = $("time-panels");
    const timeFocus = focused && focused !== "scatter" ? focused : null;
    container.classList.toggle("has-focus", !!timeFocus);
    for (const [i, [key, title, keys]] of visible.entries()) {
      let panel = panels.get(key);
      if (!panel) {
        panel = createPanel(key, title);
        panels.set(key, panel);
      }
      if (container.children[i] !== panel.el) container.insertBefore(panel.el, container.children[i] || null);
      panel.el.hidden = !!timeFocus && timeFocus !== key;
      panel.el.classList.toggle("is-focused", timeFocus === key);
      if (!panel.el.hidden) updatePanel(panel, title, keys);
    }
    if (inspected && !inspected.el.hidden && active.has(inspected.el.dataset.panel) && hover >= ts.start && hover < ts.end) {
      showInterval(inspected, bucketAt(hover), inspected.chart.scales.x.getPixelForValue(hover));
    } else {
      hover = null;
      redrawCursors();
    }
    const notes = [ts.source === "rollup"
      ? "Daily rollups preserve totals and weighted rates. Percentiles and individual requests require retained history."
      : isNum(ts.retained_from_ms) && ts.start < ts.retained_from_ms
        ? "The shaded area predates retained request history. Older totals are available in All time."
        : window ? "Zoomed charts and Activity show retained request history." : ""];
    if (advanced() && config.preset === "memory") {
      notes.push("Context and cache-restore metrics come from retained requests. Current RAM and VRAM are shown in Live operations.");
    }
    if (advanced() && !config.metrics.length) notes.push("Choose metrics to add time series.");
    const text = notes.filter(Boolean).join(" ");
    $("chart-source").hidden = !text;
    $("chart-source").textContent = text;
  }
  function updatePanel(panel, title, keys) {
    const series = chartSeries(keys);
    const unit = series[0].def.unit;
    const chart = panel.chart;
    panel.series = series;
    panel.el.querySelector("h3").textContent = title;
    panel.canvas.setAttribute("aria-label", title + " over time");
    const legend = series.length > 1 || series[0].def.band || series[0].label !== title
      ? series.map((s) => `<span class="legend-key"><i class="chart-key${s.dash.length ? " dashed" : ""}" style="--key-color:${s.color}" aria-hidden="true"></i>${esc(s.label)}</span>`).join("")
        + (series.some((s) => s.def.band) ? '<span class="legend-key"><i class="chart-key band" aria-hidden="true"></i>p10–p90</span>' : "")
      : "";
    const empty = panel.el.querySelector(".chart-empty");
    const data = scaleTimeData(panel, panelData(panel));
    const scaleLabel = panel.ceiling ? `<span class="legend-key">△ Above ${esc(fMs(panel.ceiling))}</span>` : "";
    const requestLegend = data.some((ds) => ds.data.some((point) => point.request))
      ? '<span class="legend-key">• Individual requests</span>' : "";
    panel.el.querySelector(".legend").innerHTML = legend + scaleLabel + requestLegend + (keys[0] === "requests" && ts.errors.some(Boolean)
      ? '<span class="legend-key"><i class="chart-error-key" aria-hidden="true"></i>Errors in interval</span>' : "");
    panel.scaleButton.hidden = !panel.suggestedCeiling;
    panel.scaleButton.textContent = panel.ceiling ? "Full scale" : "Typical scale";
    panel.scaleButton.setAttribute("aria-label", `Use ${panel.ceiling ? "full" : "typical"} TTFT scale`);
    panel.scaleButton.title = "The typical scale emphasizes usual TTFT. Triangles mark values above the axis.";
    const expanded = focused === panel.el.dataset.panel;
    panel.focusButton.textContent = expanded ? "Exit focus" : "Focus";
    panel.focusButton.setAttribute("aria-label", expanded ? `Exit focus for ${title}` : `Focus ${title}`);
    panel.focusButton.setAttribute("aria-pressed", String(expanded));
    panel.el.querySelector(".focus-tools").hidden = !expanded;
    if (expanded) updateFocusTools(panel);
    empty.hidden = data.some((d) => d.data.some((p) => isNum(p.y))) && (ts.requests.some(Boolean) || keys[0] !== "generated_tokens");
    const hasSparseTail = series.some((s) => s.key === "ttft_p95_ms" && s.samples?.some((n) => n > 0 && n < tailSamples.ttft_p95_ms));
    empty.textContent = ts.buckets.every((_, i) => outsideRetention(i)) ? "Outside retained request history"
      : hasSparseTail ? "TTFT p95 needs " + tailSamples.ttft_p95_ms + " samples per interval"
      : ts.requests.some(Boolean) ? "No measurements in this range" : "No requests in this range";
    panel.tip.hidden = true;
    chart.data.datasets = data;
    chart.options.scales.x = {
      ...axis("", timeLabel, true), min: ts.start, max: ts.end,
      afterBuildTicks(scale) {
        const count = scale.chart.width < 400 ? 3 : 5;
        scale.ticks = Array.from({ length: count }, (_, i) => ({
          value: ts.start + i * (ts.end - ts.start) / (count - 1),
        }));
      },
    };
    chart.options.scales.y = {
      ...axis("", unit === "%" ? axisPercent : unit === "bytes" ? (v) => v < 1024 ? axisNumber(v) : fBytes(v) : axisNumber),
      afterFit(scale) { scale.width = Math.min(72, Math.max(66, scale.width)); },
      ...(panel.ceiling ? { max: panel.ceiling } : {}),
      ...(unit === "%" && !keys.includes("context_used_pct") ? { suggestedMax: 1 } : {}),
      ...(["requests", "tokens"].includes(unit) ? { ticks: { ...axis("", fCompact).ticks, precision: 0 } } : {}),
    };
    const label = { requests: "requests", tokens: "tokens", bytes: "bytes", count: "count" }[unit] || unit;
    panel.el.querySelector("h3").dataset.unit = keys[0] in traffic ? "per interval" : label;
    chart.update("none");
  }

  function redrawCursors() {
    for (const { el, chart, crosshair, selection } of panels.values()) {
      if (el.hidden) continue;
      const area = chart.chartArea;
      if (!area) continue;
      const x = (value) => chart.scales.x.getPixelForValue(value);
      crosshair.hidden = !isNum(hover);
      selection.hidden = !brush;
      if (!crosshair.hidden) Object.assign(crosshair.style, {
        left: x(hover) + "px", top: area.top + "px", height: area.height + "px",
      });
      if (brush) Object.assign(selection.style, {
        left: x(Math.min(brush.start, brush.end)) + "px", top: area.top + "px", height: area.height + "px",
        width: Math.abs(x(brush.end) - x(brush.start)) + "px",
      });
    }
  }
  const countedError = (r) => r.http_status >= 400 || r.error_code === "upstream_unreachable";
  const loraLabel = (list) => list.length ? list.map((a) => `${a.name?.replace(/\.gguf$/i, "") || "adapter " + a.id} ×${a.scale}`).join(" + ") : "off";
  function requestLabels(r) {
    const cache = r.cache_hit === 1 ? "hit" : r.cache_hit === 0 ? "miss" : "unknown";
    const projection = r.projection === 1 ? "on" : r.projection === 2 ? "native (in weights)" : r.projection === 0 ? "off" : "unknown";
    const timingSource = { gufo: "Gufo", proxy_stream: "proxy" }[r.ttft_source];
    return [
      ["Model", r.model || "Unknown"],
      ["Prompt / generated", `${fInt(r.prompt_tokens)} / ${fInt(r.completion_tokens)} tokens`],
      ["TTFT", fMs(r.ttft_ms) + (timingSource ? " · " + timingSource : "")],
      ...(isNum(r.completion_tokens_per_second) ? [["Decode", format["tok/s"](r.completion_tokens_per_second)]] : []),
      ["Cache / projection", cache + " / " + projection],
      ...(r.lora ? [["LoRA", loraLabel(r.lora)]] : []),
      ["Result", (r.http_status ? "HTTP " + r.http_status : "Status unavailable") + (r.error_code ? " · " + r.error_code : "")],
      ...(outliers.has(r.id) ? [["Outlier", outliers.get(r.id).join(" · ")]] : []),
    ];
  }
  function focusBucket() {
    if (!ts?.buckets.length) return null;
    if (focusInterval >= ts.start && focusInterval < ts.end) return bucketAt(focusInterval);
    const index = ts.requests.findLastIndex(Boolean);
    return index < 0 ? ts.buckets.length - 1 : index;
  }
  function updateFocusTools(panel) {
    const i = focusBucket(), bucket = ts.buckets[i];
    panel.el.querySelector(".focus-interval").textContent = bucket
      ? `${fDateTime(bucket.start)} to ${fDateTime(bucket.end)} · ${fInt(ts.requests[i])} requests` : "";
    panel.el.querySelector(".focus-activity").disabled = !bucket || !ts.requests[i];
    panel.el.querySelector(".focus-reset").disabled = !window;
    const choices = bucket ? (pointData?.items || []).filter((r) => r.completed_at_ms >= bucket.start && r.completed_at_ms < bucket.end
      && panel.series.some((s) => (s.model === null || (r.model || "(unknown)") === s.model)
        && (s.def.request ? isNum(requestMetric(s.def.request, r)) : !s.def.error || countedError(r)))) : [];
    const picker = panel.requestPicker;
    const old = picker.value;
    const options = '<option value="">' + (pointFailure ? "Request sample unavailable" : !pointData ? "Loading requests…" : !choices.length
      ? "No sampled requests for this interval" : `Select a sampled request (${fInt(choices.length)})`) + "</option>"
      + choices.slice().reverse().map((r) => `<option value="${r.id}">#${r.id} · ${esc(fDateTime(r.completed_at_ms))}${outliers.has(r.id) ? " · Outlier" : ""}</option>`).join("");
    if (options !== panel.requestOptions) {
      picker.innerHTML = options;
      if (choices.some((r) => String(r.id) === old)) picker.value = old;
      panel.requestOptions = options;
    }
    picker.disabled = !choices.length;
    panel.requestButton.disabled = !picker.value;
  }
  function toggleFocus(key) {
    focused = focused === key ? null : key;
    focusInterval = hover;
    renderTime();
    renderDiagnostics();
    refreshPoints();
    const target = key === "scatter" ? $("scatter-focus") : panels.get(key)?.focusButton;
    target?.scrollIntoView({ block: "nearest" });
  }
  function inspectBucket(i, series, errors = false, above = null) {
    const bucket = ts.buckets[i];
    if (!bucket || !ts.requests[i]) return;
    const key = errors ? "errors" : series?.key;
    const label = above !== null ? "TTFT above " + fMs(above)
      : key === "errors" || key === "error_rate" ? "Errors" : series?.label || "Chart interval";
    const model = series?.model;
    setDrilldown({
      start_ms: bucket.start, end_ms: bucket.end,
      contributor: key || "requests",
      ...(above !== null ? { ttft_over_ms: above } : {}),
      ...(model != null ? { series_model: model === "(unknown)" ? "" : model } : {}),
    }, label, true);
  }
  function showInterval(panel, i, x, announce = false, hit = null) {
    const b = ts.buckets[i];
    const point = hit?.point;
    hover = point?.x ?? b.x;
    const activity = outsideRetention(i) ? "Outside retained history"
      : ts.requests[i] ? `${fInt(ts.requests[i])} requests` : "Idle interval";
    const heading = `${fullTime(b.start)} to ${fullTime(b.end)} · ${activity}`;
    const rows = panel.series.map((s) => [s.label, intervalStatus(s, i)]);
    if (panel.series[0].key === "requests" && ts.errors[i]) {
      rows.push(["Errors", fInt(ts.errors[i]) + " · " + fPct(ts.error_rate[i])]);
    }
    if (point?.request) {
      rows.unshift([`Request #${point.id} · ${fullTime(point.x)}`, format[panel.series[0].def.unit](point.actualY ?? point.y)]);
      if (focused === panel.el.dataset.panel) rows.push(...requestLabels(point.request));
    }
    if (isNum(point?.actualY)) rows.push(["Scale", "Value above the typical range"]);
    for (const other of panels.values()) if (other !== panel) other.tip.hidden = true;
    panel.tip.innerHTML = `<strong>${esc(heading)}</strong>` + rows.map(([label, value]) =>
      `<div><span>${esc(label)}</span><b>${esc(value)}</b></div>`).join("");
    panel.tip.hidden = false;
    const width = panel.canvas.clientWidth;
    panel.tip.style.left = Math.max(0, Math.min(x + 10, width - panel.tip.offsetWidth)) + "px";
    if (announce) {
      if (focused === panel.el.dataset.panel) {
        focusInterval = b.x;
        updateFocusTools(panel);
      }
      $("chart-announcement").textContent = [heading, ...rows.map((r) => r.join(" ")), "Enter to zoom into this interval."].join(". ");
    }
    redrawCursors();
  }
  function clearHover(panel) {
    panel.tip.hidden = true;
    hover = null;
    redrawCursors();
  }
  function bindTimePanel(panel) {
    const { canvas, chart } = panel;
    let drag = null, index = null;
    const pos = (event) => {
      const rect = canvas.getBoundingClientRect();
      const px = event.clientX - rect.left;
      const py = event.clientY - rect.top;
      const a = chart.chartArea;
      if (!a) return null;
      return { px, inside: px >= a.left && px <= a.right && py >= a.top && py <= a.bottom,
        nearTop: px >= a.left && px <= a.right && py < a.top && py >= a.top - 7,
        time: chart.scales.x.getValueForPixel(Math.max(a.left, Math.min(a.right, px))) };
    };
    const hitTest = (e) => {
      const hits = chart.getElementsAtEventForMode(e, "nearest", { intersect: true, includeInvisible: true }, false)
        .map(({ datasetIndex, index }) => {
          const ds = chart.data.datasets[datasetIndex];
          return { point: ds.data[index], series: ds.series, errors: ds.errors };
        });
      return hits.find((hit) => hit.errors) || hits.find((hit) => hit.point.id) || hits.find((hit) => hit.series) || null;
    };
    canvas.addEventListener("pointerdown", (e) => {
      const p = pos(e);
      if (!ts || selectionPending || e.button !== 0 || e.pointerType === "touch" || !p?.inside) return;
      canvas.setPointerCapture(e.pointerId);
      drag = p;
    });
    canvas.addEventListener("pointermove", (e) => {
      if (!ts || selectionPending || e.pointerType === "touch") return;
      const p = pos(e);
      if (!p) return;
      if (drag && Math.abs(p.px - drag.px) >= 5) {
        brush = { start: drag.time, end: p.time };
        clearHover(panel);
      } else if (p.inside || p.nearTop) {
        index = bucketAt(p.time);
        showInterval(panel, index, p.px, false, hitTest(e));
      } else if (hover !== null) clearHover(panel);
    });
    canvas.addEventListener("pointerup", (e) => {
      if (selectionPending) { drag = brush = null; return; }
      const p = pos(e);
      const moved = drag && p && Math.abs(p.px - drag.px) >= 5;
      if (moved) {
        const first = bucketAt(Math.min(drag.time, p.time));
        const last = bucketAt(Math.max(drag.time, p.time));
        setWindow(ts.buckets[first].start, ts.buckets[last].end);
      } else if ((p?.inside || p?.nearTop) && ts) {
        const hit = hitTest(e);
        if (hit?.point.id) openRequest(hit.point.id, canvas);
        else if (hit) inspectBucket(hit.point.bucket, hit.series, hit.errors, hit.point.actualY === undefined ? null : panel.ceiling);
        else {
          const chosen = bucketAt(p.time);
          if (focused === panel.el.dataset.panel) {
            focusInterval = ts.buckets[chosen].x;
            updateFocusTools(panel);
          }
          if (e.pointerType === "touch") showInterval(panel, chosen, p.px);
        }
      }
      drag = brush = null;
      redrawCursors();
    });
    canvas.addEventListener("pointercancel", () => { drag = brush = null; clearHover(panel); });
    canvas.addEventListener("pointerleave", () => { if (!drag) clearHover(panel); });
    canvas.addEventListener("blur", () => clearHover(panel));
    canvas.addEventListener("keydown", (e) => {
      if (selectionPending || !ts?.buckets.length) return;
      if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) {
        e.preventDefault();
        if (e.key === "Home") index = 0;
        else if (e.key === "End") index = ts.buckets.length - 1;
        else index = index === null ? (e.key === "ArrowLeft" ? ts.buckets.length - 1 : 0)
          : Math.max(0, Math.min(ts.buckets.length - 1, index + (e.key === "ArrowLeft" ? -1 : 1)));
        showInterval(panel, index, chart.scales.x.getPixelForValue(ts.buckets[index].x), true);
      } else if (e.key === "Enter" && index !== null && ts.buckets[index]) {
        e.preventDefault();
        const b = ts.buckets[index];
        setWindow(b.start, b.end);
      }
    });
  }

  function groupName(r, grouping, includeUnknown = true) {
    const unknown = (name) => includeUnknown ? name : null;
    switch (grouping) {
      case "projection": return r.projection === 1 ? "Projection on" : r.projection === 2 ? "Projection native" : r.projection === 0 ? "Projection off" : unknown("Projection unknown");
      case "lora": return r.lora ? "LoRA " + loraLabel(r.lora) : unknown("LoRA not recorded");
      case "cache": return r.cache_hit === 1 ? "Cache hit" : r.cache_hit === 0 ? "Cache miss" : unknown("Cache unknown");
      case "draft": return r.draft_tokens > 0 ? "Draft tokens reported" : r.draft_tokens === 0 ? "Zero drafts reported" : unknown("Draft activity unknown");
      case "context": {
        const n = contextTokens(r);
        if (!isNum(n)) return unknown("Context unknown");
        if (n < 4096) return "< 4,096 tokens";
        if (n < 16384) return "4,096–16,383 tokens";
        if (n < 65536) return "16,384–65,535 tokens";
        return "≥ 65,536 tokens";
      }
      case "model": return r.model ?? unknown("Unknown model");
      default: return "All plotted requests";
    }
  }
  function openRequest(id, origin = $("scatter-request")) {
    if (selectionPending) return;
    setDrilldown({ request_id: id }, "Request #" + id);
    onRequest(id, outliers.get(id) || [], origin);
  }
  function renderComparison(rows, grouping) {
    const groups = groupRows(rows, (r) => groupName(r, grouping));
    const median = (values, fmt) => values.length ? fmt(quantile(values, .5)) + " (n=" + fInt(values.length) + ")" : "—";
    const body = [...groups.entries()].sort(([a], [b]) => a.localeCompare(b, undefined, { numeric: true })).map(([group, items]) => {
      const prompts = sortedValues(items, (r) => r.prompt_tokens);
      const generated = sortedValues(items, (r) => r.completion_tokens);
      const decode = sortedValues(items, (r) => r.completion_tokens_per_second);
      const ttft = sortedValues(items, (r) => r.ttft_ms);
      const proxy = items.filter((r) => isNum(r.ttft_ms) && r.ttft_source === "proxy_stream").length;
      const models = new Set(items.map((r) => r.model).filter((m) => m != null)).size;
      return `<tr><th scope="row">${esc(group)}</th><td>${fInt(items.length)}</td><td>${fInt(models)}${items.some((r) => r.model == null) ? " + unknown" : ""}</td>
        <td>${median(prompts, fInt)}</td><td>${median(generated, fInt)}</td>
        <td>${median(ttft, fMs)}${proxy ? ` · ${fInt(proxy)} proxy` : ""}</td><td>${median(decode, fTps)}</td></tr>`;
    }).join("");
    $("group-comparison").innerHTML = body ? `<table class="compare"><thead><tr>
      <th scope="col">Group</th><th scope="col">Requests</th><th scope="col">Models</th>
      <th scope="col">Prompt tokens p50</th><th scope="col">Generated tokens p50</th><th scope="col">TTFT p50</th><th scope="col">Decode p50 (tok/s)</th>
      </tr></thead><tbody>${body}</tbody></table>` : '<p class="muted">No retained requests to compare.</p>';
  }
  function medianTrend(points) {
    const ordered = [...points].sort((a, b) => a.x - b.x);
    if (ordered.length < 20) return [];
    const bins = Math.min(5, Math.floor(ordered.length / 5));
    const trend = [];
    for (let i = 0; i < bins; i++) {
      const chunk = ordered.slice(Math.floor(i * ordered.length / bins), Math.floor((i + 1) * ordered.length / bins));
      const x = quantile(chunk.map((p) => p.x), .5);
      if (!trend.length || x > trend.at(-1).x) trend.push({ x, y: quantile(sortedValues(chunk, (p) => p.y), .5) });
    }
    return trend.length >= 2 ? trend : [];
  }
  function requestOutlier(r, key) {
    const flag = key.startsWith("ttft_") || key === "cache" ? "High TTFT"
      : key.startsWith("decode") ? "Low decode throughput" : null;
    return !!flag && !!outliers.get(r?.id)?.includes(flag);
  }
  function createScatter(container) {
    container.innerHTML = `<div class="chart-box scatter-box"><canvas role="img"></canvas>
      <span class="scatter-brush" hidden aria-hidden="true"></span><span class="chart-empty muted" hidden></span></div>`;
    const canvas = container.querySelector("canvas");
    const selection = container.querySelector(".scatter-brush");
    const chart = new Chart(canvas, {
      type: "scatter", data: { datasets: [] },
      options: {
        maintainAspectRatio: false, animation: false, parsing: false,
        interaction: { mode: "nearest", intersect: true },
        scales: { x: axis("", fCompact, true), y: axis("", fCompact) },
        onHover(_event, targets) {
          if (!drag) canvas.style.cursor = targets.some((hit) => chart.data.datasets[hit.datasetIndex].data[hit.index].request)
            ? "pointer" : focused === "scatter" ? "crosshair" : "";
        },
        plugins: {
          legend: { onClick() {}, labels: { usePointStyle: true, boxHeight: 7, boxWidth: 9, filter: (item, data) => !data.datasets[item.datasetIndex].trend } },
          tooltip: { filter: (item) => !!item.raw.request },
        },
      },
    });
    let drag = null;
    const position = (e) => {
      const a = chart.chartArea;
      if (!a) return null;
      const rect = canvas.getBoundingClientRect();
      const x = e.clientX - rect.left, y = e.clientY - rect.top;
      return { inside: x >= a.left && x <= a.right && y >= a.top && y <= a.bottom,
        x: Math.max(a.left, Math.min(a.right, x)), y: Math.max(a.top, Math.min(a.bottom, y)) };
    };
    canvas.addEventListener("pointerdown", (e) => {
      if (focused !== "scatter" || selectionPending || e.button !== 0 || e.pointerType === "touch") return;
      const point = position(e);
      if (!point?.inside) return;
      drag = point;
      canvas.setPointerCapture(e.pointerId);
    });
    canvas.addEventListener("pointermove", (e) => {
      if (!drag) return;
      const p = position(e);
      selection.hidden = false;
      Object.assign(selection.style, {
        left: Math.min(drag.x, p.x) + "px", top: Math.min(drag.y, p.y) + "px",
        width: Math.abs(drag.x - p.x) + "px", height: Math.abs(drag.y - p.y) + "px",
      });
    });
    canvas.addEventListener("pointerup", (e) => {
      const p = position(e);
      selection.hidden = true;
      if (!selectionPending && p) {
        if (drag && Math.abs(drag.x - p.x) >= 7 && Math.abs(drag.y - p.y) >= 7) {
          const { x, y } = chart.scales;
          const category = (pixel) => config.scatter === "cache" ? Math.round(x.getValueForPixel(pixel)) : x.getValueForPixel(pixel);
          const bounds = {
            left: category(Math.min(drag.x, p.x)), right: category(Math.max(drag.x, p.x)),
            bottom: y.getValueForPixel(Math.max(drag.y, p.y)), top: y.getValueForPixel(Math.min(drag.y, p.y)),
          };
          if (scatterBounds) {
            bounds.left = Math.max(bounds.left, scatterBounds.left);
            bounds.right = Math.min(bounds.right, scatterBounds.right);
            bounds.bottom = Math.max(bounds.bottom, scatterBounds.bottom);
            bounds.top = Math.min(bounds.top, scatterBounds.top);
          }
          scatterBounds = bounds;
          renderDiagnostics();
        } else if (p.inside) {
          const hits = chart.getElementsAtEventForMode(e, "nearest", { intersect: true }, false);
          const point = hits.map(({ datasetIndex, index }) => chart.data.datasets[datasetIndex].data[index]).find((p) => p.request);
          if (point) openRequest(point.id);
        }
      }
      drag = null;
    });
    canvas.addEventListener("pointercancel", () => { drag = null; selection.hidden = true; });
    return chart;
  }
  function renderDiagnostics() {
    if (!advanced() || !diagnostics.open || !ts) return;
    const rows = (pointData?.items || []).filter((r) => r.completed_at_ms >= ts.start && r.completed_at_ms < ts.end
      && (!ts.model || r.model === ts.model));
    const [xLabel, yLabel, readX, readY, fmtY] = SCATTER_METRICS[config.scatter];
    const cacheAxis = config.scatter === "cache";
    const percentAxis = config.scatter === "draft";
    const getX = cacheAxis ? (r) => r.cache_hit === 0 || r.cache_hit === 1 ? r.cache_hit : null : readX;
    const getY = percentAxis ? (r) => {
      const value = readY(r);
      return isNum(value) && value <= 1 ? value : null;
    } : readY;
    const eligible = gufoChartModel.selectPoints(rows, getX, getY);
    const groupingSelect = $("diagnostic-group");
    for (const option of groupingSelect.options) {
      const key = option.value;
      const known = new Set(eligible.map((r) => groupName(r, key, false)).filter((label) => label !== null));
      option.disabled = key !== "none" && known.size < 2;
      option.hidden = option.disabled;
    }
    groupingSelect.disabled = ![...groupingSelect.options].some((option) => option.value !== "none" && !option.disabled);
    groupingSelect.closest("label").hidden = groupingSelect.disabled;
    const grouping = groupingSelect.querySelector(`option[value="${config.group}"]`)?.disabled ? "none" : config.group;
    groupingSelect.value = grouping;
    const groupPicker = $("scatter-group");
    const groupNames = grouping === "none" ? [] : [...new Set(eligible.map((r) => groupName(r, grouping)))].sort();
    if (!groupNames.includes(scatterGroup)) scatterGroup = "";
    const groupOptions = '<option value="">All groups</option>' + groupNames.map((name) => `<option value="${esc(name)}">${esc(name)}</option>`).join("");
    if (groupPicker.dataset.options !== groupOptions) {
      groupPicker.innerHTML = groupOptions;
      groupPicker.dataset.options = groupOptions;
    }
    groupPicker.value = scatterGroup;
    $("scatter-group-control").hidden = !groupNames.length;
    const candidates = scatterGroup ? eligible.filter((r) => groupName(r, grouping) === scatterGroup) : eligible;
    const visible = scatterBounds ? gufoChartModel.selectPoints(candidates, getX, getY, scatterBounds) : candidates;
    const groups = groupRows(visible, (r) => groupName(r, grouping));
    const container = $("scatter-panel");
    if (!scatter) scatter = createScatter(container);
    const expanded = focused === "scatter";
    diagnostics.classList.toggle("is-focused", expanded);
    $("scatter-focus").setAttribute("aria-pressed", String(expanded));
    $("scatter-focus").textContent = expanded ? "Exit focus" : "Focus";
    $("scatter-reset").hidden = !scatterBounds;
    scatter.canvas.setAttribute("aria-label", xLabel + " and " + yLabel + ". Use Inspect request to open details with the keyboard.");
    const xBounds = gufoChartModel.domain(visible.map(getX));
    const yBounds = gufoChartModel.domain(visible.map(getY), percentAxis ? .04 : 1);
    scatter.options.scales.x = {
      ...axis(xLabel, cacheAxis ? (v) => v === 0 ? "Miss" : v === 1 ? "Hit" : "" : axisNumber, true),
      ...(cacheAxis ? { min: -.3, max: 1.3, afterBuildTicks(scale) { scale.ticks = [{ value: 0 }, { value: 1 }]; } } : xBounds),
    };
    scatter.options.scales.y = {
      ...axis(yLabel, percentAxis ? axisPercent : axisNumber),
      beginAtZero: false,
      ...(percentAxis ? scatterBounds && visible.length ? { ...yBounds, max: Math.min(1, yBounds.max) } : { min: 0, max: 1 } : yBounds),
    };
    scatter.options.plugins.legend.display = groups.size > 1;
    scatter.options.plugins.legend.labels.color = cv("--muted");
    scatter.options.plugins.tooltip.callbacks = {
      title(items) { return items[0] ? "Request #" + items[0].raw.id + " · " + fullTime(items[0].raw.request.completed_at_ms) : ""; },
      label({ raw }) {
        const x = cacheAxis ? (raw.request.cache_hit ? "Cache hit" : "Cache miss") : fInt(raw.x) + " tokens";
        return [x + " · " + fmtY(raw.y), ...requestLabels(raw.request).map(([label, value]) => label + " · " + value)];
      },
    };
    const datasets = [];
    const trends = [];
    for (const [i, label] of [...groups.keys()].sort().entries()) {
      const color = groupNames.length ? colors[groupNames.indexOf(label) % colors.length] : colors[0];
      const shape = SHAPES[i % SHAPES.length];
      const data = groups.get(label).map((r) => ({
        // Small horizontal jitter separates requests within the same cache category.
        x: getX(r) + (cacheAxis ? ((r.id % 17) - 8) / 90 : 0), y: getY(r), id: r.id, request: r,
      }));
      const n = (ctx) => ctx.raw && requestOutlier(ctx.raw.request, config.scatter);
      datasets.push({
        label, order: 0, pointRadius: (ctx) => n(ctx) ? 5 : 3,
        pointStyle: (ctx) => n(ctx) ? "crossRot" : shape, pointHitRadius: 3,
        backgroundColor: color, borderColor: color, pointBorderWidth: .7, data,
      });
      const trend = cacheAxis ? [] : medianTrend(data);
      if (trend.length) trends.push({ type: "line", trend: true, order: 2, label, data: trend,
        borderColor: color, borderWidth: 1.5, borderDash: [5, 3], pointRadius: 0 });
    }
    $("scatter-trend-control").hidden = !trends.length;
    $("scatter-trend").checked = config.trend;
    scatter.data.datasets = config.trend ? [...datasets, ...trends] : datasets;
    scatter.update("none");

    const empty = container.querySelector(".chart-empty");
    empty.hidden = visible.length > 0;
    empty.textContent = pointFailure ? "Request data could not be loaded" : !pointData ? "Loading request data…"
      : scatterBounds ? "No plotted requests in this zoom" : "No requests report both measurements";
    const notes = [
      config.scatter === "decode" || config.scatter === "draft" ? "Context used is prompt plus generated tokens." : "",
      expanded ? "Drag a rectangle to zoom." : "",
      config.trend && trends.length ? "Dashed lines show medians of equal-count groups along the x-axis." : "",
      visible.some((r) => requestOutlier(r, config.scatter)) ? "Crosses mark model-relative outliers." : "",
    ].filter(Boolean);
    $("diagnostic-coverage").textContent = pointData
      ? [`${fInt(visible.length)} plotted · ${fInt(rows.length)} of ${fInt(pointData.total)} retained requests${rows.length < pointData.total ? " in time-ordered sample" : ""}.`, ...notes].join(" ")
      : notes.join(" ");
    const picker = $("scatter-request");
    const selected = picker.value;
    const options = '<option value="">Select a plotted request</option>' + visible.map((r) =>
      `<option value="${r.id}">#${r.id} · ${esc(fDateTime(r.completed_at_ms))} · ${esc(fmtY(getY(r)))}${requestOutlier(r, config.scatter) ? " · Outlier" : ""}</option>`).join("");
    if (options !== plottedPoints) {
      picker.innerHTML = options;
      picker.value = visible.some((r) => String(r.id) === selected) ? selected : "";
      plottedPoints = options;
    }
    picker.disabled = !visible.length;
    $("scatter-open").disabled = !picker.value;
    renderComparison(visible, grouping);
  }
  function updatePointCoverage() {
    const el = $("point-coverage");
    el.hidden = !advanced() || !config.points;
    el.textContent = pointFailure ? "Request points unavailable"
      : !pointData ? "Loading requests…" : !pointData.total ? "No retained requests"
        : pointData.items.length < pointData.total
          ? `${fInt(pointData.items.length)} of ${fInt(pointData.total)} sampled in time order`
          : `${fInt(pointData.items.length)} retained requests`;
  }
  async function refreshPoints() {
    const needsPoints = !!focused || (advanced() && (config.points || diagnostics.open));
    if ($("history-view").hidden || !needsPoints || !ts || selectionPending) return;
    const params = new URLSearchParams({ start_ms: ts.start, end_ms: ts.end });
    if (ts.model) params.set("model", ts.model);
    const key = params.toString() + "#" + ts.requests.reduce((a, b) => a + b, 0);
    if (pointRequest?.key === key || pointData?.key === key) return;
    const pending = { key };
    pointRequest = pending;
    try {
      const result = await api("/api/diagnostic-requests?" + params);
      if (pointRequest !== pending) return;
      pointData = { ...result, key };
      pointFailure = false;
      outliers = findOutliers(result.items);
    } catch {
      if (pointRequest !== pending) return;
      pointFailure = true;
    } finally {
      if (pointRequest === pending) {
        pointRequest = null;
        updatePointCoverage();
        if (config.points || (focused && focused !== "scatter")) renderTime();
        renderDiagnostics();
      }
    }
  }
  function isoLocal(time) {
    const date = new Date(time);
    const p = (n) => String(n).padStart(2, "0");
    return `${date.getFullYear()}-${p(date.getMonth() + 1)}-${p(date.getDate())}T${p(date.getHours())}:${p(date.getMinutes())}:${p(date.getSeconds())}`;
  }
  function syncActivity() {
    const describe = (scope) => scope ? fullTime(scope.start_ms) + " to " + fullTime(scope.end_ms) : "";
    $("chart-window").hidden = !window;
    $("chart-window-text").textContent = describe(window);
    $("feed-window").hidden = !window && !drilldown;
    $("feed-window-text").textContent = [drilldown?.label, describe(drilldown?.params.start_ms !== undefined ? drilldown.params : window)].filter(Boolean).join(" · ");
    $("feed-reset-zoom").textContent = drilldown ? "Clear chart selection" : "Clear time filter";
  }
  function setDrilldown(params, label, reveal = false) {
    drilldown = params ? { params, label } : null;
    syncActivity();
    onWindow({ zoom: false, reveal });
  }
  function setWindow(start, end, notify = true) {
    const next = isNum(start) && isNum(end) && end > start ? { start_ms: Math.floor(start), end_ms: Math.ceil(end) } : null;
    if (next?.start_ms === window?.start_ms && next?.end_ms === window?.end_ms) {
      if (drilldown && notify) setDrilldown(null);
      return;
    }
    window = next;
    drilldown = null;
    scatterBounds = null;
    hover = brush = pointData = pointRequest = null;
    pointFailure = false;
    outliers.clear();
    syncActivity();
    for (const panel of panels.values()) panel.tip.hidden = true;
    if (notify) onWindow({ zoom: true, reveal: false });
  }
  function changeConfig() {
    if (!advanced() && focused === "scatter") focused = null;
    store.set("chartConfig", JSON.stringify(config));
    syncControls();
    renderTime();
    renderDiagnostics();
    refreshPoints();
  }
  function syncControls() {
    $("chart-mode").querySelectorAll("button").forEach((b) => {
      const selected = b.dataset.mode === config.mode;
      b.classList.toggle("on", selected);
      b.setAttribute("aria-pressed", String(selected));
    });
    $("explorer-controls").hidden = diagnostics.hidden = $("heatmap-diagnostic").hidden = !advanced();
    $("metric-preset").value = config.preset;
    $("request-points").checked = config.points;
    $("chart-compact").checked = config.compact;
    document.querySelector(".telemetry-panel").classList.toggle("compact", config.compact);
    $("scatter-metric").value = config.scatter;
    $("diagnostic-group").value = config.group;
    $("metric-options").querySelectorAll("input").forEach((input) => { input.checked = config.metrics.includes(input.value); });
    updatePointCoverage();
  }
  $("metric-options").innerHTML = Object.entries(metrics).map(([key, def]) =>
    `<label class="check"><input type="checkbox" value="${key}"> ${esc(def.label)}</label>`).join("");
  $("chart-mode").addEventListener("click", (e) => {
    const button = e.target.closest("button");
    if (!button || config.mode === button.dataset.mode) return;
    config.mode = button.dataset.mode;
    changeConfig();
  });
  $("metric-preset").addEventListener("change", (e) => {
    config.preset = e.target.value;
    if (Object.hasOwn(presets, config.preset)) config.metrics = [...presets[config.preset]];
    else if (config.customMetrics) config.metrics = [...config.customMetrics];
    changeConfig();
  });
  $("metric-options").addEventListener("change", () => {
    config.preset = "custom";
    config.metrics = [...$("metric-options").querySelectorAll("input:checked")].map((input) => input.value);
    config.customMetrics = config.metrics;
    changeConfig();
  });
  $("request-points").addEventListener("change", (e) => { config.points = e.target.checked; changeConfig(); });
  $("chart-compact").addEventListener("change", (e) => { config.compact = e.target.checked; changeConfig(); });
  $("scatter-metric").addEventListener("change", (e) => {
    config.scatter = e.target.value;
    scatterBounds = null;
    changeConfig();
  });
  $("diagnostic-group").addEventListener("change", (e) => {
    config.group = e.target.value;
    scatterGroup = "";
    scatterBounds = null;
    changeConfig();
  });
  $("scatter-group").addEventListener("change", (e) => {
    scatterGroup = e.target.value;
    scatterBounds = null;
    renderDiagnostics();
  });
  $("scatter-trend").addEventListener("change", (e) => { config.trend = e.target.checked; changeConfig(); });
  $("scatter-focus").addEventListener("click", () => toggleFocus("scatter"));
  $("scatter-reset").addEventListener("click", () => { scatterBounds = null; renderDiagnostics(); });
  $("scatter-request").addEventListener("change", (e) => { $("scatter-open").disabled = !e.target.value; });
  $("scatter-open").addEventListener("click", () => { if ($("scatter-request").value) openRequest(Number($("scatter-request").value)); });
  diagnostics.addEventListener("toggle", () => { renderDiagnostics(); refreshPoints(); });
  $("chart-reset").addEventListener("click", () => setWindow(null, null));
  $("feed-reset-zoom").addEventListener("click", () => {
    if (drilldown) setDrilldown(null);
    else setWindow(null, null);
  });
  $("chart-activity").addEventListener("click", () => onWindow({ zoom: false, reveal: true, reload: false }));
  $("chart-range-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const start = Date.parse($("chart-from").value), end = Date.parse($("chart-to").value);
    if (!isNum(start) || !isNum(end) || start < 0 || end <= start || end > 253402300799999) {
      $("chart-to").setCustomValidity("Choose an end time after the start time.");
      $("chart-to").reportValidity();
      return;
    }
    setWindow(start, end);
    e.currentTarget.closest("details").open = false;
  });
  for (const id of ["chart-from", "chart-to"]) $(id).addEventListener("input", () => $("chart-to").setCustomValidity(""));
  document.querySelector(".range-picker").addEventListener("toggle", (event) => {
    if (!event.currentTarget.open || !ts) return;
    $("chart-from").value = isoLocal(ts.start);
    $("chart-to").value = isoLocal(Math.ceil(ts.end / 1000) * 1000);
  });
  syncControls();

  return {
    get window() { return window; },
    get activity() { return { ...window, ...drilldown?.params }; },
    clearWindow() {
      setWindow(null, null, false);
      this.clearDrilldown();
    },
    clearDrilldown() { drilldown = null; syncActivity(); },
    inspectErrors(range) {
      const bounds = ts?.range === range ? { start_ms: ts.start, end_ms: ts.end } : {};
      setDrilldown({ ...bounds, contributor: "errors" }, "Errors", true);
    },
    invalidate() {
      selectionPending = true;
      pointRequest = null;
      for (const panel of panels.values()) panel.tip.hidden = true;
      hover = brush = null;
      redrawCursors();
    },
    outliers(id) { return pointData ? outliers.get(id) || [] : []; },
    refreshTheme() { renderTime(); renderDiagnostics(); },
    render(data) {
      selectionPending = false;
      const start = data.source === "rollup" ? data.start_ms : data.window_start_ms;
      const end = data.window_end_ms;
      const sameScope = ts?.model === data.model && ts?.start === start && ts?.end === end;
      if (!sameScope) {
        // Keep live points visible during a refresh only while the current model and window overlap.
        if (data.model !== ts?.model || data.range !== ts?.range || window) {
          pointData = null;
          outliers.clear();
          if (data.model !== ts?.model || data.range !== ts?.range) scatterBounds = null;
        }
        if (pointRequest) pointRequest = null;
      }
      const buckets = data.t.map((bucket) => {
        const lower = Math.max(bucket, start);
        const upper = Math.min(bucket + data.bucket_ms, end);
        return { start: lower, end: upper, x: lower + (upper - lower) / 2 };
      });
      ts = { ...data, start, end, buckets };
      renderTime();
      updatePointCoverage();
      renderDiagnostics();
      refreshPoints();
    },
  };
};
