#!/usr/bin/env python3
"""
Post-processing Operasional WRF-v4 (Multi-Domain d01/d02/d03, High-Res WebP)
Samarinda & Bandara APT Pranoto (WALS)
- Ekstraksi titik stasiun & profil vertikal (d03 terdalam) -> Supabase PostgreSQL
- Render 28 layer cuaca resolusi tinggi tiap 1 jam (d01, d02, d03) -> Supabase Storage
- Pembersihan otomatis (auto-cleanup) baris DB lama & file Storage usang
"""



import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import glob
import io
import json
import os
import time
import warnings
from datetime import datetime, timezone

import matplotlib
matplotlib.use("Agg")
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.colors import LinearSegmentedColormap, Normalize
from matplotlib.figure import Figure
import matplotlib.patheffects as pe

import metpy.calc as mpcalc
from metpy.units import units
import numpy as np
from PIL import Image
from scipy.ndimage import gaussian_filter, zoom
import xarray as xr
from supabase import create_client

warnings.filterwarnings("ignore")

# ==============================================================================
# KONFIGURASI STASIUN & KONSTANTA FISIKA
# ==============================================================================
STATIONS = {
    "WALS": {"lat": -0.3744, "lon": 117.2564, "rwy_hdg": 40.0},      # APT Pranoto (RWY 04/22)
    "SMD_CITY": {"lat": -0.5022, "lon": 117.1536, "rwy_hdg": None},  # Pusat Kota Samarinda
}

SOUNDING_LEVELS_HPA = [1000, 925, 850, 700, 500, 400, 300, 200]
RH_LEVELS_HPA = [1000, 925, 850, 700, 500]
WIND_UPPER_HPA = [925, 850, 700, 500, 200]

STORAGE_BUCKET = "wrf-overlays"
STORAGE_PREFIX = "latest"

RENDER_PIXELS = 960
FINE_GRID_TARGET = 300
UPLOAD_WORKERS = 10

G_ACCEL = 9.80665
RD = 287.05
CP = 1004.0
MS_TO_KT = 1.943844
M_TO_FT = 3.28084


# ==============================================================================
# PALET WARNA KONTINU RGBA (DENGAN ALPHA RAMP HALUS TANPA POTONGAN KASAR)
# ==============================================================================
def make_rgba_cmap(hex_colors, alpha_stops=None, n=256):
    """Buat colormap 256-level RGBA halus dengan kontrol transparansi."""
    base = LinearSegmentedColormap.from_list("custom", hex_colors, N=n)
    rgba = base(np.linspace(0.0, 1.0, n))
    if alpha_stops is not None:
        xp = [pt[0] for pt in alpha_stops]
        fp = [pt[1] for pt in alpha_stops]
        rgba[:, 3] = np.interp(np.linspace(0.0, 1.0, n), xp, fp)
    return LinearSegmentedColormap.from_list("custom_rgba", rgba, N=n)


CMAPS = {
    "rain": make_rgba_cmap(
        ["#38bdf8", "#0284c7", "#10b981", "#84cc16", "#facc15", "#f97316", "#dc2626", "#9333ea", "#581c87"],
        alpha_stops=[(0.0, 0.0), (0.015, 0.0), (0.05, 0.72), (0.2, 0.88), (1.0, 0.94)],
    ),
    "rain_acc": make_rgba_cmap(
        ["#bae6fd", "#38bdf8", "#0284c7", "#16a34a", "#eab308", "#f97316", "#dc2626", "#7e22ce"],
        alpha_stops=[(0.0, 0.0), (0.01, 0.0), (0.04, 0.68), (0.2, 0.88), (1.0, 0.94)],
    ),
    "mdbz": make_rgba_cmap(
        ["#00e5ff", "#0284c7", "#22c55e", "#15803d", "#fde047", "#f97316", "#dc2626", "#a21caf", "#f8fafc"],
        alpha_stops=[(0.0, 0.0), (0.03, 0.0), (0.08, 0.75), (0.25, 0.90), (1.0, 0.95)],
    ),
    "cape": make_rgba_cmap(
        ["#fef08a", "#facc15", "#fb923c", "#ef4444", "#b91c1c", "#7e22ce", "#3b0764"],
        alpha_stops=[(0.0, 0.0), (0.04, 0.0), (0.10, 0.65), (0.3, 0.86), (1.0, 0.92)],
    ),
    "rh": make_rgba_cmap(
        ["#fef9c3", "#d9f99d", "#6ee7b7", "#2dd4bf", "#0ea5e9", "#2563eb", "#1e3a8a"],
        alpha_stops=[(0.0, 0.18), (0.25, 0.45), (0.5, 0.78), (0.8, 0.88), (1.0, 0.92)],
    ),
    "wind": make_rgba_cmap(
        ["#e0f2fe", "#7dd3fc", "#38bdf8", "#10b981", "#facc15", "#f97316", "#ef4444", "#9333ea"],
        alpha_stops=[(0.0, 0.22), (0.12, 0.58), (0.35, 0.82), (1.0, 0.92)],
    ),
    "vort": make_rgba_cmap(
        ["#1d4ed8", "#3b82f6", "#93c5fd", "#ffffff", "#fca5a5", "#ef4444", "#991b1b"],
        alpha_stops=[(0.0, 0.88), (0.36, 0.65), (0.45, 0.0), (0.55, 0.0), (0.64, 0.65), (1.0, 0.88)],
    ),
    "conv": make_rgba_cmap(
        ["#92400e", "#d97706", "#fcd34d", "#ffffff", "#6ee7b7", "#0d9488", "#115e59"],
        alpha_stops=[(0.0, 0.84), (0.36, 0.55), (0.45, 0.0), (0.55, 0.0), (0.64, 0.68), (1.0, 0.90)],
    ),
    "llws": make_rgba_cmap(
        ["#fde047", "#f59e0b", "#ea580c", "#dc2626", "#7f1d1d"],
        alpha_stops=[(0.0, 0.0), (0.08, 0.0), (0.18, 0.70), (0.5, 0.88), (1.0, 0.94)],
    ),
    "temp": make_rgba_cmap(
        ["#3b82f6", "#06b6d4", "#10b981", "#84cc16", "#eab308", "#f97316", "#dc2626", "#7f1d1d"],
        alpha_stops=[(0.0, 0.78), (1.0, 0.86)],
    ),
    "mslp": make_rgba_cmap(
        ["#312e81", "#2563eb", "#38bdf8", "#a7f3d0", "#fef08a", "#fb923c", "#b91c1c"],
        alpha_stops=[(0.0, 0.62), (1.0, 0.62)],
    ),
    "ctt": make_rgba_cmap(
        ["#f8fafc", "#a855f7", "#dc2626", "#f97316", "#facc15", "#22c55e", "#0284c7", "#334155"],
        alpha_stops=[(0.0, 0.95), (0.55, 0.88), (0.82, 0.55), (0.94, 0.0), (1.0, 0.0)],
    ),
    "fog": make_rgba_cmap(
        ["#be123c", "#f43f5e", "#f59e0b", "#fde047", "#bbf7d0"],
        alpha_stops=[(0.0, 0.90), (0.35, 0.82), (0.65, 0.45), (0.90, 0.0), (1.0, 0.0)],
    ),
}


