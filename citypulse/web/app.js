/* CityPulse operator console */
(() => {
  "use strict";

  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const IST = { timeZone: "Asia/Kolkata" };
  const fmtTime = (ts) => new Date(ts * 1000).toLocaleTimeString("en-GB", { ...IST, hour: "2-digit", minute: "2-digit" });
  const fmtDateTime = (ts) => new Date(ts * 1000).toLocaleString("en-GB", { ...IST, day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const ago = (ts) => {
    const s = Math.max(0, Date.now() / 1000 - ts);
    if (s < 60) return `${Math.round(s)}s ago`;
    if (s < 3600) return `${Math.round(s / 60)}m ago`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.round((s % 3600) / 60)}m ago`;
    return `${Math.round(s / 86400)}d ago`;
  };
  const dur = (min) => {
    const m = Math.round(Math.abs(min));
    const t = m < 60 ? `${m}m` : m < 1440 ? `${Math.floor(m / 60)}h ${m % 60}m` : `${Math.round(m / 1440)}d`;
    return min < 0 ? `-${t}` : t;
  };

  const api = async (path, opts = {}) => {
    const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.detail ? (typeof body.detail === "string" ? body.detail : "Please check the form") : `Error ${res.status}`);
    return body;
  };

  const TYPE = {
    streetlight: { label: "Streetlights", r: 4.5 },
    bin: { label: "Smart bins", r: 5 },
    water: { label: "Water quality", r: 7 },
    air: { label: "Air quality", r: 8 },
    camera: { label: "Cameras", r: 7 },
  };
  const HEALTH = { ok: "#3ccf8e", warning: "#f5b93d", fault: "#ff5d5d", offline: "#6b7c8f" };
  const METRIC = {
    voltage_v: ["Supply voltage", "V"], power_w: ["Power", "W"], lamp_on: ["Scheduled on", ""],
    fill_pct: ["Fill level", "%"], temp_c: ["Temperature", "°C"],
    turbidity_ntu: ["Turbidity", "NTU"], chlorine_mgl: ["Residual chlorine", "mg/L"], ph: ["pH", ""],
    pm25: ["PM2.5", "µg/m³"], pm10: ["PM10", "µg/m³"],
    vehicles_per_min: ["Vehicles", "/min"], avg_speed_kmh: ["Avg speed", "km/h"],
  };
  const MAIN_METRIC = { streetlight: "power_w", bin: "fill_pct", water: "turbidity_ntu", air: "pm25", camera: "vehicles_per_min" };
  const SCN = {
    water_contamination: ["Water contamination", "Turbidity up, chlorine down at a zone's stations"],
    feeder_failure: ["Feeder failure", "One streetlight feeder loses supply"],
    bin_overflow: ["Bins overflowing", "Market-day waste fills a cluster of bins"],
    air_pollution_spike: ["Pollution spike", "PM2.5 jumps next to an air monitor"],
    gateway_down: ["Gateway down", "A zone's devices stop reporting"],
    wrong_way: ["Wrong-way vehicle", "TrafficLens camera event arrives"],
  };
  const AQI_COLORS = [[50, "#3ccf8e"], [100, "#9bd35a"], [200, "#f5d33d"], [300, "#ff9a3d"], [400, "#ff4d5e"], [9999, "#b0304a"]];
  const aqiColor = (v) => AQI_COLORS.find(([t]) => v <= t)[1];

  const S = {
    cat: null, devices: new Map(), markers: new Map(), layers: {}, incidents: [], summary: null,
    seen: new Set(), pins: L.layerGroup(), route: L.layerGroup(), openId: null, tab: "incidents",
    complaintPin: null, complaintLatLng: null, firstLoad: true,
  };

  // ------------------------------------------------------------------ map
  const map = L.map("map", { zoomControl: true, preferCanvas: true, attributionControl: true }).setView([28.585, 77.36], 12);
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19, className: "dark-tiles",
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  }).addTo(map);
  map.attributionControl.setPrefix('<a href="https://leafletjs.com">Leaflet</a>');
  S.route.addTo(map);

  function buildMap() {
    for (const t of Object.keys(TYPE)) S.layers[t] = L.layerGroup().addTo(map);
    for (const d of S.devices.values()) {
      const m = L.circleMarker([d.lat, d.lon], {
        radius: TYPE[d.type].r, weight: d.type === "streetlight" || d.type === "bin" ? 1 : 2,
        color: "#06101a", fillColor: HEALTH[d.health], fillOpacity: 0.95,
      });
      if (["water", "air", "camera"].includes(d.type)) m.setStyle({ color: "#e6eef6", weight: 1.5 });
      m.bindTooltip(esc(d.name), { direction: "top", offset: [0, -6] });
      m.on("click", () => openDevice(d.id, m));
      m.addTo(S.layers[d.type]);
      S.markers.set(d.id, m);
    }
    for (const z of S.cat.zones) {
      L.marker([z.lat + 0.0085, z.lon], { interactive: false, icon: L.divIcon({ className: "zlabel", html: esc(z.name.split(" (")[0]), iconSize: null }) }).addTo(map);
    }
    const dp = S.cat.depot;
    L.marker([dp.lat, dp.lon], { icon: L.divIcon({ className: "", html: '<div class="depot" title="Transfer station">D</div>', iconSize: [26, 26] }) })
      .bindTooltip(esc(dp.name)).addTo(map);
    S.pins.addTo(map);
    map.on("click", (e) => {
      if (S.tab !== "citizen") return;
      S.complaintLatLng = e.latlng;
      if (S.complaintPin) S.complaintPin.setLatLng(e.latlng);
      else S.complaintPin = L.marker(e.latlng).addTo(map);
      $("#cLoc").textContent = `${e.latlng.lat.toFixed(5)}, ${e.latlng.lng.toFixed(5)}`;
    });
    // chips
    const counts = {};
    for (const d of S.devices.values()) counts[d.type] = (counts[d.type] || 0) + 1;
    $("#layerChips").innerHTML = Object.entries(TYPE).map(([t, v]) =>
      `<button class="chip" aria-pressed="true" data-layer="${t}">${v.label} <b>${counts[t] || 0}</b></button>`).join("") +
      `<button class="chip" aria-pressed="true" data-layer="incidents">Incidents</button>`;
    $("#layerChips").addEventListener("click", (e) => {
      const b = e.target.closest(".chip"); if (!b) return;
      const on = b.getAttribute("aria-pressed") !== "true";
      b.setAttribute("aria-pressed", String(on));
      const layer = b.dataset.layer === "incidents" ? S.pins : S.layers[b.dataset.layer];
      on ? layer.addTo(map) : map.removeLayer(layer);
    });
  }

  function updateMarkers(list) {
    for (const d of list) {
      const dev = S.devices.get(d.id); if (!dev) continue;
      dev.health = d.health; dev.values = d.values;
      const m = S.markers.get(d.id);
      if (m) m.setStyle({ fillColor: HEALTH[d.health] });
    }
  }

  function drawPins() {
    S.pins.clearLayers();
    const active = S.incidents.filter((i) => i.status !== "resolved" && i.lat != null);
    for (const i of active) {
      const icon = L.divIcon({ className: "", html: `<div class="pin ${i.severity}">!</div>`, iconSize: [30, 30], iconAnchor: [15, 15] });
      L.marker([i.lat, i.lon], { icon, zIndexOffset: 1000 + ({ critical: 400, high: 300, medium: 200, low: 100 }[i.severity] || 0) })
        .bindTooltip(`${esc(i.ref)} · ${esc(i.title)}`, { direction: "top", offset: [0, -14] })
        .on("click", () => openIncident(i.id)).addTo(S.pins);
    }
  }

  // ------------------------------------------------------------------ KPIs
  function renderSummary(s) {
    S.summary = s;
    const k = s.kpi, inc = s.incidents, dv = s.devices;
    const tiles = [
      { lbl: "Devices online", val: `${dv.online}<small>/ ${dv.total}</small>`, sub: `${dv.fault} fault · ${dv.offline} offline`, alert: dv.offline > 0 },
      { lbl: "Open incidents", val: `${inc.open}`, sub: `${inc.critical} critical · ${inc.high} high`, alert: inc.critical > 0 },
      { lbl: "SLA breached", val: `${inc.sla_breached}`, sub: "open incidents past due", alert: inc.sla_breached > 0 },
      { lbl: "SLA met (7 days)", val: k.sla_compliance_pct == null ? "–" : `${k.sla_compliance_pct}<small>%</small>`, sub: `${k.resolved_7d} resolved` },
      { lbl: "Response / fix", val: `${k.mtta_min == null ? "–" : dur(k.mtta_min)}<small>/</small>${k.mttr_min == null ? "–" : dur(k.mttr_min)}`, sub: "mean time to ack / resolve" },
      { lbl: "City AQI (CPCB)", val: k.city_aqi == null ? "–" : `<span class="aqi-chip" style="background:${aqiColor(k.city_aqi)}"></span>${k.city_aqi}`, sub: k.city_aqi_category || "", alert: k.city_aqi >= 301 },
      k.lamps_scheduled_on
        ? { lbl: "Streetlights lit", val: `${k.streetlights_working_pct ?? "–"}<small>%</small>`, sub: `${k.power_kw} kW load now`, alert: k.streetlights_working_pct < 90 }
        : { lbl: "Streetlights", val: `${k.power_kw}<small>kW</small>`, sub: "daytime: should be ~0 kW", alert: k.power_kw > 0.3 },
      { lbl: "Water (IS 10500)", val: `${k.water_compliant}`, sub: `stations compliant · ${k.bins_above_80} bins ≥ 80%`, alert: k.water_compliant.split("/")[0] !== k.water_compliant.split("/")[1] },
    ];
    $("#kpis").innerHTML = tiles.map((t) => `<div class="kpi${t.alert ? " alert" : ""}"><div class="lbl">${t.lbl}</div><div class="val">${t.val}</div><div class="sub">${esc(t.sub)}</div></div>`).join("");
    $("#f-sense").textContent = dv.online;
    $("#f-decide").textContent = inc.open;
    $("#f-act").textContent = s.field_crews_en_route;
    $("#tabCount").textContent = inc.open;
    $("#zonebar").innerHTML = s.zones.map((z) => `<button class="zone" data-lat="${z.lat}" data-lon="${z.lon}"><b>${esc(z.name.split(" (")[0])}</b>
      <small>${z.open_incidents ? `<span class="${z.critical ? "zcrit" : ""}">${z.open_incidents} open</span>` : "all clear"} · AQI ${z.aqi ?? "–"}</small></button>`).join("");
    const running = new Set(s.scenarios.map((x) => x.name + ":" + x.zone));
    const zone = $("#sZone").value;
    $$(".scn").forEach((b) => b.classList.toggle("running", running.has(b.dataset.name + ":" + zone)));
  }
  $("#zonebar").addEventListener("click", (e) => {
    const b = e.target.closest(".zone"); if (!b) return;
    map.flyTo([+b.dataset.lat, +b.dataset.lon], 15, { duration: 0.8 });
  });

  // ------------------------------------------------------------------ incidents
  function slaChip(i) {
    if (i.status === "resolved") return `<span class="sla ${i.sla_breached ? "breach" : "done"}">${i.sla_breached ? "SLA missed" : "within SLA"}</span>`;
    if (i.minutes_left < 0) return `<span class="sla breach">overdue ${dur(-i.minutes_left)}</span>`;
    const warn = i.minutes_left < i.sla_minutes * 0.25;
    return `<span class="sla${warn ? " warn" : ""}">${dur(i.minutes_left)} left</span>`;
  }
  const srcTag = (src) => (src === "rule" || src === "system") ? "" : `<span class="tag ${src}">${src === "ai" ? "AI" : src}</span>`;

  async function loadIncidents() {
    const showResolved = $("#fResolved").checked;
    const cat = $("#fCategory").value;
    const q = new URLSearchParams({ limit: "200" });
    if (!showResolved) q.set("active", "true");
    if (cat) q.set("category", cat);
    const list = await api(`/api/v1/incidents?${q}`);
    // map pins always show all active incidents
    S.incidents = showResolved || cat ? await api("/api/v1/incidents?active=true&limit=500") : list;
    drawPins();
    const ul = $("#incidentList");
    if (!list.length) { ul.innerHTML = `<li class="empty">No ${showResolved ? "" : "open "}incidents. Run a scenario below to see the loop in action.</li>`; return; }
    ul.innerHTML = list.map((i) => {
      const isNew = !S.firstLoad && !S.seen.has(i.id);
      return `<li class="inc ${i.severity}${isNew ? " new" : ""}" data-id="${i.id}" tabindex="0">
        <span class="bar"></span>
        <div><h3>${esc(i.title)}</h3>
          <div class="m"><span class="mono">${esc(i.ref)}</span><span>${esc(i.category)}</span><span>${esc(zoneName(i.zone))}</span>${srcTag(i.source)}${i.occurrences > 1 ? `<span>×${i.occurrences}</span>` : ""}</div></div>
        <div class="r"><span class="status ${i.status}">${i.status}</span>${slaChip(i)}<span>${ago(i.opened_at)}</span></div></li>`;
    }).join("");
    for (const i of list) S.seen.add(i.id);
    S.firstLoad = false;
  }
  const zoneName = (id) => (S.cat.zones.find((z) => z.id === id) || { name: id || "" }).name.split(" (")[0];
  $("#incidentList").addEventListener("click", (e) => { const li = e.target.closest(".inc"); if (li) openIncident(+li.dataset.id); });
  $("#incidentList").addEventListener("keydown", (e) => { const li = e.target.closest(".inc"); if (li && e.key === "Enter") openIncident(+li.dataset.id); });
  $("#fResolved").addEventListener("change", loadIncidents);
  $("#fCategory").addEventListener("change", loadIncidents);

  // ------------------------------------------------------------------ incident drawer
  const drawer = $("#drawer");
  let lastFocus = null;
  function showDrawer() { lastFocus = document.activeElement; drawer.classList.add("open"); drawer.setAttribute("aria-hidden", "false"); setTimeout(() => $(".x", drawer).focus(), 50); }
  function closeDrawer() { drawer.classList.remove("open"); drawer.setAttribute("aria-hidden", "true"); S.openId = null; lastFocus?.focus?.(); }
  drawer.addEventListener("click", (e) => { if (e.target.closest("[data-close]")) closeDrawer(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && drawer.classList.contains("open")) closeDrawer(); });

  async function refreshOpenIncident() {
    try {
      const i = await api(`/api/v1/incidents/${S.openId}`);
      const typing = document.activeElement?.id === "noteIn";
      if (!typing) renderIncident(i);
    } catch { /* ignore */ }
  }

  async function openIncident(id) {
    S.openId = id;
    const i = await api(`/api/v1/incidents/${id}`);
    renderIncident(i);
    if (!drawer.classList.contains("open")) showDrawer();
    if (i.lat != null) map.panTo([i.lat, i.lon]);
  }

  function renderIncident(i) {
    const steps = [["Opened", i.opened_at], ["Acknowledged", i.acknowledged_at], ["Dispatched", i.dispatched_at], ["Resolved", i.resolved_at]];
    const dev = i.device_id ? S.devices.get(i.device_id) : null;
    const crew = i.status === "dispatched" && i.log.some((l) => l.action === "dispatched");
    const checks = JSON.parse(sessionStorage.getItem(`pb-${i.id}`) || "[]");
    $("#drawerBody").innerHTML = `
      <div class="d-ref">${esc(i.ref)} · ${esc(i.category)}</div>
      <h2 class="d-title" id="dTitle">${esc(i.title)}</h2>
      <div class="d-tags"><span class="sev ${i.severity}">${i.severity}</span><span class="status ${i.status}">${i.status}</span>${srcTag(i.source)}${slaChip(i)}${i.occurrences > 1 ? `<span class="tag">seen ${i.occurrences}×</span>` : ""}</div>
      <div class="d-grid">
        <div><small>Owning team</small><b>${esc(i.team)}</b></div>
        <div><small>Location</small><b>${esc(zoneName(i.zone))}</b></div>
        <div><small>SLA (${esc(i.severity)})</small><b>${dur(i.sla_minutes)}</b></div>
      </div>
      ${i.description ? `<div class="d-desc">${esc(i.description)}</div>` : ""}
      ${dev ? `<div class="d-sec">Asset</div><div class="d-desc"><b>${esc(dev.name)}</b> <span class="mono muted">${esc(dev.id)}</span><div id="dSpark" class="spark"></div></div>` : ""}
      <div class="d-sec">Progress</div>
      <div class="timeline">${steps.map(([n, t]) => `<div class="tl${t ? " done" : ""}"><b>${n}</b>${t ? fmtDateTime(t) : "—"}</div>`).join("")}</div>
      ${crew ? `<div class="crew"><i></i>${esc(i.team)} crew en route. The fix will come back from the field automatically.</div>` : ""}
      <div class="d-sec">Standard operating procedure</div>
      <ol class="playbook">${i.playbook.map((p, n) => `<li><input type="checkbox" data-n="${n}" ${checks.includes(n) || i.status === "resolved" ? "checked" : ""} aria-label="Step ${n + 1} done"><span>${esc(p)}</span></li>`).join("")}</ol>
      <div class="d-sec">Audit trail</div>
      <ul class="log">${i.log.map((l) => `<li><time>${fmtDateTime(l.ts)}</time><span><b>${esc(l.actor)}</b> ${esc(l.action.replace("_", " "))}${l.note ? ` <span class="muted">— ${esc(l.note)}</span>` : ""}</span></li>`).join("")}</ul>
      <div class="note"><input type="text" id="noteIn" maxlength="500" placeholder="Add a note to the record" aria-label="Note"><button class="btn sm" data-act="comment">Add note</button></div>
      <div class="actions">
        ${i.status === "open" ? `<button class="btn warn" data-act="acknowledge">Acknowledge</button>` : ""}
        ${["open", "acknowledged"].includes(i.status) ? `<button class="btn primary" data-act="dispatch">Dispatch ${esc(i.team.toLowerCase())} crew</button>` : ""}
        ${i.status !== "resolved" ? `<button class="btn ghost" data-act="resolve">Mark resolved</button>` : `<span class="muted">Closed ${ago(i.resolved_at)}${i.sla_breached ? " · SLA missed" : " · within SLA"}</span>`}
      </div>`;
    $$(".playbook input", drawer).forEach((cb) => cb.addEventListener("change", () => {
      const done = $$(".playbook input:checked", drawer).map((x) => +x.dataset.n);
      sessionStorage.setItem(`pb-${i.id}`, JSON.stringify(done));
    }));
    if (dev) loadSpark(dev, $("#dSpark"));
  }

  $("#drawerBody").addEventListener("click", async (e) => {
    const b = e.target.closest("[data-act]"); if (!b || !S.openId) return;
    const action = b.dataset.act;
    const note = $("#noteIn")?.value.trim() || "";
    if (action === "comment" && !note) { $("#noteIn").focus(); return; }
    b.disabled = true;
    try {
      const i = await api(`/api/v1/incidents/${S.openId}/actions`, { method: "POST", body: JSON.stringify({ action, note }) });
      const full = await api(`/api/v1/incidents/${i.id}`);
      renderIncident(full);
      toast(action === "dispatch" ? `Work order raised. ${i.team} crew dispatched.` : `${i.ref}: ${action === "comment" ? "note added" : i.status}`, "");
      loadIncidents(); if (S.tab === "activity") loadAudit();
    } catch (err) { toast(err.message, "high"); b.disabled = false; }
  });

  // ------------------------------------------------------------------ device popups & sparklines
  function spark(points, { w = 250, h = 54, color = "#34d3c0", limit = null } = {}) {
    if (!points || points.length < 2) return '<div class="muted">No history yet</div>';
    const xs = points.map((p) => p[0]), ys = points.map((p) => p[1]);
    const lo = Math.min(...ys, limit ?? Infinity), hi = Math.max(...ys, limit ?? -Infinity);
    const x0 = xs[0], x1 = xs[xs.length - 1] || x0 + 1, span = hi - lo || 1;
    const X = (x) => ((x - x0) / (x1 - x0 || 1)) * (w - 4) + 2, Y = (y) => h - 4 - ((y - lo) / span) * (h - 10);
    const d = points.map((p, k) => `${k ? "L" : "M"}${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`).join("");
    const area = `${d}L${X(x1).toFixed(1)},${h}L${X(x0).toFixed(1)},${h}Z`;
    const lim = limit != null ? `<line x1="0" x2="${w}" y1="${Y(limit).toFixed(1)}" y2="${Y(limit).toFixed(1)}" stroke="#ff5d5d" stroke-dasharray="3 3" stroke-width="1"/>` : "";
    return `<svg viewBox="0 0 ${w} ${h}" width="100%" height="${h}" role="img" aria-label="trend"><path d="${area}" fill="${color}22"/><path d="${d}" fill="none" stroke="${color}" stroke-width="1.6"/>${lim}</svg>
      <div class="muted" style="display:flex;justify-content:space-between;font-size:11px"><span>${fmtTime(x0)}</span><span>min ${Math.min(...ys).toFixed(1)} · max ${Math.max(...ys).toFixed(1)}</span><span>${fmtTime(x1)}</span></div>`;
  }
  const LIMITS = { turbidity_ntu: 5, chlorine_mgl: 0.2, pm25: 250, fill_pct: 95 };

  async function loadSpark(dev, el) {
    if (!el) return;
    try {
      const d = await api(`/api/v1/devices/${dev.id}?hours=12`);
      const m = MAIN_METRIC[dev.type];
      el.innerHTML = `<div class="muted" style="font-size:11.5px;margin:6px 0 2px">${METRIC[m][0]} · last 12 h</div>` + spark(d.series[m], { limit: LIMITS[m] });
    } catch { el.textContent = ""; }
  }

  async function openDevice(id, marker) {
    const dev = S.devices.get(id);
    marker.bindPopup('<div class="pop muted">Loading…</div>', { maxWidth: 300 }).openPopup();
    try {
      const d = await api(`/api/v1/devices/${id}?hours=12`);
      const m = MAIN_METRIC[d.type];
      const rows = Object.entries(d.values).map(([k, v]) => `<tr><td>${METRIC[k] ? METRIC[k][0] : esc(k)}</td><td>${k === "lamp_on" ? (v ? "yes" : "no") : v} ${METRIC[k] ? METRIC[k][1] : ""}</td></tr>`).join("");
      let fc = "";
      if (d.forecast?.hours_to_full != null) fc = `<div class="fc">Filling at ${d.forecast.rate_pct_per_h}%/h · full in ~${d.forecast.hours_to_full} h</div>`;
      else if (d.forecast?.pm25_next_hour) fc = `<div class="fc">PM2.5 forecast in 1 h: ~${d.forecast.pm25_next_hour.at(-1)} µg/m³</div>`;
      const open = d.incidents.filter((i) => i.status !== "resolved");
      const meta = d.meta.feeder ? `feeder ${d.meta.feeder} · ${d.meta.rated_w} W` : d.meta.capacity_l ? `${d.meta.capacity_l} L bin` : d.meta.junction ? `${d.meta.junction} · ${d.meta.trafficlens_camera_id}` : "";
      marker.setPopupContent(`<div class="pop"><h4>${esc(d.name)}</h4>
        <div class="meta"><span class="mono">${esc(d.id)}</span> · <span style="color:${HEALTH[d.health]}">${d.health}</span>${meta ? ` · ${esc(meta)}` : ""}<br>last report ${d.last_seen ? ago(d.last_seen) : "never"}</div>
        <table>${rows}</table>
        <div class="spark"><div class="muted" style="font-size:11.5px;margin-bottom:2px">${METRIC[m][0]} · last 12 h</div>${spark(d.series[m], { limit: LIMITS[m] })}</div>${fc}
        ${open.length ? `<button class="btn sm danger" data-inc="${open[0].id}">${esc(open[0].ref)}: ${esc(open[0].title)}</button>` : ""}</div>`);
      const btn = marker.getPopup().getElement()?.querySelector("[data-inc]");
      btn?.addEventListener("click", () => openIncident(+btn.dataset.inc));
    } catch (err) { marker.setPopupContent(`<div class="pop">${esc(dev.name)}<br><span class="muted">${esc(err.message)}</span></div>`); }
  }

  // ------------------------------------------------------------------ waste
  async function planRoute() {
    const thr = $("#thr").value, hor = $("#hor").value;
    const p = await api(`/api/v1/waste/plan?threshold=${thr}&horizon_h=${hor}`);
    drawRoute(p);
    return p;
  }
  function drawRoute(p) {
    S.route.clearLayers();
    $("#routeStats").innerHTML = `
      <div class="rs"><small>Bins to collect</small><b>${p.stops.length}<span class="muted" style="font-size:12px"> / ${p.bins_total}</span></b></div>
      <div class="rs"><small>Optimised route</small><b>${p.distance_km} km</b><small>~${p.duration_min} min</small></div>
      <div class="rs good"><small>Saved vs fixed beat</small><b>${p.saved_km > 0 ? p.saved_km : 0} km</b><small>${p.saved_pct > 0 ? p.saved_pct : 0}% · ~${Math.max(0, p.fuel_saved_l || 0)} L diesel</small></div>`;
    $("#routeStops").innerHTML = p.stops.length ? p.stops.map((s) => {
      const c = s.fill_pct >= 95 ? "#ff5d5d" : s.fill_pct >= 80 ? "#f5b93d" : "#3ccf8e";
      return `<li><span>${esc(s.name)}<br><small class="muted">${esc(s.reason)}${s.hours_to_full != null ? ` · full in ~${s.hours_to_full} h` : ""}</small></span>
        <span class="mono"><span class="fillbar"><i style="width:${Math.min(100, s.fill_pct)}%;background:${c}"></i></span>${s.fill_pct}%</span></li>`;
    }).join("") : `<li style="display:block" class="empty">No bins need collection at this threshold.</li>`;
    $("#btnDispatchRoute").disabled = !p.stops.length;
    if (!p.stops.length || S.tab !== "waste") return;
    L.polyline(p.path, { color: "#34d3c0", weight: 3.5, opacity: 0.9, dashArray: "1 0" }).addTo(S.route);
    p.stops.forEach((s, n) => L.marker([s.lat, s.lon], { icon: L.divIcon({ className: "", html: `<div class="stopn">${n + 1}</div>`, iconSize: [20, 20] }) })
      .bindTooltip(`${n + 1}. ${esc(s.name)} · ${s.fill_pct}%`).addTo(S.route));
    map.fitBounds(L.latLngBounds(p.path), { padding: [40, 40] });
  }
  $("#thr").addEventListener("input", (e) => { $("#thrOut").textContent = `${e.target.value}%`; });
  $("#hor").addEventListener("input", (e) => { $("#horOut").textContent = `${e.target.value} h`; });
  $("#thr").addEventListener("change", planRoute);
  $("#hor").addEventListener("change", planRoute);
  $("#btnPlan").addEventListener("click", planRoute);
  $("#btnDispatchRoute").addEventListener("click", async (e) => {
    e.target.disabled = true;
    try {
      const r = await api("/api/v1/waste/dispatch", { method: "POST" });
      toast(r.dispatched ? `${r.work_order}: truck dispatched to ${r.stops.length} bins (${r.distance_km} km). Bins emptied, incidents closed.` : r.message, "");
      setTimeout(planRoute, 600); loadIncidents();
    } catch (err) { toast(err.message, "high"); }
    e.target.disabled = false;
  });

  // ------------------------------------------------------------------ citizen
  $("#complaintForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = new FormData(e.target);
    const body = { category: f.get("category"), text: f.get("text") };
    if (S.complaintLatLng) { body.lat = S.complaintLatLng.lat; body.lon = S.complaintLatLng.lng; }
    const btn = $("button[type=submit]", e.target); btn.disabled = true;
    try {
      const r = await api("/api/v1/complaints", { method: "POST", body: JSON.stringify(body) });
      $("#complaintResult").hidden = false;
      $("#complaintResult").innerHTML = `Complaint registered: <b>${esc(r.ref)}</b><br>Assigned to <b>${esc(r.team)}</b>, due by ${fmtDateTime(r.due_by)}.<br><a href="${esc(r.track_url)}" target="_blank" rel="noopener">Track it as a citizen →</a>`;
      e.target.reset(); loadIncidents();
    } catch (err) { toast(err.message, "high"); }
    btn.disabled = false;
  });

  // ------------------------------------------------------------------ audit
  async function loadAudit() {
    const rows = await api("/api/v1/audit?limit=80");
    $("#auditList").innerHTML = rows.map((r) => `<li><time>${fmtTime(r.ts)}</time><span><span class="mono muted">${esc(r.ref)}</span> <span class="who">${esc(r.actor)}</span> ${esc(r.action.replace("_", " "))}<br><span class="what">${esc(r.title)}${r.note ? ` — ${esc(r.note)}` : ""}</span></span></li>`).join("");
  }

  // ------------------------------------------------------------------ tabs
  $(".tabs").addEventListener("click", (e) => {
    const b = e.target.closest("[data-tab]"); if (!b) return;
    S.tab = b.dataset.tab;
    $$(".tabs [data-tab]").forEach((x) => x.setAttribute("aria-selected", String(x === b)));
    $$(".panel").forEach((p) => { p.hidden = p.id !== `tab-${S.tab}`; });
    S.route.clearLayers();
    if (S.tab === "waste") planRoute();
    if (S.tab === "activity") loadAudit();
    if (S.tab !== "citizen" && S.complaintPin) { map.removeLayer(S.complaintPin); S.complaintPin = null; S.complaintLatLng = null; $("#cLoc").textContent = "click the map to drop a pin"; }
  });

  // ------------------------------------------------------------------ scenarios
  function buildScenarios() {
    $("#sZone").innerHTML = S.cat.zones.map((z) => `<option value="${z.id}">${esc(z.name)}</option>`).join("");
    $("#sZone").value = "Z62";
    $("#scenarios").innerHTML = Object.keys(S.cat.scenarios).map((n) => `<button class="scn" data-name="${n}"><b>${esc(SCN[n]?.[0] || n)}</b><small>${esc(SCN[n]?.[1] || S.cat.scenarios[n])}</small></button>`).join("");
    $("#scenarios").addEventListener("click", async (e) => {
      const b = e.target.closest(".scn"); if (!b) return;
      const zone = $("#sZone").value;
      b.disabled = true;
      try {
        await api("/api/v1/scenarios", { method: "POST", body: JSON.stringify({ name: b.dataset.name, zone }) });
        toast(`${SCN[b.dataset.name][0]} started in ${zoneName(zone)}. Watch the map and the incident list.`, "");
        const z = S.cat.zones.find((x) => x.id === zone);
        map.flyTo([z.lat, z.lon], 14, { duration: 0.8 });
        b.classList.add("running");
        if (b.dataset.name === "wrong_way") loadIncidents();
      } catch (err) { toast(err.message, "high"); }
      b.disabled = false;
    });
  }

  // ------------------------------------------------------------------ toasts
  function toast(msg, sev, onClick) {
    const t = document.createElement("div");
    t.className = `toast ${sev || ""}`;
    t.innerHTML = msg;
    if (onClick) t.addEventListener("click", onClick);
    $("#toasts").appendChild(t);
    setTimeout(() => t.remove(), sev === "critical" ? 9000 : 5500);
    while ($("#toasts").children.length > 4) $("#toasts").firstChild.remove();
  }

  // ------------------------------------------------------------------ live updates
  let ws, pollTimer = null, wsRetry = 4000, lastIncidentRefresh = 0;
  function onUpdate(msg) {
    if (msg.summary) renderSummary(msg.summary);
    if (msg.devices) updateMarkers(msg.devices);
    const changed = msg.incidents || [];
    for (const i of changed) {
      if (i.status === "open" && !S.seen.has(i.id) && ["critical", "high"].includes(i.severity)) {
        toast(`<b>${esc(i.ref)} · ${esc(i.severity)}</b>${esc(i.title)}`, i.severity, () => openIncident(i.id));
      }
    }
    if (changed.length || Date.now() - lastIncidentRefresh > 30000) {
      lastIncidentRefresh = Date.now();
      loadIncidents();
      if (S.tab === "activity") loadAudit();
      if (S.openId && changed.some((i) => i.id === S.openId)) refreshOpenIncident();
    }
  }
  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws`);
    ws.onopen = () => { setConn(true); clearInterval(pollTimer); pollTimer = null; wsRetry = 4000; };
    ws.onmessage = (e) => { try { onUpdate(JSON.parse(e.data)); } catch (err) { console.error(err); } };
    ws.onclose = () => { if (!pollTimer) setConn(false); startPolling(); wsRetry = Math.min(wsRetry * 2, 60000); setTimeout(connect, wsRetry); };
    ws.onerror = () => ws.close();
  }
  setInterval(() => { if (ws?.readyState === 1) ws.send("ping"); }, 25000);
  function startPolling() {
    if (pollTimer) return;
    pollTimer = setInterval(async () => {
      try {
        const [s, d] = await Promise.all([api("/api/v1/summary"), api("/api/v1/devices")]);
        renderSummary(s); updateMarkers(d); loadIncidents();
        if (S.openId && drawer.classList.contains("open")) refreshOpenIncident();
        if (S.tab === "activity") loadAudit();
        setConn(true, "Live (polling)");
      } catch { setConn(false); }
    }, 6000);
  }
  function setConn(live, label) {
    $("#conn").classList.toggle("live", live);
    $("#conn em").textContent = live ? label || "Live" : "Reconnecting";
  }
  setInterval(() => { $("#clock").textContent = new Date().toLocaleTimeString("en-GB", IST); }, 1000);

  // ------------------------------------------------------------------ boot
  (async function boot() {
    try {
      const [cat, devs, sum] = await Promise.all([api("/api/v1/catalogue"), api("/api/v1/devices"), api("/api/v1/summary")]);
      S.cat = cat;
      for (const d of devs) S.devices.set(d.id, d);
      const cats = [...new Set(Object.values(cat.incident_types).map((t) => t.category))].sort();
      $("#fCategory").innerHTML += cats.map((c) => `<option>${esc(c)}</option>`).join("");
      $("#cCategory").innerHTML = Object.entries(cat.complaint_categories).map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join("");
      buildMap(); buildScenarios(); renderSummary(sum);
      await loadIncidents();
      connect();
    } catch (err) {
      toast(`Could not load the console: ${esc(err.message)}. Retrying…`, "high");
      setTimeout(boot, 4000);
    }
  })();
})();
