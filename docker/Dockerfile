FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive \
    WRF_VERSION=v4.8.1 \
    WPS_VERSION=v4.7.0 \
    NETCDF=/usr/local/netcdf \
    NETCDF_classic=1 \
    WRF_DIR=/wrf/WRF \
    WPS_DIR=/wrf/WPS \
    WRF_RUN_DIR=/wrf/WRF/run \
    JASPERLIB=/wrf/WPS/grib2/lib \
    JASPERINC=/wrf/WPS/grib2/include

# 1. Install compiler, MPI, NetCDF, dan utilitas
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential gfortran m4 csh tcsh perl curl git ca-certificates \
    openmpi-bin libopenmpi-dev \
    libnetcdf-dev libnetcdff-dev netcdf-bin libhdf5-dev \
    zlib1g-dev libpng-dev \
    && rm -rf /var/lib/apt/lists/*

# 2. Satukan struktur path NetCDF agar dikenali skrip configure WRF/WPS
RUN mkdir -p /usr/local/netcdf \
    && ln -s /usr/include /usr/local/netcdf/include \
    && ln -s /usr/lib/x86_64-linux-gnu /usr/local/netcdf/lib

WORKDIR /wrf

# 3. Clone & Compile WRF v4 (dmpar GNU = opsi 34, basic nesting = 1)
RUN git clone --depth 1 --branch ${WRF_VERSION} --recurse-submodules \
      https://github.com/wrf-model/WRF.git /wrf/WRF \
    && cd /wrf/WRF \
    && printf "34\n1\n" | ./configure \
    && ./compile -j 4 em_real \
    && ls -lh main/real.exe main/wrf.exe

# 4. Clone & Compile WPS v4 (Linux x86_64 gfortran dmpar = opsi 3)
RUN git clone --depth 1 --branch ${WPS_VERSION} \
      https://github.com/wrf-model/WPS.git /wrf/WPS \
    && cd /wrf/WPS \
    && printf "3\n" | ./configure --build-grib2-libs \
    && ./compile \
    && ls -lh geogrid/src/geogrid.exe ungrib/src/ungrib.exe metgrid/src/metgrid.exe

WORKDIR /work
CMD ["/bin/bash"]