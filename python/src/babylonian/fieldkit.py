"""Thin Python wrappers for the shared field kit (inst/htmlwidgets/lib/babylonian-fieldkit).

The field kit adds, to the one JS runtime that R, anywidget and saved HTML all use:

* ``animated_surface3d`` - a surface whose vertices change per phase of a cycle, shaded
  with a scalar *field* (ramp, limits, contours, dim / clip) or as a plain lit surface
  (opaque or a translucent ghost), optionally Catmull-Rom refined on a structured grid
  and closed into a solid wall, with screen-space lines riding on it.
* ``wide_lines3d`` - static constant-pixel-width lines.
* playback (one clock, play / pause / scrub, marks), camera presets (direction + up),
  several synced views of one scene, a tone-mapped colour pipeline and a JS API.

Everything here only builds the JSON the runtime reads; none of it renders. Numeric arrays
can be plain lists, NumPy arrays or anything iterable. Large arrays are sent as base64
float32 blobs by default (``encode=True``), which keeps saved pages small.
"""

from __future__ import annotations

import base64
import math
import struct
from typing import Any, Iterable, Mapping, Optional, Sequence

__all__ = [
    "animated_surface3d",
    "band_legend3d",
    "band_ramp3d",
    "camera_preset3d",
    "encode_f32",
    "encode_u32",
    "field_material3d",
    "grid_embed3d",
    "surface_lines3d",
    "surface_material3d",
    "view3d",
    "wide_lines3d",
]

_EDGE_KINDS = ("grid", "outer_grid", "inner_grid", "quads", "triangles")


# ---------------------------------------------------------------------------
# Array encoding
# ---------------------------------------------------------------------------


def _flat_floats(values: Any) -> list[float]:
    """Flatten nested sequences / arrays of numbers into a list of floats (NaN for None)."""
    tolist = getattr(values, "tolist", None)
    if callable(tolist):
        values = tolist()
    out: list[float] = []

    def walk(x: Any) -> None:
        if x is None:
            out.append(math.nan)
        elif isinstance(x, (list, tuple)):
            for item in x:
                walk(item)
        else:
            out.append(float(x))

    walk(values)
    return out


def _flat_ints(values: Any) -> list[int]:
    tolist = getattr(values, "tolist", None)
    if callable(tolist):
        values = tolist()
    out: list[int] = []

    def walk(x: Any) -> None:
        if isinstance(x, (list, tuple)):
            for item in x:
                walk(item)
        else:
            out.append(int(x))

    walk(values)
    return out


def encode_f32(values: Any) -> dict[str, str]:
    """Pack numbers into a ``{"dtype": "f32", "b64": ...}`` blob the runtime decodes.

    Nested lists and NumPy arrays are flattened in row-major order; ``None`` becomes NaN,
    which the runtime treats as "no value" (drawn as 0 / the neutral band).
    """
    flat = _flat_floats(values)
    return {"dtype": "f32", "b64": base64.b64encode(struct.pack(f"<{len(flat)}f", *flat)).decode("ascii")}


def encode_u32(values: Any) -> dict[str, str]:
    """Pack non-negative integers (e.g. triangle indices) into a ``u32`` blob."""
    flat = _flat_ints(values)
    if any(v < 0 for v in flat):
        raise ValueError("encode_u32 needs non-negative integers")
    return {"dtype": "u32", "b64": base64.b64encode(struct.pack(f"<{len(flat)}I", *flat)).decode("ascii")}


def _is_blob(x: Any) -> bool:
    return isinstance(x, Mapping) and "b64" in x


def _depth(x: Any) -> int:
    """0 for a scalar, 1 for a flat list, 2 for a list of lists, ..."""
    shape = getattr(x, "shape", None)
    if shape is not None:
        return len(shape)
    d = 0
    while isinstance(x, (list, tuple)) and x:
        d += 1
        x = x[0]
    return d


def _floats(values: Any, encode: bool) -> Any:
    if _is_blob(values):
        return dict(values)
    if encode:
        return encode_f32(values)
    return [None if math.isnan(v) else v for v in _flat_floats(values)]


def _phases(values: Any, *, per_item: int, encode: bool, name: str) -> list[Any]:
    """Normalize per-phase data to a list with one flat array (or blob) per phase.

    Accepts a list of blobs, an array shaped (phases, n, per_item) / (phases, n * per_item),
    or a single phase (n, per_item) / (n * per_item,).
    """
    if _is_blob(values):
        return [dict(values)]
    if isinstance(values, (list, tuple)) and values and all(_is_blob(v) for v in values):
        return [dict(v) for v in values]
    d = _depth(values)
    single = d == 1 or (per_item > 1 and d == 2 and len(values[0]) == per_item)  # type: ignore[index]
    if single:
        items = [values]
    else:
        items = list(values.tolist() if hasattr(values, "tolist") else values)
    out = [_floats(item, encode) for item in items]
    if not out:
        raise ValueError(f"{name} is empty")
    return out


