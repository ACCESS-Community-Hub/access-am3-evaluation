#!/usr/bin/env python3
"""Plot n96 soil-moisture level time series on one panel."""

from __future__ import annotations

import glob
import os
import time
from pathlib import Path

import matplotlib.dates as mdates
import matplotlib.lines as mlines
import matplotlib.pyplot as plt
import numpy as np
import xarray as xr

N96_DIR = "/g/data/av17/access-nri/AM3/evaluation_experiments/cci_esa/n96e_long"
GIT_DIR = "/home/561/mjl561/git/access-am3-evaluation"
FILE_GLOB = "*pc*.nc"
DASK_CHUNKS = {"time_0": 24}
STASH_ID = "m01s08i223"
LONG_NAME_MATCH = "SOIL MOISTURE"
REGION_NAME = "Global"
SDATE = None  # Date string; None selects the start.
EDATE = None  # Date string; None selects the end.
NORMALISE_BY_FIRST_TIMESTEP = False
ADJUST_BY_LAYER_THICKNESS = True
WATER_DENSITY_KG_M3 = 1000.0

REGIONS: dict[str, dict[str, tuple[float, float] | None]] = {
    "Australia": {"lat": (-45.0, -10.0), "lon": (110.0, 155.0)},
    "Europe": {"lat": (35.0, 70.0), "lon": (-10.0, 40.0)},
    "Global": {"lat": None, "lon": None},
}
SCRIPT_NAME = f"{GIT_DIR}/notebooks/sandbox-python/plot_soil_moisture_layer_timeseries_n96.py"
OUTPUT_FIG_TEMPLATE = f"{GIT_DIR}/notebooks/sandbox-python/plots/soil_moisture_layer_timeseries_n96_{REGION_NAME}_longrun.jpg"

def find_matching_files(base_dir: str) -> list[str]:
    base_path = Path(base_dir)
    matches = glob.glob(str(base_path / FILE_GLOB))
    matches.extend(glob.glob(str(base_path / "*" / FILE_GLOB)))

    start_year = int(str(SDATE)[:4]) if SDATE is not None else None
    end_year = int(str(EDATE)[:4]) if EDATE is not None else None
    if start_year is not None and end_year is not None and start_year > end_year:
        raise ValueError(f"SDATE {SDATE!r} is later than EDATE {EDATE!r}")

    filtered = []
    for match in matches:
        parent = Path(match).parent.name
        if not parent.isdigit():
            filtered.append(match)
            continue
        year = int(parent)
        if start_year is not None and year < start_year:
            continue
        if end_year is not None and year > end_year:
            continue
        filtered.append(match)

    matches = sorted(set(filtered))
    if not matches:
        patterns = f"{base_path / FILE_GLOB} or {base_path / '*' / FILE_GLOB}"
        raise FileNotFoundError(
            f"No files match {patterns} for SDATE={SDATE!r}, EDATE={EDATE!r}"
        )
    return matches


def find_soil_moisture_var(ds: xr.Dataset) -> str:
    if STASH_ID in ds.data_vars:
        return STASH_ID

    for name, var in ds.data_vars.items():
        long_name = str(var.attrs.get("long_name", "")).upper()
        if LONG_NAME_MATCH in long_name:
            return name

    raise KeyError(
        "Soil moisture variable not found. "
        "Expected m01s08i223 or a long_name containing 'SOIL MOISTURE'."
    )


def find_time_dim(da: xr.DataArray) -> str:
    for dim in da.dims:
        coord = da.coords.get(dim)
        if coord is not None:
            axis = str(coord.attrs.get("axis", "")).upper()
            standard_name = str(coord.attrs.get("standard_name", "")).lower()
            if axis == "T" or standard_name == "time":
                return dim
        dim_lower = dim.lower()
        if "time" in dim_lower or dim_lower == "t":
            return dim
    raise KeyError(f"No time dimension found in {da.dims}")


