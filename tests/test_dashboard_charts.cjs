const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

const script = readFileSync(join(__dirname, "../app/static/observability.js"), "utf8");
const chart = runInNewContext(script + "\ngufoChartModel", { window: {} });

test("throughput and latency panels group by metric family, not units alone", () => {
  assert.equal(chart.family("decode_tps_p50", "tok/s"), chart.family("decode_tps", "tok/s"));
  assert.notEqual(chart.family("prefill_tps", "tok/s"), chart.family("decode_tps", "tok/s"));
  assert.equal(chart.family("ttft_p50_ms", "ms"), chart.family("ttft_p95_ms", "ms"));
  assert.notEqual(chart.family("latency_avg_ms", "ms"), chart.family("ttft_p50_ms", "ms"));
});

test("the typical TTFT scale keeps extreme values out of the connected line", () => {
  const reference = [23, 24, 25, 24, null, 26, 25];
  const ceiling = chart.typicalTtftCeiling(reference, [23, 48, 60, 70_000]);
  assert.ok(ceiling >= 60 && ceiling < 100);
  assert.equal(chart.plotValue(23, ceiling), 23);
  assert.equal(chart.plotValue(70_000, ceiling), null);
  assert.equal(chart.plotValue(70_000, null), 70_000);
  assert.equal(chart.typicalTtftCeiling(reference, [23, 34]), null);
  assert.equal(chart.typicalTtftCeiling([0, null], [70_000]), null);
});

test("known zero and single medians survive while missing and sparse tails leave gaps", () => {
  assert.equal(chart.measurement("ttft_p50_ms", 0, 1), 0);
  assert.equal(chart.measurement("ttft_p50_ms", null, 0), null);
  assert.equal(chart.measurement("ttft_p95_ms", 0, 19), null);
  assert.equal(chart.measurement("ttft_p95_ms", 0, 20), 0);
  assert.equal(chart.hasSamples(9, chart.tailSamples.decodeBand), false);
  assert.equal(chart.hasSamples(10, chart.tailSamples.decodeBand), true);
  assert.equal(chart.plotValue(null, 50), null);
});

test("scatter fits the selected finite points including real zeroes and singleton domains", () => {
  const rows = [{ x: 0, y: 0 }, { x: 100, y: 25 }, { x: 100, y: null }, { x: null, y: 5 }, { x: 400, y: 70_000 }];
  const selected = chart.selectPoints(rows, (r) => r.x, (r) => r.y, { left: 0, right: 200, bottom: 0, top: 30 });
  assert.equal(selected.length, 2);
  assert.equal(selected[0], rows[0]);
  assert.equal(selected[1], rows[1]);
  const axis = chart.domain(selected.map((r) => r.y));
  assert.equal(axis.min, 0);
  assert.ok(axis.max > 25 && axis.max < 30);
  assert.ok(chart.domain([1500]).min < 1500 && chart.domain([1500]).max > 1500);
});

const appScript = readFileSync(join(__dirname, "../app/static/app.js"), "utf8");
const refreshModelsSource = appScript.slice(appScript.indexOf("  async function refreshModels()"), appScript.indexOf('  $("pause").addEventListener'));

test("dual-model setup shows all traffic by default and preserves a chosen filter", async () => {
  const state = { model: null, modelAutomatic: true };
  const modelSel = { dataset: {} };
  let serving = ["qwen", "inkling"];
  const refreshModels = runInNewContext(refreshModelsSource + "\nrefreshModels", {
    state, modelSel, esc: (s) => s,
    api: async () => ({ models: [...serving], current: serving[0], serving }),
    observability: { clearDrilldown() {} }, resetData() {}, resetFeed() {},
  });
  await refreshModels();
  assert.equal(modelSel.value, "");
  assert.match(modelSel.innerHTML, /inkling \(serving\)/);
  // Automatically follow a config change, but never replace a user's choice.
  serving = ["qwen"];
  await refreshModels();
  assert.equal(modelSel.value, "qwen");
  state.modelAutomatic = false;
  state.model = "inkling";
  serving = ["qwen", "inkling"];
  await refreshModels();
  assert.equal(modelSel.value, "inkling");
});

const operationsSource = appScript.slice(appScript.indexOf('  function scopedFlights'), appScript.indexOf('  function renderStatus'));
const operations = runInNewContext(operationsSource + '\n({scopedFlights, flightSummary, backendHealth})');

