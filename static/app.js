/* Lead Finder dashboard – plain JS, no build step. */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => (v === null || v === undefined ? "" : String(v)).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (n) => (n === null || n === undefined ? "–" : Number(n).toLocaleString("en-IN"));
const PALETTE = ["#0f8b8d", "#e8793a", "#5b5fc7", "#c2413b", "#2c8c4f", "#b0548f", "#8a6d1d", "#3b82c4", "#6b7280", "#d4a017"];
const COLUMNS = [
  ["name", "Business Name"], ["brand", "Brand"], ["full_address", "Full Address"], ["phone", "Phone"], ["website", "Website"],
  ["food_category", "Food Category"], ["cuisine", "Cuisine"], ["opening_hours", "Opening Hours"], ["city_locality", "City / Locality"],
  ["postcode", "Postcode"], ["lat", "Latitude"], ["lon", "Longitude"], ["osm_id", "OpenStreetMap ID"], ["osm_url", "OpenStreetMap URL"],
  ["zomato_url", "Zomato URL"], ["zomato_status", "Zomato Verification Status"], ["price_range", "Price Range"], ["rating", "Rating"],
  ["__tags", "All Original Source Tags (JSON)"],
];
const SORT_KEYS = { name: "name", city_locality: "city", rating: "rating", postcode: "postcode", food_category: "category", __dist: "distance" };
const KW_SUGGEST = ["Dry Fruits", "Sweet Shops", "Bakeries", "Restaurants", "Hotels", "Supermarkets", "Grocery Stores", "Pharmacies",
  "Clothing Stores", "Furniture Shops", "Electronics Stores", "Cosmetic Shops", "Manufacturers", "Packaging Companies",
  "Food Processing Companies", "Wholesale Distributors"];

const S = {
  config: null, states: [], selected: new Set(),
  search: { state: "", district: "", city: "", locality: "", lat: null, lon: null, radius: 5, label: "" },
  locations: [], // added locations for multi-location search
  scope: "area", // "area" = whole India/state/district/city, "radius" = circle around a point
  leads: { page: 1, pageSize: 50, sort: "name", desc: false, total: 0 },
  pollTimer: null, currentJob: null,
};

async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch (_) { /* ignore */ }
    throw new Error(msg);
  }
  return r.json();
}
function toast(msg, ms = 3500) {
  const t = $("#toast"); t.textContent = msg; t.classList.remove("hidden");
  clearTimeout(toast._t); toast._t = setTimeout(() => t.classList.add("hidden"), ms);
}
function debounce(fn, ms) { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; }
function setOptions(sel, items, first) {
  const cur = sel.value;
  sel.innerHTML = (first ? `<option value="">${esc(first)}</option>` : "") +
    items.map((i) => (typeof i === "object" ? `<option value="${esc(i.value)}">${esc(i.label)}</option>` : `<option>${esc(i)}</option>`)).join("");
  if ([...sel.options].some((o) => o.value === cur)) sel.value = cur;
}
function qs(obj) {
  const p = new URLSearchParams();
  Object.entries(obj).forEach(([k, v]) => { if (v !== "" && v !== null && v !== undefined && v !== false) p.set(k, v === true ? "1" : v); });
  return p.toString();
}

/* ------------------------------------------------------------ maps: base layers + Google Maps links */
// Google Maps URLs are free and need no API key (developers.google.com/maps/documentation/urls).
function gmapsUrl(b) {
  const q = b.address || b.full_address ? `${b.name}, ${b.address || b.full_address}` : `${b.lat},${b.lon}`;
  return `https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(q)}`;
}
function gmapsDirections(b) { return `https://www.google.com/maps/dir/?api=1&destination=${b.lat},${b.lon}`; }
function gmapsStreetView(b) { return `https://www.google.com/maps/@?api=1&map_action=pano&viewpoint=${b.lat},${b.lon}`; }
function googleLinks(b) {
  return `<a href="${esc(gmapsUrl(b))}" target="_blank" rel="noopener noreferrer">Open in Google Maps</a> ·
    <a href="${esc(gmapsDirections(b))}" target="_blank" rel="noopener noreferrer">Directions</a> ·
    <a href="${esc(gmapsStreetView(b))}" target="_blank" rel="noopener noreferrer">Street View</a>`;
}
function addBaseLayers(map) {
  const street = L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",
    { maxZoom: 19, attribution: "© OpenStreetMap contributors" }).addTo(map);
  const layers = { "Street map": street };
  if (S.config.esri_key) {  // optional satellite view (free ArcGIS Location Platform key, browser-scoped)
    layers["Satellite"] = L.tileLayer(
      `https://ibasemaps-api.arcgis.com/arcgis/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}?token=${encodeURIComponent(S.config.esri_key)}`,
      { maxZoom: 19, attribution: "Powered by Esri | Source: Esri, Maxar, Earthstar Geographics, and the GIS User Community" });
  }
  if (Object.keys(layers).length > 1) L.control.layers(layers, null, { position: "topright" }).addTo(map);
}

/* ------------------------------------------------------------ routing */
const TITLES = { dashboard: "Dashboard", new: "New Search", saved: "Saved Searches", leads: "All Business Leads", map: "Map Explorer",
  categories: "Categories", export: "Export Center", history: "Scraping History", settings: "Settings" };
function route() {
  const page = (location.hash || "#dashboard").slice(1).split("?")[0] || "dashboard";
  $$(".page").forEach((p) => p.classList.toggle("hidden", p.id !== `page-${page}`));
  $$(".sidebar nav a").forEach((a) => a.classList.toggle("active", a.dataset.page === page));
  $("#pageTitle").textContent = TITLES[page] || "";
  $("#sidebar").classList.remove("open");
  ({ dashboard: loadDashboard, new: initSearchPage, saved: loadSaved, leads: loadLeads, map: loadExplorer,
     categories: loadCategories, export: loadExport, history: loadHistory, settings: loadSettings })[page]?.();
}

