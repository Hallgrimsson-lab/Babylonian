"""Element sizing: world units by default, legacy ratios behind size_mode."""

import pytest

from babylonian.core import lines3d, points3d, segments3d, spheres3d

ONE = [[10.0, 20.0, 30.0]]
THREE = [[0.0, 0.0, 0.0], [10.0, 0.0, 0.0], [0.0, 10.0, 0.0]]
TIGHT = [[0.0, 0.0, 0.0], [0.01, 0.0, 0.0]]


def test_world_is_the_default_mode():
    assert spheres3d(THREE)["size_mode"] == "world"
    assert points3d(THREE)["size_mode"] == "world"
    assert segments3d(THREE[:2])["size_mode"] == "world"
    assert lines3d(THREE)["size_mode"] == "world"


@pytest.mark.parametrize("points", [ONE, THREE, TIGHT], ids=["one", "three", "tight"])
def test_world_radius_ignores_point_count_and_spread(points):
    """The reported bug: a lone point used to render far smaller than three."""
    assert spheres3d(points, radius=0.5)["radius"] == 0.5


def test_relative_mode_keeps_the_rgl_compatibility_factor():
    assert spheres3d(THREE, radius=0.12, size_mode="relative")["radius"] == pytest.approx(0.01)


def test_relative_mode_does_not_rescale_point_billboards():
    assert points3d(THREE, size=0.02, size_mode="relative")["size"] == pytest.approx(0.02)


def test_omitted_sizes_defer_to_the_renderer():
    assert spheres3d(THREE)["radius"] is None
    assert points3d(THREE)["size"] is None
    assert lines3d(THREE)["width"] is None
    assert segments3d(THREE[:2])["width"] is None


def test_line_width_is_a_world_unit_tube_radius():
    assert lines3d(THREE, width=0.4)["width"] == 0.4
    assert segments3d(THREE[:2], width=0.4)["width"] == 0.4


def test_invalid_size_mode_is_rejected():
    with pytest.raises(ValueError, match="size_mode"):
        spheres3d(THREE, size_mode="bogus")


def test_negative_sizes_are_rejected():
    with pytest.raises(ValueError):
        spheres3d(THREE, radius=-1)
    with pytest.raises(ValueError):
        lines3d(THREE, width=-1)