const renderConfigSource = appScript.slice(appScript.indexOf("  function renderConfigControls(info)"), appScript.indexOf("  function renderContextControls()"));
test("config controls follow capabilities instead of config order", () => {
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, { dataset: {}, replaceChildren() {} });
    return elements.get(id);
  };
  const render = runInNewContext(renderConfigSource + "\nrenderConfigControls", {
    $: get, state: { models: [], configChoice: null },
    Option: function (label, value) { this.label = label; this.value = value; },
  });
  const configs = [{ name: "first", label: "First" }, { name: "second", label: "Second" }];
  assert.equal(render({ configs, config: "second", context_control: true }), true);
  assert.equal(get("context-block").hidden, false);
  assert.equal(render({ configs, config: "first", context_control: false }), false);
  assert.equal(get("context-block").hidden, true);
  // An older controller without config capabilities still works.
  assert.equal(render({}), true);
  assert.equal(get("context-block").hidden, false);
  assert.equal(get("config-block").hidden, true);
});


const renderContextSource = appScript.slice(appScript.indexOf("  function renderContextControls()"), appScript.indexOf("  async function refreshContext()"));
test("session_control false hides session controls and does not request a session-only restart", () => {
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, { dataset: {}, replaceChildren() {} });
    return elements.get(id);
  };
  const info = {available: true, context_tokens: 4096, profiles: [4096, 8192], sessions: 1, session_profiles: [1, 2], session_control: false};
  const state = {contextInfo: info, status: {online: true, context_length:4096}, contextChoice:4096, sessionsChoice:2};
  const render = runInNewContext(renderContextSource + "\nrenderContextControls", {
    $:get, state, isNum:Number.isFinite, renderConfigControls:()=>true, backendHealth: operations.backendHealth,
    contextLabel:String, contextOption:String, sessionsLabel:String,
    sessionsFor:()=>2, fitVerdict:()=>"fits", fitSuffix:{fits:""}, fitNote:()=>"fits",
    Option:function(label,value){this.label=label;this.value=value;},
  });
  render();
  assert.equal(get("sessions-wrap").hidden,true);
  assert.equal(get("context-fit").hidden,true);
  assert.equal(get("context-apply").disabled,true);
  info.model_sessions = {inkling: 8, qwen: 4};
  info.model_contexts = {inkling: 65536, qwen: 131072};
  render();
  // Per-model sizes live on the backend rows; without a config label the summary stays empty.
  assert.equal(get("config-summary").textContent, "");
  info.config = "dual"; info.configs = [{name: "dual", label: "Inkling + Qwen"}];
  render();
  assert.equal(get("config-summary").textContent, "Inkling + Qwen");
  assert.equal(get("sessions-wrap").hidden, true);
  delete info.session_control;
  render();
  assert.equal(get("sessions-wrap").hidden,false);
  assert.equal(get("context-fit").hidden,false);
  assert.equal(get("context-apply").disabled,false);
});

const activeSource = appScript.slice(appScript.indexOf('  // One fixed-height row per request'), appScript.indexOf('  // Request warning preferences'));
test('active prompts escape HTML, preserve line breaks and show truncation', () => {
  const render = runInNewContext(activeSource + '\nactiveRequestHtml', {
    esc: (s) => String(s).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;'),
    ENDPOINT_SHORT: {'/v1/chat/completions': 'chat'}, fDur: () => '12s', state: {longRequestMinutes: 5},
  });
  const row = render({model: 'inkling', endpoint: '/v1/chat/completions', phase: 'generating', elapsed_ms: 12000, question: '<script>unsafe</script>\nnext line', question_truncated: true});
  assert.ok(row.includes('&lt;script&gt;unsafe&lt;/script&gt;\nnext line'));
  assert.ok(!row.includes('<script>'));
  assert.ok(row.includes('Prompt truncated'));
  assert.ok(row.includes('generating'));
  assert.ok(render({endpoint: '/completion'}).includes('Prompt text is unavailable'));
});

