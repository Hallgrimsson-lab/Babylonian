from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import dataclass, field
from html import escape
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid
from typing import Any, Iterable, Optional, Sequence
import warnings

try:
    import anywidget
    import traitlets
except ImportError:  # pragma: no cover - fallback when notebook deps are absent
    anywidget = None
    traitlets = None


import re
import time

SCHEMA_NAME = "babylonian.scene"
SCHEMA_VERSION = "0.1.0"
_CURRENT_SCENE: Optional["Scene"] = None
_LAST_ANYWIDGET: Optional[Any] = None  # last BabylonWidget rendered (for snapshot3d)

# ---------------------------------------------------------------------------
# Local BabylonJS library files (copied from inst/htmlwidgets/lib at install).
# Read once at module load so every renderer can use them without a CDN fetch.
# ---------------------------------------------------------------------------
_LIB_DIR = Path(__file__).parent / "lib"
_BABYLON_JS: str = (_LIB_DIR / "babylon.js").read_text(encoding="utf-8")
_BABYLON_LOADERS_JS: str = (_LIB_DIR / "babylonjs.loaders.min.js").read_text(encoding="utf-8")
# Combined ESM for the anywidget renderer: babylon.js and loaders are prepended
# to widget.js so they execute in the same ESM module scope.  Inside a real ESM
# neither `define` (RequireJS) nor `exports` (CommonJS) are in scope, so the
# UMD wrappers in both libraries fall through to `e.BABYLON = t()` (e = self =
# window) — no CDN required and no RequireJS interference.
_WIDGET_JS: str = (Path(__file__).with_name("widget.js")).read_text(encoding="utf-8")
# The R HTMLWidgets babylon.js widget source — widget.js evals this via an
# HTMLWidgets shim to provide the full rendering engine (editor, gizmos, etc.).
# The field kit (animated field surfaces, playback, views, camera presets) is part of the
# shared runtime: it defines window.BabylonianFieldKit before the widget factory runs.
_FIELDKIT_JS: str = (_LIB_DIR / "babylonian_fieldkit.js").read_text(encoding="utf-8")
_BABYLON_WIDGET_JS: str = _FIELDKIT_JS + "\n;\n" + (_LIB_DIR / "babylon_widget.js").read_text(encoding="utf-8")
_SNAPSHOT_CAPTURE_JS = _LIB_DIR / "snapshot_capture.js"


def _scene_iframe_limitations(scene: "Scene") -> list[str]:
    limitations: list[str] = []
    if scene.interaction is not None:
        limitations.append("interactive editing/pose tools")
    if any(
        isinstance(obj, dict) and obj.get("type") == "mesh3d" and obj.get("morph_target")
        for obj in scene.objects
    ):
        limitations.append("morph target deformation")
    if any(
        isinstance(obj, dict)
        and obj.get("type") == "image_stack3d"
        and obj.get("clip_meshes")
        for obj in scene.objects
    ):
        limitations.append(
            "image-stack mesh clipping and animation-synced cine playback"
        )
    return limitations


def _in_ipython_kernel() -> bool:
    try:
        from IPython import get_ipython
    except ImportError:
        return False
    shell = get_ipython()
    return shell is not None and shell.__class__.__name__ == "ZMQInteractiveShell"


def _should_explicitly_display() -> bool:
    return _in_ipython_kernel() and "VSCODE_PID" in os.environ


def _display_in_notebook(widget: Any) -> None:
    if not _should_explicitly_display():
        return
    try:
        from IPython.display import display
    except ImportError:
        return
    display(widget)


def _is_trimesh(obj: Any) -> bool:
    return (
        obj is not None
        and obj.__class__.__module__.startswith("trimesh")
        and hasattr(obj, "vertices")
        and hasattr(obj, "faces")
    )


def _as_list(value: Any) -> list[Any]:
    if hasattr(value, "tolist"):
        return value.tolist()
    return list(value)


def _flatten_rows(rows: Sequence[Sequence[Any]]) -> list[float]:
    flat: list[float] = []
    for row in rows:
        flat.extend(float(x) for x in row)
    return flat


def _flatten_indices(rows: Sequence[Sequence[Any]], *, reverse_winding: bool = True) -> list[int]:
    flat: list[int] = []
    for row in rows:
        if len(row) != 3:
            raise ValueError("Faces must be triangles with exactly 3 indices per face.")
        if reverse_winding:
            flat.extend((int(row[0]), int(row[2]), int(row[1])))
        else:
            flat.extend(int(x) for x in row)
    return flat


def _normalize_vertices_faces(
    x: Any = None,
    *,
    vertices: Any = None,
    faces: Any = None,
    reverse_winding: bool = True,
) -> tuple[list[float], list[int]]:
    if x is not None and (vertices is not None or faces is not None):
        raise ValueError("Pass either `x` or explicit `vertices`/`faces`, not both.")

    if x is not None:
        # Accept a file path — load with trimesh if available.
        if isinstance(x, (str, Path)):
            file_path = Path(x)
            if file_path.exists():
                try:
                    import trimesh
                except ImportError:
                    raise ImportError(
                        "trimesh is required to load mesh files.  "
                        "Install it with: pip install trimesh"
                    )
                x = trimesh.load(str(file_path), force="mesh")
        if _is_trimesh(x):
            vertices = _as_list(x.vertices)
            faces = _as_list(x.faces)
        elif isinstance(x, dict) and "vertices" in x and "faces" in x:
            vertices = x["vertices"]
            faces = x["faces"]
        elif isinstance(x, (tuple, list)) and len(x) == 2:
            vertices, faces = x
        else:
            raise TypeError(
                "`plot3d()` / `add_mesh()` accepts a file path, trimesh.Trimesh, "
                "a (vertices, faces) tuple, or a dict with `vertices` and `faces`."
            )

    if vertices is None or faces is None:
        raise ValueError("Mesh data requires both `vertices` and `faces`.")

    vertex_rows = _as_list(vertices)
    face_rows = _as_list(faces)
    if not vertex_rows or not face_rows:
        raise ValueError("Mesh data cannot be empty.")

    if len(vertex_rows[0]) != 3:
        raise ValueError("Vertices must have shape (n, 3).")

    return _flatten_rows(vertex_rows), _flatten_indices(face_rows, reverse_winding=reverse_winding)


def _normalize_color(value: Optional[str], fallback: Optional[str] = None) -> Optional[str]:
    if value is None:
        return fallback
    if not isinstance(value, str) or not value:
        raise TypeError("Colors must be non-empty strings.")
    return value


def _normalize_vector3(value: Sequence[float], *, name: str) -> list[float]:
    if len(value) != 3:
        raise ValueError(f"`{name}` must have length 3.")
    return [float(x) for x in value]


def _normalize_matrix4(value: Sequence[Sequence[float]], *, name: str) -> list[list[float]]:
    rows = [list(row) for row in value]
    if len(rows) != 4 or any(len(row) != 4 for row in rows):
        raise ValueError(f"`{name}` must have shape (4, 4).")
    return [[float(x) for x in row] for row in rows]


def _normalize_xyz_points(
    x: Any,
    y: Any = None,
    z: Any = None,
    *,
    name: str = "points",
) -> list[list[float]]:
    if y is None and z is None:
        rows = _as_list(x)
        if not rows:
            raise ValueError(f"`{name}` cannot be empty.")
        if len(rows[0]) != 3:
            raise ValueError(f"`{name}` must have shape (n, 3).")
        return [[float(row[0]), float(row[1]), float(row[2])] for row in rows]

    if y is None or z is None:
        raise ValueError(f"Pass either a single (n, 3) array for `{name}` or all of `x`, `y`, and `z`.")

    xs = _as_list(x)
    ys = _as_list(y)
    zs = _as_list(z)
    if not xs or not ys or not zs:
        raise ValueError(f"`{name}` cannot be empty.")
    if not (len(xs) == len(ys) == len(zs)):
        raise ValueError(f"`{name}` coordinates must have matching lengths.")
    return [[float(xv), float(yv), float(zv)] for xv, yv, zv in zip(xs, ys, zs)]


def _normalize_color_sequence(
    value: str | Sequence[str],
    *,
    n: int,
    name: str = "color",
) -> str | list[str]:
    if isinstance(value, str):
        return _normalize_color(value)
    values = [_normalize_color(item) for item in _as_list(value)]
    if len(values) != n:
        raise ValueError(f"`{name}` must have length {n}.")
    return values


def _normalize_scalar(value: Any, *, name: str, lower: float | None = None) -> float:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"`{name}` must be numeric.")
    if lower is not None and numeric < lower:
        raise ValueError(f"`{name}` must be >= {lower}.")
    return numeric


def _normalize_unit_interval(value: Any, *, name: str) -> float:
    numeric = _normalize_scalar(value, name=name, lower=0)
    if numeric > 1:
        raise ValueError(f"`{name}` must be <= 1.")
    return numeric


def _normalize_indices(value: Any, *, name: str = "indices") -> list[int]:
    rows = _as_list(value)
    if not rows:
        raise ValueError(f"`{name}` cannot be empty.")
    if isinstance(rows[0], (list, tuple)):
        return _flatten_indices(rows, reverse_winding=False)
    indices = [int(item) for item in rows]
    if len(indices) % 3 != 0:
        raise ValueError(f"`{name}` must contain a multiple of 3 entries.")
    return indices


def _normalize_postprocesses(value: Any) -> list[dict[str, Any]] | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return [_normalize_postprocess(value)]
    values = _as_list(value)
    return [_normalize_postprocess(item) for item in values]


