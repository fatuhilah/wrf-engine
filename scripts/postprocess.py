#!/usr/bin/env python3
"""
Post-processing WRF v4 (tanpa wrf-python) untuk Samarinda & Bandara APT Pranoto (WALS).
- Mengekstrak parameter forecaster & aviation titik stasiun -> Supabase PostgreSQL
- Mengekstrak profil vertikal (Skew-T / Time-Height) per 3 jam -> Supabase PostgreSQL
- Merender overlay peta transparan (PNG) & bounds.json -> Supabase Storage (wrf-overlays)
"""

import argparse
import glob
import io
import json
import os
import warnings
from datetime import datetime, timezone

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import metpy.calc as mpcalc
from metpy.units import units
import numpy as np
from scipy.ndimage import zoom
import xarray as xr
from supabase import create_client

warnings.filterwarnings("ignore")

# ==============================================================================
# KONFIGURASI STASIUN & KONSTANTA
# ==============================================================================
STATIONS = {
    "WALS": {"lat": -0.3744, "lon": 117.2564, "rwy_hdg": 40.0},      # APT Pranoto (RWY 04/22)
    "SMD_CITY": {"lat": -0.5022, "lon": 117.1536, "rwy_hdg": None},  # Pusat Kota Samarinda
}

SOUNDING_LEVELS_HPA = [1000, 925, 850, 700, 500, 400, 300, 200]
STORAGE_BUCKET = "wrf-overlays"
G_ACCEL = 9.80665
RD = 287.05
CP = 1004.0
MS_TO_KT = 1.943844
M_TO_FT = 3.28084


# ==============================================================================
# HELPER FISIKA ATMOSFER & UTILITAS
# ==============================================================================
def safe_float(val):
    """Konversi ke float Python biasa; ubah NaN/Inf menjadi None agar valid di JSON/SQL."""
    if val is None:
        return None
    try:
        f = float(val.magnitude if hasattr(val, "magnitude") else val)
        return round(f, 3) if np.isfinite(f) else None
    except Exception:
        return None


def parse_wrf_times(times_var):
    """Parse variabel Times WRF (char array) menjadi list datetime UTC."""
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
    """Hitung kecepatan angin (knot) dan arah meteorologi (derajat dari mana angin bertiup)."""
    spd_kt = np.hypot(u_ms, v_ms) * MS_TO_KT
    wdir = (270.0 - np.degrees(np.arctan2(v_ms, u_ms))) % 360.0
    return spd_kt, wdir


def compute_runway_wind(wspd_kt, wdir_deg, rwy_hdg):
    """Hitung headwind (+ headwind, - tailwind) dan crosswind absolut (knot)."""
    if rwy_hdg is None or wspd_kt is None or wdir_deg is None:
        return None, None
    angle = np.radians(wdir_deg - rwy_hdg)
    headwind = wspd_kt * np.cos(angle)
    crosswind = abs(wspd_kt * np.sin(angle))
    return float(headwind), float(crosswind)


def compute_mslp_hpa(psfc_pa, hgt_m, t2_k, q2_kgkg):
    """Estimasi MSLP menggunakan persamaan hipsometrik (cukup presisi untuk elevasi rendah)."""
    tv = t2_k * (1.0 + 0.61 * np.clip(q2_kgkg, 0.0, 0.05))
    mslp_pa = psfc_pa * np.exp((G_ACCEL * hgt_m) / (RD * tv))
    return mslp_pa / 100.0


def compute_mdbz_2d(ds_t):
    """Ambil max composite reflectivity (dBZ). Pakai REFL_10CM jika ada, atau aproksimasi QRAIN."""
    if "REFL_10CM" in ds_t:
        return np.max(ds_t["REFL_10CM"].values, axis=0)

    # Fallback aproksimasi Marshall-Palmer dari QRAIN (+ QGRAUP/QSNOW jika ada)
    p_pa = ds_t["P"].values + ds_t["PB"].values
    t_k = (ds_t["T"].values + 300.0) * (p_pa / 100000.0) ** (RD / CP)
    rho = p_pa / (RD * t_k)
    qr = np.clip(ds_t["QRAIN"].values, 0.0, None) if "QRAIN" in ds_t else np.zeros_like(rho)
    qg = np.clip(ds_t["QGRAUP"].values, 0.0, None) if "QGRAUP" in ds_t else 0.0
    z_lin = 3.63e9 * ((rho * (qr + 0.5 * qg)) ** 1.75)
    dbz = np.where(z_lin > 1.0, 10.0 * np.log10(np.maximum(z_lin, 1e-6)), -10.0)
    return np.max(dbz, axis=0)