def find_vertical_dim(da: xr.DataArray, time_dim: str) -> str:
    horizontal = {"lat", "latitude", "lon", "longitude", "x", "y"}

    for dim in da.dims:
        if dim == time_dim:
            continue
        coord = da.coords.get(dim)
        if coord is None:
            continue
        axis = str(coord.attrs.get("axis", "")).upper()
        standard_name = str(coord.attrs.get("standard_name", "")).lower()
        if axis == "Z" or standard_name in {"depth", "altitude", "height"}:
            return dim

    for dim in da.dims:
        if dim == time_dim:
            continue
        coord = da.coords.get(dim)
        axis = str(coord.attrs.get("axis", "")).upper() if coord is not None else ""
        standard_name = (
            str(coord.attrs.get("standard_name", "")).lower() if coord is not None else ""
        )
        if dim.lower() in horizontal or axis in {"X", "Y", "T"}:
            continue
        if standard_name in {"time", "latitude", "longitude"}:
            continue
        if da.sizes.get(dim, 1) > 1:
            return dim
    raise KeyError(f"No vertical level dimension found in {da.dims}")


def mean_over_horizontal(da: xr.DataArray, time_dim: str, z_dim: str) -> xr.DataArray:
    horizontal_dims = [d for d in da.dims if d not in {time_dim, z_dim}]
    if not horizontal_dims:
        return da

    lat_dim = next((d for d in horizontal_dims if d.lower() in {"lat", "latitude", "y"}), None)
    if lat_dim is not None and lat_dim in da.coords:
        weights = np.cos(np.deg2rad(da[lat_dim]))
        return da.weighted(weights).mean(dim=horizontal_dims)

    return da.mean(dim=horizontal_dims)


def normalise_by_first_timestep(da: xr.DataArray, time_dim: str) -> xr.DataArray:
    first_timestep = da.isel({time_dim: 0})
    return xr.where(first_timestep != 0, da / first_timestep, np.nan)


def _infer_length_scale_to_metres(units: str) -> float:
    units_l = units.strip().lower()
    if units_l in {"m", "meter", "metre", "meters", "metres"}:
        return 1.0
    if units_l in {"cm", "centimeter", "centimetre", "centimeters", "centimetres"}:
        return 0.01
    if units_l in {"mm", "millimeter", "millimetre", "millimeters", "millimetres"}:
        return 0.001
    if units_l in {"km", "kilometer", "kilometre", "kilometers", "kilometres"}:
        return 1000.0
    print(f"  warning: unrecognized vertical units '{units}'; assuming metres")
    return 1.0


def infer_layer_thickness_m(da: xr.DataArray, z_dim: str) -> xr.DataArray:
    z_coord = da.coords.get(z_dim)
    if z_coord is None:
        raise KeyError(f"Missing vertical coordinate for dimension {z_dim!r}")

    z_units = str(z_coord.attrs.get("units", "m"))
    z_scale = _infer_length_scale_to_metres(z_units)

    bounds_name = str(z_coord.attrs.get("bounds", ""))
    if bounds_name and bounds_name in da.coords:
        bounds = da.coords[bounds_name]
        bound_dims = [d for d in bounds.dims if d != z_dim]
        if len(bound_dims) == 1 and bounds.sizes.get(bound_dims[0], 0) == 2:
            lower = bounds.isel({bound_dims[0]: 0})
            upper = bounds.isel({bound_dims[0]: 1})
            thickness = np.abs((upper - lower) * z_scale)
            return thickness.rename("layer_thickness_m")

    z_vals = np.asarray(z_coord.values, dtype=float)
    if z_vals.ndim != 1 or z_vals.size < 2:
        raise ValueError(
            "Need at least two vertical coordinate values to infer layer thickness "
            f"for dimension {z_dim!r}."
        )
    if np.any(~np.isfinite(z_vals)):
        raise ValueError(f"Vertical coordinate {z_dim!r} contains non-finite values")

    interfaces = np.empty(z_vals.size + 1, dtype=float)
    interfaces[1:-1] = 0.5 * (z_vals[:-1] + z_vals[1:])
    interfaces[0] = z_vals[0] - 0.5 * (z_vals[1] - z_vals[0])
    interfaces[-1] = z_vals[-1] + 0.5 * (z_vals[-1] - z_vals[-2])
    thickness_vals = np.abs(np.diff(interfaces)) * z_scale

    return xr.DataArray(
        thickness_vals,
        coords={z_dim: z_coord},
        dims=(z_dim,),
        name="layer_thickness_m",
    )