# ==============================================================================
# HELPER FISIKA ATMOSFER & VEKTORISASI 3D
# ==============================================================================
def safe_float(val):
    if val is None:
        return None
    try:
        f = float(val.magnitude if hasattr(val, "magnitude") else val)
        return round(f, 3) if np.isfinite(f) else None
    except Exception:
        return None


def parse_wrf_times(times_var):
    dt_list = []
    for t in times_var.values:
        s = t.tobytes().decode("utf-8") if hasattr(t, "tobytes") else "".join(t.astype(str))
        dt_list.append(datetime.strptime(s, "%Y-%m-%d_%H:%M:%S").replace(tzinfo=timezone.utc))
    return dt_list


def find_nearest_ij(lat2d, lon2d, target_lat, target_lon):
    dist2 = (lat2d - target_lat) ** 2 + (lon2d - target_lon) ** 2
    iy, ix = np.unravel_index(np.argmin(dist2), dist2.shape)
    return int(iy), int(ix)


def uv_to_spd_dir_kt(u_ms, v_ms):
    spd_kt = np.hypot(u_ms, v_ms) * MS_TO_KT
    wdir = (270.0 - np.degrees(np.arctan2(v_ms, u_ms))) % 360.0
    return spd_kt, wdir


def compute_runway_wind(wspd_kt, wdir_deg, rwy_hdg):
    if rwy_hdg is None or wspd_kt is None or wdir_deg is None:
        return None, None
    angle = np.radians(wdir_deg - rwy_hdg)
    return float(wspd_kt * np.cos(angle)), float(abs(wspd_kt * np.sin(angle)))


def compute_mslp_2d(psfc_pa, hgt_m, t2_k, q2_kgkg):
    tv = t2_k * (1.0 + 0.61 * np.clip(q2_kgkg, 0.0, 0.05))
    return (psfc_pa * np.exp((G_ACCEL * hgt_m) / (RD * tv))) / 100.0


def compute_mdbz_2d(ds_t, p_pa, t_k):
    if "REFL_10CM" in ds_t:
        return np.max(ds_t["REFL_10CM"].values, axis=0)
    rho = p_pa / (RD * t_k)
    qr = np.clip(ds_t["QRAIN"].values, 0.0, None) if "QRAIN" in ds_t else np.zeros_like(rho)
    qg = np.clip(ds_t["QGRAUP"].values, 0.0, None) if "QGRAUP" in ds_t else 0.0
    z_lin = 3.63e9 * ((rho * (qr + 0.5 * qg)) ** 1.75)
    dbz = np.where(z_lin > 1.0, 10.0 * np.log10(np.maximum(z_lin, 1e-6)), 0.0)
    return np.max(dbz, axis=0)


def compute_rh_3d_pct(p_pa, t_c, qv):
    """Hitung RH (%) 3D secara vektor murni menggunakan rumus Bolton (1980)."""
    e_pa = (qv * p_pa) / (0.622 + 0.378 * qv)
    es_pa = 611.2 * np.exp((17.67 * t_c) / np.maximum(t_c + 243.5, 1.0))
    return np.clip((e_pa / es_pa) * 100.0, 0.0, 100.0)


def compute_td_2m_c(psfc_pa, q2):
    e_hpa = np.maximum((np.clip(q2, 1e-6, None) * psfc_pa) / (0.622 + 0.378 * q2) / 100.0, 1e-4)
    ln_r = np.log(e_hpa / 6.112)
    return (243.5 * ln_r) / (17.67 - ln_r)


def interp_3d_to_pressure(p_hpa_3d, field_3d, target_p_hpa):
    """Interpolasi linear log(P) terkomputasi vektor penuh tanpa loop Python."""
    nz, ny, nx = p_hpa_3d.shape
    mask_le = p_hpa_3d <= target_p_hpa
    k1 = np.clip(np.argmax(mask_le, axis=0), 1, nz - 1)
    k0 = k1 - 1
    jj, ii = np.indices((ny, nx))

    lp0 = np.log(np.maximum(p_hpa_3d[k0, jj, ii], 1.0))
    lp1 = np.log(np.maximum(p_hpa_3d[k1, jj, ii], 1.0))
    tlp = np.log(target_p_hpa)

    denom = np.where(np.abs(lp1 - lp0) < 1e-6, -1e-6, lp1 - lp0)
    w = np.clip((tlp - lp0) / denom, 0.0, 1.0)

    v0 = field_3d[k0, jj, ii]
    v1 = field_3d[k1, jj, ii]
    out = v0 + w * (v1 - v0)

    # Jika tekanan permukaan < target (misal 1000 hPa di perbukitan), gunakan level terbawah
    out = np.where(p_hpa_3d[0] < target_p_hpa, field_3d[0], out)
    return out


