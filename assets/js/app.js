import { avaliar } from "./avaliacao.js";
import { areaCondition, bands, setupAreaDraft } from "./area.js";
import { setupSaved } from "./saved.js";
import { cadastro, displaySQL, unitPredicate } from "./cadastro.js";
import { renderCharts } from "./charts.js";
import { createMap } from "./map.js";
import { renderFicha } from "./property.js";
import { exportCsv } from "./exports.js";
import { resolveRua, RUA_STOPWORDS } from "./search.js";
import { appendYears, importParquets } from "./database.js";
import { materialize } from "./queries.js";
import { initialState, ordering, safe } from "./state.js";

// One parquet per payment year + manifest.json (see scripts/preprocess_itbi.py)
const DATA_URL = "./parquet/";
const LEGACY_PARQUET_URL = "./itbi_sp_5y.parquet"; // single-file layout, if there's no manifest
// setor+quadra (first 6 SQL digits) → centroid, distrito, subprefeitura
const GEO_URL = "./geo/quadras_geo.parquet";

const $ = (s) => document.querySelector(s);
const fmt = (n, d = 0) =>
  n == null || Number.isNaN(n) ? "—" : new Intl.NumberFormat("pt-BR", { maximumFractionDigits: d }).format(n);
const fmtMoney = (n) =>
  n == null || Number.isNaN(n)
    ? "—"
    : new Intl.NumberFormat("pt-BR", { style: "currency", currency: "BRL", maximumFractionDigits: 0 }).format(
        n,
      );
const fmtCompact = (n) =>
  n == null || Number.isNaN(n)
    ? "—"
    : new Intl.NumberFormat("pt-BR", { notation: "compact", maximumFractionDigits: 1 }).format(n);

let db, conn;
let charts = {};

const MESES = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"];
let ipcaBase = null; // 'YYYY-MM' the IPCA-adjusted values are expressed in
let manifest = null; // parquet/manifest.json, or null for the single-file layout
const loadedYears = new Set();
const fetchBuf = (url) =>
  fetch(url).then((r) => {
    if (!r.ok) throw new Error(`Falha ao baixar ${url} (${r.status})`);
    return r.arrayBuffer();
  });
const manifestFetch = fetch(DATA_URL + "manifest.json")
  .then((r) => (r.ok ? r.json() : null))
  .catch(() => null);
const geoFetch = fetch(GEO_URL)
  .then((r) => (r.ok ? r.arrayBuffer() : null))
  .catch(() => null);
const ipcaFetch = manifestFetch
  .then((m) => (m && m.ipca ? fetch(DATA_URL + m.ipca.file).then((r) => (r.ok ? r.json() : null)) : null))
  .catch(() => null);
// newest initial year starts downloading alongside the DuckDB engine
let firstYearFetch = null;
manifestFetch.then((m) => {
  if (m) firstYearFetch = fetchBuf(DATA_URL + initialYears(m)[0].file);
});
const firstFetch = (entry) =>
  entry ? firstYearFetch || fetchBuf(DATA_URL + entry.file) : fetchBuf(LEGACY_PARQUET_URL);

// Manifests before the history existed have no "default": every year is one
const isDefaultYear = (e) => e.default ?? true;

// Years to load up front, newest first: the ones a shared link filters on
// (?ano=), else the default (recent) years. Older years load on demand.
function initialYears(m) {
  const want = new Set(
    (new URLSearchParams(location.search).get("ano") || "").split("|").filter(Boolean).map(Number),
  );
  const pick = want.size ? m.years.filter((e) => want.has(e.year)) : m.years.filter(isDefaultYear);
  return (pick.length ? pick : m.years.filter(isDefaultYear)).sort((a, b) => b.year - a.year);
}

// Serialize batches so overlapping requests cannot insert the same year twice.
let loadQueue = Promise.resolve();
function loadYears(years) {
  loadQueue = loadQueue.then(() => loadYearsNow(years)).catch(console.error);
  return loadQueue;
}
async function loadYearsNow(years) {
  const todo = manifest.years
    .filter((e) => years.includes(e.year) && !loadedYears.has(e.year))
    .sort((a, b) => b.year - a.year);
  if (!todo.length) return;
  const banner = $("#load-banner");
  banner.classList.remove("err");
  const failed = [];
  let finished = 0;
  const progress = () => {
    banner.textContent = `Exibindo dados parciais. Baixando anos anteriores… ${finished}/${todo.length}`;
  };
  banner.hidden = false;
  progress();
  const downloads = await Promise.allSettled(todo.map(async (e) => {
    try {
      const buf = await fetchBuf(DATA_URL + e.file);
      await db.registerFileBuffer(e.file, new Uint8Array(buf));
    } finally {
      finished++;
      progress();
    }
  }));
  const ready = todo.filter((e, i) => {
    if (downloads[i].status === "fulfilled") return true;
    console.error(downloads[i].reason);
    failed.push(e.year);
    return false;
  });
  banner.textContent = "Exibindo dados parciais. Integrando anos anteriores…";
  await appendYears(conn, ready, loadedYears, failed);
  if (todo.some((e) => loadedYears.has(e.year))) {
    markLoadedYears();
    await buildRuaWords();
    updateSuggestions?.();
    await refreshOptionCounts();
    scheduleRefresh();
  }
  if (failed.length) {
    banner.textContent = `Não foi possível carregar ${failed.join(", ")} — os números abaixo não incluem ${failed.length > 1 ? "esses anos" : "esse ano"}. Recarregue a página para tentar de novo.`;
    banner.classList.add("err");
    banner.append(button("Tentar novamente", () => loadYears(failed)));
  } else {
    banner.hidden = true;
  }
}

// Year options show which years still need downloading; the history button
// disappears once everything is in
function markLoadedYears() {
  if (!manifest) return;
  for (const o of $("#f-ano").options) {
    const e = manifest.years.find((x) => x.year === +o.value);
    o.textContent = loadedYears.has(+o.value) ? o.value : `${o.value} ↓ ${fmt(e.bytes / 1e6, 1)} MB`;
  }
  const pending = manifest.years.filter((e) => !loadedYears.has(e.year));
  const btn = $("#btn-history");
  btn.hidden = !pending.some((e) => !isDefaultYear(e));
  const hist = manifest.years.filter((e) => !isDefaultYear(e));
  if (hist.length) {
    const ys = hist.map((e) => e.year);
    btn.textContent = `Incluir anos anteriores ${Math.min(...ys)}–${Math.max(...ys)} (${fmt(hist.reduce((t, e) => t + e.bytes, 0) / 1e6, 0)} MB)`;
  }
}

