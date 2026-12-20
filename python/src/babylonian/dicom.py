"""DICOM image stack helpers for Babylonian 3D visualization.

Reads DICOM stacks (static or cine MRI) and produces ``image_stack3d``
primitives that can be rendered as textured planes in a BabylonJS scene,
with optional mesh clipping and contour overlays.

Requires ``pydicom`` and ``Pillow`` (``pip install pydicom pillow``).
"""

from __future__ import annotations

import base64
import io
import warnings
from pathlib import Path
from typing import Any, Optional, Sequence

import numpy as np


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _ensure_pydicom():
    try:
        import pydicom
        return pydicom
    except ImportError:
        raise ImportError(
            "pydicom is required for DICOM support. "
            "Install it with: pip install pydicom"
        )


def _ensure_pil():
    try:
        from PIL import Image
        return Image
    except ImportError:
        raise ImportError(
            "Pillow is required for DICOM image encoding. "
            "Install it with: pip install Pillow"
        )


def _apply_window(pixels: np.ndarray, center: float, width: float) -> np.ndarray:
    """Apply DICOM windowing to pixel data, returning 0-255 uint8."""
    low = center - width / 2
    high = center + width / 2
    out = np.clip((pixels - low) / (high - low) * 255, 0, 255)
    return out.astype(np.uint8)


def _pixels_to_base64_png(pixels_uint8: np.ndarray) -> str:
    """Encode a 2D uint8 array as a data-URI base64 PNG."""
    Image = _ensure_pil()
    img = Image.fromarray(pixels_uint8, mode="L")
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def _get_window_params(ds) -> tuple[float, float]:
    """Extract window center/width from a DICOM dataset, with fallback."""
    wc = getattr(ds, "WindowCenter", None)
    ww = getattr(ds, "WindowWidth", None)
    if wc is not None and ww is not None:
        # Could be a list for multi-window
        if hasattr(wc, "__len__"):
            wc = float(wc[0])
        else:
            wc = float(wc)
        if hasattr(ww, "__len__"):
            ww = float(ww[0])
        else:
            ww = float(ww)
        return wc, ww
    return None, None


def _sort_key_slice_position(ds, normal: np.ndarray) -> float:
    """Project ImagePositionPatient onto the stack normal for slice ordering."""
    ipp = np.array([float(x) for x in ds.ImagePositionPatient])
    return float(np.dot(ipp, normal))


def _is_multiframe(ds) -> bool:
    """Check if a DICOM dataset is an enhanced (multi-frame) image."""
    nf = getattr(ds, "NumberOfFrames", None)
    return nf is not None and int(nf) > 1


