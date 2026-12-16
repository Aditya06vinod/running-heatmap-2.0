import { haversineMeters, parseCsv, parseFit, parseGpx, readZip } from "./core.mjs";

const fileInput = document.querySelector("#file");
const filename = document.querySelector("#filename");
const dropzone = document.querySelector("#dropzone");
const generateButton = document.querySelector("#generate");
const status = document.querySelector("#status");
const loading = document.querySelector("#loading");
const uploadPanel = document.querySelector(".upload-panel");
const resultSection = document.querySelector("#results");
const layerSelect = document.querySelector("#layer");
let map;
let currentCells = [];
let currentStats;
let selectedFile = null;

fileInput.addEventListener("change", () => selectFile(fileInput.files[0]));
dropzone.addEventListener("dragover", (event) => {
  event.preventDefault();
  dropzone.classList.add("dragover");
});
dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
dropzone.addEventListener("drop", (event) => {
  event.preventDefault();
  dropzone.classList.remove("dragover");
  selectFile(event.dataTransfer.files[0]);
});
generateButton.addEventListener("click", generate);
layerSelect.addEventListener("change", renderLayer);

function selectFile(file) {
  selectedFile = file?.name.toLowerCase().endsWith(".zip") ? file : null;
  dropzone.classList.toggle("has-file", Boolean(selectedFile));
  dropzone.classList.toggle("invalid-file", Boolean(file && !selectedFile));
  filename.textContent = file
    ? (selectedFile ? file.name : "Please choose a .zip file")
    : "Drop your export here or browse files";
  generateButton.disabled = !selectedFile;
  setStatus(selectedFile ? "" : file ? "Only Strava ZIP exports are supported." : "", Boolean(file && !selectedFile));
}

function setStatus(message, isError = false, isLoading = false) {
  status.textContent = message;
  status.classList.toggle("error", isError);
  loading.hidden = !isLoading;
  uploadPanel.setAttribute("aria-busy", String(isLoading));
}

function findFile(files, name) {
  const key = name.replaceAll("\\", "/").replace(/^\/+/, "").toLowerCase();
  if (files.has(key)) return files.get(key);
  const suffixMatches = Array.from(files, ([path, data]) => [path, data])
    .filter(([path]) => path.endsWith(`/${key}`) || path.endsWith(`/${key.split("/").pop()}`));
  return suffixMatches.length === 1 ? suffixMatches[0][1] : null;
}

async function activityPoints(filename, data) {
  if (filename.endsWith(".gpx")) return parseGpx(new TextDecoder().decode(data));
  if (filename.endsWith(".fit.gz")) {
    if (typeof DecompressionStream === "undefined") {
      throw new Error("This browser cannot decompress FIT tracks. Use a current version of Chrome, Edge, or Firefox.");
    }
    const stream = new Blob([data]).stream().pipeThrough(new DecompressionStream("gzip"));
    return parseFit(await new Response(stream).arrayBuffer());
  }
  if (filename.endsWith(".fit")) return parseFit(data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength));
  return [];
}

function activityDate(value) {
  const timestamp = Date.parse(value);
  return Number.isFinite(timestamp) ? new Date(timestamp).toISOString().slice(0, 10) : "";
}

