"""Field kit wrappers: animated surfaces, playback, views, presets, the shared-runtime page."""

import base64
import json
import math
import struct
from pathlib import Path

import pytest

import babylonian as bb
from babylonian.core import (
    Scene,
    _BABYLON_WIDGET_JS,
    _scene_uses_fieldkit,
    _shared_runtime_document,
    _standalone_document,
)

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "python" / "src" / "babylonian" / "lib"
INST = ROOT / "inst" / "htmlwidgets"

ROWS, COLS, PHASES = 3, 4, 2
BANDS = [{"to": -2, "color": "#2f6bd8"}, {"to": 2, "color": "#4b5b78"}, {"to": None, "color": "#d8312a"}]


def grid_phase(scale):
    return [[scale * math.cos(2 * math.pi * c / COLS), scale * math.sin(2 * math.pi * c / COLS), float(r)]
            for r in range(ROWS) for c in range(COLS)]


def decode_f32(blob):
    raw = base64.b64decode(blob["b64"])
    return list(struct.unpack(f"<{len(raw) // 4}f", raw))


def decode_u32(blob):
    raw = base64.b64decode(blob["b64"])
    return list(struct.unpack(f"<{len(raw) // 4}I", raw))


def test_encode_round_trips_and_marks_missing_values_nan():
    values = decode_f32(bb.encode_f32([[1.5, None], [3, 4]]))
    assert values[0] == 1.5 and math.isnan(values[1]) and values[2:] == [3.0, 4.0]
    assert decode_u32(bb.encode_u32([[0, 1, 2], [2, 3, 0]])) == [0, 1, 2, 2, 3, 0]
    with pytest.raises(ValueError):
        bb.encode_u32([-1])


def test_animated_surface_takes_one_array_per_phase():
    surface = bb.animated_surface3d(
        [grid_phase(1.0), grid_phase(1.2)],
        name="wall",
        grid={"rows": ROWS, "cols": COLS, "subdivide": 4, "cap": True},
        field=[[0.0] * (ROWS * COLS), [1.0] * (ROWS * COLS)],
        material=bb.field_material3d(bb.band_ramp3d(BANDS, soft=0.8), limits=(-8, 8), contours="band_edges"),
    )
    assert surface["type"] == "animated_surface3d"
    assert len(surface["positions"]) == PHASES
    assert len(decode_f32(surface["positions"][1])) == ROWS * COLS * 3
    assert decode_f32(surface["field"]["values"][1])[0] == 1.0
    assert surface["material"]["ramp"]["bands"][-1]["to"] is None
    assert surface["material"]["ramp"]["soft"] == 0.8
    assert surface["material"]["contours"] == "band_edges"


def test_single_phase_and_plain_lists():
    surface = bb.animated_surface3d(grid_phase(1.0), name="still", indices=[[0, 1, 2]], encode=False)
    assert surface["positions"] == [[v for p in grid_phase(1.0) for v in p]]
    assert surface["indices"] == [0, 1, 2]
    assert surface["material"]["type"] == "surface"


def test_solid_wall_needs_a_grid_and_field_material_needs_values():
    with pytest.raises(ValueError):
        bb.animated_surface3d(grid_phase(1.0), name="x", inner=grid_phase(0.8))
    with pytest.raises(ValueError):
        bb.animated_surface3d(grid_phase(1.0), name="x", material=bb.field_material3d(["#000", "#fff"]))
    with pytest.raises(ValueError):
        bb.animated_surface3d(name="x")


def test_ghost_surface_and_lines():
    ghost = bb.animated_surface3d(
        geometry="rv", name="rv", indices=[0, 1, 2],
        material=bb.surface_material3d("#5b4bd6", alpha=0.3, normals=False, depth_write=False),
        render_order=5, depth_bias=2.5, groups=["rv"], visible=False,
        lines=[bb.surface_lines3d("triangles", color="#4fc3f7", alpha=0.3)],
    )
    assert ghost["positions"] == "rv"
    assert ghost["material"] == {
        "type": "surface", "color": "#5b4bd6", "alpha": 0.3, "shading": "standard", "normals": False,
        "roughness": 0.8, "metalness": 0.0, "double_sided": True, "depth_write": False,
    }
    assert ghost["render_order"] == 5 and ghost["depth_bias"] == 2.5 and ghost["visible"] is False
    assert ghost["lines"][0]["edges"] == "triangles"
    with pytest.raises(ValueError):
        bb.surface_lines3d("diagonals")
    with pytest.raises(ValueError):
        bb.surface_lines3d([0, 1, 2])