/* ------------------------------------------------------------ dashboard */
function statCards(el, items) {
  el.innerHTML = items.map(([l, v]) => `<div class="stat"><div class="v">${fmt(v)}</div><div class="l">${esc(l)}</div></div>`).join("");
}
function jobTable(jobs, actions = false) {
  if (!jobs.length) return `<div class="empty">No searches yet. <a href="#new">Start your first search →</a></div>`;
  return `<div class="table-wrap" style="max-height:none"><table><thead><tr><th>#</th><th>Search</th><th>Status</th><th>Progress</th>
    <th>Discovered</th><th>Inside radius</th><th>Unique</th><th>Duplicates</th><th>Phone</th><th>Website</th><th>Created</th>${actions ? "<th></th>" : ""}</tr></thead><tbody>
    ${jobs.map((j) => { const s = j.stats || {}; return `<tr data-job="${j.id}">
      <td>${j.id}</td><td class="wrap">${esc(j.name)}<div class="muted small">${esc(j.providers.join(", "))}</div>
      ${(j.warnings || []).length ? `<div class="muted small">⚠ ${j.warnings.length} coverage note(s)</div>` : ""}</td>
      <td><span class="badge ${j.status}">${j.status}</span></td><td>${j.progress_done}/${j.progress_total}</td>
      <td>${fmt(s.total_discovered)}</td><td>${fmt(s.inside_radius)}</td><td>${fmt(s.unique_businesses)}</td><td>${fmt(s.duplicate_records)}</td>
      <td>${fmt(s.with_phone)}</td><td>${fmt(s.with_website)}</td><td class="small">${esc((j.created_at || "").replace("T", " ").slice(0, 16))}</td>
      ${actions ? `<td><div class="row gap">
        <a class="btn small" href="#leads" data-view="${j.id}">View</a>
        <button class="btn small" data-export="${j.id}">⇩ Excel</button>
        ${["running", "queued"].includes(j.status) ? `<button class="btn small danger" data-cancel="${j.id}">Cancel</button>` : ""}
        ${["failed", "partial", "cancelled"].includes(j.status) ? `<button class="btn small" data-resume="${j.id}">Resume</button>` : ""}
      </div></td>` : ""}</tr>`; }).join("")}</tbody></table></div>`;
}
function bindJobActions(root) {
  root.onclick = async (e) => {
    const t = e.target.closest("[data-view],[data-export],[data-cancel],[data-resume],tr[data-job]");
    if (!t) return;
    if (t.dataset.export) { e.stopPropagation(); return downloadExport({ job_id: t.dataset.export }); }
    if (t.dataset.cancel) { e.stopPropagation(); await api(`/api/jobs/${t.dataset.cancel}/cancel`, { method: "POST" }); return loadHistory(); }
    if (t.dataset.resume) { e.stopPropagation(); await api(`/api/jobs/${t.dataset.resume}/resume`, { method: "POST" }); toast("Job resumed"); return loadHistory(); }
    const id = t.dataset.view || t.dataset.job;
    S.leadsJobPreset = id; location.hash = "#leads";
  };
}
async function loadDashboard() {
  const d = await api("/api/dashboard");
  statCards($("#dashStats"), [["Total Leads (search hits)", d.total_leads], ["Total Unique Businesses", d.unique_businesses],
    ["Businesses with Phone Numbers", d.with_phone], ["Businesses with Websites", d.with_website],
    ["Total Cities / Areas Covered", d.cities_covered], ["Total Search Jobs", d.search_jobs]]);
  $("#dashJobs").innerHTML = jobTable(d.recent_jobs);
  bindJobActions($("#dashJobs"));
}

