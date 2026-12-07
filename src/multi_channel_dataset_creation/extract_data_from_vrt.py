#!/usr/bin/env python3
"""
Cut a VRT onto the grid of each GeoTIFF in a folder.

Each output has that image's width, height, and bounding box (reprojected to
EPSG:25832). The pixel size on both axes is therefore the source image's pixel
size, including non-square pixels.

Example:

  python extract_data_from_vrt.py \\
    --vrt path/to/dsm.vrt path/to/dtm.vrt \\
    --images_folder path/to/images \\
    --images_txt path/to/2021all.txt \\
    --output_folder path/to/DSM path/to/DTM \\
    --workers 4

``--vrt`` and ``--output_folder`` are paired by order. Omit ``--images_txt``
to use every GeoTIFF. One text file is used for every VRT. Several text files
must be one per VRT, in the same order.
"""
from __future__ import annotations

import argparse
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import List, Optional, Sequence, Set, Tuple

# GDAL's default cache is 5% of the host RAM. A 32 GB PBS job on a large
# node then spends the whole limit on cache, and the float32 DSM/DTM frames
# (about 900 MB each) fail to allocate.
os.environ.setdefault("GDAL_CACHEMAX", "2048")

import numpy as np
import rasterio
from rasterio.crs import CRS
from rasterio.enums import Resampling
from rasterio.transform import from_bounds
from rasterio.vrt import WarpedVRT
from rasterio.warp import transform_bounds
from rasterio.windows import Window
from tqdm import tqdm

log = logging.getLogger("extract_data_from_vrt")

TARGET_CRS = "EPSG:25832"
_TARGET_CRS_OBJ = CRS.from_user_input(TARGET_CRS)
# One open dataset per worker thread. The national VRTs are expensive to parse,
# and a dataset must not be read from two threads at once.
_VRT_THREAD = threading.local()
# One strip stays near this size. A full 0.1 m oblique DSM frame is ~900 MB.
STRIP_BYTES = 32 * 1024 * 1024
Bbox = Tuple[float, float, float, float]


def setup_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    log.setLevel(logging.INFO)
    log.handlers.clear()
    log.addHandler(handler)


def list_geotiffs(folder: Path) -> List[Path]:
    """Every GeoTIFF under folder, in sorted order."""
    paths = sorted(folder.rglob("*.tif")) + sorted(folder.rglob("*.tiff"))
    unique: List[Path] = []
    seen = set()
    for path in paths:
        if path.is_file() and path not in seen:
            seen.add(path)
            unique.append(path)
    return unique


def read_image_names(images_txt: Path) -> Set[str]:
    """Filenames from a text file, one per line. Paths are reduced to the name."""
    if not images_txt.is_file():
        raise ValueError(f"--images_txt does not exist: {images_txt}")
    names: Set[str] = set()
    for line in images_txt.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text:
            continue
        names.add(Path(text).name)
    if not names:
        raise ValueError(f"--images_txt is empty: {images_txt}")
    return names


def image_footprint(path: Path) -> dict:
    """Read bbox, resolution, and size. Bounds are reprojected to EPSG:25832.

    ``width`` and ``height`` are the source pixel counts. Together with
    ``bbox`` they are the output grid, so both pixel sizes are kept.
    """
    with rasterio.open(path) as src:
        if src.crs is None:
            raise ValueError(f"{path} has no CRS")
        left, bottom, right, top = src.bounds
        if str(src.crs) != TARGET_CRS:
            left, bottom, right, top = transform_bounds(
                src.crs, TARGET_CRS, left, bottom, right, top, densify_pts=21
            )
        res_x = float(abs(src.res[0]))
        res_y = float(abs(src.res[1]))
        if abs(res_x - res_y) > 1e-6 * max(res_x, res_y):
            log.warning(
                "%s has non-square pixels (%.6f x %.6f); both sizes are kept",
                path.name,
                res_x,
                res_y,
            )
        return {
            "name": path.name,
            "bbox": (float(left), float(bottom), float(right), float(top)),
            "resolution": res_x,
            "width": int(src.width),
            "height": int(src.height),
        }


