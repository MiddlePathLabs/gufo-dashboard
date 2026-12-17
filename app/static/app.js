/* Gufo Dashboard front-end. No build step; talks only to /api/*. */
(() => {
  "use strict";

  const STATUS_MS = 3000;
  const DATA_MS = 10000;
  const FEED_MS = 3000;
  const $ = (id) => document.getElementById(id);

  const store = {
    get(k, d) { try { return localStorage.getItem("gd." + k) ?? d; } catch { return d; } },
    set(k, v) { try { localStorage.setItem("gd." + k, v); } catch { /* ignore */ } },
  };

  const state = {
    view: store.get("view", "live") === "history" ? "history" : "live",
    range: store.get("range", "24h"),
    model: null, // null = not chosen yet
    modelAutomatic: true, // follow the running setup until the user picks a filter
    filter: store.get("filter", "all"),
    chartInterval: store.get("chartInterval", "1800000") === "900000" ? "900000" : "1800000",
    insight: store.get("insight", "spec"),
    paused: false,
    status: null,
    summary: null,
    selectedId: null,
    feed: { items: [], newest: null, oldest: null, done: false, loading: false, pendingNew: 0 },
    inflightReq: 0,
    lastUpdated: null,
    refreshErrors: new Set(),
    dataGeneration: 0,
    updatingSelection: false,
    testPending: false,
    testModel: null,
    loraDrafts: {}, // per model: unsaved default scales by adapter id
    loraNotices: {},
    loraSaving: null,
    contextInfo: null,
    contextRequesting: false,
    contextError: "",
    contextChoice: null,
    sessionsChoice: null, // session count picked; null = follow the running count // size picked in the dropdown; null = follow the running size
    longRequestMinutes: [1, 5, 10, 30].includes(Number(store.get("longRequestMinutes", "5"))) ? Number(store.get("longRequestMinutes", "5")) : 5,
    configChoice: null, // model config picked; null = follow the running one
  };

  // ------------------------------------------------------------------ utils
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const isNum = (v) => typeof v === "number" && Number.isFinite(v);
  const DASH = "—";
  const nf0 = new Intl.NumberFormat(undefined, { maximumFractionDigits: 0 });
  const nf1 = new Intl.NumberFormat(undefined, { minimumFractionDigits: 1, maximumFractionDigits: 1 });
  const nf2 = new Intl.NumberFormat(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });

  const fInt = (v) => (isNum(v) ? nf0.format(v) : DASH);
  const fTps = (v) => (isNum(v) ? nf1.format(v) : DASH);
  const fPct = (v, d = 1) => (isNum(v) ? (d ? nf1 : nf0).format(v * 100) + "%" : DASH);
  function fCompact(v) {
    if (!isNum(v)) return DASH;
    const a = Math.abs(v);
    if (a >= 1e9) return nf2.format(v / 1e9) + "B";
    if (a >= 1e6) return nf2.format(v / 1e6) + "M";
    if (a >= 1e4) return nf1.format(v / 1e3) + "k";
    return nf0.format(v);
  }
  function fMs(v) {
    if (!isNum(v)) return DASH;
    if (v < 10) return nf2.format(v) + " ms";
    if (v < 1000) return nf0.format(v) + " ms";
    if (v < 60000) return nf2.format(v / 1000) + " s";
    return fDur(v);
  }
  function fDur(ms) {
    if (!isNum(ms)) return DASH;
    let s = Math.floor(ms / 1000);
    const d = Math.floor(s / 86400); s -= d * 86400;
    const h = Math.floor(s / 3600); s -= h * 3600;
    const m = Math.floor(s / 60); s -= m * 60;
    if (d) return `${d}d ${h}h`;
    if (h) return `${h}h ${m}m`;
    if (m) return `${m}m ${s}s`;
    return `${s}s`;
  }
  function fBytes(v) {
    if (!isNum(v)) return DASH;
    if (v >= 1 << 30) return nf2.format(v / (1 << 30)) + " GiB";
    if (v >= 1 << 20) return nf1.format(v / (1 << 20)) + " MiB";
    if (v >= 1 << 10) return nf1.format(v / (1 << 10)) + " KiB";
    return nf0.format(v) + " B";
  }
  const pad = (n) => String(n).padStart(2, "0");
  function fTime(ms) {
    const d = new Date(ms);
    return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }
  function fDateTime(ms) {
    const d = new Date(ms);
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${fTime(ms)}`;
  }
  function fAxisTime(ms, spanMs) {
    const d = new Date(ms);
    if (spanMs > 3 * 86400000) return `${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
    if (spanMs > 86400000) return `${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
    return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }
  const ENDPOINT_SHORT = {
    "/v1/chat/completions": "chat",
    "/v1/completions": "completions",
    "/v1/responses": "responses",
    "/v1/messages": "messages",
    "/completion": "completion",
  };

  // ------------------------------------------------------------------- fetch
  const refreshInd = $("refresh-ind");
  function renderFreshness() {
    const failed = state.refreshErrors.size > 0;
    const age = state.lastUpdated ? `Updated ${fDur(Date.now() - state.lastUpdated)} ago` : "Waiting for data";
    $("refresh-text").textContent = state.updatingSelection ? `Updating selection · ${age}` : state.paused ? `Paused · ${age}` : failed ? `Refresh failed · ${age}` : age;
    $("refresh-text").classList.toggle("warn", failed || state.paused);
    $("retry-refresh").hidden = !failed;
    refreshInd.classList.toggle("err", failed);
    refreshInd.title = failed ? "Some data could not be refreshed; displayed values may be stale." : age;
  }
  function setBusy(delta) {
    state.inflightReq += delta;
    refreshInd.classList.toggle("busy", state.inflightReq > 0);
  }
  async function api(path, opts) {
    const resource = path.split("?")[0];
    const monitored = !resource.startsWith("/api/requests/") && resource !== "/api/diagnostic-requests";
    setBusy(1);
    try {
      const r = await fetch(path, opts);
      if (!r.ok) throw new Error(`${r.status}`);
      const data = await r.json();
      if (monitored) state.refreshErrors.delete(resource);
      return data;
    } catch (e) {
      if (monitored) state.refreshErrors.add(resource);
      throw e;
    } finally {
      setBusy(-1);
      renderFreshness();
    }
  }
  function qs(extra) {
    const p = new URLSearchParams({ range: state.range, ...extra });
    if (state.model) p.set("model", state.model);
    return p.toString();
  }

  // ------------------------------------------------------------------ header
  const proxyUrl = `${location.protocol}//${location.host}/v1`;
  $("proxy-url").textContent = proxyUrl;
  document.querySelectorAll("[data-copy]").forEach((btn) => btn.addEventListener("click", async () => {
    const text = $(btn.dataset.copy).textContent;
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const ta = document.createElement("textarea");
      ta.value = text; document.body.appendChild(ta); ta.select();
      try { document.execCommand("copy"); } catch { /* ignore */ }
      ta.remove();
    }
    btn.classList.add("copied");
    setTimeout(() => btn.classList.remove("copied"), 1200);
  }));

  // Both listeners serve this page from one database: label which one this
  // is, and offer the other's URL, so :8081 and :8082 never look alike.
  let spec = null, cache = null, projection = null, loraStats = null; // insight data
  let listenerKey = "";
  function renderListener(l) {
    const key = JSON.stringify(l || {});
    if (key === listenerKey) return;
    listenerKey = key;
    const projected = !!l?.projection;
    const other = projected ? l.dashboard_port : l?.projection_port;
    document.body.classList.toggle("on-projection", projected);
    $("port-badge").hidden = !projected;
    $("proxy-kind").hidden = !l?.projection_port;
    $("proxy-kind").textContent = projected ? "Projection" : "Plain";
    $("proxy-url-wrap").title = projected
      ? "Chat completions sent here get \"projection\": true unless they set the field. Other generation endpoints are refused on this port."
      : "Point clients here instead of :8080. Requests are forwarded unchanged.";
    $("alt-url-wrap").hidden = !other;
    if (other) {
      $("alt-kind").textContent = projected ? "Plain" : "Projection";
      $("alt-url").textContent = `${location.protocol}//${location.hostname}:${other}/v1`;
      $("alt-url-wrap").classList.toggle("proj", !projected);
      $("alt-url-wrap").title = projected
        ? "The main port: requests are forwarded unchanged."
        : "The projection port: chat completions sent there get \"projection\": true. Its stats appear here too.";
    }
    // Projection controls only exist for operators who opened the port;
    // without it they would be empty for anyone who never uses projection.
    const enabled = !!l?.projection_port;
    $("test-mode-wrap").hidden = !enabled;
    $("test-mode").value = enabled && projected ? "projected" : "plain";
    for (const [box, attr, fallback] of [["insight-tabs", "tab", "spec"], ["feed-filter", "filter", "all"]]) {
      const btn = $(box).querySelector(`[data-${attr}="projection"]`);
      btn.hidden = !enabled;
      if (!enabled && btn.classList.contains("on")) $(box).querySelector(`[data-${attr}="${fallback}"]`).click();
    }
    document.title = projected ? `Gufo Dashboard · Projection :${location.port}` : "Gufo Dashboard";
    const fill = projected ? "%23c08cff" : "%236aa9ff";
    $("favicon").href = `data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E%3Crect x='1' y='9' width='3' height='6' fill='${fill}'/%3E%3Crect x='6.5' y='5' width='3' height='10' fill='${fill}'/%3E%3Crect x='12' y='1' width='3' height='14' fill='${fill}'/%3E%3C/svg%3E`;
  }

  // --------------------------------------------------------- text adapters
  // LoRA files and steering vectors a Gufo server registered at start-up,
  // next to (not instead of) the projection port.
  const adapterName = (a) => a.name ? a.name.replace(/\.gguf$/i, "") : `adapter ${a.id}`;
  const loraText = (list) => list.length ? list.map((a) => `${adapterName(a)} ×${a.scale}`).join(" + ") : "Off (stock)";
  const LORA_SOURCE = { request: "set by the request", alias: "model alias", default: "server default" };

  function loraEngines(s) {
    const engines = Object.keys(s?.per_model || {}).length ? Object.entries(s.per_model) : s?.online && s.model ? [[s.model, s]] : [];
    return engines.filter(([, e]) => e.lora_adapters?.length).map(([model, e]) => ({ model, adapters: e.lora_adapters }));
  }

  // Shown only to operators who use adapters now or have history with them.
  function syncLoraVisibility() {
    const enabled = loraEngines(state.status).length > 0 || !!state.status?.lora_aliases?.length || !!loraStats?.per_model.length;
    for (const [box, attr, fallback] of [["insight-tabs", "tab", "spec"], ["feed-filter", "filter", "all"]]) {
      const btn = $(box).querySelector(`[data-${attr}="lora"]`);
      btn.hidden = !enabled;
      if (!enabled && loraStats && btn.classList.contains("on")) $(box).querySelector(`[data-${attr}="${fallback}"]`).click();
    }
  }

  let loraKey = "";
  function renderLoraControls(s) {
    const engines = loraEngines(s);
    // Unsaved edits survive refreshes, but not a change of registered adapters.
    for (const model of Object.keys(state.loraDrafts)) {
      const ids = engines.find((e) => e.model === model)?.adapters.map((a) => String(a.id)) || [];
      if (Object.keys(state.loraDrafts[model]).some((id) => !ids.includes(id))) delete state.loraDrafts[model];
    }
    const key = JSON.stringify([engines, state.loraSaving, state.loraNotices, s.listener?.projection_port]);
    if (key === loraKey) return;
    loraKey = key;
    const box = $("lora-controls");
    const focused = box.contains(document.activeElement) ? document.activeElement.id : "";
    box.hidden = !engines.length;
    box.innerHTML = engines.map(({ model, adapters }, m) => {
      const draft = state.loraDrafts[model] || {};
      const saving = state.loraSaving === model;
      const active = adapters.some((a) => a.scale !== 0);
      return `<section data-model="${esc(model)}"><div class="context-head"><strong>Default LoRA adapters</strong><span class="muted">${engines.length > 1 ? esc(model) : active ? "On" : "Off"}</span></div>`
        + adapters.map((a) => `<div class="lora-row"><label class="lora-name" for="lora-${m}-${a.id}" title="${esc(adapterName(a))}">${esc(adapterName(a))}</label>`
          + `${a.kind === "lora" ? "" : `<span class="badge" title="Steering vector: ${esc(a.kind)}">${esc(a.kind)}</span>`}`
          + `<input id="lora-${m}-${a.id}" data-id="${a.id}" type="number" step="0.1" min="-1000" max="1000" aria-label="Default scale of ${esc(adapterName(a))}" value="${esc(draft[a.id] ?? a.scale)}"${saving ? " disabled" : ""}></div>`).join("")
        + `<div class="lora-actions"><button type="button" class="btn" data-lora="save"${saving || !Object.keys(draft).length ? " disabled" : ""}>${saving ? "Applying…" : "Apply scales"}</button>`
        + `<button type="button" class="btn" data-lora="off"${saving || !active ? " disabled" : ""}>Turn all off</button></div>`
        + `<p class="note${state.loraNotices[model] ? " warn" : ""}" role="status">${esc(state.loraNotices[model] || `Applies to every request without its own "lora" list, until Gufo restarts. 0 = off.${s.listener?.projection_port ? " On the projection port it adds to projection." : ""}`)}</p></section>`;
    }).join("");
    if (focused) $(focused)?.focus();
  }
  $("lora-controls").addEventListener("input", (event) => {
    const section = event.target.closest("[data-model]");
    if (!section || !event.target.dataset.id) return;
    (state.loraDrafts[section.dataset.model] ||= {})[event.target.dataset.id] = event.target.value;
    section.querySelector('[data-lora="save"]').disabled = false;
  });
  $("lora-controls").addEventListener("click", async (event) => {
    const action = event.target.dataset.lora;
    const model = event.target.closest("[data-model]")?.dataset.model;
    const engine = loraEngines(state.status).find((e) => e.model === model);
    if (!action || !engine || state.loraSaving) return;
    const draft = action === "off" ? {} : state.loraDrafts[model] || {};
    const scales = engine.adapters.map((a) => ({ id: a.id, scale: action === "off" ? 0 : Number(draft[a.id] ?? a.scale) }));
    if (scales.some((a) => !Number.isFinite(a.scale) || String(draft[a.id] ?? "0").trim() === "")) {
      state.loraNotices[model] = "Enter a number for every scale.";
      renderLoraControls(state.status);
      return;
    }
    state.loraSaving = model;
    delete state.loraNotices[model];
    renderLoraControls(state.status);
    try {
      const response = await fetch("/api/lora-adapters", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model, adapters: scales }),
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(body.detail || `HTTP ${response.status}`);
      delete state.loraDrafts[model];
    } catch (error) {
      state.loraNotices[model] = `Scales not applied: ${error.message}`;
    } finally {
      state.loraSaving = null;
      loraKey = "";
      await refreshStatus();
    }
  });

  // What the test panel can ask for: the defaults, stock, one adapter, or an alias.
  function testLoraChoices(s, model) {
    const adapters = loraEngines(s).find((e) => e.model === model)?.adapters || [];
    const aliases = s.listener?.projection ? [] : (s.lora_aliases || []).filter((a) => a.model === model); // main port only
    if (!adapters.length && !aliases.length) return [];
    return [
      { label: "Server default", body: {} },
      ...(adapters.length ? [{ label: "Off · stock", body: { lora: [{ id: adapters[0].id, scale: 0 }] } }] : []),
      ...adapters.map((a) => {
        const scale = a.scale || 1;
        return { label: `${adapterName(a)} ×${scale}`, body: { lora: [{ id: a.id, scale }] } };
      }),
      ...aliases.map((a) => ({ label: `Alias ${a.id}`, body: { model: a.id } })),
    ];
  }
  function renderTestLora(s) {
    const choices = testLoraChoices(s, state.testModel);
    const select = $("test-lora");
    $("test-lora-wrap").hidden = !choices.length;
    const key = JSON.stringify([state.testModel, choices.map((c) => c.label)]);
    if (select.dataset.key === key) return;
    const picked = select.selectedOptions[0]?.textContent;
    select.dataset.key = key;
    select.replaceChildren(...choices.map((c, i) => new Option(c.label, String(i))));
    select.value = String(Math.max(0, choices.findIndex((c) => c.label === picked)));
  }

  // Model scope, availability and warning thresholds share one definition per view.
  function scopedFlights(s, model) {
    return (s.in_flight?.items || []).filter((item) => !model || item.model === model);
  }

  function flightSummary(items, minutes) {
    return {
      count: items.length,
      oldest: items.length ? Math.max(...items.map((item) => item.elapsed_ms)) : null,
      longRunning: items.filter((item) => item.elapsed_ms >= minutes * 60000).length,
    };
  }

  function backendHealth(s, info) {
    const backends = s.backends || [];
    const config = info?.configs?.find((c) => c.name === info.config);
    const expected = Array.isArray(config?.models) ? config.models : [];
    const rows = backends.map((backend) => ({
      ...backend,
      label: backend.model || backend.address || `Server ${backend.id}`,
      standby: expected.length > 0 && !expected.includes(backend.model) && backend.online !== true,
    }));
    for (const model of expected) {
      if (!rows.some((row) => row.model === model)) rows.push({model, label: model, online: false, standby: false});
    }
    const checked = expected.length ? rows.filter((row) => expected.includes(row.model)) : rows;
    const ready = checked.filter((row) => row.online === true).length;
    const pending = checked.some((row) => row.online == null);
    const status = info?.switching ? "switching" : !checked.length ? (s.online ? "online" : "offline")
      : ready === checked.length ? "online" : ready ? "degraded" : pending ? "checking" : "offline";
    return {status, rows, ready, total: checked.length};
  }

  function renderAvailability(s) {
    if (state.refreshErrors?.has("/api/status")) return;
    const health = backendHealth(s, state.contextInfo);
    $("status-dot").className = "dot " + ({online: "dot-ok", degraded: "dot-warn", switching: "dot-warn", offline: "dot-bad"}[health.status] || "dot-unknown");
    $("status-text").textContent = health.status;
    $("status-text").className = health.status === "degraded" ? "warn" : health.status === "offline" ? "status-down" : "";
    $("status-text").title = health.total ? `${health.ready} of ${health.total} expected backends ready` : "";
    // With several engines serving, each model's row heads its own readings block instead.
    const serving = new Set(Object.keys(s.per_model || {}));
    $("backend-status").innerHTML = health.rows
      .filter((row) => !(serving.size > 1 && serving.has(row.model)))
      .map(backendRowHtml).join("");
  }

  // A backend row names the model (or, with none loaded, the server address) and states
  // the context and sessions it runs with, so the configuration needs no separate summary.
  function backendRowHtml(row) {
    const [label, tone] = row.online === true ? ["Ready", "ready"] : row.standby ? ["Off", "off"]
      : row.online == null ? ["Checking", "off"] : ["Unavailable", "bad"];
    const detail = row.model
      ? [modelCapacity(row.model), row.address].filter(Boolean).join(" · ")
      : row.standby ? "Not used by the loaded config" : "No model loaded";
    return `<div class="backend-row backend-${tone}"><div class="backend-name"><strong>${esc(row.label)}</strong>`
      + `${detail ? `<span>${esc(detail)}</span>` : ""}</div><span class="backend-state">${label}</span></div>`;
  }

  function modelCapacity(model) {
    const info = state.contextInfo || {};
    const contexts = info.model_contexts || {};
    const sessions = info.model_sessions || {};
    const engine = state.status?.per_model?.[model] || (state.status?.model === model ? state.status : {});
    const tokens = contexts[model] ?? (Object.keys(contexts).length ? null : info.context_tokens) ?? engine.context_length;
    const count = sessions[model] ?? (Object.keys(sessions).length ? null : info.sessions);
    return [isNum(tokens) ? `${contextLabel(tokens)} context` : "", isNum(count) ? sessionsLabel(count) : ""].filter(Boolean).join(" · ");
  }

  function renderStatus(s) {
    renderAvailability(s);
    const serving = Object.keys(s.per_model || {});
    const live = state.model ? (s.per_model?.[state.model] || (state.model === s.model && !s.backends?.some((b) => b.model === state.model && b.online !== true) ? s : {})) : s;
    $("cur-model").textContent = serving.length > 1 ? serving.join(" + ") : s.model || DASH;
    $("cur-model").title = serving.length > 1 ? serving.join(" + ") : s.model || "";
    $("gufo-version").textContent = s.gufo_version || DASH;
    if (serving.length > 1) {
      // One context per served model, in the same order as the model list.
      const contexts = state.contextInfo?.model_contexts || {};
      const tokens = serving.map((model) => contexts[model] ?? s.per_model[model]?.context_length);
      $("cur-ctx").textContent = tokens.map((t) => isNum(t) ? contextLabel(t) : DASH).join(" + ");
      $("cur-ctx").title = serving.map((model, i) => `${model}: ${isNum(tokens[i]) ? fInt(tokens[i]) : "unknown"} tokens`).join("\n");
    } else {
      $("cur-ctx").textContent = isNum(s.context_length) ? fInt(s.context_length) : DASH;
      $("cur-ctx").title = "";
    }
    $("ready-for").textContent = isNum(s.observed_ready_ms) ? fDur(s.observed_ready_ms) : DASH;
    renderListener(s.listener);
    $("live-processing").textContent = fInt(live.upstream_requests?.processing);
    $("live-queued").textContent = fInt(live.upstream_requests?.deferred);
    $("live-prompt-rate").textContent = isNum(live.gauges?.last_request_prefill_tps) ? `${fTps(live.gauges.last_request_prefill_tps)} tok/s` : DASH;
    $("live-decode-rate").textContent = isNum(live.gauges?.last_request_decode_tps) ? `${fTps(live.gauges.last_request_decode_tps)} tok/s` : DASH;
    $("live-engine-summary").hidden = serving.length > 1;
    $("live-engines").hidden = serving.length <= 1;
    const backendRows = backendHealth(s, state.contextInfo).rows;
    $("live-engines").innerHTML = serving.length > 1 ? serving.map((model) => {
      const engine = s.per_model[model];
      const rate = (value) => isNum(value) ? `${fTps(value)} tok/s` : DASH;
      const row = backendRows.find((r) => r.model === model) || {model, label: model, online: true};
      return `<section class="engine-readings">${backendRowHtml(row)}<div class="live-readings">`
        + `<div><span>Processing</span><strong>${fInt(engine.upstream_requests?.processing)}</strong></div>`
        + `<div><span>Queued</span><strong>${fInt(engine.upstream_requests?.deferred)}</strong></div>`
        + `<div><span>Prefill gauge</span><strong>${rate(engine.gauges?.last_request_prefill_tps)}</strong></div>`
        + `<div><span>Decode gauge</span><strong>${rate(engine.gauges?.last_request_decode_tps)}</strong></div></div></section>`;
    }).join("") : "";
    renderGpuLosses(s.device_losses);
    renderTestModels(s);
    renderTestLora(s);
    renderLoraControls(s);
    syncLoraVisibility();
    renderContextControls();

    const inf = s.in_flight || { count: 0, items: [] };
    const total = flightSummary(inf.items, state.longRequestMinutes);
    const flightModels = [...new Set(inf.items.map((item) => item.model || "unknown model"))];
    const oneModel = flightModels.length === 1;
    $("request-overview").innerHTML = `<span><strong>${fInt(total.count)}</strong> active</span><span><strong>${total.oldest === null ? DASH : fDur(total.oldest)}</strong> oldest</span><span class="${total.longRunning ? "warn" : ""}"><strong>${fInt(total.longRunning)}</strong> over ${state.longRequestMinutes} min</span>`
      + (oneModel ? `<span class="request-scope" title="All active requests use this model">${esc(flightModels[0])}</span>` : "");
    renderActiveList($("live-active"), inf.items, `<p class="empty">No active proxy requests.</p>`, !oneModel);
    renderActiveActivity();
    const scoped = scopedFlights(s, state.model);
    const summary = flightSummary(scoped, state.longRequestMinutes);
    setCard("inflight", fInt(summary.count), summary.oldest !== null ? `oldest ${fDur(summary.oldest)}` : "idle");
    const progress = scoped.filter((i) => i.phase === "prefill" && i.prompt_progress);
    if (progress.length) {
      const item = progress.sort((a, b) => a.started_at_ms - b.started_at_ms)[0];
      const p = item.prompt_progress;
      $("c-inflight-sub").textContent = `Prefill: ${fCompact(p.cache)} cached / ${fCompact(p.processed)} processed / ${fCompact(p.total)} total`;
    }
    if (state.insight === "gufo" || state.insight === "cache") renderInsights();
  }

  function sessionRowHtml(s) {
    const now = s.current, total = s.since_start;
    const rate = (v) => isNum(v) ? ` at ${fTps(v)} tok/s` : "";
    const phase = now ? now.phase : "idle";
    const pct = now && now.phase === "prefill" && now.prompt_tokens > 0 ? (v) => Math.min(100, (100 * v) / now.prompt_tokens) : null;
    let doing = "";
    if (now) {
      const context = isNum(now.context_used_pct) ? ` · ${now.context_used_pct < 1 ? "<1" : Math.round(now.context_used_pct)}% of context` : "";
      doing = now.phase === "generating"
        ? `${fCompact(now.generated_tokens)} generated${rate(now.decode_tps)} · ${fCompact(now.prompt_tokens)} prompt${context}`
        : `${fCompact(now.prompt_done_tokens)} of ${fCompact(now.prompt_tokens)} prompt tokens${now.cached_tokens ? ` (${fCompact(now.cached_tokens)} cached)` : ""}${rate(now.prefill_tps)}${context}`;
    }
    const bar = pct
      ? `<div class="prefill-bar" role="img" aria-label="Prompt ${Math.round(pct(now.prompt_done_tokens))}% processed"><span class="prefill-cached" style="width:${pct(now.cached_tokens).toFixed(1)}%"></span><span class="prefill-done" style="width:${Math.max(0, pct(now.prompt_done_tokens) - pct(now.cached_tokens)).toFixed(1)}%"></span></div>`
      : "";
    const used = total && (total.prompt_tokens || total.generated_tokens);
    const since = !total ? "" : used
      ? `Total: ${fCompact(total.prompt_tokens)} prompt${rate(total.prefill_tps)} · ${fCompact(total.generated_tokens)} generated${rate(total.decode_tps)}`
      : now ? "" : "Not used since Gufo started";
    return `<div class="session-row"><span class="session-id">${fInt(s.id)}</span><span class="phase-pill phase-${phase}">${phase}</span><div>`
      + (doing ? `<div class="session-now">${doing}</div>${bar}` : "")
      + (since ? `<div class="session-total">${since}</div>` : "") + `</div></div>`;
  }
  function renderSessions(engines) {
    const shown = (engines || []).filter((e) => e.sessions?.length);
    const el = $("live-sessions");
    el.hidden = !shown.length;
    el.title = "Gufo's processing sessions, for every client including those that bypass this dashboard. A session is a processing slot, not a conversation: one chat can move between them. Totals count since Gufo started and exclude prompt tokens reused from cache.";
    el.innerHTML = shown.map((e) => {
      const busy = e.sessions.filter((s) => s.current).length;
      return `<h3>Sessions${shown.length > 1 ? ` · ${esc(e.model || "unknown model")}` : ""} <span class="muted">${busy} of ${e.sessions.length} busy</span></h3>`
        + e.sessions.map(sessionRowHtml).join("");
    }).join("");
  }

  const LOSS_TEXT = { stalled: "generation stalled", context_lost: "context lost" };
  function renderGpuLosses(losses) {
    const el = $("gpu-losses");
    el.hidden = !losses?.length;
    if (el.hidden) return;
    const last = losses[0];
    el.textContent = `GPU lost ${losses.length === 1 ? "once" : `${losses.length} times`} in the last 7 days. `
      + `Last: ${fDateTime(last.ts)}${last.model ? `, ${last.model}` : ""}${LOSS_TEXT[last.detail] ? ` (${LOSS_TEXT[last.detail]})` : ""}.`;
    el.title = "Gufo stops and needs a restart when its GPU context dies or generation stalls. Requests running at that moment fail.";
  }

  // One fixed-height row per request: age, phase, a one-line prompt preview and its context.
  function activeRequestHtml(item, showModel = true) {
    const preview = Array.from(promptPreview(item.question || ""));
    const unavailable = state.status?.content_capture?.enabled === false
      ? "Prompt unavailable. Enable content capture for future requests."
      : "Prompt text is unavailable for this request.";
    const prompt = item.question
      ? `<details class="active-prompt"><summary><span class="active-prompt-preview">${esc(preview.slice(0, 160).join(""))}${preview.length > 160 ? "…" : ""}</span><span class="active-prompt-label">Hide prompt</span></summary><p>${esc(item.question)}</p>${item.question_truncated ? '<small>Prompt truncated at the capture limit.</small>' : ""}</details>`
      : `<p class="active-prompt-note">${unavailable}</p>`;
    const longRunning = item.elapsed_ms >= state.longRequestMinutes * 60000;
    const phase = ["waiting", "prefill", "generating"].includes(item.phase) ? item.phase : "waiting";
    const p = item.prompt_progress;
    const hasProgress = phase === "prefill" && p && Number.isFinite(p.total) && p.total > 0;
    const share = (v) => Number.isFinite(v) ? Math.max(0, Math.min(100, (v / p.total) * 100)) : 0;
    const cached = hasProgress ? share(p.cache) : 0;
    const bar = hasProgress
      ? `<div class="prefill-bar" role="img" aria-label="Prefill ${Math.round(share(p.processed))}% processed"><span class="prefill-cached" style="width:${cached.toFixed(1)}%"></span><span class="prefill-done" style="width:${Math.max(0, share(p.processed) - cached).toFixed(1)}%"></span></div>`
      : "";
    const meta = [
      showModel ? esc(item.model || "unknown model") : "",
      esc(ENDPOINT_SHORT[item.endpoint] || item.endpoint || ""),
      item.is_streaming ? "stream" : "",
      hasProgress ? `${fCompact(p.cache)} cached · ${fCompact(p.processed)} of ${fCompact(p.total)} processed` : "",
    ].filter(Boolean).join(" · ");
    return `<div class="active-request${longRunning ? " request-long" : ""}">`
      + `<span class="active-age"${longRunning ? ' title="Long-running"' : ""}>${fDur(item.elapsed_ms)}${longRunning ? '<span class="sr"> long-running</span>' : ""}</span>`
      + `<span class="phase-pill phase-${phase}">${phase}</span>`
      + `<div class="active-body">${prompt}${meta ? `<div class="active-meta">${meta}</div>` : ""}${bar}</div></div>`;
  }

  // Agent prompts open with markdown headings and format instructions; the preview skips
  // them so rows show what the request is about. The expanded prompt keeps the full text.
  const PROMPT_BOILERPLATE = /^(?:#{1,6}\s|[-=*_]{3,}$|(?:return|respond|reply|output|answer)\b[^.\n]{0,40}\bjson\b)/i;
  function promptPreview(text) {
    const lines = String(text).split("\n").map((line) => line.trim()).filter(Boolean);
    const useful = lines.filter((line) => !PROMPT_BOILERPLATE.test(line));
    return (useful.length ? useful : lines).join(" ").replace(/\s+/g, " ");
  }

  function renderActiveActivity() {
    const items = (state.status?.in_flight?.items || []).filter((item) =>
      (!state.model || item.model === state.model) &&
      (state.filter === "all" || (state.filter === "streaming" && item.is_streaming) ||
        (state.filter === "content" && item.question)));
    const el = $("activity-active");
    el.hidden = !items.length;
    renderActiveList(el, items, "", !state.model && new Set(items.map((item) => item.model)).size > 1);
  }

  function renderActiveList(el, items, empty = "", showModel = true) {
    // Preserve expanded prompts and keyboard focus across status refreshes.
    const expanded = new Set(Array.from(el.querySelectorAll("details[open]")).map((d) => d.closest("[data-flight-id]").dataset.flightId));
    const focused = el.contains(document.activeElement) ? document.activeElement.closest("[data-flight-id]")?.dataset.flightId : null;
    el.innerHTML = items.length ? [...items].sort((a, b) => b.elapsed_ms - a.elapsed_ms || a.id - b.id).map((item) => `<div data-flight-id="${item.id}">${activeRequestHtml(item, showModel)}</div>`).join("") : empty;
    el.querySelectorAll("[data-flight-id]").forEach((row) => {
      if (expanded.has(row.dataset.flightId)) row.querySelector("details")?.setAttribute("open", "");
      if (focused === row.dataset.flightId) row.querySelector("summary")?.focus({ preventScroll: true });
    });
  }

  // Request warning preferences
  $("long-request-minutes").value = String(state.longRequestMinutes);
  $("long-request-minutes").addEventListener("change", () => {
    state.longRequestMinutes = Number($("long-request-minutes").value);
    store.set("longRequestMinutes", String(state.longRequestMinutes));
    if (state.status) renderStatus(state.status);
  });

  // ------------------------------------------------------------------- cards
  function setCard(key, value, sub, cls) {
    const v = $("c-" + key);
    v.innerHTML = value;
    v.className = "value num" + (cls ? " " + cls : "");
    $("c-" + key + "-sub").innerHTML = sub || "&nbsp;";
  }
  const unit = (u) => `<span class="unit">${u}</span>`;

  // Shared definitions keep cards, charts and request details consistent.
  const STAT_HELP = {
    "Requests": "Completed requests recorded through this proxy in the selected range and model. Stream and vision counts can overlap. Direct Gufo traffic is excluded.",
    "In flight": "Requests currently open through this proxy, including waiting and generating requests. Oldest is the longest elapsed request. Gufo-wide processing and deferred counts are separate.",
    "Error rate": "Recorded HTTP errors (status 400 or higher) or upstream-unreachable failures divided by recorded requests. Client cancellations are counted separately.",
    "Generated tokens": "Sum of reported output tokens in the selected range. Reasoning tokens are a separately reported subset when available, not an extra total to add.",
    "Prompt tokens": "Sum of reported input tokens, including cached tokens. Cached shows the portion reused rather than newly prefilled.",
    "Weighted decode": "1000 × summed generated tokens / summed decode milliseconds, using requests with positive counts and durations. p50 is the median request rate; n shows coverage out of all requests. All-time percentiles cover retained requests only.",
    "Weighted prefill": "1000 × summed newly prefilled tokens / summed prefill milliseconds, using requests with positive counts and durations. Full cache hits have no prefill rate. p50 is the median; n shows coverage. All-time percentiles cover retained requests only.",
    "TTFT": "Time to first token: Gufo-reported when available, otherwise measured by the proxy for the first non-empty streamed text or reasoning delta. Response headers and progress events are not tokens.",
    "TTFT p50": "Median time to first token; p95 is the value at the 95th percentile. n shows requests with TTFT out of all requests; proxy indicates proxy-measured coverage. All-time percentiles cover retained requests only.",
    "Draft acceptance": "Sum of accepted speculative draft tokens divided by sum of proposed draft tokens, for requests reporting both counts. n shows reporting requests out of all requests. This is not a speedup measurement.",
    "Cache hit": "Requests reporting cache_hit=true divided by requests reporting a cache-hit result. A hit can reuse only part of a prompt. n shows reporting requests out of all requests.",
    "Drafted tokens": "Total speculative draft tokens proposed, using requests with both proposed and accepted counts.",
    "Accepted tokens": "Proposed speculative tokens accepted by the target model, using requests reporting both draft counts.",
    "Requests with draft stats": "Requests reporting both proposed and accepted draft-token counts, divided by all recorded requests for this model and range.",
    "Hits / misses": "Counts of explicit cache_hit=true and cache_hit=false results. Requests without a reported cache result are excluded.",
    "Requests with cache data": "Requests with an explicit cache-hit result, divided by all recorded requests for this model and range.",
    "Cached tokens": "Reported prompt tokens reused from cache. Aggregate totals include available counts even when no cache-hit flag was reported.",
    "Prompt composition": "Cached tokens plus newly prefilled tokens make up the reported prompt tokens. Green is cache reuse, gold is prefill work — the same colors as the timing bar. When Gufo reports no prefilled count, it is derived as prompt minus cached.",
    "Cached-token share": "Summed cached tokens divided by summed prompt tokens, using requests that report both values. This measures token reuse, not the fraction of requests that hit cache.",
    "First reply by prompt size": "Median time to first token for cache hits versus misses, compared only within the same prompt-size band so short prompts are never averaged against long ones. Each median shows n, the requests with both a cache result and a TTFT measurement behind it; n=1 is a single request. Bands without such requests are hidden.",
    "Avg restore (hits)": "Average reported cache-restore duration among cache hits with a restore timing. Missing timings are excluded.",
    "tokens_predicted_total": "Gufo's generated-token counter since the engine counter was reset, including direct and proxied traffic. The dashboard tracks resets when estimating unattributed work.",
    "Gufo requests processing": "Gufo-wide admitted requests, including cache preparation and direct traffic. This is a live count, not the configured execution-session limit.",
    "Gufo requests deferred": "Gufo-wide requests waiting for an execution session, including direct traffic. This is separate from the proxy and statistics-write queues.",
    "Last prefill tok/s (Gufo)": "Gufo's latest nonzero prompt-processing rate gauge. It can remain from an earlier request and is not a selected-range average or a live rate.",
    "Last decode tok/s (Gufo)": "Gufo's latest nonzero generation-rate gauge. It can remain from an earlier request and is not a selected-range average or a live rate.",
    "Unattributed Gufo tokens": "Reset-aware Gufo counter increases minus work recorded by the proxy since an idle baseline. Often direct traffic; cancellations and missing statistics can skew it. Hidden while requests or statistics writes are pending or below the threshold.",
    "Baseline": "Time when both proxy and upstream requests were idle and the dashboard started comparing Gufo counter increases with recorded work.",
    "Cancelled (since baseline)": "Recorded requests ending with client_cancelled in the unattributed-token comparison window. Partial or missing usage can affect that estimate.",
    "Stats dropped (queue full)": "Statistics records rejected because the dashboard writer queue was full, counted during this dashboard process. Response forwarding continues.",
    "Extraction errors": "Unexpected statistics-extraction failures counted during this dashboard process. Some requests may have incomplete metrics.",
    "Write errors": "Statistics-writer failures counted during this dashboard process. Failed writes can leave gaps in recorded history.",
    "Rows written": "Request-statistics rows successfully written during this dashboard process. This is not the number of rows in the entire database.",
    "Request ID": "Dashboard database identifier for this recorded request.",
    "Gufo request ID": "Validated request identifier supplied by Gufo, when available. Separate from the dashboard database ID.",
    "Model": "Model identifier associated with this request. Unknown means neither the request nor response supplied a usable model identifier.",
    "HTTP status": "HTTP response status returned to the client. Errors that occur after a stream starts can also appear as an error code despite status 200.",
    "Error code": "Validated upstream or proxy error identifier. Raw upstream error messages are not stored.",
    "Finish reason": "Why generation ended, such as stop, length, or client_cancelled. Responses API entries can include terminal status and incomplete reason.",
    "Streaming": "Whether this request requested a streamed response rather than one buffered response.",
    "Projection": "Whether the forwarded request set Gufo's runtime residual projection (\"projection\": true). Requests on the dashboard's projection port get it added unless they set the field themselves. Native means the projection port sent \"projection\": false because the model is uncensored in its weights (PROJECTION_NATIVE_MODELS). Unset means the server default applied.",
    "LoRA": "Text adapters (LoRA files or steering vectors) this request ran with, and who chose them: the request's own \"lora\" list, a model alias, or the server's default scales as last polled. Independent of projection.",
    "Vision / images": "Whether image inputs were detected in the request and how many image references were counted. This does not measure image tokens or prove the model accepted the images.",
    "TTFT source": "gufo means server-reported time to first token; proxy_stream means proxy-measured first non-empty streamed text or reasoning delta. Missing means no TTFT measurement was available.",
    "Prompt": "Reported total input tokens for this request, including cached tokens.",
    "Cached": "Reported input tokens reused from cache for this request.",
    "Prefilled": "Input tokens actually processed during prefill, excluding reused cached tokens.",
    "Generated": "Reported output-token count for this request, including reasoning when the upstream includes it in usage.",
    "Reasoning": "Separately reported reasoning-token count. Missing means the endpoint did not provide a count; it does not mean no reasoning occurred.",
    "Prefill tok/s": "This request's newly prefilled tokens divided by prefill seconds, or the reported rate when counts/timing are insufficient. Full cache hits have no prefill rate.",
    "Decode tok/s": "This request's generated tokens divided by decode seconds, or the reported rate when counts/timing are insufficient. Excludes queue and prefill time.",
    "Mean inter-token": "Gufo-reported average gap between generated token deliveries in milliseconds. Missing endpoints do not provide this measurement.",
    "Max inter-token": "Gufo-reported longest gap between generated token deliveries in milliseconds.",
    "Proxy TTFB": "Elapsed proxy time until upstream response headers arrive. This is time to first byte, not time to first generated token.",
    "Proxy first token": "Elapsed proxy time until the first non-empty streamed text or reasoning delta arrives, including upstream waiting and network overhead.",
    "Total duration": "Elapsed proxy time from receiving the request to completion or interruption. Includes queue, prefill, generation and transfer overhead.",
    "Drafted": "Speculative tokens proposed for this request. These are candidate tokens, not additional generated output to add to the total.",
    "Accepted": "Speculative draft tokens accepted by the target model for this request.",
    "Acceptance": "Accepted draft tokens divided by proposed draft tokens for this request. Unavailable when no positive draft count is reported.",
    "Result": "Gufo's explicit cache-hit result. HIT can represent partial prompt reuse; unavailable means no cache-hit flag was provided.",
    "Miss reason": "Gufo's explanation for an explicit cache miss. A missing reason does not imply a particular cause.",
    "Common prefix": "Tokens shared with a cache candidate, as reported by Gufo. A common prefix alone does not guarantee a usable retained checkpoint.",
    "Restore": "Gufo-reported time spent restoring cached state, in milliseconds.",
    "Restore size": "Bytes of cached state restored for this request, as reported by Gufo.",
    "Execution plan": "Gufo's reported scheduling strategy, such as serial fallback. This describes the request's execution, not cache retention.",
    "Queue": "Gufo-reported waiting time before execution, in milliseconds. Separate from prefill and decode durations.",
    "Queue depth at submit": "Gufo-reported scheduler queue depth when this request was submitted.",
    "Client queue depth": "Gufo-reported client queue depth at submission. Separate from the dashboard's statistics-write queue.",
    "Resident requests": "Gufo-reported resident-request count when this request was admitted.",
    "Logical concurrency": "Requested logical concurrency reported by Gufo. It does not guarantee simultaneous physical execution.",
    "Physical execution width": "Physical execution width reported by Gufo for this request, which can differ from logical concurrency.",
    "Prefill chunks": "Number of prompt-processing chunks reported for this request. Chunks allow prefill to be scheduled alongside other work.",
    "Context": "Configured maximum context tokens reported for the loaded model. This is a limit, not current memory usage.",
    "Context used": "Reported prompt plus generated tokens divided by the model's configured context length. This is a token estimate, not KV memory utilization.",
  };
  const LIVE_HELP = {
    engine: "Processing and queued are Gufo-wide values from /metrics. The prefill and decode gauges report the engine's latest rate and may read zero while idle. They are not selected-range averages. A dash means the engine did not provide the reading. Sessions are Gufo's processing slots, not conversations; their live readings and totals since Gufo started include traffic sent directly to Gufo and are not stored.",
    host: "CPU and RAM come from Linux /proc. AMD GPU busy, VRAM, and GTT come from /sys/class/drm when accessible to the dashboard process. Values are current snapshots and are not stored. A dash means unavailable.",
    active: "Requests currently open through this dashboard proxy. Traffic sent directly to Gufo is not listed here.",
    test: "Sends one non-streaming Chat Completions request through this dashboard proxy using the current model, or the one picked when several are serving. Projection Off sends an explicit projection:false; On sends projection:true. Either works on this page's port. With text adapters registered, LoRA picks the server's defaults, none, one adapter, or a model alias. The request appears in Activity. If Gufo requires a client API key, use your normal client instead.",
  };
  document.querySelectorAll("[data-help]").forEach((button) => button.addEventListener("click", () => {
    $("help-heading").textContent = button.closest(".panel")?.querySelector("h2")?.textContent || "Metric help";
    $("help-body").textContent = LIVE_HELP[button.dataset.help];
    $("help-dialog").showModal();
  }));

  function showView(view, { refresh = true } = {}) {
    const changed = state.view !== view;
    state.view = view;
    store.set("view", view);
    $("live-view").hidden = view !== "live";
    $("history-view").hidden = view !== "history";
    document.querySelector(".toolbar").hidden = view !== "history";
    document.querySelectorAll(".view-nav button").forEach((button) => {
      const selected = button.dataset.view === view;
      button.classList.toggle("on", selected);
      if (selected) button.setAttribute("aria-current", "page");
      else button.removeAttribute("aria-current");
    });
    if (refresh && changed && view === "history") refreshData();
    if (refresh && changed && view === "live") refreshSessions();
  }
  document.querySelectorAll(".view-nav button").forEach((button) => button.addEventListener("click", () => showView(button.dataset.view)));
  showView(state.view, { refresh: false });

  // 131072 -> "128K", 1048576 -> "1M"; sizes that are not whole K stay exact.
  function contextLabel(tokens) {
    if (!isNum(tokens) || tokens <= 0) return "Unknown";
    let size = fInt(tokens);
    if (tokens % 1048576 === 0) size = `${tokens / 1048576}M`;
    else if (tokens % 1024 === 0) size = `${tokens / 1024}K`;
    return tokens === state.contextInfo?.yarn_profile ? `${size} YaRN` : size;
  }
  const contextOption = (tokens) => {
    const label = contextLabel(tokens);
    return tokens % 1024 === 0 ? `${label} · ${fInt(tokens)} tokens` : `${label} tokens`;
  };
  const sessionsLabel = (n) => `${n} session${n === 1 ? "" : "s"}`;
  const fitVerdict = (info, tokens, sessions) => info?.fit?.[String(tokens)]?.[String(sessions)] ?? "unknown";
  const fitSuffix = { fits: "", shared: " · shared memory", refused: " · won't fit", unknown: " · not measured" };
  // The session count to restart with: the picked one, else the running one,
  // moved down to the largest that fits when the chosen context refuses it.
  function sessionsFor(info, tokens) {
    const counts = (Array.isArray(info?.session_profiles) ? info.session_profiles : []).filter((n) => isNum(n) && n > 0);
    if (!counts.length) return null;
    let pick = state.sessionsChoice ?? (counts.includes(info.sessions) ? info.sessions : counts[0]);
    if (!counts.includes(pick)) pick = counts[0];
    if (fitVerdict(info, tokens, pick) === "refused") {
      const ok = counts.filter((n) => fitVerdict(info, tokens, n) !== "refused");
      pick = ok.length ? ok[ok.length - 1] : pick;
    }
    return pick;
  }
  function fitNote(info, tokens, sessions) {
    const verdict = fitVerdict(info, tokens, sessions);
    const size = info.memory?.per_session_bytes?.[String(tokens)];
    const free = info.memory?.capacity_bytes;
    const counts = info.session_profiles || [];
    const full = counts.filter((n) => fitVerdict(info, tokens, n) === "fits");
    const ctx = contextLabel(tokens);
    const est = isNum(size) && isNum(free) ? ` (about ${fBytes(sessions * size)} of ${fBytes(free)} free)` : "";
    if (verdict === "fits") return sessions === 1 ? `One session holds the full ${ctx} context${est}.` : `Each of the ${sessions} sessions holds the full ${ctx} context${est}.`;
    if (verdict === "shared") {
      const most = full.length ? `Only ${sessionsLabel(full[full.length - 1])} fit` : "Not every session fits";
      const need = isNum(size) && isNum(free) ? ` (all at full context would need ${fBytes(sessions * size)}; ${fBytes(free)} free)` : "";
      return `${most} at full ${ctx}. With ${sessions}, sessions share their context memory: long requests may wait, or the newest may be stopped to free memory${need}.`;
    }
    if (verdict === "refused") return `${sessionsLabel(sessions)} at ${ctx} won't fit in GPU memory; Gufo would not start.`;
    return "Memory use is not measured yet; Gufo reports it after it loads.";
  }
  function renderConfigControls(info) {
    const configs = (Array.isArray(info.configs) ? info.configs : []).filter((c) => typeof c?.name === "string");
    $("config-block").hidden = !configs.length;
    const contextual = info.context_control !== false;
    $("context-block").hidden = !contextual && info.session_control !== true;
    $("context-select-wrap").hidden = !contextual;
    $("context-heading").textContent = contextual ? "Context size" : "Sessions per model";
    if (!configs.length) return contextual || info.session_control === true;
    const busy = !!info.switching || state.contextRequesting;
    const running = configs.find((c) => c.name === info.config);
    $("config-current").textContent = busy ? "Switching…" : running ? running.label : "No config running";
    const select = $("config-select");
    const key = configs.map((c) => `${c.name}=${c.label}`).join("|");
    if (select.dataset.key !== key) {
      select.dataset.key = key;
      select.replaceChildren(...configs.map((c) => new Option(c.label, c.name)));
    }
    if (!configs.some((c) => c.name === state.configChoice)) state.configChoice = null;
    const choice = state.configChoice ?? info.config ?? configs[0].name;
    select.value = choice;
    select.disabled = busy;
    $("config-apply").disabled = busy || choice === info.config;
    const models = (state.status?.backends || []).filter((backend) => backend.online === true).map((backend) => backend.model).filter(Boolean);
    $("config-models").textContent = models.length ? `Serving: ${models.join(", ")}` : "";
    return contextual || info.session_control === true;
  }

  function renderContextControls() {
    const info = state.contextInfo;
    $("context-controls").hidden = !info?.available;
    const notice = !info?.available ? state.contextError || ""
      : state.contextError || info.last_error || (info.switching || state.contextRequesting ? "Restarting Gufo…" : "");
    $("config-notice").textContent = notice;
    $("config-notice").hidden = !notice;
    if (!info?.available) return;
    const activeConfig = info.configs?.find((config) => config.name === info.config);
    const perModelSessions = Object.entries(info.model_sessions || {}).filter(([, count]) => isNum(count));
    const sessionSummary = perModelSessions.length
      ? perModelSessions.map(([model, count]) => `${model}: ${sessionsLabel(count)}`).join(" · ")
      : isNum(info.sessions) ? sessionsLabel(info.sessions) : "";
    const perModelContexts = Object.entries(info.model_contexts || {}).filter(([, tokens]) => isNum(tokens));
    const contextSummary = perModelContexts.length
      ? perModelContexts.map(([model, tokens]) => `${model}: ${contextLabel(tokens)}`).join(" · ")
      : contextLabel(info.context_tokens);
    // Per-model context and sessions show on each backend row; the summary names the config.
    $("config-summary").textContent = activeConfig?.label
      || (perModelContexts.length > 1 || perModelSessions.length > 1 ? "" : [contextSummary, sessionSummary].filter(Boolean).join(" · "));
    $("config-summary").title = activeConfig?.label || "Current settings";
    if (!renderConfigControls(info)) {
      $("context-feedback").textContent = state.contextError || info.last_error || "Loading a config stops the running servers; dashboard history remains.";
      return;
    }
    const current = info.context_tokens;
    const counts = (Array.isArray(info.session_profiles) ? info.session_profiles : []).filter((n) => isNum(n) && n > 0);
    const hasSessions = counts.length > 0 && info.session_control !== false;
    const running = sessionSummary ? ` · ${sessionSummary}` : "";
    const label = contextSummary + running;
    const engines = Object.values(state.status?.per_model || {});
    const health = backendHealth(state.status || {}, info);
    const ready = health.status === "online" && state.status?.online && (engines.length > 1
      ? engines.every((engine) => engine.online && engine.context_length === current)
      : state.status?.context_length === current);
    $("context-current").textContent = info.switching || state.contextRequesting ? "Restarting…" : health.status === "degraded" ? `${label} · degraded` : ready ? `${label} active` : current ? `${label} loading…` : "Gufo unavailable";
    $("context-feedback").textContent = state.contextError || info.last_error || (health.status === "degraded" ? `${health.ready} of ${health.total} expected models ready.` : current && !ready ? "Gufo is loading the model. Dashboard proxying will resume when ready." : "Switching reloads Gufo; dashboard history remains.");
    const profiles = (Array.isArray(info.profiles) ? info.profiles : []).filter((p) => isNum(p) && p > 0);
    const select = $("context-select");
    // Rebuild only when the advertised list changes, so polling never resets
    // an open dropdown.
    const key = `${profiles.join(",")}/${info.yarn_profile ?? ""}`;
    if (select.dataset.profiles !== key) {
      select.dataset.profiles = key;
      select.replaceChildren(...profiles.map((p) => new Option(contextOption(p), String(p))));
    }
    if (!profiles.includes(state.contextChoice)) state.contextChoice = null;
    const choice = info.context_control === false ? current : (state.contextChoice ?? (profiles.includes(current) ? current : profiles[0]));
    if (choice !== undefined) select.value = String(choice);
    const busy = !!info.switching || state.contextRequesting;
    select.disabled = busy || !profiles.length;

    $("sessions-wrap").hidden = !hasSessions;
    $("context-fit").hidden = !hasSessions || choice === undefined;
    let sessions = null;
    if (hasSessions && choice !== undefined) {
      sessions = sessionsFor(info, choice);
      const sessionsSelect = $("sessions-select");
      const verdicts = counts.map((n) => fitVerdict(info, choice, n));
      const sessionsKey = `${choice}/${counts.join(",")}/${verdicts.join(",")}`;
      if (sessionsSelect.dataset.key !== sessionsKey) {
        sessionsSelect.dataset.key = sessionsKey;
        sessionsSelect.replaceChildren(...counts.map((n, i) => {
          const option = new Option(`${n}${fitSuffix[verdicts[i]] ?? ""}`, String(n));
          option.disabled = verdicts[i] === "refused";
          return option;
        }));
      }
      sessionsSelect.value = String(sessions);
      sessionsSelect.disabled = busy;
      const fit = $("context-fit");
      fit.dataset.verdict = fitVerdict(info, choice, sessions);
      fit.textContent = health.total > 1 && fitVerdict(info, choice, sessions) === "unknown" ? "Context and sessions apply to each model. Memory fit has not been measured for this pair." : info.context_control === false ? "This session count applies to each model. Memory fit has not been measured for the pair." : fitNote(info, choice, sessions);
    }
    const same = choice === current && (!hasSessions || sessions === info.sessions);
    const refused = hasSessions && fitVerdict(info, choice, sessions) === "refused";
    $("context-apply").disabled = busy || !isNum(choice) || choice <= 0 || same || refused;
  }

  async function refreshContext() {
    try {
      state.contextInfo = await api("/api/context-profile");
      if (state.contextError === "Context control is unavailable.") state.contextError = "";
    } catch {
      state.contextInfo = { available: false };
      state.contextError = "Context control is unavailable.";
    }
    renderContextControls();
  }

  let requestedConfig = null;
  $("config-select").addEventListener("change", () => {
    state.configChoice = $("config-select").value;
    renderContextControls();
  });
  $("config-apply").addEventListener("click", () => {
    const info = state.contextInfo;
    const name = $("config-select").value;
    if (!name || name === info?.config || state.contextRequesting || info?.switching) return;
    requestedConfig = name;
    const label = (info.configs || []).find((c) => c.name === name)?.label || name;
    $("config-dialog-title").textContent = `Load ${label}?`;
    $("config-dialog").returnValue = "";
    $("config-dialog").showModal();
  });
  $("config-dialog").addEventListener("close", async () => {
    if ($("config-dialog").returnValue !== "load" || !requestedConfig) return;
    const name = requestedConfig;
    requestedConfig = null;
    state.contextRequesting = true;
    state.contextError = "";
    renderContextControls();
    try {
      const response = await fetch("/api/model-config", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ config: name }),
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(body.detail || `HTTP ${response.status}`);
      state.configChoice = null;
      await refreshStatus();
    } catch (error) {
      state.contextError = `Load failed: ${error.message}`;
    } finally {
      state.contextRequesting = false;
      await refreshContext();
    }
  });

  let requestedContext = null;
  $("context-select").addEventListener("change", () => {
    state.contextChoice = Number($("context-select").value);
    renderContextControls();
  });
  $("sessions-select").addEventListener("change", () => {
    state.sessionsChoice = Number($("sessions-select").value);
    renderContextControls();
  });
  $("context-apply").addEventListener("click", () => {
    const info = state.contextInfo;
    const value = info?.context_control === false ? info.context_tokens : Number($("context-select").value);
    const sessions = $("sessions-wrap").hidden ? null : Number($("sessions-select").value);
    if (!value || state.contextRequesting || info?.switching) return;
    if (value === info?.context_tokens && (sessions === null || sessions === info?.sessions)) return;
    if (sessions !== null && fitVerdict(info, value, sessions) === "refused") return;
    requestedContext = { value, sessions };
    const target = contextLabel(value) + (sessions === null ? "" : ` · ${sessionsLabel(sessions)}`);
    $("context-dialog-title").textContent = `Switch Gufo to ${target}?`;
    const shared = sessions !== null && fitVerdict(info, value, sessions) === "shared";
    $("context-dialog-body").textContent = (info.context_control === false ? "Both models will restart with these settings. Active requests will stop. The dashboard and its history will stay available." : "Gufo will restart and reload the model. Active requests will stop. The dashboard and its history will stay available.")
      + (shared ? " These sessions will share context memory, so long requests may wait." : "");
    $("context-dialog").returnValue = "";
    $("context-dialog").showModal();
  });
  $("context-dialog").addEventListener("close", async () => {
    if ($("context-dialog").returnValue !== "switch" || !requestedContext) return;
    const { value, sessions } = requestedContext;
    requestedContext = null;
    state.contextRequesting = true;
    state.contextError = "";
    renderContextControls();
    try {
      const response = await fetch("/api/context-profile", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(sessions === null ? { context_tokens: value } : { context_tokens: value, sessions }),
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(body.detail || `HTTP ${response.status}`);
      state.contextChoice = null;
      state.sessionsChoice = null;
      await refreshStatus();
    } catch (error) {
      state.contextError = `Switch failed: ${error.message}`;
    } finally {
      state.contextRequesting = false;
      await refreshContext();
    }
  });

  async function refreshHost() {
    try {
      const host = await api("/api/host-status");
      $("live-cpu").textContent = isNum(host.cpu_pct) ? `${fTps(host.cpu_pct)}%` : DASH;
      $("live-ram").textContent = isNum(host.memory?.used_bytes) && isNum(host.memory?.total_bytes) ? `${fBytes(host.memory.used_bytes)} / ${fBytes(host.memory.total_bytes)}` : DASH;
      $("live-gpu").textContent = isNum(host.gpu?.busy_pct) ? `${fInt(host.gpu.busy_pct)}%` : DASH;
      $("live-vram").textContent = isNum(host.gpu?.vram_used_bytes) && isNum(host.gpu?.vram_total_bytes) ? `${fBytes(host.gpu.vram_used_bytes)} / ${fBytes(host.gpu.vram_total_bytes)}` : DASH;
      $("live-gtt").textContent = isNum(host.gpu?.gtt_used_bytes) && isNum(host.gpu?.gtt_total_bytes) ? `${fBytes(host.gpu.gtt_used_bytes)} / ${fBytes(host.gpu.gtt_total_bytes)}` : DASH;
      $("host-note").textContent = host.gpu ? `AMD ${host.gpu.card} · Linux counters` : "GPU counters unavailable to this process.";
    } catch {
      $("host-note").textContent = "Host telemetry unavailable.";
    }
  }
  // Every ready model can be tested. The choice survives refreshes while that model
  // still serves; otherwise it falls back to the primary model.
  function testModels(s) {
    const serving = Object.keys(s.per_model || {});
    return serving.length ? serving : s.model ? [s.model] : [];
  }
  function renderTestModels(s) {
    const models = testModels(s);
    if (!models.includes(state.testModel)) state.testModel = models.includes(s.model) ? s.model : models[0] || null;
    const several = models.length > 1;
    const select = $("test-model-select");
    if (select.dataset.models !== models.join("\n")) {
      select.replaceChildren(...models.map((model) => new Option(model, model)));
      select.dataset.models = models.join("\n");
    }
    select.value = state.testModel || "";
    $("test-model-wrap").hidden = !several;
    $("test-model").hidden = several;
    $("test-model").textContent = state.testModel || "No model loaded";
    $("test-heading").textContent = several ? "Test a model" : "Test the current model";
    $("test-send").disabled = state.testPending || !s.online || !state.testModel;
  }
  $("test-model-select").addEventListener("change", () => {
    state.testModel = $("test-model-select").value || null;
    if (state.status) renderTestLora(state.status);
  });

  // The test panel starts collapsed; its open state is remembered per browser.
  function setTestOpen(open) {
    $("test-toggle").setAttribute("aria-expanded", String(open));
    $("test-body").hidden = !open;
    $("test-toggle").closest(".test-panel").classList.toggle("collapsed", !open);
    store.set("testOpen", open ? "1" : "0");
  }
  setTestOpen(store.get("testOpen", "0") === "1");
  $("test-toggle").addEventListener("click", () => {
    const open = $("test-toggle").getAttribute("aria-expanded") !== "true";
    setTestOpen(open);
    if (open) $("test-prompt").focus();
  });

  $("test-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const model = state.testModel;
    if (!model) return;
    const prompt = $("test-prompt").value.trim();
    if (!prompt) return;
    if (state.testPending) return;
    const projected = !$("test-mode-wrap").hidden && $("test-mode").value === "projected";
    const choice = $("test-lora-wrap").hidden ? null : testLoraChoices(state.status, model)[Number($("test-lora").value)];
    const mode = `${projected ? "projected" : "plain"}${choice ? ` · LoRA: ${choice.label}` : ""}`;
    const send = $("test-send");
    state.testPending = true;
    send.disabled = true;
    $("test-result").textContent = `Waiting for ${model} · ${mode}…`;
    try {
      const response = await fetch("/v1/chat/completions", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model, messages: [{ role: "user", content: prompt }], stream: false, max_tokens: 256, projection: projected, ...choice?.body }),
      });
      const body = await response.json();
      if (!response.ok) throw new Error(body.error?.message || body.detail || `HTTP ${response.status}`);
      const content = body.choices?.[0]?.message?.content;
      $("test-result").textContent = `${model} · ${mode} response\n\n${typeof content === "string" ? content : "Gufo returned no text response."}`;
    } catch (error) {
      $("test-result").textContent = `${model} · ${mode} test failed: ${error.message}`;
    } finally {
      state.testPending = false;
      send.disabled = !state.status?.online || !state.testModel;
      loadNewer().catch(() => {});
    }
  });
  const HELP_ALIASES = {
    "Weighted decode tok/s": "Weighted decode", "Hit rate": "Cache hit",
    "decode_tps": "Weighted decode", "prefill_tps": "Weighted prefill",
    "ttft_p50_ms": "TTFT p50", "draft_acceptance": "Draft acceptance", "cache_hit_rate": "Cache hit",
  };
  function statHelp(label) {
    return STAT_HELP[HELP_ALIASES[label] || label];
  }
  const helpTitle = (label) => `title="${esc(statHelp(label))}"`;
  const MISS_HELP = {
    no_checkpoint: "No usable retained checkpoint was found for this request.",
    prefix_changed: "The prompt prefix changed and Gufo could not reuse a suitable checkpoint.",
    input_changed: "The cache input identity changed, such as image inputs or other prompt context.",
    disabled: "Cache lookup was disabled for this request.",
    unknown: "Gufo reported a miss without a usable reason.",
  };
  const EXTRA_HELP = {
    cache_checkpoint_tokens: "Token position of the cache checkpoint reported by Gufo. This is not the number of retained checkpoints.",
    cache_snapshot_bytes: "Bytes of RAM snapshots captured for this request, not total retained cache usage.",
    cache_disk_queued_bytes: "Snapshot bytes queued for disk persistence by this request, not total disk occupancy.",
    cache_shared_bytes: "Bytes reported by Gufo for shared cached state in this request.",
    cache_snapshot_ms: "Time spent capturing cache snapshots for this request, in milliseconds.",
    cache_disk_enqueue_ms: "Time spent queuing disk-cache persistence for this request, in milliseconds.",
    cache_disk_hit: "Whether this request reused a checkpoint from the persistent disk cache.",
    cache_shared_prefix_snapshots: "Shared-prefix snapshots captured for this request, not the number of conversations in cache.",
    cache_shared_prefix_bytes: "Bytes captured for shared-prefix snapshots in this request.",
    cache_shared_prefix_ms: "Time spent capturing shared-prefix snapshots for this request, in milliseconds.",
    cache_shared_prefix_failures: "Shared-prefix snapshot capture failures reported for this request.",
    active_decode_prefill_chunks: "Prefill chunks processed while decode work was active, as reported by Gufo.",
    max_prefill_chunk_tokens: "Largest prompt-processing chunk for this request, measured in tokens.",
  };
  function extraHelp(key, value) {
    if (EXTRA_HELP[key]) return EXTRA_HELP[key];
    const units = typeof value === "boolean" ? "Boolean flag." : /bytes$/.test(key) ? "Measured in bytes." : /_ms$/.test(key) ? "Measured in milliseconds." : "Numeric value.";
    return `Additional per-request usage.gufo field: ${key}. ${units} Its detailed meaning is not defined by this dashboard.`;
  }
  const CARD_HELP = { inflight: "In flight", decode: "Weighted decode", prefill: "Weighted prefill", ttft: "TTFT p50", errors: "Error rate", requests: "Requests", gen: "Generated tokens", prompt: "Prompt tokens", cache: "Cache hit", draft: "Draft acceptance" };
  document.querySelectorAll("[data-card]").forEach((el) => { el.title = statHelp(CARD_HELP[el.dataset.card]) + " A dash means unavailable, not zero. Performance and efficiency rates require a selected model."; });
  for (const card of document.querySelectorAll(".card:not(button)[data-card]")) {
    const label = CARD_HELP[card.dataset.card];
    const button = document.createElement("button");
    button.type = "button";
    button.className = "help-btn card-help";
    button.textContent = "?";
    button.setAttribute("aria-label", `About ${label}`);
    button.addEventListener("click", () => {
      $("help-heading").textContent = label;
      $("help-body").textContent = statHelp(label);
      $("help-dialog").showModal();
    });
    card.append(button);
  }
  for (const [selector, title, help] of [
    [".telemetry-panel .chart-controls", "Request telemetry", "Traffic charts count requests completed through the dashboard. Empty intervals are idle. Dashes mark missing measurements. An outlined diamond at the baseline marks too few samples for p95. Hover or use the arrow keys for values and counts. Use Focus to enlarge a chart, zoom in, or inspect a sampled request."],
    [".perf-legend", "Performance heatmap", "Each cell covers one interval. Rates and TTFT are shaded by that row’s measured range. Percentages use 0 to 100%. Brighter means higher. Decode and prefill use weighted rates. Hatched cells had requests without a measurement. Empty cells were idle."],
  ]) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "help-btn";
    button.textContent = "?";
    button.setAttribute("aria-label", `About ${title}`);
    button.addEventListener("click", () => {
      $("help-heading").textContent = title;
      $("help-body").textContent = help;
      $("help-dialog").showModal();
    });
    document.querySelector(selector).append(button);
  }
  $("cur-ctx").parentElement.title = statHelp("Context");
  $("cur-model").parentElement.title = "Models currently served by Gufo. Selected-range statistics can also include previously loaded models.";
  $("gufo-version").parentElement.title = "Version of the running Gufo runtime image, read from the image label by the host cache observer. A dash means the observer is not configured or its state file is unavailable.";
  $("status-text").title = "Online means the latest Gufo readiness poll succeeded. Offline means Gufo was not ready or the poll failed.";
  $("refresh-text").title = "Age of the latest successful refresh. Pausing affects dashboard refreshes, not Gufo inference or request recording.";
  $("capture-status").title = "Whether future proxied questions and visible answers are captured, with the configured retention in days. Numeric metrics are recorded separately.";
  $("c-inflight-sub").title = "Oldest is elapsed time for the longest open proxy request. During prefill, cached / processed / total are token counts from the oldest matching progress event; processed includes cached tokens. Progress is transient and requires the client to request it.";
  const feedHelp = ["Request completion time, or event time for lifecycle entries.", "API endpoint and request flags. Selecting a row opens its measurements.", "Reported prompt tokens → generated tokens. Prompt counts include cached tokens.", statHelp("Decode tok/s"), statHelp("Total duration"), statHelp("HTTP status")];
  document.querySelectorAll(".feed-head > span").forEach((el, i) => { el.title = feedHelp[i]; });

  function pctLabel(s) {
    if (state.range !== "all" || !s.percentile_window_start_ms) return "";
    const days = Math.max(1, Math.ceil((Date.now() - s.percentile_window_start_ms) / 86400000));
    return ` (last ${days}d)`;
  }

  function renderCards(s) {
    setCard("requests", fInt(s.requests), `${fInt(s.streaming)} stream · ${fInt(s.vision)} vision`);
    setCard("errors", s.requests ? fPct(s.error_rate) : DASH, `${fInt(s.errors)} errors · ${fInt(s.cancelled)} cancelled`);
    setCard("gen", fCompact(s.generated_tokens), `reasoning ${fCompact(s.reasoning_tokens)}`);
    setCard("prompt", fCompact(s.prompt_tokens), `cached ${fCompact(s.cached_tokens)}`);

    $("model-hint").hidden = !!state.model;
    if (!state.model) {
      $("c-ttft").parentElement.querySelector(".label").textContent = "TTFT p50";
      for (const k of ["decode", "prefill", "ttft", "cache", "draft"]) setCard(k, DASH, "", "na");
      return;
    }
    const pl = pctLabel(s);
    const cov = (n, of) => (isNum(n) && isNum(of) ? ` · n=${fInt(n)}/${fInt(of)}` : "");
    setCard("decode", isNum(s.decode_tps_weighted) ? fTps(s.decode_tps_weighted) + unit("tok/s") : DASH,
      isNum(s.decode_tps_p50) ? `p50 ${fTps(s.decode_tps_p50)}${pl}${cov(s.decode_n, s.requests)}` : `no decode data${cov(s.decode_n, s.requests)}`,
      isNum(s.decode_tps_weighted) ? "" : "na");
    setCard("prefill", isNum(s.prefill_tps_weighted) ? fTps(s.prefill_tps_weighted) + unit("tok/s") : DASH,
      isNum(s.prefill_tps_p50) ? `p50 ${fTps(s.prefill_tps_p50)}${pl}${cov(s.prefill_n, s.requests)}` : `no prefill data${cov(s.prefill_n, s.requests)}`,
      isNum(s.prefill_tps_weighted) ? "" : "na");
    const tailMinimum = gufoChartModel.tailSamples.ttft_p95_ms;
    let ttftSub = s.ttft_n >= tailMinimum ? `p95 ${fMs(s.ttft_p95_ms)}${pl}`
      : s.ttft_n ? `p95 needs ${tailMinimum} samples` : "no TTFT data";
    ttftSub += cov(s.ttft_n, s.requests);
    if (s.ttft_proxy_stream_n && s.ttft_proxy_stream_n < s.ttft_n) ttftSub += ` · ${fPct(s.ttft_proxy_stream_n / s.ttft_n, 0)} proxy`;
    else if (s.ttft_proxy_stream_n && s.ttft_proxy_stream_n === s.ttft_n) ttftSub += " · proxy-measured";
    $("c-ttft").parentElement.querySelector(".label").textContent = "TTFT p50" + pl;
    setCard("ttft", fMs(s.ttft_p50_ms), ttftSub, isNum(s.ttft_p50_ms) ? "" : "na");
    setCard("cache", fPct(s.cache_hit_rate),
      s.cache_known_n ? `${fInt(s.cache_hits)} hits${cov(s.cache_known_n, s.requests)}` : `no cache data${cov(s.cache_known_n, s.requests)}`,
      isNum(s.cache_hit_rate) ? "" : "na");
    setCard("draft", fPct(s.draft_acceptance),
      s.draft_tokens ? `${fCompact(s.draft_accepted)}/${fCompact(s.draft_tokens)}${cov(s.draft_requests, s.requests)}` : `no draft data${cov(s.draft_requests, s.requests)}`,
      isNum(s.draft_acceptance) ? "" : "na");
  }

  // ------------------------------------------------------------------ charts
  const css = getComputedStyle(document.documentElement);
  const cv = (n) => css.getPropertyValue(n).trim();
  const SERIES = [cv("--accent"), cv("--series-2"), cv("--series-3"), cv("--warn"), cv("--ok")];
  Chart.defaults.color = cv("--muted");
  Chart.defaults.font.family = cv("--sans");
  Chart.defaults.font.size = 11;
  Chart.defaults.set("scale.ticks", { font: { family: cv("--mono") } });
  Chart.defaults.borderColor = cv("--chart-grid");
  Chart.defaults.animation = false;

  let lastSpan = 3600000;
  let lastTs = null;
  const observability = createObservability({
    api, store, esc, isNum, fInt, fCompact, fPct, fTps, fMs, fBytes, fAxisTime, fDateTime,
    cv, colors: SERIES,
    onWindow({ zoom, reveal, reload = true }) {
      if (zoom) resetData();
      if (reload) resetFeed();
      if (zoom) refreshData();
      if (reveal) {
        document.querySelector(".feed").scrollIntoView({ block: "start" });
        feedList.focus({ preventScroll: true });
      }
    },
    onRequest(id, flags, origin) {
      select(id, flags, origin);
      $("close-detail").focus({ preventScroll: true });
      $("detail").scrollIntoView({ block: "nearest" });
    },
  });

  const PERFORMANCE_METRICS = {
    decode_tps: { label: "Decode", fmt: (v) => `${fTps(v)} tok/s`, num: fCompact, unit: "tok/s" },
    prefill_tps: { label: "Prefill", fmt: (v) => `${fTps(v)} tok/s`, num: fCompact, unit: "tok/s" },
    ttft_p50_ms: { label: "TTFT p50", fmt: fMs },
    draft_acceptance: { label: "Draft acceptance", fmt: fPct, num: (v) => String(Math.round(v * 100)), unit: "%", fixed: true },
    cache_hit_rate: { label: "Cache hit rate", fmt: fPct, num: (v) => String(Math.round(v * 100)), unit: "%", fixed: true },
  };
  // "43–92 tok/s"; TTFT units vary (ms vs s) so each end keeps its own.
  function perfRange(metric, lo, hi) {
    if (!metric.unit) return lo === hi ? metric.fmt(hi) : `${metric.fmt(lo)}–${metric.fmt(hi)}`;
    const sep = metric.unit === "%" ? "" : " ";
    return lo === hi ? `${metric.num(hi)}${sep}${metric.unit}` : `${metric.num(lo)}–${metric.num(hi)}${sep}${metric.unit}`;
  }

  const themeToggle = $("theme-toggle");
  function renderThemeToggle() {
    const light = document.documentElement.dataset.theme === "light";
    themeToggle.textContent = light ? "Dark mode" : "Light mode";
    themeToggle.setAttribute("aria-label", `Switch to ${light ? "dark" : "light"} mode`);
  }
  function refreshChartTheme() {
    Chart.defaults.color = cv("--muted");
    Chart.defaults.borderColor = cv("--chart-grid");
    ["--accent", "--series-2", "--series-3", "--warn", "--ok"].forEach((token, i) => { SERIES[i] = cv(token); });
    observability.refreshTheme();
    renderPerformance();
  }
  themeToggle.addEventListener("click", () => {
    const theme = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    document.documentElement.dataset.theme = theme;
    store.set("theme", theme);
    renderThemeToggle();
    refreshChartTheme();
  });
  renderThemeToggle();

  function renderCharts(ts) {
    observability.render(ts);
    const startMs = ts.source === "rollup" ? ts.start_ms : ts.window_start_ms;
    const endMs = ts.window_end_ms;
    const buckets = ts.t.map((bucket) => ({
      start: Math.max(startMs, bucket),
      end: Math.min(bucket + ts.bucket_ms, endMs),
    }));
    lastTs = { ...ts, start_ms: startMs, end_ms: endMs, buckets };
    lastSpan = endMs - startMs;
    const minutes = ts.bucket_ms / 60000;
    const interval = minutes % 1440 === 0 ? `${minutes / 1440} d` :
      minutes % 60 === 0 ? `${minutes / 60} h` : minutes >= 1 ? `${minutes} min` : `${ts.bucket_ms / 1000} s`;
    $("chart-interval-caption").textContent = `${interval} intervals`;
    renderPerformance();
  }
  // Performance heatmap: one row per metric (per model when several), one
  // cell per interval, shaded against that row's own 0..max scale. Sparse
  // traffic leaves most intervals empty, which bars and lines both draw
  // badly; cells keep "idle" and "requests but no metric" visibly distinct.
  const perfGrid = $("perf-grid");
  const perfTip = $("perf-tip");
  let perfRows = [];
  let perfHover = -1;
  function cellShade(color, t) {
    return `color-mix(in srgb, ${color} ${Math.round(18 + 82 * Math.max(0, Math.min(1, t)))}%, transparent)`;
  }
  function renderPerformance() {
    if (!lastTs || $("heatmap-diagnostic").hidden || !$("heatmap-diagnostic").open) return;
    const names = Object.keys(lastTs.per_model).sort();
    const many = names.length > 1;
    const { buckets } = lastTs;
    perfRows = [];
    const summary = [];
    const totalMs = lastTs.end_ms - lastTs.start_ms || 1;
    const rowEls = Object.entries(PERFORMANCE_METRICS).map(([key, metric]) => {
      const group = names.map((name, i) => ({
        key, metric, name,
        values: lastTs.per_model[name][key] || [],
        requests: many ? (lastTs.per_model[name].requests || []) : lastTs.requests,
        color: many ? SERIES[i % SERIES.length] : SERIES[0],
      }));
      perfRows.push(...group);
      // One scale per metric, shared by every model's sub-row. Percentages
      // shade on a fixed 0–100%; rates and latency on the measured range so
      // variation is visible.
      const measured = group.flatMap((r) => r.values.filter(isNum));
      const lo = measured.length ? Math.min(...measured) : null;
      const hi = measured.length ? Math.max(...measured) : null;
      const [d0, d1] = metric.fixed ? [0, 1] : [lo, hi];
      const el = document.createElement("div");
      el.className = "perf-row";
      const label = document.createElement("div");
      label.className = "perf-label";
      const range = document.createElement("small");
      range.textContent = measured.length ? perfRange(metric, lo, hi) : "No data";
      summary.push(`${metric.label}: ${range.textContent}.`);
      label.append(metric.label, range);
      const stack = document.createElement("div");
      stack.className = "perf-stack";
      for (const row of group) {
        const cells = document.createElement("div");
        cells.className = "perf-cells";
        if (many) cells.title = row.name;
        buckets.forEach(({ start, end }, j) => {
          const cell = document.createElement("span");
          cell.style.flexGrow = (end - start) / totalMs * 1000;
          const v = row.values[j];
          if (isNum(v)) cell.style.background = cellShade(row.color, d1 > d0 ? (v - d0) / (d1 - d0) : 1);
          else cell.dataset.cell = row.requests[j] ? "missing" : "idle";
          cells.append(cell);
        });
        stack.append(cells);
      }
      el.append(label, stack);
      return el;
    });
    const axis = document.createElement("div");
    axis.className = "perf-row perf-axis";
    const ticks = document.createElement("div");
    ticks.className = "perf-ticks";
    const n = Math.max(1, Math.min(4, Math.floor((perfGrid.clientWidth - 126) / 80)));
    for (let k = 0; k <= n; k++) {
      const tick = document.createElement("span");
      tick.style.left = `${(k / n) * 100}%`;
      tick.dataset.edge = k === 0 ? "start" : k === n ? "end" : "";
      tick.textContent = fAxisTime(lastTs.start_ms + (totalMs * k) / n, lastSpan);
      ticks.append(tick);
    }
    const cursor = document.createElement("div");
    cursor.className = "perf-cursor";
    cursor.id = "perf-cursor";
    axis.append(document.createElement("div"), ticks);
    perfGrid.replaceChildren(...rowEls, axis, cursor);
    perfHover = -1;
    perfTip.hidden = true;
    cursor.hidden = true;

    let measured = 0, missing = 0, idle = 0;
    buckets.forEach((_, j) => {
      if (!lastTs.requests[j]) idle++;
      else if (perfRows.some((r) => isNum(r.values[j]))) measured++;
      else missing++;
    });
    $("perf-summary").textContent = summary.join(" ")
      + ` Intervals: ${fInt(measured)} measured, ${fInt(missing)} with requests but no metric, ${fInt(idle)} idle.`;
    $("perf-models").innerHTML = many
      ? names.map((name, i) => `<span class="legend-key" title="${esc(name)}"><i class="sw" aria-hidden="true" style="background:${SERIES[i % SERIES.length]}"></i>${esc(name.length > 18 ? name.slice(0, 17) + "…" : name)}</span>`).join("")
      : "";
  }
  $("heatmap-diagnostic").addEventListener("toggle", renderPerformance);
  $("chart-mode").addEventListener("click", renderPerformance);
  function perfIndexAt(clientX) {
    const cells = perfGrid.querySelector(".perf-cells");
    if (!cells || !lastTs) return -1;
    const kids = cells.children;
    for (let j = 0; j < kids.length; j++) {
      const r = kids[j].getBoundingClientRect();
      if (clientX >= r.left && clientX < r.right) return j;
    }
    return -1;
  }
  perfGrid.addEventListener("pointermove", (e) => {
    const j = perfIndexAt(e.clientX);
    const cursor = $("perf-cursor");
    if (j < 0) { perfTip.hidden = true; if (cursor) cursor.hidden = true; perfHover = -1; return; }
    const gridBox = perfGrid.getBoundingClientRect();
    const cellBox = perfGrid.querySelector(".perf-cells").children[j].getBoundingClientRect();
    cursor.hidden = false;
    cursor.style.left = `${cellBox.left - gridBox.left}px`;
    cursor.style.width = `${Math.max(2, cellBox.width)}px`;
    if (j !== perfHover) {
      perfHover = j;
      const { start, end } = lastTs.buckets[j];
      const reqs = lastTs.requests[j];
      const many = perfRows.some((r) => r.name !== perfRows[0].name);
      const lines = perfRows.map((r) => {
        const v = r.values[j];
        const name = many ? `${esc(r.name.length > 18 ? r.name.slice(0, 17) + "…" : r.name)} · ` : "";
        return `<div><span>${name}${esc(r.metric.label)}</span><b>${isNum(v) ? esc(r.metric.fmt(v)) : DASH}</b></div>`;
      }).join("");
      perfTip.innerHTML = `<div class="perf-tip-h">${esc(fDateTime(start))}<br><span>to ${esc(fDateTime(end))} · ${reqs ? `${fInt(reqs)} req` : "idle"}</span></div>${lines}`;
    }
    perfTip.hidden = false;
    const host = perfGrid.parentElement.getBoundingClientRect();
    const tipW = perfTip.offsetWidth;
    let x = e.clientX - host.left + 14;
    if (x + tipW > host.width) x = e.clientX - host.left - tipW - 14;
    perfTip.style.left = `${Math.max(0, x)}px`;
    perfTip.style.top = `${Math.max(0, e.clientY - host.top - 20)}px`;
  });
  perfGrid.addEventListener("pointerleave", () => {
    perfTip.hidden = true;
    const cursor = $("perf-cursor");
    if (cursor) cursor.hidden = true;
    perfHover = -1;
  });

  function setupTabs(containerId, attr, key, onChange) {
    const box = $(containerId);
    const isTablist = box.getAttribute("role") === "tablist";
    const panel = isTablist ? $("insight-body") : null;
    if (panel) { panel.id ||= `${containerId}-panel`; panel.setAttribute("role", "tabpanel"); }
    const sync = () => box.querySelectorAll("button").forEach((b) => {
      const on = b.dataset[attr] === state[key];
      b.classList.toggle("on", on);
      b.setAttribute(isTablist ? "aria-selected" : "aria-pressed", String(on));
      if (isTablist) {
        b.tabIndex = on ? 0 : -1;
        b.id ||= `${containerId}-${b.dataset[attr]}`;
        if (panel) {
          b.setAttribute("aria-controls", panel.id);
          if (on) panel.setAttribute("aria-labelledby", b.id);
        }
      }
    });
    if (isTablist) box.addEventListener("keydown", (e) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
      const buttons = [...box.querySelectorAll("button")].filter((b) => !b.hidden);
      const index = buttons.indexOf(document.activeElement);
      if (index < 0) return;
      e.preventDefault();
      const next = e.key === "Home" ? 0 : e.key === "End" ? buttons.length - 1 : (index + (e.key === "ArrowRight" ? 1 : -1) + buttons.length) % buttons.length;
      buttons[next].focus(); buttons[next].click();
    });
    box.addEventListener("click", (e) => {
      const b = e.target.closest("button");
      if (!b) return;
      state[key] = b.dataset[attr];
      store.set(key, state[key]);
      sync();
      onChange();
    });
    sync();
  }
  $("chart-interval").value = state.chartInterval;
  $("chart-interval").addEventListener("change", (event) => {
    state.chartInterval = event.target.value;
    store.set("chartInterval", state.chartInterval);
    refreshData();
  });

  // ---------------------------------------------------------------- insights
  function kvRows(rows) {
    return `<table class="kvt">${rows.map(([k, v, title]) => {
      const help = title || statHelp(k);
      return `<tr${help ? ` title="${esc(help + " A dash means unavailable, not zero.")}"` : ""}><th>${esc(k)}</th><td>${v}</td></tr>`;
    }).join("")}</table>`;
  }
  function modelHead(name, many) {
    return many ? `<div class="model-h" title="${esc(name)}">${esc(name || "(unknown model)")}</div>` : "";
  }
  function bandTable(m) {
    // Like-for-like: hit and miss medians only ever share a row when the
    // prompts behind them are in the same size band.
    const bands = (m.ttft_bands || []).filter((b) => isNum(b.hit_ms) || isNum(b.miss_ms));
    if (!bands.length) return "";
    const cell = (ms, n) => (isNum(ms) ? `${fMs(ms)} <span class="bn">(${fInt(n)})</span>` : DASH);
    return `<h3 class="insight-subhead" ${helpTitle("First reply by prompt size")}>FIRST REPLY BY PROMPT SIZE</h3>`
      + `<table class="bands"><thead><tr><th scope="col">prompt</th><th scope="col" ${helpTitle("Result")}>hit TTFT</th><th scope="col" title="${esc(statHelp("TTFT"))} Cache-miss medians for the same band.">miss TTFT</th></tr></thead><tbody>`
      + bands.map((b) => `<tr><td>${esc(b.label)}</td><td class="hit" ${helpTitle("Result")}>${cell(b.hit_ms, b.hit_n)}</td><td class="miss">${cell(b.miss_ms, b.miss_n)}</td></tr>`).join("")
      + `</tbody></table><p class="note" ${helpTitle("First reply by prompt size")}>Like for like within a band; n shows the requests behind each median.</p>`;
  }
  function cachePressureView() {
    const p = state.status?.cache_pressure;
    const heading = '<h3 class="insight-subhead">CURRENT GUFO EXECUTION AND CACHE</h3>';
    if (!p?.available) return heading + '<p class="note">Cache diagnostics unavailable' + (p?.status === "stale" ? " (observer stale)." : ".") + '</p>';
    const bytes = (n) => isNum(n) ? `${(n / (1024 ** 3)).toFixed(2)} GiB` : DASH;
    const rows = [
      ["Server", esc(p.model || "not watched by this dashboard"), "The Gufo server these cache diagnostics describe. With several running, the observer's auto mode reads the most recently started one."],
      ["RAM cache in use", bytes(p.ram_last_retained_bytes), "RAM cache size at Gufo's latest logged cache change, not a live reading. A dash means no change in the retained log window."],
      ["RAM cache budget", bytes(p.ram_capacity_bytes), "Configured RAM snapshot byte budget, not current usage or total server memory. Without --cache-ram-bytes it equals the automatic budget; Gufo 0.7.0 lets an explicit --cache-ram-bytes exceed the automatic budget."],
      ["Automatic RAM budget", bytes(p.ram_automatic_bytes), "The RAM budget Gufo sizes on its own: half of free RAM, at most 32 GiB. An explicit --cache-ram-bytes may exceed it, up to the maximum budget. Unavailable on state files from older observers."],
      ["Maximum RAM budget", bytes(p.ram_max_bytes), "The largest explicit --cache-ram-bytes Gufo 0.7.0 accepts: free RAM minus 4 GiB. Unavailable on state files from older observers."],
      ["Backing committed", bytes(p.backing_committed_bytes), "Host memory committed to Gufo's component cache. Reported by component-cache-v1 servers (Gufo 0.13+); a dash means an older server or a window that no longer holds the startup line."],
      ["Backing pinned long-term", bytes(p.backing_pinned_bytes), "The committed share pinned for the cache's lifetime rather than reclaimable under pressure. Reported by component-cache-v1 servers (Gufo 0.13+)."],
      ["RAM checkpoint limit", fInt(p.snapshot_entry_limit), "Maximum retained RAM checkpoint records. Gufo 0.5 allows 128 independently of execution sessions. One conversation can use several records; the byte budget can fill first."],
      ["Retained RAM checkpoints", "Unavailable", "Gufo does not report the current number of retained RAM checkpoints. The checkpoint limit is capacity, not occupancy."],
      ["Observed RAM evictions", fInt(p.ram_entry_evictions), "Checkpoints removed because the RAM cache reached its entry or byte limit, counted within retained logs. Servers before Gufo 0.13 do not log byte-limit removals."],
      ["RAM captures skipped", fInt(p.ram_skipped), "RAM snapshot captures reported as skipped within retained logs, for example because an entry or byte limit prevented capture. This is not a request failure count."],
      ["Disk cache budget", bytes(p.disk_capacity_bytes), "Maximum retained disk-cache bytes when disk caching is configured. This is a budget, not current disk usage. Missing diagnostics remain unavailable."],
      ["Retained disk checkpoints", "Unavailable", "Gufo does not report the current number of stored disk checkpoints. Eviction logs cannot reconstruct that count."],
      ["Observed disk evictions", fInt(p.disk_lru_evictions), "Disk checkpoints removed to make room for newer ones, to fit the metadata allowance, or for age. Counts cover retained logs."],
      ["Disk captures skipped", fInt(p.disk_skipped), "Allowlisted disk-cache skip events counted within retained logs. The observer currently excludes Gufo 0.5 min_step skips, which avoid saving checkpoints that barely advance a stored prefix."],
      ["Gufo version", esc(p.gufo_version || "unknown"), "Runtime image version read by the host cache observer. A version alone does not prove a metric is available."],
      ["Log level", esc(p.log_level || "unknown"), "Gufo log verbosity. Info or debug exposes startup capacities and disk LRU events; warn or error hides some diagnostics."],
      ["Log window starts", isNum(p.window_start_ms) ? esc(fDateTime(p.window_start_ms)) : DASH, "Earliest timestamp in the observer's retained log window. Event counts cover this window, not all-time history; log rotation or the tail limit can shorten it." + (p.config_source === "carried" ? " The startup config line scrolled out of this window; capacities are reused from the previous snapshot." : "")],
    ];
    const events = (p.events || []).slice(-5).reverse().map((e) => [
      `${fDateTime(e.ts_ms)} · ${e.tier === "ram" ? "RAM" : "Disk"}`,
      esc(`${e.action} · ${e.reason}`),
      `Observed ${e.tier === "ram" ? "RAM" : "disk"} cache ${e.action} event at this timestamp. Reason: ${e.reason}. Events cover the retained log window, not all-time history.`,
    ]);
    return heading + '<h3 class="insight-subhead">EXECUTION</h3>'
      + kvRows([["Execution sessions", fInt(p.sessions), "Preallocated execution sessions configured by --sessions. This limits execution capacity; it does not set the number of remembered conversations or retained checkpoints."]])
      + '<h3 class="insight-subhead">CONVERSATION CACHE</h3>' + kvRows(rows)
      + '<p class="note">Execution sessions and cache retention have separate limits. One conversation can retain multiple checkpoints. Budgets and checkpoint limits show capacity; retained checkpoint counts are unavailable. Eviction counts cover retained logs, not all time. Missing values are unavailable.</p>'
      + (p.log_level === "warn" || p.log_level === "error" ? '<p class="note warn">Restricted log level hides capacity startup lines and disk LRU events. Use info or debug for coverage.</p>' : '')
      + (events.length ? '<h3 class="insight-subhead">RECENT CACHE PRESSURE EVENTS</h3>' + kvRows(events) : '');
  }

  const compareRows = (cacheHelp) => [
    ["Requests", (b) => fInt(b.requests), "Recorded requests in the selected range."],
    ["Error rate", (b) => fPct(b.error_rate), "Share of requests with an HTTP error or error code."],
    ["Weighted decode tok/s", (b) => fTps(b.decode_tps_weighted), statHelp("Weighted decode tok/s")],
    ["Decode tok/s p50", (b) => fTps(b.decode_tps_p50), "Median of per-request decode rates."],
    ["Weighted prefill tok/s", (b) => fTps(b.prefill_tps_weighted), "1000 × summed prefilled tokens / summed prefill milliseconds."],
    ["TTFT p50", (b) => fMs(b.ttft_p50_ms), statHelp("TTFT")],
    ["Draft acceptance", (b) => fPct(b.draft_acceptance), "Σ accepted / Σ drafted tokens."],
    ["Cache hit rate", (b) => fPct(b.cache_hit_rate), cacheHelp],
    ["Avg generated tokens", (b) => fTps(b.generated_avg), "Generated tokens per request, including reasoning."],
  ];

  function projectionView() {
    if (!projection) return "";
    const port = state.status?.listener?.projection_port;
    const list = projection.per_model.filter((m) => m.projected);
    if (!list.length) {
      return `<p class="note">No projected requests in this range.${port ? ` Send chat completions to <code>${esc(`${location.protocol}//${location.hostname}:${port}/v1`)}</code> to compare.` : " Set PROJECTION_PORT to open a projection port."}</p>`;
    }
    const rows = compareRows("Hits / requests with cache data. Gufo keeps projected and plain prompt caches apart, so a prompt cached in one state misses in the other.");
    const cell = (b, f) => (b ? f(b) : DASH);
    return list.map((m) => modelHead(m.model, list.length > 1)
      + `<table class="bands compare"><thead><tr><th scope="col"></th><th scope="col">plain</th><th scope="col" class="proj">projected</th></tr></thead><tbody>`
      + rows.map(([k, f, help]) => `<tr title="${esc(help + " A dash means unavailable, not zero.")}"><td>${esc(k)}</td><td>${cell(m.plain, f)}</td><td class="proj">${cell(m.projected, f)}</td></tr>`).join("")
      + `</tbody></table>`).join("")
      + `<p class="note">Projected = the forwarded body set "projection": true (the projection port adds it); plain = unset or false. Both ports record into these stats; the cards and charts above combine them. Requests with a text adapter are left out here; see LoRA.${state.range === "all" ? " All time covers retained rows only." : ""}</p>`;
  }
  function loraView() {
    if (!loraStats) return "";
    const list = loraStats.per_model;
    if (!list.length) return `<p class="note">No requests ran with a text adapter in this range. Send <code>"lora": [{"id": 0, "scale": 1}]</code>, name a model alias, or set default scales in Live operations.</p>`;
    const rows = compareRows("Hits / requests with cache data. Gufo keeps a separate prompt cache per adapter selection, so a prompt cached under one misses under another.");
    const name = (v) => [v.lora.length ? loraText(v.lora) : v.projected ? "" : "plain", v.projected ? "projected" : ""].filter(Boolean).join(" + ");
    const cls = (v) => v.lora.length ? ` class="lora"` : v.projected ? ` class="proj"` : "";
    return list.map((m) => modelHead(m.model, list.length > 1)
      + `<div class="comparison-scroll"><table class="bands compare"><thead><tr><th scope="col"></th>${m.variants.map((v) => `<th scope="col"${cls(v)}>${esc(name(v))}</th>`).join("")}</tr></thead><tbody>`
      + rows.map(([k, f, help]) => `<tr title="${esc(help + " A dash means unavailable, not zero.")}"><td>${esc(k)}</td>${m.variants.map((v) => `<td${cls(v)}>${f(v)}</td>`).join("")}</tr>`).join("")
      + `</tbody></table></div>${m.omitted ? `<p class="note">${fInt(m.omitted)} less-used selections not shown.</p>` : ""}`).join("")
      + `<p class="note">Plain = no adapter and no projection; it includes requests with no recorded selection. Gufo runs different selections in separate decode passes, so overlapping requests slow each other.${state.range === "all" ? " All time covers retained rows only." : ""}</p>`;
  }
  function renderInsights() {
    const body = $("insight-body");
    if (state.insight === "spec") {
      if (!spec) { body.innerHTML = ""; return; }
      const list = spec.per_model;
      if (!list.length) { body.innerHTML = `<p class="note">No requests in this range.</p>`; return; }
      body.innerHTML = list.map((m) => modelHead(m.model, list.length > 1) + kvRows([
        ["Draft acceptance", fPct(m.draft_acceptance)],
        ["Drafted tokens", fInt(m.draft_tokens)],
        ["Accepted tokens", fInt(m.draft_accepted)],
        ["Requests with draft stats", `n=${fInt(m.draft_requests)}/${fInt(m.requests)}`],
        ["Weighted decode tok/s", fTps(m.decode_tps_weighted)],
      ])).join("") + `<p class="note">Acceptance = Σ accepted / Σ drafted, per model.</p>`;
    } else if (state.insight === "projection") {
      body.innerHTML = projectionView();
    } else if (state.insight === "lora") {
      body.innerHTML = loraView();
    } else if (state.insight === "cache") {
      if (!cache) { body.innerHTML = ""; return; }
      const list = cache.per_model;
      if (!list.length) { body.innerHTML = `<p class="note">No requests in this range.</p>` + cachePressureView(); return; }
      body.innerHTML = list.map((m) => {
        const reasons = Object.entries(m.miss_reasons || {}).sort((a, b) => b[1] - a[1]);
        return modelHead(m.model, list.length > 1) + kvRows([
          ["Hit rate", `${fPct(m.hit_rate)}`],
          ["Hits / misses", `${fInt(m.hits)} / ${fInt(m.misses)}`],
          ["Requests with cache data", `n=${fInt(m.known_n)}/${fInt(m.requests)}`],
          ["Cached tokens", fInt(m.cached_tokens)],
          ["Cached-token share", fPct(m.cached_token_share)],
          ["Avg restore (hits)", fMs(m.restore_avg_ms)],
          ["Saved prefill (estimate)", isNum(m.saved_prefill_s_estimate) ? fMs(m.saved_prefill_s_estimate * 1000) : DASH,
            "Σ cached tokens ÷ this model's weighted prefill tok/s. An estimate."],
        ]) + bandTable(m)
        + (reasons.length ? `<h3 class="insight-subhead">MISS REASONS</h3>${kvRows(reasons.map(([r, n]) => [r, fInt(n), `${MISS_HELP[r] || "Cache-miss reason supplied by Gufo; its detailed meaning is not defined by this dashboard."} Count of misses in retained requests for the selected range and model. All-time breakdowns cover retained raw rows only.`]))}` : "");
      }).join("") + `<p class="note">Saved prefill is an estimate.${state.range === "all" ? " Bands and miss reasons cover retained rows only." : ""}</p>` + cachePressureView();
    } else {
      const s = state.status;
      if (!s) { body.innerHTML = ""; return; }
      const engine = state.model ? s.per_model?.[state.model] || s : s;
      const c = engine.counters || {};
      const u = s.unattributed || {};
      const p = s.pipeline || {};
      let un = DASH, unNote = "";
      if (!u.available) unNote = Object.keys(s.per_model || {}).length ? "Unattributed-token estimates are unavailable with multiple backends." : "Waiting for an idle moment to take a baseline.";
      else if (s.in_flight.count > 0 || s.upstream_requests?.processing > 0 || s.upstream_requests?.deferred > 0 || p.queue_size > 0) unNote = "Hidden while requests or statistics are pending.";
      else if (u.visible) {
        un = `${fInt(u.prompt_tokens)} prompt / ${fInt(u.completion_tokens)} gen`;
        unNote = "Likely direct :8080 traffic. Other explanations: dropped or failed stats rows, cancelled requests, requests still in flight.";
      } else un = "none";
      body.innerHTML = kvRows([
        ["prompt_tokens_total", fInt(c.prompt), `Gufo's prompt-token counter since the engine counter was reset, including direct and proxied traffic. ${engine.prompt_counter_excludes_cached ? "Counts newly prefilled tokens only; cached tokens are excluded." : "Counts full prompt tokens, including cached tokens."}`],
        ["tokens_predicted_total", fInt(c.predicted)],
        ["Gufo requests processing", fInt(engine.upstream_requests?.processing)],
        ["Gufo requests deferred", fInt(engine.upstream_requests?.deferred)],
        ["Last prefill tok/s (Gufo)", fTps(engine.gauges?.last_request_prefill_tps)],
        ["Last decode tok/s (Gufo)", fTps(engine.gauges?.last_request_decode_tps)],
        ["Unattributed Gufo tokens", un, statHelp("Unattributed Gufo tokens") + (u.available ? ` Baseline: ${fDateTime(u.baseline_ms)}.` : "")],
        ["In flight", fInt(s.in_flight.count)],
        ["Baseline", u.available ? esc(fDateTime(u.baseline_ms)) : "waiting for idle"],
        ["Cancelled (since baseline)", fInt(u.cancelled_in_window)],
        ["Stats dropped (queue full)", fInt(p.stats_dropped_queue_full)],
        ["Extraction errors", fInt(p.stats_extraction_errors)],
        ["Write errors", fInt(p.stats_write_errors)],
        ["Rows written", fInt(p.stats_written)],
      ]) + (unNote ? `<p class="note${u.visible ? " warn" : ""}">${esc(unNote)}</p>` : "")
        + `<div class="insight-actions"><button type="button" class="btn danger" id="clear-btn">Clear stats…</button></div>`;
      $("clear-btn").addEventListener("click", () => $("clear-dialog").showModal());
    }
  }
  setupTabs("insight-tabs", "tab", "insight", renderInsights);

  $("clear-dialog").addEventListener("close", async () => {
    if ($("clear-dialog").returnValue !== "clear") return;
    try {
      await api("/api/stats/clear", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ confirm: "clear" }) });
    } catch { /* indicator shows error */ }
    resetFeed();
    refreshAll();
  });

  // -------------------------------------------------------------------- feed
  const feedList = $("feed-list");
  function statusDot(r) {
    if (r.finish_reason === "client_cancelled") return `<span class="dot dot-warn" role="img" aria-label="Cancelled by client" title="cancelled by client"></span>`;
    if ((r.http_status || 0) >= 400 || r.error_code) return `<span class="dot dot-bad" role="img" aria-label="HTTP ${esc(r.http_status)} error ${esc(r.error_code || "")}" title="${esc(r.http_status)} ${esc(r.error_code || "")}"></span>`;
    return `<span class="dot dot-ok" role="img" aria-label="HTTP ${esc(r.http_status || "unknown")} success" title="${esc(r.http_status)}"></span>`;
  }
  const EVENT_TEXT = {
    gufo_up: ["up", "ev-up", () => "Gufo ready"],
    gufo_down: ["down", "ev-down", (e) => "Gufo unreachable / not ready" + (e.detail ? ` (${e.detail})` : "")],
    device_lost: ["gpu lost", "ev-down", (e) => "GPU context lost; Gufo has to restart" + (LOSS_TEXT[e.detail] ? ` (${LOSS_TEXT[e.detail]})` : "")],
    model_changed: ["model", "ev-info", (e) => `Model changed to ${e.model}` + (e.detail ? ` (was ${e.detail})` : "")],
    counter_reset: ["reset", "ev-warn", () => "Gufo counters reset (restart)"],
    stats_cleared: ["cleared", "ev-warn", () => "Stats cleared"],
  };
  function rowHtml(it) {
    if (it.type === "event") {
      const [tag, cls, text] = EVENT_TEXT[it.kind] || [it.kind, "ev-info", () => it.kind];
      return `<div class="feed-row event" role="listitem" data-cursor="${esc(it.cursor)}"><span class="t num">${fTime(it.ts)}</span>`
        + `<span class="what"><span class="ev-kind ${cls}">${esc(tag)}</span><span class="mdl" title="${esc(text(it))}">${esc(text(it))}</span></span><span></span><span></span><span></span><span></span></div>`;
    }
    const badges = [];
    if (it.is_streaming) badges.push(`<span class="badge" ${helpTitle("Streaming")}>STREAM</span>`);
    if (it.is_vision) badges.push(`<span class="badge" title="${esc(statHelp("Vision / images"))} ${esc(it.image_count)} image(s).">VISION</span>`);
    if (it.projection === 1) badges.push(`<span class="badge proj" ${helpTitle("Projection")}>PROJ</span>`);
    if (it.lora?.length) badges.push(`<span class="badge lora" title="${esc(`${statHelp("LoRA")} ${loraText(it.lora)}`)}">LORA</span>`);
    // A hit can reuse only part of a prompt: show how much when both counts exist.
    const hitShare = isNum(it.cached_tokens) && isNum(it.prompt_tokens) && it.prompt_tokens > 0
      ? Math.round((100 * it.cached_tokens) / it.prompt_tokens) : null;
    if (it.cache_hit === 1) badges.push(`<span class="badge hit" title="${esc(statHelp("Result"))}${hitShare !== null ? ` ${hitShare}% of this prompt's tokens were reused from cache.` : ""}">HIT${hitShare !== null ? ` ${hitShare}%` : ""}</span>`);
    else if (it.cache_hit === 0) badges.push(`<span class="badge miss" ${helpTitle("Result")}>MISS</span>`);
    if (it.error_code) badges.push(`<span class="badge err" ${helpTitle("Error code")}>${esc(it.error_code)}</span>`);
    const outliers = observability.outliers(it.id);
    if (outliers.length) badges.push(`<span class="badge outlier" title="${esc(outliers.join(" · "))}">OUTLIER</span>`);
    const ep = ENDPOINT_SHORT[it.endpoint] || it.endpoint;
    const tok = isNum(it.prompt_tokens) || isNum(it.completion_tokens)
      ? `${fCompact(it.prompt_tokens)}<span class="arrow">→</span>${fCompact(it.completion_tokens)}` : DASH;
    return `<div role="listitem"><button type="button" class="feed-row${it.id === state.selectedId ? " sel" : ""}" title="${esc(it.model || "unknown model")} · HTTP ${esc(it.http_status || "unknown")}" data-id="${it.id}" data-cursor="${esc(it.cursor)}" aria-pressed="${it.id === state.selectedId}" aria-label="Inspect ${esc(ep)} request ${it.id}, ${esc(it.model || "unknown model")}, ${fDateTime(it.completed_at_ms)}, ${fMs(it.total_request_ms)}, HTTP ${esc(it.http_status || "unknown")}" tabindex="-1">`
      + `<span class="t num" title="Request completion time: ${esc(fDateTime(it.completed_at_ms))}">${fTime(it.completed_at_ms)}</span>`
      + `<span class="what"><span class="ep" title="API endpoint used by this request.">${esc(ep)}</span>${badges.join("")}${!state.model ? `<span class="mdl" title="${esc(statHelp("Model"))} ${esc(it.model)}">${esc(it.model || "")}</span>` : ""}</span>`
      + `<span class="tok" title="Reported prompt tokens → generated tokens for this request. Prompt counts include cached tokens; a dash means unavailable.">${tok}</span>`
      + `<span class="r c-tps" ${helpTitle("Decode tok/s")}>${fTps(it.completion_tokens_per_second)}</span>`
      + `<span class="r c-dur" ${helpTitle("Total duration")}>${fMs(it.total_request_ms)}</span>`
      + statusDot(it) + `</button></div>`;
  }
  function renderFeed() {
    renderActiveActivity();
    const f = state.feed;
    $("feed-endpoint-label").textContent = state.model ? "endpoint" : "endpoint · model";
    feedList.classList.toggle("all-models", !state.model);
    let html = "";
    if (f.pendingNew > 0) html += `<button type="button" class="feed-new" id="feed-new">Show ${f.pendingNew} new entries</button>`;
    html += f.items.map(rowHtml).join("");
    if (f.error) html += `<p class="empty">Activity could not be refreshed. <button class="btn" id="retry-feed" type="button">Retry activity</button></p>`;
    else if (!f.items.length && f.done) {
      const filtered = state.filter !== "all" || !!state.model;
      const filterLabel = { errors: "errors", vision: "vision requests", streaming: "streaming requests", all: "requests", content: "requests with content", partial: "incomplete captures", projection: "projected requests", lora: "requests with a text adapter" }[state.filter];
      html += Object.keys(observability.activity).length ? `<p class="empty">No Activity entries match the chart selection and current filters.</p>` : filtered ? `<p class="empty">No ${filterLabel} match ${state.model ? "this model and filter" : "this filter"}.<br>Try another model or activity filter.</p>` : `<p class="empty">No activity yet.<br>Send requests to <code>${esc(proxyUrl)}</code> to start recording.</p>`;
    }
    else if (f.loading) html += `<div class="feed-more">loading…</div>`;
    else if (f.done) html += `<div class="feed-more">end of retained history</div>`;
    const hadFocus = feedList.contains(document.activeElement);
    const focusedId = document.activeElement?.dataset?.id;
    feedList.innerHTML = html;
    if (hadFocus) (focusedId ? feedList.querySelector(`[data-id="${focusedId}"]`) : null)?.focus({ preventScroll: true });
    if (hadFocus && !feedList.contains(document.activeElement)) feedList.focus({ preventScroll: true });
  }
  function feedParams(extra) {
    const p = new URLSearchParams({ filter: state.filter, ...observability.activity, ...extra });
    if (state.model) p.set("model", state.model);
    return p.toString();
  }
  function resetFeed() {
    closeDetail(false);
    state.feed = { items: [], newest: null, oldest: null, done: false, loading: false, pendingNew: 0 };
    feedList.scrollTop = 0;
    loadOlder();
  }
  async function loadOlder() {
    const f = state.feed;
    if (f.loading || f.done) return;
    f.loading = true;
    renderFeed();
    const gen = f;
    try {
      const extra = { limit: 100 };
      if (f.oldest) extra.before = f.oldest;
      const res = await api("/api/activity?" + feedParams(extra));
      if (gen !== state.feed) return;
      f.error = false;
      f.items.push(...res.items);
      if (res.items.length) {
        f.oldest = res.items[res.items.length - 1].cursor;
        if (!f.newest) f.newest = res.items[0].cursor;
      }
      if (!res.has_more) f.done = true;
    } catch { f.error = true; } finally {
      f.loading = false;
      if (gen === state.feed) renderFeed();
    }
  }
  async function loadNewer() {
    const f = state.feed;
    if (f.loading) return;
    if (!f.newest) { if (f.done || !f.items.length) { f.done = false; return loadOlder(); } return; }
    const gen = f;
    let res;
    try {
      do {
        res = await api("/api/activity?" + feedParams({ limit: 200, after: f.newest }));
        f.error = false;
        if (gen !== state.feed || !res.items.length) break;
        f.newest = res.items[0].cursor;
        const atTop = feedList.scrollTop < 8;
        f.items.unshift(...res.items);
        if (!atTop) f.pendingNew += res.items.length;
      } while (res.has_more);
    } catch { if (gen === state.feed) { f.error = true; renderFeed(); } return; }
    if (gen === state.feed && res) {
      const prevH = feedList.scrollHeight, prevTop = feedList.scrollTop;
      renderFeed();
      if (prevTop >= 8) feedList.scrollTop = prevTop + (feedList.scrollHeight - prevH);
    }
  }
  feedList.addEventListener("scroll", () => {
    if (feedList.scrollTop + feedList.clientHeight > feedList.scrollHeight - 200) loadOlder();
    if (feedList.scrollTop < 8 && state.feed.pendingNew) { state.feed.pendingNew = 0; $("feed-new")?.remove(); }
  });
  feedList.addEventListener("click", (e) => {
    if (e.target.id === "retry-feed") { state.feed.done = false; loadOlder(); return; }
    if (e.target.id === "feed-new") { state.feed.pendingNew = 0; feedList.scrollTop = 0; renderFeed(); return; }
    const row = e.target.closest(".feed-row[data-id]");
    if (!row) return;
    select(Number(row.dataset.id));
  });
  feedList.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.target === feedList) {
      const first = state.feed.items.find((i) => i.type === "request");
      if (first) { e.preventDefault(); select(first.id); }
      return;
    }
    if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
    const reqs = state.feed.items.filter((i) => i.type === "request");
    if (!reqs.length) return;
    e.preventDefault();
    let idx = reqs.findIndex((r) => r.id === state.selectedId);
    idx = idx < 0 ? 0 : Math.min(reqs.length - 1, Math.max(0, idx + (e.key === "ArrowDown" ? 1 : -1)));
    select(reqs[idx].id);
    feedList.querySelector(`.feed-row[data-id="${reqs[idx].id}"]`)?.scrollIntoView({ block: "nearest" });
  });
  setupTabs("feed-filter", "filter", "filter", resetFeed);
  $("errors-card").addEventListener("click", () => {
    observability.inspectErrors(state.range);
  });

  // ------------------------------------------------------------------ detail
  const detail = $("detail");
  let detailOrigin = null;
  function closeDetail(returnFocus = true) {
    state.selectedId = null;
    detail.hidden = true;
    $("detail-tabs").hidden = true;
    $("content-body").hidden = true;
    $("content-body").replaceChildren();
    $("detail-body").hidden = false;
    $("detail-id").textContent = "";
    $("detail-body").innerHTML = `<p class="empty">Select a request to inspect its timings, tokens, and scheduler metrics.<br><span class="muted">Text capture is optional. Open Content to inspect a captured question and answer.</span></p>`;
    $("close-detail").hidden = true;
    feedList.querySelectorAll(".feed-row.sel").forEach((r) => { r.classList.remove("sel"); r.setAttribute("aria-pressed", "false"); });
    if (returnFocus) (detailOrigin?.isConnected && detailOrigin.getClientRects().length ? detailOrigin : feedList).focus({ preventScroll: true });
    detailOrigin = null;
  }
  $("close-detail").addEventListener("click", () => closeDetail());
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && state.selectedId !== null && !$("clear-dialog").open) { e.preventDefault(); closeDetail(); }
  });
  async function select(id, flags = observability.outliers(id), origin = null) {
    detailOrigin = origin;
    state.selectedId = id;
    detail.hidden = false;
    if (matchMedia("(max-width: 900px)").matches) detail.scrollIntoView({ behavior: "smooth", block: "start" });
    $("detail-tabs").hidden = false;
    setDetailView("metrics");
    feedList.querySelectorAll(".feed-row[data-id]").forEach((r) => {
      const selected = Number(r.dataset.id) === id;
      r.classList.toggle("sel", selected); r.setAttribute("aria-pressed", String(selected));
    });
    $("detail-id").textContent = `#${id}`;
    $("detail-body").innerHTML = `<p class="empty" role="status">Loading request…</p>`;
    $("close-detail").hidden = false;
    try {
      const r = await api(`/api/requests/${id}`);
      if (state.selectedId === id) renderDetail(r, flags);
    } catch (e) {
      if (state.selectedId !== id) return;
      $("detail-body").innerHTML = `<p class="empty" role="status">${e.message === "404" ? "Request not found (pruned or cleared)." : "Request could not be loaded. Return to activity and select it to retry."}</p>`;
    }
  }
  let contentLoadGeneration = 0;
  function setDetailView(view) {
    contentLoadGeneration++;
    $("detail-body").hidden = view !== "metrics";
    $("content-body").hidden = view !== "content";
    $("content-body").replaceChildren();
    $("detail-tabs").querySelectorAll("button").forEach((b) => { b.setAttribute("aria-pressed", String(b.dataset.view === view)); b.classList.toggle("on", b.dataset.view === view); });
    if (view === "content" && state.selectedId !== null) loadContent(state.selectedId);
  }
  $("detail-tabs").addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (b) setDetailView(b.dataset.view);
  });
  async function loadContent(id) {
    const generation = ++contentLoadGeneration;
    const target = $("content-body");
    target.textContent = "Loading captured text…";
    try {
      const response = await fetch(`/api/requests/${id}/content`, { cache: "no-store" });
      if (!response.ok) throw new Error();
      const content = await response.json();
      if (state.selectedId !== id || target.hidden || generation !== contentLoadGeneration) return;
      target.replaceChildren();
      const labels = { complete: "Complete", partial: "Partial / incomplete answer", unsupported: "No supported text content", disabled: "Capture was disabled for this request", unavailable: "Content unavailable for this older request", deleted: "Content deleted", expired: "Content expired", dropped: "Content dropped: capture queue was full" };
      const note = document.createElement("p");
      note.className = "note";
      note.textContent = labels[content.status] || "Content unavailable";
      target.append(note);
      for (const [key, label] of [["question", "Latest user message"], ["answer", "Generated answer"]]) {
        const heading = document.createElement("h3");
        heading.textContent = label + (content[key + "_truncated"] ? " · truncated" : "");
        const text = document.createElement("pre");
        text.className = "captured-text";
        text.textContent = content[key] ?? "No text captured.";
        target.append(heading, text);
      }
      if (content.question || content.answer) {
        const button = document.createElement("button");
        button.className = "btn danger";
        button.textContent = "Delete this content";
        button.addEventListener("click", async () => {
          button.disabled = true;
          try {
            const result = await fetch(`/api/requests/${id}/content`, { method: "DELETE" });
            if (!result.ok) throw new Error();
            if (state.selectedId === id && !target.hidden) await loadContent(id);
            resetFeed();
          } catch { button.disabled = false; note.textContent = "Deletion failed. Try again."; }
        });
        target.append(button);
      }
    } catch {
      if (state.selectedId === id && !target.hidden && generation === contentLoadGeneration) target.textContent = "Content could not be loaded. Select Content to retry.";
    }
  }
  $("clear-content").addEventListener("click", () => $("content-clear-dialog").showModal());
  $("content-clear-dialog").addEventListener("close", async () => {
    if ($("content-clear-dialog").returnValue !== "clear") return;
    $("content-clear-status").hidden = true;
    try {
      const result = await fetch("/api/content/clear", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ confirm: "clear" }) });
      if (!result.ok) throw new Error();
      $("content-body").replaceChildren();
      if (state.selectedId !== null && !$("content-body").hidden) await loadContent(state.selectedId);
      resetFeed();
    } catch {
      $("content-clear-status").textContent = "Content clear failed. Try again.";
      $("content-clear-status").hidden = false;
    }
  });
  function timelineHtml(r) {
    const q = r.queue_ms, p = r.prefill_ms, d = r.decode_ms;
    if (![q, p, d].some(isNum)) {
      // No Gufo timings: show what the proxy saw.
      if (!isNum(r.total_request_ms)) return "";
      const total = Math.max(1, r.total_request_ms);
      const mark = (v, label) => (isNum(v) ? `<div class="tl-marker" style="left:${Math.min(100, (100 * v) / total)}%" title="${label} ${fMs(v)}. ${esc(statHelp(label))}"></div>` : "");
      return `<section class="timeline" aria-label="Request timing"><h3>Request timing</h3><div class="tl-bar"><div class="tl-seg tl-decode" style="width:100%;opacity:.35"></div>${mark(r.ttft_ms, "TTFT")}</div>`
        + `<div class="tl-legend"><span>Proxy duration only; queue, prefill, decode unavailable.</span>`
        + `<span ${helpTitle("Proxy TTFB")}>TTFB ${fMs(r.proxy_ttfb_ms)}</span>${isNum(r.ttft_ms) ? `<span ${helpTitle("TTFT")}>TTFT ${fMs(r.ttft_ms)}</span>` : ""}<span ${helpTitle("Total duration")}>total ${fMs(r.total_request_ms)}</span></div></section>`;
    }
    const segs = [[q, "tl-queue", "queue"], [p, "tl-prefill", "prefill"], [d, "tl-decode", "decode"]];
    const knownTotal = segs.reduce((a, [v]) => a + (isNum(v) ? v : 0), 0);
    const total = Math.max(knownTotal, r.total_request_ms || 0, r.ttft_ms || 0, 1);
    const timingHelp = { queue: statHelp("Queue"), prefill: "Gufo-reported time spent processing uncached prompt tokens, in milliseconds.", decode: "Gufo-reported time spent generating output tokens, in milliseconds." };
    const bar = segs.filter(([v]) => isNum(v) && v > 0).map(([v, cls, n]) => `<div class="tl-seg ${cls}" style="width:${(100 * v) / total}%" title="${n} ${fMs(v)}. ${esc(timingHelp[n])}"></div>`).join("");
    const marker = isNum(r.ttft_ms) ? `<div class="tl-marker" style="left:calc(${Math.min(100, (100 * r.ttft_ms) / total)}% - 1px)" title="TTFT ${fMs(r.ttft_ms)}. ${esc(statHelp("TTFT"))}"></div>` : "";
    return `<section class="timeline" aria-label="Request timing"><h3>Request timing</h3><div class="tl-bar">${bar}${marker}</div><div class="tl-legend">`
      + `<span title="${esc(timingHelp.queue)}"><i style="background:var(--faint)"></i>queue ${isNum(q) ? fMs(q) : "unavailable"}</span>`
      + `<span title="${esc(timingHelp.prefill)}"><i style="background:var(--warn)"></i>prefill ${isNum(p) ? fMs(p) : "unavailable"}</span>`
      + `<span title="${esc(timingHelp.decode)}"><i style="background:var(--accent)"></i>decode ${isNum(d) ? fMs(d) : "unavailable"}</span>`
      + `<span ${helpTitle("TTFT")}>TTFT ${fMs(r.ttft_ms)}</span><span ${helpTitle("Total duration")}>Total ${fMs(r.total_request_ms)}</span></div>${[q, p, d].some((v) => !isNum(v)) ? `<p class="note">Only reported segments are drawn; unavailable durations are unknown.</p>` : ""}</section>`;
  }
  function promptBar(r) {
    if (!isNum(r.prompt_tokens) || !isNum(r.cached_tokens)) return "";
    const prompt = r.prompt_tokens;
    const cached = Math.max(0, Math.min(r.cached_tokens, prompt));
    const prefilled = isNum(r.prefill_tokens) ? r.prefill_tokens : prompt - cached;
    const cw = prompt > 0 ? Math.min(100, (100 * cached) / prompt) : 0;
    const pw = Math.max(0, 100 - cw);
    const help = statHelp("Prompt composition") + " A dash means unavailable, not zero.";
    return `<div class="ctxbar tokbar" role="img" aria-label="Prompt composition: ${fInt(cached)} tokens from cache, ${fInt(prefilled)} prefilled, of ${fInt(prompt)} prompt tokens." title="${esc(help)}"><div class="tk-c" style="width:${cw}%"></div><div class="tk-p" style="width:${pw}%"></div></div>`
      + `<div class="note" ${helpTitle("Prompt composition")}><span class="tkc-t">${fInt(cached)}</span> from cache + <span class="tkp-t">${fInt(prefilled)}</span> prefilled = ${fInt(prompt)} prompt</div>`;
  }
  function renderDetail(r, flags = []) {
    $("detail-id").textContent = `#${r.id}`;
    const acc = isNum(r.draft_tokens) && r.draft_tokens > 0 && isNum(r.draft_tokens_accepted) ? r.draft_tokens_accepted / r.draft_tokens : null;
    const ctx = isNum(r.context_used_pct) && isNum(r.context_length)
      ? `<div class="ctxbar" role="img" ${helpTitle("Context used")} aria-label="Context ${esc(r.context_used_pct)} percent used"><div style="width:${Math.max(0, Math.min(100, r.context_used_pct))}%"></div></div><div class="note" ${helpTitle("Context used")}>${nf2.format(r.context_used_pct)}% of ${fInt(r.context_length)} context</div>` : "";
    const extra = Object.entries(r.extra_metrics || {}).filter(([k, v]) => /^[a-z][a-z0-9_]*$/.test(k) && (isNum(v) || typeof v === "boolean")).sort(([a], [b]) => a.localeCompare(b));
    const section = (name, rows, suffix = "") => `<section><h3>${name}</h3>${kvRows(rows)}${suffix}</section>`;
    const optional = (name, fields, rows) => fields.some((key) => r[key] !== null && r[key] !== undefined) ? section(name, rows) : "";
    const hitTxt = r.cache_hit === true ? `<span class="badge hit">HIT</span>` : r.cache_hit === false ? `<span class="badge miss">MISS</span>` : DASH;
    $("detail-body").innerHTML = `
      <div class="status-line"><span class="mono" title="API endpoint used by this request.">${esc(r.endpoint)}</span><span ${helpTitle("HTTP status")}>HTTP ${fInt(r.http_status)}</span>
        ${r.is_streaming ? `<span class="badge" ${helpTitle("Streaming")}>STREAM</span>` : ""}${r.is_vision ? `<span class="badge" ${helpTitle("Vision / images")}>VISION ×${esc(r.image_count)}</span>` : ""}${r.projection === true ? `<span class="badge proj" ${helpTitle("Projection")}>PROJ</span>` : ""}${r.lora?.length ? `<span class="badge lora" ${helpTitle("LoRA")}>LORA</span>` : ""}
        <span class="muted" title="Time when the proxy received this request.">${fDateTime(r.started_at_ms)}</span></div>
      ${flags.length ? `<p class="request-outlier" title="Flagged beyond three interquartile ranges within the sampled model cohort (at least 20 measurements). TTFT is grouped by measurement source.">Outlier in displayed requests · ${esc(flags.join(" · "))}</p>` : ""}
      ${timelineHtml(r)}
      <div class="detail-grid">
        ${section("Identity / status", [
          ["Request ID", fInt(r.id)], ["Gufo request ID", `<span class="mono">${esc(r.gufo_request_id || DASH)}</span>`],
          ["Model", `<span class="mono">${esc(r.model || DASH)}</span>`],
          ["HTTP status", fInt(r.http_status)], ["Error code", esc(r.error_code || DASH)],
          ["Finish reason", esc(r.finish_reason || DASH)], ["Streaming", r.is_streaming ? "Yes" : "No"],
          ["Vision / images", r.is_vision ? `Yes / ${fInt(r.image_count)}` : "No"],
          ...(typeof r.projection === "boolean" ? [["Projection", r.projection_native ? "Off · native in weights" : r.projection ? "On" : "Off"]] : []),
          ...(r.lora ? [["LoRA", esc(`${loraText(r.lora)} · ${LORA_SOURCE[r.lora_source] || "unknown source"}`)]] : []), ["TTFT source", esc(r.ttft_source || DASH)]])}
        ${section("Tokens", [
          ["Prompt", fInt(r.prompt_tokens)], ["Cached", fInt(r.cached_tokens)], ["Prefilled", fInt(r.prefill_tokens)],
          ["Generated", fInt(r.completion_tokens)], ["Reasoning", fInt(r.reasoning_tokens)],
          ["Context capacity", fInt(r.context_length)], ["Cached prompt share", r.prompt_tokens > 0 && isNum(r.cached_tokens) ? fPct(r.cached_tokens / r.prompt_tokens) : DASH]], promptBar(r) + ctx)}
        ${section("Speed", [
          ["Prefill tok/s", fTps(r.prompt_tokens_per_second)], ["Decode tok/s", fTps(r.completion_tokens_per_second)],
          ["Mean inter-token", fMs(r.mean_inter_token_ms)], ["Max inter-token", fMs(r.max_inter_token_ms)],
          ["TTFT", fMs(r.ttft_ms)], ["Proxy TTFB", fMs(r.proxy_ttfb_ms)],
          ["Proxy first token", fMs(r.proxy_first_token_ms)], ["Total duration", fMs(r.total_request_ms)]])}
        ${optional("Speculative", ["draft_tokens", "draft_tokens_accepted"], [
          ["Drafted", fInt(r.draft_tokens)], ["Accepted", fInt(r.draft_tokens_accepted)], ["Acceptance", fPct(acc)]])}
        ${optional("Cache", ["cache_hit", "cache_miss_reason", "cache_common_prefix_tokens", "cache_restore_ms", "cache_restore_bytes"], [
          ["Result", hitTxt], ["Miss reason", esc(r.cache_miss_reason || DASH)], ["Common prefix", fInt(r.cache_common_prefix_tokens)],
          ["Restore", fMs(r.cache_restore_ms)], ["Restore size", fBytes(r.cache_restore_bytes)]])}
        ${optional("Scheduler", ["execution_plan", "queue_ms", "queue_depth_at_submit", "client_queue_depth_at_submit", "resident_requests_at_admission", "requested_logical_concurrency", "physical_execution_width", "prefill_chunks"], [
          ["Execution plan", `<span class="mono">${esc(r.execution_plan || DASH)}</span>`], ["Queue", fMs(r.queue_ms)],
          ["Queue depth at submit", fInt(r.queue_depth_at_submit)], ["Client queue depth", fInt(r.client_queue_depth_at_submit)],
          ["Resident requests", fInt(r.resident_requests_at_admission)], ["Logical concurrency", fInt(r.requested_logical_concurrency)],
          ["Physical execution width", fInt(r.physical_execution_width)], ["Prefill chunks", fInt(r.prefill_chunks)]])}
        ${extra.length ? section("Other metrics", extra.map(([k, v]) => [k, typeof v === "boolean" ? String(v) : /bytes$/.test(k) ? fBytes(v) : /_ms$/.test(k) ? fMs(v) : nf2.format(v).replace(/\.00$/, ""), extraHelp(k, v)])) : ""}
      </div>`;
  }

  // --------------------------------------------------------------- controls
  function setupRange() {
    const box = $("range");
    const sync = () => {
      box.querySelectorAll("button").forEach((b) => {
        const on = b.dataset.range === state.range;
        b.classList.toggle("on", on); b.setAttribute("aria-pressed", String(on));
      });
      $("period-context").textContent = `In flight live · metrics ${state.range === "all" ? "all time" : state.range}`;
    };
    box.addEventListener("click", (e) => {
      const b = e.target.closest("button");
      if (!b) return;
      state.range = b.dataset.range;
      store.set("range", state.range);
      sync();
      if (Object.keys(observability.activity).length) {
        observability.clearWindow();
        resetFeed();
      }
      resetData();
      refreshData();
    });
    sync();
  }
  setupRange();

  const modelSel = $("model-filter");
  $("choose-model").addEventListener("click", () => { modelSel.focus(); });
  modelSel.addEventListener("change", () => {
    state.modelAutomatic = false;
    state.model = modelSel.value || "";
    observability.clearDrilldown();
    resetData();
    refreshData();
    resetFeed();
    if (state.status) renderStatus(state.status);
  });
  async function refreshModels() {
    const res = await api("/api/models");
    const names = res.models;
    const serving = res.serving || (res.current ? [res.current] : []);
    const previous = state.model;
    if (state.modelAutomatic) state.model = serving.length > 1 ? "" : res.current || "";
    if (previous !== null && previous !== state.model) {
      observability.clearDrilldown();
      resetData();
      resetFeed();
    }
    if (state.model && !names.includes(state.model)) names.push(state.model);
    const opts = [`<option value="">All models</option>`].concat(names.map((n) => `<option value="${esc(n)}"${n === res.current ? " data-current" : ""}>${esc(n)}${serving.includes(n) ? " (serving)" : ""}</option>`));
    const html = opts.join("");
    if (modelSel.dataset.html !== html) { modelSel.innerHTML = html; modelSel.dataset.html = html; }
    modelSel.value = state.model;
  }

  $("pause").addEventListener("click", () => {
    state.paused = !state.paused;
    $("pause").setAttribute("aria-pressed", String(state.paused));
    $("pause").textContent = state.paused ? "Resume" : "Pause";
    refreshInd.classList.toggle("paused", state.paused);
    refreshInd.title = state.paused ? "Refresh paused" : "Refreshing";
    renderFreshness();
    if (!state.paused) refreshAll();
  });
  $("retry-refresh").addEventListener("click", () => { refreshAll(); loadNewer(); });

  // ---------------------------------------------------------------- refresh
  function resetData() {
    observability.invalidate();
    state.dataGeneration++;
    state.updatingSelection = true;
    document.querySelector("main").classList.add("data-stale");
    document.querySelector("main").setAttribute("aria-busy", "true");
    $("model-hint").hidden = !!state.model;
    renderFreshness();
  }
  function renderRerank(target, rows, live) {
    const root = $(target);
    const expanded = new Set([...root.querySelectorAll("details[open]")].map((detail) => detail.dataset.rerankModel));
    if (!rows?.length) {
      root.innerHTML = `<p class="note">${live ? "Rerank metrics unavailable." : "No observed rerank intervals in this range."}</p>`;
      return;
    }
    const reading = (label, value, help, bad = false) => `<div${bad ? ' class="rerank-failed"' : ""} title="${esc(help)}"><span>${esc(label)}</span><strong>${value}</strong></div>`;
    root.innerHTML = rows.map((r) => {
      const bins = Object.entries(r.buckets || {}).sort((a, b) => (a[0] === "+Inf" ? Infinity : Number(a[0])) - (b[0] === "+Inf" ? Infinity : Number(b[0])));
      let previous = 0, previousBound = 0;
      const histogram = bins.map(([bound, cumulative]) => {
        const count = Math.max(0, cumulative - previous);
        previous = cumulative;
        const label = Number.isFinite(Number(bound))
          ? `${previousBound ? "> " + fMs(previousBound * 1000) + " – " : ""}≤ ${fMs(Number(bound) * 1000)}`
          : `> ${fMs(previousBound * 1000)}`;
        previousBound = Number(bound);
        return `<tr><th scope="row">${esc(label)}</th><td>${fInt(count)}</td></tr>`;
      }).join("");
      const outcomes = [["Successful", r.ok], ["Errors", r.error], ["Cancelled", r.cancelled], ["Invalid", r.invalid], ["Device lost", r.device_lost]];
      return `<div class="rerank-model mono">${esc(r.model)}</div><div class="live-readings">`
        + (live ? reading("In flight", fInt(r.in_flight), "Admitted rerank calls currently running or waiting for the model.") : "")
        + reading("Requests", fInt(r.requests), "Completed rerank service calls, including failed, cancelled and invalid calls. Malformed HTTP requests rejected before the service are excluded.")
        + reading("Documents received", fInt(r.documents), "Documents admitted by the service, including calls that later fail.")
        + reading("Input tokens", fInt(r.input_tokens), "Tokens evaluated by successful calls, including the pair template, after truncation.")
        + reading("Mean duration", fMs(r.mean_ms), `Service wall time, including waiting for the model. ${r.seconds_count || 0} measured calls; not an HTTP or per-document latency.`)
        + reading("Failed", fInt(r.failed), "Errors plus device-loss outcomes. Invalid and cancelled calls are listed separately.", r.failed > 0)
        + (!live ? reading("Measured calls", fInt(r.seconds_count), "Number of observations in the latency histogram.") : "")
        + `</div><details class="rerank-outcomes" data-rerank-model="${esc(r.model)}"${expanded.has(r.model) ? " open" : ""}><summary>Outcomes &amp; latency distribution</summary><div class="rerank-outcome-list">`
        + outcomes.map(([label, value]) => `<span>${esc(label)} <strong>${fInt(value)}</strong></span>`).join("")
        + `</div>${histogram ? `<table class="rerank-histogram"><thead><tr><th scope="col">Duration bucket</th><th scope="col">Calls</th></tr></thead><tbody>${histogram}</tbody></table>` : ""}</details>`;
    }).join("");
  }

  async function refreshStatus() {
    try {
      state.status = await api("/api/status");
      renderStatus(state.status);
      renderRerank("rerank-live", state.status.rerankers, true);
      const capture = state.status.content_capture;
      $("capture-status").className = capture?.enabled ? "capture-on" : "muted";
      $("capture-status").textContent = capture?.enabled ? `● CONTENT CAPTURE ON · ${capture.retention_days}d` : "Text capture off";
    } catch {
      $("status-dot").className = "dot dot-unknown";
      $("status-text").textContent = "dashboard unreachable";
      $("status-text").className = "";
      $("status-text").title = "";
    }
  }
  async function refreshSessions() {
    if (state.view !== "live") return;
    try { renderSessions((await api("/api/sessions")).engines); } catch { renderSessions([]); }
  }
  async function refreshData() {
    const generation = ++state.dataGeneration;
    const q = qs();
    const window = observability.window;
    const dailyView = state.range === "24h" && !window;
    $("chart-interval-control").hidden = !dailyView;
    $("chart-interval-caption").hidden = dailyView;
    const [s, ts, sp, ca, pr, lo, rr] = await Promise.allSettled([
      api("/api/summary?" + q),
      api("/api/timeseries?" + qs({ bucket: dailyView ? state.chartInterval : "auto", ...window })),
      api("/api/speculative?" + q),
      api("/api/cache?" + q),
      api("/api/projection?" + q),
      api("/api/lora?" + q),
      api("/api/rerank?" + qs({ ...window })),
    ]);
    if (generation !== state.dataGeneration || q !== qs()) return;
    if (s.status === "fulfilled") { state.summary = s.value; renderCards(s.value); }
    if (ts.status === "fulfilled") renderCharts(ts.value);
    if (sp.status === "fulfilled") spec = sp.value;
    if (ca.status === "fulfilled") cache = ca.value;
    if (pr.status === "fulfilled") projection = pr.value;
    if (lo.status === "fulfilled") loraStats = lo.value;
    if (rr.status === "fulfilled") renderRerank("rerank-history", rr.value.per_model, false);
    const complete = [s, ts, sp, ca, pr, lo, rr].every((result) => result.status === "fulfilled");
    if (complete) state.lastUpdated = Date.now();
    state.updatingSelection = false;
    document.querySelector("main").classList.toggle("data-stale", !complete);
    document.querySelector("main").setAttribute("aria-busy", String(!complete));
    syncLoraVisibility();
    renderInsights();
    renderFreshness();
  }
  async function refreshAll() {
    await Promise.allSettled([refreshStatus(), refreshModels(), refreshHost(), refreshContext()]);
    await refreshData();
  }

  function every(ms, fn) {
    const tick = async () => {
      if (!state.paused && !document.hidden) { try { await fn(); } catch { /* ignore */ } }
      setTimeout(tick, ms);
    };
    setTimeout(tick, ms);
  }

  (async () => {
    try { await refreshModels(); } catch { state.model = ""; }
    await refreshStatus();
    await refreshSessions();
    await refreshHost();
    await refreshContext();
    await refreshData();
    resetFeed();
    every(STATUS_MS, refreshStatus);
    every(STATUS_MS, refreshSessions);
    every(STATUS_MS, refreshHost);
    every(STATUS_MS, refreshContext);
    every(DATA_MS, async () => {
      await refreshModels().catch(() => {});
      // Charts and cards live in the history view; it refreshes when shown.
      if (state.view === "history") await refreshData();
    });
    every(FEED_MS, loadNewer);
  })();
  setInterval(renderFreshness, 1000);
})();
