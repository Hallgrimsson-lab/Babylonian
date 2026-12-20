"""Rebuild the 4Deep cardiac report's three 3D columns with Babylonian's field kit.

    python fourdeep_report_views.py combined_01.html -o fourdeep_views.html [--host host.html]

Reads the report's embedded ``__REPORT_DATA__`` and writes one self-contained page with three
synced views of the same heart (one shared camera and clock):

* Structure - ED wall thickness as z vs healthy volunteers, soft SD bands, held at ED.
* Function  - ES circumferential strain z (+ = weaker), playing through the cycle.
* Tissue    - the LGE scar body coloured by transmural extent inside a wireframe ghost wall,
              held at the phase the LGE was acquired at.

plus the translucent RV in every view and the report's standard camera presets, computed
from the landmarks the same way the report does (cardiacAxes). ``--host`` also writes a tiny
host page that drives the widget through ``postMessage`` (layout, RV toggle, presets, phase).

Everything rendering-specific lives in the shared JS runtime; this script only reshapes data.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

try:
    import babylonian as bb
    from babylonian.core import Scene, _shared_runtime_document
except ImportError:  # running from a checkout without installing
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    import babylonian as bb
    from babylonian.core import Scene, _shared_runtime_document

# --- the report's encodings (pillarEncodings / colorramps in the report bundle) ----------------

Z_BANDS = [
    {"to": -6, "color": "#1c3a8f", "label": "≤ −6"},
    {"to": -4, "color": "#2f6bd8", "label": "−6 to −4"},
    {"to": -3, "color": "#5b9cf0", "label": "−4 to −3"},
    {"to": -2, "color": "#9cc3f5", "label": "−3 to −2"},
    {"to": 2, "color": "#4b5b78", "label": "within ±2"},
    {"to": 3, "color": "#f5c26b", "label": "2–3"},
    {"to": 4, "color": "#f08a3e", "label": "3–4"},
    {"to": 6, "color": "#d8312a", "label": "4–6"},
    {"to": None, "color": "#7a0f2e", "label": "≥ 6 SD"},
]
Z_LIMITS = (-8.0, 8.0)
TRANSMURALITY_RAMP = ["#ffe082", "#ff8f00", "#e53935", "#7f0000"]
BACKGROUND = "#12121e"
LIGHT_RIG = {  # the pillar views' <ambientLight>, <hemisphereLight>, <directionalLight>
    "ambient": {"color": "#ffffff", "intensity": 0.5},
    "hemisphere": {"sky": "#ffffff", "ground": "#444466", "intensity": 0.9, "direction": [0, 1, 0]},
    "directional": [{"position": [-0.5, -1, 0.2], "color": "#ffffff", "intensity": 0.35}],
}
RV_COLOR = "#5b4bd6"
WALL_BLUE = "#4fc3f7"


def twice(alpha):
    """The report draws its quad wireframes as degenerate triangles (o, e, e), so every edge is
    drawn twice; two passes at alpha a composite like one at 1 - (1 - a)^2."""
    return 1 - (1 - alpha) ** 2


# --- reading the report --------------------------------------------------------------------------


def read_report(path: Path) -> dict[str, Any]:
    """The JSON the report embeds as ``__REPORT_DATA__`` (a script tag or a JS assignment)."""
    text = path.read_text(encoding="utf-8")
    m = re.search(r'<script[^>]*id="__REPORT_DATA__"[^>]*>(.*?)</script>', text, re.S)
    if m:
        return json.loads(m.group(1))
    # the data is assigned in its own <script>window.__REPORT_DATA__={...}; the bundle mentions the
    # name too, so take the assignment that is followed by a JSON object
    for m in re.finditer(r"window\.__REPORT_DATA__\s*=\s*(?=\{)", text):
        return json.JSONDecoder().raw_decode(text, m.end())[0]
    raise SystemExit(f"{path}: no __REPORT_DATA__ found")


# --- small vector helpers -------------------------------------------------------------------------


def sub(a, b):
    return [a[0] - b[0], a[1] - b[1], a[2] - b[2]]


def add(a, b):
    return [a[0] + b[0], a[1] + b[1], a[2] + b[2]]


def scale(a, s):
    return [a[0] * s, a[1] * s, a[2] * s]


def dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def cross(a, b):
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def norm(a):
    n = math.sqrt(dot(a, a)) or 1.0
    return [a[0] / n, a[1] / n, a[2] / n]


def perp(v, u):
    return sub(v, scale(u, dot(v, u)))


def centroid(flat):
    n = len(flat) // 3
    return [sum(flat[i::3]) / n for i in range(3)]


# --- the report's derived quantities ----------------------------------------------------------------


def cardiac_axes(landmarks, epi_flat, n_long, n_circ, phase):
    """cardiacAxes.js: long axis L (base → apex), septal S, anterior A, from the landmarks."""
    center = centroid(epi_flat)
    ring = lambda row: centroid(epi_flat[row * n_circ * 3:(row + 1) * n_circ * 3])  # noqa: E731
    L = norm(sub(ring(n_long - 1), ring(0)))
    lm = landmarks or {}
    if lm.get("Apex") and lm.get("Base"):
        L = norm(sub(lm["Apex"][phase], lm["Base"][phase]))
    if lm.get("RVI_AHA") and lm.get("RVI_OTHER"):
        aha, other = lm["RVI_AHA"][phase], lm["RVI_OTHER"][phase]
        mid = scale(add(aha, other), 0.5)
        S = norm(perp(sub(mid, center), L))
        A = norm(cross(L, S))
        if dot(sub(aha, center), A) < 0:
            A = scale(A, -1)
        S = norm(cross(A, L))
        if dot(S, perp(sub(mid, center), L)) < 0:
            S = scale(S, -1)
    else:
        S = norm(perp([-1, 0, 0], L))
        A = norm(perp(sub([0, -1, 0], scale(S, dot([0, -1, 0], S))), L))
    return center, L, S, A


def standard_presets(L, S, A):
    """STANDARD_VIEWS: camera direction from the centre and screen-up, on the cardiac axes."""
    down = scale(L, -1)  # base up
    return {
        "apex": bb.camera_preset3d(L, A, label="Apex", hint="Short axis from the apex: anterior up, septum left"),
        "base": bb.camera_preset3d(scale(L, -1), A, label="Base", hint="Short axis from the base"),
        "anterior": bb.camera_preset3d(A, down, label="Anterior", hint="Anterior wall facing you, base up"),
        "inferior": bb.camera_preset3d(scale(A, -1), down, label="Inferior", hint="Inferior wall facing you, base up"),
        "septal": bb.camera_preset3d(S, down, label="Septal", hint="Septum facing you (RV side), base up"),
        "lateral": bb.camera_preset3d(scale(S, -1), down, label="Lateral", hint="Lateral wall facing you, base up"),
        "anteroseptal": bb.camera_preset3d(norm(add(A, S)), down, label="3-ch", hint="Anteroseptal: the 3-chamber / LVOT orientation"),
    }


def element_z(data, feature, flip=False):
    """Per-element z vs the healthy volunteers (HS in the report); None where undefined."""
    ref = data["healthy_reference"]["elements"][feature]
    values = data["element_features"][feature]
    out = []
    for v, m, s in zip(values, ref["mean"], ref["sd"]):
        if v is None or not s:
            out.append(None)
        else:
            z = (v - m) / s
            out.append(-z if flip else z)
    return out


def elements_to_vertices(per_element, n_long, n_circ):
    """Average the elements around each grid vertex ($x in the report); 0 where none."""
    total = [0.0] * (n_long * n_circ)
    count = [0] * (n_long * n_circ)
    k = 0
    for row in range(n_long - 1):
        for col in range(n_circ):
            nxt = (col + 1) % n_circ
            v = per_element[k]
            k += 1
            if v is None or (isinstance(v, float) and math.isnan(v)):
                continue
            for idx in (row * n_circ + col, row * n_circ + nxt, (row + 1) * n_circ + col, (row + 1) * n_circ + nxt):
                total[idx] += v
                count[idx] += 1
    return [t / c if c else 0.0 for t, c in zip(total, count)]


def scar_body_values(scar, n_long, n_circ):
    """Transmurality of the sub-element each iso vertex falls in (vC in the report)."""
    su, sv = scar["grid"]["sub_u"], scar["grid"]["sub_v"]
    trans = scar["transmurality"]
    out = []
    for r, c, _t in scar["iso"]["verts_param"]:
        row = math.floor(r)
        u = r - row
        if row >= n_long - 1:
            row, u = n_long - 2, 1.0
        col = math.floor(c) % n_circ
        v = c - math.floor(c)
        i = min(su - 1, math.floor(u * su))
        j = min(sv - 1, math.floor(v * sv))
        value = trans[(row * n_circ + col) * su * sv + i * sv + j]
        out.append(0.0 if value is None else float(value))
    return out


def bounding_radius(*flats):
    lo = [min(f[i::3]) for f in flats for i in range(3)]
    hi = [max(f[i::3]) for f in flats for i in range(3)]
    mins = [min(lo[i::3]) for i in range(3)]
    maxs = [max(hi[i::3]) for i in range(3)]
    return 0.5 * math.sqrt(sum((maxs[i] - mins[i]) ** 2 for i in range(3)))


# --- the scene ------------------------------------------------------------------------------------


def build_scene(data: dict[str, Any], *, autoplay: bool = True, preset: str = "septal") -> Scene:
    mesh = data["mesh"]
    pipeline = data.get("pipeline") or {}
    timing = pipeline.get("timing") or {}
    n_long, n_circ, n_phases = mesh["n_long"], mesh["n_circ"], mesh["n_phases"]
    ed, es = timing.get("ed_mesh", 0), timing.get("es_mesh", 0)
    scar = data.get("scar") or {}
    scar_phase = (scar.get("phase_sampled") or {}).get("mesh_phase", ed)
    rv = pipeline.get("rv")

    grid = {"rows": n_long, "cols": n_circ, "subdivide": 4, "cap": True}
    wall_lines = [
        bb.surface_lines3d("grid", color="#8898b0", alpha=0.4, width_px=1, render_order=2),
        bb.surface_lines3d("inner_grid", color="#dfe6f0", alpha=0.2, width_px=1, depth_test=False, render_order=5),
    ]
    field_material = bb.field_material3d(
        bb.band_ramp3d(Z_BANDS, soft=0.8), limits=Z_LIMITS, contours="band_edges", polygon_offset=(1, 1)
    )

    objects = []
    structure_z = elements_to_vertices(element_z(data, "wt_ed"), n_long, n_circ)
    objects.append(bb.animated_surface3d(
        geometry="epi", inner="endo", name="lv_structure", grid=grid, field=structure_z,
        material=field_material, lines=wall_lines, views=["structure"], groups=["lv"],
    ))
    # circumferential strain is a shortening (negative = good), so its z is already "+ = weaker"
    function_z = elements_to_vertices(element_z(data, "circum_es"), n_long, n_circ)
    objects.append(bb.animated_surface3d(
        geometry="epi", inner="endo", name="lv_function", grid=grid, field=function_z,
        material=field_material, lines=wall_lines, views=["function"], groups=["lv"],
    ))

    # tissue: ghost epi wall + quad wireframes, scar body embedded between endo and epi
    faces = mesh["faces"]
    quads = {"rows": n_long, "cols": n_circ}
    tissue = dict(views=["tissue"], groups=["tissue"])
    objects.append(bb.animated_surface3d(
        geometry="epi", name="tissue_ghost", indices=faces,
        material=bb.surface_material3d(WALL_BLUE, alpha=0.1, shading="basic", depth_write=False),
        render_order=3, **tissue))
    objects.append(bb.animated_surface3d(
        geometry="epi", name="tissue_epi_wire", indices=faces,
        material=bb.surface_material3d(WALL_BLUE, alpha=0.0, shading="basic", depth_write=False),
        lines=[bb.surface_lines3d("quads", color=WALL_BLUE, alpha=twice(0.3), width_px=1, render_order=4)],
        render_order=4, quad_grid=quads, **tissue))
    objects.append(bb.animated_surface3d(
        geometry="endo", name="tissue_endo_wire", indices=faces,
        material=bb.surface_material3d(WALL_BLUE, alpha=0.0, shading="basic", depth_write=False),
        lines=[bb.surface_lines3d("quads", color=WALL_BLUE, alpha=twice(0.18), width_px=1, render_order=4)],
        render_order=4, quad_grid=quads, **tissue))
    iso = scar.get("iso") or {}
    if iso.get("n_faces"):
        objects.append(bb.animated_surface3d(
            bb.grid_embed3d(iso["verts_param"], rows=n_long, cols=n_circ, layers=["endo", "epi"]),
            name="scar_body", indices=iso["faces"],
            field=scar_body_values(scar, n_long, n_circ),
            material=bb.field_material3d(TRANSMURALITY_RAMP, limits=(0, 100), lighting="none"),
            render_order=2, **tissue,
        ))

    if rv:
        objects.append(bb.animated_surface3d(
            geometry="rv", name="rv", indices=rv["faces"], groups=["rv"],
            material=bb.surface_material3d(RV_COLOR, alpha=0.3, normals=False, depth_write=False),
            render_order=5, depth_bias=2.5,
        ))

    # camera: presets on the heart's own axes, distance from the scene's size (report: 2.1 x radius)
    ed_native = timing.get("ed_native", 0)
    center, L, S, A = cardiac_axes(pipeline.get("landmarks"), mesh["epi_phases"][ed], n_long, n_circ, ed_native)
    radius = bounding_radius(mesh["epi_phases"][0], *([rv["endo_phases"][0]] if rv else []))

    struct_title = "ED wall thickness vs healthy volunteers (z, per element)"
    func_title = "circumferential strain at ES vs healthy volunteers (z, signed: + = weaker)"
    pattern = ((scar.get("global") or {}).get("pattern")) or "scar"
    scene = Scene(objects=objects, scene={"axes": False, "view": {"bg": BACKGROUND}})
    geometries = {"epi": mesh["epi_phases"], "endo": mesh["endo_phases"]}
    if rv:
        geometries["rv"] = rv["endo_phases"]
    return (
        scene.with_geometries(**geometries)
        .with_playback(n_phases, fps=12, phase=es, autoplay=autoplay, marks=[(ed, "ED"), (es, "ES")])
        .with_views(
            bb.view3d("structure", label="Structure · ED", clock=ed,
                      legend=bb.band_legend3d(Z_BANDS, title=struct_title, caption="warm = thicker · cool = thinner")),
            bb.view3d("function", label="Function · cycle",
                      legend=bb.band_legend3d(Z_BANDS, title=func_title, caption="warm = weaker · cool = stronger")),
            bb.view3d("tissue", label=f"Tissue · LGE phase {scar_phase + 1}", clock=scar_phase,
                      legend={"type": "ramp", "title": f"Scar body · {pattern} · colour = transmural extent",
                              "ramp": TRANSMURALITY_RAMP, "lo": "Subendocardial", "hi": "Transmural"}),
            gap_px=4,
        )
        .with_camera_presets(standard_presets(L, S, A), preset=preset, target=center, distance=radius * 2.1,
                             fov_deg=34, near=0.1, far=5000, tween_ms=800)
        .with_render(tone_mapping="aces", light_rig=LIGHT_RIG, background=BACKGROUND, post_message=True)
    )


HOST_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Babylonian host page demo</title>
<style>body{margin:0;background:#0d0d17;color:#cdd3e0;font:13px system-ui,sans-serif}
.bar{display:flex;gap:6px;flex-wrap:wrap;padding:8px}button{background:#1d2133;color:inherit;border:1px solid #2d3350;
border-radius:4px;padding:3px 9px;cursor:pointer}iframe{border:0;width:100%;height:330px;display:block}#log{padding:0 8px;opacity:.7}</style>
</head><body>
<div class="bar">
  <button data-cmd='["setLayout",[["structure","function","tissue"]]]'>Compare all three</button>
  <button data-cmd='["setLayout",[["structure"]]]'>Structure</button>
  <button data-cmd='["setLayout",[["function"]]]'>Function</button>
  <button data-cmd='["setLayout",[["tissue"]]]'>Tissue</button>
  <button data-cmd='["toggleVisible",["rv"]]'>RV on / off</button>
  <button data-cmd='["toggle",[]]'>Play / pause</button>
  <button data-cmd='["jumpTo",["ED"]]'>ED</button>
  <button data-cmd='["jumpTo",["ES"]]'>ES</button>
  <button data-cmd='["setPreset",["septal"]]'>Septal</button>
  <button data-cmd='["setPreset",["apex"]]'>Apex</button>
  <button data-cmd='["setPreset",["anteroseptal"]]'>3-ch</button>
</div>
<iframe id="viewer" src="__WIDGET__"></iframe>
<div id="log"></div>
<script>
var frame = document.getElementById("viewer"), log = document.getElementById("log"), seq = 0;
document.querySelectorAll("[data-cmd]").forEach(function (b) {
  b.addEventListener("click", function () {
    var cmd = JSON.parse(b.getAttribute("data-cmd"));
    frame.contentWindow.postMessage({ babylonian: cmd[0], args: cmd[1], reply: ++seq }, "*");
  });
});
window.addEventListener("message", function (e) {
  var d = e.data || {};
  if (d.babylonianEvent === "phase") log.textContent = "phase " + (d.detail.frame + 1) + (d.detail.playing ? " ▶" : " ❚❚");
  else if (d.babylonianEvent) log.textContent = d.babylonianEvent + " " + JSON.stringify(d.detail);
});
</script></body></html>
"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("report", type=Path, help="the 4Deep report HTML (with __REPORT_DATA__)")
    parser.add_argument("-o", "--output", type=Path, default=Path("fourdeep_views.html"))
    parser.add_argument("--width", type=int, default=1256)
    parser.add_argument("--height", type=int, default=293, help="260 px views + the transport bar, as in the report")
    parser.add_argument("--preset", default="septal")
    parser.add_argument("--paused", action="store_true", help="start paused (at ES)")
    parser.add_argument("--fill", action="store_true", help="size the widget to the window (for iframes)")
    parser.add_argument("--host", type=Path, help="also write a host page that drives the widget")
    args = parser.parse_args(argv)

    scene = build_scene(read_report(args.report), autoplay=not args.paused, preset=args.preset)
    html = _shared_runtime_document(scene, args.width, args.height, "fourdeep", fill=args.fill or bool(args.host))
    args.output.write_text(html, encoding="utf-8")
    print(f"wrote {args.output} ({len(html) / 1e6:.1f} MB)")
    if args.host:
        rel = Path(args.output).resolve().relative_to(Path(args.host).resolve().parent) if Path(args.output).resolve().is_relative_to(Path(args.host).resolve().parent) else Path(args.output).resolve()
        args.host.write_text(HOST_PAGE.replace("__WIDGET__", str(rel)), encoding="utf-8")
        print(f"wrote {args.host}")


if __name__ == "__main__":
    main()
