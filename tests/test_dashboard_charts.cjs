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
