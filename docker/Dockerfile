FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive \
    WRF_VERSION=v4.8.1 \
    WPS_VERSION=v4.7.0 \
    NETCDF=/usr/local/netcdf \
    NETCDF_classic=1 \
    WRF_DIR=/wrf/WRF \
    WPS_DIR=/wrf/WPS \
    WRF_RUN_DIR=/wrf/WRF/run \
    LD_LIBRARY_PATH=/usr/local/netcdf/lib \
    OMPI_ALLOW_RUN_AS_ROOT=1 \
    OMPI_ALLOW_RUN_AS_ROOT_CONFIRM=1 \
    OMPI_MCA_rmaps_base_oversubscribe=1

# 1. Install compiler, OpenMPI, NetCDF, dan kelengkapan penuh build GRIB2
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential gfortran m4 csh tcsh perl curl wget git ca-certificates \
    cmake autoconf automake libtool pkg-config unzip bzip2 xz-utils file \
    openmpi-bin libopenmpi-dev \
    libnetcdf-dev libnetcdff-dev netcdf-bin libhdf5-dev \
    zlib1g-dev libpng-dev libjpeg-dev \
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
    && ./compile -j "$(nproc)" em_real \
    && ls -lh main/real.exe main/wrf.exe

# 4. Clone & Compile WPS v4 (opsi 2 = gfortran dmpar saat pakai --build-grib2-libs)
RUN git clone --depth 1 --branch ${WPS_VERSION} --recurse-submodules \
      https://github.com/wrf-model/WPS.git /wrf/WPS \
    && cd /wrf/WPS \
    && printf "2\n" | ./configure --build-grib2-libs \
    && sed -i -E 's/-f90=\S+//g; s/-cc=\S+//g' configure.wps \
    && (grep -q "fallow-argument-mismatch" configure.wps || \
        sed -i -E 's/^(FFLAGS\s*=.*)/\1 -fallow-argument-mismatch -fallow-invalid-boz/; s/^(F77FLAGS\s*=.*)/\1 -fallow-argument-mismatch -fallow-invalid-boz/' configure.wps) \
    && grep -E "^(SFC|SCC|DM_FC|DM_CC)\s*=" configure.wps \
    && ./compile > compile_wps.log 2>&1 \
    && (ls -lh geogrid.exe ungrib.exe metgrid.exe || \
        (grep -iE "(error:|fatal|undefined reference|cannot find|No such file)" compile_wps.log | tail -n 40 && tail -n 80 compile_wps.log && exit 1)) \
    && find /wrf/WPS -name "*.so*" -exec dirname {} \; | sort -u > /etc/ld.so.conf.d/wps.conf \
    && ldconfig

WORKDIR /work
CMD ["/bin/bash"]