def convert_to_layer_thickness_adjusted(da: xr.DataArray, z_dim: str) -> xr.DataArray:
    thickness_m = infer_layer_thickness_m(da, z_dim)
    units = str(da.attrs.get("units", "")).replace(" ", "").lower()
    # If source is water mass per area, convert to depth-equivalent fraction.
    if "kgm-2" in units or "kg/m2" in units:
        return xr.where(thickness_m != 0, da / (WATER_DENSITY_KG_M3 * thickness_m), np.nan)
    return xr.where(thickness_m != 0, da / thickness_m, np.nan)


def find_coord_name(da: xr.DataArray, names: tuple[str, ...]) -> str | None:
    return next((name for name in names if name in da.coords), None)


def get_region_bounds(region_name: str) -> tuple[tuple[float, float] | None, tuple[float, float] | None]:
    if region_name not in REGIONS:
        available = ", ".join(sorted(REGIONS))
        raise KeyError(f"Unknown REGION_NAME={region_name!r}. Available regions: {available}")

    region = REGIONS[region_name]
    return region["lat"], region["lon"]


def subset_lon_lat(
    da: xr.DataArray,
    lat_range: tuple[float, float] | None,
    lon_range: tuple[float, float] | None,
) -> xr.DataArray:
    if lat_range is None and lon_range is None:
        return da

    lat_name = find_coord_name(da, ("lat", "latitude", "y"))
    lon_name = find_coord_name(da, ("lon", "longitude", "x"))

    subset = da

    if lat_name is not None and lat_range is not None:
        lat_values = subset[lat_name]
        lat0 = float(lat_values.isel({lat_name: 0}).values)
        latn = float(lat_values.isel({lat_name: -1}).values)
        lat_min, lat_max = sorted(lat_range)
        lat_slice = slice(lat_min, lat_max) if lat0 <= latn else slice(lat_max, lat_min)
        subset = subset.sel({lat_name: lat_slice})

    if lon_name is not None and lon_range is not None:
        lon_min, lon_max = lon_range
        lon_min = lon_min % 360.0
        lon_max = lon_max % 360.0

        lon_360 = subset[lon_name] % 360.0
        if lon_min <= lon_max:
            lon_mask = (lon_360 >= lon_min) & (lon_360 <= lon_max)
        else:
            lon_mask = (lon_360 >= lon_min) | (lon_360 <= lon_max)
        subset = subset.where(lon_mask, drop=True)

    if subset.size == 0:
        raise ValueError(
            "Regional subset is empty. "
            f"Check lat/lon bounds: lat={lat_range}, lon={lon_range}."
        )

    return subset


def subset_time_range(da: xr.DataArray, time_dim: str) -> xr.DataArray:
    if SDATE is None and EDATE is None:
        return da

    t_slice = slice(SDATE, EDATE)
    subset = da.sel({time_dim: t_slice})
    if subset.sizes.get(time_dim, 0) == 0:
        raise ValueError(
            f"No data in requested time range for file chunk: sdate={SDATE!r}, edate={EDATE!r}."
        )
    return subset