test('active rows show a one-line preview past boilerplate, phase and prefill progress', () => {
  const render = runInNewContext(activeSource + '\nactiveRequestHtml', {
    esc: String, ENDPOINT_SHORT: {'/v1/chat/completions': 'chat'}, fDur: () => '6m 0s',
    fCompact: (v) => `${v / 1000}K`, state: {longRequestMinutes: 5},
  });
  const question = 'Return valid json only.\n\n## MISSION\n\nConsolidate durable knowledge\nabout this codebase.';
  const row = render({model: 'inkling', endpoint: '/v1/chat/completions', phase: 'prefill', elapsed_ms: 360000, question,
    prompt_progress: {cache: 10000, processed: 30000, total: 40000}});
  assert.equal(row.match(/class="active-prompt-preview">([^<]*)</)[1], 'Consolidate durable knowledge about this codebase.');
  assert.ok(row.includes(question), 'the expanded prompt keeps the original text');
  assert.ok(row.includes('request-long'));
  assert.ok(row.includes('phase-prefill'));
  assert.ok(row.includes('10K cached · 30K of 40K processed'));
  assert.ok(row.includes('width:25.0%') && row.includes('width:50.0%'));
  assert.ok(row.includes('inkling'));
  assert.ok(!render({model: 'inkling', elapsed_ms: 1000, question: 'hi'}, false).includes('inkling'));
  assert.ok(render({phase: 'bogus', elapsed_ms: 1000}).includes('phase-waiting'));
  // A prompt that is only boilerplate still previews something.
  assert.equal(render({elapsed_ms: 1, question: '## Task'}).match(/class="active-prompt-preview">([^<]*)</)[1], '## Task');
});

test('backend rows name address-only servers and show each model context and sessions', () => {
  const elements = new Map();
  const get = (id) => { if (!elements.has(id)) elements.set(id, {}); return elements.get(id); };
  const ctx = {
    $: get, esc: String, isNum: Number.isFinite, contextLabel: (t) => `${t / 1024}K`, sessionsLabel: (n) => `${n} sessions`,
    state: {contextInfo: {model_contexts: {qwen: 131072, inkling: 65536}, model_sessions: {qwen: 4, inkling: 8},
      config: 'dual', configs: [{name: 'dual', models: ['qwen', 'inkling']}]}},
  };
  const render = runInNewContext(operationsSource + '\nrenderAvailability', ctx);
  const status = {per_model: {qwen: {}}, backends: [
    {id: '1', address: 'localhost:8080', model: null, online: false},
    {id: '2', address: 'localhost:8086', model: 'qwen', online: true},
    {id: '3', address: 'localhost:8087', model: 'inkling', online: true},
  ]};
  render(status);
  const html = get('backend-status').innerHTML;
  assert.ok(html.includes('localhost:8080') && html.includes('Not used by the loaded config') && html.includes('>Off<'));
  assert.ok(!html.includes('Backend 1'));
  assert.ok(html.includes('128K context · 4 sessions · localhost:8086'));
  assert.ok(html.includes('64K context · 8 sessions'));
  // With two engines serving, model rows move into their readings blocks.
  status.per_model = {qwen: {}, inkling: {}};
  render(status);
  assert.ok(!get('backend-status').innerHTML.includes('128K context'));
});

test('dual-model context and session selections stay editable while both engines are active', () => {
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, { dataset: {}, replaceChildren() {} });
    return elements.get(id);
  };
  const info = {available: true, context_tokens: 131072, profiles: [65536, 131072], sessions: 4, session_profiles: [1, 4], context_control: true, session_control: true};
  const state = {contextInfo: info, status: {online: true, per_model: {qwen: {online: true, context_length: 131072}, inkling: {online: true, context_length: 131072}}}, contextChoice: 65536, sessionsChoice: 1};
  const render = runInNewContext(renderContextSource + '\nrenderContextControls', {
    $:get, state, isNum:Number.isFinite, renderConfigControls:()=>true, backendHealth: operations.backendHealth,
    contextLabel:String, contextOption:String, sessionsLabel:String,
    sessionsFor:()=>1, fitVerdict:()=> 'unknown', fitSuffix:{unknown:''}, fitNote:()=> 'Not measured',
    Option:function(label,value){this.label=label;this.value=value;},
  });
  render();
  assert.equal(get('context-select').value, '65536');
  assert.equal(get('sessions-select').value, '1');
  assert.equal(get('context-apply').disabled, false);
  assert.match(get('context-current').textContent, /active/);
  state.status.per_model.inkling.context_length = 65536;
  render();
  assert.match(get('context-current').textContent, /loading/);
});

