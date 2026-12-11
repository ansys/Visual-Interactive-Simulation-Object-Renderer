"""
Tests for PickRequest: the miss radius, the pixel centre and the miss disc.
"""

from __future__ import annotations

import pytest

from ansys.visor.viewer.vtk.picking.pick_request import PickRequest


@pytest.mark.parametrize(
    ("radius_css", "pixel_scale", "expected"),
    [(6.0, 1.0, 6.0), (6.0, 2.0, 12.0), (6.0, 1.5, 9.0)],
    ids=["scale_1", "scale_2", "scale_1_5"],
)
def test_radius_px_is_css_radius_times_pixel_scale(radius_css, pixel_scale, expected):
    assert PickRequest(x=0, y=0, radius_css=radius_css, pixel_scale=pixel_scale).radius_px == expected


def test_centre_is_the_pixel_centre():
    assert PickRequest(x=10, y=20, radius_css=6.0, pixel_scale=1.0).centre == (10.5, 20.5)


def test_disc_rings_group_by_distance_in_dy_dx_order():
    request = PickRequest(x=10, y=10, radius_css=1.5, pixel_scale=1.0)

    assert request.disc_rings(100, 100) == [
        [(10, 9), (9, 10), (11, 10), (10, 11)],
        [(9, 9), (11, 9), (9, 11), (11, 11)],
    ]


def test_disc_rings_exclude_pixels_outside_the_window():
    request = PickRequest(x=0, y=0, radius_css=1.5, pixel_scale=1.0)

    assert request.disc_rings(100, 100) == [[(1, 0), (0, 1)], [(1, 1)]]


def test_disc_rings_include_the_rim():
    """A centre exactly radius_px away is in the disc."""
    request = PickRequest(x=10, y=10, radius_css=2.0, pixel_scale=1.0)

    assert request.disc_rings(100, 100)[-1] == [(10, 8), (8, 10), (12, 10), (10, 12)]


def test_disc_rings_count_at_radius_6():
    """Lattice points with 0 < dx² + dy² <= 36: 113 minus the centre."""
    request = PickRequest(x=50, y=50, radius_css=6.0, pixel_scale=1.0)

    assert sum(len(ring) for ring in request.disc_rings(100, 100)) == 112


def test_disc_rings_empty_below_one_pixel():
    request = PickRequest(x=10, y=10, radius_css=0.5, pixel_scale=1.0)

    assert request.disc_rings(100, 100) == []


def test_disc_square_holds_the_disc_and_the_margin():
    request = PickRequest(x=10, y=20, radius_css=6.0, pixel_scale=1.0)

    assert request.disc_square(1.5) == (3.0, 18.0, 13.0, 28.0)