/* ------------------------------------------------------------ new search */
let searchMap, centerMarker, radiusCircle, extraLayers;
async function initSearchPage() {
  if (!searchMap) {
    searchMap = L.map("searchMap").setView([20.6, 78.9], 5);
    addBaseLayers(searchMap);
    extraLayers = L.layerGroup().addTo(searchMap);
    searchMap.on("click", async (e) => {
      setScope("radius");
      setCenter(e.latlng.lat, e.latlng.lng, "Map point");
      try {
        const r = await api(`/api/locations/reverse?lat=${e.latlng.lat}&lon=${e.latlng.lng}`);
        const label = r.locality || r.city || (r.display_name || "").split(",")[0] || "Map point";
        S.search.locality = r.locality || ""; S.search.label = label;
        $("#fLocality").value = label;
        $("#centerLabel").textContent = r.display_name || label;
      } catch (_) { /* reverse lookup is optional */ }
    });
    const states = S.states.length ? S.states : (S.states = await api("/api/locations/states"));
    setOptions($("#fState"), states.map((s) => s.name), "All India");
    buildRadiusChips();
    $("#scopeChips").onclick = (e) => { if (e.target.dataset.scope) setScope(e.target.dataset.scope); };
    setScope("area");
    $("#kwSuggest").innerHTML = KW_SUGGEST.map((k) => `<span class="chip" data-kw="${esc(k)}">${esc(k)}</span>`).join("");
    $("#kwSuggest").onclick = (e) => {
      const k = e.target.dataset.kw; if (!k) return;
      const cur = $("#fKeywords").value.split(",").map((x) => x.trim()).filter(Boolean);
      if (!cur.map((x) => x.toLowerCase()).includes(k.toLowerCase())) cur.push(k);
      $("#fKeywords").value = cur.join(", "); updateRunSummary();
    };
    $("#fKeywords").oninput = updateRunSummary;
    $("#fState").onchange = onState; $("#fDistrict").onchange = onDistrict; $("#fCity").onchange = onCity;
    $("#fRadius").oninput = () => { S.search.radius = parseFloat($("#fRadius").value) || 0; markChip(); drawCircle(); updateRunSummary(); };
    $("#fLocality").oninput = debounce(localitySearch, 450);
    $("#fLocality").onfocus = () => { if (S.localityOptions) showLocalityList(S.localityOptions, $("#fLocality").value); };
    document.addEventListener("click", (e) => { if (!e.target.closest(".ac-wrap")) $("#localityList").innerHTML = ""; });
    $("#addLocBtn").onclick = addLocation; $("#saveLocBtn").onclick = saveLocation; $("#startBtn").onclick = startSearch;
    renderProviders();
    applyPresetLocation();
  }
  setTimeout(() => searchMap.invalidateSize(), 50);
}
function renderProviders() {
  // OpenStreetMap's free servers are often overloaded and add few shops, so it starts unticked
  // whenever Overture is available. It can still be ticked by hand.
  const overtureOn = S.config.providers.some((p) => p.id === "overture" && p.enabled);
  const startTicked = (p) => p.enabled && !(p.id === "osm" && overtureOn);
  $("#providerBoxes").innerHTML = S.config.providers.map((p) => `<label class="check"><input type="checkbox" value="${p.id}"
      ${startTicked(p) ? "checked" : ""} ${p.enabled ? "" : "disabled"}>
    ${esc(p.name)} ${p.enabled ? (p.id === "osm" && overtureOn ? '<span class="muted small">(slow, adds few shops: optional)</span>' : "")
      : `<span class="muted small">(${esc(p.note || "add API key in .env")})</span>`}</label>`).join("");
}
function buildRadiusChips() {
  const opts = S.config.radius_options;
  $("#radiusChips").innerHTML = opts.map((r) => `<span class="chip" data-r="${r}">${r} km</span>`).join("") + `<span class="chip" data-r="custom">Custom</span>`;
  $("#radiusChips").onclick = (e) => {
    const r = e.target.dataset.r; if (!r) return;
    if (r === "custom") { $("#fRadius").focus(); return; }
    $("#fRadius").value = r; S.search.radius = parseFloat(r); markChip(); drawCircle(); updateRunSummary();
  };
  markChip();
}
function markChip() {
  $$("#radiusChips .chip").forEach((c) => c.classList.toggle("on", c.dataset.r === String(S.search.radius) ||
    (c.dataset.r === "custom" && !S.config.radius_options.includes(S.search.radius))));
}
async function onState() {
  const st = $("#fState").value; S.search.state = st; S.search.district = ""; S.search.city = "";
  const s = S.states.find((x) => x.name === st);
  if (s) searchMap.setView([s.lat, s.lon], 7); else searchMap.setView([22.5, 79], 5);
  setOptions($("#fDistrict"), [], st ? "Loading districts…" : "All districts"); $("#fDistrict").disabled = true;
  setOptions($("#fCity"), [], st ? "Loading cities…" : "All cities / towns"); $("#fCity").disabled = true;
  $("#districtHint").textContent = "";
  if (!st) return updateRunSummary();
  api(`/api/locations/cities?${qs({ state: st })}`)
    .then((cs) => { S.cities = cs; setOptions($("#fCity"), cs.map((c) => c.name), "All cities / towns"); })
    .catch((e) => { setOptions($("#fCity"), [], "Select city…"); toast("Cities not loaded: " + e.message + " – type a locality instead.", 6000); })
    .finally(() => { $("#fCity").disabled = false; });
  api(`/api/locations/districts?${qs({ state: st })}`)
    .then((ds) => { S.districts = ds; setOptions($("#fDistrict"), ds.map((d) => d.name), "All districts"); $("#districtHint").textContent = `${ds.length} found`; })
    .catch((e) => { setOptions($("#fDistrict"), [], "All districts"); toast("Districts not loaded: " + e.message + " – type a locality instead.", 6000); })
    .finally(() => { $("#fDistrict").disabled = false; });
  updateRunSummary();
}
async function onDistrict() {
  const d = $("#fDistrict").value; S.search.district = d;
  const dd = (S.districts || []).find((x) => x.name === d);
  if (dd && dd.lat) { searchMap.setView([dd.lat, dd.lon], 10); }
  else if (d) {  // districts come without a centre point: look it up to move the map
    api(`/api/locations/search?${qs({ q: d, state: S.search.state })}`)
      .then((r) => { if (r[0]) searchMap.setView([r[0].lat, r[0].lon], 10); }).catch(() => {});
  }
  setOptions($("#fCity"), [], "Loading…");
  try {
    S.cities = await api(`/api/locations/cities?${qs({ state: S.search.state, district: d })}`);
    setOptions($("#fCity"), S.cities.map((c) => c.name),
      S.cities.length ? `All cities / towns (${S.cities.length})` : "All (none listed for this district)");
  } catch (e) { setOptions($("#fCity"), [], "Select city…"); toast(e.message); }
  if (dd && dd.lat) loadLocalities(dd.lat, dd.lon);
  updateRunSummary();
}
function onCity() {
  const c = (S.cities || []).find((x) => x.name === $("#fCity").value);
  S.search.city = $("#fCity").value;
  if (c && c.lat != null) {
    searchMap.setView([c.lat, c.lon], 11); loadLocalities(c.lat, c.lon);
    if (S.scope === "radius") { S.search.locality = ""; $("#fLocality").value = ""; setCenter(c.lat, c.lon, c.name); }
  }
  updateRunSummary();
}
function areaLabel(l = S.search) {
  return l.city ? `${l.city}${l.district ? ", " + l.district : ""}` : l.district ? `${l.district} district` : l.state || "India";
}
function setScope(scope) {
  S.scope = scope;
  $$("#scopeChips .chip").forEach((c) => c.classList.toggle("on", c.dataset.scope === scope));
  $("#radiusBox").classList.toggle("hidden", scope !== "radius");
  if (radiusCircle) radiusCircle.setStyle({ opacity: scope === "radius" ? 1 : 0, fillOpacity: scope === "radius" ? 0.08 : 0 });
  if (centerMarker) centerMarker.setOpacity(scope === "radius" ? 1 : 0);
  updateRunSummary();
}
async function loadLocalities(lat, lon) {
  try {
    S.localityOptions = (await api(`/api/locations/localities?${qs({ state: S.search.state, district: S.search.district, lat, lon, km: 20 })}`))
      .map((l) => ({ ...l, display_name: `${l.place || "place"} · ${S.search.district || S.search.state}` }));
  } catch (_) { S.localityOptions = null; }
}
function showLocalityList(items, filter = "") {
  const f = filter.toLowerCase();
  const list = items.filter((i) => !f || i.name.toLowerCase().includes(f)).slice(0, 30);
  $("#localityList").innerHTML = list.map((i, n) => `<div class="ac-item" data-i="${n}">${esc(i.name)}<span class="muted">${esc(i.display_name || "")}</span></div>`).join("");
  $("#localityList").onclick = (e) => {
    const it = list[e.target.closest(".ac-item")?.dataset.i]; if (!it || it.lat == null) return;
    $("#localityList").innerHTML = ""; $("#fLocality").value = it.name;
    S.search.locality = it.name; setScope("radius");
    if (it.district && !S.search.district) S.search.district = it.district;
    setCenter(it.lat, it.lon, it.display_name || it.name); searchMap.setView([it.lat, it.lon], 11);
  };
}
async function localitySearch() {
  const q = $("#fLocality").value.trim();
  if (q.length < 2) { $("#localityList").innerHTML = ""; return; }
  const local = (S.localityOptions || []).filter((i) => i.name.toLowerCase().includes(q.toLowerCase()));
  if (local.length) showLocalityList(local, q);
  try {
    const remote = await api(`/api/locations/search?${qs({ q, state: S.search.state })}`);
    showLocalityList([...local, ...remote], "");
  } catch (e) { if (!local.length) $("#localityList").innerHTML = `<div class="ac-item muted">${esc(e.message)}</div>`; }
}
function setCenter(lat, lon, label) {
  S.search.lat = lat; S.search.lon = lon; S.search.label = label || "";
  if (centerMarker) centerMarker.setLatLng([lat, lon]); else centerMarker = L.marker([lat, lon], { draggable: true }).addTo(searchMap);
  centerMarker.off("dragend").on("dragend", (e) => { const p = e.target.getLatLng(); setCenter(p.lat, p.lng, "Map point (dragged)"); });
  $("#centerLabel").textContent = label || "Selected point";
  $("#centerCoords").textContent = `${lat.toFixed(5)}, ${lon.toFixed(5)}`;
  drawCircle(); updateRunSummary();
}
function drawCircle() {
  if (S.search.lat === null) return;
  const r = (S.search.radius || 0) * 1000;
  if (radiusCircle) radiusCircle.setLatLng([S.search.lat, S.search.lon]).setRadius(r);
  else radiusCircle = L.circle([S.search.lat, S.search.lon], { radius: r, color: "#0f8b8d", weight: 2, fillOpacity: 0.08 }).addTo(searchMap);
  if (r) searchMap.fitBounds(radiusCircle.getBounds(), { padding: [20, 20], maxZoom: 14 });
}
function currentLocation() {
  if (S.scope === "area") {
    return { mode: "area", country: "India", state: S.search.state || null, district: S.search.district || null,
      city: S.search.city || null, label: areaLabel() };
  }
  if (S.search.lat === null) return null;
  return { country: "India", state: S.search.state || null, district: S.search.district || null, city: S.search.city || null,
    locality: S.search.locality || $("#fLocality").value.trim() || null, label: S.search.label, lat: S.search.lat, lon: S.search.lon,
    radius_km: S.search.radius };
}
function addLocation() {
  const loc = currentLocation();
  if (!loc) return toast("Choose a centre first (locality search or click the map).");
  if (!(loc.radius_km > 0)) return toast("Set a radius.");
  S.locations.push(loc); renderLocList(); toast(`Added ${loc.locality || loc.city || loc.label}. Pick the next location.`);
}
function renderLocList() {
  extraLayers.clearLayers();
  $("#locList").innerHTML = S.locations.map((l, i) => {
    const c = PALETTE[(i + 1) % PALETTE.length];
    if (l.mode !== "area") L.circle([l.lat, l.lon], { radius: l.radius_km * 1000, color: c, weight: 2, fillOpacity: 0.05, dashArray: "4" }).addTo(extraLayers);
    return `<div class="loc"><span><span class="dot" style="background:${c}"></span>${esc(locText(l))}</span>
      <button class="btn small ghost" data-rm="${i}">✕</button></div>`;
  }).join("");
  $("#locList").onclick = (e) => { const i = e.target.dataset.rm; if (i !== undefined) { S.locations.splice(+i, 1); renderLocList(); } };
  updateRunSummary();
}
function searchLocations() {
  const locs = [...S.locations];
  const cur = currentLocation();
  if (cur && !locs.some((l) => JSON.stringify(l) === JSON.stringify(cur))) locs.push(cur);
  return locs;
}
function locText(l) {
  return l.mode === "area" ? `All of ${l.label}` : `${l.locality || l.city || l.label} (${l.radius_km} km)`;
}
function keywords() { return $("#fKeywords").value.split(/[,;\n]/).map((x) => x.trim()).filter(Boolean); }
function updateRunSummary() {
  const locs = searchLocations(), kws = keywords();
  const ok = locs.length && kws.length &&
    locs.every((l) => l.mode === "area" || (l.radius_km > 0 && l.radius_km <= S.config.max_radius_km));
  $("#startBtn").disabled = !ok;
  $("#runSummary").textContent = ok
    ? `${kws.join(", ")} · ${locs.map(locText).join(" + ")}`
    : S.scope === "radius" ? "Pick a starting point (locality or map click) and enter at least one keyword."
      : "Enter at least one keyword.";
  if (S.scope === "area" && $("#centerLabel")) { $("#centerLabel").textContent = `Search area: all of ${areaLabel()}`; $("#centerCoords").textContent = ""; }
  else if (S.search.lat === null && $("#centerLabel")) $("#centerLabel").textContent = "No centre selected – pick a locality or click the map";
  if ($("#scopeHint")) {
    $("#scopeHint").innerHTML = S.scope === "radius" ? "Searches a circle around the point you choose below."
      : `Searches <b>all of ${esc(areaLabel())}</b>. District and city are optional.` +
        (S.search.state ? "" : "<br>⚠ All India: Overture scans the whole country in one pass (a few minutes). " +
          "OpenStreetMap needs 36 state searches and is slow, so untick it for All India.");
  }
}
async function saveLocation() {
  const loc = currentLocation(); if (!loc) return toast("Choose a centre first.");
  if (loc.mode === "area") return toast("Saved locations are for radius searches. Switch to 'Radius around a point'.");
  const label = prompt("Name for this location:", `${loc.locality || loc.city || loc.label} ${loc.radius_km} km`);
  if (!label) return;
  await api("/api/saved-locations", { method: "POST", body: JSON.stringify({ ...loc, label }) });
  toast("Location saved");
}
function applyPresetLocation() {
  const p = S.presetLocation; if (!p) return; S.presetLocation = null;
  S.search = { ...S.search, state: p.state || "", district: p.district || "", city: p.city || "", locality: p.locality || "", radius: p.radius_km };
  setScope("radius");
  if (p.state) $("#fState").value = p.state;
  $("#fLocality").value = p.locality || p.label; $("#fRadius").value = p.radius_km; markChip();
  setCenter(p.lat, p.lon, p.label);
}
async function startSearch() {
  const providers = $$("#providerBoxes input:checked").map((i) => i.value);
  if (!providers.length) return toast("Select at least one data provider.");
  $("#startBtn").disabled = true;
  try {
    const { id } = await api("/api/jobs", { method: "POST", body: JSON.stringify({ locations: searchLocations(), keywords: keywords(), providers }) });
    S.currentJob = id; $("#progressBox").classList.remove("hidden"); pollJob();
  } catch (e) { toast(e.message, 6000); $("#startBtn").disabled = false; }
}
async function pollJob() {
  clearTimeout(S.pollTimer);
  const j = await api(`/api/jobs/${S.currentJob}`);
  const s = j.stats || {};
  const pct = j.progress_total ? Math.round((100 * j.progress_done) / j.progress_total) : 0;
  $("#progressBar").style.width = `${j.status === "completed" ? 100 : pct}%`;
  $("#progressText").textContent = `Job #${j.id}: ${j.progress_done} of ${j.progress_total} searches done (${j.tasks.filter((t) => t.status === "running").map((t) => `${t.keyword} @ ${t.locality || t.city || t.label} via ${t.provider}`).join(", ") || "–"})`;
  $("#progressStatus").innerHTML = `<span class="badge ${j.status}">${j.status}</span>`;
  statCards($("#jobStats"), [["Total discovered", s.total_discovered], ["Inside radius / area", s.inside_radius], ["Outside radius / area", s.outside_radius],
    ["Unique businesses", s.unique_businesses], ["Duplicate records", s.duplicate_records], ["With phone", s.with_phone], ["With website", s.with_website]]);
  const waiting = j.status === "queued" && j.waiting_for && j.waiting_for.length;
  $("#jobWarnings").innerHTML = (waiting ? `<div class="warn">⏳ Waiting for earlier searches to finish: #${j.waiting_for.join(", #")}.
      <button class="btn small" id="cancelOthers">Cancel those and start this one</button></div>` : "") +
    (j.warnings || []).map((w) => `<div class="warn">⚠ ${esc(w)}</div>`).join("") +
    (j.error ? `<div class="err">${esc(j.error)}</div>` : "");
  const done = !["queued", "running"].includes(j.status);
  $("#jobActions").innerHTML = done
    ? `<a class="btn primary" href="#leads" id="viewRes">View ${fmt(s.unique_businesses)} leads</a><a class="btn" href="#map" id="mapRes">⌖ View on map</a>
       <button class="btn" id="dlRes">⇩ Download Excel</button>${j.status !== "completed" ? '<button class="btn" id="resumeRes">↻ Retry failed</button>' : ""}`
    : `<button class="btn danger" id="cancelRes">Cancel</button>`;
  $("#viewRes") && ($("#viewRes").onclick = () => { S.leadsJobPreset = j.id; });
  $("#mapRes") && ($("#mapRes").onclick = () => { S.mapJobPreset = j.id; });
  $("#dlRes") && ($("#dlRes").onclick = () => downloadExport({ job_id: j.id }));
  $("#cancelRes") && ($("#cancelRes").onclick = () => api(`/api/jobs/${j.id}/cancel`, { method: "POST" }));
  $("#resumeRes") && ($("#resumeRes").onclick = async () => { await api(`/api/jobs/${j.id}/resume`, { method: "POST" }); pollJob(); });
  $("#cancelOthers") && ($("#cancelOthers").onclick = async () => {
    const r = await api(`/api/jobs/cancel-active?except_id=${j.id}`, { method: "POST" });
    toast(`Cancelled ${r.cancelled.length} earlier search(es). Starting within a few seconds…`);
  });
  if (!done) S.pollTimer = setTimeout(pollJob, 1500);
  else { $("#startBtn").disabled = false; updateRunSummary(); }
}