def _normalize_postprocess(value: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError("Postprocess descriptors must be dicts.")
    effect_type = str(value.get("type") or "").lower()
    if effect_type != "depth_of_field":
        raise ValueError(f"Unsupported postprocess type: {effect_type or '<empty>'}")
    blur_level = str(value.get("blur_level", "low")).lower()
    if blur_level not in {"low", "medium", "high"}:
        raise ValueError("`blur_level` must be one of 'low', 'medium', or 'high'.")

    out: dict[str, Any] = {
        "type": "depth_of_field",
        "blur_level": blur_level,
    }
    for key in ("focus_distance", "f_stop", "focal_length"):
        if value.get(key) is not None:
            out[key] = _normalize_scalar(value.get(key), name=key)
    return out


def _normalize_clipping_dict(
    *,
    enabled: bool = True,
    x: float,
    y: float,
    z: float,
    material: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "enabled": bool(enabled),
        "x": float(x),
        "y": float(y),
        "z": float(z),
    }
    if material is not None:
        out["material"] = str(material)
    return out


def _normalize_material(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return material_ref3d(value)
    if not isinstance(value, dict):
        raise TypeError("`material` must be a material descriptor dict or a material name string.")

    material_type = str(value.get("type") or "").lower()
    if material_type == "standard":
        return standard_material3d(
            diffuse=value.get("diffuse", "white"),
            specular=value.get("specular", "#000000"),
            emissive=value.get("emissive"),
            alpha=value.get("alpha"),
            wireframe=bool(value.get("wireframe", False)),
            backface_culling=bool(value.get("backface_culling", False)),
            name=value.get("name"),
        )
    if material_type == "pbr":
        return pbr_material3d(
            base_color=value.get("base_color", "white"),
            base_color_texture=value.get("base_color_texture"),
            metallic=value.get("metallic", 0),
            roughness=value.get("roughness", 1),
            metallic_roughness_texture=value.get("metallic_roughness_texture"),
            normal_texture=value.get("normal_texture"),
            occlusion_texture=value.get("occlusion_texture"),
            emissive_texture=value.get("emissive_texture"),
            emissive=value.get("emissive"),
            alpha=value.get("alpha"),
            wireframe=bool(value.get("wireframe", False)),
            backface_culling=bool(value.get("backface_culling", False)),
            unlit=bool(value.get("unlit", False)),
            name=value.get("name"),
        )
    if material_type == "material_ref":
        return material_ref3d(value.get("name"))
    if material_type == "shader":
        return shader_material3d(
            name=value.get("name"),
            vertex=value.get("vertex"),
            fragment=value.get("fragment"),
            attributes=value.get("attributes", ("position", "normal")),
            uniforms=value.get("uniforms"),
            textures=value.get("textures"),
            alpha=value.get("alpha"),
            backface_culling=bool(value.get("backface_culling", False)),
        )
    if material_type == "node":
        return node_material3d(
            json_value=value.get("source"),
            params=value.get("params"),
            alpha=value.get("alpha"),
            backface_culling=bool(value.get("backface_culling", False)),
            name=value.get("name"),
        )
    raise ValueError(f"Unsupported material type: {material_type or '<empty>'}")


def _mesh_vertex_rows(mesh: dict[str, Any]) -> list[list[float]]:
    vertices = mesh.get("vertices")
    if not isinstance(vertices, list) or len(vertices) % 3 != 0:
        raise ValueError("Mesh must include a flat `vertices` array.")
    return [
        [float(vertices[idx]), float(vertices[idx + 1]), float(vertices[idx + 2])]
        for idx in range(0, len(vertices), 3)
    ]


def _mesh_index_rows(mesh: dict[str, Any]) -> list[list[int]]:
    indices = mesh.get("indices")
    if not isinstance(indices, list) or len(indices) % 3 != 0:
        raise ValueError("Mesh must include a flat `indices` array.")
    return [
        [int(indices[idx]), int(indices[idx + 1]), int(indices[idx + 2])]
        for idx in range(0, len(indices), 3)
    ]


def _flatten_vertex_rows(rows: Sequence[Sequence[float]]) -> list[float]:
    return [float(value) for row in rows for value in row]


def _geometry_bounds(geometry: dict[str, Any]) -> dict[str, Any]:
    vertices = _normalize_xyz_points(geometry.get("vertices"), name="vertices")
    xs = [row[0] for row in vertices]
    ys = [row[1] for row in vertices]
    zs = [row[2] for row in vertices]
    minimum = [min(xs), min(ys), min(zs)]
    maximum = [max(xs), max(ys), max(zs)]
    center = [
        (minimum[0] + maximum[0]) / 2,
        (minimum[1] + maximum[1]) / 2,
        (minimum[2] + maximum[2]) / 2,
    ]
    radius = max(
        (
            ((row[0] - center[0]) ** 2 + (row[1] - center[1]) ** 2 + (row[2] - center[2]) ** 2)
            ** 0.5
            for row in vertices
        ),
        default=1.0,
    )
    if radius <= 0:
        radius = 1.0
    return {
        "min": minimum,
        "max": maximum,
        "center": center,
        "radius": radius,
    }


def _coerce_geometry_target(x: Any, *, target: Any = None) -> tuple[dict[str, Any], int | None, Scene | None]:
    if isinstance(x, Scene):
        scene = x.clone()
        objects = scene.objects
        if target is None:
            matches = [idx for idx, obj in enumerate(objects) if isinstance(obj, dict) and obj.get("type") == "mesh3d"]
            if len(matches) != 1:
                raise ValueError("Scene contains multiple meshes; pass `target` by name or index.")
            idx = matches[0]
        elif isinstance(target, int):
            idx = target
        else:
            matches = [idx for idx, obj in enumerate(objects) if isinstance(obj, dict) and obj.get("name") == target]
            if len(matches) != 1:
                raise ValueError("Could not uniquely resolve mesh target in scene.")
            idx = matches[0]
        mesh = objects[idx]
        if mesh.get("type") != "mesh3d":
            raise ValueError("Target object is not a `mesh3d` mesh.")
        return deepcopy(mesh), idx, scene

    if isinstance(x, dict) and x.get("type") == "mesh3d":
        return deepcopy(x), None, None

    raise TypeError("Geometry helpers currently support Babylonian `mesh3d` payloads or `Scene` objects.")


def _scene_mesh_indices(scene: Scene, *, target: Any = None) -> list[int]:
    objects = scene.objects
    if target is None:
        return [
            idx
            for idx, obj in enumerate(objects)
            if isinstance(obj, dict) and obj.get("type") == "mesh3d"
        ]
    if isinstance(target, int):
        if target < 0 or target >= len(objects):
            raise IndexError("Mesh target index is out of range.")
        if not isinstance(objects[target], dict) or objects[target].get("type") != "mesh3d":
            raise ValueError("Target object is not a `mesh3d` mesh.")
        return [target]

    matches = [
        idx
        for idx, obj in enumerate(objects)
        if isinstance(obj, dict)
        and obj.get("type") == "mesh3d"
        and obj.get("name") == target
    ]
    if not matches:
        raise ValueError("Could not resolve mesh target in scene.")
    return matches


def _scene_asset_indices(scene: Scene, *, asset: Any = None) -> list[int]:
    objects = scene.objects
    asset_indices = [
        idx
        for idx, obj in enumerate(objects)
        if isinstance(obj, dict) and obj.get("type") == "asset3d"
    ]
    if asset is None:
        if len(asset_indices) != 1:
            raise ValueError("Scene contains multiple imported assets; pass `asset` by name or index.")
        return asset_indices

    if isinstance(asset, int):
        if asset < 0 or asset >= len(objects):
            raise IndexError("Asset index is out of range.")
        if not isinstance(objects[asset], dict) or objects[asset].get("type") != "asset3d":
            raise ValueError("Target object is not an `asset3d` object.")
        return [asset]

    matches = [
        idx
        for idx, obj in enumerate(objects)
        if isinstance(obj, dict) and obj.get("type") == "asset3d" and obj.get("name") == asset
    ]
    if not matches:
        raise ValueError("Could not resolve imported asset in scene.")
    return matches


def _normalize_imported_mesh_target(target: Any) -> Any:
    if target is None:
        return None
    if isinstance(target, (str, int)):
        return target
    values = _as_list(target)
    normalized: list[str | int] = []
    for entry in values:
        if isinstance(entry, str):
            normalized.append(entry)
        elif isinstance(entry, int):
            normalized.append(int(entry))
        else:
            raise TypeError("Imported mesh targets must be strings, integers, or lists of those values.")
    if not normalized:
        raise ValueError("Imported mesh target list cannot be empty.")
    return normalized


def _normalize_title_dict(
    *,
    main: Optional[str] = None,
    sub: Optional[str] = None,
    xlab: Optional[str] = None,
    ylab: Optional[str] = None,
    zlab: Optional[str] = None,
    color: Optional[str] = None,
    cex: Optional[float] = None,
) -> dict[str, Any]:
    title: dict[str, Any] = {}
    for key, value in {
        "main": main,
        "sub": sub,
        "xlab": xlab,
        "ylab": ylab,
        "zlab": zlab,
        "color": color,
    }.items():
        if value is not None:
            title[key] = str(value)
    if cex is not None:
        title["cex"] = float(cex)
    return title


def _normalize_scale_bar_dict(
    *,
    length: float,
    units: str = "mm",
    custom_units: Optional[str] = None,
    label: Optional[str] = None,
    position: str | Sequence[float] = "bottomleft",
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "enabled": True,
        "length": float(length),
        "units": str(units),
    }
    if units == "other":
        out["custom_units"] = None if custom_units is None else str(custom_units)
    if label is not None:
        out["label"] = str(label)
    if isinstance(position, str):
        out["position"] = position
    else:
        if len(position) != 2:
            raise ValueError("`position` must be a corner string or a length-2 numeric sequence.")
        out["position"] = [float(position[0]), float(position[1])]
    return out


_SUPPORTED_MODEL_FORMATS = {"obj", "stl", "ply", "gltf", "glb", "babylon"}


def _resolve_obj_companions(file_path: Path) -> dict[str, str]:
    """Find and base64-encode companion files for an OBJ (e.g. MTL + textures)."""
    companions: dict[str, str] = {}
    text = file_path.read_text(encoding="utf-8", errors="replace")
    for match in re.finditer(r"^mtllib\s+(.+)$", text, re.MULTILINE):
        mtl_name = match.group(1).strip()
        mtl_path = file_path.parent / mtl_name
        if mtl_path.exists():
            companions[mtl_name] = base64.b64encode(
                mtl_path.read_bytes()
            ).decode("ascii")
            # Scan the MTL for texture map references.
            mtl_text = mtl_path.read_text(encoding="utf-8", errors="replace")
            for tex_match in re.finditer(
                r"^(?:map_Kd|map_Ks|map_Ka|map_Bump|map_d|bump|disp|refl)\s+(.+)$",
                mtl_text,
                re.MULTILINE,
            ):
                tex_name = tex_match.group(1).strip()
                tex_path = mtl_path.parent / tex_name
                if tex_path.exists() and tex_name not in companions:
                    companions[tex_name] = base64.b64encode(
                        tex_path.read_bytes()
                    ).decode("ascii")
    return companions


def _resolve_gltf_companions(file_path: Path) -> dict[str, str]:
    """Find and base64-encode companion files for a GLTF (bin + images)."""
    companions: dict[str, str] = {}
    gltf = json.loads(file_path.read_text(encoding="utf-8"))
    for buf in gltf.get("buffers", []):
        uri = buf.get("uri", "")
        if uri and not uri.startswith("data:"):
            buf_path = file_path.parent / uri
            if buf_path.exists():
                companions[uri] = base64.b64encode(buf_path.read_bytes()).decode("ascii")
    for img in gltf.get("images", []):
        uri = img.get("uri", "")
        if uri and not uri.startswith("data:"):
            img_path = file_path.parent / uri
            if img_path.exists():
                companions[uri] = base64.b64encode(img_path.read_bytes()).decode("ascii")
    return companions


def import_model3d(
    file: str | Path,
    *,
    name: Optional[str] = None,
    position: Optional[Sequence[float]] = None,
    rotation: Optional[Sequence[float]] = None,
    scaling: Optional[Sequence[float]] = None,
    preserve_materials: bool = True,
) -> dict[str, Any]:
    """Import a 3D model file (OBJ, GLTF, GLB, STL, PLY) for use in a scene.

    The file is base64-encoded so it can be transferred to the browser without
    a dedicated file server.

    Parameters
    ----------
    file:
        Path to a 3D model file.
    name:
        Display name.  Defaults to the file stem.
    position, rotation, scaling:
        Optional 3-element sequences for initial transform.
    preserve_materials:
        Whether to keep the model's authored materials (default True).

    Returns
    -------
    A dict suitable for ``Scene.add()`` with ``type="asset3d"``.
    """
    file_path = Path(file).resolve()
    if not file_path.exists():
        raise FileNotFoundError(f"Model file not found: {file_path}")

    fmt = file_path.suffix.lstrip(".").lower()
    if fmt not in _SUPPORTED_MODEL_FORMATS:
        raise ValueError(
            f"Unsupported format '.{fmt}'. Supported: {', '.join(sorted(_SUPPORTED_MODEL_FORMATS))}"
        )

    data_b64 = base64.b64encode(file_path.read_bytes()).decode("ascii")

    # Resolve companion files (MTL for OBJ, bin/images for GLTF).
    companions: dict[str, str] = {}
    if fmt == "obj":
        companions = _resolve_obj_companions(file_path)
    elif fmt == "gltf":
        companions = _resolve_gltf_companions(file_path)

    obj: dict[str, Any] = {
        "type": "asset3d",
        "file": file_path.name,
        "format": fmt,
        "name": name or file_path.stem,
        "data_b64": data_b64,
        "preserve_materials": bool(preserve_materials),
    }
    if companions:
        obj["companion_files"] = companions
    if position is not None:
        obj["position"] = _normalize_vector3(list(position), name="position")
    if rotation is not None:
        obj["rotation"] = _normalize_vector3(list(rotation), name="rotation")
    if scaling is not None:
        obj["scaling"] = _normalize_vector3(list(scaling), name="scaling")
    return obj


def _default_view() -> dict[str, Any]:
    return {
        "zoom": 0.05,
        "userMatrix": [
            [1.0, 0.0, 0.0, 0.0],
            [0.0, 1.0, 0.0, 0.0],
            [0.0, 0.0, 1.0, 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ],
        "bg": "#FAFAFA",
    }


@dataclass
class Scene:
    objects: list[dict[str, Any]] = field(default_factory=list)
    scene: dict[str, Any] = field(default_factory=dict)
    interaction: Optional[dict[str, Any]] = None

    def __post_init__(self) -> None:
        scene = deepcopy(self.scene)
        if "view" not in scene:
            scene["view"] = _default_view()
        if "axes" not in scene:
            scene["axes"] = True
        if "nticks" not in scene:
            scene["nticks"] = 5
        self.scene = scene
        self.objects = [deepcopy(obj) for obj in self.objects]
        if self.interaction is not None:
            self.interaction = deepcopy(self.interaction)

    def clone(self) -> "Scene":
        return Scene(
            objects=deepcopy(self.objects),
            scene=deepcopy(self.scene),
            interaction=deepcopy(self.interaction),
        )

    def append(self, *objects: dict[str, Any]) -> "Scene":
        scene = self.clone()
        scene.objects.extend(deepcopy(list(objects)))
        return scene

    def add(self, *objects: dict[str, Any]) -> "Scene":
        self.objects.extend(deepcopy(list(objects)))
        return self

    def add_mesh(
        self,
        x: Any = None,
        *,
        vertices: Any = None,
        faces: Any = None,
        color: Optional[str] = None,
        alpha: Optional[float] = None,
        specularity: Optional[str] = "#000000",
        name: Optional[str] = None,
        wireframe: bool = False,
        material: Any = None,
        reverse_winding: bool = True,
    ) -> "Scene":
        return self.add(
            as_babylon_mesh(
                x,
                vertices=vertices,
                faces=faces,
                color=color,
                alpha=alpha,
                specularity=specularity,
                name=name,
                wireframe=wireframe,
                material=material,
                reverse_winding=reverse_winding,
            )
        )

    def add_light(
        self,
        *,
        type: str = "hemispheric",
        position: Optional[Sequence[float]] = None,
        direction: Optional[Sequence[float]] = None,
        intensity: float = 1.0,
        diffuse: Optional[str] = None,
        specular: Optional[str] = None,
        ground_color: Optional[str] = None,
        angle: Optional[float] = None,
        exponent: Optional[float] = None,
        range: Optional[float] = None,
        enabled: bool = True,
        name: Optional[str] = None,
    ) -> "Scene":
        return self.add(
            light3d(
                type=type,
                position=position,
                direction=direction,
                intensity=intensity,
                diffuse=diffuse,
                specular=specular,
                ground_color=ground_color,
                angle=angle,
                exponent=exponent,
                range=range,
                enabled=enabled,
                name=name,
            )
        )

    def add_point_light(
        self,
        *,
        position: Sequence[float] = (0, 1, 0),
        intensity: float = 1.0,
        diffuse: Optional[str] = None,
        specular: Optional[str] = None,
        range: Optional[float] = None,
        enabled: bool = True,
        name: Optional[str] = None,
    ) -> "Scene":
        return self.add_light(
            type="point",
            position=position,
            intensity=intensity,
            diffuse=diffuse,
            specular=specular,
            range=range,
            enabled=enabled,
            name=name,
        )

    def add_directional_light(
        self,
        *,
        direction: Sequence[float] = (0, -1, 0),
        position: Optional[Sequence[float]] = None,
        intensity: float = 1.0,
        diffuse: Optional[str] = None,
        specular: Optional[str] = None,
        range: Optional[float] = None,
        enabled: bool = True,
        name: Optional[str] = None,
    ) -> "Scene":
        return self.add_light(
            type="directional",
            direction=direction,
            position=position,
            intensity=intensity,
            diffuse=diffuse,
            specular=specular,
            range=range,
            enabled=enabled,
            name=name,
        )

    def add_spot_light(
        self,
        *,
        position: Sequence[float] = (0, 1, 0),
        direction: Sequence[float] = (0, -1, 0),
        intensity: float = 1.0,
        diffuse: Optional[str] = None,
        specular: Optional[str] = None,
        angle: float = 3.141592653589793 / 3,
        exponent: float = 1.0,
        range: Optional[float] = None,
        enabled: bool = True,
        name: Optional[str] = None,
    ) -> "Scene":
        return self.add_light(
            type="spot",
            position=position,
            direction=direction,
            intensity=intensity,
            diffuse=diffuse,
            specular=specular,
            angle=angle,
            exponent=exponent,
            range=range,
            enabled=enabled,
            name=name,
        )

    def add_hemispheric_light(
        self,
        *,
        direction: Sequence[float] = (0, 1, 0),
        intensity: float = 1.0,
        diffuse: Optional[str] = None,
        specular: Optional[str] = None,
        ground_color: Optional[str] = None,
        enabled: bool = True,
        name: Optional[str] = None,
    ) -> "Scene":
        return self.add_light(
            type="hemispheric",
            direction=direction,
            intensity=intensity,
            diffuse=diffuse,
            specular=specular,
            ground_color=ground_color,
            enabled=enabled,
            name=name,
        )

    def add_points(
        self,
        x: Any,
        y: Any = None,
        z: Any = None,
        *,
        color: str | Sequence[str] = "black",
        size: float | None = None,
        alpha: float = 1.0,
        size_mode: str = "world",
    ) -> "Scene":
        return self.add(
            points3d(
                x,
                y=y,
                z=z,
                color=color,
                size=size,
                alpha=alpha,
                size_mode=size_mode,
            )
        )

    def add_spheres(
        self,
        x: Any,
        y: Any = None,
        z: Any = None,
        *,
        radius: float | None = None,
        color: str | Sequence[str] = "gray40",
        alpha: float = 1.0,
        specularity: str = "#000000",
        size_mode: str = "world",
    ) -> "Scene":
        return self.add(
            spheres3d(
                x,
                y=y,
                z=z,
                radius=radius,
                color=color,
                alpha=alpha,
                specularity=specularity,
                size_mode=size_mode,
            )
        )

    def add_segments(
        self,
        x: Any,
        y: Any = None,
        z: Any = None,
        *,
        color: str | Sequence[str] = "black",
        alpha: float = 1.0,
        width: float | None = None,
        size_mode: str = "world",
    ) -> "Scene":
        return self.add(
            segments3d(
                x, y=y, z=z, color=color, alpha=alpha, width=width, size_mode=size_mode
            )
        )

    def add_lines(
        self,
        x: Any,
        y: Any = None,
        z: Any = None,
        *,
        color: str = "black",
        alpha: float = 1.0,
        width: float | None = None,
        size_mode: str = "world",
    ) -> "Scene":
        return self.add(
            lines3d(
                x, y=y, z=z, color=color, alpha=alpha, width=width, size_mode=size_mode
            )
        )

    def add_text(
        self,
        x: Any,
        y: Any = None,
        z: Any = None,
        *,
        texts: str | Sequence[str],
        color: str = "black",
        cex: float = 1.0,
    ) -> "Scene":
        return self.add(text3d(x, y=y, z=z, texts=texts, color=color, cex=cex))

    def add_image_stack(
        self,
        dicom_dir: str | Path,
        *,
        window_center: float | None = None,
        window_width: float | None = None,
        name: str | None = None,
        opacity: float = 1.0,
        clip_meshes: bool = True,
        contours: dict | None = None,
        contour_colors: dict | None = None,
    ) -> "Scene":
        from .dicom import image_stack3d as _image_stack3d
        return self.add(
            _image_stack3d(
                dicom_dir,
                window_center=window_center,
                window_width=window_width,
                name=name,
                opacity=opacity,
                clip_meshes=clip_meshes,
                contours=contours,
                contour_colors=contour_colors,
            )
        )

    def add_plane(
        self,
        coefficients: Sequence[float],
        *,
        color: str = "gray70",
        alpha: float = 0.4,
        size: float | None = None,
    ) -> "Scene":
        return self.add(planes3d(coefficients, color=color, alpha=alpha, size=size))

    def add_model(
        self,
        file: str | Path,
        *,
        name: Optional[str] = None,
        position: Optional[Sequence[float]] = None,
        rotation: Optional[Sequence[float]] = None,
        scaling: Optional[Sequence[float]] = None,
        preserve_materials: bool = True,
    ) -> "Scene":
        """Import a 3D model file and add it to the scene.

        See :func:`import_model3d` for supported formats and details.
        """
        return self.add(
            import_model3d(
                file,
                name=name,
                position=position,
                rotation=rotation,
                scaling=scaling,
                preserve_materials=preserve_materials,
            )
        )

    def model_info(
        self,
        *,
        asset: Any = None,
    ) -> dict[str, Any]:
        return model_info3d(self, asset=asset)

    def set_model_material(
        self,
        material: Any,
        *,
        asset: Any = None,
        target: Any = None,
    ) -> "Scene":
        result = set_model_material3d(self, material, asset=asset, target=target)
        if isinstance(result, Scene):
            self.objects = result.objects
            self.scene = result.scene
            self.interaction = result.interaction
        return self

    def replace_model_geometry(
        self,
        geometry: dict[str, Any],
        *,
        asset: Any = None,
        target: Any = None,
    ) -> "Scene":
        result = replace_model_geometry3d(self, geometry, asset=asset, target=target)
        if isinstance(result, Scene):
            self.objects = result.objects
            self.scene = result.scene
            self.interaction = result.interaction
        return self

    def translate_model_mesh(
        self,
        by: Sequence[float],
        *,
        asset: Any = None,
        target: Any = None,
    ) -> "Scene":
        return self.replace_model_geometry(
            translate_geometry3d(extract_model_geometry3d(self, asset=asset, target=target), by),
            asset=asset,
            target=target,
        )

    def scale_model_mesh(
        self,
        by: float | Sequence[float],
        *,
        asset: Any = None,
        target: Any = None,
    ) -> "Scene":
        return self.replace_model_geometry(
            scale_geometry3d(extract_model_geometry3d(self, asset=asset, target=target), by),
            asset=asset,
            target=target,
        )

    def with_material(self, name: str, material: Any) -> "Scene":
        if not isinstance(name, str) or not name:
            raise ValueError("`name` must be a non-empty string.")
        materials = deepcopy(self.scene.get("materials", {}))
        materials[name] = _normalize_material(material)
        self.scene["materials"] = materials
        return self

    def with_materials(self, materials: dict[str, Any]) -> "Scene":
        if not isinstance(materials, dict):
            raise TypeError("`materials` must be a dict.")
        for name, material in materials.items():
            self.with_material(name, material)
        return self

    def with_standard_material(self, name: str, **kwargs: Any) -> "Scene":
        kwargs.setdefault("name", name)
        return self.with_material(name, standard_material3d(**kwargs))

    def with_pbr_material(self, name: str, **kwargs: Any) -> "Scene":
        kwargs.setdefault("name", name)
        return self.with_material(name, pbr_material3d(**kwargs))

    def with_shader_material(self, name: str, **kwargs: Any) -> "Scene":
        kwargs.setdefault("name", name)
        return self.with_material(name, shader_material3d(**kwargs))

    def with_node_material(self, name: str, **kwargs: Any) -> "Scene":
        kwargs.setdefault("name", name)
        return self.with_material(name, node_material3d(**kwargs))

    def add_lighting_preset(
        self,
        preset: str = "three_point",
        *,
        center: Sequence[float] | None = None,
        radius: float | None = None,
        target: Any = None,
    ) -> "Scene":
        bounds = None
        if center is None or radius is None:
            try:
                bounds = self.bounds(target=target)
            except ValueError:
                bounds = None

        resolved_center = center if center is not None else (
            bounds["center"] if bounds is not None else [0.0, 0.0, 0.0]
        )
        resolved_radius = radius if radius is not None else (
            bounds["radius"] if bounds is not None else 1.0
        )
        return self.add(
            *lighting_preset3d(
                preset,
                center=resolved_center,
                radius=resolved_radius,
            )
        )

    def bounds(
        self,
        *,
        target: Any = None,
    ) -> dict[str, Any]:
        return scene_bounds3d(self, target=target)

    def extract_geometry(
        self,
        *,
        target: Any = None,
    ) -> dict[str, Any]:
        return extract_geometry3d(self, target=target)

    def replace_geometry(
        self,
        geometry: dict[str, Any],
        *,
        target: Any = None,
    ) -> "Scene":
        result = replace_geometry3d(self, geometry, target=target)
        if isinstance(result, Scene):
            self.objects = result.objects
            self.scene = result.scene
            self.interaction = result.interaction
        return self

    def translate_mesh(
        self,
        by: Sequence[float],
        *,
        target: Any = None,
    ) -> "Scene":
        geometry = self.extract_geometry(target=target)
        return self.replace_geometry(
            translate_geometry3d(geometry, by),
            target=target,
        )

    def scale_mesh(
        self,
        by: float | Sequence[float],
        *,
        target: Any = None,
    ) -> "Scene":
        geometry = self.extract_geometry(target=target)
        return self.replace_geometry(
            scale_geometry3d(geometry, by),
            target=target,
        )

    def set_mesh_vertices(
        self,
        vertices: Any,
        *,
        target: Any = None,
    ) -> "Scene":
        result = set_vertices3d(self, vertices, target=target)
        if isinstance(result, Scene):
            self.objects = result.objects
            self.scene = result.scene
            self.interaction = result.interaction
        return self

    def add_morph_target(
        self,
        target_mesh: Any,
        *,
        target: Any = None,
        influence: float = 0,
        name: str | None = None,
    ) -> "Scene":
        mesh, mesh_index, scene = _coerce_geometry_target(self, target=target)
        updated_mesh = morph_target3d(mesh, target_mesh, influence=influence, name=name)
        if scene is not None and mesh_index is not None:
            scene.objects[mesh_index] = updated_mesh
            self.objects = scene.objects
            self.scene = scene.scene
            self.interaction = scene.interaction
        return self

    def add_morph_sequence(
        self,
        meshes: list[Any],
        *,
        target: Any = None,
        name: str | None = None,
        delta: bool = False,
    ) -> "Scene":
        """Build a morph sequence from *meshes* and add it to the scene."""
        seq_mesh = morph_sequence3d(meshes, name=name, delta=delta)
        if target is not None:
            mesh, mesh_index, scene = _coerce_geometry_target(self, target=target)
            seq_mesh["indices"] = mesh["indices"]
            if scene is not None and mesh_index is not None:
                scene.objects[mesh_index] = seq_mesh
                self.objects = scene.objects
                self.scene = scene.scene
                self.interaction = scene.interaction
        else:
            self.objects.append(seq_mesh)
        return self

    def with_animation(
        self,
        *,
        target: Any = None,
        fps: float = 1,
        loop: bool = True,
        autoplay: bool = False,
    ) -> "Scene":
        """Attach interactive playback controls for a morph sequence.

        When *target* is ``None``, all morph-sequence meshes in the scene are
        driven by the same transport bar.  Pass a name, index, or list of
        names/indices to select specific meshes.
        """
        matches: list[tuple[Any, int]] = []
        for i, obj in enumerate(self.objects):
            if not (isinstance(obj, dict) and obj.get("morph_sequence")):
                continue
            if target is None:
                matches.append((obj.get("name", i), obj["morph_sequence"]["num_segments"]))
            elif isinstance(target, (list, tuple)):
                for sel in target:
                    if (isinstance(sel, int) and sel == i) or (isinstance(sel, str) and obj.get("name") == sel):
                        matches.append((obj.get("name", i), obj["morph_sequence"]["num_segments"]))
                        break
            elif (isinstance(target, int) and target == i) or (isinstance(target, str) and obj.get("name") == target):
                matches.append((obj.get("name", i), obj["morph_sequence"]["num_segments"]))
        if not matches:
            raise ValueError("No morph sequence found. Use `morph_sequence3d()` or `add_morph_sequence()` first.")
        num_segments = matches[0][1]
        if len(matches) == 1:
            resolved_target = matches[0][0]
        else:
            resolved_target = None  # null → JS drives all morph_sequence meshes
        self.scene["animation"] = {
            "type": "morph_sequence",
            "mesh_target": resolved_target,
            "num_segments": num_segments,
            "fps": float(fps),
            "loop": bool(loop),
            "autoplay": bool(autoplay),
        }
        return self

    def set_mesh_material(
        self,
        material: Any,
        *,
        target: Any = None,
    ) -> "Scene":
        result = set_material3d(self, material, target=target)
        if isinstance(result, Scene):
            self.objects = result.objects
            self.scene = result.scene
            self.interaction = result.interaction
        return self

    def with_axes(self, axes: bool = True, *, nticks: Optional[int] = None) -> "Scene":
        self.scene["axes"] = bool(axes)
        if nticks is not None:
            self.scene["nticks"] = int(nticks)
        return self

    def with_view(
        self,
        *,
        zoom: Optional[float] = None,
        user_matrix: Optional[Sequence[Sequence[float]]] = None,
        bg: Optional[str] = None,
        camera: Optional[dict[str, Any]] = None,
    ) -> "Scene":
        view = deepcopy(self.scene.get("view", _default_view()))
        if zoom is not None:
            view["zoom"] = float(zoom)
        if user_matrix is not None:
            view["userMatrix"] = _normalize_matrix4(user_matrix, name="user_matrix")
        if bg is not None:
            view["bg"] = _normalize_color(bg)
        if camera is not None:
            next_camera = deepcopy(view.get("camera", {}))
            if "alpha" in camera:
                next_camera["alpha"] = float(camera["alpha"])
            if "beta" in camera:
                next_camera["beta"] = float(camera["beta"])
            if "radius" in camera:
                next_camera["radius"] = float(camera["radius"])
            if "target" in camera:
                next_camera["target"] = _normalize_vector3(camera["target"], name="camera.target")
            view["camera"] = next_camera
        self.scene["view"] = view
        return self

    def with_background(self, color: str) -> "Scene":
        return self.with_view(bg=color)

    def with_sync(
        self,
        group: Optional[str] = None,
        *,
        camera: bool = True,
    ) -> "Scene":
        """Link this scene's camera to other scenes in the same sync group.

        Scenes that share the same *group* string will mirror each other's
        camera position, so rotating one rotates all of them.  Pass
        ``camera=False`` to disable camera sync while keeping the group
        membership (useful if you later add other sync channels).

        If *group* is ``None``, a random group name is generated — store it
        and pass the same string to the other scene::

            gid = "my-comparison"
            scene_a.with_sync(gid).show(...)
            scene_b.with_sync(gid).show(...)
        """
        if group is None:
            import random
            group = f"sync-{random.randint(1, 10**9)}"
        self.scene["sync"] = {"group": group, "camera": camera}
        return self

    def with_camera(
        self,
        *,
        alpha: Optional[float] = None,
        beta: Optional[float] = None,
        radius: Optional[float] = None,
        target: Optional[Sequence[float]] = None,
    ) -> "Scene":
        camera: dict[str, Any] = {}
        if alpha is not None:
            camera["alpha"] = float(alpha)
        if beta is not None:
            camera["beta"] = float(beta)
        if radius is not None:
            camera["radius"] = float(radius)
        if target is not None:
            camera["target"] = list(target)
        return self.with_view(camera=camera)

    def with_title(
        self,
        main: Optional[str] = None,
        *,
        sub: Optional[str] = None,
        xlab: Optional[str] = None,
        ylab: Optional[str] = None,
        zlab: Optional[str] = None,
        color: Optional[str] = None,
        cex: Optional[float] = None,
    ) -> "Scene":
        title = deepcopy(self.scene.get("title", {}))
        title.update(
            _normalize_title_dict(
                main=main,
                sub=sub,
                xlab=xlab,
                ylab=ylab,
                zlab=zlab,
                color=color,
                cex=cex,
            )
        )
        self.scene["title"] = title
        return self

    def with_scale_bar(
        self,
        length: float,
        *,
        units: str = "mm",
        custom_units: Optional[str] = None,
        label: Optional[str] = None,
        position: str | Sequence[float] = "bottomleft",
    ) -> "Scene":
        self.scene["scale_bar"] = _normalize_scale_bar_dict(
            length=length,
            units=units,
            custom_units=custom_units,
            label=label,
            position=position,
        )
        return self

    def with_postprocess(self, *effects: dict[str, Any]) -> "Scene":
        if not effects:
            self.scene["postprocess"] = []
        else:
            self.scene["postprocess"] = _normalize_postprocesses(list(effects))
        return self

    def with_depth_of_field(
        self,
        *,
        focus_distance: float | None = None,
        f_stop: float | None = None,
        focal_length: float | None = None,
        blur_level: str = "low",
    ) -> "Scene":
        effect = dof3d(
            focus_distance=focus_distance,
            f_stop=f_stop,
            focal_length=focal_length,
            blur_level=blur_level,
        )
        effects = list(self.scene.get("postprocess") or [])
        effects.append(effect)
        self.scene["postprocess"] = effects
        return self

    def with_clipping(
        self,
        *,
        x: float,
        y: float,
        z: float,
        material: str | None = None,
        enabled: bool = True,
    ) -> "Scene":
        self.scene["clipping"] = _normalize_clipping_dict(
            enabled=enabled,
            x=x,
            y=y,
            z=z,
            material=material,
        )
        return self

    # -- field kit: playback, views, camera presets, render (see fieldkit.py) --

    def with_playback(
        self,
        n_phases: int,
        *,
        fps: float = 12.0,
        phase: float = 0.0,
        autoplay: bool = False,
        loop: bool = True,
        marks: Optional[Sequence[Any]] = None,
        transport: Any = True,
    ) -> "Scene":
        """One clock for every animated surface: ``n_phases`` frames at ``fps``.

        ``marks`` are named phases (``[(5, "ES"), ...]`` or dicts with ``at`` / ``label``)
        shown as jump buttons and ticks. ``transport`` shows the play / pause + scrub bar
        (``False`` to hide, or ``{"position": "top"|"bottom", "overlay": bool, "theme": {...}}``).
        """
        n = int(n_phases)
        if n < 1:
            raise ValueError("n_phases must be at least 1")
        clean_marks = []
        for mark in marks or []:
            if isinstance(mark, dict):
                clean_marks.append({"at": float(mark["at"]), "label": str(mark.get("label", mark["at"]))})
            else:
                at, label = mark
                clean_marks.append({"at": float(at), "label": str(label)})
        playback: dict[str, Any] = {
            "n_phases": n,
            "fps": float(fps),
            "phase": float(phase),
            "autoplay": bool(autoplay),
            "loop": bool(loop),
            "marks": clean_marks,
            "transport": transport if isinstance(transport, bool) else dict(transport),
        }
        self.scene["playback"] = playback
        return self

    def with_camera_presets(
        self,
        presets: dict[str, dict[str, Any]],
        *,
        preset: Optional[str] = None,
        target: Optional[Sequence[float]] = None,
        distance: Optional[float] = None,
        fov_deg: Optional[float] = None,
        near: Optional[float] = None,
        far: Optional[float] = None,
        tween_ms: Optional[float] = None,
        show_presets: bool = True,
    ) -> "Scene":
        """Named camera poses (``camera_preset3d``) shared by all views, plus the lens.

        ``preset`` is the starting pose. ``show_presets`` draws a button bar for them.
        """
        if preset is not None and preset not in presets:
            raise ValueError(f"unknown preset {preset!r}")
        camera: dict[str, Any] = dict(self.scene.get("camera") or {})
        camera["presets"] = {str(k): dict(v) for k, v in presets.items()}
        camera["show_presets"] = bool(show_presets)
        optional = {
            "preset": preset,
            "target": [float(c) for c in target] if target is not None else None,
            "distance": float(distance) if distance is not None else None,
            "fov_deg": float(fov_deg) if fov_deg is not None else None,
            "near": float(near) if near is not None else None,
            "far": float(far) if far is not None else None,
            "tween_ms": float(tween_ms) if tween_ms is not None else None,
        }
        camera.update({k: v for k, v in optional.items() if v is not None})
        self.scene["camera"] = camera
        return self

    def with_views(
        self,
        *views: dict[str, Any],
        layout: Optional[Sequence[str]] = None,
        gap_px: Optional[float] = None,
    ) -> "Scene":
        """Several side-by-side views (``view3d``) of this scene with one shared camera.

        ``layout`` picks which views show, in order (default: all). The JS API's
        ``setLayout`` changes it live, e.g. one view or "compare all three".
        """
        names = [str(v["name"]) for v in views]
        if len(set(names)) != len(names):
            raise ValueError("view names must be unique")
        if layout is not None and any(n not in names for n in layout):
            raise ValueError("layout names a view that does not exist")
        self.scene["views"] = [dict(v) for v in views]
        lay: dict[str, Any] = {}
        if layout is not None:
            lay["views"] = [str(n) for n in layout]
        if gap_px is not None:
            lay["gap_px"] = float(gap_px)
        if lay:
            self.scene["layout"] = lay
        return self

    def with_geometries(self, **geometries: Any) -> "Scene":
        """Named per-phase vertex sources that several primitives can share by name."""
        from .fieldkit import _source

        store = dict(self.scene.get("geometries") or {})
        for name, value in geometries.items():
            src = _source(value, encode=True, name=name)
            store[name] = src if isinstance(src, (str, dict)) else {"phases": src}
        self.scene["geometries"] = store
        return self

    def with_render(
        self,
        *,
        tone_mapping: str = "aces",
        exposure: float = 1.0,
        device_pixel_ratio: Any = "auto",
        max_device_pixel_ratio: float = 2.0,
        light_rig: Optional[dict[str, Any]] = None,
        background: Optional[str] = None,
        theme: Optional[dict[str, Any]] = None,
        post_message: bool = False,
    ) -> "Scene":
        """Colour pipeline and lights for field-kit primitives.

        ``tone_mapping="aces"`` with sRGB output matches three.js / react-three-fiber
        defaults; ``"none"`` gives the raw colours. ``light_rig`` is
        ``{"ambient": {color, intensity}, "hemisphere": {sky, ground, intensity, direction},
        "directional": [{position, color, intensity}, ...]}`` in three.js units.
        ``theme`` styles the overlays (background, color, muted, accent, border, track,
        font). ``post_message`` lets a host page drive the widget with ``postMessage``.
        """
        if tone_mapping not in ("aces", "none"):
            raise ValueError("tone_mapping must be 'aces' or 'none'")
        render: dict[str, Any] = {
            "tone_mapping": tone_mapping,
            "exposure": float(exposure),
            "device_pixel_ratio": device_pixel_ratio,
            "max_device_pixel_ratio": float(max_device_pixel_ratio),
        }
        if light_rig is not None:
            render["light_rig"] = deepcopy(light_rig)
        self.scene["render"] = render
        if background is not None:
            self.scene.setdefault("view", {})["bg"] = background
        if theme is not None:
            self.scene["theme"] = deepcopy(theme)
        if post_message:
            self.scene["api"] = {"post_message": True}
        return self

    def show(
        self,
        *,
        width: int = 900,
        height: int = 700,
        renderer: str | None = None,
    ) -> "BabylonWidget":
        if renderer is None:
            renderer = "anywidget" if anywidget is not None else "iframe"
        widget = render_scene3d(self, width=width, height=height, renderer=renderer)
        _display_in_notebook(widget)
        return widget

    def save_html(
        self,
        path: str | Path,
        *,
        width: int = 900,
        height: int = 700,
    ) -> Path:
        widget = BabylonHTMLWidget(scene=self, width=width, height=height)
        return widget.save_html(path)

    def snapshot(
        self,
        filename: str | Path = "snapshot3d.png",
        *,
        timeout: float = 10.0,
        vwidth: Optional[int] = None,
        vheight: Optional[int] = None,
        delay: float = 0.5,
    ) -> Path:
        return snapshot3d(
            filename,
            widget=self,
            timeout=timeout,
            vwidth=vwidth,
            vheight=vheight,
            delay=delay,
        )

    def pose(
        self,
        *,
        width: int = 900,
        height: int = 700,
    ) -> "BabylonWidget":
        from .interaction import create_pose_3d

        return create_pose_3d(self, width=width, height=height)

    def edit(
        self,
        *,
        width: Optional[int] = None,
        height: Optional[int] = None,
        renderer: Optional[str] = None,
    ) -> Any:
        from .interaction import edit_scene3d

        widget = edit_scene3d(
            self,
            width=width,
            height=height,
            renderer=renderer,
        )
        return widget

    def to_payload(self) -> dict[str, Any]:
        return {
            "objects": deepcopy(self.objects),
            "scene": deepcopy(self.scene),
            "interaction": deepcopy(self.interaction),
        }

    def to_spec(self) -> dict[str, Any]:
        payload = self.to_payload()
        payload["schema"] = {
            "name": SCHEMA_NAME,
            "version": SCHEMA_VERSION,
        }
        return payload

    def to_json(self, *, indent: Optional[int] = 2) -> str:
        return json.dumps(self.to_spec(), indent=indent)


def _widget_html(scene: Scene, width: int, height: int, element_id: str) -> str:
    payload = json.dumps(scene.to_payload())
    div_id = f"{element_id}-canvas"
    err_id = f"{element_id}-err"
    return f"""
<div id="{escape(element_id)}" style="width:{width}px; height:{height}px; max-width:100%; position:relative;">
  <canvas id="{escape(div_id)}" width="{width}" height="{height}" style="width:100%; height:100%; display:block;"></canvas>
  <div id="{escape(element_id)}-scalebar" style="position:absolute; z-index:9; pointer-events:none; display:none;"></div>
  <div id="{escape(err_id)}" style="display:none; position:absolute; inset:0; background:#1e1e1e; color:#f87171;
       font-family:monospace; font-size:13px; padding:16px; white-space:pre-wrap; overflow:auto;"></div>
</div>
<script>
(function() {{
  var errEl = document.getElementById({json.dumps(err_id)});
  function showError(msg) {{
    if (errEl) {{ errEl.style.display = "block"; errEl.textContent = msg; }}
    console.error("[Babylonian]", msg);
  }}
  try {{ initScene(); }} catch(e) {{ showError("BabylonJS init error:\\n" + e); }}
  function initScene() {{
  var canvas = document.getElementById({json.dumps(div_id)});
  if (!canvas) return;
  var payload = {payload};
  var engine = new BABYLON.Engine(canvas, true, {{ preserveDrawingBuffer: true, stencil: true }});
  var scene = new BABYLON.Scene(engine);
  scene.useRightHandedSystem = true;
  var bg = (payload.scene && payload.scene.view && payload.scene.view.bg) || "#FAFAFA";
  scene.clearColor = BABYLON.Color4.FromHexString(bg + "FF".slice(bg.length === 7 ? 0 : 2));
  var camera = new BABYLON.ArcRotateCamera("camera", -Math.PI / 2, Math.PI / 2.4, 8, new BABYLON.Vector3(0, 0, 0), scene);
  camera.fov = 0.6;
  camera.minZ = 0.01;
  camera.wheelPrecision = 12;
  camera.wheelDeltaPercentage = 0.08;
  camera.attachControl(canvas, true);
  var hemi = new BABYLON.HemisphericLight("default-hemi", new BABYLON.Vector3(0, 1, 0), scene);
  hemi.intensity = 0.9;
  var key = new BABYLON.DirectionalLight("default-key", new BABYLON.Vector3(-0.5, -1, 0.2), scene);
  key.intensity = 0.35;
  function color3(value, fallback) {{
    if (typeof value === "string" && value.length) {{
      try {{
        return BABYLON.Color3.FromHexString(value);
      }} catch (err) {{
        return fallback;
      }}
    }}
    return fallback;
  }}
  function makeGradientTexture(colors, w, h) {{
    var canvas = document.createElement("canvas");
    canvas.width = w || 256; canvas.height = h || 1;
    var ctx = canvas.getContext("2d");
    var grad = ctx.createLinearGradient(0, 0, canvas.width, 0);
    for (var ci = 0; ci < colors.length; ci++) {{
      grad.addColorStop(ci / Math.max(colors.length - 1, 1), colors[ci]);
    }}
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    var tex = new BABYLON.DynamicTexture("gradTex", {{ width: canvas.width, height: canvas.height }}, scene, false);
    var tctx = tex.getContext();
    tctx.drawImage(canvas, 0, 0);
    tex.update(false);
    return tex;
  }}
  function applyPrimitiveMaterial(mesh, primitive) {{
    var spec = primitive.material;
    if (spec && spec.type === "shader") {{
      var shaderName = spec.name || (mesh.name + "-shader");
      var uniformNames = ["worldViewProjection"];
      var samplerNames = [];
      if (spec.uniforms) uniformNames = uniformNames.concat(Object.keys(spec.uniforms));
      if (spec.textures) samplerNames = Object.keys(spec.textures);
      uniformNames = Array.from(new Set(uniformNames));
      BABYLON.Effect.ShadersStore[shaderName + "VertexShader"] = spec.vertex;
      BABYLON.Effect.ShadersStore[shaderName + "FragmentShader"] = spec.fragment;
      var shaderMat = new BABYLON.ShaderMaterial(
        shaderName, scene,
        {{ vertex: shaderName, fragment: shaderName }},
        {{ attributes: spec.attributes || ["position", "normal"], uniforms: uniformNames, samplers: samplerNames }}
      );
      if (spec.uniforms) {{
        Object.keys(spec.uniforms).forEach(function(k) {{
          var v = spec.uniforms[k];
          if (typeof v === "number") shaderMat.setFloat(k, v);
          else if (Array.isArray(v) && v.length === 3) shaderMat.setVector3(k, new BABYLON.Vector3(v[0], v[1], v[2]));
          else if (Array.isArray(v) && v.length === 4) shaderMat.setVector4(k, new BABYLON.Vector4(v[0], v[1], v[2], v[3]));
        }});
      }}
      if (spec.textures) {{
        Object.keys(spec.textures).forEach(function(k) {{
          var tSpec = spec.textures[k];
          if (tSpec && tSpec.type === "gradient" && tSpec.colors) {{
            var tex = makeGradientTexture(tSpec.colors, tSpec.width || 256, tSpec.height || 1);
            shaderMat.setTexture(k, tex);
          }}
        }});
      }}
      shaderMat.backFaceCulling = spec.backface_culling !== undefined ? !!spec.backface_culling : false;
      if (spec.alpha !== undefined) {{
        shaderMat.alpha = Number(spec.alpha);
        if (shaderMat.alpha < 1) {{
          shaderMat.needDepthPrePass = true;
          shaderMat.needAlphaBlending = function() {{ return true; }};
          shaderMat.alphaMode = BABYLON.Engine.ALPHA_COMBINE;
        }}
      }}
      mesh.material = shaderMat;
      if (primitive.wireframe) shaderMat.wireframe = true;
      return;
    }}
    var material = new BABYLON.StandardMaterial(mesh.name + "-material", scene);
    material.backFaceCulling = true;
    material.diffuseColor = color3(primitive.color, new BABYLON.Color3(0.85, 0.85, 0.85));
    material.specularColor = color3(primitive.specularity, new BABYLON.Color3(0, 0, 0));
    if (primitive.alpha !== undefined) {{
      material.alpha = Number(primitive.alpha);
      if (material.alpha < 1) {{
        material.needDepthPrePass = true;
      }}
    }}
    if (primitive.wireframe) {{
      material.wireframe = true;
    }}
    mesh.material = material;
  }}
  function applyView(view) {{
    if (!view) return;
    if (view.camera) {{
      if (view.camera.target) {{
        camera.setTarget(new BABYLON.Vector3(view.camera.target[0], view.camera.target[1], view.camera.target[2]));
      }}
      if (view.camera.alpha !== undefined) camera.alpha = view.camera.alpha;
      if (view.camera.beta !== undefined) camera.beta = view.camera.beta;
      if (view.camera.radius !== undefined) camera.radius = view.camera.radius;
      return;
    }}
    if (view.zoom !== undefined && Number(view.zoom) > 0) {{
      camera.radius = Math.max(8 / Number(view.zoom), 0.01);
    }}
  }}
  function emitHostEvent(eventName, value) {{
    var payload = {{
      source: "babylonian",
      widgetId: {json.dumps(element_id)},
      event: eventName,
      value: value
    }};
    try {{
      window.dispatchEvent(new CustomEvent("babylonian-host-event", {{ detail: payload }}));
    }} catch (err) {{}}
    try {{
      if (window.parent && window.parent !== window && typeof window.parent.postMessage === "function") {{
        window.parent.postMessage(payload, "*");
      }}
    }} catch (err) {{}}
  }}
  function currentPar3dState() {{
    var target = camera.getTarget();
    return {{
      zoom: camera.radius > 0 ? 8 / camera.radius : 0.05,
      bg: bg,
      camera: {{
        alpha: camera.alpha,
        beta: camera.beta,
        radius: camera.radius,
        target: [target.x, target.y, target.z]
      }}
    }};
  }}
  function currentSceneState() {{
    var nextPayload = JSON.parse(JSON.stringify(payload || {{}}));
    if (!nextPayload.scene) {{
      nextPayload.scene = {{}};
    }}
    nextPayload.scene.view = currentPar3dState();
    return nextPayload;
  }}
  var publishViewStateHandle = null;
  function scheduleHostStatePublish() {{
    if (publishViewStateHandle !== null) {{
      return;
    }}
    publishViewStateHandle = window.requestAnimationFrame(function() {{
      publishViewStateHandle = null;
      emitHostEvent("par3d", currentPar3dState());
      emitHostEvent("scene_state", currentSceneState());
    }});
  }}
  function renderAxes(radius) {{
    if (!payload.scene || payload.scene.axes === false) return;
    var size = Math.max(radius * 1.25, 1);
    BABYLON.MeshBuilder.CreateLineSystem("axes", {{
      lines: [
        [new BABYLON.Vector3(0, 0, 0), new BABYLON.Vector3(size, 0, 0)],
        [new BABYLON.Vector3(0, 0, 0), new BABYLON.Vector3(0, size, 0)],
        [new BABYLON.Vector3(0, 0, 0), new BABYLON.Vector3(0, 0, size)]
      ],
      colors: [
        [new BABYLON.Color4(0.73, 0.11, 0.11, 1), new BABYLON.Color4(0.73, 0.11, 0.11, 1)],
        [new BABYLON.Color4(0.02, 0.47, 0.34, 1), new BABYLON.Color4(0.02, 0.47, 0.34, 1)],
        [new BABYLON.Color4(0.11, 0.30, 0.85, 1), new BABYLON.Color4(0.11, 0.30, 0.85, 1)]
      ]
    }}, scene);
  }}
  function renderBoundingBox(min, max) {{
    if (!payload.scene || payload.scene.axes === false) return;
    var boxColor = new BABYLON.Color4(0.58, 0.64, 0.72, 1);
    var corners = [
      new BABYLON.Vector3(min.x, min.y, min.z),
      new BABYLON.Vector3(max.x, min.y, min.z),
      new BABYLON.Vector3(max.x, max.y, min.z),
      new BABYLON.Vector3(min.x, max.y, min.z),
      new BABYLON.Vector3(min.x, min.y, max.z),
      new BABYLON.Vector3(max.x, min.y, max.z),
      new BABYLON.Vector3(max.x, max.y, max.z),
      new BABYLON.Vector3(min.x, max.y, max.z)
    ];
    var edges = [
      [0, 1], [1, 2], [2, 3], [3, 0],
      [4, 5], [5, 6], [6, 7], [7, 4],
      [0, 4], [1, 5], [2, 6], [3, 7]
    ];
    BABYLON.MeshBuilder.CreateLineSystem("bbox", {{
      lines: edges.map(function(edge) {{
        return [corners[edge[0]], corners[edge[1]]];
      }}),
      colors: edges.map(function() {{
        return [boxColor, boxColor];
      }})
    }}, scene);
  }}
  var scaleBarEl = document.getElementById({json.dumps(f"{element_id}-scalebar")});
  function renderScaleBar() {{
    var sb = payload.scene && payload.scene.scale_bar;
    if (!sb || !sb.enabled || !sb.length) {{ scaleBarEl.style.display = "none"; return; }}
    var V3 = BABYLON.Vector3;
    var center = (min.x !== Infinity) ? min.add(max).scale(0.5) : V3.Zero();
    var viewMat = camera.getViewMatrix();
    var projMat = camera.getProjectionMatrix();
    var vp = camera.viewport.toGlobal(engine.getRenderWidth(), engine.getRenderHeight());
    var right = V3.TransformNormal(V3.Right(), camera.getWorldMatrix());
    right.normalize();
    var hl = sb.length / 2;
    var p1 = center.add(right.scale(-hl));
    var p2 = center.add(right.scale(hl));
    var s1 = V3.Project(p1, BABYLON.Matrix.Identity(), viewMat.multiply(projMat), vp);
    var s2 = V3.Project(p2, BABYLON.Matrix.Identity(), viewMat.multiply(projMat), vp);
    var pxLen = Math.abs(s2.x - s1.x);
    if (pxLen < 2 || !isFinite(pxLen)) {{ scaleBarEl.style.display = "none"; return; }}
    var unitLabel = "";
    if (sb.units === "other" && sb.custom_units) unitLabel = sb.custom_units;
    else if (sb.units) unitLabel = sb.units;
    var text = sb.label || (sb.length + " " + unitLabel).trim();
    var svgW = Math.round(pxLen), tickH = 14;
    var svg = '<svg width="' + svgW + '" height="' + (tickH+2) + '" xmlns="http://www.w3.org/2000/svg">'
      + '<line x1="0" y1="' + tickH + '" x2="' + svgW + '" y2="' + tickH + '" stroke="#222" stroke-width="2"/>'
      + '<line x1="1" y1="' + (tickH-8) + '" x2="1" y2="' + tickH + '" stroke="#222" stroke-width="2"/>'
      + '<line x1="' + (svgW-1) + '" y1="' + (tickH-8) + '" x2="' + (svgW-1) + '" y2="' + tickH + '" stroke="#222" stroke-width="2"/>'
      + '</svg>';
    scaleBarEl.innerHTML = '<div style="display:inline-block;background:rgba(255,255,255,0.88);border-radius:4px;'
      + 'padding:4px 10px 6px;box-shadow:0 1px 3px rgba(0,0,0,0.25);font-family:Menlo,Monaco,Consolas,monospace;'
      + 'font-size:12px;color:#222;text-align:center;">' + svg + '<div style="margin-top:2px;">' + text + '</div></div>';
    scaleBarEl.style.display = "block";
    scaleBarEl.style.left = "auto"; scaleBarEl.style.right = "auto";
    scaleBarEl.style.top = "auto"; scaleBarEl.style.bottom = "auto";
    var pos = sb.position || "bottomright";
    if (Array.isArray(pos)) {{ scaleBarEl.style.left = pos[0]+"px"; scaleBarEl.style.top = pos[1]+"px"; }}
    else {{
      if (pos.indexOf("bottom") >= 0) scaleBarEl.style.bottom = "48px"; else scaleBarEl.style.top = "12px";
      if (pos.indexOf("left") >= 0) scaleBarEl.style.left = "12px"; else scaleBarEl.style.right = "12px";
    }}
  }}
  // --- asset loading helpers ---
  function b64ToBlob(b64, mime) {{
    var bin = atob(b64);
    var arr = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
    return new Blob([arr], {{ type: mime || "application/octet-stream" }});
  }}
  function mimeForFormat(fmt) {{
    var m = {{ obj:"model/obj", gltf:"model/gltf+json", glb:"model/gltf-binary", stl:"model/stl", ply:"application/x-ply" }};
    return m[fmt] || "application/octet-stream";
  }}
  function loadAsset(object) {{
    return new Promise(function(resolve, reject) {{
      var mainBlob = b64ToBlob(object.data_b64, mimeForFormat(object.format));
      var mainUrl = URL.createObjectURL(mainBlob);
      var companionMap = {{}};
      if (object.companion_files) {{
        Object.keys(object.companion_files).forEach(function(fname) {{
          companionMap[fname] = URL.createObjectURL(b64ToBlob(object.companion_files[fname]));
        }});
      }}
      var origPreprocess = BABYLON.Tools.PreprocessUrl;
      BABYLON.Tools.PreprocessUrl = function(url) {{
        var parts = url.split("/"); var basename = parts[parts.length-1].split("?")[0];
        if (companionMap[basename]) return companionMap[basename];
        return origPreprocess ? origPreprocess(url) : url;
      }};
      BABYLON.SceneLoader.LoadAssetContainer("", mainUrl, scene, function(container) {{
        BABYLON.Tools.PreprocessUrl = origPreprocess;
        var root = new BABYLON.TransformNode(object.name || "asset", scene);
        container.meshes.forEach(function(m) {{ if (!m.parent) m.parent = root; }});
        if (object.position) root.position = new BABYLON.Vector3(object.position[0], object.position[1], object.position[2]);
        if (object.rotation) root.rotation = new BABYLON.Vector3(object.rotation[0], object.rotation[1], object.rotation[2]);
        if (object.scaling) root.scaling = new BABYLON.Vector3(object.scaling[0], object.scaling[1], object.scaling[2]);
        if (object.preserve_materials === false) {{
          container.meshes.forEach(function(m) {{ applyPrimitiveMaterial(m, object); }});
        }}
        container.addAllToScene();
        container.meshes.forEach(function(m) {{
          if (!m.getBoundingInfo) return;
          m.computeWorldMatrix(true);
          var box = m.getBoundingInfo().boundingBox;
          min = BABYLON.Vector3.Minimize(min, box.minimumWorld);
          max = BABYLON.Vector3.Maximize(max, box.maximumWorld);
        }});
        resolve();
      }}, null, function(_scene, msg) {{
        BABYLON.Tools.PreprocessUrl = origPreprocess;
        reject(new Error(msg || "Asset load failed"));
      }}, "." + (object.format || "glb"));
    }});
  }}
  // --- process objects ---
  var hasCustomLights = false;
  var min = new BABYLON.Vector3(Infinity, Infinity, Infinity);
  var max = new BABYLON.Vector3(-Infinity, -Infinity, -Infinity);
  var assetPromises = [];
  var _imageStacks = [];
  (payload.objects || []).forEach(function(object, index) {{
    if (object.type === "light3d") {{
      hasCustomLights = true;
      var lightType = object.light_type || "hemispheric";
      var direction = object.direction || [0, lightType === "hemispheric" ? 1 : -1, 0];
      var position = object.position || [0, 1, 0];
      var light;
      if (lightType === "point") {{
        light = new BABYLON.PointLight(object.name || ("light" + index), new BABYLON.Vector3(position[0], position[1], position[2]), scene);
      }} else if (lightType === "directional") {{
        light = new BABYLON.DirectionalLight(object.name || ("light" + index), new BABYLON.Vector3(direction[0], direction[1], direction[2]), scene);
        light.position = new BABYLON.Vector3(position[0], position[1], position[2]);
      }} else if (lightType === "spot") {{
        light = new BABYLON.SpotLight(
          object.name || ("light" + index),
          new BABYLON.Vector3(position[0], position[1], position[2]),
          new BABYLON.Vector3(direction[0], direction[1], direction[2]),
          object.angle === undefined ? Math.PI / 3 : Number(object.angle),
          object.exponent === undefined ? 1 : Number(object.exponent),
          scene
        );
      }} else {{
        light = new BABYLON.HemisphericLight(object.name || ("light" + index), new BABYLON.Vector3(direction[0], direction[1], direction[2]), scene);
      }}
      if (object.intensity !== undefined) light.intensity = Number(object.intensity);
      if (object.diffuse) light.diffuse = color3(object.diffuse, light.diffuse);
      if (object.specular) light.specular = color3(object.specular, light.specular);
      return;
    }}
    if (object.type === "asset3d") {{
      assetPromises.push(loadAsset(object));
      return;
    }}
    if (object.type === "segments3d") {{
      var pts = object.points || [];
      var segAlpha = object.alpha === undefined ? 1 : Number(object.alpha);
      var segColor = object.color || "#888888";
      var c3 = BABYLON.Color3.FromHexString(typeof segColor === "string" ? segColor : (Array.isArray(segColor) ? segColor[0] : "#888888"));
      var segLines = [];
      for (var si = 0; si < pts.length; si += 2) {{
        segLines.push([
          new BABYLON.Vector3(pts[si][0], pts[si][1], pts[si][2]),
          new BABYLON.Vector3(pts[si+1][0], pts[si+1][1], pts[si+1][2])
        ]);
      }}
      if (segLines.length) {{
        var segMesh = BABYLON.MeshBuilder.CreateLineSystem(
          object.name || ("seg" + index),
          {{ lines: segLines, updatable: false }},
          scene
        );
        segMesh.color = c3;
        segMesh.alpha = segAlpha;
        segMesh.isPickable = false;
      }}
      return;
    }}
    if (object.type === "image_stack3d") {{
      // Static viewer port of the widget's image-stack renderer: textured
      // slice planes, slice/phase sliders, contour lines.  Mesh clipping
      // and animation-synced playback need the interactive widget.
      var stName = object.name || ("image_stack3d_" + index);
      var stSlices = object.slices || [];
      var stPhases = object.num_phases || 1;
      var stOpacity = object.opacity === undefined ? 1 : Number(object.opacity);
      var stEntry = {{ planes: [], textures: [], contours: [], numSlices: stSlices.length, numPhases: stPhases }};
      stSlices.forEach(function(sliceDef, si) {{
        var ps = sliceDef.pixel_spacing || [1, 1];
        var planeWidth = sliceDef.columns * ps[1];
        var planeHeight = sliceDef.rows * ps[0];
        var planeMesh = BABYLON.MeshBuilder.CreatePlane(
          stName + "-slice-" + si, {{ width: planeWidth, height: planeHeight }}, scene
        );
        // ImagePositionPatient is the top-left corner; offset to the center
        var pos = sliceDef.position, rd = sliceDef.row_direction, cd = sliceDef.col_direction;
        planeMesh.position = new BABYLON.Vector3(
          pos[0] + rd[0] * planeWidth * 0.5 + cd[0] * planeHeight * 0.5,
          pos[1] + rd[1] * planeWidth * 0.5 + cd[1] * planeHeight * 0.5,
          pos[2] + rd[2] * planeWidth * 0.5 + cd[2] * planeHeight * 0.5
        );
        var rowVec = new BABYLON.Vector3(rd[0], rd[1], rd[2]);
        var colVec = new BABYLON.Vector3(cd[0], cd[1], cd[2]);
        var normVec = BABYLON.Vector3.Cross(rowVec, colVec);
        normVec.normalize();
        planeMesh.rotationQuaternion = BABYLON.Quaternion.FromRotationMatrix(BABYLON.Matrix.FromValues(
          rowVec.x, rowVec.y, rowVec.z, 0,
          colVec.x, colVec.y, colVec.z, 0,
          normVec.x, normVec.y, normVec.z, 0,
          0, 0, 0, 1
        ));
        var stMat = new BABYLON.StandardMaterial(stName + "-mat-" + si, scene);
        stMat.disableLighting = true;
        stMat.backFaceCulling = false;
        stMat.alpha = stOpacity;
        var sliceTextures = [];
        for (var pi = 0; pi < stPhases; pi++) {{
          var stUri = sliceDef.images && sliceDef.images[pi];
          sliceTextures.push(stUri ? new BABYLON.Texture(
            stUri, scene, false, true, BABYLON.Texture.BILINEAR_SAMPLINGMODE
          ) : null);
        }}
        if (sliceTextures[0]) stMat.emissiveTexture = sliceTextures[0];
        planeMesh.material = stMat;
        planeMesh.isVisible = (si === 0);
        planeMesh.isPickable = false;
        planeMesh.computeWorldMatrix(true);
        var pbox = planeMesh.getBoundingInfo().boundingBox;
        min = BABYLON.Vector3.Minimize(min, pbox.minimumWorld);
        max = BABYLON.Vector3.Maximize(max, pbox.maximumWorld);
        stEntry.planes.push(planeMesh);
        stEntry.textures.push(sliceTextures);
      }});
      if (object.contours) {{
        var cColors = object.contour_colors || {{}};
        Object.keys(object.contours).forEach(function(cName) {{
          var cData = object.contours[cName] || [];
          var cCol3 = BABYLON.Color3.FromHexString(cColors[cName] || "#ffffff");
          cData.forEach(function(phaseRow, cpi) {{
            if (!stEntry.contours[cpi]) stEntry.contours[cpi] = [];
            (phaseRow || []).forEach(function(cPts, csi) {{
              if (!stEntry.contours[cpi][csi]) stEntry.contours[cpi][csi] = [];
              if (cPts && cPts.length >= 2) {{
                var lineMesh = BABYLON.MeshBuilder.CreateLines(
                  stName + "-contour-" + cName + "-p" + cpi + "-s" + csi,
                  {{ points: cPts.map(function(p) {{ return new BABYLON.Vector3(p[0], p[1], p[2]); }}) }},
                  scene
                );
                lineMesh.color = cCol3;
                lineMesh.isPickable = false;
                lineMesh.isVisible = (cpi === 0 && csi === 0);
                stEntry.contours[cpi][csi].push(lineMesh);
              }}
            }});
          }});
        }});
      }}
      _imageStacks.push(stEntry);
      return;
    }}
    if (object.type !== "mesh3d") return;
    var mesh = new BABYLON.Mesh(object.name || ("mesh" + index), scene);
    var vertexData = new BABYLON.VertexData();
    var normals = [];
    vertexData.positions = object.vertices;
    vertexData.indices = object.indices;
    if (object.normals && Array.isArray(object.normals) && object.normals.length) {{
      normals = object.normals;
    }} else {{
      BABYLON.VertexData.ComputeNormals(vertexData.positions, vertexData.indices, normals);
    }}
    vertexData.normals = normals;
    vertexData.applyToMesh(mesh, true);
    applyPrimitiveMaterial(mesh, object);
    var morphSpecs = object.morph_target || object.morphTarget;
    if (morphSpecs) {{
      if (!Array.isArray(morphSpecs)) morphSpecs = [morphSpecs];
      var mgr = new BABYLON.MorphTargetManager();
      morphSpecs.forEach(function(spec, mi) {{
        if (!spec || !spec.vertices || !spec.vertices.length) return;
        var mt = new BABYLON.MorphTarget(spec.name || (mesh.name + "-morph-" + mi), spec.influence || 0, scene);
        mt.setPositions(spec.vertices);
        if (spec.normals && Array.isArray(spec.normals) && spec.normals.length) mt.setNormals(spec.normals);
        mgr.addTarget(mt);
      }});
      mesh.morphTargetManager = mgr;
    }}
    var vtxAttrs = object.vertex_attributes || object.vertexAttributes;
    if (vtxAttrs) {{
      Object.keys(vtxAttrs).forEach(function(attrName) {{
        var attr = vtxAttrs[attrName] || {{}};
        var attrData = attr.data || attr.values || attr;
        var attrSize = attr.size === undefined ? 3 : Number(attr.size);
        if (Array.isArray(attrData) && attrData.length && isFinite(attrSize) && attrSize >= 1) {{
          mesh.setVerticesBuffer(new BABYLON.VertexBuffer(engine, attrData, attrName, false, false, attrSize));
        }}
      }});
    }}
    mesh.computeWorldMatrix(true);
    var box = mesh.getBoundingInfo().boundingBox;
    min = BABYLON.Vector3.Minimize(min, box.minimumWorld);
    max = BABYLON.Vector3.Maximize(max, box.maximumWorld);
  }});
  if (hasCustomLights) {{
    hemi.setEnabled(false);
    key.setEnabled(false);
  }}
  function frameCameraAndDecorate() {{
    if (min.x !== Infinity) {{
      var center = min.add(max).scale(0.5);
      var extent = max.subtract(min);
      var radius = Math.max(extent.length() / 2, 1);
      camera.setTarget(center);
      camera.radius = radius * 2.5;
      renderBoundingBox(min, max);
      renderAxes(radius);
    }} else {{
      renderAxes(1);
    }}
    applyView(payload.scene ? payload.scene.view : null);
    renderScaleBar();
  }}
  frameCameraAndDecorate();
  if (assetPromises.length > 0) {{
    Promise.all(assetPromises).then(function() {{ frameCameraAndDecorate(); }}).catch(function(err) {{
      showError("Asset load error: " + err);
    }});
  }}
  camera.onViewMatrixChangedObservable.add(function() {{
    scheduleHostStatePublish();
    renderScaleBar();
  }});
  engine.resize();
  if (_imageStacks.length > 0) {{
    var _isState = {{ slice: 0, phase: 0 }};
    var _applyImageStackState = function() {{
      _imageStacks.forEach(function(st) {{
        st.planes.forEach(function(pl, si) {{ pl.isVisible = (si === _isState.slice); }});
        var texRow = st.textures[_isState.slice] || [];
        var stTex = texRow[Math.min(_isState.phase, texRow.length - 1)];
        if (stTex && st.planes[_isState.slice]) {{
          st.planes[_isState.slice].material.emissiveTexture = stTex;
        }}
        st.contours.forEach(function(phaseRow, cpi) {{
          (phaseRow || []).forEach(function(cell, csi) {{
            (cell || []).forEach(function(lm) {{
              lm.isVisible = (cpi === _isState.phase && csi === _isState.slice);
            }});
          }});
        }});
      }});
    }};
    var _isMaxSlices = Math.max.apply(null, _imageStacks.map(function(s) {{ return s.numSlices; }}));
    var _isMaxPhases = Math.max.apply(null, _imageStacks.map(function(s) {{ return s.numPhases; }}));
    var isBar = document.createElement("div");
    isBar.style.cssText = "position:absolute;top:0;left:0;right:0;z-index:10;padding:8px 12px;background:rgba(255,255,255,0.92);border-bottom:1px solid rgba(15,23,42,0.12);font-family:Menlo,Monaco,Consolas,monospace;font-size:12px;display:flex;align-items:center;gap:8px;";
    var _isAddSlider = function(labelText, count, getVal, setVal) {{
      var lab = document.createElement("span");
      lab.style.cssText = "color:#334155;flex-shrink:0;";
      var updateLab = function() {{ lab.textContent = labelText + " " + (getVal() + 1) + "/" + count; }};
      updateLab();
      var sl = document.createElement("input");
      sl.type = "range"; sl.min = "0"; sl.max = String(count - 1); sl.step = "1"; sl.value = "0";
      sl.style.cssText = "flex:1;margin:0;";
      sl.addEventListener("input", function() {{
        setVal(Number(sl.value));
        updateLab();
        _applyImageStackState();
      }});
      isBar.appendChild(lab);
      isBar.appendChild(sl);
    }};
    if (_isMaxSlices > 1) {{
      _isAddSlider("Slice", _isMaxSlices,
        function() {{ return _isState.slice; }},
        function(v) {{ _isState.slice = v; }});
    }}
    if (_isMaxPhases > 1) {{
      _isAddSlider("Phase", _isMaxPhases,
        function() {{ return _isState.phase; }},
        function(v) {{ _isState.phase = v; }});
    }}
    if (isBar.childNodes.length > 0) canvas.parentElement.appendChild(isBar);
  }}
  var _transportState = {{ playing: false, progress: 0, lastTimestamp: null, config: null, targets: [], slider: null, playBtn: null, label: null }};
  function _applySeqProgress(p) {{
    if (!_transportState.config || !_transportState.targets.length) return;
    var N = _transportState.config.num_segments;
    p = Math.max(0, Math.min(1, p));
    var scaled = p * N;
    var seg = Math.min(Math.floor(scaled), N - 1);
    var lt = scaled - seg;
    if (p >= 1) {{ seg = N - 1; lt = 1; }}
    _transportState.targets.forEach(function(tgt) {{
      var mgr = tgt.mesh.morphTargetManager;
      if (mgr) {{
        for (var i = 0; i < N; i++) {{
          var inf = 0;
          if (seg === 0) {{ inf = (i === 0) ? lt : 0; }}
          else if (i === seg - 1) {{ inf = 1 - lt; }}
          else if (i === seg) {{ inf = lt; }}
          var mt = mgr.getTarget(i);
          if (mt) mt.influence = inf;
        }}
      }}
      // CPU-side vertex buffer update (required for ShaderMaterial)
      if (tgt.phasePositions) {{
        var phaseA, phaseB;
        if (seg === 0) {{ phaseA = tgt.phasePositions[0]; phaseB = tgt.phasePositions[1]; }}
        else {{ phaseA = tgt.phasePositions[seg]; phaseB = tgt.phasePositions[seg + 1]; }}
        var nF = phaseA.length;
        var out = tgt._buf || new Float32Array(nF);
        tgt._buf = out;
        var omt = 1 - lt;
        for (var k = 0; k < nF; k++) out[k] = omt * phaseA[k] + lt * phaseB[k];
        tgt.mesh.setVerticesData(BABYLON.VertexBuffer.PositionKind, out, true);
        if (tgt.phaseNormals) {{
          var nA, nB;
          if (seg === 0) {{ nA = tgt.phaseNormals[0]; nB = tgt.phaseNormals[1]; }}
          else {{ nA = tgt.phaseNormals[seg]; nB = tgt.phaseNormals[seg + 1]; }}
          var nout = tgt._nbuf || new Float32Array(nA.length);
          tgt._nbuf = nout;
          for (var k2 = 0; k2 < nA.length; k2++) nout[k2] = omt * nA[k2] + lt * nB[k2];
          tgt.mesh.setVerticesData(BABYLON.VertexBuffer.NormalKind, nout, true);
        }}
      }}
    }});
    _transportState.progress = p;
  }}
  var animCfg = payload.scene && payload.scene.animation;
  if (animCfg && animCfg.type === "morph_sequence") {{
    var animTargets = [];
    scene.meshes.forEach(function(m) {{
      if (m.morphTargetManager && m.morphTargetManager.numTargets >= animCfg.num_segments) {{
        if (animCfg.mesh_target === null || animCfg.mesh_target === undefined || m.name === animCfg.mesh_target) {{
          var tgtObj = {{ mesh: m }};
          // Cache per-phase vertex data for CPU interpolation
          var bp = m.getVerticesData(BABYLON.VertexBuffer.PositionKind);
          if (bp) {{
            var phases = [new Float32Array(bp)];
            var bn = m.getVerticesData(BABYLON.VertexBuffer.NormalKind);
            var normPhases = bn ? [new Float32Array(bn)] : null;
            var mgr2 = m.morphTargetManager;
            for (var ti2 = 0; ti2 < mgr2.numTargets; ti2++) {{
              var mt2 = mgr2.getTarget(ti2);
              phases.push(new Float32Array(mt2.getPositions()));
              if (normPhases && mt2.hasNormals) normPhases.push(new Float32Array(mt2.getNormals()));
            }}
            tgtObj.phasePositions = phases;
            if (normPhases && normPhases.length === phases.length) tgtObj.phaseNormals = normPhases;
          }}
          animTargets.push(tgtObj);
        }}
      }}
    }});
    if (animTargets.length) {{
      _transportState.config = animCfg;
      _transportState.targets = animTargets;
      var bar = document.createElement("div");
      bar.style.cssText = "position:absolute;bottom:0;left:0;right:0;z-index:10;padding:8px 12px;background:rgba(255,255,255,0.92);border-top:1px solid rgba(15,23,42,0.12);font-family:Menlo,Monaco,Consolas,monospace;font-size:12px;display:flex;align-items:center;gap:8px;";
      var pb = document.createElement("button");
      pb.textContent = animCfg.autoplay ? "❚❚" : "▶";
      pb.style.cssText = "border:1px solid rgba(15,23,42,0.2);background:rgba(255,255,255,0.8);border-radius:4px;cursor:pointer;font-size:14px;width:28px;height:28px;padding:0;line-height:28px;text-align:center;flex-shrink:0;";
      var sl = document.createElement("input");
      sl.type = "range"; sl.min = "0"; sl.max = "1"; sl.step = "0.001"; sl.value = "0"; sl.style.cssText = "flex:1;margin:0;";
      var lb = document.createElement("span");
      lb.style.cssText = "min-width:48px;text-align:right;color:#334155;flex-shrink:0;";
      lb.textContent = "1 / " + (animCfg.num_segments + 1);
      pb.addEventListener("click", function() {{
        _transportState.playing = !_transportState.playing;
        pb.textContent = _transportState.playing ? "❚❚" : "▶";
        if (_transportState.playing) _transportState.lastTimestamp = null;
      }});
      sl.addEventListener("input", function() {{
        _applySeqProgress(Number(sl.value));
        var phase = Math.min(Math.floor(_transportState.progress * animCfg.num_segments) + 1, animCfg.num_segments + 1);
        lb.textContent = phase + " / " + (animCfg.num_segments + 1);
        _transportState.playing = false; pb.textContent = "▶"; _transportState.lastTimestamp = null;
      }});
      bar.appendChild(pb); bar.appendChild(sl); bar.appendChild(lb);
      canvas.parentElement.appendChild(bar);
      _transportState.slider = sl; _transportState.playBtn = pb; _transportState.label = lb;
      if (animCfg.autoplay) _transportState.playing = true;
    }}
  }}
  engine.runRenderLoop(function() {{
    if (_transportState.playing && _transportState.config) {{
      var now = performance.now();
      if (_transportState.lastTimestamp !== null) {{
        var dt = (now - _transportState.lastTimestamp) / 1000;
        var N = _transportState.config.num_segments;
        var dur = N / _transportState.config.fps;
        var np2 = _transportState.progress + dt / dur;
        if (np2 >= 1) {{
          if (_transportState.config.loop) np2 = np2 % 1;
          else {{ np2 = 1; _transportState.playing = false; if (_transportState.playBtn) _transportState.playBtn.textContent = "▶"; }}
        }}
        _applySeqProgress(np2);
        if (_transportState.slider) _transportState.slider.value = String(_transportState.progress);
        if (_transportState.label) {{
          var ph = Math.min(Math.floor(_transportState.progress * N) + 1, N + 1);
          _transportState.label.textContent = ph + " / " + (N + 1);
        }}
      }}
      _transportState.lastTimestamp = now;
    }} else {{
      _transportState.lastTimestamp = null;
    }}
    scene.render();
  }});
  window.addEventListener("resize", function() {{ engine.resize(); renderScaleBar(); }});
  scheduleHostStatePublish();
  }} // end initScene
}})();
</script>
"""


_KIT_PRIMITIVE_TYPES = {"animated_surface3d", "wide_lines3d"}
_KIT_SCENE_KEYS = ("playback", "views", "geometries")


def _scene_uses_fieldkit(scene: Scene) -> bool:
    """True when the scene needs the shared JS runtime's field kit.

    Mirrors ``FieldKit.sceneUsesKit`` in fieldkit.js: animated surfaces, wide
    lines, playback, multiple views, shared geometries or camera presets.
    """
    options = scene.scene or {}
    if any(options.get(key) for key in _KIT_SCENE_KEYS):
        return True
    camera = options.get("camera")
    if isinstance(camera, dict) and camera.get("presets"):
        return True
    return any(isinstance(obj, dict) and obj.get("type") in _KIT_PRIMITIVE_TYPES for obj in scene.objects)


def _script_safe_json(value: Any) -> str:
    # Inline JSON must never close the surrounding <script> element.
    return json.dumps(value, separators=(",", ":")).replace("</", "<\\/")


def _shared_runtime_document(scene: Scene, width: int, height: int, element_id: str, *, fill: bool = False) -> str:
    """Standalone page that runs the same widget runtime as R and anywidget.

    BabylonJS, the loaders, the field kit and inst/htmlwidgets/babylon.js are
    inlined, so the page works offline. ``fill=True`` sizes the widget to the
    window (useful for embedding the page in a host iframe).
    """
    payload = _script_safe_json(scene.to_payload())
    bg = ((scene.scene or {}).get("view") or {}).get("bg") or "#12121e"
    if fill:
        size_css = "position:fixed;inset:0;width:100vw;height:100vh;"
    else:
        size_css = f"width:{int(width)}px;max-width:100%;height:{int(height)}px;position:relative;"
    shim = (
        "window.HTMLWidgets=window.HTMLWidgets||{shinyMode:false,widgets:{},"
        "widget:function(d){this.widgets[d.name]=d;},"
        "find:function(s){return document.querySelector(s);},"
        "findAll:function(s){return Array.from(document.querySelectorAll(s));}};"
    )
    boot = (
        "(function(){"
        f"var el=document.getElementById({json.dumps(element_id)});"
        f"var payload={payload};"
        "var def=window.HTMLWidgets.widgets.babylon;"
        "function size(){return [el.clientWidth||" + str(int(width)) + ",el.clientHeight||" + str(int(height)) + "];}"
        "var wh=size();var inst=def.factory(el,wh[0],wh[1]);"
        "inst.renderValue(payload);"
        "window.addEventListener('resize',function(){var s=size();if(inst.resize){inst.resize(s[0],s[1]);}});"
        "window.__babylonianInstance=inst;"
        "})();"
    )
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>Babylonian</title>"
        f"<style>html,body{{margin:0;padding:0;background:{bg};overflow:hidden;}}"
        f"#{element_id}{{{size_css}}}</style>"
        "<script>var define=undefined,module=undefined,exports=undefined;</script>"
        f"<script>{_BABYLON_JS}</script>"
        f"<script>{_BABYLON_LOADERS_JS}</script>"
        f"<script>{shim}</script>"
        f"<script>{_BABYLON_WIDGET_JS.replace('</script', '<\\/script')}</script>"
        "</head><body>"
        f"<div id='{element_id}' class='babylon html-widget'></div>"
        f"<script>{boot}</script>"
        "</body></html>"
    )


def _standalone_document(scene: Scene, width: int, height: int, element_id: str) -> str:
    if _scene_uses_fieldkit(scene):
        return _shared_runtime_document(scene, width, height, element_id)
    # BabylonJS and its loaders are inlined from the local lib/ copies so the
    # widget works without any network access and is never blocked by CSP.
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>Babylonian</title>"
        "<style>html, body { margin: 0; padding: 0; background: #fafafa; } </style>"
        f"<script>{_BABYLON_JS}</script>"
        f"<script>{_BABYLON_LOADERS_JS}</script>"
        "</head>"
        f"<body>{_widget_html(scene, width, height, element_id)}</body></html>"
    )


@dataclass
class BabylonHTMLWidget:
    scene: Scene
    width: int = 900
    height: int = 700
    element_id: str = field(default_factory=lambda: f"babylonian-py-{uuid.uuid4().hex}")

    def _repr_html_(self) -> str:
        document = _standalone_document(self.scene, self.width, self.height, self.element_id)
        # Use srcdoc instead of a data: URI.  The inlined babylon.js makes the
        # document ~4 MB; base64-encoding that into a data: URI pushes it to
        # ~6 MB which some browsers silently refuse to load.  srcdoc avoids the
        # base64 overhead entirely and just needs HTML-attribute escaping.
        # sandbox='allow-scripts' (no allow-same-origin): null origin, CSP-free.
        escaped = document.replace("&", "&amp;").replace('"', "&quot;")
        return (
            f"<iframe style='width:{self.width}px; max-width:100%; height:{self.height}px; "
            f'border:0; display:block;\' sandbox=\'allow-scripts\' '
            f'srcdoc="{escaped}"></iframe>'
        )

    def _repr_mimebundle_(self, include=None, exclude=None) -> dict[str, Any]:
        return {"text/html": self._repr_html_()}

    def _ipython_display_(self) -> None:
        from IPython.display import HTML, display

        display(HTML(self._repr_html_()))

    def save_html(self, path: str | Path) -> Path:
        path = Path(path)
        html = _standalone_document(self.scene, self.width, self.height, self.element_id)
        path.write_text(html, encoding="utf-8")
        return path


if anywidget is not None and traitlets is not None:  # pragma: no branch
    class BabylonWidget(anywidget.AnyWidget):
        _esm = _WIDGET_JS

        scene_payload = traitlets.Dict().tag(sync=True)
        width = traitlets.Int(900).tag(sync=True)
        height = traitlets.Int(700).tag(sync=True)
        element_id = traitlets.Unicode().tag(sync=True)
        # Receives full editor diffs emitted by the JS side.
        # Format: {"event": "scene_state", "value": {...}, "ts": <int>}
        scene_state = traitlets.Dict({}).tag(sync=True)
        # Receives camera-only pose updates emitted by the JS side.
        # Format: {"event": "par3d", "value": {...}, "ts": <int>}
        par3d_state = traitlets.Dict({}).tag(sync=True)
        # Receives editor-side snapshot requests emitted by the scene editor UI.
        # Format: {"event": "snapshot_request", "value": {...}, "ts": <int>}
        snapshot_request = traitlets.Dict({}).tag(sync=True)
        # Local BabylonJS source code, passed to the browser once via traitlets.
        # widget.js evaluates them with new Function() to shadow RequireJS define.
        _babylon_js = traitlets.Unicode(_BABYLON_JS).tag(sync=True)
        _babylon_loaders_js = traitlets.Unicode(_BABYLON_LOADERS_JS).tag(sync=True)
        # Full source of inst/htmlwidgets/babylon.js — the R widget with editor,
        # gizmos, etc.  widget.js evals this via an HTMLWidgets shim.
        _babylon_widget_js = traitlets.Unicode(_BABYLON_WIDGET_JS).tag(sync=True)
        # Screenshot round-trip: bump _snapshot_request to trigger JS capture;
        # JS writes the data:image/png;base64,... result to _snapshot_data.
        _snapshot_request = traitlets.Int(0).tag(sync=True)
        _snapshot_data = traitlets.Unicode("").tag(sync=True)

        def __init__(self, scene: Scene, width: int = 900, height: int = 700) -> None:
            super().__init__()
            self.scene_payload = scene.to_payload()
            self.scene_state = {}
            self.par3d_state = {}
            self.snapshot_request = {}
            self.width = int(width)
            self.height = int(height)
            self.element_id = f"babylonian-py-{uuid.uuid4().hex}"

        def get_scene(self) -> "Scene":
            """Return a Scene reflecting the current live state of the widget."""
            result = Scene(
                objects=deepcopy(self.scene_payload.get("objects", [])),
                scene=deepcopy(self.scene_payload.get("scene", {})),
                interaction=deepcopy(self.scene_payload.get("interaction")),
            )

            state = self.scene_state or {}
            event_name = state.get("event")
            value = state.get("value", {})

            if event_name == "scene_state" and isinstance(value, dict):
                if "scene" in value or "schema" in value:
                    result = Scene(
                        objects=deepcopy(value.get("objects", self.scene_payload.get("objects", []))),
                        scene=deepcopy(value.get("scene", self.scene_payload.get("scene", {}))),
                        interaction=deepcopy(value.get("interaction", self.scene_payload.get("interaction"))),
                    )
                elif value:
                    from .interaction import apply_scene_state

                    result = apply_scene_state(result, state=value)

            elif isinstance(value, dict) and ("scene" in value or "schema" in value):
                result = Scene(
                    objects=deepcopy(value.get("objects", [])),
                    scene=deepcopy(value.get("scene", {})),
                    interaction=deepcopy(value.get("interaction")),
                )

            par3d = self.par3d_state or {}
            par3d_value = par3d.get("value")
            if par3d.get("event") == "par3d" and isinstance(par3d_value, dict):
                result.scene.setdefault("view", {})
                result.scene["view"].update(deepcopy(par3d_value))

            return result

        def save_html(self, path: str | Path) -> Path:
            scene = self.get_scene()
            return BabylonHTMLWidget(
                scene=scene,
                width=self.width,
                height=self.height,
                element_id=self.element_id,
            ).save_html(path)
else:
    BabylonWidget = BabylonHTMLWidget


BabylonScene = Scene


def scene3d(
    objects: Optional[Iterable[dict[str, Any]]] = None,
    *,
    scene: Optional[dict[str, Any]] = None,
    interaction: Optional[dict[str, Any]] = None,
) -> Scene:
    return Scene(objects=list(objects or []), scene=scene or {}, interaction=interaction)


def clear_scene3d() -> None:
    global _CURRENT_SCENE
    _CURRENT_SCENE = None


def as_babylon_mesh(
    x: Any = None,
    *,
    vertices: Any = None,
    faces: Any = None,
    color: Optional[str] = None,
    alpha: Optional[float] = None,
    specularity: Optional[str] = "#000000",
    name: Optional[str] = None,
    wireframe: bool = False,
    material: Any = None,
    reverse_winding: bool = True,
) -> dict[str, Any]:
    flat_vertices, flat_indices = _normalize_vertices_faces(
        x,
        vertices=vertices,
        faces=faces,
        reverse_winding=reverse_winding,
    )
    mesh = {
        "type": "mesh3d",
        "vertices": flat_vertices,
        "indices": flat_indices,
    }
    if name is not None:
        mesh["name"] = str(name)
    if color is not None:
        mesh["color"] = _normalize_color(color)
    if alpha is not None:
        mesh["alpha"] = float(alpha)
    if specularity is not None:
        mesh["specularity"] = _normalize_color(specularity)
    if wireframe:
        mesh["wireframe"] = True
    if material is not None:
        mesh["material"] = _normalize_material(material)
    return mesh


def light3d(
    *,
    type: str = "hemispheric",
    position: Optional[Sequence[float]] = None,
    direction: Optional[Sequence[float]] = None,
    intensity: float = 1.0,
    diffuse: Optional[str] = None,
    specular: Optional[str] = None,
    ground_color: Optional[str] = None,
    angle: Optional[float] = None,
    exponent: Optional[float] = None,
    range: Optional[float] = None,
    enabled: bool = True,
    name: Optional[str] = None,
) -> dict[str, Any]:
    light_type = str(type).lower()
    if light_type not in {"hemispheric", "point", "directional", "spot"}:
        raise ValueError("`type` must be one of 'hemispheric', 'point', 'directional', or 'spot'.")
    primitive = {
        "type": "light3d",
        "light_type": light_type,
        "intensity": _normalize_scalar(intensity, name="intensity", lower=0),
        "enabled": bool(enabled),
    }
    if name is not None:
        primitive["name"] = str(name)
    if position is not None:
        primitive["position"] = _normalize_vector3(position, name="position")
    if direction is not None:
        primitive["direction"] = _normalize_vector3(direction, name="direction")
    if diffuse is not None:
        primitive["diffuse"] = _normalize_color(diffuse)
    if specular is not None:
        primitive["specular"] = _normalize_color(specular)
    if ground_color is not None:
        primitive["ground_color"] = _normalize_color(ground_color)
    if angle is not None:
        primitive["angle"] = _normalize_scalar(angle, name="angle", lower=0)
    if exponent is not None:
        primitive["exponent"] = _normalize_scalar(exponent, name="exponent", lower=0)
    if range is not None:
        primitive["range"] = _normalize_scalar(range, name="range", lower=0)
    return primitive


def as_babylon_light(**kwargs: Any) -> dict[str, Any]:
    return light3d(**kwargs)


def light3d_point(**kwargs: Any) -> dict[str, Any]:
    return light3d(type="point", **kwargs)


def light3d_directional(**kwargs: Any) -> dict[str, Any]:
    return light3d(type="directional", **kwargs)


def light3d_spot(**kwargs: Any) -> dict[str, Any]:
    return light3d(type="spot", **kwargs)


def light3d_hemispheric(**kwargs: Any) -> dict[str, Any]:
    return light3d(type="hemispheric", **kwargs)


def standard_material3d(
    *,
    diffuse: str = "white",
    specular: str = "#000000",
    emissive: Optional[str] = None,
    alpha: Optional[float] = None,
    wireframe: bool = False,
    backface_culling: bool = False,
    name: Optional[str] = None,
) -> dict[str, Any]:
    material: dict[str, Any] = {
        "type": "standard",
        "diffuse": _normalize_color(diffuse),
        "specular": _normalize_color(specular),
        "wireframe": bool(wireframe),
        "backface_culling": bool(backface_culling),
    }
    if emissive is not None:
        material["emissive"] = _normalize_color(emissive)
    if alpha is not None:
        material["alpha"] = _normalize_unit_interval(alpha, name="alpha")
    if name is not None:
        material["name"] = str(name)
    return material


def pbr_material3d(
    *,
    base_color: str = "white",
    base_color_texture: Any = None,
    metallic: float = 0,
    roughness: float = 1,
    metallic_roughness_texture: Any = None,
    normal_texture: Any = None,
    occlusion_texture: Any = None,
    emissive_texture: Any = None,
    emissive: Optional[str] = None,
    alpha: Optional[float] = None,
    wireframe: bool = False,
    backface_culling: bool = False,
    unlit: bool = False,
    name: Optional[str] = None,
) -> dict[str, Any]:
    material: dict[str, Any] = {
        "type": "pbr",
        "base_color": _normalize_color(base_color),
        "metallic": _normalize_unit_interval(metallic, name="metallic"),
        "roughness": _normalize_unit_interval(roughness, name="roughness"),
        "wireframe": bool(wireframe),
        "backface_culling": bool(backface_culling),
        "unlit": bool(unlit),
    }
    if base_color_texture is not None:
        material["base_color_texture"] = texture3d(base_color_texture) if isinstance(base_color_texture, str) else deepcopy(base_color_texture)
    if metallic_roughness_texture is not None:
        material["metallic_roughness_texture"] = texture3d(metallic_roughness_texture, colorspace="linear") if isinstance(metallic_roughness_texture, str) else deepcopy(metallic_roughness_texture)
    if normal_texture is not None:
        material["normal_texture"] = texture3d(normal_texture, colorspace="linear") if isinstance(normal_texture, str) else deepcopy(normal_texture)
    if occlusion_texture is not None:
        material["occlusion_texture"] = texture3d(occlusion_texture, colorspace="linear") if isinstance(occlusion_texture, str) else deepcopy(occlusion_texture)
    if emissive_texture is not None:
        material["emissive_texture"] = texture3d(emissive_texture, colorspace="srgb") if isinstance(emissive_texture, str) else deepcopy(emissive_texture)
    if emissive is not None:
        material["emissive"] = _normalize_color(emissive)
    if alpha is not None:
        material["alpha"] = _normalize_unit_interval(alpha, name="alpha")
    if name is not None:
        material["name"] = str(name)
    return material


def shader_material3d(
    *,
    name: str,
    vertex: str,
    fragment: str,
    attributes: Sequence[str] = ("position", "normal"),
    uniforms: dict[str, Any] | None = None,
    textures: dict[str, Any] | None = None,
    alpha: float | None = None,
    backface_culling: bool = False,
) -> dict[str, Any]:
    if not isinstance(name, str) or not name:
        raise ValueError("`name` must be a non-empty string.")
    if not isinstance(vertex, str) or not vertex:
        raise ValueError("`vertex` must be a non-empty shader source string.")
    if not isinstance(fragment, str) or not fragment:
        raise ValueError("`fragment` must be a non-empty shader source string.")
    attr_values = [str(item) for item in _as_list(attributes)]
    if not attr_values:
        raise ValueError("`attributes` must contain at least one attribute name.")

    material: dict[str, Any] = {
        "type": "shader",
        "name": name,
        "vertex": vertex,
        "fragment": fragment,
        "attributes": list(dict.fromkeys(attr_values)),
        "uniforms": deepcopy(uniforms or {}),
        "textures": deepcopy(textures or {}),
        "backface_culling": bool(backface_culling),
    }
    if alpha is not None:
        material["alpha"] = _normalize_unit_interval(alpha, name="alpha")
    return material


def node_material3d(
    *,
    file: str | None = None,
    json_value: Any = None,
    params: dict[str, Any] | None = None,
    alpha: float | None = None,
    backface_culling: bool = False,
    name: str | None = None,
) -> dict[str, Any]:
    if file is None and json_value is None:
        raise ValueError("Supply either `file` or `json_value` to `node_material3d()`.")
    if file is not None and json_value is not None:
        raise ValueError("Supply only one of `file` or `json_value` to `node_material3d()`.")

    if file is not None:
        path = Path(file).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"Node material file not found: {path}")
        source = json.loads(path.read_text(encoding="utf-8"))
    elif isinstance(json_value, str):
        source = json.loads(json_value)
    else:
        source = deepcopy(json_value)

    if not isinstance(source, dict):
        raise TypeError("Node material source must decode to a dict.")

    material: dict[str, Any] = {
        "type": "node",
        "source": source,
        "params": deepcopy(params or {}),
        "backface_culling": bool(backface_culling),
        "name": name or str(source.get("name") or "node-material"),
    }
    if alpha is not None:
        material["alpha"] = _normalize_unit_interval(alpha, name="alpha")
    return material