async function generate() {
  if (!selectedFile) return;
  generateButton.disabled = true;
  resultSection.hidden = true;
  setStatus("Reading your export locally…", false, true);
  try {
    const files = await readZip(await selectedFile.arrayBuffer());
    const csvEntry = Array.from(files.entries()).find(([path]) => path.endsWith("/activities.csv") || path === "activities.csv");
    if (!csvEntry) throw new Error("activities.csv was not found inside this ZIP. Use the original Strava export ZIP.");
    const activities = parseCsv(new TextDecoder().decode(csvEntry[1]));
    const types = new Set(Array.from(document.querySelectorAll('input[name="type"]:checked'), (input) => input.value));
    const from = document.querySelector("#date-from").value;
    const to = document.querySelector("#date-to").value;
    const tracks = [];
    if (selectedFile.size > 500 * 1024 * 1024) {
      setStatus("The selected ZIP exceeds the 500 MB browser limit.", true);
      generateButton.disabled = false;
      return;
    }
    const eligible = activities.filter((activity) => {
      const type = activity["Activity Type"] ?? activity["Activity Type (Sport)"];
      const date = activityDate(activity["Activity Date"] ?? "");
      return types.has(type) && date && (!from || date >= from) && (!to || date <= to) && activity.Filename;
    });
    for (let i = 0; i < eligible.length; i += 1) {
      if (i % 5 === 0) setStatus(`Reading activity ${i + 1} of ${eligible.length}…`, false, true);
      const activity = eligible[i];
      const data = findFile(files, activity.Filename);
      if (!data) continue;
      const points = await activityPoints(activity.Filename.toLowerCase(), data);
      if (points.length < 2) continue;
      const bounds = points.reduce((acc, point) => ({
        minLat: Math.min(acc.minLat, point.lat), maxLat: Math.max(acc.maxLat, point.lat),
        minLon: Math.min(acc.minLon, point.lon), maxLon: Math.max(acc.maxLon, point.lon),
      }), { minLat: 90, maxLat: -90, minLon: 180, maxLon: -180 });
      if (Math.max((bounds.maxLat - bounds.minLat) * 111000,
        (bounds.maxLon - bounds.minLon) * 111000 * Math.cos(points[0].lat * Math.PI / 180)) < 200) continue;
      tracks.push({ date: activityDate(activity["Activity Date"]), points });
    }
    if (!tracks.length) throw new Error("No outdoor GPS tracks matched the selected activities and dates.");
    const starts = new Map();
    for (const track of tracks) {
      const start = track.points[0];
      const key = `${Math.round(start.lat * 100)},${Math.round(start.lon * 100)}`;
      const entry = starts.get(key) ?? { count: 0, lat: 0, lon: 0 };
      entry.count += 1;
      entry.lat += start.lat;
      entry.lon += start.lon;
      starts.set(key, entry);
    }
    const home = Array.from(starts.values()).sort((a, b) => b.count - a.count)[0];
    const homeLat = home.lat / home.count;
    const homeLon = home.lon / home.count;
    const radiusKm = Math.max(1, Number(document.querySelector("#radius").value) || 15);
    const filtered = tracks.filter((track) =>
      haversineMeters({ lat: homeLat, lon: homeLon }, track.points[0]) <= radiusKm * 1000);
    const keptTracks = filtered.length ? filtered : tracks;
    currentCells = aggregate(keptTracks, homeLat, homeLon, radiusKm);
    currentStats = {
      tracks: keptTracks.length,
      points: keptTracks.reduce((total, track) => total + track.points.length, 0),
    };
    document.querySelector("#stats").textContent =
      `${currentStats.tracks.toLocaleString()} tracks · ${currentStats.points.toLocaleString()} GPS points`;
    resultSection.hidden = false;
    if (!map) {
      map = L.map("map", { preferCanvas: true }).setView([homeLat, homeLon], 12);
      L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
        maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
      }).addTo(map);
    }
    map.invalidateSize();
    map.fitBounds(L.latLngBounds(currentCells.map((cell) => [cell.lat, cell.lon])), { padding: [24, 24] });
    renderLayer();
    setStatus("");
  } catch (error) {
    setStatus(error instanceof Error ? error.message : "Could not read this Strava export.", true);
  } finally {
    generateButton.disabled = !selectedFile;
  }
}

function aggregate(tracks, homeLat, homeLon, radiusKm) {
  let cellSize = 0.00012;
  let cells;
  for (let pass = 0; pass < 8; pass += 1) {
    cells = new Map();
    for (const track of tracks) {
      for (let i = 0; i < track.points.length; i += 1) {
        const point = track.points[i];
        if (haversineMeters({ lat: homeLat, lon: homeLon }, point) > radiusKm * 1000) continue;
        const key = `${Math.round(point.lat / cellSize)},${Math.round(point.lon / cellSize)}`;
        const cell = cells.get(key) ?? { lat: 0, lon: 0, count: 0, speed: 0, speedN: 0, hr: 0, hrN: 0, grade: 0, gradeN: 0, change: 0, changeN: 0 };
        cell.lat += point.lat;
        cell.lon += point.lon;
        cell.count += 1;
        if (Number.isFinite(point.speed) && point.speed > 0) { cell.speed += point.speed; cell.speedN += 1; }
        if (Number.isFinite(point.hr) && point.hr > 0) { cell.hr += point.hr; cell.hrN += 1; }
        if (i > 0) {
          const previous = track.points[i - 1];
          const distance = haversineMeters(previous, point);
          if (distance >= 0.5 && Number.isFinite(previous.alt) && Number.isFinite(point.alt)) {
            const change = (point.alt - previous.alt) / distance;
            cell.grade += Math.abs(change);
            cell.gradeN += 1;
            cell.change += change;
            cell.changeN += 1;
          }
        }
        cells.set(key, cell);
      }
    }
    if (cells.size <= 18000) break;
    cellSize *= Math.sqrt(cells.size / 18000) * 1.05;
  }
  return Array.from(cells.values(), (cell) => ({
    lat: cell.lat / cell.count, lon: cell.lon / cell.count, count: cell.count,
    speed: cell.speedN ? cell.speed / cell.speedN : null,
    hr: cell.hrN ? cell.hr / cell.hrN : null,
    grade: cell.gradeN ? cell.grade / cell.gradeN : null,
    change: cell.changeN ? cell.change / cell.changeN : null,
  }));
}