/* ------------------------------------------------------------ saved */
async function loadSaved() {
  const rows = await api("/api/saved-locations");
  $("#savedList").innerHTML = rows.length ? `<table><thead><tr><th>Name</th><th>State</th><th>City</th><th>Locality</th><th>Centre</th><th>Radius</th><th></th></tr></thead><tbody>
    ${rows.map((r) => `<tr><td>${esc(r.label)}</td><td>${esc(r.state)}</td><td>${esc(r.city)}</td><td>${esc(r.locality)}</td>
      <td class="small">${r.lat.toFixed(4)}, ${r.lon.toFixed(4)}</td><td>${r.radius_km} km</td>
      <td><button class="btn small primary" data-use="${r.id}">Use</button> <button class="btn small danger" data-del="${r.id}">Delete</button></td></tr>`).join("")}</tbody></table>`
    : `<div class="empty">No saved locations. Use “☆ Save location” on the New Search page.</div>`;
  $("#savedList").onclick = async (e) => {
    if (e.target.dataset.del) { await api(`/api/saved-locations/${e.target.dataset.del}`, { method: "DELETE" }); loadSaved(); }
    if (e.target.dataset.use) {
      S.presetLocation = rows.find((r) => r.id === +e.target.dataset.use);
      location.hash = "#new"; if (searchMap) applyPresetLocation();
    }
  };
}