def _extract_frame_info(ds, frame_idx: int) -> dict[str, Any]:
    """Extract per-frame spatial metadata from PerFrameFunctionalGroupsSequence.

    Returns a dict with keys: position, row_direction, col_direction,
    pixel_spacing, trigger_time.
    """
    info: dict[str, Any] = {}

    pffgs = getattr(ds, "PerFrameFunctionalGroupsSequence", None)
    sffgs = getattr(ds, "SharedFunctionalGroupsSequence", None)

    frame_fg = pffgs[frame_idx] if pffgs and frame_idx < len(pffgs) else None
    shared_fg = sffgs[0] if sffgs and len(sffgs) > 0 else None

    # --- ImagePositionPatient / ImageOrientationPatient ---
    # Try per-frame PlanePositionSequence first, then shared
    def _get_plane_pos(fg):
        pps = getattr(fg, "PlanePositionSequence", None)
        if pps and len(pps) > 0:
            return getattr(pps[0], "ImagePositionPatient", None)
        return None

    def _get_plane_orient(fg):
        pos = getattr(fg, "PlaneOrientationSequence", None)
        if pos and len(pos) > 0:
            return getattr(pos[0], "ImageOrientationPatient", None)
        return None

    def _get_pixel_spacing(fg):
        pms = getattr(fg, "PixelMeasuresSequence", None)
        if pms and len(pms) > 0:
            return getattr(pms[0], "PixelSpacing", None)
        return None

    ipp = None
    iop = None
    ps = None

    if frame_fg:
        ipp = _get_plane_pos(frame_fg)
        iop = _get_plane_orient(frame_fg)
        ps = _get_pixel_spacing(frame_fg)
    if ipp is None and shared_fg:
        ipp = _get_plane_pos(shared_fg)
    if iop is None and shared_fg:
        iop = _get_plane_orient(shared_fg)
    if ps is None and shared_fg:
        ps = _get_pixel_spacing(shared_fg)
    # Fall back to top-level attributes
    if ipp is None:
        ipp = getattr(ds, "ImagePositionPatient", None)
    if iop is None:
        iop = getattr(ds, "ImageOrientationPatient", None)
    if ps is None:
        ps = getattr(ds, "PixelSpacing", None)

    if ipp is not None:
        info["position"] = [float(x) for x in ipp]
    if iop is not None:
        vals = [float(x) for x in iop]
        info["row_direction"] = vals[:3]
        info["col_direction"] = vals[3:]
    if ps is not None:
        info["pixel_spacing"] = [float(x) for x in ps]
    else:
        info["pixel_spacing"] = [1.0, 1.0]

    # --- Temporal info (TriggerTime / TemporalPositionIndex) ---
    trigger = None
    if frame_fg:
        cts = getattr(frame_fg, "CardiacTriggerSequence", None)
        if cts and len(cts) > 0:
            trigger = getattr(cts[0], "NominalCardiacTriggerDelayTime", None)
            if trigger is None:
                trigger = getattr(cts[0], "TriggerTime", None)
        if trigger is None:
            fcs = getattr(frame_fg, "FrameContentSequence", None)
            if fcs and len(fcs) > 0:
                trigger = getattr(fcs[0], "TemporalPositionIndex", None)
                if trigger is None:
                    # DimensionIndexValues can encode [phase, slice]
                    div = getattr(fcs[0], "DimensionIndexValues", None)
                    if div is not None and len(div) >= 1:
                        trigger = int(div[0])  # first index is usually temporal
    info["trigger_time"] = float(trigger) if trigger is not None else float(frame_idx)

    return info