def material_ref3d(name: str) -> dict[str, Any]:
    if not isinstance(name, str) or not name:
        raise ValueError("`name` must be a non-empty string.")
    return {
        "type": "material_ref",
        "name": name,
    }


def texture3d(
    file: str,
    *,
    colorspace: str = "auto",
    level: float | None = None,
    has_alpha: bool | None = None,
    invert_y: bool = False,
    u_scale: float | None = None,
    v_scale: float | None = None,
    u_offset: float | None = None,
    v_offset: float | None = None,
) -> dict[str, Any]:
    if not isinstance(file, str) or not file:
        raise ValueError("`file` must be a non-empty string.")

    colorspace_value = str(colorspace).lower()
    if colorspace_value not in {"auto", "srgb", "linear"}:
        raise ValueError("`colorspace` must be one of 'auto', 'srgb', or 'linear'.")

    if file.startswith("data:") or "://" in file:
        resolved = file
    else:
        path = Path(file).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"Texture file not found: {path}")
        suffix = path.suffix.lower()
        mime = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".gif": "image/gif",
            ".webp": "image/webp",
            ".svg": "image/svg+xml",
        }.get(suffix, "application/octet-stream")
        resolved = f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"

    texture: dict[str, Any] = {
        "type": "texture",
        "file": resolved,
        "colorspace": colorspace_value,
        "invert_y": bool(invert_y),
    }
    if level is not None:
        texture["level"] = _normalize_scalar(level, name="level")
    if has_alpha is not None:
        texture["has_alpha"] = bool(has_alpha)
    if u_scale is not None:
        texture["u_scale"] = _normalize_scalar(u_scale, name="u_scale")
    if v_scale is not None:
        texture["v_scale"] = _normalize_scalar(v_scale, name="v_scale")
    if u_offset is not None:
        texture["u_offset"] = _normalize_scalar(u_offset, name="u_offset")
    if v_offset is not None:
        texture["v_offset"] = _normalize_scalar(v_offset, name="v_offset")
    return texture