// Keep the fixed operational fixture in this tracked test so packaging cannot omit it.
const liveFixture = {
  "config": {
    "config": "dual",
    "configs": [
      {
        "name": "dual",
        "models": [
          "qwen",
          "inkling"
        ]
      }
    ]
  },
  "status": {
    "online": true,
    "backends": [
      {
        "id": "1",
        "model": "flash",
        "online": false
      },
      {
        "id": "2",
        "model": "qwen",
        "online": true
      },
      {
        "id": "3",
        "model": "inkling",
        "online": false
      }
    ],
    "in_flight": {
      "items": [
        {
          "id": 1,
          "model": "qwen",
          "phase": "generating",
          "elapsed_ms": 12000
        },
        {
          "id": 2,
          "model": "inkling",
          "phase": "waiting",
          "elapsed_ms": 600000
        },
        {
          "id": 3,
          "model": "inkling",
          "phase": "waiting",
          "elapsed_ms": 30000
        }
      ]
    }
  },
  "expected": {
    "total": 3,
    "oldest_ms": 600000,
    "long_running": 1,
    "qwen_count": 1,
    "qwen_oldest_ms": 12000,
    "ready": 1,
    "expected_backends": 2
  }
};
test('live operations uses the same model scope for count, age and long-running requests', () => {
  const {status, expected} = liveFixture;
  const all = operations.flightSummary(operations.scopedFlights(status, ''), 5);
  assert.equal(all.count, expected.total);
  assert.equal(all.oldest, expected.oldest_ms);
  assert.equal(all.longRunning, expected.long_running);
  const qwen = operations.flightSummary(operations.scopedFlights(status, 'qwen'), 5);
  assert.equal(qwen.count, expected.qwen_count);
  assert.equal(qwen.oldest, expected.qwen_oldest_ms);
  assert.equal(qwen.longRunning, 0);
  const missing = operations.flightSummary(operations.scopedFlights(status, 'missing'), 5);
  assert.equal(missing.count, 0);
  assert.equal(missing.oldest, null);
  assert.equal(operations.flightSummary([{elapsed_ms:300000}],5).longRunning,1);
  assert.equal(operations.flightSummary([{elapsed_ms:299999}],5).longRunning,0);
});

test('availability distinguishes a partial outage from a standby backend and recovers', () => {
  const {status, config, expected} = structuredClone(liveFixture);
  const partial = operations.backendHealth(status, config);
  assert.equal(partial.status, 'degraded');
  assert.equal(partial.ready, expected.ready);
  assert.equal(partial.total, expected.expected_backends);
  assert.equal(partial.rows[0].standby, true);
  status.backends[2].online = true;
  assert.equal(operations.backendHealth(status, config).status, 'online');
  status.backends[1].online = false;
  status.backends[2].online = false;
  assert.equal(operations.backendHealth(status, config).status, 'offline');
  assert.equal(operations.backendHealth(status, {...config, switching:true}).status, 'switching');
  status.backends = status.backends.slice(0,2);
  assert.ok(operations.backendHealth(status, config).rows.some((row)=>row.model==='inkling' && !row.online));
  assert.equal(operations.backendHealth({online:false, backends:[{online:null}]}, null).status, 'checking');
});


test('session-only UI uses the real config renderer and rejects an unknown running context', () => {
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, {dataset:{}, replaceChildren(){}});
    return elements.get(id);
  };
  const info = {available:true, config:'dual', configs:[{name:'dual',label:'Dual'}], context_tokens:100000, context_control:false, session_control:true, sessions:1, session_profiles:[1,4], profiles:[65536,131072]};
  const state = {contextInfo:info, contextChoice:null, sessionsChoice:4, status:{online:true}, contextRequesting:false};
  const render = runInNewContext(renderConfigSource + renderContextSource + '\nrenderContextControls', {
    $:get, state, isNum:Number.isFinite, backendHealth:operations.backendHealth,
    contextLabel:String, contextOption:String, sessionsLabel:String,
    sessionsFor:()=>4, fitVerdict:()=> 'unknown', fitSuffix:{unknown:''}, fitNote:()=>'',
    Option:function(label,value){this.label=label;this.value=value;},
  });
  render();
  assert.equal(get('context-select-wrap').hidden,true);
  assert.equal(get('context-block').hidden,false);
  assert.equal(get('sessions-wrap').hidden,false);
  assert.equal(get('context-apply').disabled,false);
  info.context_tokens = null;
  render();
  assert.equal(get('context-apply').disabled,true);
  info.switching = true;
  render();
  assert.equal(get('config-notice').hidden,false);
  state.contextInfo = {available:false};
  render();
  assert.equal(get('config-notice').hidden,true);
  assert.equal(get('config-notice').textContent,'');
});

test('unavailable prompt copy reflects capture state and Unicode previews preserve characters', () => {
  const state = {longRequestMinutes:5, status:{content_capture:{enabled:true}}};
  const render = runInNewContext(activeSource + '\nactiveRequestHtml', {
    state, esc:String, ENDPOINT_SHORT:{}, fDur:()=> '1s',
  });
  const row = render({question:'x'.repeat(159)+'😀z',elapsed_ms:1000});
  const preview = row.match(/class="active-prompt-preview">([^<]*)</)[1];
  assert.equal(preview, 'x'.repeat(159)+'😀…');
  assert.ok(!render({}).includes('Enable content capture'));
  state.status.content_capture.enabled = false;
  assert.ok(render({}).includes('Enable content capture'));
});

