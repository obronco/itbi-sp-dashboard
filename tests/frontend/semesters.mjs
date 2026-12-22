import assert from "node:assert/strict";
import { renderCharts } from "../../assets/js/charts.js";

const nodes = new Map();
function $(id) {
  if (!nodes.has(id))
    nodes.set(id, {
      setAttribute(key, value) {
        this[key] = value;
      },
    });
  return nodes.get(id);
}
globalThis.window = globalThis;
globalThis.Chart = class {
  constructor(canvas, config) {
    Object.assign(this, config);
  }
};
const charts = {};
const rows = [2, 3, 4, 5].map((n, i) => ({ sem: [20231, 20232, 20241, 20242][i], n, p25: 80 + i, med: 100 + i, p75: 120 + i }));
const render = () =>
  renderCharts({
    $,
    charts,
    state: { view: "imovel" },
    wBase: "address",
    wCity: "city",
    m2: "preco_m2",
    src: "v_base",
    selYears: [2023],
    maxDataTransacao: "2025-10-01",
    fmt: (v) => String(Math.round(v)),
    fmtMoney: String,
    q: async (sql) => (sql.includes("FROM filt") ? rows : rows.map((r) => ({ ...r, n: 50 }))),
  });
await render();
const line = charts.m2.data.datasets[0];
assert.deepEqual(line.data, [null, 101, 102, 103]);
const datasets = charts.m2.data.datasets;
assert.equal(datasets.length, 6);
assert.deepEqual(datasets[1].data, [null, 81, 82, 83]);
assert.deepEqual(datasets[2].data, [null, 121, 122, 123]);
assert.equal(datasets[2].fill, "-1");
assert.equal(datasets[4].data[0], 80);
const tooltip = charts.m2.options.plugins.tooltip;
assert.equal(tooltip.filter({ datasetIndex: 1 }), false);
assert.deepEqual(tooltip.callbacks.label({ datasetIndex: 0, dataIndex: 2 }), [
  "Seleção (n=4) · Amostra limitada", "P25  82", "P50  102", "P75  122",
]);
assert.deepEqual(line.pointStyle, ["circle", "triangle", "triangle", "circle"]);
assert.equal($("#m2-sample").hidden, false);
assert.match($("#chart-m2")["aria-label"], /102 \(4 vendas\) · Amostra limitada/);
assert.doesNotMatch($("#m2-delta").textContent, /%/);
rows.forEach((r) => (r.n = 5));
await render();
assert.equal($("#m2-sample").hidden, true);
assert.match($("#m2-delta").textContent, /3%/);
