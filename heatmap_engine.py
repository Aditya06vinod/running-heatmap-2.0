"""Core Strava export parser and interactive heatmap generator."""

import base64
import gzip
import math
import warnings
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from io import BytesIO
from pathlib import Path

import fitparse
import folium
import matplotlib.colors as mcolors
import numpy as np
import pandas as pd
from fitparse.processors import FitFileDataProcessor
from PIL import Image
from pyproj import Transformer
from scipy.ndimage import gaussian_filter

warnings.filterwarnings("ignore")

CARTO_KEY = "cb1_5qkk_1_ccce48e5f97c77293425e948"


class _SafeFitProcessor(FitFileDataProcessor):
    """DataProcessor that tolerates malformed tuple/array fields in FIT exports."""

    def run_type_processor(self, field_data):
        try:
            return super().run_type_processor(field_data)
        except Exception:
            pass

    def run_field_processor(self, field_data):
        try:
            return super().run_field_processor(field_data)
        except Exception:
            pass

    def run_message_processor(self, message):
        try:
            return super().run_message_processor(message)
        except Exception:
            pass


def _haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlon / 2) ** 2
    )
    return r * 2 * math.asin(math.sqrt(a))


def _fit_decode_field(fd):
    """Decode FIT field value, handling big-endian 2/4-byte tuple encodings."""
    raw = fd.raw_value
    tname = fd.type.name
    if (
        isinstance(raw, tuple)
        and len(raw) in (2, 4)
        and tname in ("sint32", "uint32", "sint16", "uint16", "date_time")
        and all(isinstance(x, int) and 0 <= x <= 255 for x in raw)
    ):
        signed = tname.startswith("sint")
        val = int.from_bytes(bytes(raw), "big", signed=signed)
        inv = ((1 << (8 * len(raw) - 1)) - 1) if signed else ((1 << (8 * len(raw))) - 1)
        if val == inv:
            return None
        scale = getattr(fd.field, "scale", None)
        offset = getattr(fd.field, "offset", None)
        if scale:
            val = val / scale
        if offset:
            val = val - offset
        return val
    val = fd.value
    if isinstance(val, (tuple, list)):
        val = val[0] if val else None
    if isinstance(val, datetime):
        return (
            val.replace(tzinfo=timezone.utc).timestamp()
            if val.tzinfo is None
            else val.timestamp()
        )
    return val if isinstance(val, (int, float)) else None


def parse_activity_points(filepath):
    """Parse .fit.gz, .fit, or .gpx into [[lat, lon, speed_ms, hr_bpm, alt_m], ...]."""
    fp = Path(filepath)
    if not fp.exists() or not fp.is_file():
        return []
    name = fp.name.lower()
    raw_pts = []  # [lat, lon, speed_ms, hr_bpm, alt_m, ts_sec, dist_m]
    try:
        if name.endswith(".gpx"):
            root = ET.parse(fp).getroot()
            for trkpt in root.findall(".//{*}trkpt"):
                lat_s, lon_s = trkpt.attrib.get("lat"), trkpt.attrib.get("lon")
                if lat_s is None or lon_s is None:
                    continue
                ele_el = trkpt.find("{*}ele")
                time_el = trkpt.find("{*}time")
                hr_el = trkpt.find(".//{*}hr")
                alt = float(ele_el.text) if ele_el is not None and ele_el.text else None
                ts = None
                if time_el is not None and time_el.text:
                    ts = datetime.fromisoformat(
                        time_el.text.replace("Z", "+00:00")
                    ).timestamp()
                hr = float(hr_el.text) if hr_el is not None and hr_el.text else None
                raw_pts.append([float(lat_s), float(lon_s), None, hr, alt, ts, None])
        elif name.endswith(".fit.gz") or name.endswith(".fit"):
            data = gzip.open(fp, "rb").read() if name.endswith(".gz") else fp.read_bytes()
            ff = fitparse.FitFile(data, data_processor=_SafeFitProcessor())
            for msg in ff.get_messages("record"):
                d = {x.name: _fit_decode_field(x) for x in msg}
                lat_raw, lon_raw = d.get("position_lat"), d.get("position_long")
                if lat_raw is None or lon_raw is None:
                    continue
                lat = lat_raw * (180 / 2**31)
                lon = lon_raw * (180 / 2**31)
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    continue
                speed = (
                    d.get("enhanced_speed")
                    if d.get("enhanced_speed") is not None
                    else d.get("speed")
                )
                hr = d.get("heart_rate")
                alt = (
                    d.get("enhanced_altitude")
                    if d.get("enhanced_altitude") is not None
                    else d.get("altitude")
                )
                raw_pts.append([lat, lon, speed, hr, alt, d.get("timestamp"), d.get("distance")])
    except Exception:
        return []

    for i in range(1, len(raw_pts)):
        if raw_pts[i][2] is not None:
            continue
        t0, t1 = raw_pts[i - 1][5], raw_pts[i][5]
        if t0 is None or t1 is None or t1 <= t0:
            continue
        dt = t1 - t0
        d0, d1 = raw_pts[i - 1][6], raw_pts[i][6]
        if d0 is not None and d1 is not None and d1 >= d0:
            ds = d1 - d0
        else:
            ds = _haversine_km(
                raw_pts[i - 1][0], raw_pts[i - 1][1], raw_pts[i][0], raw_pts[i][1]
            ) * 1000.0
        v = ds / dt
        if 0.0 <= v <= 15.0:
            raw_pts[i][2] = v

    return [p[:5] for p in raw_pts]


