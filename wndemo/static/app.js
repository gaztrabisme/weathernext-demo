/* WeatherNext internal demo page. Plain JavaScript, no build step. */
(function () {
  "use strict";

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
  };

  const map = L.map("map", { preferCanvas: true }).setView([15.0, 112.0], 5);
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

  function colourFor(value, min, max) {
    if (!isFinite(value)) { return "#9aa4b2"; }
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
      state.model = health.default;
      modelSelect.value = state.model;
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
          units: p90.units,
          lat: p90.lat,
          lon: p90.lon,
          values: p90.values.map(function (row, i) {
            return row.map(function (value, j) { return value - p10.values[i][j]; });
          }),
        };
      });
    }
    return api("/field", { model: model, run: state.run, field: field, stat: stat, lead: lead });
  }

  function loadField() {
    if (!state.model) { return Promise.resolve(); }
    return fetchField(state.model, state.field, state.stat, state.lead).then(function (grid) {
      state.lastGrid = grid;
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
          const rect = L.rectangle([
            [lat[i] - dLat / 2, lon[j] - dLon / 2],
            [lat[i] + dLat / 2, lon[j] + dLon / 2],
          ], {
            stroke: false,
            fillColor: colourFor(value, min, max),
            fillOpacity: 0.65,
          });
          rect.bindTooltip(
            grid.field + " (" + grid.stat + ") " + (isFinite(value) ? value.toFixed(2) : "–") +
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
      const dirGrid = result[0];
      const spdGrid = result[1];
      const layer = L.layerGroup();
      for (let i = 0; i < dirGrid.lat.length; i += 1) {
        for (let j = 0; j < dirGrid.lon.length; j += 1) {
          const deg = dirGrid.values[i][j];
          const spd = spdGrid.values[i][j];
          if (!isFinite(deg) || !isFinite(spd)) { continue; }
          const icon = L.divIcon({
            className: "",
            html: '<div class="wind-arrow" style="transform: rotate(' + deg + 'deg); opacity:' +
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
          if (isFinite(v)) {
            if (v < minY) { minY = v; }
            if (v > maxY) { maxY = v; }
          }
        });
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
      ctx.beginPath();
      data.lead_hours.forEach(function (lead, index) {
        const x = xFor(lead);
        const y = yFor(data.p90[index]);
        if (index === 0) { ctx.moveTo(x, y); } else { ctx.lineTo(x, y); }
      });
      for (let index = data.lead_hours.length - 1; index >= 0; index -= 1) {
        ctx.lineTo(xFor(data.lead_hours[index]), yFor(data.p10[index]));
      }
      ctx.closePath();
      ctx.fillStyle = fill;
      ctx.fill();
    }
    function drawLine(data, colour, widthPx) {
      ctx.beginPath();
      data.lead_hours.forEach(function (lead, index) {
        const x = xFor(lead);
        const y = yFor(data.mean[index]);
        if (index === 0) { ctx.moveTo(x, y); } else { ctx.lineTo(x, y); }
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

  map.on("click", function (event) {
    const lat = event.latlng.lat;
    const lon = event.latlng.lng;
    pointInfo.textContent = "Loading point " + lat.toFixed(2) + ", " + lon.toFixed(2) + " …";
    const params = { model: state.model, run: state.run, lat: lat, lon: lon, field: state.field };
    const primary = api("/point", params);
    let secondary = Promise.resolve(null);
    if (state.compare && state.secondModel && state.secondModel !== state.model) {
      secondary = api("/point", {
        model: state.secondModel,
        lat: lat,
        lon: lon,
        field: state.field,
      }).catch(function () { return null; });
    }
    Promise.all([primary, secondary]).then(function (result) {
      const first = result[0];
      const second = result[1];
      pointInfo.textContent = state.field + " @ " + lat.toFixed(2) + ", " + lon.toFixed(2) +
        " (" + first.units + ")" + (second ? " — second model overlaid" : "");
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

  playBtn.addEventListener("click", function () {
    if (state.playing) {
      clearInterval(state.playing);
      state.playing = null;
      playBtn.textContent = "▶ Play";
      return;
    }
    playBtn.textContent = "⏸ Pause";
    state.playing = setInterval(function () {
      state.lead = (state.lead + 6) % 366;
      if (state.lead > 360) { state.lead = 0; }
      leadInput.value = String(state.lead);
      updateLeadLabel();
      loadField();
    }, 900);
  });

  modelSelect.addEventListener("change", function () {
    state.model = modelSelect.value;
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
  loadHealth().catch(function (err) {
    pointInfo.textContent = "Startup error: " + err.message;
  });
})();