/* ------------------------------------------------------------ filters shared */
async function fillFilterSelects(prefix) {
  const f = await api("/api/filters");
  setOptions($(`#${prefix}Job`), f.jobs.map((j) => ({ value: j.id, label: `#${j.id} ${j.name}` })), "All searches");
  if ($(`#${prefix}State`)) setOptions($(`#${prefix}State`), f.states, "All states");
  if ($(`#${prefix}City`)) setOptions($(`#${prefix}City`), f.cities, prefix === "ex" ? "All" : "All cities/areas");
  if ($(`#${prefix}Keyword`)) setOptions($(`#${prefix}Keyword`), f.keywords, prefix === "ex" ? "All" : "All keywords");
}
function leadFilterParams() {
  return { q: $("#lfQ").value.trim(), job_id: $("#lfJob").value, state: $("#lfState").value, city: $("#lfCity").value,
    keyword: $("#lfKeyword").value, has_phone: $("#lfPhone").checked, has_website: $("#lfWeb").checked };
}

/* ------------------------------------------------------------ leads table */
let leadsBound = false;
async function loadLeads() {
  await fillFilterSelects("lf");
  if (S.leadsJobPreset) { $("#lfJob").value = S.leadsJobPreset; S.leadsJobPreset = null; S.leads.page = 1; }
  if (S.leadsKeywordPreset !== undefined) { $("#lfKeyword").value = S.leadsKeywordPreset; S.leadsKeywordPreset = undefined; S.leads.page = 1; }
  if (!leadsBound) {
    leadsBound = true;
    const reload = () => { S.leads.page = 1; fetchLeads(); };
    $("#lfQ").oninput = debounce(reload, 300);
    ["#lfJob", "#lfState", "#lfCity", "#lfKeyword", "#lfPhone", "#lfWeb"].forEach((s) => ($(s).onchange = reload));
    $("#exportFilteredBtn").onclick = () => downloadExport(leadFilterParams());
    $("#exportSelBtn").onclick = () => downloadExport({ ids: [...S.selected].join(",") });
    $("#mapFilteredBtn").onclick = () => { S.mapJobPreset = $("#lfJob").value; location.hash = "#map"; };
  }
  fetchLeads();
}
async function fetchLeads() {
  const L_ = S.leads;
  const data = await api(`/api/leads?${qs({ ...leadFilterParams(), page: L_.page, page_size: L_.pageSize, sort: L_.sort, desc: L_.desc })}`);
  L_.total = data.total;
  $("#leadCount").textContent = `${fmt(data.total)} businesses`;
  const sortedKey = Object.keys(SORT_KEYS).find((k) => SORT_KEYS[k] === L_.sort);
  const head = `<thead><tr><th><input type="checkbox" id="selAll"></th>${COLUMNS.map(([k, l]) =>
    `<th data-sort="${SORT_KEYS[k] || ""}" class="${sortedKey === k ? "sorted" + (L_.desc ? " desc" : "") : ""}">${esc(l)}</th>`).join("")}
    <th data-sort="distance" class="${L_.sort === "distance" ? "sorted" + (L_.desc ? " desc" : "") : ""}">Distance (km)</th><th>Found by</th></tr></thead>`;
  const body = data.items.map((r) => `<tr data-id="${r.id}" class="${S.selected.has(r.id) ? "sel" : ""}"><td><input type="checkbox" data-sel="${r.id}" ${S.selected.has(r.id) ? "checked" : ""}></td>
    ${COLUMNS.map(([k]) => cell(k, r)).join("")}<td>${r.distance_km ?? ""}</td><td class="small">${esc(r.keywords)} <span class="muted">${esc(r.providers)}</span></td></tr>`).join("");
  $("#leadTable").innerHTML = head + `<tbody>${body || `<tr><td colspan="22" class="empty">No businesses match these filters.</td></tr>`}</tbody>`;
  $("#leadTable").onclick = (e) => {
    const th = e.target.closest("th[data-sort]");
    if (th && th.dataset.sort) { if (L_.sort === th.dataset.sort) L_.desc = !L_.desc; else { L_.sort = th.dataset.sort; L_.desc = false; } return fetchLeads(); }
    if (e.target.id === "selAll") { data.items.forEach((r) => (e.target.checked ? S.selected.add(r.id) : S.selected.delete(r.id))); return fetchLeads().then(updateSel); }
    if (e.target.dataset.sel) { const id = +e.target.dataset.sel; e.target.checked ? S.selected.add(id) : S.selected.delete(id); e.target.closest("tr").classList.toggle("sel", e.target.checked); return updateSel(); }
    if (e.target.closest("a")) return;
    const tr = e.target.closest("tr[data-id]"); if (tr) openDetail(+tr.dataset.id);
  };
  const pages = Math.max(1, Math.ceil(data.total / L_.pageSize));
  $("#pager").innerHTML = `<button class="btn small" data-p="${L_.page - 1}" ${L_.page <= 1 ? "disabled" : ""}>‹ Prev</button>
    <span class="small">Page ${L_.page} of ${pages}</span>
    <button class="btn small" data-p="${L_.page + 1}" ${L_.page >= pages ? "disabled" : ""}>Next ›</button>
    <select id="pageSize" style="width:auto;margin:0">${[25, 50, 100, 200].map((n) => `<option ${n === L_.pageSize ? "selected" : ""}>${n}</option>`).join("")}</select>`;
  $("#pager").onclick = (e) => { if (e.target.dataset.p) { L_.page = +e.target.dataset.p; fetchLeads(); } };
  $("#pageSize").onchange = (e) => { L_.pageSize = +e.target.value; L_.page = 1; fetchLeads(); };
  updateSel();
}
function cell(k, r) {
  const v = r[k];
  if (k === "__tags") return `<td class="json" title="Open the row to see all source tags">{ ${esc((r.providers || "").split(",").join(", "))} }</td>`;
  if (v === null || v === undefined || v === "") return "<td></td>";
  if (["website", "osm_url", "zomato_url"].includes(k)) return `<td><a href="${esc(v)}" target="_blank" rel="noopener noreferrer">${esc(v.replace(/^https?:\/\/(www\.)?/, "").slice(0, 40))}</a></td>`;
  if (["full_address", "opening_hours"].includes(k)) return `<td class="wrap">${esc(v)}</td>`;
  if (k === "rating") return `<td>${esc(v)}${r.rating_count ? ` <span class="muted small">(${fmt(r.rating_count)})</span>` : ""}</td>`;
  if (k === "lat" || k === "lon") return `<td class="small">${Number(v).toFixed(6)}</td>`;
  return `<td>${esc(v)}</td>`;
}
function updateSel() {
  $("#selCount").textContent = S.selected.size ? `${S.selected.size} selected` : "";
  $("#exportSelBtn").disabled = !S.selected.size;
  $("#exSelCount") && ($("#exSelCount").textContent = S.selected.size);
}