def _detect_home(runs_with_gps):
    cell_lats, cell_lons = {}, {}
    for lat, lon in zip(runs_with_gps["start_lat"], runs_with_gps["start_lon"]):
        cell = (round(lat, 2), round(lon, 2))
        cell_lats.setdefault(cell, []).append(lat)
        cell_lons.setdefault(cell, []).append(lon)
    best_cell = max(cell_lats, key=lambda c: len(cell_lats[c]))
    home_lat = sum(cell_lats[best_cell]) / len(cell_lats[best_cell])
    home_lon = sum(cell_lons[best_cell]) / len(cell_lons[best_cell])
    return home_lat, home_lon


def _build_cmap(name, nodes):
    pos = [n[0] for n in nodes]
    cdict = {}
    for ci, ch in enumerate(("red", "green", "blue", "alpha")):
        vals = [n[1][ci] for n in nodes]
        cdict[ch] = [(pos[i], vals[i], vals[i]) for i in range(len(pos))]
    return mcolors.LinearSegmentedColormap(name, cdict, N=512)


def _presence_alpha(sample_count_grid, blur_sigma, pct=10):
    binary = (sample_count_grid > 0).astype(np.float32)
    if not np.any(binary > 0):
        return np.zeros_like(binary)
    blurred = gaussian_filter(binary, sigma=blur_sigma)
    sat = np.percentile(blurred[binary > 0], pct)
    return np.clip(blurred / sat, 0, 1) if sat > 0 else blurred


def _to_uri(rgba_u8):
    buf = BytesIO()
    Image.fromarray(rgba_u8, mode="RGBA").save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _cmap_to_css(cmap, n=14):
    stops = []
    for i in range(n):
        r, g, b, a = cmap(i / (n - 1))
        stops.append(f"rgba({int(r*255)},{int(g*255)},{int(b*255)},{a:.2f})")
    return f"linear-gradient(to right, {', '.join(stops)})"


def _pace_str(ms):
    if ms <= 0:
        return "—"
    secs = 1000 / ms
    return f"{int(secs // 60)}:{int(secs % 60):02d}/km"