def lighting_preset3d(
    preset: str = "three_point",
    *,
    center: Sequence[float] = (0, 0, 0),
    radius: float = 1.0,
) -> list[dict[str, Any]]:
    preset_name = str(preset).lower()
    if preset_name not in {"three_point", "rembrandt", "butterfly", "split"}:
        raise ValueError("Unsupported lighting preset.")

    center_vec = _normalize_vector3(center, name="center")
    radius_value = _normalize_scalar(radius, name="radius", lower=0)

    def at(x: float, y: float, z: float) -> list[float]:
        return [
            center_vec[0] + x * radius_value,
            center_vec[1] + y * radius_value,
            center_vec[2] + z * radius_value,
        ]

    def toward_center(position: Sequence[float]) -> list[float]:
        return [
            center_vec[0] - float(position[0]),
            center_vec[1] - float(position[1]),
            center_vec[2] - float(position[2]),
        ]

    if preset_name == "rembrandt":
        key = at(0.9, 1.1, 1.0)
        fill = at(-0.9, 0.35, 0.9)
        rim = at(0.2, 0.9, -1.2)
        return [
            light3d_spot(name="rembrandt_key", position=key, direction=toward_center(key), intensity=1.2, diffuse="#FFF4DD", specular="#FFFFFF", angle=3.141592653589793 / 3, exponent=1),
            light3d_point(name="rembrandt_fill", position=fill, intensity=0.35, diffuse="#DCEBFF", specular="#FFFFFF"),
            light3d_point(name="rembrandt_rim", position=rim, intensity=0.55, diffuse="#FFFFFF", specular="#FFFFFF"),
        ]
    if preset_name == "butterfly":
        key = at(0, 1.35, 1.1)
        fill = at(0, -0.25, 1.0)
        rim = at(0, 0.7, -1.1)
        return [
            light3d_spot(name="butterfly_key", position=key, direction=toward_center(key), intensity=1.25, diffuse="#FFF4DD", specular="#FFFFFF", angle=3.141592653589793 / 3, exponent=1),
            light3d_point(name="butterfly_fill", position=fill, intensity=0.3, diffuse="#FFFFFF", specular="#FFFFFF"),
            light3d_point(name="butterfly_rim", position=rim, intensity=0.4, diffuse="#EEF2FF", specular="#FFFFFF"),
        ]
    if preset_name == "split":
        key = at(1.2, 0.4, 0.9)
        rim = at(-1.0, 0.8, -1.0)
        return [
            light3d_spot(name="split_key", position=key, direction=toward_center(key), intensity=1.15, diffuse="#FFF4DD", specular="#FFFFFF", angle=3.141592653589793 / 3, exponent=1),
            light3d_point(name="split_rim", position=rim, intensity=0.25, diffuse="#DCEBFF", specular="#FFFFFF"),
        ]

    key = at(1.0, 1.0, 1.1)
    fill = at(-1.1, 0.5, 0.9)
    rim = at(0.1, 0.9, -1.3)
    return [
        light3d_spot(name="three_point_key", position=key, direction=toward_center(key), intensity=1.2, diffuse="#FFF4DD", specular="#FFFFFF", angle=3.141592653589793 / 3, exponent=1),
        light3d_point(name="three_point_fill", position=fill, intensity=0.45, diffuse="#DCEBFF", specular="#FFFFFF"),
        light3d_point(name="three_point_rim", position=rim, intensity=0.65, diffuse="#FFFFFF", specular="#FFFFFF"),
    ]