def compute_vort_conv_850(u850_ms, v850_ms, dx_m, dy_m, mapfac2d):
    """Hitung Vortisitas Relatif & Konvergensi 850 hPa (dalam satuan 10^-5 s^-1)."""
    # Haluskan sedikit skala kisi mikro agar pola shearline/eddy terbaca jelas
    sigma = 1.4 if dx_m <= 1500 else (1.1 if dx_m <= 4000 else 0.8)
    u_s = gaussian_filter(u850_ms, sigma=sigma)
    v_s = gaussian_filter(v850_ms, sigma=sigma)

    dv_dx = np.gradient(v_s, dx_m, axis=1) * mapfac2d
    du_dy = np.gradient(u_s, dy_m, axis=0) * mapfac2d
    du_dx = np.gradient(u_s, dx_m, axis=1) * mapfac2d
    dv_dy = np.gradient(v_s, dy_m, axis=0) * mapfac2d

    vort_1e5 = (dv_dx - du_dy) * 1e5
    conv_1e5 = -(du_dx + dv_dy) * 1e5
    return vort_1e5, conv_1e5


def compute_ctt_2d(ds_t, t_c_3d, t2_c):
    """Estimasi Cloud Top Temperature (°C) ala IR Satelit."""
    if "CLDFRA" in ds_t:
        cld = ds_t["CLDFRA"].values
    else:
        qc = ds_t["QCLOUD"].values if "QCLOUD" in ds_t else 0.0
        qi = ds_t["QICE"].values if "QICE" in ds_t else 0.0
        cld = np.where((qc + qi) > 1e-5, 1.0, 0.0)

    has_cld = cld >= 0.35
    nz, ny, nx = t_c_3d.shape
    # Cari indeks tertinggi (k terbesar) yang memiliki awan
    rev_idx = np.argmax(has_cld[::-1], axis=0)
    top_k = (nz - 1) - rev_idx
    any_cloud = np.any(has_cld, axis=0)
    jj, ii = np.indices((ny, nx))
    return np.where(any_cloud, t_c_3d[top_k, jj, ii], np.maximum(t2_c, 15.0))


def compute_fast_2d_cape(p_pa, t_c, qv, stride=5):
    ny, nx = p_pa.shape[1], p_pa.shape[2]
    ys = range(0, ny, stride)
    xs = range(0, nx, stride)
    coarse = np.zeros((len(ys), len(xs)), dtype=np.float32)

    for iy_c, iy in enumerate(ys):
        for ix_c, ix in enumerate(xs):
            try:
                p_col = (p_pa[:, iy, ix] / 100.0) * units.hPa
                t_col = t_c[:, iy, ix] * units.degC
                e_col = mpcalc.vapor_pressure(p_pa[:, iy, ix] * units.Pa, qv[:, iy, ix] * units("kg/kg"))
                td_col = mpcalc.dewpoint(e_col).to("degC")
                cape, _ = mpcalc.most_unstable_cape_cin(p_col, t_col, td_col)
                coarse[iy_c, ix_c] = max(0.0, float(cape.to("J/kg").magnitude))
            except Exception:
                coarse[iy_c, ix_c] = 0.0

    fine = zoom(coarse, (ny / coarse.shape[0], nx / coarse.shape[1]), order=3)
    return np.clip(fine, 0.0, None)


# ==============================================================================
# EKSTRAKSI DATA TITIK STASIUN & SOUNDING (DARI DOMAIN TERDALAM)
# ==============================================================================
def destagger_column_u_v_z(ds_t, iy, ix):
    u_stag = ds_t["U"].values[:, iy, ix : ix + 2]
    v_stag = ds_t["V"].values[:, iy : iy + 2, ix]
    u_col = 0.5 * (u_stag[:, 0] + u_stag[:, 1])
    v_col = 0.5 * (v_stag[:, 0] + v_stag[:, 1])
    ph_stag = ds_t["PH"].values[:, iy, ix] + ds_t["PHB"].values[:, iy, ix]
    z_m = 0.5 * (ph_stag[:-1] + ph_stag[1:]) / G_ACCEL
    return u_col, v_col, z_m


def interp_at_pressure_1d(p_hpa_col, var_col, target_p_hpa):
    log_p = np.log(p_hpa_col[::-1])
    val_rev = var_col[::-1]
    t_log = np.log(target_p_hpa)
    if t_log < log_p[0]:
        return np.nan
    if t_log > log_p[-1]:
        return float(val_rev[-1])
    return float(np.interp(t_log, log_p, val_rev))


def classify_fog_risk(t2_c, td2_c, rh2_pct, wspd_kt, qcloud_gkg):
    spread = t2_c - td2_c
    if qcloud_gkg >= 0.05 or (spread <= 1.2 and rh2_pct >= 95.0 and wspd_kt <= 6.0):
        return "HIGH"
    if qcloud_gkg >= 0.01 or (spread <= 2.5 and rh2_pct >= 90.0 and wspd_kt <= 10.0):
        return "MODERATE"
    return "LOW"