/* ------------------------------------------------------------ detail drawer */
async function openDetail(id) {
  const b = await api(`/api/leads/${id}`);
  const src = (f) => (b.field_sources[f] ? `<span class="src-tag">${esc(b.field_sources[f])}</span>` : "");
  const rows = COLUMNS.filter(([k]) => k !== "__tags").map(([k, l]) => {
    let v = b[k];
    if (v && ["website", "osm_url", "zomato_url"].includes(k)) v = `<a href="${esc(v)}" target="_blank" rel="noopener noreferrer">${esc(v)}</a>`;
    else v = v === null || v === undefined || v === "" ? '<span class="muted">— not published by source</span>' : esc(v);
    return `<div class="k">${esc(l)}</div><div class="v">${v}${src(k)}</div>`;
  }).join("");
  $("#drawerBody").innerHTML = `<h2 style="font-size:19px">${esc(b.name)}</h2>
    <div class="muted small">Business #${b.id} · ${b.distance_km !== null ? `${b.distance_km} km from search centre · ` : ""}first seen ${esc(b.first_seen_at)}</div>
    <div class="small" style="margin-top:8px">📍 ${googleLinks(b)}</div>
    <div id="detailMap" style="height:200px;margin:14px 0;border-radius:8px"></div>
    <div class="kv">${rows}</div>
    <h2 class="mt">Original sources (${b.sources.length})</h2>
    ${b.sources.map((s) => `<div class="card" style="padding:12px;box-shadow:none">
      <div class="row between"><b>${esc(s.provider)} · ${esc(s.provider_id)}</b><span class="muted small">match: ${esc(s.match_method)}</span></div>
      <div class="small">${s.source_url ? `<a href="${esc(s.source_url)}" target="_blank" rel="noopener noreferrer">${esc(s.source_url)}</a>` : ""}</div>
      <div class="muted small">${esc(s.attribution)} · extracted ${esc(s.extracted_at)}</div>
      <pre class="code">${esc(JSON.stringify(s.provider === "osm" ? s.raw.tags : s.raw, null, 2))}</pre></div>`).join("")}`;
  $("#drawer").classList.remove("hidden");
  const m = L.map("detailMap", { zoomControl: false }).setView([b.lat, b.lon], 16);
  addBaseLayers(m);
  L.marker([b.lat, b.lon]).addTo(m);
}