async function initDuckDB() {
  const msg = $("#load-msg");
  msg.textContent = "Preparando a busca…";
  // +esm rebundle resolves apache-arrow for the browser
  const mod = await import("https://cdn.jsdelivr.net/npm/@duckdb/duckdb-wasm@1.29.0/+esm");
  const { getJsDelivrBundles, selectBundle, AsyncDuckDB, ConsoleLogger } = mod;
  if (typeof getJsDelivrBundles !== "function" || typeof selectBundle !== "function") {
    console.error("DuckDB module:", mod);
    throw new Error(
      "DuckDB-WASM ESM load failed (getJsDelivrBundles/selectBundle missing). " +
        "Keys: " +
        Object.keys(mod).join(", "),
    );
  }
  const bundles = getJsDelivrBundles();
  const bundle = await selectBundle(bundles);
  // Worker must be same-origin → wrap CDN worker URL in a Blob
  const worker_url = URL.createObjectURL(
    new Blob([`importScripts("${bundle.mainWorker}");`], { type: "text/javascript" }),
  );
  const worker = new Worker(worker_url);
  const logger = new ConsoleLogger();
  db = new AsyncDuckDB(logger, worker);
  await db.instantiate(bundle.mainModule, bundle.pthreadWorker);
  URL.revokeObjectURL(worker_url);
  conn = await db.connect();

  msg.textContent = "Baixando dados…";
  const geoRes = geoFetch;
  manifest = await manifestFetch;
  const first = manifest ? initialYears(manifest)[0] : null;
  const buf = await firstFetch(first);

  // Region lookup is optional: without it the dashboard still works, just
  // with empty distrito/subprefeitura
  const geoBuf = await geoRes;
  if (geoBuf) {
    await db.registerFileBuffer("geo.parquet", new Uint8Array(geoBuf));
    await conn.query(`CREATE TABLE geo AS SELECT * FROM read_parquet('geo.parquet')`);
  } else {
    console.warn("Sem " + GEO_URL + " — distrito/subprefeitura indisponíveis");
    await conn.query(
      `CREATE TABLE geo (sq VARCHAR, lat FLOAT, lon FLOAT, distrito VARCHAR, subpref VARCHAR)`,
    );
  }

  msg.textContent = "Organizando vendas…";
  const file = first ? first.file : "itbi.parquet";
  await db.registerFileBuffer(file, new Uint8Array(buf));
  await importParquets(conn, [file], true);
  if (first) loadedYears.add(first.year);

  // useful indexes-ish via views
  await conn.query(`
    CREATE VIEW v_base AS
    SELECT
      *,
      CASE WHEN proporcao BETWEEN 0.01 AND 100.5 THEN proporcao ELSE NULL END AS proporcao_ok
    FROM itbi
    WHERE valor_transacao > 0;
  `);

  // Inflation-adjusted twin of v_base: values in R$ of the latest IPCA
  // month, by the month of the deal (factor 1 when unknown)
  const ipca = await ipcaFetch;
  await conn.query(`CREATE TABLE ipca (ym VARCHAR, f DOUBLE)`);
  if (ipca) {
    const rows = Object.entries(ipca.factors)
      .map(([m, f]) => `('${m}', ${f})`)
      .join(",");
    await conn.query(`INSERT INTO ipca VALUES ${rows}`);
    ipcaBase = ipca.base;
    const [y, m] = ipca.base.split("-");
    $("#ipca-label").textContent = `Corrigir pelo IPCA · ${MESES[+m - 1]}/${y}`;
  } else {
    $("#f-ipca").disabled = true;
    $("#ipca-label").textContent = "IPCA indisponível";
  }
  await conn.query(`
    CREATE VIEW v_real AS
    SELECT v.* REPLACE (v.valor_transacao * coalesce(i.f, 1) AS valor_transacao,
                        v.preco_m2 * coalesce(i.f, 1) AS preco_m2)
    FROM v_base v LEFT JOIN ipca i ON i.ym = strftime(v.data_transacao, '%Y-%m')
  `);

  await buildRuaWords();
}

// One row per (street, word) for fuzzy logradouro search; connectives dropped.
// Rebuilt as each year loads, so new streets become searchable.
async function buildRuaWords() {
  await conn.query(`
    CREATE OR REPLACE TABLE rua_words AS
    SELECT DISTINCT logradouro, w FROM (
      SELECT logradouro,
             unnest(string_split(trim(regexp_replace(upper(logradouro), '[^A-Z0-9]+', ' ', 'g')), ' ')) AS w
      FROM (SELECT DISTINCT logradouro FROM itbi WHERE logradouro IS NOT NULL)
    )
    WHERE w NOT IN ('', ${[...RUA_STOPWORDS].map((x) => `'${x}'`).join(",")});
  `);
}

