import { safe } from "./state.js";
export function createMap({
  $,
  q,
  fmt,
  fmtMoney,
  fmtCompact,
  areaFactor,
  circleCoords,
  writeUrlState,
  pick,
  coverage,
  visible,
}) {
  // ---------- Map: grid of cells aggregated in DuckDB, drawn with MapLibre ----------
  const dark = () => document.documentElement.dataset.theme === "dark";
  const basemap = () => "https://tiles.openfreemap.org/styles/" + (dark() ? "dark" : "positron");
  // Light colors recede on the light basemap and stand out on the dark one.
  const MAP_RAMP = ["#104281", "#1c5cab", "#2a78d6", "#5598e7", "#86b6ef", "#b7d3f6", "#cde2fb"];
  const MAP_MIN_N = 3; // price metrics need a few transações per cell to mean anything
  let map = null,
    mapLoaded = false,
    mapState = null,
    mapLastSize = null,
    mapLastFitW = null;
  let mapBusy = false,
    mapPending = false;
  let mapCells = null; // last fetched cells: { cells, size, metric }

  // Hex grid in a local metric plane: degrees → meters at São Paulo's latitude
  const HEX_KX = 111320 * Math.cos((-23.55 * Math.PI) / 180),
    HEX_KY = 110574;

  // Hexagon radius (center → vertex) in meters, halving per zoom level:
  // ~2.4 km across at city zoom → ~80 m close up
  function mapCellSize() {
    const z = Math.floor(map.getZoom());
    return Math.max(45, 1400 / 2 ** Math.max(0, z - 10));
  }

  // Pointy-top hexagon around axial cell (q, r) of radius R, as [lon, lat] ring
  function hexCenter(q, r, R) {
    return [(R * Math.sqrt(3) * (q + r / 2)) / HEX_KX, (R * 1.5 * r) / HEX_KY];
  }
  function hexRing(q, r, R) {
    const [lon, lat] = hexCenter(q, r, R);
    return Array.from({ length: 7 }, (_, i) => {
      const a = (Math.PI / 180) * (60 * (i % 6) - 30);
      return [lon + (R * Math.cos(a)) / HEX_KX, lat + (R * Math.sin(a)) / HEX_KY];
    });
  }

  function initMap() {
    if (!window.maplibregl) {
      $("#map").textContent = "Mapa indisponível.";
      return;
    }
    try {
      map = new maplibregl.Map({
        container: "map",
        style: basemap(),
        center: [-46.63, -23.6],
        zoom: 9.5,
        attributionControl: { compact: true },
        preserveDrawingBuffer: true, // otherwise the map prints blank
      });
    } catch (e) {
      console.warn(e);
      map = null;
      $("#map").textContent = "Mapa indisponível (WebGL desativado?).";
      return;
    }
    map.on("error", () => {
      if (!mapLoaded)
        $("#map-legend").textContent = "Mapa indisponível. Os resultados numéricos continuam disponíveis.";
    });
    map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
    // "Locate me": blue dot + accuracy circle, and the position becomes the
    // radius center (500 m if none chosen) — transações around where you stand.
    // One-shot (no tracking) so walking around doesn't re-query constantly.
    const geolocate = new maplibregl.GeolocateControl({
      positionOptions: { enableHighAccuracy: true },
      trackUserLocation: false,
      showAccuracyCircle: true,
    });
    map.addControl(geolocate, "top-right");
    geolocate.on("geolocate", (pos) => {
      pick({ lat: +pos.coords.latitude.toFixed(5), lon: +pos.coords.longitude.toFixed(5), fromGps: true });
    });
    map.on("style.load", () => {
      if (map.getSource("cells")) return;
      const outline = dark() ? "#0f1419" : "#ffffff";
      const marker = dark() ? "#e7ecf3" : "#172b36";
      map.addSource("cells", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
      // Cells go above roads/buildings but under the trailing block of labels
      // (street/place names), and fade as you zoom in where the streets matter more
      const styleLayers = map.getStyle().layers;
      const lastShape = styleLayers.findLastIndex((l) => l.type !== "symbol");
      const firstLabel = styleLayers[lastShape + 1]?.id;
      map.addLayer(
        {
          id: "cells-fill",
          type: "fill",
          source: "cells",
          paint: {
            "fill-color": ["get", "color"],
            "fill-opacity": ["interpolate", ["linear"], ["zoom"], 10, 0.65, 13, 0.5, 16, 0.4],
          },
        },
        firstLabel,
      );
      // Thin surface-colored outline keeps adjacent cells apart
      map.addLayer(
        {
          id: "cells-line",
          type: "line",
          source: "cells",
          paint: { "line-color": outline, "line-width": 0.6, "line-opacity": 0.6 },
        },
        firstLabel,
      );
      map.addSource("radius", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
      map.addLayer({
        id: "radius-line",
        type: "line",
        source: "radius",
        filter: ["==", "$type", "Polygon"],
        paint: { "line-color": marker, "line-width": 1.5, "line-dasharray": [3, 2] },
      });
      map.addLayer({
        id: "radius-center",
        type: "circle",
        source: "radius",
        filter: ["==", "$type", "Point"],
        paint: {
          "circle-radius": 5,
          "circle-color": marker,
          "circle-stroke-color": outline,
          "circle-stroke-width": 2,
        },
      });
      // Compact attribution starts expanded and covers the map on phones; keep it behind the ⓘ
      document.querySelector("#map .maplibregl-ctrl-attrib")?.classList.remove("maplibregl-compact-show");
      mapLoaded = true;
      scheduleMap();
    });
    // Click picks the center for a radius search (500 m if none chosen yet)
    map.on("click", (e) => {
      if (!confirm("Pesquisar vendas em um raio ao redor deste ponto?")) return;
      pick({ lat: +e.lngLat.lat.toFixed(5), lon: +e.lngLat.lng.toFixed(5) });
    });

    const popup = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 8 });
    map.on("mousemove", "cells-fill", (e) => {
      map.getCanvas().style.cursor = "pointer";
      const p = e.features[0].properties;
      const m2Label = areaFactor() > 0 ? "R$/m² privativo" : "R$/m² construído";
      popup
        .setLngLat(e.lngLat)
        .setHTML(
          `<b>${fmt(p.n)}</b> transações · ${fmt(p.n_m2)} com preço/m²<br>` +
            `Período ${safe(coverage())}<br>` +
            `Mediana valor: ${fmtMoney(p.med_val)}<br>` +
            `Mediana ${m2Label}: ${p.n_m2 >= MAP_MIN_N ? fmtMoney(p.med_m2) : "—"}`,
        )
        .addTo(map);
    });
    map.on("mouseleave", "cells-fill", () => {
      map.getCanvas().style.cursor = "";
      popup.remove();
    });
    // Zooming across a level changes the cell size (new query); otherwise just recolor
    map.on("moveend", () => {
      if (mapCellSize() !== mapLastSize) scheduleMap();
      else paintMap();
    });
    $("#map-metric").addEventListener("change", () => {
      writeUrlState();
      scheduleMap();
    });
  }

  // Zoom to where the filtered rows are (2nd–98th percentile, so a stray SQL
  // on the other side of town doesn't zoom the map out)
  async function fitMap(radius) {
    if (radius) {
      const ring = circleCoords(radius, 16);
      const xs = ring.map((c) => c[0]),
        ys = ring.map((c) => c[1]);
      map.fitBounds(
        [
          [Math.min(...xs), Math.min(...ys)],
          [Math.max(...xs), Math.max(...ys)],
        ],
        { padding: 30, duration: 0 },
      );
      return;
    }
    const [b] = await q(`
    SELECT quantile_cont(lat, 0.02) s, quantile_cont(lat, 0.98) n,
           quantile_cont(lon, 0.02) w, quantile_cont(lon, 0.98) e, count(lat) c
    FROM filt WHERE lat IS NOT NULL`);
    if (!b.c) return;
    const pad = 0.003;
    map.fitBounds(
      [
        [b.w - pad, b.s - pad],
        [b.e + pad, b.n + pad],
      ],
      { padding: 30, maxZoom: 15, duration: 0 },
    );
  }

  async function scheduleMap() {
    if (!mapLoaded || !mapState || !visible()) return;
    if (mapBusy) {
      mapPending = true;
      return;
    }
    mapBusy = true;
    try {
      do {
        mapPending = false;
        await drawMap();
      } while (mapPending);
    } catch (e) {
      console.error(e);
    } finally {
      mapBusy = false;
    }
  }

  async function drawMap() {
    const { m2, radius } = mapState;
    map.getSource("radius").setData({
      type: "FeatureCollection",
      features: radius
        ? [
            {
              type: "Feature",
              geometry: { type: "Polygon", coordinates: [circleCoords(radius)] },
              properties: {},
            },
            {
              type: "Feature",
              geometry: { type: "Point", coordinates: [radius.lon, radius.lat] },
              properties: {},
            },
          ]
        : [],
    });
    const size = mapCellSize();
    mapLastSize = size;
    const metric = $("#map-metric").value;
    const rows = await q(`
    -- point → fractional axial hex coords → cube rounding (redblobgames.com/grids/hexagons)
    WITH f AS (
      SELECT *, (sqrt(3) / 3 * lon * ${HEX_KX} - lat * ${HEX_KY} / 3) / ${size} AS fq,
                (2.0 / 3 * lat * ${HEX_KY}) / ${size} AS fr
      FROM filt WHERE lat IS NOT NULL
    ), c AS (
      SELECT *, round(fq) AS rq, round(fr) AS rr, round(-fq - fr) AS rs,
             abs(round(fq) - fq) AS dq, abs(round(fr) - fr) AS dr, abs(round(-fq - fr) + fq + fr) AS ds
      FROM f
    )
    SELECT (CASE WHEN dq > dr AND dq > ds THEN -rr - rs ELSE rq END)::INTEGER AS hq,
           (CASE WHEN dq > dr AND dq > ds THEN rr WHEN dr > ds THEN -rq - rs ELSE rr END)::INTEGER AS hr,
           count(*) AS n, median(valor_transacao) AS med_val,
           median(${m2}) AS med_m2, count(preco_m2) AS n_m2
    FROM c
    GROUP BY 1, 2`);

    const valueOf = {
      n: (r) => r.n,
      m2: (r) => (r.n_m2 >= MAP_MIN_N ? r.med_m2 : null),
      val: (r) => (r.n >= MAP_MIN_N ? r.med_val : null),
    }[metric];
    mapCells = { cells: rows.map((r) => ({ ...r, v: valueOf(r) })), size, metric };
    paintMap();
  }

  // Color classes come from the cells currently in view, so zooming into an
  // expensive area still shows contrast inside it. Re-run on every pan/zoom
  // (no query — just recolors the cells already fetched).
  function paintMap() {
    if (!mapLoaded || !mapCells) return;
    const { cells, size, metric } = mapCells;
    const b = map.getBounds();
    const visible = cells.filter((c) => {
      const [lon, lat] = hexCenter(c.hq, c.hr, size);
      return lat >= b.getSouth() && lat <= b.getNorth() && lon >= b.getWest() && lon <= b.getEast();
    });
    const basis = visible.length ? visible : cells;

    // Quantile classes; collapse duplicate breaks (lots of cells with
    // exactly 1 deal) so every class is real
    const sorted = basis
      .map((c) => c.v)
      .filter((v) => v != null)
      .sort((a, b) => a - b);
    const breaks = [
      ...new Set(
        MAP_RAMP.slice(1)
          .map((_, i) => sorted[Math.floor(((i + 1) / MAP_RAMP.length) * sorted.length)])
          .filter((x) => x > sorted[0]),
      ),
    ];
    // Fewer classes than colors → spread them evenly across the ramp
    const last = MAP_RAMP.length - 1;
    const ramp = Array.from(
      { length: breaks.length + 1 },
      (_, i) => MAP_RAMP[breaks.length ? Math.round((i * last) / breaks.length) : last],
    );
    if (!dark()) ramp.reverse();
    const classOf = (v) => {
      let i = 0;
      while (i < breaks.length && v >= breaks[i]) i++;
      return i;
    };

    // Panning within an area usually keeps the same classes: skip the
    // (costly, with many cells) re-upload when nothing would change
    const key = JSON.stringify([breaks, cells.length, sorted[0]]);
    if (key === mapCells.paintedKey) return;
    mapCells.paintedKey = key;

    const features = cells.map((c) => {
      return {
        type: "Feature",
        geometry: { type: "Polygon", coordinates: [hexRing(c.hq, c.hr, size)] },
        properties: {
          n: c.n,
          med_val: c.med_val,
          med_m2: c.med_m2,
          n_m2: c.n_m2,
          color: c.v == null ? "#999999" : ramp[classOf(c.v)],
        },
      };
    });
    map.getSource("cells").setData({ type: "FeatureCollection", features });

    const fmtV = metric === "n" ? (v) => fmt(v) : (v) => fmtCompact(Math.round(v));
    const edges = [sorted[0], ...breaks];
    const metricLabel = {
      n: "Transações",
      m2: areaFactor() > 0 ? "Mediana R$/m² privativo" : "Mediana R$/m² construído",
      val: "Mediana do valor",
    }[metric];
    const meters = Math.round((size * Math.sqrt(3)) / 10) * 10; // flat-to-flat width
    $("#map-legend").innerHTML = cells.length
      ? `<span>${metricLabel} · cinza indica amostra insuficiente</span>` +
        (sorted.length ? ramp : [])
          .map(
            (col, i) =>
              `<span class="sw"><i style="background:${col}"></i>${i === 0 ? "" : "≥ "}${fmtV(edges[i])}</span>`,
          )
          .join("") +
        `<span>· hexágono ≈ ${meters >= 1000 ? fmt(meters / 1000, 1) + " km" : meters + " m"}` +
        (metric === "n" ? "" : ` · medianas com ≥ ${MAP_MIN_N} transações`) +
        ` · cores relativas à área visível</span>`
      : `<span>Nenhuma transação com localização para os filtros atuais.</span>`;
  }

  let attempted = false;
  async function update({ m2, radius, wBase, atipOn }) {
    if (!visible()) return;
    if (!attempted) {
      attempted = true;
      initMap();
    }
    map?.resize();
    if (map) {
      mapState = { m2, radius };
      const fitKey = `${wBase}|${atipOn}`;
      if (fitKey !== mapLastFitW) {
        mapLastFitW = fitKey;
        await fitMap(radius);
      }
      scheduleMap();
    }
  }
  return {
    update,
    themeChanged() {
      if (!map) return;
      mapLoaded = false;
      mapCells = null;
      map.setStyle(basemap(), { diff: false });
    },
    recenter() {
      mapLastFitW = null;
    },
    snapshot() {
      if (mapLoaded && visible()) return map.getCanvas().toDataURL("image/png");
    },
  };
}