def geotiff_profile(width: int, height: int, bbox: Bbox, count: int, dtype: str) -> dict:
    xmin, ymin, xmax, ymax = bbox
    profile = {
        "driver": "GTiff",
        "height": height,
        "width": width,
        "count": count,
        "dtype": dtype,
        "crs": TARGET_CRS,
        "transform": from_bounds(xmin, ymin, xmax, ymax, width, height),
        "compress": "lzw",
    }
    # TIFF tiles must be multiples of 16 and no larger than the image.
    if width >= 16 and height >= 16:
        profile["tiled"] = True
        profile["blockxsize"] = max(16, (min(256, width) // 16) * 16)
        profile["blockysize"] = max(16, (min(256, height) // 16) * 16)
    return profile


def _configure_gdal_for_vrt() -> None:
    """Avoid a directory listing for every source file inside a large VRT."""
    os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
    os.environ.setdefault("GDAL_MAX_DATASET_POOL_SIZE", "512")


def _cached_vrt(path: Path):
    """Return this thread's open dataset for path, opening it on first use."""
    _configure_gdal_for_vrt()
    cache = getattr(_VRT_THREAD, "datasets", None)
    if cache is None:
        cache = {}
        _VRT_THREAD.datasets = cache
    key = str(path)
    dataset = cache.get(key)
    if dataset is None or dataset.closed:
        started = time.perf_counter()
        dataset = rasterio.open(path)
        log.info("Opened %s in %.1fs", path, time.perf_counter() - started)
        cache[key] = dataset
    return dataset


def _bounds_in_target_crs(src) -> Bbox:
    left, bottom, right, top = src.bounds
    if src.crs != _TARGET_CRS_OBJ:
        left, bottom, right, top = transform_bounds(src.crs, TARGET_CRS, left, bottom, right, top, densify_pts=21)
    return float(left), float(bottom), float(right), float(top)


def _strip_rows(width: int, count: int, itemsize: int) -> int:
    row_bytes = max(1, width * max(1, count) * max(1, itemsize))
    return max(16, min(512, STRIP_BYTES // row_bytes))


def _ensure_inside(src, job: dict) -> None:
    if src.crs is None:
        raise RuntimeError(f"{job['path']} has no CRS")
    src_bounds = _bounds_in_target_crs(src)
    xmin, ymin, xmax, ymax = job["bbox"]
    if xmin < src_bounds[0] or ymin < src_bounds[1] or xmax > src_bounds[2] or ymax > src_bounds[3]:
        raise RuntimeError(f"Footprint {job['bbox']} is not fully inside {job['path']} (bounds {src_bounds})")


def cut_vrt_group(jobs: Sequence[dict]) -> None:
    """Warp one window in row strips and write each job's bands.

    The window is ``bbox`` over ``width`` by ``height``, so the output pixel
    size matches the footprint. Strips keep a 12500 x 18000 float32 DSM/DTM
    frame from being allocated all at once (about 900 MB, times the number of
    worker threads).
    """
    job0 = jobs[0]
    src = _cached_vrt(Path(job0["path"]))
    _ensure_inside(src, job0)
    band_lists: List[Optional[List[int]]] = []
    merged: List[int] = []
    read_all = False
    for job in jobs:
        bands = job.get("bands")
        if not bands:
            read_all = True
            band_lists.append(None)
            continue
        selected = [int(band) for band in bands]
        band_lists.append(selected)
        for band in selected:
            if band not in merged:
                merged.append(band)
    indexes = None if read_all else merged
    width = int(job0["width"])
    height = int(job0["height"])
    xmin, ymin, xmax, ymax = job0["bbox"]
    with WarpedVRT(
        src,
        crs=TARGET_CRS,
        transform=from_bounds(xmin, ymin, xmax, ymax, width, height),
        width=width,
        height=height,
        resampling=Resampling[job0["resampling"]],
        warp_mem_limit=64,
    ) as warped:
        if indexes is None:
            index_groups: List[Optional[List[int]]] = [None] * len(jobs)
            counts = [warped.count] * len(jobs)
            read_count = warped.count
        else:
            positions = {band: index for index, band in enumerate(indexes)}
            index_groups = [[positions[band] for band in selected] for selected in band_lists]
            counts = [len(group) for group in index_groups]  # type: ignore[arg-type]
            read_count = len(indexes)
        dtype = warped.dtypes[0]
        strip_rows = _strip_rows(width, read_count, np.dtype(dtype).itemsize)
        datasets = []
        partials = []
        local_paths = []
        with tempfile.TemporaryDirectory(prefix="vrt_tile_") as tmp:
            try:
                for index, (job, count) in enumerate(zip(jobs, counts)):
                    out_path = Path(job["out_path"])
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    local_out = Path(tmp) / f"{index}_{out_path.parent.name}_{out_path.name}"
                    local_paths.append(local_out)
                    dataset = rasterio.open(
                        local_out,
                        "w",
                        **geotiff_profile(width, height, job["bbox"], count, dtype),
                    )
                    datasets.append(dataset)
                    partials.append(out_path.with_name(out_path.name + ".partial"))
                row0 = 0
                while row0 < height:
                    row_count = min(strip_rows, height - row0)
                    data = warped.read(indexes=indexes, window=Window(0, row0, width, row_count))
                    for dst, group in zip(datasets, index_groups):
                        piece = data if group is None else np.ascontiguousarray(data[group])
                        dst.write(piece, window=Window(0, row0, width, row_count))
                    row0 += row_count
            finally:
                for dst in datasets:
                    dst.close()
            for local_out, partial, job in zip(local_paths, partials, jobs):
                shutil.copyfile(local_out, partial)
                os.replace(partial, Path(job["out_path"]))


def select_geotiffs(folder: Path, names: Optional[Set[str]] = None) -> List[Path]:
    """GeoTIFFs under folder, optionally limited to filenames in ``names``."""
    paths = list_geotiffs(folder)
    if names is None:
        return paths
    selected = [path for path in paths if path.name in names]
    missing = sorted(names - {path.name for path in selected})
    if missing:
        log.warning(
            "%d names in --images_txt were not found under %s; first ones: %s",
            len(missing),
            folder,
            missing[:5],
        )
    return selected


def vrt_jobs(vrt_path: Path, footprints: Sequence[dict], output_folder: Path) -> List[dict]:
    """One job per footprint. Every band is written at the footprint's grid."""
    return [
        {
            "path": vrt_path,
            "bands": None,
            "resampling": "bilinear",
            "bbox": footprint["bbox"],
            "width": footprint["width"],
            "height": footprint["height"],
            "out_path": output_folder / footprint["name"],
        }
        for footprint in footprints
    ]


def load_footprints(folder: Path, images_txt: Optional[Path]) -> List[dict]:
    """Footprints for every GeoTIFF, or for the names listed in ``images_txt``."""
    names = read_image_names(images_txt) if images_txt is not None else None
    tif_paths = select_geotiffs(folder, names)
    if not tif_paths:
        source = images_txt if images_txt is not None else folder
        raise ValueError(f"No GeoTIFFs to cut for {source}")
    if names is not None:
        log.info("Selected %d images listed in %s", len(tif_paths), images_txt)
    return [image_footprint(path) for path in tif_paths]


def resolve_txts(n_vrts: int, images_txt: Optional[Sequence[Path]]) -> List[Optional[Path]]:
    """No list, one list for every VRT, or one list per VRT."""
    if not images_txt:
        return [None] * n_vrts
    if len(images_txt) == 1:
        return [images_txt[0]] * n_vrts
    if len(images_txt) != n_vrts:
        raise ValueError(
            f"--images_txt must be omitted, a single file, or one file per --vrt "
            f"({n_vrts} VRTs, {len(images_txt)} text files)"
        )
    return list(images_txt)


def run_vrt_jobs(jobs: Sequence[dict], workers: int, desc: str = "Cutting") -> List[str]:
    """Cut every job. Return error lines for the ones that failed."""
    failed: List[str] = []
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="vrt") as pool:
        futures = {pool.submit(cut_vrt_group, [job]): job for job in jobs}
        with tqdm(total=len(jobs), desc=desc, unit="tile") as pbar:
            for fut in as_completed(futures):
                job = futures[fut]
                try:
                    fut.result()
                except Exception as exc:  # noqa: BLE001
                    log.error("%s: %s", job["out_path"], exc)
                    failed.append(f"{job['out_path']}: {exc}")
                pbar.update(1)
    return failed


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--vrt",
        type=Path,
        nargs="+",
        required=True,
        help="VRTs to cut. Paired in order with --output_folder",
    )
    parser.add_argument(
        "--images_folder",
        type=Path,
        required=True,
        help="Folder of GeoTIFFs whose extent and pixel grid define each output",
    )
    parser.add_argument(
        "--images_txt",
        type=Path,
        nargs="+",
        default=None,
        help=(
            "Optional text files of image filenames, one name per line. "
            "Omit to use every GeoTIFF. One file is used for every VRT. "
            "Several files must be one per --vrt, in the same order"
        ),
    )
    parser.add_argument(
        "--output_folder",
        type=Path,
        nargs="+",
        required=True,
        help="Output folders, one per --vrt, in the same order",
    )
    parser.add_argument("--workers", type=int, default=1, help="Parallel cuts (default: 1)")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    setup_logging()
    if args.workers < 1:
        log.error("--workers must be >= 1")
        return 1
    if len(args.vrt) != len(args.output_folder):
        log.error(
            "--vrt and --output_folder must have the same number of paths (%d VRTs, %d folders)",
            len(args.vrt),
            len(args.output_folder),
        )
        return 1
    try:
        txts = resolve_txts(len(args.vrt), args.images_txt)
    except ValueError as exc:
        log.error("%s", exc)
        return 1
    for vrt_path in args.vrt:
        if not vrt_path.is_file():
            log.error("--vrt does not exist: %s", vrt_path)
            return 1
    if not args.images_folder.is_dir():
        log.error("--images_folder is not a folder: %s", args.images_folder)
        return 1

    shared = all(txt == txts[0] for txt in txts)
    try:
        if shared:
            loaded = [load_footprints(args.images_folder, txts[0])] * len(txts)
        else:
            loaded = [load_footprints(args.images_folder, images_txt) for images_txt in txts]
    except Exception as exc:  # noqa: BLE001
        log.error("%s", exc)
        return 1

    failed: List[str] = []
    n_jobs = 0
    for vrt_path, output_folder, footprints in zip(args.vrt, args.output_folder, loaded):
        output_folder.mkdir(parents=True, exist_ok=True)
        log.info("Cutting %s into %s (%d images)", vrt_path, output_folder, len(footprints))
        jobs = vrt_jobs(vrt_path, footprints, output_folder)
        n_jobs += len(jobs)
        failed.extend(run_vrt_jobs(jobs, args.workers, desc=vrt_path.name))
    log.info("Finished: wrote=%d, failed=%d", n_jobs - len(failed), len(failed))
    if failed:
        log.error("Failed cuts:")
        for line in failed:
            log.error("  %s", line)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