def generate_heatmap(
    activities_dir,
    activity_types=None,
    date_from=None,
    date_to=None,
    radius_km=15.0,
    clip_radius_km=12.0,
    meters_per_pixel=3,
    blur_sigma_px=10,
):
    """Generate interactive Folium heatmap HTML string and summary stats from a Strava export dir."""
    root = Path(activities_dir)
    csv_path = root / "activities.csv"
    if not csv_path.exists():
        raise ValueError("activities.csv not found in uploaded archive.")

    types = activity_types or ["Run", "Walk", "Ride"]
    df = pd.read_csv(csv_path)
    df["Activity Date"] = pd.to_datetime(df["Activity Date"], format="mixed", dayfirst=True)
    runs = df[df["Activity Type"].isin(types)].copy()
    if runs.empty:
        raise ValueError(f"No activities found matching types: {', '.join(types)}.")

    d_from = pd.Timestamp(date_from) if date_from else pd.Timestamp.min
    d_to = pd.Timestamp(date_to) if date_to else pd.Timestamp(date.today())
    runs = runs[runs["Activity Date"].between(d_from, d_to)].copy()
    if runs.empty:
        raise ValueError("No activities matched the selected date range.")

    parsed_tracks = {}
    rows = []
    for _, row in runs.iterrows():
        fn = str(row.get("Filename", ""))
        if not fn or fn == "nan":
            continue
        pts = parse_activity_points(root / fn)
        if not pts:
            continue
        lats = [p[0] for p in pts]
        lons = [p[1] for p in pts]
        mid_lat = (min(lats) + max(lats)) / 2
        spread_m = max(
            (max(lats) - min(lats)) * 111_000,
            (max(lons) - min(lons)) * 111_000 * math.cos(math.radians(mid_lat)),
        )
        if spread_m < 200:
            continue
        parsed_tracks[fn] = pts
        rows.append({**row, "start_lat": lats[0], "start_lon": lons[0]})

    if not rows:
        raise ValueError("No outdoor GPS tracks found in the selected activities.")

    runs_gps = pd.DataFrame(rows)
    home_lat, home_lon = _detect_home(runs_gps)
    runs_gps["dist_from_home_km"] = runs_gps.apply(
        lambda r: _haversine_km(home_lat, home_lon, r["start_lat"], r["start_lon"]), axis=1
    )
    if radius_km is not None and radius_km > 0:
        filtered = runs_gps[runs_gps["dist_from_home_km"] <= radius_km].copy()
        if not filtered.empty:
            runs_gps = filtered

    tracks = []
    for _, row in runs_gps.iterrows():
        fn = str(row["Filename"])
        lbl = f"{row['Activity Date'].date()} {row.get('Activity Name', '')}"
        tracks.append((lbl, parsed_tracks[fn]))

    to_wm = Transformer.from_crs("EPSG:4326", "EPSG:3857", always_xy=True)
    from_wm = Transformer.from_crs("EPSG:3857", "EPSG:4326", always_xy=True)
    utm_zone = int((home_lon + 180) / 6) + 1
    utm_base = 32700 if home_lat < 0 else 32600
    to_utm = Transformer.from_crs("EPSG:4326", f"EPSG:{utm_base + utm_zone}", always_xy=True)

    home_x_utm, home_y_utm = to_utm.transform(home_lon, home_lat)
    clip_m = clip_radius_km * 1000 if clip_radius_km is not None else None
    padding_m = 500

    clipped_wm_xs, clipped_wm_ys = [], []
    if clip_m is not None:
        for _, pts in tracks:
            lats_a = np.array([p[0] for p in pts])
            lons_a = np.array([p[1] for p in pts])
            xs_utm, ys_utm = to_utm.transform(lons_a, lats_a)
            mask = ((xs_utm - home_x_utm) ** 2 + (ys_utm - home_y_utm) ** 2) <= clip_m**2
            if mask.any():
                xs_wm_c, ys_wm_c = to_wm.transform(lons_a[mask], lats_a[mask])
                clipped_wm_xs.extend(xs_wm_c.tolist())
                clipped_wm_ys.extend(ys_wm_c.tolist())

    if clipped_wm_xs:
        x_min_wm, x_max_wm = min(clipped_wm_xs) - padding_m, max(clipped_wm_xs) + padding_m
        y_min_wm, y_max_wm = min(clipped_wm_ys) - padding_m, max(clipped_wm_ys) + padding_m
    else:
        all_lats = np.array([p[0] for _, pts in tracks for p in pts])
        all_lons = np.array([p[1] for _, pts in tracks for p in pts])
        xs_wm_all, ys_wm_all = to_wm.transform(all_lons, all_lats)
        x_min_wm, x_max_wm = xs_wm_all.min() - padding_m, xs_wm_all.max() + padding_m
        y_min_wm, y_max_wm = ys_wm_all.min() - padding_m, ys_wm_all.max() + padding_m
        clip_m = None

    grid_w = int((x_max_wm - x_min_wm) / meters_per_pixel) + 1
    grid_h = int((y_max_wm - y_min_wm) / meters_per_pixel) + 1

    count_grid = np.zeros((grid_h, grid_w), dtype=np.float32)
    speed_sum = np.zeros((grid_h, grid_w), dtype=np.float32)
    speed_n = np.zeros((grid_h, grid_w), dtype=np.float32)
    hr_sum = np.zeros((grid_h, grid_w), dtype=np.float32)
    hr_n = np.zeros((grid_h, grid_w), dtype=np.float32)
    grad_sum = np.zeros((grid_h, grid_w), dtype=np.float32)
    grad_n = np.zeros((grid_h, grid_w), dtype=np.float32)
    elev_sum = np.zeros((grid_h, grid_w), dtype=np.float32)
    elev_n = np.zeros((grid_h, grid_w), dtype=np.float32)

    def paint_segment(x1, y1, x2, y2, speed_val, hr_val, grad_val, elev_val):
        dx, dy = x2 - x1, y2 - y1
        n_steps = max(int(max(abs(dx), abs(dy))) + 1, 1)
        for i in range(n_steps + 1):
            t = i / n_steps
            xi = int(round(x1 + t * dx))
            yi = int(round(y1 + t * dy))
            if not (0 <= xi < grid_w and 0 <= yi < grid_h):
                continue
            if speed_val is not None:
                speed_sum[yi, xi] += speed_val
                speed_n[yi, xi] += 1
            if hr_val is not None:
                hr_sum[yi, xi] += hr_val
                hr_n[yi, xi] += 1
            if grad_val is not None:
                grad_sum[yi, xi] += grad_val
                grad_n[yi, xi] += 1
            if elev_val is not None:
                elev_sum[yi, xi] += elev_val
                elev_n[yi, xi] += 1

    for _, pts in tracks:
        lats_a = np.array([p[0] for p in pts])
        lons_a = np.array([p[1] for p in pts])
        xs_utm, ys_utm = to_utm.transform(lons_a, lats_a)
        xs_wm, ys_wm = to_wm.transform(lons_a, lats_a)
        if clip_m is not None:
            mask = ((xs_utm - home_x_utm) ** 2 + (ys_utm - home_y_utm) ** 2) <= clip_m**2
            if not mask.any():
                continue
            pts = [pts[i] for i in range(len(pts)) if mask[i]]
            xs_utm, ys_utm = xs_utm[mask], ys_utm[mask]
            xs_wm, ys_wm = xs_wm[mask], ys_wm[mask]

        px = (xs_wm - x_min_wm) / meters_per_pixel
        py = (y_max_wm - ys_wm) / meters_per_pixel

        for i in range(len(pts)):
            xi, yi = int(round(px[i])), int(round(py[i]))
            if 0 <= xi < grid_w and 0 <= yi < grid_h:
                count_grid[yi, xi] += 1

        for i in range(len(pts) - 1):
            s0, s1 = pts[i][2], pts[i + 1][2]
            h0, h1 = pts[i][3], pts[i + 1][3]
            a0, a1 = pts[i][4], pts[i + 1][4]
            seg_speed = (s0 + s1) / 2 if s0 is not None and s1 is not None else (s0 if s0 is not None else s1)
            seg_hr = (h0 + h1) / 2 if h0 is not None and h1 is not None else (h0 if h0 is not None else h1)
            if a0 is not None and a1 is not None:
                d_dist = math.sqrt((xs_utm[i + 1] - xs_utm[i]) ** 2 + (ys_utm[i + 1] - ys_utm[i]) ** 2)
                if d_dist >= 0.5:
                    seg_grad = abs(a1 - a0) / d_dist
                    seg_elev = a1 - a0
                else:
                    seg_grad = seg_elev = None
            else:
                seg_grad = seg_elev = None
            paint_segment(px[i], py[i], px[i + 1], py[i + 1], seg_speed, seg_hr, seg_grad, seg_elev)

    sigma = blur_sigma_px
    pct = 5
    b_count = gaussian_filter(count_grid, sigma=sigma)
    count_norm = b_count / b_count.max() if b_count.max() > 0 else b_count
    count_log_norm = np.log1p(b_count) / np.log1p(b_count.max()) if b_count.max() > 0 else b_count

    b_speed_sum = gaussian_filter(speed_sum, sigma=sigma)
    b_speed_n = gaussian_filter(speed_n, sigma=sigma)
    mean_speed = np.where(b_speed_n > 0, b_speed_sum / b_speed_n, 0)
    visited_speeds = mean_speed[b_speed_n > 0.01]
    if len(visited_speeds):
        s_lo = float(np.percentile(visited_speeds, pct))
        s_hi = float(np.percentile(visited_speeds, 100 - pct))
        if s_hi <= s_lo:
            s_hi = s_lo + 0.1
        speed_norm = np.where(b_speed_n > 0, np.clip((mean_speed - s_lo) / (s_hi - s_lo), 0, 1), 0)
        _sw = gaussian_filter(speed_norm * (b_speed_n > 0.01).astype(float), sigma=sigma)
        _sn = gaussian_filter((b_speed_n > 0.01).astype(float), sigma=sigma)
        speed_norm = np.where(_sn > 0, _sw / _sn, 0)
    else:
        s_lo, s_hi = 1.0, 5.0
        speed_norm = np.zeros_like(mean_speed)

    b_hr_sum = gaussian_filter(hr_sum, sigma=sigma)
    b_hr_n = gaussian_filter(hr_n, sigma=sigma)
    mean_hr = np.where(b_hr_n > 0, b_hr_sum / b_hr_n, 0)
    visited_hrs = mean_hr[hr_n > 0]
    if len(visited_hrs):
        hr_lo = float(np.percentile(visited_hrs, pct))
        hr_hi = float(np.percentile(visited_hrs, 100 - pct))
        if hr_hi <= hr_lo:
            hr_hi = hr_lo + 1.0
        hr_norm = np.where(b_hr_n > 0, np.clip((mean_hr - hr_lo) / (hr_hi - hr_lo), 0, 1), 0)
        _hw = gaussian_filter(hr_norm * (hr_n > 0).astype(float), sigma=sigma)
        _hn = gaussian_filter((hr_n > 0).astype(float), sigma=sigma)
        hr_norm = np.where(_hn > 0, _hw / _hn, 0)
    else:
        hr_lo, hr_hi = 100.0, 180.0
        hr_norm = np.zeros_like(mean_hr)

    b_grad_sum = gaussian_filter(grad_sum, sigma=sigma)
    b_grad_n = gaussian_filter(grad_n, sigma=sigma)
    mean_grad = np.where(b_grad_n > 0, b_grad_sum / b_grad_n, 0)
    visited_grads = mean_grad[b_grad_n > 0.01]
    n_grad_px = int((grad_n > 0).sum())
    if n_grad_px and len(visited_grads):
        g_lo = float(np.percentile(visited_grads, pct))
        g_hi = float(np.percentile(visited_grads, 100 - pct))
        if g_hi <= g_lo:
            g_hi = g_lo + 1e-4
        grad_norm = np.where(b_grad_n > 0, np.clip((mean_grad - g_lo) / (g_hi - g_lo), 0, 1), 0)
    else:
        g_lo, g_hi = 0.0, 0.0
        grad_norm = np.zeros_like(mean_grad)

    b_elev_sum = gaussian_filter(elev_sum, sigma=sigma)
    b_elev_n = gaussian_filter(elev_n, sigma=sigma)
    mean_elev = np.where(b_elev_n > 0, b_elev_sum / b_elev_n, 0)
    n_elev_px = int((elev_n > 0).sum())
    visited_elevs = mean_elev[b_elev_n > 0.01]
    if n_elev_px and len(visited_elevs):
        e_abs_hi = max(
            abs(float(np.percentile(visited_elevs, pct))),
            abs(float(np.percentile(visited_elevs, 100 - pct))),
        ) or 1e-4
        elev_norm = np.where(b_elev_n > 0, np.clip(mean_elev / e_abs_hi, -1, 1), 0)
        _ew = gaussian_filter(elev_norm * (b_elev_n > 0.01).astype(float), sigma=sigma)
        _en = gaussian_filter((b_elev_n > 0.01).astype(float), sigma=sigma)
        elev_norm = np.where(_en > 0, _ew / _en, 0)
    else:
        elev_norm = np.zeros_like(mean_elev)

    alpha_speed = _presence_alpha(speed_n, sigma)
    alpha_hr = _presence_alpha(hr_n, sigma)
    _presence_grad = _presence_alpha(grad_n, sigma) if n_grad_px else np.zeros_like(grad_norm)
    alpha_grad = _presence_grad * (0.15 + 0.85 * grad_norm)
    alpha_elev = _presence_alpha(elev_n, sigma) if n_elev_px else np.zeros_like(elev_norm)

    cmap_count = _build_cmap("count", [
        (0.00, (0.00, 0.00, 0.00, 0.00)),
        (0.01, (0.40, 0.10, 0.00, 0.55)),
        (0.20, (0.99, 0.30, 0.01, 0.80)),
        (0.50, (1.00, 0.65, 0.00, 0.92)),
        (0.80, (1.00, 0.92, 0.20, 0.97)),
        (1.00, (1.00, 1.00, 0.80, 1.00)),
    ])
    cmap_speed_rgb = _build_cmap("speed", [
        (0.00, (0.00, 0.10, 0.40, 1.00)),
        (0.35, (0.05, 0.30, 0.80, 1.00)),
        (0.65, (0.20, 0.55, 1.00, 1.00)),
        (0.85, (0.55, 0.75, 1.00, 1.00)),
        (1.00, (0.85, 0.92, 1.00, 1.00)),
    ])
    cmap_hr_rgb = _build_cmap("hr", [
        (0.00, (0.40, 0.05, 0.05, 1.00)),
        (0.35, (0.70, 0.12, 0.12, 1.00)),
        (0.65, (0.92, 0.28, 0.28, 1.00)),
        (0.85, (1.00, 0.65, 0.65, 1.00)),
        (1.00, (1.00, 0.90, 0.90, 1.00)),
    ])
    cmap_elev_rgb = _build_cmap("elev", [
        (0.00, (0.12, 0.80, 0.22, 1.00)),
        (0.25, (0.06, 0.52, 0.16, 1.00)),
        (0.45, (0.06, 0.20, 0.10, 1.00)),
        (0.50, (0.18, 0.18, 0.18, 1.00)),
        (0.55, (0.22, 0.08, 0.30, 1.00)),
        (0.75, (0.52, 0.06, 0.75, 1.00)),
        (1.00, (0.82, 0.22, 1.00, 1.00)),
    ])

    def _rgba_uri(rgb_norm, alpha_norm, cmap_rgb):
        arr = cmap_rgb(rgb_norm).copy()
        arr[:, :, 3] = alpha_norm
        return _to_uri((arr * 255).clip(0, 255).astype(np.uint8))

    def _white_uri(alpha_norm):
        h, w = alpha_norm.shape
        arr = np.zeros((h, w, 4), dtype=np.uint8)
        arr[:, :, :3] = 255
        arr[:, :, 3] = (alpha_norm * 255).clip(0, 255).astype(np.uint8)
        return _to_uri(arr)

    lon_nw, lat_nw = from_wm.transform(x_min_wm, y_max_wm)
    lon_se, lat_se = from_wm.transform(x_max_wm, y_min_wm)
    bounds = [[lat_se, lon_nw], [lat_nw, lon_se]]
    centre = [(lat_nw + lat_se) / 2, (lon_nw + lon_se) / 2]

    layers = [
        ("Frequency (linear)", _to_uri((cmap_count(count_norm) * 255).clip(0, 255).astype(np.uint8)), True),
        ("Frequency (log)", _to_uri((cmap_count(count_log_norm) * 255).clip(0, 255).astype(np.uint8)), False),
        ("Pace (average)", _rgba_uri(speed_norm, alpha_speed, cmap_speed_rgb), False),
        ("Heart rate (average)", _rgba_uri(hr_norm, alpha_hr, cmap_hr_rgb), False),
        ("Gradient (absolute)", _white_uri(alpha_grad), False),
        ("Gradient (change)", _rgba_uri((elev_norm + 1) / 2, alpha_elev, cmap_elev_rgb), False),
    ]

    def legend_row(row_id, title, grad_css, label_lo, label_hi, visible=False):
        display = "block" if visible else "none"
        return (
            f'<div id="{row_id}" style="display:{display}">'
            f'<div style="font-weight:600;margin-bottom:3px;color:#eee">{title}</div>'
            f'<div style="height:10px;border-radius:3px;background:{grad_css};'
            f'border:1px solid rgba(255,255,255,0.08)"></div>'
            f'<div style="display:flex;justify-content:space-between;margin-top:3px;color:#aaa;font-size:11px">'
            f'<span>{label_lo}</span><span>{label_hi}</span></div></div>'
        )

    legend_html = (
        '<div id="heatmap-legend" style="position:fixed;bottom:28px;right:10px;z-index:9999;'
        'background:rgba(15,15,15,0.88);padding:13px 16px 14px;border-radius:9px;'
        'color:#ddd;font-family:sans-serif;font-size:12px;min-width:210px;line-height:1.4;'
        'border:1px solid rgba(255,255,255,0.10);box-shadow:0 2px 8px rgba(0,0,0,0.6);">'
        + legend_row("legend-frequency", "Frequency (linear)", _cmap_to_css(cmap_count), "1 pass", f"{int(count_grid.max())} passes", True)
        + legend_row("legend-frequency-log", "Frequency (log)", _cmap_to_css(cmap_count), "1 pass", f"{int(count_grid.max())} passes (log scale)")
        + legend_row("legend-pace-avg", "Pace (average)", _cmap_to_css(cmap_speed_rgb), _pace_str(s_lo), _pace_str(s_hi))
        + legend_row("legend-heart-rate-avg", "Heart rate (average)", _cmap_to_css(cmap_hr_rgb), f"{hr_lo:.0f} bpm", f"{hr_hi:.0f} bpm")
        + legend_row("legend-gradient", "Gradient (absolute)", "linear-gradient(to right, rgba(0,0,0,0), rgba(255,255,255,1))", f"{g_lo*100:.1f}%", f"{g_hi*100:.1f}% grade")
        + legend_row("legend-elev-change", "Gradient (change)", _cmap_to_css(cmap_elev_rgb), "descending", "ascending")
        + "</div>"
    )

    layer_control_css = """
<style>
  .leaflet-control-layers {
    background: rgba(15,15,15,0.88) !important;
    border: 1px solid rgba(255,255,255,0.10) !important;
    border-radius: 9px !important;
    box-shadow: 0 2px 8px rgba(0,0,0,0.6) !important;
    color: #ddd !important;
    font-family: sans-serif !important;
    font-size: 12px !important;
  }
  .leaflet-control-layers-expanded { padding: 11px 14px 13px !important; }
  .leaflet-control-layers label {
    color: #eee !important;
    font-weight: 600 !important;
    display: flex !important;
    align-items: center !important;
    gap: 6px !important;
    margin: 4px 0 !important;
  }
  .leaflet-control-layers-separator { border-color: rgba(255,255,255,0.12) !important; margin: 6px 0 !important; }
  .leaflet-control-layers-toggle {
    background-color: rgba(15,15,15,0.88) !important;
    border-radius: 9px !important;
    border: 1px solid rgba(255,255,255,0.10) !important;
  }
</style>
"""

    exclusive_js = """
<script>
(function() {
    var exclusiveNames = [
        "Frequency (linear)", "Frequency (log)",
        "Pace (average)", "Heart rate (average)",
        "Gradient (absolute)", "Gradient (change)"
    ];
    var legendIds = {
        "Frequency (linear)":   "legend-frequency",
        "Frequency (log)":      "legend-frequency-log",
        "Pace (average)":       "legend-pace-avg",
        "Heart rate (average)": "legend-heart-rate-avg",
        "Gradient (absolute)":  "legend-gradient",
        "Gradient (change)":    "legend-elev-change"
    };
    function showLegend(activeName) {
        Object.keys(legendIds).forEach(function(name) {
            var el = document.getElementById(legendIds[name]);
            if (el) el.style.display = (name === activeName) ? "block" : "none";
        });
    }
    function setup() {
        var mapObj = null, overlays = null;
        for (var k in window) {
            try {
                if (!mapObj   && window[k] instanceof L.Map) mapObj = window[k];
                if (!overlays && window[k] && window[k].overlays && window[k].base_layers)
                    overlays = window[k].overlays;
            } catch(e) {}
        }
        if (!mapObj || !overlays) { setTimeout(setup, 100); return; }
        mapObj.on('overlayadd', function(e) {
            if (!exclusiveNames.includes(e.name)) return;
            exclusiveNames.forEach(function(name) {
                if (name !== e.name && overlays[name] && mapObj.hasLayer(overlays[name]))
                    mapObj.removeLayer(overlays[name]);
            });
            showLegend(e.name);
        });
    }
    document.addEventListener('DOMContentLoaded', setup);
})();
</script>
"""

    m = folium.Map(location=centre, zoom_start=14, tiles=None, control_scale=True)
    folium.TileLayer(
        tiles="https://mt1.google.com/vt/lyrs=m&x={x}&y={y}&z={z}",
        attr="Google Maps",
        name="Google Maps",
        max_zoom=20,
        control=True,
        show=True,
    ).add_to(m)
    folium.TileLayer(
        tiles="https://mt1.google.com/vt/lyrs=y&x={x}&y={y}&z={z}",
        attr="Google Satellite Hybrid",
        name="Google Hybrid",
        max_zoom=20,
        control=True,
        show=False,
    ).add_to(m)
    folium.TileLayer(
        tiles="https://mt1.google.com/vt/lyrs=s&x={x}&y={y}&z={z}",
        attr="Google Satellite",
        name="Google Satellite",
        max_zoom=20,
        control=True,
        show=False,
    ).add_to(m)
    folium.TileLayer(
        tiles=f"https://{{s}}.basemaps.cartocdn.com/dark_nolabels/{{z}}/{{x}}/{{y}}{{r}}.png?key={CARTO_KEY}",
        attr='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors &copy; <a href="https://carto.com/attributions">CARTO</a>',
        subdomains="abcd",
        max_zoom=20,
        name="CARTO Dark",
        control=True,
        show=False,
    ).add_to(m)

    track_group = folium.FeatureGroup(name="Raw GPS tracks", show=False)
    for label, pts in tracks:
        folium.PolyLine(
            locations=[(p[0], p[1]) for p in pts],
            color="#fc4c02",
            weight=1,
            opacity=0.4,
            tooltip=label,
        ).add_to(track_group)
    track_group.add_to(m)

    for name, uri, visible in layers:
        fg = folium.FeatureGroup(name=name, show=visible)
        folium.raster_layers.ImageOverlay(
            image=uri,
            bounds=bounds,
            opacity=0.85,
            interactive=False,
            cross_origin=False,
            zindex=1,
        ).add_to(fg)
        fg.add_to(m)

    folium.LayerControl(collapsed=False).add_to(m)
    m.get_root().html.add_child(folium.Element(layer_control_css))
    m.get_root().html.add_child(folium.Element(legend_html))
    m.get_root().html.add_child(folium.Element(exclusive_js))

    html_str = m.get_root().render()
    stats = {
        "tracks": len(tracks),
        "points": sum(len(t) for _, t in tracks),
        "grid": f"{grid_w}x{grid_h}",
        "has_speed": bool(len(visited_speeds)),
        "has_hr": bool(len(visited_hrs)),
        "has_gradient": bool(n_grad_px and len(visited_grads)),
    }
    return html_str, stats