def _expand_multiframe_datasets(datasets: list) -> list[dict[str, Any]]:
    """Expand multi-frame DICOMs into per-frame virtual dataset dicts.

    Each returned dict contains:
      - pixel_data: np.ndarray (2D, single frame)
      - position, row_direction, col_direction, pixel_spacing
      - trigger_time
      - rows, columns
      - rescale_slope, rescale_intercept
      - window_center, window_width
      - _source_ds: reference to the original pydicom dataset
    """
    frames: list[dict[str, Any]] = []

    for ds in datasets:
        if _is_multiframe(ds):
            n_frames = int(ds.NumberOfFrames)
            pix_all = ds.pixel_array  # shape (nframes, rows, cols) or (nframes, rows, cols, samples)
            if pix_all.ndim == 2:
                # Single frame despite NumberOfFrames — treat as classic
                pix_all = pix_all[np.newaxis, ...]

            rows = int(ds.Rows)
            cols = int(ds.Columns)

            # Get rescale from shared functional groups or top-level
            slope = 1.0
            intercept = 0.0
            sffgs = getattr(ds, "SharedFunctionalGroupsSequence", None)
            if sffgs and len(sffgs) > 0:
                pxvt = getattr(sffgs[0], "PixelValueTransformationSequence", None)
                if pxvt and len(pxvt) > 0:
                    slope = float(getattr(pxvt[0], "RescaleSlope", 1.0))
                    intercept = float(getattr(pxvt[0], "RescaleIntercept", 0.0))
            if slope == 1.0 and intercept == 0.0:
                slope = float(getattr(ds, "RescaleSlope", 1.0))
                intercept = float(getattr(ds, "RescaleIntercept", 0.0))

            wc_hdr, ww_hdr = _get_window_params(ds)

            for fi in range(n_frames):
                info = _extract_frame_info(ds, fi)
                pix_2d = pix_all[fi]
                if pix_2d.ndim == 3:
                    # Multi-sample (e.g. RGB) — take first channel or luminance
                    pix_2d = pix_2d[..., 0]

                # Per-frame rescale override
                pffgs = getattr(ds, "PerFrameFunctionalGroupsSequence", None)
                f_slope, f_intercept = slope, intercept
                if pffgs and fi < len(pffgs):
                    pxvt = getattr(pffgs[fi], "PixelValueTransformationSequence", None)
                    if pxvt and len(pxvt) > 0:
                        f_slope = float(getattr(pxvt[0], "RescaleSlope", slope))
                        f_intercept = float(getattr(pxvt[0], "RescaleIntercept", intercept))

                frame = {
                    "pixel_data": pix_2d,
                    "rows": rows,
                    "columns": cols,
                    "rescale_slope": f_slope,
                    "rescale_intercept": f_intercept,
                    "window_center": wc_hdr,
                    "window_width": ww_hdr,
                    "_source_ds": ds,
                    **info,
                }
                frames.append(frame)
        else:
            # Classic single-frame
            pix = ds.pixel_array
            if pix.ndim == 3:
                pix = pix[0] if pix.shape[0] == 1 else pix[..., 0]

            ipp = getattr(ds, "ImagePositionPatient", None)
            iop = getattr(ds, "ImageOrientationPatient", None)
            ps_attr = getattr(ds, "PixelSpacing", None)

            position = [float(x) for x in ipp] if ipp else [0, 0, 0]
            if iop:
                vals = [float(x) for x in iop]
                row_d, col_d = vals[:3], vals[3:]
            else:
                row_d, col_d = [1, 0, 0], [0, 1, 0]
            pixel_spacing = [float(x) for x in ps_attr] if ps_attr else [1.0, 1.0]

            trigger = None
            if hasattr(ds, "TriggerTime"):
                trigger = float(ds.TriggerTime)
            elif hasattr(ds, "TemporalPositionIndex"):
                trigger = float(ds.TemporalPositionIndex)
            elif hasattr(ds, "InstanceNumber"):
                trigger = float(ds.InstanceNumber)

            wc_hdr, ww_hdr = _get_window_params(ds)

            frames.append({
                "pixel_data": pix,
                "rows": int(ds.Rows),
                "columns": int(ds.Columns),
                "position": position,
                "row_direction": row_d,
                "col_direction": col_d,
                "pixel_spacing": pixel_spacing,
                "trigger_time": trigger if trigger is not None else 0.0,
                "rescale_slope": float(getattr(ds, "RescaleSlope", 1.0)),
                "rescale_intercept": float(getattr(ds, "RescaleIntercept", 0.0)),
                "window_center": wc_hdr,
                "window_width": ww_hdr,
                "_source_ds": ds,
            })

    return frames


# ---------------------------------------------------------------------------
# Series discovery
# ---------------------------------------------------------------------------