/* ------------------------------------------------------------ map explorer */
let exploreMap, cluster, markerById = {};
async function loadExplorer() {
  if (!exploreMap) {
    exploreMap = L.map("exploreMap").setView([20.6, 78.9], 5);
    addBaseLayers(exploreMap);
    cluster = L.markerClusterGroup({ chunkedLoading: true, maxClusterRadius: 45 }).addTo(exploreMap);
    exploreMap.on("moveend", renderSideList);
    $("#mfJob").onchange = drawExplorer; $("#mfQ").oninput = debounce(drawExplorer, 300);
  }
  await fillFilterSelects("mf");
  if (S.mapJobPreset !== undefined) { $("#mfJob").value = S.mapJobPreset || ""; S.mapJobPreset = undefined; }
  setTimeout(() => exploreMap.invalidateSize(), 50);
  drawExplorer();
}
async function drawExplorer() {
  const jobId = $("#mfJob").value;
  const [pts, job] = await Promise.all([
    api(`/api/leads/map?${qs({ job_id: jobId, q: $("#mfQ").value.trim() })}`),
    jobId ? api(`/api/jobs/${jobId}`) : Promise.resolve(null),
  ]);
  S.mapPoints = pts;
  const kws = [...new Set(pts.map((p) => (p.keywords || "Other").split(",")[0]))];
  S.kwColor = Object.fromEntries(kws.map((k, i) => [k, PALETTE[i % PALETTE.length]]));
  S.hiddenKw = S.hiddenKw || new Set();
  $("#legend").innerHTML = kws.map((k) => `<label><input type="checkbox" data-kw="${esc(k)}" ${S.hiddenKw.has(k) ? "" : "checked"}>
    <span class="swatch" style="background:${S.kwColor[k]}"></span>${esc(k)} <span class="muted">${pts.filter((p) => (p.keywords || "Other").split(",")[0] === k).length}</span></label>`).join("");
  $("#legend").onchange = (e) => { const k = e.target.dataset.kw; e.target.checked ? S.hiddenKw.delete(k) : S.hiddenKw.add(k); paintMarkers(); };
  if (S.boundaryLayer) S.boundaryLayer.remove();
  S.boundaryLayer = L.layerGroup().addTo(exploreMap);
  (job?.locations || []).forEach((l) => L.circle([l.lat, l.lon], { radius: l.radius_km * 1000, color: "#0f8b8d", weight: 2, fillOpacity: 0.04, interactive: false }).addTo(S.boundaryLayer));
  paintMarkers(true);
}
function paintMarkers(fit) {
  cluster.clearLayers(); markerById = {};
  const visible = S.mapPoints.filter((p) => !S.hiddenKw.has((p.keywords || "Other").split(",")[0]));
  const markers = visible.map((p) => {
    const color = S.kwColor[(p.keywords || "Other").split(",")[0]];
    const m = L.circleMarker([p.lat, p.lon], { radius: 7, color: "#fff", weight: 1.5, fillColor: color, fillOpacity: 0.95 });
    m.bindPopup(`<b>${esc(p.name)}</b><br>${esc(p.address || "")}${p.phone ? `<br>📞 ${esc(p.phone)}` : ""}
      ${p.website ? `<br><a href="${esc(p.website)}" target="_blank" rel="noopener noreferrer">${esc(p.website)}</a>` : ""}
      ${p.rating ? `<br>★ ${esc(p.rating)}` : ""}<br><span style="color:#7a849a">${esc(p.category || "")} · ${esc(p.keywords || "")}</span>
      <br>${googleLinks(p)}<br><a href="#" data-detail="${p.id}">Details →</a>`);
    m.on("popupopen", (e) => {
      e.popup.getElement().querySelector("[data-detail]").onclick = (ev) => { ev.preventDefault(); openDetail(p.id); };
      $$(".side-item").forEach((x) => x.classList.toggle("active", +x.dataset.id === p.id));
      $(`.side-item[data-id="${p.id}"]`)?.scrollIntoView({ block: "nearest" });
    });
    markerById[p.id] = m; return m;
  });
  cluster.addLayers(markers);
  if (fit) {
    const b = S.boundaryLayer.getLayers().length ? L.featureGroup(S.boundaryLayer.getLayers()).getBounds() : (markers.length ? cluster.getBounds() : null);
    if (b && b.isValid()) exploreMap.fitBounds(b, { padding: [20, 20], maxZoom: 15 });
  }
  renderSideList();
}
function renderSideList() {
  if (!S.mapPoints) return;
  const bounds = exploreMap.getBounds();
  const inView = Object.entries(markerById).filter(([, m]) => bounds.contains(m.getLatLng())).map(([id]) => +id);
  const pts = S.mapPoints.filter((p) => inView.includes(p.id));
  $("#inView").textContent = `${fmt(pts.length)} of ${fmt(Object.keys(markerById).length)} businesses in view`;
  $("#sideList").innerHTML = pts.slice(0, 300).map((p) => `<div class="side-item" data-id="${p.id}"><b>${esc(p.name)}</b>
    <span class="muted small">${esc(p.phone || "no phone")} · ${esc(p.category || "")}</span></div>`).join("") +
    (pts.length > 300 ? `<div class="muted small empty">Zoom in to list more…</div>` : "");
  $("#sideList").onclick = (e) => {
    const it = e.target.closest(".side-item"); if (!it) return;
    const m = markerById[it.dataset.id]; cluster.zoomToShowLayer(m, () => m.openPopup());
  };
}

/* ------------------------------------------------------------ categories */
async function loadCategories() {
  const c = await api("/api/categories");
  const max = Math.max(1, ...c.keywords.map((k) => k.n));
  $("#kwCats").innerHTML = c.keywords.length ? c.keywords.map((k) => `<div class="cat-row"><div style="flex:1"><a data-kw="${esc(k.keyword)}">${esc(k.keyword)}</a>
    <div class="bar" style="width:${(100 * k.n) / max}%"></div></div><b>${fmt(k.n)}</b></div>`).join("") : `<div class="empty">No searches yet.</div>`;
  $("#srcCats").innerHTML = c.source_categories.map((k) => `<div class="cat-row"><span>${esc(k.food_category)}</span><b>${fmt(k.n)}</b></div>`).join("") || `<div class="empty">–</div>`;
  $("#kwCats").onclick = (e) => { if (e.target.dataset.kw) { S.leadsKeywordPreset = e.target.dataset.kw; location.hash = "#leads"; } };
}