# ---------------------------------------------------------------------------
# Ramps, legends, materials
# ---------------------------------------------------------------------------


def band_ramp3d(
    bands: Sequence[Mapping[str, Any]],
    *,
    soft: Optional[float] = None,
    n: int = 256,
) -> dict[str, Any]:
    """A colour ramp made of value bands, e.g. z-score bands.

    ``bands`` is ordered low to high; each item is ``{"to": upper_bound, "color": "#hex"}``
    (``to=None`` for the open top band). ``soft`` is the width, in field units, of a smooth
    blend centred on each band edge (``None`` for hard steps). The ramp spans the material's
    ``limits``.
    """
    clean = []
    for b in bands:
        if "color" not in b:
            raise ValueError("each band needs a color")
        to = b.get("to")
        item = {"to": None if to is None or (isinstance(to, float) and math.isinf(to)) else float(to), "color": str(b["color"])}
        if b.get("label") is not None:
            item["label"] = str(b["label"])
        clean.append(item)
    ramp: dict[str, Any] = {"bands": clean, "n": int(n)}
    if soft is not None:
        ramp["soft"] = float(soft)
    return ramp


def band_legend3d(
    bands: Sequence[Mapping[str, Any]],
    *,
    title: Optional[str] = None,
    caption: Optional[str] = None,
) -> dict[str, Any]:
    """Legend overlay listing colour bands (give each band a ``label``)."""
    legend: dict[str, Any] = {"type": "bands", "bands": [dict(b) for b in bands]}
    if title is not None:
        legend["title"] = title
    if caption is not None:
        legend["caption"] = caption
    return legend


def field_material3d(
    ramp: Any,
    *,
    limits: Sequence[float] = (0.0, 1.0),
    contours: Any = None,
    contour_color: Optional[str] = None,
    contour_strength: Optional[float] = None,
    contour_width: Optional[float] = None,
    dim_color: Optional[str] = None,
    dim_strength: Optional[float] = None,
    clip_above: Optional[float] = None,
    lighting: Any = "studio",
    alpha: float = 1.0,
    double_sided: bool = True,
    depth_write: Optional[bool] = None,
    depth_test: Optional[bool] = None,
    polygon_offset: Optional[Sequence[float]] = None,
) -> dict[str, Any]:
    """Material that colours a surface by its per-vertex field through a 256-step ramp.

    ``ramp``: a list of colours (evenly spaced), ``{"stops": [[t, color], ...]}`` or a
    :func:`band_ramp3d`. ``contours``: ``"band_edges"`` or a list of field values to draw
    anti-aliased iso-lines at. ``lighting``: ``"studio"`` (key + fill + specular + rim),
    ``"none"`` (unlit ramp colour) or a dict overriding any of ``key``, ``fill``, ``ambient``,
    ``key_strength``, ``fill_strength``, ``specular``, ``shininess``, ``rim``, ``rim_power``,
    ``rim_white``.
    """
    if isinstance(ramp, (list, tuple)):
        ramp = {"colors": [str(c) for c in ramp]}
    lo, hi = (float(limits[0]), float(limits[1]))
    if not hi > lo:
        raise ValueError("limits must be increasing")
    mat: dict[str, Any] = {
        "type": "field",
        "ramp": dict(ramp),
        "limits": [lo, hi],
        "lighting": lighting if isinstance(lighting, str) else dict(lighting),
        "alpha": float(alpha),
        "double_sided": bool(double_sided),
    }
    optional = {
        "contours": contours if contours is None or isinstance(contours, str) else [float(c) for c in contours],
        "contour_color": contour_color,
        "contour_strength": contour_strength,
        "contour_width": contour_width,
        "dim_color": dim_color,
        "dim_strength": dim_strength,
        "clip_above": clip_above,
        "depth_write": depth_write,
        "depth_test": depth_test,
        "polygon_offset": list(polygon_offset) if polygon_offset is not None else None,
    }
    mat.update({k: v for k, v in optional.items() if v is not None})
    return mat