def list_dicom_series(
    study_dir: str | Path,
) -> list[dict[str, Any]]:
    """Scan a DICOM study directory and list all series found.

    Recurses into subdirectories, groups files by SeriesInstanceUID, and
    returns summary metadata for each series so the caller can pick which
    one to load.

    Parameters
    ----------
    study_dir : str or Path
        Study-level directory (may contain subdirectories per series).

    Returns
    -------
    list of dict
        One dict per series with keys: ``series_uid``, ``series_number``,
        ``series_description``, ``modality``, ``num_files``,
        ``num_slices`` (unique positions), ``num_phases`` (files per position),
        ``rows``, ``columns``, ``files`` (list of Path objects).
    """
    pydicom = _ensure_pydicom()
    study_dir = Path(study_dir)

    # Collect all DICOM files recursively
    all_files: list[Path] = []
    for p in sorted(study_dir.rglob("*")):
        if p.is_file() and not p.name.startswith(".") and p.name != "DICOMDIR":
            all_files.append(p)

    # Group by SeriesInstanceUID
    from collections import defaultdict
    series_map: dict[str, list] = defaultdict(list)
    series_meta: dict[str, dict] = {}

    for f in all_files:
        try:
            ds = pydicom.dcmread(str(f), stop_before_pixels=True)
        except Exception:
            continue
        uid = getattr(ds, "SeriesInstanceUID", None)
        if uid is None:
            continue
        series_map[uid].append(f)
        if uid not in series_meta:
            series_meta[uid] = {
                "series_uid": str(uid),
                "series_number": getattr(ds, "SeriesNumber", None),
                "series_description": getattr(ds, "SeriesDescription", ""),
                "modality": getattr(ds, "Modality", ""),
                "rows": getattr(ds, "Rows", None),
                "columns": getattr(ds, "Columns", None),
            }

    # Count slices and phases per series (multi-frame aware)
    result = []
    for uid, files in series_map.items():
        meta = series_meta[uid]
        positions = set()
        total_frames = 0
        for f in files:
            try:
                ds = pydicom.dcmread(str(f), stop_before_pixels=True)
                nf = int(getattr(ds, "NumberOfFrames", 1))
                total_frames += nf

                if nf > 1:
                    # Multi-frame: extract per-frame positions
                    pffgs = getattr(ds, "PerFrameFunctionalGroupsSequence", None)
                    if pffgs:
                        for fg in pffgs:
                            pps = getattr(fg, "PlanePositionSequence", None)
                            if pps and len(pps) > 0:
                                fipp = getattr(pps[0], "ImagePositionPatient", None)
                                if fipp:
                                    positions.add(tuple(round(float(x), 2) for x in fipp))
                    if not positions:
                        # Fallback: top-level IPP (all frames same position)
                        ipp = getattr(ds, "ImagePositionPatient", None)
                        if ipp:
                            positions.add(tuple(round(float(x), 2) for x in ipp))
                else:
                    ipp = getattr(ds, "ImagePositionPatient", None)
                    if ipp is not None:
                        positions.add(tuple(round(float(x), 2) for x in ipp))
            except Exception:
                continue

        n_slices = max(len(positions), 1)
        n_phases = max(total_frames // n_slices, 1)
        meta["num_files"] = len(files)
        meta["num_frames"] = total_frames
        meta["num_slices"] = n_slices
        meta["num_phases"] = n_phases
        meta["files"] = sorted(files)
        result.append(meta)

    result.sort(key=lambda s: (s["series_number"] or 0))
    return result


def find_cine_series(
    study_dir: str | Path,
    *,
    description_pattern: str | None = None,
) -> Path:
    """Auto-detect the short-axis cine series in a study directory.

    Scans all series and picks the one most likely to be a SA cine stack
    based on heuristics: multiple slices, multiple phases, and keywords
    in the series description.

    Parameters
    ----------
    study_dir : str or Path
        Study-level directory.
    description_pattern : str, optional
        Regex pattern to match against SeriesDescription.  Defaults to a
        built-in pattern that matches common SA cine naming conventions.

    Returns
    -------
    Path
        Directory containing the selected series' DICOM files.

    Raises
    ------
    FileNotFoundError
        If no suitable cine series is found.
    """
    import re

    all_series = list_dicom_series(study_dir)
    if not all_series:
        raise FileNotFoundError(f"No DICOM series found in {study_dir}")

    if description_pattern is None:
        description_pattern = r"(?i)(sa\b|short.?ax|cine|ssfp|trufi|btfe)"

    pat = re.compile(description_pattern)

    # Score each series
    candidates = []
    for s in all_series:
        score = 0
        desc = s["series_description"] or ""
        if pat.search(desc):
            score += 10
        # Multi-slice (>= 3 slices) is likely a stack, not a single-slice cine
        if s["num_slices"] >= 3:
            score += 5
        # Multi-phase is likely cine
        if s["num_phases"] >= 5:
            score += 5
        # Prefer series with more data
        score += min(s["num_files"] / 100, 3)
        candidates.append((score, s))

    candidates.sort(key=lambda x: -x[0])
    best_score, best = candidates[0]

    if best_score < 5:
        descriptions = "\n".join(
            f"  [{s['series_number']}] {s['series_description']} "
            f"({s['num_slices']} slices x {s['num_phases']} phases, "
            f"{s['num_files']} files)"
            for s in all_series
        )
        raise FileNotFoundError(
            f"Could not auto-detect a cine series in {study_dir}. "
            f"Available series:\n{descriptions}\n\n"
            f"Pass the series directory explicitly, or use "
            f"description_pattern= to match your naming convention."
        )

    # Return the directory containing the series files
    # (if files span multiple dirs, return common parent)
    dirs = set(f.parent for f in best["files"])
    if len(dirs) == 1:
        return dirs.pop()
    else:
        # Files scattered — return study_dir and let read_dicom_stack
        # filter by series UID
        return Path(study_dir)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def read_dicom_stack(
    dicom_dir: str | Path,
    *,
    window_center: float | None = None,
    window_width: float | None = None,
) -> dict[str, Any]:
    """Read a DICOM directory and return structured metadata + base64 images.

    Handles both static stacks (one phase) and cine MRI (multiple phases per
    slice location).  Files are grouped by slice position and sorted along
    the stack normal axis.

    Parameters
    ----------
    dicom_dir : str or Path
        Directory containing ``.dcm`` files.
    window_center, window_width : float, optional
        Override windowing.  If *None*, values are read from the DICOM header
        of the first file.

    Returns
    -------
    dict
        Keys: ``slices`` (list of per-slice dicts with spatial metadata and
        ``images`` list of base64 PNGs), ``num_phases``, ``num_slices``.
    """
    pydicom = _ensure_pydicom()
    dicom_dir = Path(dicom_dir)

    # Look for DICOM files directly in the directory
    dcm_files = sorted(dicom_dir.glob("*.dcm"))
    if not dcm_files:
        # Try without extension filter (some DICOMs have no extension)
        dcm_files = sorted(
            p for p in dicom_dir.iterdir()
            if p.is_file() and not p.name.startswith(".")
            and p.name != "DICOMDIR"
        )

    # If no flat files found, this might be a study-level directory with
    # subdirectories per series.  Try auto-detecting the cine series.
    if not dcm_files:
        try:
            series_dir = find_cine_series(dicom_dir)
            dcm_files = sorted(
                p for p in series_dir.iterdir()
                if p.is_file() and not p.name.startswith(".")
            )
        except FileNotFoundError:
            pass

    if not dcm_files:
        raise FileNotFoundError(f"No DICOM files found in {dicom_dir}")

    # Read all datasets
    datasets = []
    for f in dcm_files:
        try:
            ds = pydicom.dcmread(str(f))
            if hasattr(ds, "pixel_array"):
                datasets.append(ds)
        except Exception:
            continue
    if not datasets:
        raise ValueError(f"No readable DICOM image files found in {dicom_dir}")

    # --- Expand multi-frame DICOMs into per-frame records ---
    frames = _expand_multiframe_datasets(datasets)
    if not frames:
        raise ValueError(f"No image frames extracted from {dicom_dir}")

    # Determine stack normal from the first frame's orientation
    f0 = frames[0]
    row_dir = np.array(f0.get("row_direction", [1, 0, 0]))
    col_dir = np.array(f0.get("col_direction", [0, 1, 0]))
    stack_normal = np.cross(row_dir, col_dir)
    sn_len = np.linalg.norm(stack_normal)
    if sn_len > 1e-12:
        stack_normal = stack_normal / sn_len

    # Determine windowing
    if window_center is None or window_width is None:
        hdr_wc = f0.get("window_center")
        hdr_ww = f0.get("window_width")
        if window_center is None:
            window_center = hdr_wc
        if window_width is None:
            window_width = hdr_ww
    # Fallback: auto-window from pixel range of first frame
    if window_center is None or window_width is None:
        pix = f0["pixel_data"].astype(np.float64)
        pix = pix * f0["rescale_slope"] + f0["rescale_intercept"]
        window_center = float((pix.max() + pix.min()) / 2)
        window_width = float(pix.max() - pix.min())
        if window_width == 0:
            window_width = 1.0

    # --- Group frames by slice position ---
    from collections import defaultdict

    def _frame_slice_key(frame):
        pos = np.array(frame.get("position", [0, 0, 0]))
        return round(float(np.dot(pos, stack_normal)), 2)

    slice_groups: dict[float, list] = defaultdict(list)
    for frame in frames:
        key = _frame_slice_key(frame)
        slice_groups[key].append(frame)

    # Sort slices along the stack normal
    sorted_positions = sorted(slice_groups.keys())

    # Sort phases within each slice by trigger_time
    for key in slice_groups:
        slice_groups[key].sort(key=lambda fr: fr.get("trigger_time", 0))

    num_phases = max(len(v) for v in slice_groups.values())
    num_slices = len(sorted_positions)

    slices = []
    for pos in sorted_positions:
        group = slice_groups[pos]
        ref = group[0]

        ipp = ref.get("position", [0, 0, 0])
        row_d = ref.get("row_direction", [1, 0, 0])
        col_d = ref.get("col_direction", [0, 1, 0])
        ps = ref.get("pixel_spacing", [1.0, 1.0])
        rows = ref["rows"]
        cols = ref["columns"]

        normal = np.cross(row_d, col_d)
        nl = np.linalg.norm(normal)
        if nl > 1e-12:
            normal = normal / nl
        plane_d = -float(np.dot(normal, ipp))

        # Encode images for each phase
        images = []
        for frame in group:
            pix = frame["pixel_data"].astype(np.float64)
            pix = pix * frame["rescale_slope"] + frame["rescale_intercept"]
            windowed = _apply_window(pix, window_center, window_width)
            images.append(_pixels_to_base64_png(windowed))

        # Pad if this slice has fewer phases than the max
        while len(images) < num_phases:
            images.append(images[-1] if images else "")

        slices.append({
            "position": list(map(float, ipp)),
            "row_direction": list(map(float, row_d)),
            "col_direction": list(map(float, col_d)),
            "pixel_spacing": list(map(float, ps)),
            "rows": rows,
            "columns": cols,
            "plane_normal": [float(x) for x in normal] if isinstance(normal, np.ndarray) else normal,
            "plane_d": plane_d,
            "images": images,
        })

    return {
        "slices": slices,
        "num_phases": num_phases,
        "num_slices": num_slices,
    }


def image_stack3d(
    dicom_dir: str | Path,
    *,
    series: str | None = None,
    window_center: float | None = None,
    window_width: float | None = None,
    name: str | None = None,
    opacity: float = 1.0,
    clip_meshes: bool = True,
    contours: dict[str, Any] | None = None,
    contour_colors: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build an ``image_stack3d`` scene primitive from a DICOM directory.

    You can point this at either a **series directory** (flat folder of
    DICOM files for one acquisition) or a **study directory** (with
    subdirectories per series).  In the latter case the short-axis cine
    series is auto-detected — or you can narrow the search with *series*.

    Parameters
    ----------
    dicom_dir : str or Path
        Directory containing DICOM files, or a study-level directory with
        sub-folders per series.
    series : str, optional
        Regex pattern to match against SeriesDescription when
        *dicom_dir* is a study-level folder.  Ignored when *dicom_dir*
        already contains flat DICOM files.
    window_center, window_width : float, optional
        Override DICOM windowing.
    name : str, optional
        Primitive name for the scene graph.
    opacity : float
        Image plane opacity (0--1).
    clip_meshes : bool
        Whether the slice slider should drive a clip plane on other meshes.
    contours : dict, optional
        Pre-computed contour polylines, keyed by name (e.g. ``"endo"``).
        Each value is a 2-D list ``[phase][slice]`` where each entry is
        either a list of ``[x, y, z]`` points or ``None``.
    contour_colors : dict, optional
        Hex color for each contour name, e.g. ``{"endo": "#e11d48"}``.

    Returns
    -------
    dict
        A scene primitive dict with ``type="image_stack3d"``.
    """
    # If dicom_dir is a study folder and a series pattern is given,
    # resolve to the specific series directory first.
    dicom_path = Path(dicom_dir)
    flat_files = list(dicom_path.glob("*.dcm")) or [
        p for p in dicom_path.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.name != "DICOMDIR"
    ] if dicom_path.is_dir() else []

    if not flat_files and series is not None:
        dicom_dir = find_cine_series(dicom_path, description_pattern=series)

    stack = read_dicom_stack(
        dicom_dir,
        window_center=window_center,
        window_width=window_width,
    )
    prim: dict[str, Any] = {
        "type": "image_stack3d",
        **stack,
        "opacity": opacity,
        "clip_meshes": clip_meshes,
    }
    if name is not None:
        prim["name"] = name
    if contours is not None:
        prim["contours"] = contours
    if contour_colors is not None:
        prim["contour_colors"] = contour_colors
    return prim


def compute_contours3d(
    meshes: Sequence[Any],
    slices: list[dict[str, Any]],
    *,
    name: str = "contour",
) -> dict[str, list[list[list[list[float]] | None]]]:
    """Compute mesh–plane intersection contours for each phase × slice.

    Parameters
    ----------
    meshes : sequence
        One mesh per phase.  Each mesh is either a dict with ``"vertices"``
        and ``"indices"`` keys, or a trimesh ``Trimesh`` object.
    slices : list of dict
        Slice spatial metadata from :func:`read_dicom_stack` output
        (needs ``plane_normal`` and ``position``).
    name : str
        Key name for the returned contour dict.

    Returns
    -------
    dict
        ``{name: contour_array}`` where ``contour_array[phase][slice]`` is
        a list of ``[x, y, z]`` polyline points or ``None``.
    """
    try:
        import trimesh
    except ImportError:
        raise ImportError(
            "trimesh is required for contour computation. "
            "Install it with: pip install trimesh"
        )

    contour_array: list[list[list[list[float]] | None]] = []
    for phase_idx, mesh in enumerate(meshes):
        if isinstance(mesh, dict):
            verts = np.array(mesh["vertices"], dtype=np.float64).reshape(-1, 3)
            faces = np.array(mesh["indices"], dtype=np.int32).reshape(-1, 3)
            tm = trimesh.Trimesh(vertices=verts, faces=faces, process=False)
        elif hasattr(mesh, "vertices") and hasattr(mesh, "faces"):
            tm = mesh
        else:
            raise TypeError(f"Unsupported mesh type: {type(mesh)}")

        phase_contours: list[list[list[float]] | None] = []
        for sl in slices:
            normal = np.array(sl["plane_normal"], dtype=np.float64)
            origin = np.array(sl["position"], dtype=np.float64)
            try:
                lines = trimesh.intersections.mesh_plane(
                    tm, plane_normal=normal, plane_origin=origin
                )
                if lines is not None and len(lines) > 0:
                    # lines is (N, 2, 3) — pairs of segment endpoints
                    # Chain them into a polyline (best-effort)
                    pts = _chain_segments(lines)
                    phase_contours.append(pts)
                else:
                    phase_contours.append(None)
            except Exception:
                phase_contours.append(None)

        contour_array.append(phase_contours)

    return {name: contour_array}


def _chain_segments(segments: np.ndarray, tol: float = 1e-6) -> list[list[float]]:
    """Chain line segments into an ordered polyline (greedy nearest-neighbor).

    Parameters
    ----------
    segments : ndarray, shape (N, 2, 3)
        Pairs of segment endpoints from trimesh.intersections.mesh_plane.
    tol : float
        Distance tolerance for connecting segment endpoints.

    Returns
    -------
    list of [x, y, z]
        Ordered polyline points.
    """
    if len(segments) == 0:
        return []

    # Build adjacency: for each segment, try to chain to the nearest next
    remaining = list(range(len(segments)))
    chain = [segments[0][0].tolist(), segments[0][1].tolist()]
    remaining.remove(0)

    while remaining:
        tail = np.array(chain[-1])
        best_idx = None
        best_dist = float("inf")
        flip = False
        for idx in remaining:
            d0 = np.linalg.norm(segments[idx][0] - tail)
            d1 = np.linalg.norm(segments[idx][1] - tail)
            if d0 < best_dist:
                best_dist = d0
                best_idx = idx
                flip = False
            if d1 < best_dist:
                best_dist = d1
                best_idx = idx
                flip = True
        if best_dist > tol * 100:
            break  # No more connectable segments
        remaining.remove(best_idx)
        if flip:
            chain.append(segments[best_idx][0].tolist())
        else:
            chain.append(segments[best_idx][1].tolist())

    return chain