/* ------------------------------------------------------------ export */
async function downloadExport(params) {
  toast("Preparing Excel file…", 60000);
  try {
    const r = await fetch(`/api/export?${qs(params)}`);
    if (!r.ok) throw new Error((await r.json()).detail || r.statusText);
    const blob = await r.blob();
    const name = (r.headers.get("content-disposition") || "").match(/filename="?([^"]+)"?/)?.[1] || "business-leads.xlsx";
    const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = name; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
    toast(`Downloaded ${r.headers.get("x-row-count")} businesses → ${name}`);
    return r.headers.get("x-row-count");
  } catch (e) { toast("Export failed: " + e.message, 6000); }
}
let exportBound = false;
async function loadExport() {
  await fillFilterSelects("ex"); updateSel();
  if (!exportBound) {
    exportBound = true;
    $("#exBtn").onclick = async () => {
      const p = { job_id: $("#exJob").value, state: $("#exState").value, city: $("#exCity").value, keyword: $("#exKeyword").value,
        max_distance_km: $("#exRadius").value, has_phone: $("#exPhone").checked, has_website: $("#exWeb").checked,
        unique: $("#exUnique").checked ? "true" : "false" };
      if ($("#exSelected").checked) { if (!S.selected.size) return toast("Select businesses in All Business Leads first."); p.ids = [...S.selected].join(","); }
      const n = await downloadExport(p); if (n !== undefined) { $("#exMsg").textContent = `${n} rows exported`; loadExportHistory(); }
    };
  }
  loadExportHistory();
}
async function loadExportHistory() {
  const h = await api("/api/exports");
  $("#exHistory").innerHTML = h.length ? `<table><thead><tr><th>When (UTC)</th><th>Rows</th><th>Filters</th><th></th></tr></thead><tbody>
    ${h.map((x) => `<tr><td class="small">${esc(x.created_at.replace("T", " ").slice(0, 16))}</td><td>${fmt(x.row_count)}</td>
      <td class="small wrap">${esc(x.filters)}</td><td><a class="btn small" href="/api/exports/${x.id}/download">⇩</a></td></tr>`).join("")}</tbody></table>`
    : `<div class="empty">No exports yet.</div>`;
}

/* ------------------------------------------------------------ history & settings */
async function loadHistory() {
  const jobs = await api("/api/jobs");
  const active = jobs.filter((j) => ["queued", "running"].includes(j.status)).length;
  $("#historyList").innerHTML = (active ? `<div class="row between" style="margin-bottom:10px"><span class="muted">${active} search(es) queued or running</span>
    <button class="btn small danger" id="cancelAll">Cancel all running searches</button></div>` : "") + jobTable(jobs, true);
  $("#cancelAll") && ($("#cancelAll").onclick = async () => {
    const r = await api("/api/jobs/cancel-active", { method: "POST" });
    toast(`Cancelled ${r.cancelled.length} search(es). Results already found are kept.`); loadHistory();
  });
  bindJobActions($("#historyList"));
  if (jobs.some((j) => ["queued", "running"].includes(j.status)) && location.hash === "#history") setTimeout(loadHistory, 2500);
}
async function loadOvertureLocal() {
  const box = $("#overtureLocal"); if (!box) return;
  let st;
  try { st = await api("/api/overture/local"); } catch (e) { box.innerHTML = `<div class="err">${esc(e.message)}</div>`; return; }
  box.innerHTML = `<h2 class="mt">Overture India data (offline copy)</h2>
    <p class="muted small">Download all Indian places from Overture once. After that every Overture search,
      even All India, runs on this PC in seconds instead of reading the cloud each time.
      The download takes roughly 10–30 minutes and a few GB of internet data; the file is about 1–2 GB.</p>
    ${st.exists ? `<div class="cat-row"><span>Saved copy</span><b>${fmt(st.rows)} places · ${fmt(st.size_mb)} MB</b></div>
      <div class="cat-row"><span>Overture release / downloaded</span><span>${esc(st.release || "")} · ${esc((st.built_at || "").replace("T", " ").slice(0, 16))}</span></div>`
      : `<div class="warn">Not downloaded yet: Overture searches read the cloud and big areas are slow.</div>`}
    ${st.building ? `<div class="progress"><div style="width:${st.progress}%"></div></div><div class="small">${esc(st.message)}</div>`
      : `<button class="btn ${st.exists ? "" : "primary"}" id="ovBuild">⇩ ${st.exists ? "Update India data" : "Download India data"}</button>`}
    ${st.error ? `<div class="err">Last download failed: ${esc(st.error)}</div>` : ""}`;
  $("#ovBuild") && ($("#ovBuild").onclick = async () => {
    try { await api("/api/overture/local/build", { method: "POST" }); toast("Download started. You can keep using the app."); }
    catch (e) { toast(e.message, 6000); }
    loadOvertureLocal();
  });
  clearTimeout(S.ovTimer);
  if (st.building && location.hash === "#settings") S.ovTimer = setTimeout(loadOvertureLocal, 3000);
}
function loadSettings() {
  const c = S.config;
  $("#settingsProviders").innerHTML = c.providers.map((p) => `<div class="cat-row"><span>${esc(p.name)}</span>
    <span class="badge ${p.enabled ? "completed" : "cancelled"}" title="${esc(p.note || "")}">${p.enabled ? "Enabled" : "Not configured"}</span></div>
    ${!p.enabled && p.note ? `<div class="muted small">${esc(p.note)}</div>` : ""}`).join("") +
    `<div class="cat-row"><span>OSM contact e-mail (usage policy)</span><span class="badge ${c.osm_contact_set ? "completed" : "partial"}">${c.osm_contact_set ? "Set" : "Not set"}</span></div>
     <div class="cat-row"><span>Google request budget per job</span><b>${fmt(c.google_max_requests_per_job)}</b></div>
     <div id="overtureLocal"></div>
     <p class="muted small">OpenStreetMap and Overture Maps are free and need no key. Overture usually has far more Indian shops with phone numbers. Google Places is optional: it usually finds more Indian shops and adds ratings, but it is a paid API.</p>`;
  loadOvertureLocal();
}

/* ------------------------------------------------------------ boot */
(async function boot() {
  $("#menuBtn").onclick = () => $("#sidebar").classList.toggle("open");
  $("#drawerClose").onclick = () => $("#drawer").classList.add("hidden");
  $("#drawer").onclick = (e) => { if (e.target.id === "drawer") $("#drawer").classList.add("hidden"); };
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("#drawer").classList.add("hidden"); });
  try { S.config = await api("/api/config"); } catch (e) { document.body.innerHTML = `<div class="empty">Server not reachable: ${esc(e.message)}</div>`; return; }
  window.addEventListener("hashchange", route);
  route();
})();