test('stale status cannot repaint the unreachable header', () => {
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, {textContent:'dashboard unreachable'});
    return elements.get(id);
  };
  const state = {refreshErrors:new Set(['/api/status'])};
  const render = runInNewContext(operationsSource + '\nrenderAvailability', {$:get,state});
  render({online:true});
  assert.equal(get('status-text').textContent,'dashboard unreachable');
  state.refreshErrors.clear();
  render({online:true});
  assert.equal(get('status-text').textContent,'online');
});

test('context refresh neither fetches model listings nor repaints stale availability', async () => {
  let renders = 0;
  const state = {status:{online:true},contextError:''};
  const source = appScript.slice(appScript.indexOf('  async function refreshContext()'), appScript.indexOf('  let requestedConfig'));
  const refresh = runInNewContext(source+'\nrefreshContext', {
    state, api:async()=>({available:false}), renderContextControls:()=>renders++,
    fetch:()=>{throw new Error('unnecessary model listing fetch');},
    renderAvailability:()=>{throw new Error('stale header repaint');},
  });
  await refresh();
  assert.equal(renders,1);
  assert.equal(state.contextInfo.available,false);
});

test('test panel offers every serving model and keeps the pick while it serves', () => {
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, {dataset: {}, replaceChildren(...opts) { this.options = opts; }});
    return elements.get(id);
  };
  const source = appScript.slice(appScript.indexOf('  // Every ready model can be tested'), appScript.indexOf('  $("test-model-select").addEventListener'));
  const state = {testModel: null, testPending: false};
  const render = runInNewContext(source + '\nrenderTestModels', {$: get, state, Option: function (label, value) { this.label = label; this.value = value; }});
  const both = {online: true, model: 'qwen', per_model: {qwen: {}, inkling: {}}};
  render(both);
  assert.equal(state.testModel, 'qwen');
  assert.equal(get('test-model-wrap').hidden, false);
  assert.deepEqual(get('test-model-select').options.map((o) => o.value), ['qwen', 'inkling']);
  assert.equal(get('test-heading').textContent, 'Test a model');
  state.testModel = 'inkling';
  render(both);
  assert.equal(state.testModel, 'inkling', 'a refresh keeps the pick');
  render({online: true, model: 'qwen', per_model: {qwen: {}}});
  assert.equal(state.testModel, 'qwen', 'falls back when the pick stops serving');
  assert.equal(get('test-model-wrap').hidden, true);
  assert.equal(get('test-model').textContent, 'qwen');
  render({online: true, model: 'solo'});
  assert.equal(state.testModel, 'solo');
  assert.equal(get('test-send').disabled, false);
  render({online: false, model: null});
  assert.equal(get('test-send').disabled, true);
});

const loraSource = appScript.slice(appScript.indexOf('  const adapterName ='), appScript.indexOf('  // Shown only to operators who use adapters'))
  + appScript.slice(appScript.indexOf('  function testLoraChoices('), appScript.indexOf('  function renderTestLora('));
const loraUi = runInNewContext(loraSource + '\n({loraText, loraEngines, testLoraChoices})', {});

test('adapter text names each file and scale, and says when none applied', () => {
  assert.equal(loraUi.loraText([]), 'Off (stock)');
  assert.equal(loraUi.loraText([{id: 0, name: 'edit.gguf', scale: 1.5}, {id: 3, name: null, scale: 1}]), 'edit ×1.5 + adapter 3 ×1');
});

test('the test panel offers defaults, stock, each adapter and main-port aliases', () => {
  const status = {
    online: true, model: 'solo', per_model: {}, lora_adapters: [{id: 0, name: 'edit.gguf', scale: 0}],
    lora_aliases: [{id: 'styled', model: 'solo'}, {id: 'else', model: 'other'}], listener: {projection: false},
  };
  const choices = loraUi.testLoraChoices(status, 'solo');
  assert.equal(choices.map((c) => c.label).join('|'), 'Server default|Off · stock|edit ×1|Alias styled');
  assert.equal(JSON.stringify(choices.map((c) => c.body)), JSON.stringify([{}, {lora: [{id: 0, scale: 0}]}, {lora: [{id: 0, scale: 1}]}, {model: 'styled'}]));
  assert.ok(!loraUi.testLoraChoices({...status, listener: {projection: true}}, 'solo').some((c) => c.label.startsWith('Alias')));
  assert.equal(loraUi.testLoraChoices({online: true, model: 'solo', lora_adapters: []}, 'solo').length, 0);
});