const interpolate = (a, b, t) => Math.round(a + (b - a) * t);
function color(layer, cell, maxCount, minValue, maxValue) {
  const stops = {
    frequency: [[115, 35, 10], [252, 91, 43], [255, 215, 83]],
    pace: [[25, 45, 130], [48, 132, 235], [205, 235, 255]],
    heart: [[100, 25, 35], [225, 57, 67], [255, 220, 220]],
    gradient: [[130, 130, 130], [255, 255, 255], [255, 255, 255]],
    change: cell.change >= 0 ? [[68, 34, 86], [147, 80, 175], [218, 172, 238]] : [[20, 85, 40], [45, 165, 84], [174, 245, 180]],
  };
  let value;
  if (layer === "frequency" || layer === "frequency-log") {
    value = layer === "frequency-log"
      ? Math.log1p(cell.count) / Math.log1p(maxCount)
      : cell.count / maxCount;
    layer = "frequency";
  } else {
    const key = { pace: "speed", "heart-rate": "hr", gradient: "grade", "gradient-change": "change" }[layer];
    value = cell[key];
    if (!Number.isFinite(value)) return null;
    if (layer === "gradient") value = Math.abs(value);
    if (layer === "gradient-change") value = Math.abs(value);
    value = maxValue > minValue ? Math.max(0, Math.min(1, (value - minValue) / (maxValue - minValue))) : 0.5;
    layer = layer === "heart-rate" ? "heart" : layer === "gradient-change" ? "change" : layer;
  }
  const palette = stops[layer];
  const segment = value <= 0.5 ? 0 : 1;
  const t = (value - segment * 0.5) * 2;
  const from = palette[segment];
  const to = palette[segment + 1];
  return `rgb(${interpolate(from[0], to[0], t)} ${interpolate(from[1], to[1], t)} ${interpolate(from[2], to[2], t)})`;
}

function renderLayer() {
  if (!map || !currentCells.length) return;
  if (map._heatCells) map.removeLayer(map._heatCells);
  const layer = layerSelect.value;
  const property = layer === "frequency" || layer === "frequency-log" ? "count"
    : layer === "pace" ? "speed" : layer === "heart-rate" ? "hr"
      : layer === "gradient" ? "grade" : "change";
  const available = currentCells
    .map((cell) => layer === "gradient-change" ? Math.abs(cell[property]) : cell[property])
    .filter(Number.isFinite);
  const sorted = [...available].sort((a, b) => a - b);
  const percentile = (fraction) => sorted.length ? sorted[Math.min(sorted.length - 1, Math.floor(fraction * (sorted.length - 1)))] : 0;
  const min = property === "count" ? 0 : percentile(0.05);
  const max = property === "count" ? Math.max(1, ...currentCells.map((cell) => cell.count)) : percentile(0.95);
  const renderer = L.canvas({ padding: 0.5 });
  const group = L.layerGroup();
  for (const cell of currentCells) {
    const fill = color(layer, cell, max, min, max);
    if (!fill) continue;
    group.addLayer(L.circleMarker([cell.lat, cell.lon], {
      renderer, radius: 4, stroke: false, fillColor: fill,
      fillOpacity: layer.startsWith("frequency") ? 0.42 + Math.min(cell.count / max, 1) * 0.48 : 0.78,
    }));
  }
  group.addTo(map);
  map._heatCells = group;
  const labels = {
    frequency: "Less frequent <span class=\"swatch orange\"></span> More frequent",
    "frequency-log": "Less frequent <span class=\"swatch orange\"></span> More frequent · log",
    pace: "Slower <span class=\"swatch blue\"></span> Faster",
    "heart-rate": "Lower HR <span class=\"swatch red\"></span> Higher HR",
    gradient: "Gentler <span class=\"swatch white\"></span> Steeper",
    "gradient-change": "Descending <span class=\"swatch green\"></span> Ascending",
  };
  document.querySelector("#legend").innerHTML = labels[layer];
}