def load_soil_moisture_timeseries_from_file(
    file_path: str,
    lat_range: tuple[float, float] | None,
    lon_range: tuple[float, float] | None,
) -> tuple[xr.DataArray, str, str, str]:
    print(f"  reading file: {Path(file_path).name}")
    with xr.open_dataset(file_path, chunks=DASK_CHUNKS) as ds:
        var_name = find_soil_moisture_var(ds)
        da = subset_lon_lat(ds[var_name], lat_range, lon_range)

        time_dim = find_time_dim(da)
        da = subset_time_range(da, time_dim)
        z_dim = find_vertical_dim(da, time_dim)
        # Keep reductions lazy and only realize the compact (time, level) result.
        print(
            f"  reducing variable={var_name} over horizontal dims "
            f"(time_dim={time_dim}, z_dim={z_dim})"
        )
        ts = mean_over_horizontal(da, time_dim, z_dim)
        if ADJUST_BY_LAYER_THICKNESS:
            ts = convert_to_layer_thickness_adjusted(ts, z_dim)
        if NORMALISE_BY_FIRST_TIMESTEP:
            ts = normalise_by_first_timestep(ts, time_dim)
    print(f"  finished file: {Path(file_path).name}")

    return ts, var_name, z_dim, time_dim


def load_soil_moisture_timeseries(
    file_paths: list[str],
    lat_range: tuple[float, float] | None,
    lon_range: tuple[float, float] | None,
) -> tuple[xr.DataArray, str, str, str]:
    print(f"loading {len(file_paths)} files")
    reduced_timeseries: list[xr.DataArray] = []
    var_name: str | None = None
    z_dim: str | None = None
    time_dim: str | None = None

    for idx, file_path in enumerate(file_paths, start=1):
        print(f"[{idx}/{len(file_paths)}]")
        try:
            file_ts, file_var_name, file_z_dim, file_time_dim = load_soil_moisture_timeseries_from_file(
                file_path, lat_range, lon_range
            )
        except ValueError as exc:
            if "No data in requested time range" in str(exc):
                print(f"  skipping file outside date window: {Path(file_path).name}")
                continue
            raise

        if var_name is None:
            var_name = file_var_name
            z_dim = file_z_dim
            time_dim = file_time_dim
        else:
            if file_var_name != var_name or file_z_dim != z_dim or file_time_dim != time_dim:
                raise ValueError(
                    "Inconsistent file structure across soil-moisture inputs: "
                    f"{file_path} has var={file_var_name}, z_dim={file_z_dim}, time_dim={file_time_dim}; "
                    f"expected var={var_name}, z_dim={z_dim}, time_dim={time_dim}."
                )

        reduced_timeseries.append(file_ts)

    if not reduced_timeseries or var_name is None or z_dim is None or time_dim is None:
        raise ValueError("No soil-moisture time series were loaded from the provided files.")

    print("concatenating per-file time series")
    ts = xr.concat(reduced_timeseries, dim=time_dim).sortby(time_dim).compute()
    print("finished concatenation")

    return ts, var_name, z_dim, time_dim