def extract_geometry3d(x: Any, *, target: Any = None) -> dict[str, Any]:
    mesh, _, _ = _coerce_geometry_target(x, target=target)
    return {
        "name": mesh.get("name", "geometry"),
        "vertices": _mesh_vertex_rows(mesh),
        "indices": _mesh_index_rows(mesh),
    }


def replace_geometry3d(x: Any, geometry: dict[str, Any], *, target: Any = None) -> Any:
    if not isinstance(geometry, dict):
        raise TypeError("`geometry` must be a dict.")
    vertices = _normalize_xyz_points(geometry.get("vertices"), name="vertices")
    indices = _normalize_indices(geometry.get("indices"), name="indices")

    mesh, mesh_index, scene = _coerce_geometry_target(x, target=target)
    mesh["vertices"] = _flatten_vertex_rows(vertices)
    mesh["indices"] = indices

    if scene is not None and mesh_index is not None:
        scene.objects[mesh_index] = mesh
        return scene
    return mesh


def scene_bounds3d(x: Any, *, target: Any = None) -> dict[str, Any]:
    if isinstance(x, Scene):
        mesh_indices = _scene_mesh_indices(x, target=target)
        if not mesh_indices:
            raise ValueError("Scene does not contain any `mesh3d` objects.")

        vertices: list[list[float]] = []
        for mesh_index in mesh_indices:
            mesh = x.objects[mesh_index]
            vertices.extend(_mesh_vertex_rows(mesh))
        if not vertices:
            raise ValueError("Resolved scene meshes do not contain any vertices.")
        return _geometry_bounds({"vertices": vertices})

    if isinstance(x, dict):
        if x.get("type") == "mesh3d":
            return _geometry_bounds(extract_geometry3d(x))
        if "vertices" in x:
            return _geometry_bounds(x)

    raise TypeError(
        "`scene_bounds3d()` supports Babylonian `mesh3d` payloads, geometry dicts, or `Scene` objects."
    )


def _coerce_asset_target(x: Any, *, asset: Any = None) -> tuple[dict[str, Any], int | None, Scene | None]:
    if isinstance(x, Scene):
        scene = x.clone()
        indices = _scene_asset_indices(scene, asset=asset)
        asset_index = indices[0]
        obj = scene.objects[asset_index]
        return deepcopy(obj), asset_index, scene

    if isinstance(x, dict) and x.get("type") == "asset3d":
        return deepcopy(x), None, None

    raise TypeError("Imported-asset helpers currently support Babylonian `asset3d` payloads or `Scene` objects.")


def _asset_override_target_matches(existing: Any, target: Any) -> bool:
    return existing == target