def destagger_column_u_v_z(ds_t, iy, ix):
    """Destagger U, V, dan tinggi geopotensial (m ASL) pada 1 titik kolom (iy, ix)."""
    u_stag = ds_t["U"].values[:, iy, ix : ix + 2]
    v_stag = ds_t["V"].values[:, iy : iy + 2, ix]
    u_col = 0.5 * (u_stag[:, 0] + u_stag[:, 1])
    v_col = 0.5 * (v_stag[:, 0] + v_stag[:, 1])

    ph_stag = ds_t["PH"].values[:, iy, ix] + ds_t["PHB"].values[:, iy, ix]
    z_m = 0.5 * (ph_stag[:-1] + ph_stag[1:]) / G_ACCEL
    return u_col, v_col, z_m


def interp_at_pressure(p_hpa_col, var_col, target_p_hpa):
    """Interpolasi linear terhadap log(P). Urutan p_hpa_col WRF umumnya menurun (permukaan -> atas)."""
    # Balik urutan agar log(p) naik monoton untuk np.interp
    log_p = np.log(p_hpa_col[::-1])
    val_rev = var_col[::-1]
    t_log = np.log(target_p_hpa)
    if t_log < log_p[0] or t_log > log_p[-1]:
        return np.nan
    return float(np.interp(t_log, log_p, val_rev))


def classify_fog_risk(t2_c, td2_c, rh2_pct, wspd_kt, qcloud_gkg):
    """Klasifikasi risiko kabut/mist pagi untuk area bandara."""
    spread = t2_c - td2_c
    if qcloud_gkg >= 0.05 or (spread <= 1.2 and rh2_pct >= 95.0 and wspd_kt <= 6.0):
        return "HIGH"
    if qcloud_gkg >= 0.01 or (spread <= 2.5 and rh2_pct >= 90.0 and wspd_kt <= 10.0):
        return "MODERATE"
    return "LOW"


