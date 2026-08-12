"""Minimal end-to-end DICOM image-stack overlay demo.

Reads the synthetic cine fixture bundled with the test suite, overlays a
sphere mesh whose intersection contours are drawn on the slice images,
and writes a standalone HTML scene.  With a real study, point
``image_stack3d`` at the study directory instead — the short-axis cine
series is auto-detected.

Run:  python examples/dicom_stack_demo.py [output.html]

Requires the ``dicom`` extra (``pip install pydicom pillow``) plus
``trimesh`` for the contour computation.
"""

from __future__ import annotations

import sys
from pathlib import Path

import trimesh

from babylonian import (
    as_babylon_mesh,
    compute_contours3d,
    image_stack3d,
    list_dicom_series,
    read_dicom_stack,
    scene3d,
)

STUDY_DIR = Path(__file__).parents[1] / "tests" / "fixtures" / "dicom_cine"


def main(out_path: str = "dicom_stack_demo.html") -> Path:
    # 1. See what the study contains
    for s in list_dicom_series(STUDY_DIR):
        print(
            f"[{s['series_number']}] {s['series_description']}: "
            f"{s['num_slices']} slices x {s['num_phases']} phases"
        )

    # 2. Read the cine stack (auto-detected from the study directory)
    series_dir = STUDY_DIR / "cine"
    stack = read_dicom_stack(series_dir)

    # 3. A stand-in "LV mesh": a sphere centered on the middle slice.
    #    With a real study this is the solved mesh for each phase, in the
    #    same patient coordinates as the DICOM series.
    sphere = trimesh.creation.icosphere(subdivisions=3, radius=6.0)
    sphere.apply_translation([16.0, 16.0, 8.0])
    meshes = [sphere] * stack["num_phases"]

    # 4. Mesh-plane intersection contours, drawn over the slice images
    contours = compute_contours3d(meshes, stack["slices"], name="endo")

    # 5. Compose the scene: image planes + the mesh they came from
    # clip_meshes drives a live clip plane in the interactive widget; the
    # standalone HTML export is a static viewer, so leave it off here.
    prim = image_stack3d(
        series_dir,
        name="cine",
        opacity=0.9,
        clip_meshes=False,
        contours=contours,
        contour_colors={"endo": "#e11d48"},
    )
    mesh_prim = as_babylon_mesh(sphere, color="#38bdf8", alpha=0.35)
    scene = scene3d(objects=[prim, mesh_prim], scene={"axes": True})

    out = scene.save_html(out_path)
    print(f"Wrote {out}")
    return out


if __name__ == "__main__":
    main(*sys.argv[1:2])