def test_grid_embed_matches_bilinear_cells():
    embed = bb.grid_embed3d([[1.25, 3.5, 0.4], [2.0, 0.0, 1.0]], rows=ROWS, cols=COLS, layers=["endo", "epi"], encode=False)
    assert embed["layers"] == ["endo", "epi"]
    # first point: row 1, u .25, col 3 wraps to col 0, v .5
    assert embed["index"][:4] == [1 * COLS + 3, 2 * COLS + 3, 2 * COLS + 0, 1 * COLS + 0]
    assert embed["weight"][:4] == pytest.approx([0.375, 0.125, 0.125, 0.375])
    # the last row folds into the cell below it with u = 1
    assert embed["index"][4:8] == [1 * COLS, 2 * COLS, 2 * COLS + 1, 1 * COLS + 1]
    assert embed["weight"][4:8] == pytest.approx([0, 1, 0, 0])
    assert embed["t"] == pytest.approx([0.4, 1.0])


def test_wide_lines():
    lines = bb.wide_lines3d([[0, 0, 0], [1, 0, 0], [1, 1, 0]], name="axis", strip=True, width_px=3)
    assert lines["points"] == [0, 0, 0, 1, 0, 0, 1, 1, 0] and lines["strip"] is True
    assert bb.wide_lines3d([[0, 0, 0], [1, 0, 0]], name="s", segments=[[0, 1]])["segments"] == [0, 1]


def scene_with_everything():
    scene = Scene(objects=[bb.animated_surface3d([grid_phase(1.0), grid_phase(1.2)], name="wall",
                                                 grid={"rows": ROWS, "cols": COLS}, views=["structure"])])
    return (
        scene.with_playback(PHASES, fps=12, marks=[(0, "ED"), {"at": 1, "label": "ES"}], autoplay=True)
        .with_views(bb.view3d("structure", label="Structure", clock=0,
                              legend=bb.band_legend3d(BANDS, title="z")),
                    bb.view3d("function"), layout=["structure", "function"])
        .with_camera_presets({"septal": bb.camera_preset3d([2, 0, 0], [0, 0, 1], label="Septal"),
                              "apex": bb.camera_preset3d([0, 0, -1], [0, 1, 0])}, preset="septal", fov_deg=34)
        .with_render(background="#12121e", post_message=True)
    )


def test_scene_helpers_write_the_spec():
    spec = scene_with_everything().to_spec()["scene"]
    assert spec["playback"]["marks"] == [{"at": 0.0, "label": "ED"}, {"at": 1.0, "label": "ES"}]
    assert spec["views"][0]["clock"] == {"phase": 0.0}
    assert "clock" not in spec["views"][1]
    assert spec["layout"] == {"views": ["structure", "function"]}
    assert spec["camera"]["presets"]["septal"]["direction"] == [1.0, 0.0, 0.0]
    assert spec["camera"]["preset"] == "septal"
    assert spec["render"]["tone_mapping"] == "aces"
    assert spec["api"] == {"post_message": True}
    json.dumps(spec)  # JSON-serializable throughout
    with pytest.raises(ValueError):
        Scene().with_views(bb.view3d("a"), bb.view3d("a"))
    with pytest.raises(ValueError):
        Scene().with_camera_presets({"a": bb.camera_preset3d([1, 0, 0], [0, 1, 0])}, preset="b")


def test_geometries_are_shared_by_name():
    scene = Scene().with_geometries(epi=[grid_phase(1.0), grid_phase(1.1)])
    assert len(scene.scene["geometries"]["epi"]["phases"]) == 2


def test_kit_scenes_save_with_the_shared_runtime(tmp_path):
    scene = scene_with_everything()
    assert _scene_uses_fieldkit(scene)
    assert not _scene_uses_fieldkit(Scene(objects=[bb.points3d([[0, 0, 0]])]))
    html = _standalone_document(scene, 900, 500, "w1")
    assert "BabylonianFieldKit" in html and "HTMLWidgets.widgets.babylon" in html
    path = scene.save_html(tmp_path / "kit.html")
    assert path.read_text(encoding="utf-8").startswith("<!doctype html>")


def test_payload_cannot_close_the_script_tag():
    scene = Scene(objects=[bb.wide_lines3d([[0, 0, 0], [1, 0, 0]], name="</script><b>")])
    html = _shared_runtime_document(scene, 400, 300, "w2")
    assert "</script><b>" not in html


def test_widget_source_carries_the_field_kit():
    assert _BABYLON_WIDGET_JS.startswith((LIB / "babylonian_fieldkit.js").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "python_copy, r_copy",
    [
        ("babylonian_fieldkit.js", "lib/babylonian-fieldkit/fieldkit.js"),
        ("babylon_widget.js", "babylon.js"),
        ("babylon.js", "lib/babylon.js"),
        ("babylonjs.loaders.min.js", "lib/babylonjs.loaders.min.js"),
    ],
)
def test_python_lib_copies_match_the_r_runtime(python_copy, r_copy):
    """Run scripts/sync_libs.sh after editing the runtime under inst/htmlwidgets."""
    assert (LIB / python_copy).read_bytes() == (INST / r_copy).read_bytes()