# ==============================================================================
# EKSTRAKSI TITIK STASIUN (METEOGRAM, AVIATION, & SOUNDING)
# ==============================================================================
def extract_station_data(ds_t, prev_rain2d, station_code, cfg, iy, ix, run_id, valid_dt, fhour):
    # 1. Variabel Surface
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
    mslp_hpa = compute_mslp_hpa(psfc_pa, hgt_m, t2_k, q2)
    wspd_10m_kt, wdir_10m_deg = uv_to_spd_dir_kt(u10, v10)
    rwy_hw, rwy_cw = compute_runway_wind(wspd_10m_kt, wdir_10m_deg, cfg["rwy_hdg"])

    rain_acc = float(ds_t["RAINC"].values[iy, ix] + ds_t["RAINNC"].values[iy, ix])
    rain_1h = max(0.0, rain_acc - float(prev_rain2d[iy, ix])) if prev_rain2d is not None else 0.0

    # 2. Profil Kolom 1D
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
    w_col = ds_t["W"].values[:, iy, ix]
    max_updraft = float(np.max(w_col))

    # Estimasi Wind Gust (max antara angin 10m dan angin lapisan bawah ~500m AGL)
    low_idx = np.where((z_m_col - hgt_m) <= 600.0)[0]
    if len(low_idx) > 0:
        max_low_kt = float(np.max(np.hypot(u_col[low_idx], v_col[low_idx])) * MS_TO_KT)
        wgust_kt = max(wspd_10m_kt, max_low_kt)
    else:
        wgust_kt = wspd_10m_kt * 1.25

    # 3. Indeks Konveksi & Labilitas (MetPy)
    p_q = p_hpa_col * units.hPa
    t_q = t_c_col * units.degC
    td_q = td_c_col * units.degC

    try:
        mcape, mcin = mpcalc.most_unstable_cape_cin(p_q, t_q, td_q)
        mcape_jkg = safe_float(mcape.to("J/kg"))
        mcin_jkg = safe_float(mcin.to("J/kg"))
    except Exception:
        mcape_jkg, mcin_jkg = 0.0, 0.0

    try:
        pwat_mm = safe_float(mpcalc.precipitable_water(p_q, td_q).to("mm"))
    except Exception:
        pwat_mm = None

    try:
        lcl_p, _ = mpcalc.lcl(p_q[0], t_q[0], td_q[0])
        lcl_z_m = interp_at_pressure(p_hpa_col, z_m_col, float(lcl_p.to("hPa").magnitude))
        lcl_ft = max(0.0, (lcl_z_m - hgt_m) * M_TO_FT) if np.isfinite(lcl_z_m) else None
    except Exception:
        lcl_ft = None

    try:
        lfc_p, _ = mpcalc.lfc(p_q, t_q, td_q)
        lfc_p_val = float(lfc_p.to("hPa").magnitude)
        lfc_z_m = interp_at_pressure(p_hpa_col, z_m_col, lfc_p_val) if np.isfinite(lfc_p_val) else np.nan
        lfc_ft = max(0.0, (lfc_z_m - hgt_m) * M_TO_FT) if np.isfinite(lfc_z_m) else None
    except Exception:
        lfc_ft = None

    try:
        prof = mpcalc.parcel_profile(p_q, t_q[0], td_q[0]).to("degC")
        li_val = mpcalc.lifted_index(p_q, t_q, prof)
        lifted_index = safe_float(li_val[0] if np.ndim(li_val) > 0 else li_val)
    except Exception:
        lifted_index = None

    # K-Index = (T850 - T500) + Td850 - (T700 - Td700)
    t850 = interp_at_pressure(p_hpa_col, t_c_col, 850.0)
    td850 = interp_at_pressure(p_hpa_col, td_c_col, 850.0)
    t700 = interp_at_pressure(p_hpa_col, t_c_col, 700.0)
    td700 = interp_at_pressure(p_hpa_col, td_c_col, 700.0)
    t500 = interp_at_pressure(p_hpa_col, t_c_col, 500.0)
    k_index = (t850 - t500) + td850 - (t700 - td700) if np.all(np.isfinite([t850, td850, t700, td700, t500])) else None

    # 4. Parameter Aviation (Awan, CTT, LLWS, Freezing Level, Kabut)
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
        cloud_low = cloud_mid = cloud_high = None
        ctt_c = None

    # LLWS: selisih vektor angin 10m vs 925 hPa
    u925 = interp_at_pressure(p_hpa_col, u_col, 925.0)
    v925 = interp_at_pressure(p_hpa_col, v_col, 925.0)
    llws_kt = float(np.hypot(u925 - u10, v925 - v10) * MS_TO_KT) if np.isfinite(u925) else None

    # Freezing Level (0°C) dalam feet ASL
    below_zero = np.where(t_c_col <= 0.0)[0]
    if len(below_zero) > 0 and below_zero[0] > 0:
        i1 = below_zero[0]
        i0 = i1 - 1
        frac = (0.0 - t_c_col[i0]) / (t_c_col[i1] - t_c_col[i0])
        fz_m = z_m_col[i0] + frac * (z_m_col[i1] - z_m_col[i0])
        freezing_level_ft = float(fz_m * M_TO_FT)
    else:
        freezing_level_ft = None

    qcloud_sfc_gkg = float(ds_t["QCLOUD"].values[0, iy, ix] * 1000.0) if "QCLOUD" in ds_t else 0.0
    fog_risk = classify_fog_risk(t2_c, td2_c, rh2_pct, wspd_10m_kt, qcloud_sfc_gkg)

    # Radar dBZ di titik stasiun
    mdbz_pt = float(compute_mdbz_2d(ds_t)[iy, ix])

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
        "mdbz": safe_float(mdbz_pt),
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

    # 5. Profil Vertikal Sounding (simpan tiap 3 jam agar database tetap ringan)
    sounding_rows = []
    if fhour % 3 == 0:
        for p_lvl in SOUNDING_LEVELS_HPA:
            h_lvl = interp_at_pressure(p_hpa_col, z_m_col, p_lvl)
            t_lvl = interp_at_pressure(p_hpa_col, t_c_col, p_lvl)
            td_lvl = interp_at_pressure(p_hpa_col, td_c_col, p_lvl)
            rh_lvl = interp_at_pressure(p_hpa_col, rh_col, p_lvl)
            u_lvl = interp_at_pressure(p_hpa_col, u_col, p_lvl)
            v_lvl = interp_at_pressure(p_hpa_col, v_col, p_lvl)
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
# RENDER OVERLAY PETA PNG TRANSPARAN UNTUK LEAFLET
# ==============================================================================
def render_overlay_png(lon2d, lat2d, data2d, levels, cmap, extend="max", wind_uv=None):
    fig = plt.figure(figsize=(6, 6), dpi=120)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_axis_off()
    ax.set_xlim(float(lon2d.min()), float(lon2d.max()))
    ax.set_ylim(float(lat2d.min()), float(lat2d.max()))

    if data2d is not None:
        masked = np.ma.masked_less(data2d, levels[0])
        ax.contourf(lon2d, lat2d, masked, levels=levels, cmap=cmap, extend=extend, antialiased=True)

    if wind_uv is not None:
        u10, v10 = wind_uv
        step = max(2, lon2d.shape[0] // 14)
        ax.quiver(
            lon2d[::step, ::step],
            lat2d[::step, ::step],
            u10[::step, ::step] * MS_TO_KT,
            v10[::step, ::step] * MS_TO_KT,
            color="#f8fafc",
            scale=220,
            width=0.004,
            alpha=0.85,
        )

    buf = io.BytesIO()
    fig.savefig(buf, format="png", transparent=True, pad_inches=0)
    plt.close(fig)
    buf.seek(0)
    return buf.read()


def compute_fast_2d_cape(ds_t, stride=4):
    """Hitung 2D MCAPE dengan subsampling grid lalu zoom agar cepat di runner gratis."""
    p_pa = ds_t["P"].values + ds_t["PB"].values
    t_c = (ds_t["T"].values + 300.0) * (p_pa / 100000.0) ** (RD / CP) - 273.15
    qv = np.clip(ds_t["QVAPOR"].values, 1e-6, None)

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

    return zoom(coarse, (ny / coarse.shape[0], nx / coarse.shape[1]), order=1)


def compute_rh700_2d(ds_t):
    """Interpolasi cepat RH pada 700 hPa untuk seluruh grid 2D."""
    p_hpa = (ds_t["P"].values + ds_t["PB"].values) / 100.0
    t_c = (ds_t["T"].values + 300.0) * ((p_hpa * 100.0) / 100000.0) ** (RD / CP) - 273.15
    qv = np.clip(ds_t["QVAPOR"].values, 1e-6, None)
    idx = np.argmin(np.abs(p_hpa - 700.0), axis=0)
    ny, nx = idx.shape
    jj, ii = np.indices((ny, nx))
    p_sel = p_hpa[idx, jj, ii] * 100.0
    t_sel = t_c[idx, jj, ii]
    q_sel = qv[idx, jj, ii]
    e_sel = mpcalc.vapor_pressure(p_sel * units.Pa, q_sel * units("kg/kg"))
    td_sel = mpcalc.dewpoint(e_sel).to("degC").magnitude
    return np.clip(
        mpcalc.relative_humidity_from_dewpoint(t_sel * units.degC, td_sel * units.degC).magnitude * 100.0,
        0.0,
        100.0,
    )


def upload_bytes(sb, path, payload, content_type="image/png"):
    sb.storage.from_(STORAGE_BUCKET).upload(
        path=path,
        file=payload,
        file_options={"content-type": content_type, "upsert": "true"},
    )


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

    # Pilih domain terdalam yang tersedia (d03 -> d02 -> d01)
    selected_file, max_dom = None, 2
    for dom in (3, 2, 1):
        matches = sorted(glob.glob(os.path.join(args.output_dir, f"wrfout_d0{dom}_*")))
        if matches:
            selected_file, max_dom = matches[0], dom
            break

    if not selected_file:
        raise FileNotFoundError(f"Tidak ditemukan file wrfout_d* di {args.output_dir}")

    print(f">>> Memproses {selected_file} (Domain d0{max_dom})")
    ds = xr.open_dataset(selected_file)

    times = parse_wrf_times(ds["Times"])
    init_dt = times[0]
    # Gunakan prefix 'latest' agar kuota 1 GB Supabase Storage tidak membengkak
    storage_prefix = "latest"

    # 1. Buat / perbarui entri wrf_runs
    run_res = (
        sb.table("wrf_runs")
        .upsert(
            {
                "init_time_utc": init_dt.isoformat(),
                "model_version": "WRF-v4",
                "max_domain": max_dom,
                "status": "running",
                "storage_prefix": storage_prefix,
            },
            on_conflict="init_time_utc",
        )
        .execute()
    )
    run_id = run_res.data[0]["id"]

    lat2d = ds["XLAT"].isel(Time=0).values
    lon2d = ds["XLONG"].isel(Time=0).values

    # Upload bounds.json untuk menyinkronkan posisi ImageOverlay di Leaflet
    bounds_payload = json.dumps(
        {
            "init_time_utc": init_dt.isoformat(),
            "max_domain": max_dom,
            "bounds": [
                [float(lat2d.min()), float(lon2d.min())],
                [float(lat2d.max()), float(lon2d.max())],
            ],
        }
    ).encode("utf-8")
    upload_bytes(sb, f"{storage_prefix}/bounds.json", bounds_payload, "application/json")

    # Cari indeks grid terdekat untuk tiap stasiun
    station_ij = {
        code: find_nearest_ij(lat2d, lon2d, cfg["lat"], cfg["lon"])
        for code, cfg in STATIONS.items()
    }

    all_point_rows = []
    all_sounding_rows = []
    prev_rain2d = None

    for t_idx, valid_dt in enumerate(times):
        ds_t = ds.isel(Time=t_idx)
        fhour = int(round((valid_dt - init_dt).total_seconds() / 3600.0))
        fh_str = f"{fhour:02d}"
        print(f"    -> Memproses lead time +{fh_str} jam ({valid_dt.isoformat()})")

        # A. Ekstrak data titik stasiun
        for code, cfg in STATIONS.items():
            iy, ix = station_ij[code]
            pt_row, snd_rows = extract_station_data(
                ds_t, prev_rain2d, code, cfg, iy, ix, run_id, valid_dt, fhour
            )
            all_point_rows.append(pt_row)
            all_sounding_rows.extend(snd_rows)

        # B. Render & Upload PNG Overlay (sesuai ID layer di React App.jsx)
        rain_acc2d = ds_t["RAINC"].values + ds_t["RAINNC"].values
        rain_1h2d = np.clip(rain_acc2d - prev_rain2d, 0.0, None) if prev_rain2d is not None else np.zeros_like(rain_acc2d)
        prev_rain2d = rain_acc2d.copy()

        mdbz2d = compute_mdbz_2d(ds_t)
        u10_2d, v10_2d = ds_t["U10"].values, ds_t["V10"].values
        wspd10_kt2d = np.hypot(u10_2d, v10_2d) * MS_TO_KT
        cape2d = compute_fast_2d_cape(ds_t, stride=4)
        rh700_2d = compute_rh700_2d(ds_t)

        overlays = {
            "rain_1h": render_overlay_png(lon2d, lat2d, rain_1h2d, [0.5, 2, 5, 10, 20, 35, 50], "turbo"),
            "mdbz": render_overlay_png(lon2d, lat2d, mdbz2d, [15, 25, 35, 45, 55, 65], "gist_ncar"),
            "wind_10m": render_overlay_png(lon2d, lat2d, wspd10_kt2d, [5, 10, 15, 20, 25, 30], "viridis", wind_uv=(u10_2d, v10_2d)),
            "cape": render_overlay_png(lon2d, lat2d, cape2d, [500, 1000, 1500, 2000, 2500, 3500], "magma"),
            "rh_700": render_overlay_png(lon2d, lat2d, rh700_2d, [50, 60, 70, 80, 90, 95], "YlGnBu", extend="neither"),
        }

        for layer_id, png_bytes in overlays.items():
            upload_bytes(sb, f"{storage_prefix}/{layer_id}_f{fh_str}.png", png_bytes, "image/png")

    # 2. Bulk upsert ke Supabase PostgreSQL
    print(f">>> Mengirim {len(all_point_rows)} baris point_forecasts & {len(all_sounding_rows)} baris sounding_profiles...")
    if all_point_rows:
        sb.table("point_forecasts").upsert(
            all_point_rows, on_conflict="run_id,station_code,valid_time_utc"
        ).execute()

    if all_sounding_rows:
        sb.table("sounding_profiles").upsert(
            all_sounding_rows, on_conflict="run_id,station_code,valid_time_utc,pressure_hpa"
        ).execute()

    # 3. Tandai run selesai
    sb.table("wrf_runs").update({"status": "completed"}).eq("id", run_id).execute()
    ds.close()
    print(">>> Post-processing selesai & sukses dipublikasikan ke Supabase!")


if __name__ == "__main__":
    main()