def extract_station_data(ds_t, prev_rain2d, mdbz2d, station_code, cfg, iy, ix, run_id, valid_dt, fhour):
    psfc_pa = float(ds_t["PSFC"].values[iy, ix])
    hgt_m = float(ds_t["HGT"].values[iy, ix])
    t2_k = float(ds_t["T2"].values[iy, ix])
    q2 = max(float(ds_t["Q2"].values[iy, ix]), 1e-6)
    u10 = float(ds_t["U10"].values[iy, ix])
    v10 = float(ds_t["V10"].values[iy, ix])

    t2_c = t2_k - 273.15
    e_sfc = mpcalc.vapor_pressure(psfc_pa * units.Pa, q2 * units("kg/kg"))
    td2_c = float(mpcalc.dewpoint(e_sfc).to("degC").magnitude)
    rh2_pct = float(
        np.clip(
            mpcalc.relative_humidity_from_dewpoint(t2_c * units.degC, td2_c * units.degC).magnitude * 100.0,
            0.0,
            100.0,
        )
    )
    mslp_hpa = float(compute_mslp_2d(psfc_pa, hgt_m, t2_k, q2))
    wspd_10m_kt, wdir_10m_deg = uv_to_spd_dir_kt(u10, v10)
    rwy_hw, rwy_cw = compute_runway_wind(wspd_10m_kt, wdir_10m_deg, cfg["rwy_hdg"])

    rain_acc = float(ds_t["RAINC"].values[iy, ix] + ds_t["RAINNC"].values[iy, ix])
    rain_1h = max(0.0, rain_acc - float(prev_rain2d[iy, ix])) if prev_rain2d is not None else 0.0

    p_pa_col = ds_t["P"].values[:, iy, ix] + ds_t["PB"].values[:, iy, ix]
    p_hpa_col = p_pa_col / 100.0
    t_k_col = (ds_t["T"].values[:, iy, ix] + 300.0) * (p_pa_col / 100000.0) ** (RD / CP)
    t_c_col = t_k_col - 273.15
    qv_col = np.clip(ds_t["QVAPOR"].values[:, iy, ix], 1e-6, None)

    e_col = mpcalc.vapor_pressure(p_pa_col * units.Pa, qv_col * units("kg/kg"))
    td_c_col = mpcalc.dewpoint(e_col).to("degC").magnitude
    rh_col = np.clip(
        mpcalc.relative_humidity_from_dewpoint(t_c_col * units.degC, td_c_col * units.degC).magnitude * 100.0,
        0.0,
        100.0,
    )

    u_col, v_col, z_m_col = destagger_column_u_v_z(ds_t, iy, ix)
    max_updraft = float(np.max(ds_t["W"].values[:, iy, ix]))

    low_idx = np.where((z_m_col - hgt_m) <= 600.0)[0]
    if len(low_idx) > 0:
        wgust_kt = max(wspd_10m_kt, float(np.max(np.hypot(u_col[low_idx], v_col[low_idx])) * MS_TO_KT))
    else:
        wgust_kt = wspd_10m_kt * 1.25

    p_q = p_hpa_col * units.hPa
    t_q = t_c_col * units.degC
    td_q = td_c_col * units.degC

    try:
        mcape, mcin = mpcalc.most_unstable_cape_cin(p_q, t_q, td_q)
        mcape_jkg, mcin_jkg = safe_float(mcape.to("J/kg")), safe_float(mcin.to("J/kg"))
    except Exception:
        mcape_jkg, mcin_jkg = 0.0, 0.0

    try:
        pwat_mm = safe_float(mpcalc.precipitable_water(p_q, td_q).to("mm"))
    except Exception:
        pwat_mm = None

    try:
        lcl_p, _ = mpcalc.lcl(p_q[0], t_q[0], td_q[0])
        lcl_z_m = interp_at_pressure_1d(p_hpa_col, z_m_col, float(lcl_p.to("hPa").magnitude))
        lcl_ft = max(0.0, (lcl_z_m - hgt_m) * M_TO_FT) if np.isfinite(lcl_z_m) else None
    except Exception:
        lcl_ft = None

    try:
        lfc_p, _ = mpcalc.lfc(p_q, t_q, td_q)
        lfc_p_val = float(lfc_p.to("hPa").magnitude)
        lfc_z_m = interp_at_pressure_1d(p_hpa_col, z_m_col, lfc_p_val) if np.isfinite(lfc_p_val) else np.nan
        lfc_ft = max(0.0, (lfc_z_m - hgt_m) * M_TO_FT) if np.isfinite(lfc_z_m) else None
    except Exception:
        lfc_ft = None

    try:
        prof = mpcalc.parcel_profile(p_q, t_q[0], td_q[0]).to("degC")
        li_val = mpcalc.lifted_index(p_q, t_q, prof)
        lifted_index = safe_float(li_val[0] if np.ndim(li_val) > 0 else li_val)
    except Exception:
        lifted_index = None

    t850 = interp_at_pressure_1d(p_hpa_col, t_c_col, 850.0)
    td850 = interp_at_pressure_1d(p_hpa_col, td_c_col, 850.0)
    t700 = interp_at_pressure_1d(p_hpa_col, t_c_col, 700.0)
    td700 = interp_at_pressure_1d(p_hpa_col, td_c_col, 700.0)
    t500 = interp_at_pressure_1d(p_hpa_col, t_c_col, 500.0)
    k_index = (t850 - t500) + td850 - (t700 - td700) if np.all(np.isfinite([t850, td850, t700, td700, t500])) else None

    if "CLDFRA" in ds_t:
        cldfra = ds_t["CLDFRA"].values[:, iy, ix]
        low_mask = p_hpa_col >= 800.0
        mid_mask = (p_hpa_col < 800.0) & (p_hpa_col >= 450.0)
        high_mask = p_hpa_col < 450.0
        cloud_low = float(np.max(cldfra[low_mask]) * 100.0) if np.any(low_mask) else 0.0
        cloud_mid = float(np.max(cldfra[mid_mask]) * 100.0) if np.any(mid_mask) else 0.0
        cloud_high = float(np.max(cldfra[high_mask]) * 100.0) if np.any(high_mask) else 0.0
        cloudy_idx = np.where(cldfra >= 0.5)[0]
        ctt_c = float(t_c_col[cloudy_idx[-1]]) if len(cloudy_idx) > 0 else t2_c
    else:
        cloud_low = cloud_mid = cloud_high = ctt_c = None

    u925 = interp_at_pressure_1d(p_hpa_col, u_col, 925.0)
    v925 = interp_at_pressure_1d(p_hpa_col, v_col, 925.0)
    llws_kt = float(np.hypot(u925 - u10, v925 - v10) * MS_TO_KT) if np.isfinite(u925) else None

    below_zero = np.where(t_c_col <= 0.0)[0]
    if len(below_zero) > 0 and below_zero[0] > 0:
        i1 = below_zero[0]
        i0 = i1 - 1
        frac = (0.0 - t_c_col[i0]) / (t_c_col[i1] - t_c_col[i0])
        freezing_level_ft = float((z_m_col[i0] + frac * (z_m_col[i1] - z_m_col[i0])) * M_TO_FT)
    else:
        freezing_level_ft = None

    qcloud_sfc_gkg = float(ds_t["QCLOUD"].values[0, iy, ix] * 1000.0) if "QCLOUD" in ds_t else 0.0
    fog_risk = classify_fog_risk(t2_c, td2_c, rh2_pct, wspd_10m_kt, qcloud_sfc_gkg)

    point_row = {
        "run_id": run_id,
        "station_code": station_code,
        "valid_time_utc": valid_dt.isoformat(),
        "forecast_hour": fhour,
        "mslp_hpa": safe_float(mslp_hpa),
        "temp_2m_c": safe_float(t2_c),
        "td_2m_c": safe_float(td2_c),
        "rh_2m_pct": safe_float(rh2_pct),
        "wspd_10m_kt": safe_float(wspd_10m_kt),
        "wdir_10m_deg": safe_float(wdir_10m_deg),
        "wgust_10m_kt": safe_float(wgust_kt),
        "rain_1h_mm": safe_float(rain_1h),
        "rain_acc_mm": safe_float(rain_acc),
        "mdbz": safe_float(mdbz2d[iy, ix]),
        "mcape_jkg": safe_float(mcape_jkg),
        "mcin_jkg": safe_float(mcin_jkg),
        "k_index": safe_float(k_index),
        "lifted_index": safe_float(lifted_index),
        "pwat_mm": safe_float(pwat_mm),
        "max_updraft_ms": safe_float(max_updraft),
        "rwy_headwind_kt": safe_float(rwy_hw),
        "rwy_crosswind_kt": safe_float(rwy_cw),
        "cloud_low_pct": safe_float(cloud_low),
        "cloud_mid_pct": safe_float(cloud_mid),
        "cloud_high_pct": safe_float(cloud_high),
        "lcl_ft": safe_float(lcl_ft),
        "lfc_ft": safe_float(lfc_ft),
        "ctt_c": safe_float(ctt_c),
        "llws_kt": safe_float(llws_kt),
        "freezing_level_ft": safe_float(freezing_level_ft),
        "qcloud_sfc_gkg": safe_float(qcloud_sfc_gkg),
        "fog_risk": fog_risk,
    }

    sounding_rows = []
    if fhour % 3 == 0:
        for p_lvl in SOUNDING_LEVELS_HPA:
            h_lvl = interp_at_pressure_1d(p_hpa_col, z_m_col, p_lvl)
            t_lvl = interp_at_pressure_1d(p_hpa_col, t_c_col, p_lvl)
            td_lvl = interp_at_pressure_1d(p_hpa_col, td_c_col, p_lvl)
            rh_lvl = interp_at_pressure_1d(p_hpa_col, rh_col, p_lvl)
            u_lvl = interp_at_pressure_1d(p_hpa_col, u_col, p_lvl)
            v_lvl = interp_at_pressure_1d(p_hpa_col, v_col, p_lvl)
            if not np.isfinite(t_lvl):
                continue
            spd_lvl, dir_lvl = uv_to_spd_dir_kt(u_lvl, v_lvl)
            sounding_rows.append(
                {
                    "run_id": run_id,
                    "station_code": station_code,
                    "valid_time_utc": valid_dt.isoformat(),
                    "pressure_hpa": int(p_lvl),
                    "height_m": safe_float(h_lvl),
                    "temp_c": safe_float(t_lvl),
                    "td_c": safe_float(td_lvl),
                    "rh_pct": safe_float(rh_lvl),
                    "wspd_kt": safe_float(spd_lvl),
                    "wdir_deg": safe_float(dir_lvl),
                }
            )

    return point_row, sounding_rows