// Full word → abbreviation used by the Prefeitura's logradouro names
function esc(s) {
  return String(s).replace(/'/g, "''");
}

const ATIP_K = 3,
  ATIP_MIN_N = 5;
let maxDataTransacao = null; // 'YYYY-MM-DD', latest deal in the data

// CEP / logradouro / número conditions
function addressParts(ruaSql) {
  const parts = [];
  if (state.cadastro) parts.push(unitPredicate(state.cadastro));
  // CEP: digits only; 8 = exact, 5–7 = prefix (neighborhood-ish)
  const cepRaw = $("#f-cep").value.replace(/\D/g, "");
  if (cepRaw.length >= 8) {
    parts.push(`cep = '${esc(cepRaw.slice(0, 8))}'`);
  } else if (cepRaw.length >= 5) {
    parts.push(`cep LIKE '${esc(cepRaw)}%'`);
  }
  if (state.exact && $("#f-rua").value) {
    parts.push(`logradouro = '${esc($("#f-rua").value)}'`);
    if (state.block) parts.push(`sq = '${esc(state.block)}'`);
  } else if (ruaSql) parts.push(ruaSql);
  const num = $("#f-num").value.replace(/\D/g, "");
  if (num) parts.push(`numero = ${+num}`);
  return parts;
}

// Equirectangular distance — plenty at city scale; lat/lon are block centroids
function radiusSql({ lat, lon, m }) {
  const kx = 111320 * Math.cos((lat * Math.PI) / 180),
    ky = 110574;
  return `(power((lat - ${lat}) * ${ky}, 2) + power((lon - ${lon}) * ${kx.toFixed(1)}, 2)) <= ${m * m}`;
}

function circleCoords({ lat, lon, m }, steps = 64) {
  const dLat = m / 110574,
    dLon = m / (111320 * Math.cos((lat * Math.PI) / 180));
  return Array.from({ length: steps + 1 }, (_, i) => {
    const a = (i / steps) * 2 * Math.PI;
    return [lon + dLon * Math.cos(a), lat + dLat * Math.sin(a)];
  });
}

// {lat, lon, fromGps?} picked on the map or by "locate me"; overrides the address as center
let clickCenter = null;

// noLocation: same filters minus every location one (address, radius,
// region, bairro) — the city-wide benchmark for the selection
function whereClause(ruaSql, areaExpr, radius, { noLocation = false, address = null } = {}) {
  const parts = ["1=1"];
  const periodo = $("#f-periodo").value;
  if (periodo && maxDataTransacao) {
    parts.push(`data_transacao >= DATE '${maxDataTransacao}' - INTERVAL ${+periodo} MONTH`);
  }
  const anos = [...$("#f-ano").selectedOptions].map((o) => o.value).filter(Boolean);
  if (anos.length) parts.push(`ano_pag IN (${anos.join(",")})`);
  const mes = $("#f-mes").value;
  if (mes) parts.push(`mes_pag = ${+mes}`);

  if (!noLocation) {
    // With a radius, the address only picks the center (see refresh)
    if (radius) parts.push(radiusSql(radius));
    else parts.push(...(address ?? addressParts(ruaSql)));

    const inList = (sel) => [...$(sel).selectedOptions].map((o) => `'${esc(o.value)}'`).join(",");
    const subs = inList("#f-subpref");
    if (subs) parts.push(`subpref IN (${subs})`);
    const dists = inList("#f-distrito");
    if (dists) parts.push(`distrito IN (${dists})`);

    const bairro = $("#f-bairro").value.trim().toUpperCase();
    if (bairro) parts.push(`upper(coalesce(bairro, '')) LIKE '%${esc(bairro)}%'`);
  }

  const seg = $("#f-segmento").value;
  if (seg) parts.push(`segmento = '${esc(seg)}'`);

  const nat = $("#f-natureza").value;
  if (nat) parts.push(`natureza = '${esc(nat)}'`);

  if ($("#f-mercado").checked) parts.push(`mercado_ok = true`);

  const vmin = $("#f-vmin").value;
  if (vmin !== "") parts.push(`valor_transacao >= ${+vmin}`);
  const vmax = $("#f-vmax").value;
  if (vmax !== "") parts.push(`valor_transacao <= ${+vmax}`);
  const areaFilter = areaCondition(areaExpr, [...$("#f-area").selectedOptions].map((o) => o.value));
  if (areaFilter) parts.push(areaFilter);
  const amin = $("#f-amin").value;
  if (amin !== "") parts.push(`${areaExpr} >= ${+amin}`);
  const amax = $("#f-amax").value;
  if (amax !== "") parts.push(`${areaExpr} <= ${+amax}`);
  return parts.join(" AND ");
}

async function q(sql) {
  const r = await conn.query(sql);
  return r.toArray().map((row) => {
    const o = {};
    for (const k of r.schema.fields.map((f) => f.name)) {
      let v = row[k];
      if (typeof v === "bigint") v = Number(v);
      o[k] = v;
    }
    return o;
  });
}

async function loadFilterOptions() {
  // From the manifest when there is one, so they're right before every year has loaded
  const [d] = manifest
    ? [{ dt: manifest.max_data_transacao, ym: manifest.max_ano_mes_pag }]
    : await q(`SELECT strftime(max(data_transacao), '%Y-%m-%d') AS dt, max(ano_mes_pag) AS ym FROM itbi`);
  maxDataTransacao = d.dt;
  const [y, m] = d.ym.split("-");
  $("#data-ate").textContent = ` · dados até ${MESES[+m - 1]}/${y}`;

  const anos = manifest
    ? manifest.years.map((e) => ({ ano_pag: e.year })).sort((a, b) => a.ano_pag - b.ano_pag)
    : await q("SELECT DISTINCT ano_pag FROM itbi ORDER BY 1");
  const sel = $("#f-ano");
  sel.innerHTML = "";
  const selectedAtStart = manifest ? new Set(initialYears(manifest).map((e) => e.year)) : null;
  anos
    .slice()
    .reverse()
    .forEach((r) => {
      const o = document.createElement("option");
      o.value = r.ano_pag;
      o.textContent = r.ano_pag;
      o.selected = !selectedAtStart || selectedAtStart.has(r.ano_pag);
      sel.appendChild(o);
    });
  sel.size = Math.min(6, anos.length);
  markLoadedYears();

  await refreshOptionCounts();
}

// Shared links can refer to a category missing from the first year loaded.
function keepOption(select, value) {
  if (value && ![...select.options].some((o) => o.value === value))
    select.add(new Option(value, value, false, true));
}

// Tipo de transação / subprefeitura / distrito options with counts from the loaded
// rows. Re-run once every year is in; keeps what's selected (and hidden).
async function refreshOptionCounts() {
  const keep = (sel) => new Set([...$(sel).selectedOptions].map((o) => o.value));

  const escHtml = (t) => String(t).replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;");

  const nats = await q("SELECT natureza, count(*) c FROM itbi GROUP BY 1 ORDER BY c DESC LIMIT 20");
  const natSel = $("#f-natureza").value;
  $("#f-natureza").innerHTML =
    `<option value="">Todas</option>` +
    nats
      .map((r) => `<option value="${escHtml(r.natureza)}">${escHtml(r.natureza)} (${fmt(r.c)})</option>`)
      .join("");
  keepOption($("#f-natureza"), natSel);
  $("#f-natureza").value = natSel;

  const subs = await q(
    `SELECT subpref, count(*) c FROM itbi WHERE subpref IS NOT NULL GROUP BY 1 ORDER BY 1`,
  );
  const subSel = keep("#f-subpref");
  $("#f-subpref").innerHTML = subs
    .map(
      (r) =>
        `<option value="${r.subpref}"${subSel.has(r.subpref) ? " selected" : ""}>${r.subpref} (${fmt(r.c)})</option>`,
    )
    .join("");
  for (const sub of subSel) keepOption($("#f-subpref"), sub);
  const dists = await q(
    `SELECT distrito, any_value(subpref) sp, count(*) c FROM itbi WHERE distrito IS NOT NULL GROUP BY 1 ORDER BY 1`,
  );
  const distSel = keep("#f-distrito");
  $("#f-distrito").innerHTML = dists
    .map(
      (r) =>
        `<option value="${r.distrito}" data-sub="${r.sp}"${distSel.has(r.distrito) ? " selected" : ""}>${r.distrito} (${fmt(r.c)})</option>`,
    )
    .join("");
  for (const dist of distSel) keepOption($("#f-distrito"), dist);
  syncDistritoOptions();
}

// ---------- Filters ↔ URL, so a filtered view can be shared as a link ----------
const URL_TEXT = [
  ["cep", "f-cep"],
  ["rua", "f-rua"],
  ["num", "f-num"],
  ["fator", "f-fator"],
  ["bairro", "f-bairro"],
  ["seg", "f-segmento"],
  ["nat", "f-natureza"],
  ["periodo", "f-periodo"],
  ["mes", "f-mes"],
  ["vmin", "f-vmin"],
  ["vmax", "f-vmax"],
  ["amin", "f-amin"],
  ["amax", "f-amax"],
  ["mapa", "map-metric"],
  ["top", "g-group"],
  ["raio", "f-raio"],
];
const URL_MULTI = [
  ["area", "f-area"],
  ["sub", "f-subpref"],
  ["dist", "f-distrito"],
  ["ano", "f-ano"],
];
const URL_CHECK = [
  ["mercado", "f-mercado"],
  ["atip", "f-atipicas"],
]; // both default on

// Year options selected by default, in option order (newest first)
function defaultYears() {
  const opts = [...$("#f-ano").options].map((o) => o.value);
  return manifest ? opts.filter((v) => isDefaultYear(manifest.years.find((e) => e.year === +v))) : opts;
}

function writeUrlState() {
  const ps = new URLSearchParams();
  for (const [k, id] of URL_TEXT) {
    const el = document.getElementById(id);
    // selects whose first option is the default are left out when untouched
    if (el.value !== "" && !(el.tagName === "SELECT" && el.selectedIndex === 0)) ps.set(k, el.value);
  }
  for (const [k, id] of URL_MULTI) {
    const el = document.getElementById(id);
    const sel = [...el.selectedOptions].map((o) => o.value);
    const isDefault = id === "f-ano" ? sel.join("|") === defaultYears().join("|") : sel.length === 0;
    if (!isDefault) ps.set(k, sel.join("|"));
  }
  for (const [k, id] of URL_CHECK) if (!document.getElementById(id).checked) ps.set(k, "0");
  if ($("#f-ipca").checked) ps.set("ipca", "1");
  // the user's own position stays out of shareable links
  if (clickCenter && !clickCenter.fromGps && $("#f-raio").value)
    ps.set("centro", `${clickCenter.lat},${clickCenter.lon}`);
  route(ps);
  const qs = ps.toString();
  history.replaceState(null, "", location.pathname + (qs ? `?${qs}` : ""));
}

function readUrlState() {
  const ps = new URLSearchParams(location.search);
  for (const [k, id] of URL_TEXT) {
    if (!ps.has(k)) continue;
    const control = document.getElementById(id);
    if (k === "nat" || k === "seg") keepOption(control, ps.get(k));
    control.value = ps.get(k);
  }
  for (const [k, id] of URL_MULTI) {
    if (!ps.has(k)) continue;
    const vals = new Set(ps.get(k).split("|"));
    const control = document.getElementById(id);
    if (k === "sub" || k === "dist") for (const value of vals) keepOption(control, value);
    for (const o of control.options) o.selected = vals.has(o.value);
    if (id === "f-subpref") syncDistritoOptions();
  }
  if ($("#f-amin").value || $("#f-amax").value) $("#f-area").selectedIndex = -1;
  for (const [k, id] of URL_CHECK) if (ps.get(k) === "0") document.getElementById(id).checked = false;
  if (ps.get("ipca") === "1" && !$("#f-ipca").disabled) $("#f-ipca").checked = true;
  const [clat, clon] = (ps.get("centro") || "").split(",").map(Number);
  if (Number.isFinite(clat) && Number.isFinite(clon) && clat && clon) clickCenter = { lat: clat, lon: clon };
}

// ---------- Printable report ----------
// Human-readable list of the active filters, taken from the sidebar labels
function filterSummary() {
  const out = [];
  for (const label of document.querySelectorAll(".filters label, #quick label")) {
    const el = label.querySelector("input, select");
    if (!el) continue;
    const name = label.childNodes[0].textContent.trim() || label.textContent.trim();
    let v = "";
    if (el.type === "checkbox") v = el.checked ? "sim" : "";
    else if (el.multiple) {
      const sel = [...el.selectedOptions];
      if (el.id === "f-area") v = sel.map((o) => o.textContent).join(", ");
      else if (sel.length && sel.length < el.options.length) v = sel.map((o) => o.value).join(", ");
    } else if (el.tagName === "SELECT") v = el.selectedIndex > 0 ? el.selectedOptions[0].textContent : "";
    else v = el.value.trim();
    if (v) out.push(el.type === "checkbox" ? label.textContent.trim() : `${name}: ${v}`);
  }
  return out;
}

// Update existing canvases without rerunning analytical queries.
function setChartInk(print) {
  const css = getComputedStyle(document.documentElement);
  const color = (name) => css.getPropertyValue("--" + name).trim();
  const muted = print ? "#444" : color("muted");
  const accent = print ? "#086b62" : color("accent");
  for (const c of Object.values(charts)) {
    const datasets = c.data.datasets;
    if (c === charts.m2) {
      datasets.forEach((ds) => {
        ds.borderColor = ds.city ? muted : accent;
        ds.backgroundColor = ds.fill ? Chart.helpers.color(ds.borderColor).alpha(0.14).rgbString() : ds.borderColor;
      });
    } else if (c === charts.ts) datasets[1].borderColor = accent;
    else if (c === charts.nat) datasets[0].borderColor = print ? "white" : color("card");
    const legend = c.options.plugins?.legend?.labels;
    if (legend) legend.color = print ? "#222" : color("text");
    for (const ax of Object.values(c.options.scales || {})) {
      if (ax.grid && ax.grid.display !== false) ax.grid.color = print ? "#ddd" : color("border");
      if (ax.ticks) ax.ticks.color = muted;
    }
    c.update("none");
  }
}

function preparePrint() {
  // Snapshot first, before the print relayout resizes (and clears) the map
  try {
    const snapshot = geo.snapshot();
    if (snapshot) {
      $("#map-print").src = snapshot;
      $("#map-print").classList.toggle("dark-snapshot", document.documentElement.dataset.theme === "dark");
    }
  } catch (e) {
    console.warn(e);
  }
  let name = "";
  try {
    name = localStorage.getItem("itbi-corretor") || "";
  } catch {}
  const items = filterSummary();
  $("#print-filters").textContent = items.length
    ? `Filtros: ${items.join(" · ")}`
    : "Sem filtros (cidade inteira).";
  const when = new Date().toLocaleDateString("pt-BR");
  $("#print-meta").textContent =
    `${name ? `Preparado por ${name} · ` : ""}${when} · ` +
    `Fonte: Prefeitura de São Paulo (ITBI)${$("#data-ate").textContent} · ${location.href}`;
  // Selects are hidden on paper; print their chosen text instead
  document.querySelectorAll("[data-mirror]").forEach((e) => {
    const sel = document.getElementById(e.dataset.mirror);
    e.textContent = sel.selectedOptions[0]?.textContent || "";
  });
  setChartInk(true);
}

const printMedia = window.matchMedia("print");
printMedia.addEventListener("change", (e) => (e.matches ? preparePrint() : setChartInk(false)));
window.addEventListener("beforeprint", preparePrint);
window.addEventListener("afterprint", () => setChartInk(false));

// Only offer distritos inside the chosen subprefeituras
function syncDistritoOptions() {
  const subs = new Set([...$("#f-subpref").selectedOptions].map((o) => o.value));
  for (const o of $("#f-distrito").options) {
    o.hidden = subs.size > 0 && !!o.dataset.sub && !subs.has(o.dataset.sub);
    if (o.hidden) o.selected = false;
  }
}

function destroyCharts() {
  Object.values(charts).forEach((c) => c.destroy());
  charts = {};
}

// Ajustar para área privativa (IPTU). Accepts "0,56", "0.56" or "178/316".
// Returns null when empty or out of a plausible range.
function areaFactor() {
  const raw = $("#f-fator").value.trim().replace(/,/g, ".");
  if (!raw) return null;
  const m = raw.match(/^(\d+(?:\.\d+)?)\s*\/\s*(\d+(?:\.\d+)?)$/);
  const f = m ? +m[1] / +m[2] : +raw;
  return Number.isFinite(f) && f >= 0.2 && f <= 1 ? f : NaN;
}

// Re-run on every filter change. Only one refresh runs at a time; changes
// made while one is in flight collapse into a single follow-up run.
let refreshing = false,
  refreshPending = false;
async function scheduleRefresh() {
  state.generation++;
  if (refreshing) {
    refreshPending = true;
    return;
  }
  refreshing = true;
  $("#btn-csv").disabled = $("#btn-print").disabled = true;
  try {
    do {
      refreshPending = false;
      await refresh(state.generation);
    } while (refreshPending);
  } catch (e) {
    console.error(e);
    $("#status").textContent = "Não foi possível atualizar os resultados. Tente novamente.";
    $("#status").className = "status err";
  } finally {
    refreshing = false;
    $("#btn-csv").disabled = $("#btn-print").disabled = $("#status").classList.contains("err");
  }
}
function fmtDateBR(d) {
  if (d == null) return "—";
  const dt = d instanceof Date ? d : new Date(d);
  return Number.isNaN(dt.getTime())
    ? String(d).slice(0, 10)
    : dt.toLocaleDateString("pt-BR", { timeZone: "UTC" });
}

let cache, lastExprs;
async function refresh(generation) {
  $("#status").textContent = "Atualizando…";
  $("#status").className = "status loading";
  if (state.view === "imovel" && state.modelo === "hierarquico_v1" && manifest && ipcaBase) {
    const end = [manifest.max_ano_mes_pag, ipcaBase].sort()[0];
    const year = Number(end.slice(0,4));
    await loadYears([year,year-1,year-2,...(end.endsWith("-12") ? [] : [year-3])]);
    if (generation !== state.generation) return;
  }
  const rua = state.exact
    ? { sql: null, hint: "Endereço selecionado" }
    : await resolveRua($("#f-rua").value, q, fmt);
  if (generation !== state.generation) return;
  $("#rua-hint").textContent = rua.hint;
  const f = areaFactor();
  const priv = f > 0;
  const m2 = priv ? `(preco_m2 / ${f})` : "preco_m2";
  const area = priv ? `(area_m2 * ${f})` : "area_m2";
  const raio = +$("#f-raio").value || 0;
  let radius = null;
  const rh = $("#raio-hint");
  if (raio) {
    let center = clickCenter && {
      ...clickCenter,
      label: clickCenter.fromGps ? "sua localização" : "ponto clicado no mapa",
    };
    const ap = addressParts(rua.sql);
    if (!center && ap.length) {
      const [c] = await q(
        `SELECT median(lat) AS lat, median(lon) AS lon FROM v_base WHERE ${ap.join(" AND ")} AND lat IS NOT NULL`,
      );
      if (c.lat != null) {
        const addr =
          [$("#f-rua").value.trim(), $("#f-num").value.trim()].filter(Boolean).join(", ") ||
          `CEP ${$("#f-cep").value.trim()}`;
        center = { lat: c.lat, lon: c.lon, label: addr.toUpperCase() };
      }
    }
    if (center) {
      radius = { lat: center.lat, lon: center.lon, m: raio };
      rh.textContent = `Centro: ${center.label} · raio de ${raio >= 1000 ? raio / 1000 + " km" : raio + " m"}. Clique no mapa para mudar.`;
      rh.style.color = "";
    } else {
      rh.textContent = "Informe um endereço ou CEP acima, ou clique no mapa para escolher o centro.";
      rh.style.color = "var(--orange)";
    }
  } else {
    rh.textContent = "Comparáveis ao redor do endereço/CEP acima — ou clique no mapa para escolher o centro.";
    rh.style.color = "";
  }
  const identity = addressParts(rua.sql).join(" AND ");
  const wBase = whereClause(rua.sql, area, radius);
  lastExprs = { area, m2, priv };

  // Atypical = R$/m² (or value, when there's no area) outside ⅓×–3× the median
  // of the current filter for the same segment and fiscal block (≈ building
  // for condos), judged only where that group has ≥ ATIP_MIN_N transações. For one
  // building it drops bulk sales booked on a single unit and symbolic values;
  // being per block, it never flags a whole expensive neighbourhood.
  // Every chart/table below reads the filtered rows from `filt`, built once here
  // Nominal or IPCA-adjusted values for everything below (filters on value apply to the same)
  const src = $("#f-ipca").checked ? "v_real" : "v_base";
  // _adj brings a row's value to IPCA-adjusted terms (1 when already adjusted),
  // so the atypical check compares like with like across years: in nominal
  // terms a 2008 sale looks a third of a 2025 one in the same block
  const atipOn = $("#f-atipicas").checked;
  const build = (name, where) => materialize(conn, q, src, where, atipOn, name, ATIP_MIN_N, ATIP_K);
  const key = JSON.stringify([wBase, src, area, atipOn, [...loadedYears]]);
  if (cache?.key !== key) {
    cache = null;
    const nAtip = await build("filt", wBase);
    cache = { key, nAtip };
  }
  if (generation !== state.generation) return;
  const { nAtip } = cache;
  document.querySelectorAll(".m2-label").forEach((e) => {
    e.textContent = priv
      ? e.closest("th")
        ? "R$/m² priv."
        : "R$/m² privativo"
      : e.closest("th")
        ? "R$/m² constr."
        : "R$/m² construído";
  });
  document
    .querySelectorAll(".area-label")
    .forEach((e) => (e.textContent = priv ? "Área priv." : "Área constr."));

  // KPIs
  const k = (cache.k ??= (
    await q(`
    SELECT
      count(*) AS n,
      sum(valor_transacao) AS vgv,
      median(valor_transacao) AS med_val,
      avg(valor_transacao) AS avg_val,
      median(${m2}) AS med_m2,
      count(preco_m2) AS n_m2,
      count(DISTINCT (logradouro, numero, sq)) AS n_end,
      count(tipo_financiamento) AS n_fin
    FROM filt
  `)
  )[0]);

  if (generation !== state.generation) return;
  $("#atip-hint").textContent = $("#f-atipicas").checked
    ? `${fmt(nAtip)} atípicas excluídas (R$/m² fora de ⅓× a 3× a mediana da mesma quadra e segmento).`
    : "R$/m² fora de ⅓× a 3× a mediana da mesma quadra e segmento no filtro (ex.: venda em bloco lançada numa unidade, valores simbólicos).";

  $("#kpis").innerHTML = `
    <div class="kpi"><div class="label">Transações</div><div class="value">${fmt(k.n)}</div></div>
    <div class="kpi"><div class="label">VGV</div><div class="value">${fmtCompact(k.vgv)}</div><div class="hint">${fmtMoney(k.vgv)}</div></div>
    <div class="kpi"><div class="label">Mediana valor</div><div class="value">${fmtMoney(k.med_val)}</div></div>
    <div class="kpi"><div class="label">Média valor</div><div class="value">${fmtMoney(k.avg_val)}</div><div class="hint">sensível a outliers</div></div>
    <div class="kpi"><div class="label">Mediana ${priv ? "R$/m² privativo" : "R$/m² construído"}</div><div class="value">${fmtMoney(k.med_m2)}</div><div class="hint">n=${fmt(k.n_m2)} (${fmt((100 * k.n_m2) / (k.n || 1), 0)}% com preço)</div></div>
    <div class="kpi"><div class="label">Com financiamento</div><div class="value">${fmt((100 * k.n_fin) / (k.n || 1), 1)}%</div><div class="hint">${fmt(k.n_fin)} transações</div></div>
  `;
  if (src === "v_real") {
    const [y, m] = ipcaBase.split("-");
    document.querySelectorAll("#kpis .label").forEach((l) => {
      if (/VGV|valor|R\$/i.test(l.textContent))
        l.insertAdjacentHTML("beforeend", ` · R$ de ${MESES[+m - 1]}/${y}`);
    });
  }

  await summary(k, nAtip, identity, area, build, generation);
  if (generation !== state.generation) return;
  destroyCharts();

  if (state.view === "transacoes") await pageRows(k, area, m2);
  if (state.view === "imovel" && !$("#compare").hidden)
    await renderFicha({ $, q, k, area, m2, fmt, fmtDateBR, fmtCompact, fmtMoney });
  if (generation !== state.generation) return;
  await renderCharts({
    $,
    q,
    fmt,
    fmtMoney,
    charts,
    state,
    wBase,
    src,
    m2,
    maxDataTransacao,
    wCity: whereClause(rua.sql, area, radius, { noLocation: true }),
    selYears: [...$("#f-ano").selectedOptions].map((o) => +o.value),
    group: $("#g-group").value,
  });
  if (generation !== state.generation) return;
  setChartInk(printMedia.matches);
  for (const c of Object.values(charts)) {
    if (c.canvas.id === "chart-m2") continue;
    c.canvas.setAttribute(
      "aria-label",
      c.canvas.closest(".card").querySelector("h3").textContent +
        " · " +
        c.data.labels
          .map(
            (label, i) =>
              label + " " + c.data.datasets.map((d) => (d.label || "") + " " + fmt(d.data[i], 2)).join(", "),
          )
          .join(" · "),
    );
  }
  const fh = $("#fator-hint");
  fh.style.color = "";
  if (Number.isNaN(f)) {
    fh.textContent = "Valor inválido — use entre 0,2 e 1 (ex.: 0,56 ou 178/316).";
    fh.style.color = "var(--orange)";
  } else if (priv) {
    fh.textContent = `Fator ${fmt(f, 3)}: área construída × ${fmt(f, 3)}, R$/m² ÷ ${fmt(f, 3)}.`;
    if (k.n_end > 1) {
      fh.textContent += ` Atenção: aplicado igualmente a ${fmt(k.n_end)} endereços — só é preciso para um prédio.`;
      fh.style.color = "var(--orange)";
    }
  } else {
    fh.textContent =
      "Opcional. A área do IPTU inclui áreas comuns e vagas; informe a relação do prédio para ver R$/m² privativo.";
  }

  try {
    await geo.update({ m2, radius, wBase, atipOn });
  } catch (err) {
    console.warn(err);
    $("#map-legend").textContent = "Mapa indisponível. Consulte as transações na tabela.";
  }
  if (generation !== state.generation) return;
  writeUrlState();
  $("#status").textContent = `${fmt(k.n)} ${k.n === 1 ? "transação" : "transações"}`;
  $("#status").className = "status ok";
}

async function main() {
  try {
    await initDuckDB();
    await loadFilterOptions();
    for (const { min, label } of bands) $("#f-area").add(new Option(label, String(min)));
    readUrlState();
    setup();
    $("#loading-overlay").classList.add("hidden");
    $("#status").textContent = "pronto";
    $("#status").className = "status ok";
    if (manifest && initialYears(manifest).length > 1) {
      $("#load-banner").hidden = false;
      $("#load-banner").textContent = "Exibindo dados parciais. Carregando anos anteriores…";
    }
    await scheduleRefresh();
    $("#load-banner").hidden = true;
    if (manifest) loadYears([...$("#f-ano").selectedOptions].map((o) => +o.value));
  } catch (e) {
    console.error(e);
    $("#load-msg").textContent = "Falha ao abrir os dados. Verifique sua conexão. " + e.message;
    $("#retry").hidden = false;
    $("#status").textContent = "erro";
    $("#status").className = "status err";
  }
}

function resetControls() {
  const defs = new Set(defaultYears());
  [...$("#f-ano").options].forEach((o) => (o.selected = defs.has(o.value)));
  $("#f-ipca").checked = false;
  $("#f-mes").value = "";
  $("#f-cep").value = "";
  $("#f-rua").value = "";
  $("#f-num").value = "";
  $("#f-bairro").value = "";
  [...$("#f-subpref").options].forEach((o) => (o.selected = false));
  [...$("#f-distrito").options].forEach((o) => (o.selected = false));
  syncDistritoOptions();
  $("#f-segmento").value = "";
  $("#f-natureza").value = "";
  $("#f-vmin").value = "";
  $("#f-vmax").value = "";
  $("#f-fator").value = "";
  $("#f-periodo").value = "";
  $("#f-area").selectedIndex = -1;
  $("#f-amin").value = "";
  $("#f-amax").value = "";
  $("#f-mercado").checked = true;
  $("#f-atipicas").checked = true;
  $("#f-raio").value = "";
  clearAddress();
}
$("#btn-reset").addEventListener("click", () => {
  resetControls();
  if (manifest) loadYears(defaultYears().map(Number));
  change(state.view === "imovel" ? "inicio" : state.view);
});

$("#g-group").addEventListener("change", () => change());

$("#btn-csv").addEventListener("click", () =>
  exportCsv({ $, q, fmt, lastExprs, ipcaBase }).catch((e) => {
    console.error(e);
    alert("Falha ao exportar: " + e.message);
  }),
);
$("#btn-print").addEventListener("click", () => {
  let name = "";
  try {
    name = localStorage.getItem("itbi-corretor") || "";
  } catch {}
  const typed = window.prompt("Nome para o relatório (opcional):", name);
  if (typed === null) return;
  try {
    localStorage.setItem("itbi-corretor", typed.trim());
  } catch {}
  window.print();
});
$("#btn-share").addEventListener("click", async () => {
  const btn = $("#btn-share"),
    label = btn.textContent;
  try {
    await navigator.clipboard.writeText(location.href);
    btn.textContent = "Link copiado ✓";
  } catch {
    window.prompt("Copie o link:", location.href);
  }
  setTimeout(() => (btn.textContent = label), 2000);
});
async function pageRows(k, area, m2) {
  // Transaction list (for CEP / street drill-down)
  const id = ++state.tableRequest;
  const txs = await q(`
    SELECT
      sq,sql,natureza,tipo_financiamento,ano_mes_pag,
      data_transacao,
      coalesce(logradouro, '') AS logradouro,
      numero,
      coalesce(complemento, '') AS complemento,
      coalesce(bairro, '') AS bairro,
      coalesce(distrito, '') AS distrito,
      cep,
      coalesce(segmento, '') AS segmento,
      valor_transacao,
      ${area} AS area_m2,
      ${m2} AS preco_m2,
      proporcao_pct
    FROM filt
    ORDER BY ${ordering(state)} LIMIT 50 OFFSET ${(state.page - 1) * 50}
  `);
  const tbody = $("#tbl-tx tbody");
  if (id === state.tableRequest) renderRows(tbody, txs, k.n);
}
import { setupSearch } from "./autocomplete.js";
const state = initialState(new URLSearchParams(location.search));
state.tableRequest = 0;
const drawer = $("#drawer");
const [profile, mapCard, payment, trend, rank, nature, hist, transactions] =
  document.querySelectorAll(".grid > .card");
const geo = createMap({
  $,
  q,
  fmt,
  fmtMoney,
  fmtCompact,
  areaFactor,
  circleCoords,
  writeUrlState,
  visible: () => !mapCard.hidden,
  coverage: () => $("#basis").textContent,
  pick(center) {
    clickCenter = center;
    if (!$("#f-raio").value) $("#f-raio").value = "500";
    change("mapa");
  },
});
window.addEventListener("themechange", () => {
  setChartInk(printMedia.matches);
  geo.themeChanged();
});
let updateSuggestions, latest, showSaved;
$("#retry").onclick = () => location.reload();
function route(ps) {
  if (state.view !== "inicio" || ps.size) ps.set("view", state.view);
  if (state.view === "imovel" && state.modelo) {
    ps.set("modelo", state.modelo);
    if (state.areaAlvo) ps.set("area_iptu_m2", state.areaAlvo);
    if (state.edicao) ps.set("edicao", state.edicao);
  }
  if (state.cadastro) ps.set("sql", state.cadastro);
  if (state.exact) ps.set("exato", "1");
  if (state.block) ps.set("quadra", state.block);
  if (state.distance !== 500) ps.set("comparar", state.distance);
  if (state.sort !== "data") ps.set("ordem", state.sort);
  if (state.asc) ps.set("dir", "asc");
  if (state.page > 1) ps.set("pagina", state.page);
  state.filters = Object.fromEntries(ps);
}
function change(view = state.view, reset = true) {
  state.legacy = false;
  state.tableRequest++;
  if (reset) state.page = 1;
  state.view = view;
  history.pushState(null, "", location.href);
  writeUrlState();
  layout();
  scheduleRefresh();
}
function clearAddress() {
  state.areaAlvo = state.modelo = state.edicao = "";
  for (const id of ["rua", "num", "cep", "raio"]) $("#f-" + id).value = "";
  clickCenter = null;
  state.exact = false;
  state.block = null;
  state.cadastro = "";
}
function choose(row) {
  clearAddress();
  $("#f-rua").value = row.logradouro || "";
  $("#f-num").value = row.numero || "";
  $("#f-cep").value = row.logradouro ? "" : row.cep || "";
  state.cadastro = cadastro(row.cadastro);
  state.block = row.sq;
  state.exact = !!row.logradouro;
  change(validNumber(row.numero) ? "imovel" : "transacoes");
}
function validNumber(n) {
  return +n > 0 && +n !== 99999;
}
function button(label, action) {
  const el = document.createElement("button");
  el.textContent = label;
  el.onclick = action;
  return el;
}
function copyControls(from, to) {
  for (const el of from.querySelectorAll("input,select")) {
    const id = el.id.replace(/^draft-/, "");
    const target = to.querySelector("#" + id);
    if (el.multiple)
      for (const o of target.options) o.selected = [...el.selectedOptions].some((x) => x.value === o.value);
    else if (el.type === "checkbox") target.checked = el.checked;
    else target.value = el.value;
  }
}
function openFilters(areaOnly = false) {
  const applied = $("aside");
  const draft = applied.cloneNode(true);
  copyControls(applied, draft);
  // The live property type selector lives in the toolbar. Edit a copy until Apply.
  const segment = $("#f-segmento");
  const label = segment.closest("label").cloneNode(true);
  const select = label.querySelector("select");
  select.options[0].textContent = "Todos os tipos";
  select.value = segment.value;
  draft.querySelector("#f-natureza").closest("label").before(label);
  const areaPanel = draft.querySelector(".area-panel");
  const validateArea = setupAreaDraft(areaPanel);
  const actions = document.createElement("div");
  actions.className = "bar";
  actions.append(
    button("Aplicar filtros", () => {
      if (!validateArea()) return;
      if (areaOnly) {
        copyControls(areaPanel, document);
        drawer.close();
        change();
        return;
      }
      const changed = ["rua", "num", "cep"].some(
        (key) => draft.querySelector("#draft-f-" + key).value !== $("#f-" + key).value,
      );
      if (changed) clearAddress();
      copyControls(draft, document);
      if (!$("#f-ano").selectedOptions.length) {
        for (const o of $("#f-ano").options) o.selected = true;
      }
      syncDistritoOptions();
      drawer.close();
      drawer.replaceChildren();
      if (!$("#f-raio").value) clickCenter = null;
      if (manifest) loadYears([...$("#f-ano").selectedOptions].map((o) => +o.value));
      change($("#f-raio").value ? "mapa" : changed ? "transacoes" : state.view);
    }),
    button("Cancelar", () => drawer.close()),
    button("Limpar filtros", () => {
      drawer.close();
      $("#btn-reset").click();
    }),
  );
  if (areaOnly) {
    actions.lastElementChild.remove();
    draft.replaceChildren(areaPanel);
  }
  actions.firstChild.className = "primary";
  draft.prepend(actions);
  for (const el of draft.querySelectorAll("[id]")) el.id = "draft-" + el.id;
  drawer.setAttribute("aria-label", areaOnly ? "Área do imóvel" : "Filtros avançados");
  drawer.replaceChildren(draft);
  drawer.showModal();
  drawer.scrollTop = 0;
  if (areaOnly) return;
  draft.querySelector("#draft-f-subpref").onchange = (e) => {
    const selected = new Set([...e.target.selectedOptions].map((o) => o.value));
    for (const opt of draft.querySelector("#draft-f-distrito").options) {
      opt.hidden = selected.size > 0 && !selected.has(opt.dataset.sub);
      if (opt.hidden) opt.selected = false;
    }
  };
  const historyBtn = draft.querySelector("#draft-btn-history");
  historyBtn.onclick = () => {
    for (const o of draft.querySelector("#draft-f-ano").options) o.selected = true;
    historyBtn.textContent = "Todos os anos selecionados";
  };
}
function setupYearShortcut() {
  const years = $("#f-ano");
  if (!manifest || defaultYears().length === years.length) return;
  const recent = new Set(defaultYears());
  const select = document.createElement("select");
  select.id = "quick-year";
  select.setAttribute("aria-label", "Ano de pagamento do ITBI");
  select.add(new Option(recent.size === 1 ? "Ano mais recente" : "Últimos " + recent.size + " anos", "recent"));
  const available = [...years.options].map((o) => o.value);
  select.add(new Option("Todos desde " + Math.min(...available), "all"));
  for (const year of available) select.add(new Option("ITBI " + year, year));
  const custom = new Option("Anos selecionados", "custom");
  custom.disabled = true;
  select.add(custom);
  select.onchange = () => {
    const value = select.value;
    for (const o of years.options)
      o.selected = value === "recent" ? recent.has(o.value) : value === "all" || value === o.value;
    // A rolling transaction window would hide older payments.
    $("#f-periodo").value = "";
    loadYears([...years.selectedOptions].map((o) => +o.value));
    change();
  };
  $("#quick").append(select);
}

function syncYearShortcut() {
  const select = $("#quick-year");
  if (!select) return;
  const years = $("#f-ano");
  const selected = [...years.selectedOptions].map((o) => o.value);
  if (selected.length === years.length) select.value = "all";
  else if (selected.join("|") === defaultYears().join("|")) select.value = "recent";
  else select.value = selected.length === 1 ? selected[0] : "custom";
}

function setup() {
  // Keep the modal outside the scrolling content.
  document.body.append(drawer);
  drawer.onclose = () => drawer.replaceChildren();
  $("#more").onclick = () => openFilters();
  for (const key of ["segmento", "periodo"]) {
    const control = $("#f-" + key);
    $("#quick").append(control.closest("label"));
    control.onchange = () => change();
  }
  const areaButton = button("Área (m²) ▾", () => openFilters(true));
  areaButton.id = "quick-area";
  areaButton.setAttribute("aria-haspopup", "dialog");
  $("#f-segmento").closest("label").after(areaButton);
  setupYearShortcut();
  const ipca = $("#f-ipca");
  $("#quick").append(ipca.closest("label"));
  ipca.onchange = () => change();
  $("#actions").append(
    button("Nova busca", () => {
      clearAddress();
      change("inicio");
      $("#query").focus();
    }),
  );
  const favorite = button("☆ Salvar endereço");
  favorite.id = "save-address";
  favorite.hidden = true;
  $("#actions").append(favorite);
  showSaved = setupSaved({ $, button, choose });
  $("#open-saved").disabled = false;
  $("#actions").append($("#btn-share"), $("#btn-print"), $("#btn-reset"));
  $("#actions").append(button("Ver transações →", () => change("transacoes")));
  const more = document.createElement("details");
  more.id = "analysis";
  more.innerHTML = "<summary>Ranking por região, distribuições e pagamentos</summary>";
  $(".grid").after(more);
  more.append(rank, payment, nature, hist);
  more.ontoggle = () => scheduleRefresh();
  mapCard.id = "geo";
  const sheet = document.createElement("details");
  sheet.id = "regional";
  sheet.open = innerWidth > 900;
  sheet.innerHTML = "<summary>Resumo da região</summary>";
  $(".grid").after(sheet);
  sheet.append(button("Ver transações →", () => change("transacoes")));
  const mobile = matchMedia("(max-width:959px)");
  const arrange = () => {
    if (mobile.matches && state.view === "mapa") {
      sheet.hidden = false;
      sheet.querySelector("summary").after($("#kpis"));
      sheet.insertBefore(trend, sheet.lastElementChild);
    } else {
      sheet.hidden = true;
      $(".grid").before($("#kpis"));
      mapCard.after(trend);
    }
    if (!mapCard.hidden) window.dispatchEvent(new Event("resize"));
  };
  mobile.onchange = arrange;
  state.arrange = arrange;
  for (const el of document.querySelectorAll("canvas[id^=chart]")) {
    el.setAttribute("role", "img");
    el.setAttribute("aria-label", el.closest(".card").querySelector("h3").textContent.trim());
  }
  transactions.id = "records";
  mapCard.querySelector("h3").append(
    button("Voltar à cidade", () => {
      clearAddress();
      for (const id of ["subpref", "distrito", "bairro"]) $("#f-" + id).value = "";
      geo.recenter();
      change("mapa");
    }),
  );
  profile.insertAdjacentHTML(
    "afterend",
    `<section class="card full" id="avaliacao" hidden></section><section class="card full" id="compare"><h3>Comparar com o entorno
  <select id="distance" aria-label="Raio do entorno"><option value="300">300 m</option><option value="500">500 m</option><option value="1000">1 km</option><option value="2000">2 km</option></select></h3>
  <div id="comparison"></div><small>Área construída · Distâncias aproximadas pelos centros das quadras fiscais. Um endereço pode reunir várias torres.</small></section>`,
  );
  $("#distance").value = state.distance;
  $("#distance").onchange = (e) => {
    state.distance = +e.target.value;
    change();
  };
  transactions.insertAdjacentHTML(
    "beforeend",
    '<div class="bar pager"><button id="prev">← Anterior</button><button id="next">Próxima →</button></div>',
  );
  $("#prev").onclick = () => paginate(-1);
  $("#next").onclick = () => paginate(1);
  const headers = $("#tbl-tx thead tr").cells;
  for (const [index, key] of [
    [1, "data"],
    [5, "valor"],
    [6, "area"],
    [7, "m2"],
  ]) {
    const th = headers[index],
      sort = button("", () => {
        state.asc = state.sort === key && !state.asc;
        state.sort = key;
        state.page = 1;
        paginate(0);
      });
    sort.append(...th.childNodes);
    sort.dataset.sort = key;
    th.append(sort);
  }
  document.querySelectorAll("[data-view]").forEach(
    (el) =>
      (el.onclick = () => {
        const view = el.dataset.view;
        change(
          view === "inicio" && validNumber($("#f-num").value) && !$("#f-raio").value ? "imovel" : view,
          false,
        );
        scrollTo(0, 0);
        if (view === "inicio") {
          $("#query").focus();
          $("#query").select();
        }
      }),
  );
  window.onpopstate = () => {
    drawer.close();
    resetControls();
    $("#g-group").selectedIndex = $("#map-metric").selectedIndex = 0;
    const { generation, tableRequest } = state;
    Object.assign(state, initialState(new URLSearchParams(location.search)), {
      generation,
      tableRequest: tableRequest + 1,
    });
    readUrlState();
    $("#distance").value = state.distance;
    layout();
    if (manifest) loadYears([...$("#f-ano").selectedOptions].map((o) => +o.value));
    scheduleRefresh();
  };
  updateSuggestions = setupSearch({ input: $("#query"), list: $("#matches"), q, fmt, select: choose });
  layout();
}
function layout() {
  syncYearShortcut();
  const view = state.view;
  document.body.dataset.view = view;
  $("#hero").hidden = view !== "inicio";
  state.arrange();
  for (const el of document.querySelectorAll("nav button"))
    el.setAttribute(
      "aria-current",
      el.dataset.view === (view === "imovel" ? "inicio" : view) ? "page" : "false",
    );
  transactions.hidden = view !== "transacoes";
  mapCard.hidden = trend.hidden = view === "transacoes";
  profile.hidden = $("#avaliacao").hidden = $("#compare").hidden = true;
  $("#analysis").hidden = view !== "mapa";

  showSaved(null);
  $("#query").value = state.cadastro
    ? "SQL " + displaySQL(state.cadastro)
    : [$("#f-rua").value, $("#f-num").value].filter(Boolean).join(", ") || $("#f-cep").value;
}
function chips() {
  syncYearShortcut();
  const selected = [...$("#f-area").selectedOptions];
  const custom = $("#f-amin").value || $("#f-amax").value;
  $("#quick-area").textContent = (selected.length ? `Área (${selected.length})` : custom ? "Área ✓" : "Área (m²)") + " ▾";
  const box = $("#chips");
  box.replaceChildren();
  const ps = new URLSearchParams(location.search);
  if (state.cadastro)
    box.append(
      button("SQL " + displaySQL(state.cadastro) + " ×", () => {
        state.cadastro = "";
        change();
      }),
    );
  for (const [key, id] of [...URL_TEXT, ...URL_MULTI, ...URL_CHECK, ["ipca", "f-ipca"]]) {
    if (!ps.has(key) || ["mapa", "top"].includes(key)) continue;
    const el = $("#" + id);
    const name = el.closest("label").firstChild.textContent.trim() || el.closest("label").textContent.trim();
    if (key === "area") {
      for (const option of selected) {
        box.append(button(option.textContent + " ×", () => {
          option.selected = false;
          change();
        }));
      }
      continue;
    }
    const display =
      el.type === "checkbox"
        ? el.checked
          ? "sim"
          : "não"
        : el.tagName === "SELECT" && !el.multiple
          ? el.selectedOptions[0]?.textContent
          : ps.get(key);
    box.append(
      button(name + " " + display + " ×", () => {
        if (["rua", "cep", "num"].includes(key)) clearAddress();
        else if (el.multiple)
          for (const o of el.options) o.selected = key === "ano" && defaultYears().includes(o.value);
        else if (el.type === "checkbox") el.checked = key !== "ipca";
        else el.value = "";
        if (key === "raio") clickCenter = null;
        if (key === "ano" && manifest) loadYears(defaultYears().map(Number));
        change();
      }),
    );
  }
  $("#more").textContent = "Filtros" + (box.children.length ? " (" + box.children.length + ")" : "");
}
async function summary(k, nAtip, identity, area, build, generation) {
  latest = k;
  const years = [...$("#f-ano").selectedOptions].map((o) => o.value);
  const missing = manifest ? years.filter((y) => !loadedYears.has(+y)) : [];
  if (!missing.length) state.page = Math.min(state.page, Math.max(1, Math.ceil(k.n / 50)));
  const target =
    !$("#f-raio").value && (state.cadastro || (validNumber($("#f-num").value) && !!$("#f-rua").value));
  let addr;
  if (target && identity) {
    const rows = await q(
      `SELECT logradouro,numero,sq,any_value(distrito) district,median(lat) lat,median(lon) lon FROM v_base WHERE ${identity} GROUP BY 1,2,3 LIMIT 2`,
    );
    if (state.cadastro && rows.length > 1 && state.modelo === "hierarquico_v1") {
      const [last] = await q(`SELECT logradouro,numero,sq,distrito district,lat,lon FROM itbi
        WHERE ${unitPredicate(state.cadastro)} AND area_m2>0 AND numero>0 AND logradouro IS NOT NULL
        ORDER BY data_transacao DESC,ano_mes_pag DESC LIMIT 1`);
      addr = last;
    }
    if (rows.length === 1 && rows[0].logradouro && validNumber(rows[0].numero)) addr = rows[0];
  }
  if (generation !== state.generation) return;
  if (state.legacy && target) state.view = addr ? "imovel" : "transacoes";
  if (
    (state.legacy || state.view === "imovel") &&
    k.n_end === 1 &&
    !$("#f-raio").value &&
    !target &&
    !missing.length
  ) {
    const [single] = await q(
      "SELECT logradouro,numero,sq,any_value(distrito) district,median(lat) lat,median(lon) lon FROM filt GROUP BY 1,2,3",
    );
    if (generation !== state.generation) return;
    if (single?.logradouro && validNumber(single.numero)) {
      addr = single;
      identity = `logradouro='${esc(addr.logradouro)}' AND numero=${+addr.numero}`;
      state.view = "imovel";
    }
  }
  if (state.view === "imovel" && !addr && !missing.length) state.view = "transacoes";
  if (document.body.dataset.view !== state.view) layout();
  const property = state.view === "imovel" && !!addr;
  showSaved(property ? { ...addr, cadastro: state.cadastro } : null);
  writeUrlState();
  chips();
  $("#scope").textContent = property
    ? [addr.logradouro, addr.numero, addr.district, "São Paulo"].filter(Boolean).join(", ") +
      (state.cadastro ? " · SQL " + displaySQL(state.cadastro) : "")
    : state.view === "transacoes"
      ? "Transações imobiliárias"
      : $("#chips").children.length
        ? "Mercado na seleção"
        : "Mercado de São Paulo";
  $("#basis").textContent = [
    $("#f-periodo").selectedOptions[0]?.textContent + " até " + maxDataTransacao,
    "ITBI " + (years.filter((y) => !missing.includes(y)).join(", ") || "anos carregados"),
    missing.length ? "Dados parciais · faltam " + missing.join(", ") : "",
    areaFactor() > 0
      ? "Área privativa estimada"
      : $("#f-segmento").value === "terreno"
        ? "Área do terreno"
        : "Área construída",
    $("#f-ipca").checked ? "IPCA " + ipcaBase : "Valores nominais",
    $("#f-mercado").checked ? "Vendas integrais válidas" : "Todas as vendas",
    fmt(nAtip) + " fora do padrão excluídas",
    $("#f-raio").value ? $("#raio-hint").textContent : "",
  ]
    .filter(Boolean)
    .join(" · ");
  $("#warning").textContent = !k.n
    ? property ? "Nenhuma venda nos filtros. A avaliação usa o histórico independente de 36 meses." : "Nenhuma venda. Limpe os filtros ou inclua anos anteriores."
    : k.n < 5
      ? "Amostra limitada. Consulte as vendas individuais."
      : target && !addr
        ? "Endereço incerto. Escolha uma sugestão com a quadra."
        : "";
  $("#kpis").hidden = property && k.n < 3;
  for (const table of ["#ficha-anos", "#ficha-tipos"]) $(table).parentElement.hidden = property && k.n < 3;
  $("#avaliacao").hidden = $("#compare").hidden = !property;
  const root = $("#avaliacao");
  delete root.dataset.resultado;
  if (property) avaliar({ root, state, addr, manifest, ipcaFetch, conn, loadedYears, loadYears, change });
  if (!property) return;
  const result = $("#comparison");
  result.textContent = "Calculando vendas próximas…";
  const code = state.cadastro;
  const stats = (table) => `SELECT count(preco_m2) n,median(preco_m2) med FROM ${table}`;
  const groups = [{ name: code ? "Nesta unidade" : "Neste endereço", table: "filt" }];
  if (code) {
    const building = [
      `logradouro='${esc(addr.logradouro)}'`,
      `numero=${Number(addr.numero)}`,
      `sq='${esc(addr.sq)}'`,
    ];
    identity = building.join(" AND ");
    const peers = whereClause(null, area, null, { address: building });
    const excluded = await build("peers", `(${peers}) AND sql IS NOT NULL AND NOT ${unitPredicate(code)}`);
    if (generation !== state.generation) return;
    groups.push({ name: "Outras unidades neste endereço", table: "peers", excluded });
  }
  const located = addr.lat != null && addr.lon != null;
  if (!located && !code) {
    result.textContent = "Sem coordenadas para comparar o entorno.";
    return;
  }
  if (located) {
    const where = whereClause(null, area, { ...addr, m: state.distance });
    const excluded = await build("nearby", `(${where}) AND (${identity}) IS NOT TRUE`);
    groups.push({ name: "No entorno", table: "nearby", excluded });
  }
  const rows = await q(
    groups.map((g, i) => `SELECT ${i} AS position_id, t.* FROM (${stats(g.table)}) t`).join(" UNION ALL ") +
      " ORDER BY position_id",
  );
  if (generation !== state.generation) return;
  result.replaceChildren(
    ...rows.map((r, i) => {
      const p = document.createElement("p");
      p.textContent =
        groups[i].name +
        " · " +
        fmt(r.n) +
        (r.n === 1 ? " venda" : " vendas") +
        " com preço · " +
        (r.n >= 3 ? fmtMoney(r.med) + "/m²" : "sem mediana") +
        (r.n < 5 ? " · Amostra limitada" : "") +
        (i ? " · " + groups[i].excluded + " excluídas" : "");
      return p;
    }),
  );
  if (!located) result.append("Sem coordenadas para comparar o entorno.");
  if (code) result.append(button("Ver endereço completo", () => choose(addr)));
}
async function paginate(delta) {
  if (refreshing || !latest) return;
  state.page = Math.max(1, Math.min(state.page + delta, Math.ceil(latest.n / 50)));
  history.pushState(null, "", location.href);
  writeUrlState();
  await pageRows(latest, lastExprs.area, lastExprs.m2);
}
function renderRows(tbody, rows, total) {
  tbody.replaceChildren();
  for (const r of rows) {
    const tr = tbody.insertRow();
    const address = [r.logradouro, r.numero, r.complemento].filter(Boolean).join(", ");
    for (const value of [
      r.ano_mes_pag,
      fmtDateBR(r.data_transacao),
      address,
      r.cep,
      r.segmento,
      fmtMoney(r.valor_transacao),
      fmt(r.area_m2) + " m²",
      fmtMoney(r.preco_m2),
      fmt(r.proporcao_pct, 1),
    ])
      tr.insertCell().textContent = value ?? "—";
    const cell = tr.cells[2];
    if (validNumber(r.numero) && r.logradouro) cell.replaceChildren(button(address, () => choose(r)));
    cell.append(document.createTextNode(" " + (r.distrito || "")));
    const details = document.createElement("details");
    details.innerHTML = "<summary>Detalhes</summary>";
    details.append(
      [
        r.bairro,
        r.cep,
        r.segmento,
        r.ano_mes_pag,
        r.natureza,
        r.tipo_financiamento,
        r.sql && "SQL " + displaySQL(String(r.sql).padStart(11, "0")),
      ]
        .filter(Boolean)
        .join(" · "),
    );
    cell.append(details);
  }
  $("#tx-title").textContent = total
    ? `${(state.page - 1) * 50 + 1}–${Math.min(total, state.page * 50)} de ${fmt(total)} ${total === 1 ? "transação" : "transações"}`
    : "Nenhuma transação";
  $("#prev").disabled = state.page <= 1;
  $("#next").disabled = state.page * 50 >= total;
  for (const btn of document.querySelectorAll("[data-sort]")) {
    btn.setAttribute("aria-pressed", btn.dataset.sort === state.sort);
    btn.parentNode.setAttribute(
      "aria-sort",
      btn.dataset.sort !== state.sort ? "none" : state.asc ? "ascending" : "descending",
    );
  }
  $("#tbl-tx").parentNode.scrollTop = 0;
}

main();
