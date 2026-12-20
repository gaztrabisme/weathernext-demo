/* WeatherNext internal demo page. Plain JavaScript, no build step. */
(function () {
  "use strict";

  const ATTRIBUTION_DEFAULT = "Forecast data: Google DeepMind WeatherNext (CC BY 4.0) via Open-Meteo (CC BY 4.0); ECMWF IFS ensemble via Open-Meteo";
  const ATTRIBUTION_WN3 = "Google DeepMind WeatherNext 3; real-time data under GDM experimental terms";

  const state = {
    health: null,
    model: "",
    run: "",
    field: "pressure_msl",
    stat: "mean",
    lead: 0,
    compare: false,
    playing: null,
    gridLayer: null,
    arrowLayer: null,
    trackLayer: null,
    lastGrid: null,
    secondModel: null,
    runsCache: {},
  };

  const map = L.map("map", { preferCanvas: true, worldCopyJump: true }).setView([15.0, 112.0], 5);
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 18,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  }).addTo(map);
  L.control.scale({ imperial: false }).addTo(map);
  L.control.layers(null, null, { position: "topright" }).addTo(map);

  const modelSelect = document.getElementById("model");
  const runSelect = document.getElementById("run");
  const leadInput = document.getElementById("lead");
  const leadLabel = document.getElementById("leadLabel");
  const playBtn = document.getElementById("playBtn");
  const compareInput = document.getElementById("compare");
  const fetchTimeEl = document.getElementById("fetchTime");
  const legendMin = document.getElementById("legendMin");
  const legendMax = document.getElementById("legendMax");
  const pointInfo = document.getElementById("pointInfo");
  const chartCanvas = document.getElementById("chart");
  const attributionEl = document.getElementById("attribution");
  const unitsBadge = document.getElementById("unitsBadge");
  const statInputs = Array.prototype.slice.call(
    document.querySelectorAll('input[name="stat"]')
  );

  function api(path, params) {
    const url = new URL(path, window.location.origin);
    Object.keys(params || {}).forEach(function (key) {
      const value = params[key];
      if (value !== undefined && value !== null && value !== "") {
        url.searchParams.set(key, value);
      }
    });
    return fetch(url.toString()).then(function (response) {
      if (!response.ok) {
        return response.json().catch(function () { return {}; }).then(function (body) {
          throw new Error(body.detail || ("HTTP " + response.status));
        });
      }
      return response.json();
    });
  }

  function setFetchTime() {
    fetchTimeEl.textContent = "Fetched " + new Date().toLocaleTimeString();
  }

  function updateAttribution(model) {
    if (!attributionEl) { return; }
    const isWn3 = typeof model === "string" &&
      (model.indexOf("wn3") !== -1 || model.indexOf("bigquery") !== -1);
    attributionEl.textContent = isWn3 ? ATTRIBUTION_WN3 : ATTRIBUTION_DEFAULT;
  }

  function updateUnitsBadge(verified) {
    if (!unitsBadge) { return; }
    unitsBadge.hidden = verified !== false;
  }

  function updateStatAvailability() {
    const isDirection = state.field === "wind_direction_10m";
    let needsMean = false;
    statInputs.forEach(function (input) {
      const disable = isDirection && input.value !== "mean";
      input.disabled = disable;
      if (disable && input.checked) { needsMean = true; }
    });
    if (isDirection && (needsMean || state.stat !== "mean")) {
      state.stat = "mean";
      const meanInput = statInputs.find(function (input) { return input.value === "mean"; });
      if (meanInput) { meanInput.checked = true; }
    }
  }

  function colourFor(value, min, max) {
    if (value === null || value === undefined || !isFinite(value)) { return "#9aa4b2"; }
    const t = max > min ? Math.max(0, Math.min(1, (value - min) / (max - min))) : 0.5;
    const stops = [
      [43, 92, 158],
      [70, 167, 199],
      [231, 214, 90],
      [224, 122, 63],
      [168, 33, 29],
    ];
    const scaled = t * (stops.length - 1);
    const idx = Math.min(stops.length - 2, Math.floor(scaled));
    const frac = scaled - idx;
    const a = stops[idx];
    const b = stops[idx + 1];
    const r = Math.round(a[0] + (b[0] - a[0]) * frac);
    const g = Math.round(a[1] + (b[1] - a[1]) * frac);
    const bl = Math.round(a[2] + (b[2] - a[2]) * frac);
    return "rgb(" + r + "," + g + "," + bl + ")";
  }

  function clearGrid() {
    if (state.gridLayer) { map.removeLayer(state.gridLayer); state.gridLayer = null; }
    if (state.arrowLayer) { map.removeLayer(state.arrowLayer); state.arrowLayer = null; }
  }

  function loadHealth() {
    return api("/health").then(function (health) {
      state.health = health;
      modelSelect.innerHTML = "";
      Object.keys(health.backends).forEach(function (name) {
        const backend = health.backends[name];
        const option = document.createElement("option");
        option.value = name;
        option.textContent = name + (backend.available ? "" : " (unavailable)");
        if (!backend.available) {
          option.disabled = true;
          option.title = backend.reason || "unavailable";
        }
        modelSelect.appendChild(option);
      });
      let chosen = health.default;
      if (!health.backends[chosen] || !health.backends[chosen].available) {
        const firstAvailable = Object.keys(health.backends).find(function (name) {
          return health.backends[name].available;
        });
        if (firstAvailable) { chosen = firstAvailable; }
      }
      state.model = chosen;
      modelSelect.value = state.model;
      updateAttribution(state.model);
      const others = Object.keys(health.backends).filter(function (name) {
        return name !== state.model && health.backends[name].available;
      });
      state.secondModel = health.backends["openmeteo_ecmwf_ens"]
        ? "openmeteo_ecmwf_ens" : (others[0] || null);
      return loadRuns();
    });
  }

  function loadRuns() {
    return api("/runs", { model: state.model }).then(function (body) {
      runSelect.innerHTML = "";
      const runs = body.runs.slice().reverse();
      runs.forEach(function (run) {
        const option = document.createElement("option");
        option.value = run;
        option.textContent = run;
        runSelect.appendChild(option);
      });
      state.runsCache[state.model] = body.runs.slice();
      state.run = runSelect.value;
      return Promise.all([loadField(), loadTracks()]);
    });
  }

  function fetchField(model, field, stat, lead) {
    if (stat === "spread") {
      if (field === "wind_direction_10m") {
        return api("/field", { model: model, run: state.run, field: field, stat: "mean", lead: lead });
      }
      return Promise.all([
        api("/field", { model: model, run: state.run, field: field, stat: "p90", lead: lead }),
        api("/field", { model: model, run: state.run, field: field, stat: "p10", lead: lead }),
      ]).then(function (pair) {
        const p90 = pair[0];
        const p10 = pair[1];
        return {
          model: p90.model,
          run: p90.run,
          field: p90.field,
          stat: "spread",
          lead_hours: p90.lead_hours,
          leads: p90.leads,
          units: p90.units,
          source_units_verified: p90.source_units_verified,
          lat: p90.lat,
          lon: p90.lon,
          values: p90.values.map(function (row, i) {
            return row.map(function (value, j) {
              const other = p10.values[i][j];
              if (value === null || other === null || !isFinite(value) || !isFinite(other)) {
                return null;
              }
              return value - other;
            });
          }),
        };
      });
    }
    return api("/field", { model: model, run: state.run, field: field, stat: stat, lead: lead });
  }

  function updateLeadRange(grid) {
    const leads = (grid && grid.leads) || [];
    if (leads.length) {
      const maxLead = Math.max.apply(null, leads);
      if (isFinite(maxLead)) {
        leadInput.max = String(maxLead);
        if (state.lead > maxLead) {
          state.lead = maxLead;
          leadInput.value = String(maxLead);
          updateLeadLabel();
        }
      }
    }
  }

  function loadField() {
    if (!state.model) { return Promise.resolve(); }
    return fetchField(state.model, state.field, state.stat, state.lead).then(function (grid) {
      state.lastGrid = grid;
      updateUnitsBadge(grid.source_units_verified);
      updateLeadRange(grid);
      clearGrid();
      state.gridLayer = L.layerGroup().addTo(map);
      const lat = grid.lat;
      const lon = grid.lon;
      const values = grid.values;
      let min = Infinity;
      let max = -Infinity;
      values.forEach(function (row) {
        row.forEach(function (v) {
          if (v !== null && isFinite(v)) {
            if (v < min) { min = v; }
            if (v > max) { max = v; }
          }
        });
      });
      const dLat = lat.length > 1 ? Math.abs(lat[1] - lat[0]) : 2.0;
      const dLon = lon.length > 1 ? Math.abs(lon[1] - lon[0]) : 2.0;
      for (let i = 0; i < lat.length; i += 1) {
        for (let j = 0; j < lon.length; j += 1) {
          const value = values[i][j];
          if (value === null || value === undefined || !isFinite(value)) { continue; }
          const rect = L.rectangle([
            [lat[i] - dLat / 2, lon[j] - dLon / 2],
            [lat[i] + dLat / 2, lon[j] + dLon / 2],
          ], {
            stroke: false,
            fillColor: colourFor(value, min, max),
            fillOpacity: 0.65,
          });
          rect.bindTooltip(
            grid.field + " (" + grid.stat + ") " + value.toFixed(2) +
            " " + grid.units + " @ +" + grid.lead_hours + "h"
          );
          rect.addTo(state.gridLayer);
        }
      }
      legendMin.textContent = isFinite(min) ? min.toFixed(1) : "–";
      legendMax.textContent = isFinite(max) ? max.toFixed(1) : "–";
      setFetchTime();
      if (state.field === "wind_speed_10m" || state.field === "wind_direction_10m") {
        return loadWindArrows(grid);
      }
      return null;
    }).catch(function (err) {
      pointInfo.textContent = "Field error: " + err.message;
    });
  }

  function loadWindArrows(grid) {
    const forField = state.field;
    const forLead = state.lead;
    const forModel = state.model;
    const needs = [];
    if (state.field !== "wind_direction_10m") {
      needs.push(fetchField(state.model, "wind_direction_10m", "mean", state.lead));
    } else {
      needs.push(Promise.resolve(grid));
    }
    if (state.field !== "wind_speed_10m") {
      needs.push(fetchField(state.model, "wind_speed_10m", "mean", state.lead));
    } else {
      needs.push(Promise.resolve(grid));
    }
    return Promise.all(needs).then(function (result) {
      // A reply for an older selection must not draw over the current field.
      if (state.field !== forField || state.lead !== forLead || state.model !== forModel) { return; }
      if (state.arrowLayer) { map.removeLayer(state.arrowLayer); state.arrowLayer = null; }
      const dirGrid = result[0];
      const spdGrid = result[1];
      const layer = L.layerGroup();
      for (let i = 0; i < dirGrid.lat.length; i += 1) {
        for (let j = 0; j < dirGrid.lon.length; j += 1) {
          const deg = dirGrid.values[i][j];
          const spd = spdGrid.values[i][j];
          if (deg === null || spd === null || !isFinite(deg) || !isFinite(spd)) { continue; }
          const downwind = (deg + 180) % 360;
          const icon = L.divIcon({
            className: "",
            html: '<div class="wind-arrow" style="transform: rotate(' + downwind +
              'deg); opacity:' +
              Math.max(0.35, Math.min(1, spd / 15)).toFixed(2) + '">&#8593;</div>',
            iconSize: [18, 18],
            iconAnchor: [9, 9],
          });
          L.marker([dirGrid.lat[i], dirGrid.lon[j]], { icon: icon, interactive: false }).addTo(layer);
        }
      }
      state.arrowLayer = layer.addTo(map);
    }).catch(function () { /* arrows are optional */ });
  }

  function loadTracks() {
    if (!state.model) { return Promise.resolve(); }
    return api("/tracks", { model: state.model, run: state.run }).then(function (fc) {
      if (state.trackLayer) { map.removeLayer(state.trackLayer); }
      state.trackLayer = L.layerGroup().addTo(map);
      (fc.features || []).forEach(function (feature) {
        const props = feature.properties || {};
        const isMean = props.kind === "mean";
        const latlngs = (feature.geometry.coordinates || []).map(function (pair) {
          return [pair[1], pair[0]];
        });
        if (latlngs.length < 2) { return; }
        const line = L.polyline(latlngs, {
          color: isMean ? "#0b2d5c" : "#7b8794",
          weight: isMean ? 4 : 1.2,
          opacity: isMean ? 0.95 : 0.45,
        });
        const first = (props.points || [])[0];
        if (isMean && first) {
          line.bindTooltip("Low track, min " + Number(first.p_min).toFixed(1) + " hPa");
        }
        line.addTo(state.trackLayer);
        if (isMean) {
          (props.points || []).forEach(function (point) {
            if (point.lat === null || point.lon === null ||
                !isFinite(point.lat) || !isFinite(point.lon)) { return; }
            L.circleMarker([point.lat, point.lon], {
              radius: 3,
              color: "#0b2d5c",
              fillColor: "#ffffff",
              fillOpacity: 1,
              weight: 1,
            }).bindTooltip("+" + point.lead_hours + "h: " + Number(point.p_min).toFixed(1) + " hPa")
              .addTo(state.trackLayer);
          });
        }
      });
    }).catch(function (err) {
      pointInfo.textContent = "Tracks error: " + err.message;
    });
  }

  function drawChart(primary, secondary) {
    const ctx = chartCanvas.getContext("2d");
    const width = chartCanvas.width;
    const height = chartCanvas.height;
    ctx.clearRect(0, 0, width, height);
    const series = [primary];
    if (secondary) { series.push(secondary); }
    let minY = Infinity;
    let maxY = -Infinity;
    series.forEach(function (data) {
      [data.p10, data.p90].forEach(function (arr) {
        (arr || []).forEach(function (v) {
          if (v !== null && isFinite(v)) {
            if (v < minY) { minY = v; }
            if (v > maxY) { maxY = v; }
          }
        });
      });
      (data.mean || []).forEach(function (v) {
        if (v !== null && isFinite(v)) {
          if (v < minY) { minY = v; }
          if (v > maxY) { maxY = v; }
        }
      });
    });
    if (!isFinite(minY) || !isFinite(maxY)) { return; }
    if (maxY === minY) { maxY += 1; minY -= 1; }
    const pad = { left: 38, right: 10, top: 10, bottom: 22 };
    const plotW = width - pad.left - pad.right;
    const plotH = height - pad.top - pad.bottom;
    const leads = primary.lead_hours || [];
    const maxLead = Math.max.apply(null, leads.concat([1]));
    function xFor(lead) { return pad.left + (lead / maxLead) * plotW; }
    function yFor(value) {
      return pad.top + (1 - (value - minY) / (maxY - minY)) * plotH;
    }
    ctx.strokeStyle = "#d5dce5";
    ctx.lineWidth = 1;
    ctx.strokeRect(pad.left, pad.top, plotW, plotH);
    ctx.fillStyle = "#526071";
    ctx.font = "10px sans-serif";
    ctx.fillText(maxY.toFixed(1), 2, pad.top + 8);
    ctx.fillText(minY.toFixed(1), 2, pad.top + plotH);
    ctx.fillText("+" + maxLead + "h", width - pad.right - 32, height - 5);

    function drawBand(data, fill) {
      if (!data.p10 || !data.p90) { return; }
      let segment = [];
      function flush() {
        if (segment.length >= 2) {
          ctx.beginPath();
          segment.forEach(function (point, index) {
            if (index === 0) { ctx.moveTo(point.x, point.y90); } else { ctx.lineTo(point.x, point.y90); }
          });
          for (let index = segment.length - 1; index >= 0; index -= 1) {
            ctx.lineTo(segment[index].x, segment[index].y10);
          }
          ctx.closePath();
          ctx.fillStyle = fill;
          ctx.fill();
        }
        segment = [];
      }
      data.lead_hours.forEach(function (lead, index) {
        const low = data.p10[index];
        const high = data.p90[index];
        if (low === null || high === null || low === undefined || high === undefined ||
            !isFinite(low) || !isFinite(high)) {
          flush();
          return;
        }
        const x = xFor(lead);
        segment.push({ x: x, y10: yFor(low), y90: yFor(high) });
      });
      flush();
    }
    function drawLine(data, colour, widthPx) {
      ctx.beginPath();
      let pen = false;
      data.lead_hours.forEach(function (lead, index) {
        const value = data.mean[index];
        if (value === null || value === undefined || !isFinite(value)) {
          pen = false;
          return;
        }
        const x = xFor(lead);
        const y = yFor(value);
        if (!pen) {
          ctx.moveTo(x, y);
          pen = true;
        } else {
          ctx.lineTo(x, y);
        }
      });
      ctx.strokeStyle = colour;
      ctx.lineWidth = widthPx;
      ctx.stroke();
    }
    drawBand(primary, "rgba(43, 92, 158, 0.22)");
    drawLine(primary, "#2b5c9e", 2);
    if (secondary) {
      drawBand(secondary, "rgba(190, 60, 40, 0.12)");
      drawLine(secondary, "#be3c28", 2);
    }
  }

  function runsFor(model) {
    if (state.runsCache[model]) {
      return Promise.resolve(state.runsCache[model]);
    }
    return api("/runs", { model: model }).then(function (body) {
      const runs = body.runs || [];
      state.runsCache[model] = runs.slice();
      return runs;
    });
  }

  function pickCompareRun(runs, target) {
    if (!runs || !runs.length) { return null; }
    if (runs.indexOf(target) !== -1) { return target; }
    const targetMs = Date.parse(target);
    if (!isFinite(targetMs)) { return runs[runs.length - 1]; }
    let best = null;
    let bestMs = -Infinity;
    runs.forEach(function (run) {
      const ms = Date.parse(run);
      if (!isFinite(ms)) { return; }
      if (ms === targetMs) { best = run; bestMs = ms; }
      if (ms <= targetMs && ms > bestMs) {
        best = run;
        bestMs = ms;
      }
    });
    return best;
  }

  map.on("click", function (event) {
    const wrapped = map.wrapLatLng(event.latlng);
    const lat = wrapped.lat;
    const lon = wrapped.lng;
    pointInfo.textContent = "Loading point " + lat.toFixed(2) + ", " + lon.toFixed(2) + " …";
    const params = { model: state.model, run: state.run, lat: lat, lon: lon, field: state.field };
    const primary = api("/point", params);
    let secondary = Promise.resolve(null);
    if (state.compare && state.secondModel && state.secondModel !== state.model) {
      secondary = runsFor(state.secondModel).then(function (runs) {
        const run = pickCompareRun(runs, state.run);
        if (!run) { return null; }
        return api("/point", {
          model: state.secondModel,
          run: run,
          lat: lat,
          lon: lon,
          field: state.field,
        }).then(function (response) {
          response._compareRun = run;
          return response;
        });
      }).catch(function () { return null; });
    }
    Promise.all([primary, secondary]).then(function (result) {
      const first = result[0];
      const second = result[1];
      updateUnitsBadge(first.source_units_verified);
      let label = state.field + " @ " + lat.toFixed(2) + ", " + lon.toFixed(2) +
        " (" + first.units + ")" + (first.run ? " — run " + first.run : "");
      if (second) {
        label += " — second model " + second.model +
          " @ run " + (second._compareRun || second.run || "");
      }
      pointInfo.textContent = label;
      drawChart(first, second);
      setFetchTime();
    }).catch(function (err) {
      pointInfo.textContent = "Point error: " + err.message;
    });
  });

  function updateLeadLabel() {
    leadLabel.textContent = "+" + state.lead + " h";
  }

  leadInput.addEventListener("input", function () {
    state.lead = parseInt(leadInput.value, 10) || 0;
    updateLeadLabel();
    loadField();
  });

  function stopPlayback() {
    if (state.playing) {
      clearTimeout(state.playing);
      state.playing = null;
    }
    playBtn.textContent = "▶ Play";
  }

  function playNextFrame() {
    if (!state.playing) { return; }
    const maxLead = parseInt(leadInput.max, 10);
    const limit = isFinite(maxLead) ? maxLead : 360;
    state.lead = state.lead + 6;
    if (state.lead > limit) { state.lead = 0; }
    leadInput.value = String(state.lead);
    updateLeadLabel();
    Promise.resolve(loadField()).then(function () {
      if (state.playing) {
        state.playing = setTimeout(playNextFrame, 900);
      }
    });
  }

  playBtn.addEventListener("click", function () {
    if (state.playing) {
      stopPlayback();
      return;
    }
    playBtn.textContent = "⏸ Pause";
    state.playing = setTimeout(playNextFrame, 0);
  });

  modelSelect.addEventListener("change", function () {
    state.model = modelSelect.value;
    state.runsCache = {};
    updateAttribution(state.model);
    loadRuns();
  });

  runSelect.addEventListener("change", function () {
    state.run = runSelect.value;
    Promise.all([loadField(), loadTracks()]);
  });

  document.querySelectorAll('input[name="field"]').forEach(function (input) {
    input.addEventListener("change", function () {
      if (input.checked) {
        state.field = input.value;
        updateStatAvailability();
        loadField();
      }
    });
  });

  document.querySelectorAll('input[name="stat"]').forEach(function (input) {
    input.addEventListener("change", function () {
      if (input.checked) {
        state.stat = input.value;
        loadField();
      }
    });
  });

  compareInput.addEventListener("change", function () {
    state.compare = compareInput.checked;
  });

  updateLeadLabel();
  updateStatAvailability();
  loadHealth().catch(function (err) {
    pointInfo.textContent = "Startup error: " + err.message;
  });
})();