# ==============================================================================
# ENGINE RENDER HIGH-RES WEBP (BICUBIC SMOOTH + STREAMLINE / WIND BARBS / ISOBAR)
# ==============================================================================
def upsample_smooth(arr2d, factor, sigma=0.75, clip_min=None, clip_max=None):
    clean = np.nan_to_num(arr2d, nan=float(np.nanmean(arr2d)) if np.any(np.isfinite(arr2d)) else 0.0)
    if sigma > 0:
        clean = gaussian_filter(clean, sigma=sigma)
    fine = zoom(clean, factor, order=3) if factor > 1.05 else clean
    if clip_min is not None or clip_max is not None:
        fine = np.clip(fine, clip_min, clip_max)
    return fine


def render_highres_webp(
    lon2d,
    lat2d,
    scalar2d,
    vmin,
    vmax,
    cmap_key,
    sigma=0.75,
    clip_min=None,
    vector_mode=None,   # None | "stream" | "barbs"
    uv_ms=None,
    contour_step=None,  # Misal 1.0 untuk isobar MSLP
):
    ny, nx = scalar2d.shape
    lon_min, lon_max = float(lon2d.min()), float(lon2d.max())
    lat_min, lat_max = float(lat2d.min()), float(lat2d.max())
    extent = [lon_min, lon_max, lat_min, lat_max]

    factor = max(1.0, FINE_GRID_TARGET / float(max(ny, nx)))
    fine_scalar = upsample_smooth(scalar2d, factor, sigma=sigma, clip_min=clip_min)

    dpi = 150
    inch = RENDER_PIXELS / float(dpi)
    fig = Figure(figsize=(inch, inch), dpi=dpi, facecolor=(0, 0, 0, 0))
    canvas = FigureCanvasAgg(fig)
    ax = fig.add_axes([0.0, 0.0, 1.0, 1.0])
    ax.set_axis_off()
    ax.patch.set_alpha(0.0)
    ax.set_xlim(lon_min, lon_max)
    ax.set_ylim(lat_min, lat_max)

    # 1. Raster kontinyu 256-warna halus
    ax.imshow(
        fine_scalar,
        origin="lower",
        extent=extent,
        cmap=CMAPS[cmap_key],
        norm=Normalize(vmin=vmin, vmax=vmax, clip=True),
        interpolation="bilinear",
        aspect="auto",
    )

    # 2. Kontur Isobar (khusus MSLP)
    if contour_step is not None:
        ny_f, nx_f = fine_scalar.shape
        x_f = np.linspace(lon_min, lon_max, nx_f)
        y_f = np.linspace(lat_min, lat_max, ny_f)
        c_min = np.floor(fine_scalar.min() / contour_step) * contour_step
        c_max = np.ceil(fine_scalar.max() / contour_step) * contour_step
        if c_max > c_min:
            c_levels = np.arange(c_min, c_max + contour_step, contour_step)
            cs = ax.contour(x_f, y_f, fine_scalar, levels=c_levels, colors="#0f172a", linewidths=0.95, alpha=0.85)
            for col in cs.collections if hasattr(cs, "collections") else [cs]:
                col.set_path_effects([pe.Stroke(linewidth=2.2, foreground=(1, 1, 1, 0.75)), pe.Normal()])
            lbls = ax.clabel(cs, inline=True, fontsize=8.5, fmt="%d")
            for txt in lbls:
                txt.set_fontweight("bold")
                txt.set_path_effects([pe.Stroke(linewidth=2.4, foreground="white"), pe.Normal()])

    # 3. Overlay Vektor Angin: Streamline ATAU Wind Barbs
    if vector_mode and uv_ms is not None:
        u_ms, v_ms = uv_ms
        u_kt = u_ms * MS_TO_KT
        v_kt = v_ms * MS_TO_KT

        if vector_mode == "stream":
            try:
                u_f = upsample_smooth(u_kt, factor, sigma=0.8)
                v_f = upsample_smooth(v_kt, factor, sigma=0.8)
                ny_f, nx_f = u_f.shape
                x_1d = np.linspace(lon_min, lon_max, nx_f)
                y_1d = np.linspace(lat_min, lat_max, ny_f)
                spd_f = np.hypot(u_f, v_f)
                lw = 0.75 + 0.95 * np.clip(spd_f / 30.0, 0.0, 1.0)

                st = ax.streamplot(
                    x_1d,
                    y_1d,
                    u_f,
                    v_f,
                    color="#0f172a",
                    linewidth=lw,
                    density=1.25,
                    arrowsize=0.85,
                    arrowstyle="-|>",
                )
                st.lines.set_path_effects(
                    [pe.Stroke(linewidth=2.2, foreground=(1.0, 1.0, 1.0, 0.65)), pe.Normal()]
                )
            except Exception:
                pass

        elif vector_mode == "barbs":
            step = max(1, nx // 12)
            sl = (slice(step // 2, None, step), slice(step // 2, None, step))
            bb = ax.barbs(
                lon2d[sl],
                lat2d[sl],
                u_kt[sl],
                v_kt[sl],
                length=5.6,
                linewidth=0.95,
                barbcolor="#0f172a",
                flagcolor="#dc2626",
                sizes={"emptybarb": 0.08, "spacing": 0.14, "height": 0.36},
                zorder=6,
            )
            bb.set_path_effects(
                [pe.Stroke(linewidth=2.3, foreground=(1.0, 1.0, 1.0, 0.78)), pe.Normal()]
            )

    canvas.draw()
    rgba = np.asarray(canvas.buffer_rgba())
    img = Image.fromarray(rgba, mode="RGBA")
    buf = io.BytesIO()
    img.save(buf, format="WEBP", quality=88, method=4)
    plt.Figure.clear(fig)
    return buf.getvalue()


def build_hourly_layers(ds_t, prev_rain2d, dx_m, dy_m, mapfac2d):
    """Hitung semua bidang 2D untuk 1 jam prakiraan secara vektor."""
    p_pa = ds_t["P"].values + ds_t["PB"].values
    p_hpa = p_pa / 100.0
    t_k = (ds_t["T"].values + 300.0) * (p_pa / 100000.0) ** (RD / CP)
    t_c = t_k - 273.15
    qv = np.clip(ds_t["QVAPOR"].values, 1e-6, None)

    u_stag = ds_t["U"].values
    v_stag = ds_t["V"].values
    u_3d = 0.5 * (u_stag[:, :, :-1] + u_stag[:, :, 1:])
    v_3d = 0.5 * (v_stag[:, :-1, :] + v_stag[:, 1:, :])

    psfc_pa = ds_t["PSFC"].values
    hgt_m = ds_t["HGT"].values
    t2_k = ds_t["T2"].values
    t2_c = t2_k - 273.15
    q2 = np.clip(ds_t["Q2"].values, 1e-6, None)
    td2_c = compute_td_2m_c(psfc_pa, q2)
    u10 = ds_t["U10"].values
    v10 = ds_t["V10"].values
    wspd10_kt = np.hypot(u10, v10) * MS_TO_KT

    rain_acc2d = ds_t["RAINC"].values + ds_t["RAINNC"].values
    rain_1h2d = np.clip(rain_acc2d - prev_rain2d, 0.0, None) if prev_rain2d is not None else np.zeros_like(rain_acc2d)

    mdbz2d = compute_mdbz_2d(ds_t, p_pa, t_k)
    mslp2d = compute_mslp_2d(psfc_pa, hgt_m, t2_k, q2)
    ctt2d = compute_ctt_2d(ds_t, t_c, t2_c)
    fog_spread2d = np.clip(t2_c - td2_c, 0.0, 10.0)
    cape2d = compute_fast_2d_cape(p_pa, t_c, qv, stride=5)

    rh_3d = compute_rh_3d_pct(p_pa, t_c, qv)
    rh_levels = {lvl: interp_3d_to_pressure(p_hpa, rh_3d, float(lvl)) for lvl in RH_LEVELS_HPA}

    wind_levels = {}
    for lvl in WIND_UPPER_HPA:
        u_l = interp_3d_to_pressure(p_hpa, u_3d, float(lvl))
        v_l = interp_3d_to_pressure(p_hpa, v_3d, float(lvl))
        wind_levels[lvl] = (u_l, v_l, np.hypot(u_l, v_l) * MS_TO_KT)

    u925, v925, _ = wind_levels[925]
    llws2d = np.hypot(u925 - u10, v925 - v10) * MS_TO_KT

    u850, v850, _ = wind_levels[850]
    vort850, conv850 = compute_vort_conv_850(u850, v850, dx_m, dy_m, mapfac2d)

    # Susun spesifikasi render 28 layer
    jobs = [
        ("rain_1h", rain_1h2d, 0.0, 50.0, "rain", 0.65, 0.0, None, None, None),
        ("rain_acc", rain_acc2d, 0.0, 150.0, "rain_acc", 0.70, 0.0, None, None, None),
        ("mdbz", mdbz2d, 8.0, 62.0, "mdbz", 0.65, 0.0, None, None, None),
        ("cape", cape2d, 150.0, 3500.0, "cape", 0.90, 0.0, None, None, None),
        ("wind_10m_stream", wspd10_kt, 0.0, 40.0, "wind", 0.85, 0.0, "stream", (u10, v10), None),
        ("wind_10m_barbs", wspd10_kt, 0.0, 40.0, "wind", 0.85, 0.0, "barbs", (u10, v10), None),
        ("vort_850", vort850, -14.0, 14.0, "vort", 0.90, None, "stream", (u850, v850), None),
        ("conv_850", conv850, -12.0, 12.0, "conv", 0.90, None, "stream", (u850, v850), None),
        ("llws", llws2d, 3.0, 30.0, "llws", 0.85, 0.0, None, None, None),
        ("temp_2m", t2_c, 20.0, 36.0, "temp", 0.85, None, None, None, None),
        ("mslp", mslp2d, 1004.0, 1016.0, "mslp", 1.15, None, None, None, 1.0),
        ("ctt", ctt2d, -80.0, 10.0, "ctt", 0.65, None, None, None, None),
        ("fog_spread", fog_spread2d, 0.0, 4.5, "fog", 0.80, 0.0, None, None, None),
    ]

    for lvl in RH_LEVELS_HPA:
        jobs.append((f"rh_{lvl}", rh_levels[lvl], 35.0, 100.0, "rh", 0.90, 0.0, None, None, None))

    for lvl in WIND_UPPER_HPA:
        u_l, v_l, spd_l = wind_levels[lvl]
        vmax_w = 75.0 if lvl == 200 else 45.0
        jobs.append((f"wind_{lvl}_stream", spd_l, 0.0, vmax_w, "wind", 0.85, 0.0, "stream", (u_l, v_l), None))
        jobs.append((f"wind_{lvl}_barbs", spd_l, 0.0, vmax_w, "wind", 0.85, 0.0, "barbs", (u_l, v_l), None))

    return rain_acc2d, mdbz2d, jobs


# ==============================================================================
# SUPABASE UPLOAD PARALEL & AUTO-CLEANUP DATA LAMA
# ==============================================================================
def upload_bytes_retry(sb, path, payload, content_type="image/webp", retries=3):
    for attempt in range(retries):
        try:
            sb.storage.from_(STORAGE_BUCKET).upload(
                path=path,
                file=payload,
                file_options={"content-type": content_type, "upsert": "true"},
            )
            return path
        except Exception as err:
            if attempt == retries - 1:
                raise err
            time.sleep(0.6 * (attempt + 1))


def list_all_files_in_folder(sb, folder):
    """List semua file di satu folder Supabase Storage dengan paginasi."""
    files = []
    offset = 0
    limit = 1000
    while True:
        res = sb.storage.from_(STORAGE_BUCKET).list(
            folder, {"limit": limit, "offset": offset}
        )
        if not res:
            break
        for item in res:
            name = item.get("name")
            # Folder virtual memiliki id == None di Supabase Storage
            if name and item.get("id") is not None:
                full_path = f"{folder}/{name}" if folder else name
                files.append(full_path)
        if len(res) < limit:
            break
        offset += limit
    return files


def cleanup_supabase_old_data(sb, active_run_id, valid_storage_paths):
    """Hapus baris DB run terdahulu & sapu file Storage yatim/usang agar kuota selalu lega."""
    print(">>> Menjalankan auto-cleanup database & storage Supabase...")

    # 1. Hapus data run lama di PostgreSQL (hanya sisakan run aktif terbaru)
    try:
        sb.table("point_forecasts").delete().neq("run_id", active_run_id).execute()
        sb.table("sounding_profiles").delete().neq("run_id", active_run_id).execute()
        sb.table("wrf_runs").delete().neq("id", active_run_id).execute()
        print("    -> Baris database lama berhasil dibersihkan.")
    except Exception as e:
        print(f"    [WARN] Gagal membersihkan sebagian baris DB lama: {e}")

    # 2. Hapus file usang di Supabase Storage (misal .png lama atau domain yang tidak dipakai)
    folders_to_scan = [
        STORAGE_PREFIX,
        f"{STORAGE_PREFIX}/d01",
        f"{STORAGE_PREFIX}/d02",
        f"{STORAGE_PREFIX}/d03",
    ]
    stale_paths = []
    for folder in folders_to_scan:
        try:
            existing = list_all_files_in_folder(sb, folder)
            for p in existing:
                if p not in valid_storage_paths:
                    stale_paths.append(p)
        except Exception:
            pass

    if stale_paths:
        for i in range(0, len(stale_paths), 100):
            batch = stale_paths[i : i + 100]
            try:
                sb.storage.from_(STORAGE_BUCKET).remove(batch)
            except Exception as e:
                print(f"    [WARN] Gagal menghapus batch storage lama: {e}")
        print(f"    -> {len(stale_paths)} file usang di Storage berhasil dihapus.")
    else:
        print("    -> Tidak ada file sampah di Storage (semua bersih).")


# ==============================================================================
# MAIN PIPELINE
# ==============================================================================
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", default="./output", help="Folder berisi file wrfout_d*")
    args = parser.parse_args()

    sb_url = os.environ["SUPABASE_URL"]
    sb_key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    sb = create_client(sb_url, sb_key)

    # Deteksi semua domain yang tersedia (d01, d02, d03)
    domain_files = {}
    for dom in (1, 2, 3):
        matches = sorted(glob.glob(os.path.join(args.output_dir, f"wrfout_d0{dom}_*")))
        if matches:
            domain_files[dom] = matches[0]

    if not domain_files:
        raise FileNotFoundError(f"Tidak ditemukan file wrfout_d* di {args.output_dir}")

    max_dom = max(domain_files.keys())
    print(f">>> Domain terdeteksi: {[f'd0{d}' for d in sorted(domain_files.keys())]} (Terfokus: d0{max_dom})")

    # Baca waktu inisialisasi dari domain terdalam
    with xr.open_dataset(domain_files[max_dom]) as ds_ref:
        ref_times = parse_wrf_times(ds_ref["Times"])
    init_dt = ref_times[0]

    run_res = (
        sb.table("wrf_runs")
        .upsert(
            {
                "init_time_utc": init_dt.isoformat(),
                "model_version": "WRF-v4",
                "max_domain": max_dom,
                "status": "running",
                "storage_prefix": STORAGE_PREFIX,
            },
            on_conflict="init_time_utc",
        )
        .execute()
    )
    run_id = run_res.data[0]["id"]

    manifest_domains = {}
    valid_storage_paths = set()
    all_point_rows = []
    all_sounding_rows = []
    upload_futures = []

    with ThreadPoolExecutor(max_workers=UPLOAD_WORKERS) as uploader:
        for dom in sorted(domain_files.keys()):
            fpath = domain_files[dom]
            dom_key = f"d0{dom}"
            print(f"\n>>> Memproses Domain {dom_key} ({fpath})...")

            ds = xr.open_dataset(fpath)
            times = parse_wrf_times(ds["Times"])
            lat2d = ds["XLAT"].isel(Time=0).values
            lon2d = ds["XLONG"].isel(Time=0).values
            dx_m = float(ds.attrs.get("DX", 9000.0))
            dy_m = float(ds.attrs.get("DY", 9000.0))
            mapfac2d = (
                ds["MAPFAC_M"].isel(Time=0).values
                if "MAPFAC_M" in ds
                else np.ones_like(lat2d)
            )

            dom_bounds = [
                [float(lat2d.min()), float(lon2d.min())],
                [float(lat2d.max()), float(lon2d.max())],
            ]
            manifest_domains[dom_key] = {
                "domain": dom,
                "dx_km": round(dx_m / 1000.0, 1),
                "grid_shape": [int(lat2d.shape[0]), int(lat2d.shape[1])],
                "bounds": dom_bounds,
            }

            # Ekstrak titik stasiun hanya dari domain terdalam (resolusi paling tajam)
            station_ij = (
                {c: find_nearest_ij(lat2d, lon2d, cfg["lat"], cfg["lon"]) for c, cfg in STATIONS.items()}
                if dom == max_dom
                else None
            )

            prev_rain2d = None
            for t_idx, valid_dt in enumerate(times):
                ds_t = ds.isel(Time=t_idx)
                fhour = int(round((valid_dt - init_dt).total_seconds() / 3600.0))
                fh_str = f"{fhour:02d}"
                print(f"    [{dom_key}] Lead time +{fh_str}j ({valid_dt.isoformat()})")

                rain_acc2d, mdbz2d, render_jobs = build_hourly_layers(
                    ds_t, prev_rain2d, dx_m, dy_m, mapfac2d
                )

                if dom == max_dom and station_ij is not None:
                    for code, cfg in STATIONS.items():
                        iy, ix = station_ij[code]
                        pt_row, snd_rows = extract_station_data(
                            ds_t, prev_rain2d, mdbz2d, code, cfg, iy, ix, run_id, valid_dt, fhour
                        )
                        all_point_rows.append(pt_row)
                        all_sounding_rows.extend(snd_rows)

                prev_rain2d = rain_acc2d.copy()

                # Render WebP & kirim paralel ke Supabase Storage
                for (
                    layer_id,
                    arr2d,
                    vmin,
                    vmax,
                    cmap_key,
                    sigma,
                    clip_min,
                    vec_mode,
                    uv_pair,
                    c_step,
                ) in render_jobs:
                    webp_bytes = render_highres_webp(
                        lon2d,
                        lat2d,
                        arr2d,
                        vmin=vmin,
                        vmax=vmax,
                        cmap_key=cmap_key,
                        sigma=sigma,
                        clip_min=clip_min,
                        vector_mode=vec_mode,
                        uv_ms=uv_pair,
                        contour_step=c_step,
                    )
                    rel_path = f"{STORAGE_PREFIX}/{dom_key}/{layer_id}_f{fh_str}.webp"
                    valid_storage_paths.add(rel_path)
                    upload_futures.append(
                        uploader.submit(upload_bytes_retry, sb, rel_path, webp_bytes, "image/webp")
                    )

            ds.close()

        # Tunggu seluruh antrean upload WebP selesai
        print(f"\n>>> Menunggu penyelesaian upload {len(upload_futures)} file gambar ke Supabase Storage...")
        for fut in as_completed(upload_futures):
            fut.result()

    # Upload manifest.json (multi-domain) + bounds.json (kompatibilitas)
    manifest_payload = json.dumps(
        {
            "init_time_utc": init_dt.isoformat(),
            "max_domain": max_dom,
            "default_domain": f"d0{max_dom}",
            "image_ext": "webp",
            "domains": manifest_domains,
        }
    ).encode("utf-8")
    manifest_path = f"{STORAGE_PREFIX}/manifest.json"
    upload_bytes_retry(sb, manifest_path, manifest_payload, "application/json")
    valid_storage_paths.add(manifest_path)

    bounds_compat = json.dumps(
        {
            "init_time_utc": init_dt.isoformat(),
            "max_domain": max_dom,
            "bounds": manifest_domains[f"d0{max_dom}"]["bounds"],
        }
    ).encode("utf-8")
    bounds_path = f"{STORAGE_PREFIX}/bounds.json"
    upload_bytes_retry(sb, bounds_path, bounds_compat, "application/json")
    valid_storage_paths.add(bounds_path)

    # Bulk upsert data stasiun & sounding
    print(f">>> Mengirim {len(all_point_rows)} baris point_forecasts & {len(all_sounding_rows)} baris sounding_profiles...")
    if all_point_rows:
        sb.table("point_forecasts").upsert(
            all_point_rows, on_conflict="run_id,station_code,valid_time_utc"
        ).execute()

    if all_sounding_rows:
        sb.table("sounding_profiles").upsert(
            all_sounding_rows, on_conflict="run_id,station_code,valid_time_utc,pressure_hpa"
        ).execute()

    # Tandai run baru selesai terlebih dahulu (zero-downtime bagi pengunjung web)
    sb.table("wrf_runs").update({"status": "completed"}).eq("id", run_id).execute()

    # Bersihkan run lama di DB & file sampah di Storage
    cleanup_supabase_old_data(sb, run_id, valid_storage_paths)

    print(">>> Seluruh proses post-processing multi-domain & auto-cleanup tuntas!")


if __name__ == "__main__":
    main()
