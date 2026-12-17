# Changelog

## Unreleased

## 0.6.0 — 2026-12-17

Upgrading moves the database to schema version 5 in place. Dashboard 0.5.0 cannot
open it afterwards, so back up `data/` first if you may need to go back.

- Show each Gufo session in the Engine panel: phase, prompt progress, tokens, speed
  and context share of its current request, and totals since Gufo started
  (`/api/sessions`). Covers traffic sent directly to Gufo; nothing is stored.
- Cache observer: `--container auto` follows whichever Gufo server started last, so
  a new container name no longer leaves the panel stale. Read evictions, refusals
  and the RAM cache size from current Gufo logs, which had counted as zero, and
  recover the budgets once the startup lines leave the log tail.
- Record GPU context losses (`device_lost`) from readiness, failing requests and
  Gufo's log as one Activity event each, with a notice in the Engine panel.
- Read TTFT from the `Server-Timing` header for non-streamed Responses, Messages
  and Completions, which had none.
- Support Gufo's text adapters (LoRA files and steering vectors) next to the
  projection port, which is unchanged. Requests record the adapters they ran with
  and who chose them (schema version 5 adds two nullable columns in place; older
  releases cannot open the database afterwards), with a `LORA` badge, detail row,
  Activity filter, diagnostics grouping and insight tab (`/api/lora`). The Engine
  panel shows and changes default scales, the test panel can pick an adapter, and
  `LORA_MODEL_ALIASES` offers selections as model ids. All of it stays hidden
  until a server reports adapters.
- Leave requests that ran with a text adapter out of the Projection comparison.
- Show requests the projection port passed to a natively uncensored model as
  "Off · native in weights" in the request detail; they were labelled projected.
- Show Gufo's native rerank metrics (requests, documents, input tokens, duration and
  failures) live and over the selected range, from `gufo_rerank_*` (`/api/rerank`).
  Rerank models are left out of the projection port's model aliases.
- Add `PROJECTION_NATIVE_MODELS` for models that need no projection vector: the
  projection port passes them through unsteered instead of failing with 400.
- Record reasoning tokens for Chat Completions (streamed and not) from
  `usage.completion_tokens_details.reasoning_tokens`, which Gufo now reports for
  thinking-mode models such as Gemma 4; previously only Responses requests had them.
- Redesign active request rows: one fixed-height line each with age, a phase pill,
  a prompt preview that skips markdown headings and JSON-format boilerplate, and a
  prefill progress bar. Long-running requests get an amber edge; the model shows once
  when every request uses it; the flag threshold moves into the panel header.
- Engine panel: name model-less servers by address ("Not used by the loaded config"
  instead of "Backend 1 · Standby"), show each model's context and sessions under its
  name, and fold each serving model's status into its readings block. Status
  responses list each backend's `address`. The configuration summary shows the
  config label.
- The test panel picks among every serving model when several are loaded
  ("Test a model"), keeps the pick across refreshes, and names the model in the result.
- Show bounded, opt-in active prompt previews in Activity and Live operations;
  bulk content/statistics clears also remove in-flight text. Status responses
  use `Cache-Control: no-store`.
- Reject unknown or unavailable inspectable model IDs instead of silently routing
  them to another backend, including projection aliases.
- Surface partial backend outages and long-running requests, compact configuration
  controls, and preserve independently configured model contexts and sessions.
- Allow session-only changes at an unlisted running context, hide controls when
  that context is unknown, and prevent stale controller/status notices.
- Route optional additional Gufo backends by JSON model ID, including unrecorded
  endpoints; retain single-backend defaults and normalize projection aliases once.
- Collect metrics from every configured backend and show each ready engine in
  Live operations. Multi-model request analysis defaults to all models.
- Advertise config-specific context/session capabilities and invalidate memory-fit
  history when configurations, runtime identity, or successful-load memory figures change.
  Failed config discovery preserves history; session-disabled configs keep the
  driver's configured session argument.
- Limit chart responses to 10,000 buckets and reject larger allocations with `422`.
- Add an optional projection port: with `PROJECTION_PORT` set (for example
  `8082`), a second listener adds `"projection": true` to Chat Completions
  requests that leave it out, so clients get Gufo's runtime residual
  projection without changing their bodies; the main port then pins
  `"projection": false` on such requests instead, so a Gufo started with
  `--projection-default-on` cannot steer them, and
  both share the configured Gufo backends. Endpoints where Gufo ignores the field are
  refused on that port rather than run unsteered. Requests record their
  projection state (schema version 3 adds the column in place), with a `PROJ`
  badge, a request-detail row and a Projection activity filter.
- Keep projection out of sight for anyone not using it: the Projection
  insight tab and Activity filter appear only when `PROJECTION_PORT` is set,
  and the request detail lists projection only for requests that set the
  field. The schema still moves to version 3 on first start (one nullable
  column); older releases cannot open the database afterwards.
- Give the projection port its own model ids: `/v1/models` there lists each
  model with `PROJECTION_MODEL_SUFFIX` (default `-projection`) appended, and
  requests naming the alias are forwarded and recorded under the served id.
- Make the two listeners unmistakable: a page served by the projection port
  shows a "Projection port" badge, a violet top edge, tab title and favicon,
  and labels its base URL; each page also links the other port's URL. Both
  ports read one database, so either shows all traffic; a new Projection
  insight tab (`/api/projection`) compares plain and projected requests side
  by side per model (decode and prefill rates, TTFT, draft acceptance, cache
  hits, output length) from retained rows.