def _normalize_geometry_override(geometry: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(geometry, dict):
        raise TypeError("`geometry` must be a dict.")
    normalized: dict[str, Any] = {}
    if geometry.get("vertices") is not None:
        vertices_value = geometry.get("vertices")
        vertex_items = _as_list(vertices_value)
        if vertex_items and isinstance(vertex_items[0], (list, tuple)):
            normalized["vertices"] = _flatten_vertex_rows(
                _normalize_xyz_points(vertices_value, name="vertices")
            )
        else:
            normalized["vertices"] = [float(value) for value in vertex_items]
            if len(normalized["vertices"]) % 3 != 0:
                raise ValueError("`vertices` must contain a multiple of 3 entries.")
    if geometry.get("indices") is not None:
        normalized["indices"] = _normalize_indices(geometry.get("indices"), name="indices")
    if geometry.get("normals") is not None:
        normals_value = geometry.get("normals")
        normal_items = _as_list(normals_value)
        if normal_items and isinstance(normal_items[0], (list, tuple)):
            normalized["normals"] = _flatten_vertex_rows(
                _normalize_xyz_points(normals_value, name="normals")
            )
        else:
            normalized["normals"] = [float(value) for value in normal_items]
            if len(normalized["normals"]) % 3 != 0:
                raise ValueError("`normals` must contain a multiple of 3 entries.")
    if geometry.get("uvs") is not None:
        uvs = [float(value) for value in _as_list(geometry.get("uvs"))]
        if len(uvs) % 2 != 0:
            raise ValueError("`uvs` must contain a multiple of 2 entries.")
        normalized["uvs"] = uvs
    if not normalized:
        raise ValueError("Geometry override must include at least one of `vertices`, `indices`, `normals`, or `uvs`.")
    return normalized


def model_info3d(x: Any, *, asset: Any = None) -> dict[str, Any]:
    asset_obj, asset_index, scene = _coerce_asset_target(x, asset=asset)
    material_overrides = asset_obj.get("material_overrides") or []
    geometry_overrides = asset_obj.get("geometry_overrides") or []
    info = {
        "name": asset_obj.get("name"),
        "file": asset_obj.get("file"),
        "format": asset_obj.get("format"),
        "preserve_materials": bool(asset_obj.get("preserve_materials", True)),
        "has_companion_files": bool(asset_obj.get("companion_files")),
        "companion_files": sorted((asset_obj.get("companion_files") or {}).keys()),
        "scene_index": asset_index,
        "material_override_targets": [
            deepcopy(override.get("target"))
            for override in material_overrides
            if isinstance(override, dict) and override.get("target") is not None
        ],
        "geometry_override_targets": [
            deepcopy(override.get("target"))
            for override in geometry_overrides
            if isinstance(override, dict) and override.get("target") is not None
        ],
        "has_global_material_override": asset_obj.get("material") is not None,
        "show_bounding_box": bool(asset_obj.get("show_bounding_box")),
    }
    if scene is not None:
        info["object_count"] = len(scene.objects)
    return info


def extract_model_geometry3d(x: Any, *, asset: Any = None, target: Any = None) -> dict[str, Any]:
    asset_obj, _, _ = _coerce_asset_target(x, asset=asset)
    normalized_target = _normalize_imported_mesh_target(target)
    overrides = asset_obj.get("geometry_overrides") or []
    for override in overrides:
        if not isinstance(override, dict):
            continue
        if _asset_override_target_matches(override.get("target"), normalized_target):
            geometry = deepcopy(override.get("geometry") or {})
            if geometry.get("vertices") is not None:
                geometry["vertices"] = _mesh_vertex_rows({"vertices": geometry["vertices"]})
            if geometry.get("indices") is not None:
                geometry["indices"] = _mesh_index_rows({"indices": geometry["indices"]})
            if geometry.get("normals") is not None:
                geometry["normals"] = _mesh_vertex_rows({"vertices": geometry["normals"]})
            return geometry
    raise ValueError(
        "No geometry override found for the requested imported mesh target. "
        "Use `replace_model_geometry()` first to seed an override."
    )


def replace_model_geometry3d(x: Any, geometry: dict[str, Any], *, asset: Any = None, target: Any = None) -> Any:
    normalized_target = _normalize_imported_mesh_target(target)
    normalized_geometry = _normalize_geometry_override(geometry)
    asset_obj, asset_index, scene = _coerce_asset_target(x, asset=asset)

    overrides = deepcopy(asset_obj.get("geometry_overrides") or [])
    replaced = False
    for idx, override in enumerate(overrides):
        if isinstance(override, dict) and _asset_override_target_matches(override.get("target"), normalized_target):
            overrides[idx] = {"target": normalized_target, "geometry": normalized_geometry}
            replaced = True
            break
    if not replaced:
        overrides.append({"target": normalized_target, "geometry": normalized_geometry})
    asset_obj["geometry_overrides"] = overrides

    if scene is not None and asset_index is not None:
        scene.objects[asset_index] = asset_obj
        return scene
    return asset_obj


def set_model_material3d(x: Any, material: Any, *, asset: Any = None, target: Any = None) -> Any:
    normalized_material = _normalize_material(material)
    normalized_target = _normalize_imported_mesh_target(target)
    asset_obj, asset_index, scene = _coerce_asset_target(x, asset=asset)

    if normalized_target is None:
        asset_obj["material"] = deepcopy(normalized_material)
    else:
        overrides = deepcopy(asset_obj.get("material_overrides") or [])
        replaced = False
        for idx, override in enumerate(overrides):
            if isinstance(override, dict) and _asset_override_target_matches(override.get("target"), normalized_target):
                overrides[idx] = {"target": normalized_target, "material": normalized_material}
                replaced = True
                break
        if not replaced:
            overrides.append({"target": normalized_target, "material": normalized_material})
        asset_obj["material_overrides"] = overrides

    if scene is not None and asset_index is not None:
        scene.objects[asset_index] = asset_obj
        return scene
    return asset_obj


def translate_geometry3d(geometry: dict[str, Any], by: Sequence[float]) -> dict[str, Any]:
    if not isinstance(geometry, dict):
        raise TypeError("`geometry` must be a dict.")
    delta = _normalize_vector3(by, name="by")
    vertices = _normalize_xyz_points(geometry.get("vertices"), name="vertices")
    return {
        **deepcopy(geometry),
        "vertices": [
            [row[0] + delta[0], row[1] + delta[1], row[2] + delta[2]]
            for row in vertices
        ],
    }


def scale_geometry3d(geometry: dict[str, Any], by: float | Sequence[float]) -> dict[str, Any]:
    if not isinstance(geometry, dict):
        raise TypeError("`geometry` must be a dict.")
    if isinstance(by, (list, tuple)):
        scale = _normalize_vector3(by, name="by")
    else:
        factor = _normalize_scalar(by, name="by")
        scale = [factor, factor, factor]
    vertices = _normalize_xyz_points(geometry.get("vertices"), name="vertices")
    return {
        **deepcopy(geometry),
        "vertices": [
            [row[0] * scale[0], row[1] * scale[1], row[2] * scale[2]]
            for row in vertices
        ],
    }


def set_vertices3d(x: Any, vertices: Any, *, target: Any = None) -> Any:
    geometry = extract_geometry3d(x, target=target)
    geometry["vertices"] = _normalize_xyz_points(vertices, name="vertices")
    return replace_geometry3d(x, geometry, target=target)


def set_material3d(x: Any, material: Any, *, target: Any = None) -> Any:
    normalized_material = _normalize_material(material)

    if isinstance(x, Scene):
        scene = x.clone()
        mesh_indices = _scene_mesh_indices(scene, target=target)
        if not mesh_indices:
            raise ValueError("Scene does not contain any `mesh3d` objects.")
        for mesh_index in mesh_indices:
            mesh = deepcopy(scene.objects[mesh_index])
            mesh["material"] = deepcopy(normalized_material)
            scene.objects[mesh_index] = mesh
        return scene

    if isinstance(x, dict) and x.get("type") == "mesh3d":
        mesh = deepcopy(x)
        mesh["material"] = normalized_material
        return mesh

    raise TypeError("`set_material3d()` supports Babylonian `mesh3d` payloads or `Scene` objects.")


def morph_target3d(
    x: Any,
    target: Any,
    *,
    influence: float = 0,
    name: str | None = None,
    **mesh_kwargs: Any,
) -> dict[str, Any]:
    if isinstance(x, dict) and x.get("type") == "mesh3d":
        mesh = deepcopy(x)
        if mesh_kwargs:
            if "color" in mesh_kwargs and mesh_kwargs["color"] is not None:
                mesh["color"] = _normalize_color(mesh_kwargs["color"])
            if "alpha" in mesh_kwargs and mesh_kwargs["alpha"] is not None:
                mesh["alpha"] = float(mesh_kwargs["alpha"])
            if "specularity" in mesh_kwargs and mesh_kwargs["specularity"] is not None:
                mesh["specularity"] = _normalize_color(mesh_kwargs["specularity"])
            if "material" in mesh_kwargs and mesh_kwargs["material"] is not None:
                mesh["material"] = _normalize_material(mesh_kwargs["material"])
    else:
        mesh = as_babylon_mesh(x, **mesh_kwargs)

    target_mesh = target if (isinstance(target, dict) and target.get("type") == "mesh3d") else as_babylon_mesh(target)
    if mesh.get("indices") != target_mesh.get("indices"):
        raise ValueError("`x` and `target` must use identical triangle topology.")
    if len(mesh.get("vertices", [])) != len(target_mesh.get("vertices", [])):
        raise ValueError("`x` and `target` must contain the same number of vertices.")

    spec = {
        "name": name or f"{mesh.get('name', 'mesh')}-morph",
        "vertices": [float(value) for value in target_mesh["vertices"]],
        "influence": _normalize_scalar(influence, name="influence"),
    }
    existing = deepcopy(mesh.get("morph_target") or [])
    if isinstance(existing, dict):
        existing = [existing]
    existing.append(spec)
    mesh["morph_target"] = existing
    return mesh


def morph_sequence3d(
    meshes: list[Any],
    *,
    name: str | None = None,
    delta: bool = False,
    normals_per_phase: list[list[float]] | None = None,
    **mesh_kwargs: Any,
) -> dict[str, Any]:
    """Create a morph target sequence from an ordered list of meshes.

    The first mesh is the base/reference. Each subsequent mesh becomes a morph
    target for sequential animation. Use :meth:`Scene.with_animation` to add
    interactive playback controls.

    Parameters
    ----------
    normals_per_phase : list of flat float lists, optional
        Per-phase normal overrides.  When supplied, the list must contain one
        flat float array per mesh (same length as *meshes*).  The first entry
        is applied to the base mesh's normal buffer; subsequent entries are
        attached to each morph target via ``setNormals()``.  This is used by
        the animated-heatmap workflow to encode displacement vectors in the
        normal channel so that a shader can compute live per-vertex error
        colors while the geometry morphs.
    """
    if not isinstance(meshes, (list, tuple)) or len(meshes) < 2:
        raise ValueError("`meshes` must be a list of at least two mesh objects.")

    base = meshes[0]
    if isinstance(base, dict) and base.get("type") == "mesh3d":
        mesh = deepcopy(base)
        if mesh_kwargs:
            if "color" in mesh_kwargs and mesh_kwargs["color"] is not None:
                mesh["color"] = _normalize_color(mesh_kwargs["color"])
            if "alpha" in mesh_kwargs and mesh_kwargs["alpha"] is not None:
                mesh["alpha"] = float(mesh_kwargs["alpha"])
            if "specularity" in mesh_kwargs and mesh_kwargs["specularity"] is not None:
                mesh["specularity"] = _normalize_color(mesh_kwargs["specularity"])
            if "material" in mesh_kwargs and mesh_kwargs["material"] is not None:
                mesh["material"] = _normalize_material(mesh_kwargs["material"])
    else:
        mesh = as_babylon_mesh(base, **mesh_kwargs)

    base_name = name or mesh.get("name", "mesh")
    base_verts = mesh["vertices"]
    base_indices = mesh["indices"]

    phase_verts: list[list[float]] = []
    for i, phase in enumerate(meshes[1:], start=2):
        pm = phase if (isinstance(phase, dict) and phase.get("type") == "mesh3d") else as_babylon_mesh(phase)
        if pm.get("indices") != base_indices:
            raise ValueError(f"`meshes[0]` and `meshes[{i - 1}]` must use identical triangle topology.")
        if len(pm.get("vertices", [])) != len(base_verts):
            raise ValueError(f"`meshes[0]` and `meshes[{i - 1}]` must contain the same number of vertices.")
        phase_verts.append([float(v) for v in pm["vertices"]])

    if delta:
        accumulated = [float(v) for v in base_verts]
        for i in range(len(phase_verts)):
            accumulated = [a + d for a, d in zip(accumulated, phase_verts[i])]
            phase_verts[i] = list(accumulated)

    # Validate normals_per_phase if provided
    if normals_per_phase is not None:
        if len(normals_per_phase) != len(meshes):
            raise ValueError(
                f"`normals_per_phase` must have {len(meshes)} entries "
                f"(one per mesh), got {len(normals_per_phase)}."
            )
        n_expected = len(base_verts)
        for idx, nrm in enumerate(normals_per_phase):
            if len(nrm) != n_expected:
                raise ValueError(
                    f"`normals_per_phase[{idx}]` has {len(nrm)} values, "
                    f"expected {n_expected} (3 per vertex)."
                )

    existing = deepcopy(mesh.get("morph_target") or [])
    if isinstance(existing, dict):
        existing = [existing]

    for i, verts in enumerate(phase_verts):
        spec: dict[str, Any] = {
            "name": f"{base_name}-phase-{i + 1}",
            "vertices": verts,
            "influence": 0,
        }
        if normals_per_phase is not None:
            spec["normals"] = [float(v) for v in normals_per_phase[i + 1]]
        existing.append(spec)

    mesh["morph_target"] = existing

    # Apply base normals override (phase 0) directly on the mesh
    if normals_per_phase is not None:
        mesh["normals"] = [float(v) for v in normals_per_phase[0]]
    mesh["morph_sequence"] = {
        "num_segments": len(meshes) - 1,
        "delta": bool(delta),
    }
    return mesh


def _read_glsl(name: str) -> str:
    """Read a GLSL shader file from the package's glsl/ directory."""
    from pathlib import Path

    glsl_dir = Path(__file__).parent / "glsl"
    return (glsl_dir / name).read_text()


def _heatmap_vertex_shader() -> str:
    return _read_glsl("heatmap.vert")


def _heatmap_fragment_shader() -> str:
    return _read_glsl("heatmap.frag")


def _compute_vertex_normals(
    vertices_flat: list[float],
    faces: list[list[int]],
    outward: bool = True,
) -> "np.ndarray":
    """Compute area-weighted vertex normals from a triangle mesh.

    Parameters
    ----------
    vertices_flat : list of float
        Flat ``[x0, y0, z0, x1, y1, z1, ...]`` vertex array.
    faces : list of [int, int, int]
        Triangle face indices.
    outward : bool
        When ``True`` (default), orient normals to point away from the mesh
        centroid.  This corrects for reversed winding order.

    Returns
    -------
    np.ndarray
        Per-vertex unit normals, shape ``(n_verts, 3)``.
    """
    import numpy as np

    verts = np.array(vertices_flat, dtype=np.float64).reshape(-1, 3)
    n_verts = len(verts)
    normals = np.zeros((n_verts, 3), dtype=np.float64)

    for f in faces:
        v0, v1, v2 = verts[f[0]], verts[f[1]], verts[f[2]]
        edge1 = v1 - v0
        edge2 = v2 - v0
        face_normal = np.cross(edge1, edge2)  # area-weighted (not normalized)
        normals[f[0]] += face_normal
        normals[f[1]] += face_normal
        normals[f[2]] += face_normal

    # Normalize
    lengths = np.linalg.norm(normals, axis=1, keepdims=True)
    lengths = np.maximum(lengths, 1e-12)
    normals /= lengths

    # Orient outward: if majority of normals point toward the centroid, flip
    if outward:
        centroid = verts.mean(axis=0)
        outward_dirs = verts - centroid  # vectors from centroid to each vertex
        dots = np.sum(normals * outward_dirs, axis=1)
        if np.sum(dots < 0) > np.sum(dots > 0):
            normals = -normals

    return normals


def _map_values_to_colors(
    values: "np.ndarray",
    limits: tuple[float, float],
    colors: list[str],
) -> list[str]:
    """Map an array of scalar values to hex colors via a linear ramp.

    ``colors`` is a list of hex color stops (e.g. 3 for blue-white-red).
    Values are clamped to *limits* and linearly interpolated between stops.
    """
    import numpy as np

    lo, hi = float(limits[0]), float(limits[1])
    span = hi - lo
    if span < 1e-12:
        span = 1.0

    # Parse hex colors to RGB floats
    def _hex_to_rgb(h: str) -> tuple[float, float, float]:
        h = h.lstrip("#")
        if len(h) == 3:
            h = h[0] * 2 + h[1] * 2 + h[2] * 2
        return (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0)

    stops = [_hex_to_rgb(c) for c in colors]
    n_stops = len(stops)

    result: list[str] = []
    for v in values:
        t = float(np.clip((v - lo) / span, 0.0, 1.0))
        # Map t to position across stops
        pos = t * (n_stops - 1)
        idx = int(pos)
        frac = pos - idx
        if idx >= n_stops - 1:
            idx = n_stops - 2
            frac = 1.0
        r = stops[idx][0] * (1 - frac) + stops[idx + 1][0] * frac
        g = stops[idx][1] * (1 - frac) + stops[idx + 1][1] * frac
        b = stops[idx][2] * (1 - frac) + stops[idx + 1][2] * frac
        result.append(f"#{int(r*255):02x}{int(g*255):02x}{int(b*255):02x}")
    return result


def _normalize_legend_orientation(orientation: str) -> str:
    """Validate the on-canvas colour-bar orientation.

    Mirrors R's match.arg(): an unknown value is an error rather than a silent
    fallback, so a typo cannot quietly render a horizontal bar when a vertical
    one was asked for.
    """
    value = str(orientation).lower()
    if value not in ("horizontal", "vertical"):
        raise ValueError(
            "legend_orientation must be 'horizontal' or 'vertical', "
            f"got {orientation!r}"
        )
    return value


def mesh_dist3d(
    reference: Any,
    target: Any = None,
    *,
    distvec: Any = None,
    colorramp: Sequence[str] = ("#1d4ed8", "#f8fafc", "#b91c1c"),
    limits: tuple[float, float] | None = None,
    alpha: float = 1.0,
    displace: bool | float = False,
    wireframe: bool = False,
    name: str | None = None,
    legend_orientation: str = "horizontal",
    legend_position: Any = "topright",
) -> dict[str, Any] | list[dict[str, Any]]:
    """Visualize per-vertex mesh differences as a heatmap.

    Port of the R ``meshDist()`` function.  Compares two matching-topology
    meshes vertex-by-vertex, colors the reference mesh by signed displacement
    along the reference vertex normals using a Babylon shader.

    Parameters
    ----------
    reference :
        A ``mesh3d`` / ``babylon_mesh`` dict used as the base mesh.
    target : optional
        A ``mesh3d`` / ``babylon_mesh`` dict with matching topology.
        Omit when *distvec* is used instead.
    distvec : array-like, optional
        Signed per-vertex distance values.  When supplied, the function uses
        the reference mesh normals to map these values onto the heatmap.
        Supply either *target* or *distvec*, not both.
    colorramp : sequence of color strings
        Gradient used for the heatmap (low → mid → high).
    limits : (min, max) tuple, optional
        Clamp range for the color scale.  When ``None``, the range is
        symmetric around zero based on the data.
    alpha : float
        Opacity of the heatmap surface.
    displace : bool or float
        Overlay per-vertex displacement vectors. ``True`` uses scale 1.0.
    wireframe : bool
        Render the heatmap surface as wireframe.
    name : str, optional
        Mesh name.
    """
    import numpy as np

    # Normalize reference
    def _to_mesh(m: Any) -> dict[str, Any]:
        if isinstance(m, dict) and m.get("type") == "mesh3d":
            return m
        return as_babylon_mesh(m)

    ref = _to_mesh(reference)
    ref_v = np.array(ref["vertices"], dtype=np.float64).reshape(-1, 3)
    n_verts = len(ref_v)

    # Compute vertex normals from the mesh
    indices = ref["indices"]
    n_idx = len(indices)
    ref_normals = np.zeros_like(ref_v)
    for tri in range(0, n_idx, 3):
        i0, i1, i2 = indices[tri], indices[tri + 1], indices[tri + 2]
        v0, v1, v2 = ref_v[i0], ref_v[i1], ref_v[i2]
        face_normal = np.cross(v1 - v0, v2 - v0)
        ref_normals[i0] += face_normal
        ref_normals[i1] += face_normal
        ref_normals[i2] += face_normal
    norms = np.linalg.norm(ref_normals, axis=1, keepdims=True)
    norms[norms < 1e-12] = 1.0
    ref_normals = ref_normals / norms

    # Resolve target vs distvec
    if target is None and distvec is None:
        raise ValueError("Provide either `target` or `distvec`.")
    if target is not None and distvec is not None:
        raise ValueError("Supply only one of `target` or `distvec`, not both.")

    if distvec is not None:
        signed_distances = np.asarray(distvec, dtype=np.float64).ravel()
        if len(signed_distances) != n_verts:
            raise ValueError(
                f"`distvec` must have {n_verts} values, got {len(signed_distances)}."
            )
        displacement = ref_normals * signed_distances[:, None]
        target_vertices = ref_v + displacement
    else:
        tgt = _to_mesh(target)
        tgt_v = np.array(tgt["vertices"], dtype=np.float64).reshape(-1, 3)
        target_vertices = tgt_v
        if len(tgt_v) != n_verts:
            raise ValueError(
                f"`reference` and `target` must have the same number of vertices "
                f"({n_verts} vs {len(tgt_v)})."
            )
        displacement = tgt_v - ref_v
        signed_distances = np.sum(displacement * ref_normals, axis=1)

    # Compute limits
    if limits is None:
        abs_max = max(float(np.max(np.abs(signed_distances))), 1e-6)
        limits = (-abs_max, abs_max)

    # Encode the signed scalar in the normal channel as (val, 0, 0) per vertex
    # so the unified heatmap shader can read it from normal.x.
    colors_list = [str(c) for c in colorramp]
    encoded_normals: list[float] = []
    for s in signed_distances:
        encoded_normals.extend([float(s), 0.0, 0.0])

    mesh = deepcopy(ref)
    mesh["name"] = name or ref.get("name", "meshDist")
    mesh["normals"] = encoded_normals
    mesh["material"] = shader_material3d(
        name="comparisonHeatmap",
        vertex=_heatmap_vertex_shader(),
        fragment=_heatmap_fragment_shader(),
        attributes=["position", "normal"],
        uniforms={
            "diffMin": float(limits[0]),
            "diffMax": float(limits[1]),
            "alpha": float(alpha),
            "useLighting": 0.0,
        },
        textures={
            "colorRamp": {
                "type": "gradient",
                "colors": colors_list,
                "width": 256,
                "height": 1,
            },
        },
        alpha=alpha,
        backface_culling=False,
    )
    if wireframe:
        mesh["wireframe"] = True

    mesh["heatmap_legend"] = {
        "title": "Difference Scale",
        "subtitle": "Signed displacement",
        "colorramp": colors_list,
        "diff_min": float(limits[0]),
        "diff_max": float(limits[1]),
        "orientation": _normalize_legend_orientation(legend_orientation),
        "position": legend_position,
    }

    # Displacement vectors overlay
    displace_scale = 0.0
    if displace is True:
        displace_scale = 1.0
    elif isinstance(displace, (int, float)) and displace:
        displace_scale = float(displace)

    if displace_scale > 0:
        displaced = ref_v + displacement * displace_scale
        seg_points: list[list[float]] = []
        for vi in range(n_verts):
            seg_points.append(ref_v[vi].tolist())
            seg_points.append(displaced[vi].tolist())

        # Color each segment by its signed distance using the colorramp
        seg_colors = _map_values_to_colors(
            signed_distances, limits, colors_list
        )

        seg_obj = {
            "type": "segments3d",
            "points": seg_points,
            "color": seg_colors,
            "alpha": 1.0,
            # None keeps these as thin screen-space lines. Under `size_mode`
            # "world" an explicit width would be read as a tube radius in scene
            # units, which would render displacement vectors as fat tubes.
            "width": None,
            "size_mode": "world",
        }
        if alpha <= 0:
            # Hide the mesh surface but keep it for camera framing
            mesh["visible"] = False
        return [mesh, seg_obj]

    return mesh


def _comparison_heatmap_vertex_shader() -> str:
    return _heatmap_vertex_shader()


def _comparison_heatmap_fragment_shader() -> str:
    return _heatmap_fragment_shader()


def _compute_projection_dirs(
    verts_3d: "np.ndarray",
    mode: str,
) -> "np.ndarray":
    """Compute per-vertex projection directions for signed displacement.

    Parameters
    ----------
    verts_3d : ndarray, shape (n_verts, 3)
        Vertex positions.
    mode : str
        One of ``"normal"``, ``"radial"``, ``"longitudinal"``,
        ``"circumferential"``.  The ``"normal"`` mode is handled externally
        (requires face indices), so this function only handles the PCA-based
        cylindrical modes.

    Returns
    -------
    ndarray, shape (n_verts, 3)
        Unit direction vectors per vertex.
    """
    import numpy as np

    centroid = verts_3d.mean(axis=0)
    centered = verts_3d - centroid
    cov = centered.T @ centered
    _eigenvalues, eigenvectors = np.linalg.eigh(cov)
    # Principal axis = eigenvector with largest eigenvalue (last column)
    long_axis = eigenvectors[:, -1]

    if mode == "longitudinal":
        # Same direction for every vertex: along the tube axis
        return np.broadcast_to(long_axis, verts_3d.shape).copy()

    # Radial: component of (vertex - centroid) perpendicular to long axis
    proj_on_axis = np.outer(centered @ long_axis, long_axis)
    radial = centered - proj_on_axis
    radial_norms = np.linalg.norm(radial, axis=1, keepdims=True)
    radial_dirs = radial / np.maximum(radial_norms, 1e-12)

    if mode == "radial":
        return radial_dirs

    if mode == "circumferential":
        # Tangent to the circle: cross(long_axis, radial_dir)
        circ = np.cross(long_axis, radial_dirs)
        circ_norms = np.linalg.norm(circ, axis=1, keepdims=True)
        return circ / np.maximum(circ_norms, 1e-12)

    raise ValueError(
        f"Unknown projection mode {mode!r}. "
        "Use True, 'normal', 'radial', 'longitudinal', or 'circumferential'."
    )


def _compute_principal_strains(
    ref_verts: "np.ndarray",
    tgt_verts: "np.ndarray",
    faces: list[list[int]],
    mode: str,
) -> "np.ndarray":
    """Compute per-vertex principal strains from surface deformation.

    For each triangle, computes the 2D deformation gradient F in the local
    tangent plane, then the Green-Lagrange strain tensor E = 0.5*(F^T F - I).
    The eigenvalues of E are the principal strains.  Per-face values are
    mapped to vertices via area-weighted averaging.

    Parameters
    ----------
    ref_verts : ndarray, shape (n_verts, 3)
        Reference vertex positions.
    tgt_verts : ndarray, shape (n_verts, 3)
        Deformed vertex positions.
    faces : list of [int, int, int]
        Triangle face indices.
    mode : str
        ``"max_principal"`` for epsilon_1 or ``"min_principal"`` for epsilon_2.

    Returns
    -------
    ndarray, shape (n_verts,)
        Per-vertex principal strain values.
    """
    import numpy as np

    n_verts = len(ref_verts)
    n_faces = len(faces)

    # Per-face strain computation
    face_vals = np.zeros(n_faces, dtype=np.float64)
    face_areas = np.zeros(n_faces, dtype=np.float64)

    for fi, f in enumerate(faces):
        i0, i1, i2 = f[0], f[1], f[2]

        # Reference edges
        e1_ref = ref_verts[i1] - ref_verts[i0]
        e2_ref = ref_verts[i2] - ref_verts[i0]

        # Deformed edges
        e1_def = tgt_verts[i1] - tgt_verts[i0]
        e2_def = tgt_verts[i2] - tgt_verts[i0]

        # Local 2D basis from reference triangle (Gram-Schmidt)
        t1 = e1_ref.copy()
        t1_len = np.linalg.norm(t1)
        if t1_len < 1e-15:
            continue
        t1 /= t1_len

        t2 = e2_ref - np.dot(e2_ref, t1) * t1
        t2_len = np.linalg.norm(t2)
        if t2_len < 1e-15:
            continue
        t2 /= t2_len

        # Triangle area (for weighting)
        face_areas[fi] = 0.5 * np.linalg.norm(np.cross(e1_ref, e2_ref))

        # Project edges into local 2D coordinates
        # Reference: columns of R_mat = [[e1·t1, e2·t1], [e1·t2, e2·t2]]
        R_mat = np.array([
            [np.dot(e1_ref, t1), np.dot(e2_ref, t1)],
            [np.dot(e1_ref, t2), np.dot(e2_ref, t2)],
        ])

        # Deformed: same projection
        D_mat = np.array([
            [np.dot(e1_def, t1), np.dot(e2_def, t1)],
            [np.dot(e1_def, t2), np.dot(e2_def, t2)],
        ])

        # Deformation gradient F = D @ R^{-1}
        det_R = R_mat[0, 0] * R_mat[1, 1] - R_mat[0, 1] * R_mat[1, 0]
        if abs(det_R) < 1e-15:
            continue
        det_D = D_mat[0, 0] * D_mat[1, 1] - D_mat[0, 1] * D_mat[1, 0]
        R_inv = np.array([
            [R_mat[1, 1], -R_mat[0, 1]],
            [-R_mat[1, 0], R_mat[0, 0]],
        ]) / det_R

        F = D_mat @ R_inv

        if mode == "areal":
            # Areal strain: det(F) - 1 (fractional area change)
            face_vals[fi] = det_D / det_R - 1
        else:
            # Green-Lagrange strain: E = 0.5 * (F^T F - I)
            E = 0.5 * (F.T @ F - np.eye(2))

            # Eigenvalues of 2x2 symmetric matrix
            eigvals = np.linalg.eigvalsh(E)
            # eigvalsh returns ascending: eigvals[0] = min, eigvals[1] = max
            if mode == "max_principal":
                face_vals[fi] = eigvals[1]
            else:
                face_vals[fi] = eigvals[0]

    # Area-weighted average to vertices
    vert_vals = np.zeros(n_verts, dtype=np.float64)
    vert_weights = np.zeros(n_verts, dtype=np.float64)

    for fi, f in enumerate(faces):
        w = face_areas[fi]
        if w < 1e-15:
            continue
        for vi in f:
            vert_vals[vi] += face_vals[fi] * w
            vert_weights[vi] += w

    mask = vert_weights > 1e-15
    vert_vals[mask] /= vert_weights[mask]

    return vert_vals


_SIGNED_MODES = frozenset({
    "normal", "radial", "longitudinal", "circumferential",
    "max_principal", "min_principal", "areal",
})


def displacement_heatmap3d(
    reference_meshes: list[Any],
    target_meshes: list[Any],
    *,
    name: str | None = None,
    colorramp: Sequence[str] = ("#1d4ed8", "#f8fafc", "#b91c1c"),
    limits: tuple[float, float] | None = None,
    alpha: float = 1.0,
    wireframe: bool = False,
    displace: bool | float = False,
    signed: bool | str = False,
    legend_orientation: str = "horizontal",
    legend_position: Any = "topright",
) -> dict[str, Any] | list[dict[str, Any]]:
    """Build an animated heatmap mesh that shows per-vertex displacement.

    The returned mesh morphs through the *reference_meshes* geometry while a
    shader colors each vertex by ``|target[i] - reference[i]|``, computed live
    via the normal channel.

    Parameters
    ----------
    reference_meshes : list
        Ordered list of reference mesh dicts/arrays (one per phase).
        The geometry of these meshes is what gets rendered.
    target_meshes : list
        Ordered list of target mesh dicts/arrays (one per phase, same topology).
        The displacement ``target[i] - reference[i]`` is encoded into the
        normal channel so the shader can compute magnitude per vertex.
    colorramp : sequence of color strings
        Gradient used for the heatmap (low → mid → high).
    limits : (min, max) tuple, optional
        Clamp range for the color scale.  When ``None``, the range is
        ``[0, p95]`` of the displacement magnitudes across all phases.
        In ``signed`` mode, auto-limits are symmetric: ``(-p95, +p95)``.
    alpha : float
        Opacity of the heatmap surface.
    wireframe : bool
        Whether to render as wireframe.
    displace : bool or float
        Whether to overlay per-vertex displacement vectors.  ``True`` uses
        scale 1.0; a float specifies the scale factor.  Combined with
        ``alpha=0`` this shows only the displacement vectors.
    signed : bool or str
        Controls how displacement is projected to produce the color value.

        - ``False`` (default): unsigned magnitude ``|displacement|``.
        - ``True`` or ``"normal"``: signed projection onto outward-facing
          surface normals computed from the mesh faces.  Works for any
          closed mesh.
        - ``"radial"``: signed projection onto the radial direction from the
          mesh's PCA-estimated long axis.  Ideal for tube-like structures
          (cardiac walls, blood vessels, bone shafts) where surface normals
          may have non-radial components that cause artifacts from
          twist/shear.
        - ``"longitudinal"``: signed projection along the PCA long axis.
        - ``"circumferential"``: signed projection tangent to the circular
          cross-section (perpendicular to both radial and longitudinal).
        - ``"max_principal"``: maximum principal strain (epsilon_1) from the
          Green-Lagrange strain tensor.  Positive = stretching.
        - ``"min_principal"``: minimum principal strain (epsilon_2).
          Negative = compression.
        - ``"areal"``: areal strain (``det(F) - 1``), the fractional surface
          area change per triangle.  Positive = local expansion, negative =
          local contraction.  Vectors point along mesh normals.

        For signed modes, negative = inward/shortening (blue by default),
        positive = outward/lengthening (red), zero = center of the ramp
        (white).

        When ``displace`` is enabled and a directional signed mode is active,
        the displacement vectors are projected onto the visualized direction
        so that vector length matches the heatmap color.
    """
    import numpy as np

    # Normalize signed parameter: True → "normal", str validated, False stays
    if signed is True:
        signed_mode: str | None = "normal"
    elif isinstance(signed, str):
        signed_mode = signed.lower()
        if signed_mode not in _SIGNED_MODES:
            raise ValueError(
                f"signed={signed!r} not recognised. "
                f"Use one of: True, {', '.join(repr(m) for m in sorted(_SIGNED_MODES))}."
            )
    else:
        signed_mode = None  # unsigned magnitude

    if len(reference_meshes) != len(target_meshes):
        raise ValueError(
            "`reference_meshes` and `target_meshes` must have the same length."
        )
    if len(reference_meshes) < 2:
        raise ValueError("Need at least 2 phases for an animated heatmap.")

    # Normalize all meshes to babylon_mesh dicts
    def _to_mesh(m: Any) -> dict[str, Any]:
        if isinstance(m, dict) and m.get("type") == "mesh3d":
            return m
        return as_babylon_mesh(m)

    refs = [_to_mesh(m) for m in reference_meshes]
    tgts = [_to_mesh(m) for m in target_meshes]

    n_verts = len(refs[0]["vertices"])

    # Compute displacement vectors per phase: target - reference
    displacements: list[list[float]] = []
    all_magnitudes: list[float] = []
    # For signed mode: per-phase signed scalars stored in normal.x
    signed_normals: list[list[float]] = []
    all_signed: list[float] = []
    # Per-phase projection directions (for vector overlay projection)
    proj_dirs_per_phase: list["np.ndarray | None"] = []
    is_principal = signed_mode in ("max_principal", "min_principal", "areal")

    for ref, tgt in zip(refs, tgts):
        ref_v = np.array(ref["vertices"], dtype=np.float64)
        tgt_v = np.array(tgt["vertices"], dtype=np.float64)
        disp = tgt_v - ref_v
        displacements.append(disp.tolist())
        # Per-vertex magnitudes for limit computation
        mags = np.sqrt(disp[0::3] ** 2 + disp[1::3] ** 2 + disp[2::3] ** 2)
        all_magnitudes.extend(mags.tolist())

        if signed_mode is not None:
            disp_3d = disp.reshape(-1, 3)
            verts_3d = ref_v.reshape(-1, 3)

            if is_principal:
                # Principal strain from Green-Lagrange tensor
                faces_raw = ref.get("indices") or ref.get("faces")
                if faces_raw is None:
                    raise ValueError(
                        "Principal strain modes require reference meshes "
                        "with face indices"
                    )
                if isinstance(faces_raw[0], (int, float)):
                    faces_list = [
                        [int(faces_raw[j]), int(faces_raw[j + 1]), int(faces_raw[j + 2])]
                        for j in range(0, len(faces_raw), 3)
                    ]
                else:
                    faces_list = [[int(x) for x in f] for f in faces_raw]
                tgt_3d = tgt_v.reshape(-1, 3)
                signed_proj = _compute_principal_strains(
                    verts_3d, tgt_3d, faces_list, signed_mode
                )
                if signed_mode == "areal":
                    # Vectors along mesh normals, scaled by areal strain
                    vnormals = _compute_vertex_normals(ref_v.tolist(), faces_list)
                    proj_dirs_per_phase.append(vnormals)
                else:
                    proj_dirs_per_phase.append(None)  # no direction for principal
            elif signed_mode == "normal":
                # Project onto outward-facing surface normals
                faces_raw = ref.get("indices") or ref.get("faces")
                if faces_raw is None:
                    raise ValueError(
                        "signed=True (normal mode) requires reference meshes "
                        "with face indices"
                    )
                if isinstance(faces_raw[0], (int, float)):
                    faces_list = [
                        [int(faces_raw[j]), int(faces_raw[j + 1]), int(faces_raw[j + 2])]
                        for j in range(0, len(faces_raw), 3)
                    ]
                else:
                    faces_list = [[int(x) for x in f] for f in faces_raw]
                vnormals = _compute_vertex_normals(ref_v.tolist(), faces_list)
                proj_dirs = vnormals
                signed_proj = np.sum(disp_3d * proj_dirs, axis=1)
                proj_dirs_per_phase.append(proj_dirs)
            else:
                # PCA-based cylindrical decomposition
                proj_dirs = _compute_projection_dirs(verts_3d, signed_mode)
                signed_proj = np.sum(disp_3d * proj_dirs, axis=1)
                proj_dirs_per_phase.append(proj_dirs)

            all_signed.extend(signed_proj.tolist())
            # Encode signed scalar in normal channel as (s, 0, 0) per vertex
            signed_nrm: list[float] = []
            for s in signed_proj:
                signed_nrm.extend([float(s), 0.0, 0.0])
            signed_normals.append(signed_nrm)
        else:
            proj_dirs_per_phase.append(None)

    # Auto-compute limits if not provided
    if limits is None:
        if signed_mode is not None:
            abs_vals = np.abs(np.array(all_signed))
            diff_max = float(np.percentile(abs_vals, 95))
            diff_max = max(diff_max, 1e-6)
            limits = (-diff_max, diff_max)
        else:
            mag_arr = np.array(all_magnitudes)
            diff_max = float(np.percentile(mag_arr, 95))
            diff_max = max(diff_max, 1e-6)
            limits = (0.0, diff_max)

    # Build the morph sequence with displacement vectors as normals.
    # Use the ref mesh dicts directly (they're already babylon_mesh format).
    phase_meshes = []
    for i, ref in enumerate(refs):
        m = deepcopy(ref)
        m["name"] = f"{name or 'heatmap'}-phase-{i}"
        phase_meshes.append(m)

    if signed_mode:
        normals_data = signed_normals
    else:
        # Pre-compute per-vertex magnitude and encode as [mag, 0, 0] so
        # morph interpolation lerps the scalar, matching vector overlay.
        normals_data = []
        for disp in displacements:
            arr = np.array(disp).reshape(-1, 3)
            mags = np.linalg.norm(arr, axis=1)
            nrm = np.zeros_like(arr)
            nrm[:, 0] = mags
            normals_data.append(nrm.ravel().tolist())

    seq_mesh = morph_sequence3d(
        phase_meshes,
        name=name or "heatmap",
        normals_per_phase=normals_data,
    )

    # Apply shader material
    is_signed = signed_mode is not None
    colors_list = [str(c) for c in colorramp]
    seq_mesh["material"] = shader_material3d(
        name="displacementHeatmap",
        vertex=_heatmap_vertex_shader(),
        fragment=_heatmap_fragment_shader(),
        attributes=["position", "normal"],
        uniforms={
            "diffMin": float(limits[0]),
            "diffMax": float(limits[1]),
            "alpha": float(alpha),
            "useLighting": 0.0,
        },
        textures={
            "colorRamp": {
                "type": "gradient",
                "colors": colors_list,
                "width": 256,
                "height": 1,
            },
        },
        alpha=alpha,
        backface_culling=False,
    )

    if wireframe:
        seq_mesh["wireframe"] = True

    # Attach limit metadata for legend/diagnostics
    seq_mesh["heatmap_legend"] = {
        "title": (
            "Areal strain" if signed_mode == "areal"
            else "Strain (max principal)" if signed_mode == "max_principal"
            else "Strain (min principal)" if signed_mode == "min_principal"
            else f"Displacement ({signed_mode})" if signed_mode
            else "Displacement"
        ),
        "colorramp": colors_list,
        "diff_min": float(limits[0]),
        "diff_max": float(limits[1]),
        "orientation": _normalize_legend_orientation(legend_orientation),
        "position": legend_position,
    }

    # Displacement vectors overlay
    displace_scale = 0.0
    if displace is True:
        displace_scale = 1.0
    elif isinstance(displace, (int, float)) and displace:
        displace_scale = float(displace)

    if displace_scale > 0:
        # Build animated displacement vectors as a wireframe mesh3d with
        # morph targets.  Each segment is a degenerate triangle so that
        # wireframe rendering draws a line from start → end.  The existing
        # morph-sequence animation system interpolates vertex positions
        # automatically.
        #
        # Colors are animated via the normal channel + shader (same approach
        # as the heatmap surface).  Each vector's two vertices store the
        # per-vertex scalar in ``normal.x`` so the shader maps it through
        # the color ramp every frame.
        n_v = n_verts  # flat xyz count
        n_pts = n_v // 3  # actual vertex count

        # Degenerate-triangle indices (shared across all phases)
        seg_indices: list[int] = []
        for vi in range(n_pts):
            seg_indices.extend([2 * vi, 2 * vi + 1, 2 * vi])

        # Build per-phase segment meshes + per-phase normals for the shader
        seg_phase_meshes: list[dict[str, Any]] = []
        vec_normals_per_phase: list[list[float]] = []
        for phase_i in range(len(refs)):
            ref_v = np.array(refs[phase_i]["vertices"], dtype=np.float64)
            disp_v = np.array(displacements[phase_i], dtype=np.float64)

            # For directional signed modes, project vectors onto the
            # visualized direction so length matches heatmap color.
            phase_proj = proj_dirs_per_phase[phase_i] if phase_i < len(proj_dirs_per_phase) else None
            if signed_mode and phase_proj is not None:
                if is_principal:
                    # Strain modes: scale directions by strain scalar
                    strain_scalar = np.array(signed_normals[phase_i], dtype=np.float64)[0::3]
                    projected_disp = (phase_proj * strain_scalar[:, np.newaxis]).ravel()
                else:
                    # Displacement modes: project displacement onto direction
                    disp_3d = disp_v.reshape(-1, 3)
                    proj_scalar = np.sum(disp_3d * phase_proj, axis=1, keepdims=True)
                    projected_disp = (phase_proj * proj_scalar).ravel()
                displaced = ref_v + projected_disp * displace_scale
            else:
                displaced = ref_v + disp_v * displace_scale

            # Compute per-vertex scalar for this phase
            if signed_mode and signed_normals:
                phase_signed = np.array(signed_normals[phase_i], dtype=np.float64)
                phase_vals = phase_signed[0::3]  # signed scalar per vertex
            else:
                phase_vals = np.sqrt(
                    disp_v[0::3] ** 2 + disp_v[1::3] ** 2 + disp_v[2::3] ** 2
                )

            # Interleave vertices: [sx0,sy0,sz0, ex0,ey0,ez0, ...]
            # Interleave normals:  [(val0,0,0), (val0,0,0), ...]
            # Both start and end vertex of each segment get the same scalar.
            seg_verts: list[float] = []
            seg_nrms: list[float] = []
            for vi in range(n_pts):
                bi = vi * 3
                seg_verts.extend([
                    float(ref_v[bi]), float(ref_v[bi + 1]), float(ref_v[bi + 2]),
                    float(displaced[bi]), float(displaced[bi + 1]), float(displaced[bi + 2]),
                ])
                val = float(phase_vals[vi])
                seg_nrms.extend([val, 0.0, 0.0, val, 0.0, 0.0])

            seg_phase_meshes.append({
                "type": "mesh3d",
                "name": f"{name or 'heatmap'}-vectors-{phase_i}",
                "vertices": seg_verts,
                "indices": seg_indices,
            })
            vec_normals_per_phase.append(seg_nrms)

        vec_seq = morph_sequence3d(
            seg_phase_meshes,
            name=f"{name or 'heatmap'}-vectors",
            normals_per_phase=vec_normals_per_phase,
        )
        vec_seq["wireframe"] = True

        # Use the displacement-heatmap shader so colors animate per-phase.
        # The shader reads normal.x (signed scalar) or length(normal)
        # (unsigned magnitude) and maps through the color ramp texture.
        # wireframe MUST be in the material spec because applyMaterial()
        # uses primitive.material and skips legacyMaterialSpec().
        vec_shader = shader_material3d(
            name="vectorHeatmap",
            vertex=_heatmap_vertex_shader(),
            fragment=_heatmap_fragment_shader(),
            attributes=["position", "normal"],
            uniforms={
                "diffMin": float(limits[0]),
                "diffMax": float(limits[1]),
                "alpha": 1.0,
                "useLighting": 0.0,
            },
            textures={
                "colorRamp": {
                    "type": "gradient",
                    "colors": colors_list,
                    "width": 256,
                    "height": 1,
                },
            },
            alpha=1.0,
            backface_culling=False,
        )
        vec_shader["wireframe"] = True
        vec_seq["material"] = vec_shader

        if alpha <= 0:
            # Don't include the surface mesh at all — it would bloat the
            # camera bounds and push the vectors to a tiny portion of the
            # viewport.
            return [vec_seq]
        return [seq_mesh, vec_seq]

    return seq_mesh


def aha_segments3d(
    meshes: list[Any],
    *,
    n_long: int = 21,
    n_circ: int = 24,
    color: str = "#c0c0c0",
    alpha: float = 0.8,
    name: str | None = None,
    style: str = "tube",
    tube_radius: float | None = None,
    tube_segments: int = 6,
) -> dict[str, Any]:
    import numpy as np

    if style not in ("tube", "wireframe"):
        raise ValueError(f"`style` must be 'tube' or 'wireframe', got {style!r}")
    n_long = int(n_long)
    n_circ = int(n_circ)
    n_rings = n_long - 1

    if len(meshes) < 2:
        raise ValueError("`meshes` must have at least 2 phases.")

    ring_rows = [0]
    if n_rings > 7:
        ring_rows.append(7)
    if n_rings > 14:
        ring_rows.append(14)
    if n_rings > 17:
        ring_rows.append(17)

    ring_paths = []
    for r in ring_rows:
        ring_paths.append(list(range(r * n_circ, r * n_circ + n_circ)))

    sector_paths: list[list[int]] = []
    basal_w = n_circ // 6
    apical_w = n_circ // 4

    for s in range(6):
        j = s * basal_w
        sector_paths.append([i * n_circ + j for i in range(0, min(8, n_long))])
    if n_rings > 7:
        for s in range(6):
            j = s * basal_w
            sector_paths.append([i * n_circ + j for i in range(7, min(15, n_long))])
    if n_rings > 14:
        for s in range(4):
            j = s * apical_w
            sector_paths.append([i * n_circ + j for i in range(14, min(18, n_long))])

    all_paths = [(p, True) for p in ring_paths] + [(p, False) for p in sector_paths]

    if len(all_paths) == 0:
        raise ValueError("No AHA segment boundaries found for the given grid dimensions.")

    if style == "tube":
        if tube_radius is None:
            v1 = meshes[0]["vertices"] if isinstance(meshes[0], dict) else as_babylon_mesh(meshes[0])["vertices"]
            vmat = np.array(v1, dtype=np.float64).reshape(-1, 3)
            edge_lens = np.array([
                np.linalg.norm(vmat[j] - vmat[(j + 1) % n_circ])
                for j in range(n_circ)
            ])
            tube_radius = float(np.mean(edge_lens) * 0.04)
        tube_segments = max(int(tube_segments), 3)

        angles = np.linspace(0, 2 * np.pi, tube_segments, endpoint=False)
        cos_a = np.cos(angles)
        sin_a = np.sin(angles)

        phase_meshes = []
        for pi, m in enumerate(meshes):
            md = m if isinstance(m, dict) and m.get("type") == "mesh3d" else as_babylon_mesh(m)
            vmat = np.array(md["vertices"], dtype=np.float64).reshape(-1, 3)

            all_verts: list[float] = []
            all_indices: list[int] = []
            v_offset = 0

            for path_indices, closed in all_paths:
                path_mat = vmat[path_indices]
                N = len(path_indices)
                if N < 2:
                    continue

                tangents = np.zeros((N, 3))
                for i in range(N):
                    if closed:
                        p_prev = path_mat[(i - 1) % N]
                        p_next = path_mat[(i + 1) % N]
                    else:
                        p_prev = path_mat[max(i - 1, 0)]
                        p_next = path_mat[min(i + 1, N - 1)]
                    tv = p_next - p_prev
                    tl = np.linalg.norm(tv)
                    tangents[i] = tv / tl if tl > 1e-12 else np.array([0.0, 0.0, 1.0])

                path_center = path_mat.mean(axis=0)
                normals = np.zeros((N, 3))
                for i in range(N):
                    outward = path_mat[i] - path_center
                    outward -= np.dot(outward, tangents[i]) * tangents[i]
                    ol = np.linalg.norm(outward)
                    if ol > 1e-12:
                        normals[i] = outward / ol
                    else:
                        seed = np.array([1.0, 0.0, 0.0]) if abs(tangents[i, 0]) < 0.9 else np.array([0.0, 1.0, 0.0])
                        nv = np.cross(tangents[i], seed)
                        normals[i] = nv / np.linalg.norm(nv)

                tube_verts = np.zeros((N * tube_segments, 3))
                for i in range(N):
                    bv = np.cross(tangents[i], normals[i])
                    for s in range(tube_segments):
                        offset = tube_radius * (cos_a[s] * normals[i] + sin_a[s] * bv)
                        tube_verts[i * tube_segments + s] = path_mat[i] + offset

                n_tube_rings = N if closed else N - 1
                for i in range(n_tube_rings):
                    i_next = (i + 1) % N if closed else i + 1
                    for s in range(tube_segments):
                        s_next = (s + 1) % tube_segments
                        v00 = v_offset + i * tube_segments + s
                        v01 = v_offset + i * tube_segments + s_next
                        v10 = v_offset + i_next * tube_segments + s
                        v11 = v_offset + i_next * tube_segments + s_next
                        all_indices.extend([v00, v01, v10, v01, v11, v10])

                all_verts.extend(tube_verts.ravel().tolist())
                v_offset += N * tube_segments

            phase_meshes.append({
                "type": "mesh3d",
                "name": f"{name or 'aha-segments'}-phase-{pi + 1}",
                "vertices": all_verts,
                "indices": all_indices,
            })

        seq_mesh = morph_sequence3d(phase_meshes, name=name or "aha-segments")
        seq_mesh["color"] = color
        seq_mesh["alpha"] = alpha
        seq_mesh["unlit"] = True
        seq_mesh["renderingGroupId"] = 1
        return seq_mesh

    # wireframe style
    def _aha_segment(ring: int, circ: int) -> int:
        if ring < 7:
            return 1 + circ // (n_circ // 6)
        elif ring < 14:
            return 7 + circ // (n_circ // 6)
        elif ring < 17:
            return 13 + circ // (n_circ // 4)
        else:
            return 17

    boundary_edges: list[tuple[int, int]] = []
    for i in range(n_rings):
        for j in range(n_circ):
            seg = _aha_segment(i, j)
            j_next = (j + 1) % n_circ
            seg_right = _aha_segment(i, j_next)
            if seg != seg_right:
                boundary_edges.append((i * n_circ + j_next, (i + 1) * n_circ + j_next))
            if i < n_rings - 1:
                seg_below = _aha_segment(i + 1, j)
                if seg != seg_below:
                    boundary_edges.append(((i + 1) * n_circ + j, (i + 1) * n_circ + j_next))

    n_edges = len(boundary_edges)
    if n_edges == 0:
        raise ValueError("No AHA segment boundaries found.")

    seg_indices: list[int] = []
    for ei in range(n_edges):
        idx0 = ei * 2
        seg_indices.extend([idx0, idx0 + 1, idx0])

    phase_meshes = []
    for pi, m in enumerate(meshes):
        md = m if isinstance(m, dict) and m.get("type") == "mesh3d" else as_babylon_mesh(m)
        all_verts = np.array(md["vertices"], dtype=np.float64).reshape(-1, 3)
        seg_verts: list[float] = []
        for v0_idx, v1_idx in boundary_edges:
            seg_verts.extend(all_verts[v0_idx].tolist())
            seg_verts.extend(all_verts[v1_idx].tolist())
        phase_meshes.append({
            "type": "mesh3d",
            "name": f"{name or 'aha-segments'}-phase-{pi + 1}",
            "vertices": seg_verts,
            "indices": seg_indices,
        })

    seq_mesh = morph_sequence3d(phase_meshes, name=name or "aha-segments")
    seq_mesh["wireframe"] = True
    seq_mesh["color"] = color
    seq_mesh["alpha"] = alpha
    seq_mesh["zOffset"] = -4
    return seq_mesh


# Element sizing --------------------------------------------------------------
# ``size_mode="world"`` (the default) treats radius/size/width as absolute
# lengths in scene units, so elements keep a fixed size regardless of how many
# points are plotted or how tightly they cluster.
#
# ``size_mode="relative"`` restores the legacy behaviour, where the value is a
# fraction of the plotted point cloud's own radius. That is what made spheres
# shrink as points bunched together, and made a single point collapse to a
# hardcoded fallback scale.
_SIZE_MODES = ("world", "relative")


def _normalize_size_mode(size_mode: str) -> str:
    if size_mode not in _SIZE_MODES:
        raise ValueError(
            f"`size_mode` must be one of {_SIZE_MODES!r}, got {size_mode!r}."
        )
    return size_mode


def _normalize_element_size(value: float | None, *, name: str) -> float | None:
    """Sizes are optional: ``None`` means auto-size from the scene bounds."""
    if value is None:
        return None
    return _normalize_scalar(value, name=name, lower=0)


def points3d(
    x: Any,
    y: Any = None,
    z: Any = None,
    *,
    color: str | Sequence[str] = "black",
    size: float | None = None,
    alpha: float = 1.0,
    size_mode: str = "world",
) -> dict[str, Any]:
    points = _normalize_xyz_points(x, y, z, name="points")
    return {
        "type": "points3d",
        "points": points,
        "color": _normalize_color_sequence(color, n=len(points)),
        "size": _normalize_element_size(size, name="size"),
        "size_mode": _normalize_size_mode(size_mode),
        "alpha": _normalize_scalar(alpha, name="alpha", lower=0),
    }


# Babylon spheres read larger than rgl spheres for the same nominal radius, so
# "relative" mode keeps a small compatibility factor to match rgl expectations.
_RGL_SPHERE_RADIUS_FACTOR = 1.0 / 12.0


def spheres3d(
    x: Any,
    y: Any = None,
    z: Any = None,
    *,
    radius: float | None = None,
    color: str | Sequence[str] = "gray40",
    alpha: float = 1.0,
    specularity: str = "#000000",
    size_mode: str = "world",
) -> dict[str, Any]:
    points = _normalize_xyz_points(x, y, z, name="points")
    size_mode = _normalize_size_mode(size_mode)
    radius = _normalize_element_size(radius, name="radius")
    if size_mode == "relative" and radius is not None:
        radius *= _RGL_SPHERE_RADIUS_FACTOR
    return {
        "type": "spheres3d",
        "points": points,
        "radius": radius,
        "size_mode": size_mode,
        "color": _normalize_color_sequence(color, n=len(points)),
        "alpha": _normalize_scalar(alpha, name="alpha", lower=0),
        "specularity": _normalize_color(specularity),
    }


def segments3d(
    x: Any,
    y: Any = None,
    z: Any = None,
    *,
    color: str | Sequence[str] = "black",
    alpha: float = 1.0,
    width: float | None = None,
    size_mode: str = "world",
) -> dict[str, Any]:
    points = _normalize_xyz_points(x, y, z, name="points")
    if len(points) % 2 != 0:
        raise ValueError("`segments3d()` requires an even number of points.")
    return {
        "type": "segments3d",
        "points": points,
        "color": _normalize_color_sequence(color, n=len(points) // 2),
        "alpha": _normalize_scalar(alpha, name="alpha", lower=0),
        "width": _normalize_element_size(width, name="width"),
        "size_mode": _normalize_size_mode(size_mode),
    }


def lines3d(
    x: Any,
    y: Any = None,
    z: Any = None,
    *,
    color: str = "black",
    alpha: float = 1.0,
    width: float | None = None,
    size_mode: str = "world",
) -> dict[str, Any]:
    points = _normalize_xyz_points(x, y, z, name="points")
    if len(points) < 2:
        raise ValueError("`lines3d()` requires at least two points.")
    return {
        "type": "lines3d",
        "points": points,
        "color": _normalize_color(color),
        "alpha": _normalize_scalar(alpha, name="alpha", lower=0),
        "width": _normalize_element_size(width, name="width"),
        "size_mode": _normalize_size_mode(size_mode),
    }


def text3d(
    x: Any,
    y: Any = None,
    z: Any = None,
    *,
    texts: str | Sequence[str],
    color: str = "black",
    cex: float = 1.0,
) -> dict[str, Any]:
    points = _normalize_xyz_points(x, y, z, name="points")
    labels = [str(item) for item in ([texts] if isinstance(texts, str) else _as_list(texts))]
    if len(labels) == 1 and len(points) > 1:
        labels = labels * len(points)
    if len(labels) != len(points):
        raise ValueError("`text3d()` requires one label per point.")
    return {
        "type": "text3d",
        "points": points,
        "texts": labels,
        "color": _normalize_color(color),
        "cex": _normalize_scalar(cex, name="cex", lower=0),
    }


def planes3d(
    coefficients: Sequence[float] | Sequence[Sequence[float]],
    *,
    color: str = "gray70",
    alpha: float = 0.4,
    size: float | None = None,
) -> dict[str, Any]:
    rows = _as_list(coefficients)
    if not rows:
        raise ValueError("`coefficients` cannot be empty.")
    if isinstance(rows[0], (list, tuple)):
        coeff_rows = [list(row) for row in rows]
        if any(len(row) != 4 for row in coeff_rows):
            raise ValueError("Plane coefficients must have shape (n, 4).")
        normalized_coeffs: list[list[float]] | list[float] = [
            [float(value) for value in row] for row in coeff_rows
        ]
    else:
        if len(rows) != 4:
            raise ValueError("A single plane requires exactly 4 coefficients.")
        normalized_coeffs = [float(value) for value in rows]

    primitive: dict[str, Any] = {
        "type": "planes3d",
        "coefficients": normalized_coeffs,
        "color": _normalize_color(color),
        "alpha": _normalize_scalar(alpha, name="alpha", lower=0),
    }
    if size is not None:
        primitive["size"] = _normalize_scalar(size, name="size", lower=0)
    return primitive


def dof3d(
    *,
    focus_distance: float | None = None,
    f_stop: float | None = None,
    focal_length: float | None = None,
    blur_level: str = "low",
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "type": "depth_of_field",
        "blur_level": blur_level,
    }
    if focus_distance is not None:
        spec["focus_distance"] = focus_distance
    if f_stop is not None:
        spec["f_stop"] = f_stop
    if focal_length is not None:
        spec["focal_length"] = focal_length
    return _normalize_postprocess(spec)


def postprocess3d(type: str, **kwargs: Any) -> dict[str, Any]:
    return _normalize_postprocess({"type": type, **kwargs})


def render_scene3d(
    scene: Scene,
    *,
    width: int = 900,
    height: int = 700,
    renderer: str = "iframe",
) -> BabylonWidget:
    global _LAST_ANYWIDGET
    scene = scene.clone()
    if renderer == "anywidget":
        w = BabylonWidget(scene=scene, width=width, height=height)
        _LAST_ANYWIDGET = w
        return w
    limitations = _scene_iframe_limitations(scene)
    if limitations:
        warnings.warn(
            "The `iframe` renderer is a portable viewer/export surface and does not fully support "
            + ", ".join(limitations)
            + ". Use `renderer=\"anywidget\"` for the first-class interactive Python experience.",
            UserWarning,
            stacklevel=2,
        )
    return BabylonHTMLWidget(scene=scene, width=width, height=height)


def _scene_from_object(
    x: Any,
    *,
    color: Optional[str],
    alpha: Optional[float],
    axes: bool,
    nticks: int,
    add: bool,
    wireframe: bool = False,
) -> Scene:
    global _CURRENT_SCENE

    primitive = as_babylon_mesh(
        x,
        color=color,
        alpha=alpha,
        wireframe=wireframe,
    )
    if add and _CURRENT_SCENE is not None:
        scene = _CURRENT_SCENE.append(primitive)
    else:
        scene = scene3d(objects=[primitive], scene={"axes": bool(axes), "nticks": int(nticks)})
    _CURRENT_SCENE = scene.clone()
    return scene


def plot3d(
    x: Any,
    *,
    color: Optional[str] = None,
    alpha: Optional[float] = None,
    axes: bool = True,
    nticks: int = 5,
    add: bool = False,
    width: int = 900,
    height: int = 700,
    renderer: str = "iframe",
) -> BabylonWidget:
    scene = _scene_from_object(
        x,
        color=color,
        alpha=alpha,
        axes=axes,
        nticks=nticks,
        add=add,
        wireframe=False,
    )
    widget = render_scene3d(scene, width=width, height=height, renderer=renderer)
    _display_in_notebook(widget)
    return widget


def snapshot3d(
    filename: str | Path = "snapshot3d.png",
    *,
    widget: Optional[Any] = None,
    timeout: float = 10.0,
    vwidth: Optional[int] = None,
    vheight: Optional[int] = None,
    delay: float = 0.5,
) -> Path:
    """Capture a screenshot of a rendered scene and save to a file.

    When a live anywidget is available, the JS side renders one frame, calls
    ``canvas.toDataURL("image/png")``, and sends the data back through the
    ``_snapshot_data`` traitlet.  If no live widget response arrives, Babylonian
    falls back to an offline capture path: it saves a standalone HTML scene and
    screenshots its ``<canvas>`` with headless Playwright.

    Parameters
    ----------
    filename:
        Output path (default ``"snapshot3d.png"``).
    widget:
        A :class:`BabylonWidget` instance.  Defaults to the last widget
        created by :func:`render_scene3d` with ``renderer="anywidget"``.  If a
        :class:`Scene` or :class:`BabylonHTMLWidget` is supplied, Babylonian uses
        the offline capture path directly.
    timeout:
        Maximum seconds to wait for either the live widget response or the
        offline browser capture (default 10).
    vwidth, vheight:
        Optional viewport width and height for offline capture.  Defaults to
        the widget's dimensions when available.
    delay:
        Extra seconds to wait before capturing an offline screenshot.  This
        mirrors R's `snapshot3d()` delay behavior and helps stabilize dynamic
        scenes after initial render.

    Returns
    -------
    The resolved output :class:`~pathlib.Path`.
    """
    target = widget if widget is not None else (_LAST_ANYWIDGET if _LAST_ANYWIDGET is not None else _CURRENT_SCENE)
    if target is None:
        raise RuntimeError(
            "No Babylonian scene is available. Render a scene first or pass `widget=`."
        )

    out = Path(filename)
    out.parent.mkdir(parents=True, exist_ok=True)

    if hasattr(target, "_snapshot_request"):
        try:
            return _snapshot_from_live_anywidget(target, out, timeout=timeout)
        except TimeoutError:
            pass

    scene, width, height = _snapshot_scene_and_dimensions(
        target,
        vwidth=vwidth,
        vheight=vheight,
    )
    return _snapshot_from_offline_html(
        scene,
        out,
        width=width,
        height=height,
        timeout=timeout,
        delay=delay,
    )


def _snapshot_from_live_anywidget(widget: Any, out: Path, *, timeout: float) -> Path:
    # Record current value so we can detect when JS sends a new one.
    old_data = widget._snapshot_data
    widget._snapshot_request = widget._snapshot_request + 1

    # Poll for the response.  We can't use threading.Event because Jupyter's
    # single-threaded kernel won't process incoming traitlet updates while the
    # main thread is blocked.  time.sleep() yields to the kernel IO loop.
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.1)
        if widget._snapshot_data and widget._snapshot_data != old_data:
            break
    else:
        raise TimeoutError(
            f"Snapshot not received within {timeout}s.  "
            "Is the widget displayed in a running Jupyter cell?"
        )

    data_url = widget._snapshot_data
    _, _, b64 = data_url.partition(",")
    out.write_bytes(base64.b64decode(b64))
    return out.resolve()


def _snapshot_scene_and_dimensions(
    target: Any,
    *,
    vwidth: Optional[int],
    vheight: Optional[int],
) -> tuple[Scene, int, int]:
    scene: Optional[Scene] = None

    if isinstance(target, Scene):
        scene = target.clone()
    elif hasattr(target, "get_scene"):
        scene = target.get_scene()
    elif hasattr(target, "scene") and isinstance(target.scene, Scene):
        scene = target.scene.clone()

    if scene is None:
        raise RuntimeError(
            "Could not derive a Babylonian scene from `widget=` for offline snapshot capture."
        )

    width = _normalize_snapshot_dimension(
        vwidth if vwidth is not None else getattr(target, "width", None),
        default=900,
    )
    height = _normalize_snapshot_dimension(
        vheight if vheight is not None else getattr(target, "height", None),
        default=700,
    )
    return scene, width, height


def _normalize_snapshot_dimension(value: Any, *, default: int) -> int:
    try:
        dim = int(value)
    except (TypeError, ValueError):
        dim = default
    return dim if dim > 0 else default


def _snapshot_from_offline_html(
    scene: Scene,
    out: Path,
    *,
    width: int,
    height: int,
    timeout: float,
    delay: float,
) -> Path:
    node = shutil.which("node")
    if node is None:
        raise RuntimeError(
            "Node.js is required for offline `snapshot3d()` capture but was not found on PATH."
        )
    if not _SNAPSHOT_CAPTURE_JS.exists():
        raise RuntimeError(f"Snapshot helper script not found: {_SNAPSHOT_CAPTURE_JS}")

    delay_ms = max(int(delay * 1000), 0)
    timeout_ms = max(int(timeout * 1000), 1000)

    with tempfile.TemporaryDirectory(prefix="babylonian-snapshot-") as tmpdir:
        tmpdir_path = Path(tmpdir)
        html_path = tmpdir_path / "snapshot_scene.html"
        BabylonHTMLWidget(
            scene=scene,
            width=width,
            height=height,
        ).save_html(html_path)

        result = subprocess.run(
            [
                node,
                str(_SNAPSHOT_CAPTURE_JS),
                str(html_path),
                str(out),
                str(width),
                str(height),
                str(delay_ms),
                str(timeout_ms),
            ],
            capture_output=True,
            text=True,
            timeout=max(timeout + delay + 10, 15),
        )

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(
            "Offline `snapshot3d()` capture failed. "
            "Make sure Playwright is installed in this checkout (`npm install`)."
            + (f"\n{detail}" if detail else "")
        )

    if not out.exists() or out.stat().st_size == 0:
        raise RuntimeError("Offline `snapshot3d()` capture did not produce an image file.")

    return out.resolve()

def shade3d(
    x: Any,
    *,
    color: Optional[str] = None,
    alpha: Optional[float] = None,
    axes: bool = True,
    nticks: int = 5,
    add: bool = False,
    width: int = 900,
    height: int = 700,
    renderer: str = "iframe",
) -> BabylonWidget:
    return plot3d(
        x,
        color=color,
        alpha=alpha,
        axes=axes,
        nticks=nticks,
        add=add,
        width=width,
        height=height,
        renderer=renderer,
    )


def wireframe3d(
    x: Any,
    *,
    color: Optional[str] = "#111111",
    alpha: Optional[float] = None,
    axes: bool = True,
    nticks: int = 5,
    add: bool = False,
    width: int = 900,
    height: int = 700,
    renderer: str = "iframe",
) -> BabylonWidget:
    scene = _scene_from_object(
        x,
        color=color,
        alpha=alpha,
        axes=axes,
        nticks=nticks,
        add=add,
        wireframe=True,
    )
    widget = render_scene3d(scene, width=width, height=height, renderer=renderer)
    _display_in_notebook(widget)
    return widget