def surface_material3d(
    color: str = "#cccccc",
    *,
    alpha: float = 1.0,
    shading: str = "standard",
    normals: bool = True,
    roughness: float = 0.8,
    metalness: float = 0.0,
    depth_write: Optional[bool] = None,
    depth_test: Optional[bool] = None,
    double_sided: bool = True,
    tone_mapping: Optional[bool] = None,
    light_rig: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Plain surface: physically based (``shading="standard"``) or unlit (``"basic"``).

    ``alpha < 1`` makes a translucent ghost; it does not write depth unless asked.
    ``normals=False`` shades as if the surface had no normals (ambient + hemisphere light
    only), which is how a normal-less three.js mesh looks.
    """
    if shading not in ("standard", "basic"):
        raise ValueError("shading must be 'standard' or 'basic'")
    mat: dict[str, Any] = {
        "type": "surface",
        "color": str(color),
        "alpha": float(alpha),
        "shading": shading,
        "normals": bool(normals),
        "roughness": float(roughness),
        "metalness": float(metalness),
        "double_sided": bool(double_sided),
    }
    if depth_write is not None:
        mat["depth_write"] = bool(depth_write)
    if depth_test is not None:
        mat["depth_test"] = bool(depth_test)
    if tone_mapping is not None:
        mat["tone_mapping"] = bool(tone_mapping)
    if light_rig is not None:
        mat["light_rig"] = dict(light_rig)
    return mat


def surface_lines3d(
    edges: Any = "grid",
    *,
    color: str = "#ffffff",
    alpha: float = 1.0,
    width_px: float = 1.0,
    depth_test: Optional[bool] = None,
    depth_write: Optional[bool] = None,
    depth_bias: Optional[float] = None,
    render_order: Optional[int] = None,
    tone_mapping: Optional[bool] = None,
) -> dict[str, Any]:
    """Constant-pixel-width lines that ride on an animated surface's vertices.

    ``edges``: ``"grid"`` (the coarse grid lines of a gridded surface), ``"outer_grid"`` /
    ``"inner_grid"`` (one layer of a solid shell), ``"quads"``, ``"triangles"`` or explicit
    vertex index pairs.
    """
    if isinstance(edges, str):
        if edges not in _EDGE_KINDS:
            raise ValueError(f"edges must be one of {_EDGE_KINDS} or index pairs")
        edge_spec: Any = edges
    else:
        edge_spec = _flat_ints(edges)
        if len(edge_spec) % 2:
            raise ValueError("edge index pairs must have an even length")
    spec: dict[str, Any] = {"edges": edge_spec, "color": str(color), "alpha": float(alpha), "width_px": float(width_px)}
    optional = {
        "depth_test": depth_test,
        "depth_write": depth_write,
        "depth_bias": depth_bias,
        "render_order": render_order,
        "tone_mapping": tone_mapping,
    }
    spec.update({k: v for k, v in optional.items() if v is not None})
    return spec


# ---------------------------------------------------------------------------
# Views and cameras
# ---------------------------------------------------------------------------


def view3d(
    name: str,
    *,
    label: Optional[str] = None,
    clock: Any = "live",
    legend: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """One of several side-by-side views of a scene (they share a camera).

    ``clock``: ``"live"`` follows the playback clock; a number (or ``{"phase": n}``) holds the
    view at that phase, e.g. end-diastole.
    """
    view: dict[str, Any] = {"name": str(name)}
    if label is not None:
        view["label"] = label
    if clock != "live":
        view["clock"] = {"phase": float(clock)} if isinstance(clock, (int, float)) else dict(clock)
    if legend is not None:
        view["legend"] = dict(legend)
    return view


def _unit3(v: Sequence[float], name: str) -> list[float]:
    if len(v) != 3:
        raise ValueError(f"{name} needs three components")
    x, y, z = (float(c) for c in v)
    n = math.sqrt(x * x + y * y + z * z)
    if n == 0:
        raise ValueError(f"{name} must not be zero")
    return [x / n, y / n, z / n]


def camera_preset3d(
    direction: Sequence[float],
    up: Sequence[float],
    *,
    label: Optional[str] = None,
    hint: Optional[str] = None,
    target: Optional[Sequence[float]] = None,
    distance: Optional[float] = None,
) -> dict[str, Any]:
    """A named camera pose: the camera sits along ``direction`` from the target, ``up`` on screen.

    ``up`` need not be orthogonal to ``direction``; the runtime removes the parallel part, so
    the roll is exactly as asked.
    """
    preset: dict[str, Any] = {"direction": _unit3(direction, "direction"), "up": _unit3(up, "up")}
    if label is not None:
        preset["label"] = label
    if hint is not None:
        preset["hint"] = hint
    if target is not None:
        preset["target"] = [float(c) for c in target]
    if distance is not None:
        preset["distance"] = float(distance)
    return preset


# ---------------------------------------------------------------------------
# Grid embedding
# ---------------------------------------------------------------------------


def grid_embed3d(
    params: Any,
    *,
    rows: int,
    cols: int,
    layers: Sequence[Any],
    wrap_cols: bool = True,
    encode: bool = True,
) -> dict[str, Any]:
    """Embed points in a structured (rows x cols) grid shell so they follow its motion.

    ``params`` holds one ``(r, c, t)`` per point: fractional row, fractional column and depth
    ``t`` between ``layers[0]`` (t=0) and ``layers[1]`` (t=1). Each layer is a geometry name
    or source with ``rows * cols`` vertices per phase. The runtime re-evaluates the points
    every phase with bilinear weights, so e.g. a scar volume moves with the heart wall.
    """
    flat = _flat_floats(params)
    if len(flat) % 3:
        raise ValueError("params needs (r, c, t) per point")
    index: list[int] = []
    weight: list[float] = []
    depth: list[float] = []
    for k in range(0, len(flat), 3):
        r, c, t = flat[k], flat[k + 1], flat[k + 2]
        row = int(math.floor(r))
        u = r - row
        if row >= rows - 1:
            row, u = rows - 2, 1.0
        if row < 0:
            row, u = 0, 0.0
        col_f = math.floor(c)
        v = c - col_f
        if wrap_cols:
            col = int(col_f) % cols
            cn = (col + 1) % cols
        else:
            col = min(max(int(col_f), 0), cols - 2)
            v = min(max(c - col, 0.0), 1.0)
            cn = col + 1
        index += [row * cols + col, (row + 1) * cols + col, (row + 1) * cols + cn, row * cols + cn]
        weight += [(1 - u) * (1 - v), u * (1 - v), u * v, (1 - u) * v]
        depth.append(t)
    embed: dict[str, Any] = {
        "layers": [layer if isinstance(layer, str) else dict(layer) if isinstance(layer, Mapping) else layer for layer in layers],
        "corners": 4,
        "index": encode_u32(index) if encode else index,
        "weight": encode_f32(weight) if encode else weight,
        "t": encode_f32(depth) if encode else depth,
    }
    return embed


# ---------------------------------------------------------------------------
# Primitives
# ---------------------------------------------------------------------------


def _source(value: Any, *, encode: bool, name: str) -> Any:
    """A geometry source: a geometry name, an embed dict, or per-phase vertex arrays."""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping) and not _is_blob(value):
        if "embed" in value:
            return {"embed": dict(value["embed"])}
        if "layers" in value:
            return {"embed": dict(value)}
        if "phases" in value:
            return {"phases": _phases(value["phases"], per_item=3, encode=encode, name=name)}
        raise ValueError(f"{name}: unrecognised geometry source")
    return _phases(value, per_item=3, encode=encode, name=name)


def animated_surface3d(
    positions: Any = None,
    *,
    name: str,
    indices: Any = None,
    geometry: Optional[str] = None,
    grid: Optional[Mapping[str, Any]] = None,
    quad_grid: Optional[Mapping[str, Any]] = None,
    inner: Any = None,
    field: Any = None,
    inner_field: Any = None,
    dim: Any = None,
    clip: Any = None,
    material: Optional[Mapping[str, Any]] = None,
    lines: Optional[Iterable[Mapping[str, Any]]] = None,
    views: Optional[Sequence[str]] = None,
    clock: Any = None,
    render_order: Optional[int] = None,
    depth_bias: Optional[float] = None,
    visible: bool = True,
    groups: Optional[Sequence[str]] = None,
    reverse_winding: bool = False,
    pickable: bool = True,
    encode: bool = True,
) -> dict[str, Any]:
    """A surface whose vertices (and field) change through a cycle.

    Parameters
    ----------
    positions:
        Per-phase vertices: shape ``(phases, n, 3)`` (or one phase ``(n, 3)``), a geometry name
        declared with :meth:`Scene.with_geometries`, or an embed from :func:`grid_embed3d`.
    indices:
        Triangle indices (flat or ``(m, 3)``). Not needed with ``grid``.
    grid:
        ``{"rows", "cols", "wrap_cols"=True, "subdivide"=1, "cap"=False, "dome"}`` for vertices
        on a structured grid (row-major). ``subdivide`` refines it with Catmull-Rom splines
        (periodic around, clamped along); ``cap`` closes the last row with a dome.
    quad_grid:
        ``{"rows", "cols", "wrap_cols"=True}`` for an unrefined surface whose vertices lie on a
        row-major grid: enables ``surface_lines3d("quads")`` (ring + longitudinal lines).
    inner:
        A second grid layer (same layout) that turns the surface into a solid wall: outer
        layer + inner layer + rim strip.
    field, inner_field, dim, clip:
        Per-vertex scalars (one array, or one per phase). ``dim`` (0..1) darkens towards the
        material's ``dim_color``; ``clip`` > 0.5 discards the fragment.
    material:
        :func:`field_material3d` or :func:`surface_material3d` (default: a grey surface).
    lines:
        :func:`surface_lines3d` specs drawn on this surface's vertices every frame.
    views:
        Names of the views this primitive appears in (default: all).
    clock:
        ``None`` follows the view's clock; a number pins this primitive to a phase.
    render_order:
        Higher draws later (use for ghosts over opaque surfaces).
    depth_bias:
        Push the surface this far away from the camera (scene units) in the depth test only.
    """
    sources = [positions is not None, geometry is not None]
    if sum(sources) != 1:
        raise ValueError("give exactly one of positions or geometry")
    obj: dict[str, Any] = {"type": "animated_surface3d", "name": str(name)}
    obj["positions"] = geometry if geometry is not None else _source(positions, encode=encode, name="positions")
    if grid is not None:
        g = dict(grid)
        if "rows" not in g or "cols" not in g:
            raise ValueError("grid needs rows and cols")
        obj["grid"] = g
    elif inner is not None:
        raise ValueError("inner needs a grid")
    if quad_grid is not None:
        obj["quad_grid"] = dict(quad_grid)
    if indices is not None:
        obj["indices"] = encode_u32(indices) if encode else _flat_ints(indices)
    if reverse_winding:
        obj["reverse_winding"] = True
    if inner is not None:
        obj["shell"] = {"inner": _source(inner, encode=encode, name="inner")}
    fld: dict[str, Any] = {}
    if field is not None:
        fld["values"] = _phases(field, per_item=1, encode=encode, name="field")
    if inner_field is not None:
        fld["inner_values"] = _phases(inner_field, per_item=1, encode=encode, name="inner_field")
    if dim is not None:
        fld["dim"] = _phases(dim, per_item=1, encode=encode, name="dim")
    if clip is not None:
        fld["clip"] = _phases(clip, per_item=1, encode=encode, name="clip")
    if fld:
        obj["field"] = fld
    obj["material"] = dict(material) if material is not None else surface_material3d()
    if obj["material"].get("type") == "field" and "values" not in fld:
        raise ValueError("a field material needs field values")
    if lines:
        obj["lines"] = [dict(spec) for spec in lines]
    if views is not None:
        obj["views"] = [str(v) for v in views]
    if clock is not None:
        obj["clock"] = clock if clock == "live" else ({"phase": float(clock)} if isinstance(clock, (int, float)) else dict(clock))
    if render_order is not None:
        obj["render_order"] = int(render_order)
    if depth_bias is not None:
        obj["depth_bias"] = float(depth_bias)
    if not visible:
        obj["visible"] = False
    if groups:
        obj["groups"] = [str(g) for g in groups]
    if not pickable:
        obj["pickable"] = False
    return obj


def wide_lines3d(
    points: Any,
    *,
    name: str,
    segments: Any = None,
    strip: bool = False,
    color: str = "#ffffff",
    alpha: float = 1.0,
    width_px: float = 2.0,
    depth_test: Optional[bool] = None,
    render_order: Optional[int] = None,
    views: Optional[Sequence[str]] = None,
    visible: bool = True,
    groups: Optional[Sequence[str]] = None,
    encode: bool = False,
) -> dict[str, Any]:
    """Static lines with a constant on-screen width (WebGL ignores ``lineWidth`` > 1).

    ``points`` is ``(n, 3)``. Without ``segments`` consecutive pairs form segments
    (``strip=True`` joins every point to the next); ``segments`` gives index pairs.
    """
    pts = _flat_floats(points)
    if len(pts) % 3:
        raise ValueError("points needs three coordinates per point")
    obj: dict[str, Any] = {
        "type": "wide_lines3d",
        "name": str(name),
        "points": encode_f32(pts) if encode else pts,
        "color": str(color),
        "alpha": float(alpha),
        "width_px": float(width_px),
    }
    if segments is not None:
        seg = _flat_ints(segments)
        if len(seg) % 2:
            raise ValueError("segments needs index pairs")
        obj["segments"] = seg
    elif strip:
        obj["strip"] = True
    if depth_test is not None:
        obj["depth_test"] = bool(depth_test)
    if render_order is not None:
        obj["render_order"] = int(render_order)
    if views is not None:
        obj["views"] = [str(v) for v in views]
    if not visible:
        obj["visible"] = False
    if groups:
        obj["groups"] = [str(g) for g in groups]
    return obj