- Show what the cache is worth, like for like: the Cache panel adds a
  "First reply by prompt size" table comparing median time to first token for
  cache hits versus misses within prompt-size bands (<1k, 1k-4k, 4k-16k,
  16k-64k, 64k+), so short prompts are never averaged against long ones. Each
  median reports its own n (requests with both a cache result and a TTFT);
  bands without such requests are hidden and all-time bands cover retained
  rows only, like the other raw-row breakdowns.
- Make the prompt's cache share visible per request: the request detail shows
  a cached-versus-prefilled composition bar spelling out the identity
  "N from cache + M prefilled = prompt tokens" (prefilled is derived as
  prompt minus cached when Gufo reports no executed count), and the activity
  feed's HIT badge shows the reused share (for example `HIT 92%`) because a
  hit can reuse only part of a prompt.

## 0.5.0 — 2026-10-19

- Restore the full prompt for Messages requests after Gufo 0.12.0 stopped
  including cache reads in `input_tokens`: non-stream bodies settle the
  reporting era via the executed-prefill count, streamed full hits via
  `input_tokens: 0`, and ambiguous streamed partials keep the reported input.
  `prompt_tokens` keeps chat's full-prompt meaning and `context_used_pct`
  stays correct for cached conversations.
- Parse Gufo 0.13+'s merged `component-cache-v1` cache startup logs (one
  `configured` line covering RAM and disk plus the prepared backing), show
  the committed and long-term-pinned backing in the Cache panel, and reuse
  the previous snapshot's config when the startup line has scrolled out of
  the observer's log window (same Gufo version only).
- Verify Gufo 0.18.0 compatibility: consumed `llamacpp:*` series and
  HELP-line units are unchanged (two new prompt-lookup counters are not
  consumed), and versioned 0.18.0 captures extend the counter
  reconciliation to 154 executed + 294 cached = 448 full prompt tokens over
  ten requests.

## 0.4.0 — 2026-10-09

- Record usage, stop reason, and first-token timing for streamed `/v1/messages`
  (Gufo 0.10.0): the full `usage` and `stop_reason` arrive on the
  `message_delta` event; `text_delta`/`thinking_delta` count as the first token
  while `input_json_delta` tool arguments do not. `input_tokens` includes
  cached tokens, matching chat `prompt_tokens`.
- Verify Gufo 0.10.0 compatibility: the consumed `llamacpp:*` series and
  HELP-line units are unchanged, and versioned 0.10.0 captures extend the
  counter reconciliation to the now-streaming Messages endpoint (98 executed +
  98 cached = 196 full prompt tokens over ten requests).

## 0.3.0 — 2026-10-04

- Verify Gufo 0.7.0 compatibility: the consumed `llamacpp:*` series and
  HELP-line units are unchanged, and versioned 0.7.0 captures extend the
  counter reconciliation to the new cached-prompt counter.
- Parse Gufo 0.7.0's automatic and maximum RAM cache budgets in the cache
  observer (state schema 2; schema-1 snapshots remain readable) and show them
  in the Cache panel, which now explains that an explicit `--cache-ram-bytes`
  may exceed the automatic budget.
- Record speculative verification rounds (`draft_rounds`) from terminal
  `timings` for endpoints without a `usage.gufo` block.
- Recommend Gufo 0.5.0 or later in documentation; 0.4.0 is flagged "DO NOT
  USE" upstream.
- Proxy Gufo WebSocket text and binary messages in both directions, forwarding
  authorization, queries, and subprotocols without capturing message content.
- Handle WebSocket disconnects without noisy errors, preserve Uvicorn lifecycle
  logs without logging WebSocket content, and reject non-HTTP(S) upstream URLs.

## 0.2.1 — 2026-10-02

- Separate execution sessions from conversation-cache limits and budgets in the
  Cache panel. Keep retained checkpoint occupancy explicitly unavailable.
- Add hover explanations for summary cards, chart metrics, activity fields,
  request timings, scheduler counters, cache diagnostics, and extra Gufo metrics.
  Explain formulas, units, coverage limits, and unknown measurements.

## 0.2.0 — 2026-10-01

- Support Gufo 0.4.0 prefill-only token counters while preserving older server
  accounting. Hide unattributed-token estimates while upstream work is pending.
- Show Gufo-wide processing and deferred request counts, with explicit feature
  availability when metrics are missing.
- Add an optional host cache observer and Cache panel diagnostics: capacity
  budgets, observed RAM entry-limit and disk LRU evictions, skipped captures,
  and recent event timestamps. Counts cover retained logs; occupied RAM slots
  and suppressed RAM byte-limit removals remain unavailable.
- Show transient cached / processed / total prefill progress for streams where
  clients request `return_progress: true`.
- Refresh dashboard assets after upgrades and document log-level coverage,
  observer setup, API fields, and privacy boundaries.
- Add versioned Gufo 0.4.0 captures and regression tests for counter accounting,
  streaming progress, cache diagnostics, stale data, and privacy filtering.

## 0.1.0 — 2026-09-30

Initial tagged release of the dashboard, inference proxy, statistics storage,
and optional question-and-answer capture.
