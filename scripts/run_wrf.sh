#!/usr/bin/env bash
set -euo pipefail

# Hindari crash stack overflow saat menjalankan real.exe / wrf.exe
ulimit -s unlimited || true

# ==============================================================================
# KONFIGURASI PATH DI DALAM DOCKER
# ==============================================================================
WPS_DIR="${WPS_DIR:-/wrf/WPS}"
WRF_RUN_DIR="${WRF_RUN_DIR:-/wrf/WRF/run}"
WORK_DIR="/work"
GFS_DIR="/tmp/gfs_data"
OUTPUT_DIR="${WORK_DIR}/output"

INIT_CYCLE="${INIT_CYCLE:-auto}"
FORECAST_HOURS=36
NP="$(nproc)"

# ==============================================================================
# 1. DETEKSI OTOMATIS TANGGAL & CYCLE GFS (SKEMA SPIN-UP 12 JAM: +12J S/D +36J)
# ==============================================================================
NOW_EPOCH=$(date -u +%s)
CUR_UTC_MIN=$(( 10#$(date -u -d "@${NOW_EPOCH}" +%H) * 60 + 10#$(date -u -d "@${NOW_EPOCH}" +%M) ))

if [[ "${INIT_CYCLE}" == "auto" || -z "${INIT_CYCLE}" ]]; then
    if (( CUR_UTC_MIN >= 1260 )); then
        # >= 21:00 UTC (05:00 WITA) -> pakai GFS 12Z hari ini (tayang 00Z H+1 s/d 00Z H+2)
        TARGET_EPOCH="${NOW_EPOCH}"
        INIT_CYCLE="12"
    elif (( CUR_UTC_MIN >= 900 )); then
        # 15:00 s/d 20:59 UTC (23:00 s/d 04:59 WITA) -> pakai GFS 06Z hari ini (tayang 18Z s/d 18Z H+1)
        TARGET_EPOCH="${NOW_EPOCH}"
        INIT_CYCLE="06"
    elif (( CUR_UTC_MIN >= 540 )); then
        # 09:00 s/d 14:59 UTC (17:00 s/d 22:59 WITA) -> pakai GFS 00Z hari ini (tayang 12Z s/d 12Z H+1)
        TARGET_EPOCH="${NOW_EPOCH}"
        INIT_CYCLE="00"
    elif (( CUR_UTC_MIN >= 180 )); then
        # 03:00 s/d 08:59 UTC (11:00 s/d 16:59 WITA) -> pakai GFS 18Z kemarin (tayang 06Z s/d 06Z H+1)
        TARGET_EPOCH=$(( NOW_EPOCH - 86400 ))
        INIT_CYCLE="18"
    else
        # 00:00 s/d 02:59 UTC (08:00 s/d 10:59 WITA) -> pakai GFS 12Z kemarin (tayang 00Z s/d 00Z H+1)
        TARGET_EPOCH=$(( NOW_EPOCH - 86400 ))
        INIT_CYCLE="12"
    fi
else
    # Pengaman jika user klik manual '00', '06', '12', atau '18' sebelum jam rilis NOAA (~+4 jam)
    if [[ "${INIT_CYCLE}" == "18" ]] && (( CUR_UTC_MIN < 1320 )); then
        TARGET_EPOCH=$(( NOW_EPOCH - 86400 ))
    elif [[ "${INIT_CYCLE}" == "12" ]] && (( CUR_UTC_MIN < 960 )); then
        TARGET_EPOCH=$(( NOW_EPOCH - 86400 ))
    elif [[ "${INIT_CYCLE}" == "06" ]] && (( CUR_UTC_MIN < 600 )); then
        TARGET_EPOCH=$(( NOW_EPOCH - 86400 ))
    elif [[ "${INIT_CYCLE}" == "00" ]] && (( CUR_UTC_MIN < 240 )); then
        TARGET_EPOCH=$(( NOW_EPOCH - 86400 ))
    else
        TARGET_EPOCH="${NOW_EPOCH}"
    fi
fi

START_Y=$(date -u -d "@${TARGET_EPOCH}" +%Y)
START_M=$(date -u -d "@${TARGET_EPOCH}" +%m)
START_D=$(date -u -d "@${TARGET_EPOCH}" +%d)
START_YMD="${START_Y}${START_M}${START_D}"

BASE_UTC="${START_Y}-${START_M}-${START_D} ${INIT_CYCLE}:00:00 UTC"
END_Y=$(date -u -d "${BASE_UTC} + ${FORECAST_HOURS} hours" +%Y)
END_M=$(date -u -d "${BASE_UTC} + ${FORECAST_HOURS} hours" +%m)
END_D=$(date -u -d "${BASE_UTC} + ${FORECAST_HOURS} hours" +%d)
END_H=$(date -u -d "${BASE_UTC} + ${FORECAST_HOURS} hours" +%H)

RUN_DAYS=$(( FORECAST_HOURS / 24 ))
RUN_REM_HOURS=$(( FORECAST_HOURS % 24 ))
FRAMES=$(( FORECAST_HOURS + 1 ))

START_STR="${START_Y}-${START_M}-${START_D}_${INIT_CYCLE}:00:00"
END_STR="${END_Y}-${END_M}-${END_D}_${END_H}:00:00"

echo ">>> Memulai run WRF Cycle ${INIT_CYCLE}Z: ${START_STR} hingga ${END_STR} (${FORECAST_HOURS} jam, ${NP} core)"

# ==============================================================================
# 2. DOWNLOAD GFS 0.25 DERAJAT (SUBSET KALIMANTAN VIA NOAA NOMADS)
# ==============================================================================
mkdir -p "${GFS_DIR}" "${OUTPUT_DIR}"
MAX_FH_STR=$(printf "%03d" "${FORECAST_HOURS}")
echo ">>> Mengunduh data GFS 0.25° (${START_YMD} ${INIT_CYCLE}Z, f000..f${MAX_FH_STR}) untuk Kalimantan..."

for fh in $(seq -w 0 3 "${FORECAST_HOURS}"); do
    FH3=$(printf "%03d" $((10#$fh)))
    FILE_NAME="gfs.t${INIT_CYCLE}z.pgrb2.0p25.f${FH3}"
    FILE_PATH="${GFS_DIR}/${FILE_NAME}"
    URL="https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl?file=${FILE_NAME}&all_lev=on&all_var=on&subregion=&leftlon=108&rightlon=126&toplat=8&bottomlat=-10&dir=%2Fgfs.${START_YMD}%2F${INIT_CYCLE}%2Fatmos"

    echo "    Download ${FILE_NAME}..."
    SUCCESS=0
    for attempt in $(seq 1 12); do
        if curl -fsSL --connect-timeout 20 --max-time 180 -o "${FILE_PATH}" "${URL}" \
           && [[ -s "${FILE_PATH}" ]] \
           && [[ "$(head -c 4 "${FILE_PATH}" | tr -d '\0')" == "GRIB" ]]; then
            SUCCESS=1
            break
        fi
        echo "    [Retry ${attempt}/12] ${FILE_NAME} belum tersedia di NOMADS, tunggu 30 detik..."
        rm -f "${FILE_PATH}"
        sleep 30
    done

    if (( SUCCESS == 0 )); then
        echo "=== ERROR: Gagal mengunduh file GRIB valid untuk ${FILE_NAME} setelah 12 percobaan ==="
        exit 1
    fi
    sleep 1
done

# ==============================================================================
# 3. SIAPKAN WPS (UPDATE TANGGAL NAMELIST.WPS & SALIN GEO_EM)
# ==============================================================================
cd "${WPS_DIR}"
rm -f FILE:* PFILE:* GRIBFILE.* met_em.d* geo_em.d*

cp "${WORK_DIR}/config/namelist.wps" ./namelist.wps
sed -i 's/\r$//' namelist.wps
printf "\n" >> namelist.wps

cp "${WORK_DIR}"/geogrid/geo_em.d*.nc ./

sed -i -E "s|^(\s*start_date\s*=).*|\1 '${START_STR}','${START_STR}','${START_STR}',|" namelist.wps
sed -i -E "s|^(\s*end_date\s*=).*|\1 '${END_STR}','${END_STR}','${END_STR}',|" namelist.wps

ln -sf ungrib/Variable_Tables/Vtable.GFS ./Vtable
./link_grib.csh "${GFS_DIR}/gfs.t${INIT_CYCLE}z.pgrb2.0p25.f*"

echo ">>> Menjalankan ungrib.exe..."
./ungrib.exe

# Hapus GRIB mentah agar ruang disk lega untuk simulasi 3 domain
rm -rf "${GFS_DIR}"

echo ">>> Menjalankan metgrid.exe..."
mpirun --allow-run-as-root -np "${NP}" ./metgrid.exe

FIRST_MET=$(ls -1 met_em.d01.*.nc | head -n 1)
MET_LEVELS=$(ncdump -h "${FIRST_MET}" | awk '/num_metgrid_levels =/ {val=$3} END {print val}')
echo ">>> Terdeteksi num_metgrid_levels = ${MET_LEVELS}"

# ==============================================================================
# 4. SIAPKAN WRF (UPDATE NAMELIST.INPUT, REAL.EXE, & WRF.EXE)
# ==============================================================================
cd "${WRF_RUN_DIR}"
rm -f met_em.d* wrfinput_d* wrfbdy_d* wrfout_d* rsl.*

ln -sf "${WPS_DIR}"/met_em.d*.nc ./
cp "${WORK_DIR}/config/namelist.input" ./namelist.input
sed -i 's/\r$//' namelist.input
printf "\n" >> namelist.input

sed -i -E "s|^(\s*run_days\s*=).*|\1 ${RUN_DAYS},|" namelist.input
sed -i -E "s|^(\s*run_hours\s*=).*|\1 ${RUN_REM_HOURS},|" namelist.input
sed -i -E "s|^(\s*start_year\s*=).*|\1 ${START_Y}, ${START_Y}, ${START_Y},|" namelist.input
sed -i -E "s|^(\s*start_month\s*=).*|\1 ${START_M}, ${START_M}, ${START_M},|" namelist.input
sed -i -E "s|^(\s*start_day\s*=).*|\1 ${START_D}, ${START_D}, ${START_D},|" namelist.input
sed -i -E "s|^(\s*start_hour\s*=).*|\1 ${INIT_CYCLE}, ${INIT_CYCLE}, ${INIT_CYCLE},|" namelist.input

sed -i -E "s|^(\s*end_year\s*=).*|\1 ${END_Y}, ${END_Y}, ${END_Y},|" namelist.input
sed -i -E "s|^(\s*end_month\s*=).*|\1 ${END_M}, ${END_M}, ${END_M},|" namelist.input
sed -i -E "s|^(\s*end_day\s*=).*|\1 ${END_D}, ${END_D}, ${END_D},|" namelist.input
sed -i -E "s|^(\s*end_hour\s*=).*|\1 ${END_H}, ${END_H}, ${END_H},|" namelist.input
sed -i -E "s|^(\s*frames_per_outfile\s*=).*|\1 ${FRAMES}, ${FRAMES}, ${FRAMES},|" namelist.input

if [[ -n "${MET_LEVELS}" ]]; then
    sed -i -E "s|^(\s*num_metgrid_levels\s*=).*|\1 ${MET_LEVELS},|" namelist.input
fi

echo ">>> Menjalankan real.exe..."
mpirun --allow-run-as-root -np "${NP}" ./real.exe || {
    echo "=== ERROR di real.exe (rsl.error.0000) ==="
    tail -n 60 rsl.error.0000 || true
    exit 1
}

# Bersihkan met_em WPS setelah wrfinput & wrfbdy terbentuk
rm -f "${WPS_DIR}"/met_em.d*.nc "${WPS_DIR}"/FILE:*

echo ">>> Menjalankan wrf.exe..."
mpirun --allow-run-as-root -np "${NP}" ./wrf.exe || {
    echo "=== ERROR di wrf.exe (rsl.error.0000) ==="
    tail -n 60 rsl.error.0000 || true
    exit 1
}

# ==============================================================================
# 5. PINDAHKAN OUTPUT UNTUK POST-PROCESSING
# ==============================================================================
mv wrfout_d* "${OUTPUT_DIR}/"
echo ">>> Selesai! File wrfout tersimpan di ${OUTPUT_DIR}:"
ls -lh "${OUTPUT_DIR}"/wrfout_d*