def main() -> None:
    print("starting n96 soil moisture layer time series plot")
    print(f"date window: sdate={SDATE!r}, edate={EDATE!r}")
    region_lat_range, region_lon_range = get_region_bounds(REGION_NAME)
    print(f"region: {REGION_NAME} | lat={region_lat_range} | lon={region_lon_range}")

    print("finding n96 files")
    n96_files = find_matching_files(N96_DIR)
    print(f"found n96 files: {len(n96_files)}")

    print("loading and reducing n96")
    n96_ts, n96_var, n96_z_dim, n96_t_dim = load_soil_moisture_timeseries(
        n96_files, region_lat_range, region_lon_range
    )

    n_levels = n96_ts.sizes[n96_z_dim]
    level_colors = plt.get_cmap("viridis", n_levels)

    print("building figure")
    fig, ax = plt.subplots(1, 1, figsize=(13, 6), constrained_layout=True)

    for i in range(n_levels):
        color = level_colors(i)
        ax.plot(
            n96_ts[n96_t_dim],
            n96_ts.isel({n96_z_dim: i}),
            color=color,
            linestyle="-",
            linewidth=1.0,
        )

    if region_lat_range is None and region_lon_range is None:
        region_label = f"{REGION_NAME} (full domain)"
    else:
        region_label = (
            f"{REGION_NAME}: {region_lat_range[0]} to {region_lat_range[1]} deg lat, "
            f"{region_lon_range[0]} to {region_lon_range[1]} deg lon"
        )

    title_prefix = "Soil moisture"
    if ADJUST_BY_LAYER_THICKNESS:
        title_prefix = "Layer-thickness-adjusted soil moisture"
    if NORMALISE_BY_FIRST_TIMESTEP:
        title_prefix = f"Normalised {title_prefix.lower()}"
    ax.set_title(f"{title_prefix} time series by level ({region_label})")
    ax.set_xlabel("time")
    y_label = "soil moisture"
    if ADJUST_BY_LAYER_THICKNESS:
        y_label = "layer-thickness-adjusted soil moisture"
    if NORMALISE_BY_FIRST_TIMESTEP:
        y_label = f"normalised {y_label}"
    ax.set_ylabel(y_label)
    ax.set_ylim(bottom=0)
    ax.xaxis.set_major_locator(mdates.YearLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    plt.setp(ax.get_xticklabels(), rotation=30, ha="right")
    ax.grid(alpha=0.3)

    source_handle = [
        mlines.Line2D([], [], color="black", linestyle="-", label="n96"),
    ]
    source_legend = ax.legend(handles=source_handle, loc="upper left", title="resolution")
    ax.add_artist(source_legend)

    level_handles = [
        mlines.Line2D([], [], color=level_colors(i), linestyle="-", label=f"level {i + 1}")
        for i in range(n_levels)
    ]
    ax.legend(handles=level_handles, loc="upper right", title="soil level")

    panel_text = (
        f"region: {REGION_NAME} lat={region_lat_range}, lon={region_lon_range}; "
        f"thickness_adjusted={ADJUST_BY_LAYER_THICKNESS}; "
        f"normalised={NORMALISE_BY_FIRST_TIMESTEP}; "
        f"n96: {Path(n96_files[0]).name} | {n96_var}"
    )
    ax.text(
        0.01,
        -0.16,
        panel_text,
        transform=ax.transAxes,
        ha="left",
        va="top",
        fontsize=8,
    )

    plot_user = os.environ.get("USER", "unknown")
    fig.text(
        0.01,
        0.01,
        f"{SCRIPT_NAME} | user: {plot_user}",
        ha="left",
        va="bottom",
        fontsize=7,
        alpha=0.8,
    )

    region_tag = REGION_NAME.lower().replace(" ", "_")
    output_path = Path(OUTPUT_FIG_TEMPLATE.format(region=region_tag))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"saving figure: {output_path}")
    plt.savefig(output_path, dpi=300, bbox_inches="tight", format="jpg")
    plt.close(fig)

    print("n96 files:", len(n96_files))
    print("n96 variable:", n96_var)
    print("saved figure:", output_path)

def init_dask_setup():

    from dask_setup import setup_dask_client
    client, cluster, dask_tmp = setup_dask_client(workload_type="mixed")
    print(client)

    return

def init_dask_client():
    from dask.distributed import Client, get_client

    try:
        client = get_client()
        print(client)
        return
    except ValueError:
        pass

    pbs_ncpus = os.environ.get("PBS_NCPUS")
    pbs_jobfs = os.environ.get("PBS_JOBFS")

    if pbs_ncpus and pbs_jobfs:
        n_workers = int(pbs_ncpus)
        local_directory = os.path.join(pbs_jobfs, "dask-worker-space")
        client = Client(
            n_workers=n_workers,
            threads_per_worker=1,
            local_directory=local_directory,
        )
    else:
        # Interactive fallback (e.g., IPython outside PBS).
        client = Client()

    print(client)

    return


if __name__ == "__main__":
    tic = time.perf_counter()
    try:
        # print("load dask")
        # init_dask_client()
        # init_dask_setup()
        main()
    finally:
        toc = time.perf_counter()
        print(f"elapsed time: {toc - tic:.1f} seconds")
