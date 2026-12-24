"""
Unit tests for ViewParameterReader.

The camera and representations are real VTK objects, never rendered.
"""

from __future__ import annotations

import pytest
from vtkmodules.vtkInteractionWidgets import (
    vtkCameraOrientationRepresentation,
    vtkImplicitPlaneRepresentation,
    vtkSphereRepresentation,
)
from vtkmodules.vtkRenderingCore import vtkCamera

from ansys.visor.viewer.renderer.view_parameter_reader import CAMERA_RELATIVE_TOLERANCE, ViewParameterReader


@pytest.fixture
def camera() -> vtkCamera:
    return vtkCamera()


@pytest.fixture
def plane() -> vtkImplicitPlaneRepresentation:
    return vtkImplicitPlaneRepresentation()


@pytest.fixture
def orientation() -> vtkCameraOrientationRepresentation:
    return vtkCameraOrientationRepresentation()


@pytest.fixture
def reader(camera, plane, orientation) -> ViewParameterReader:
    return ViewParameterReader(lambda: camera, (plane, orientation))


def test_two_reads_of_an_unchanged_view_do_not_differ(reader):
    assert reader.read().differs_from(reader.read()) is False


def test_camera_move_within_tolerance_does_not_differ(reader, camera):
    before = reader.read()
    x, y, z = camera.GetViewUp()
    camera.SetViewUp(x + CAMERA_RELATIVE_TOLERANCE / 2, y, z)
    assert reader.read().differs_from(before) is False


def test_camera_move_within_tolerance_of_a_large_scene_does_not_differ(reader, camera):
    """1e-3 at distance 1e7 is 1e-10 of the distance."""
    camera.SetPosition(0.0, 0.0, 1e7)
    before = reader.read()
    camera.SetPosition(1e-3, 0.0, 1e7)
    assert reader.read().differs_from(before) is False


def test_camera_pan_of_a_tiny_scene_differs(reader, camera):
    """1e-10 at distance 1e-6 is 1e-4 of the distance."""
    camera.SetPosition(0.0, 0.0, 1e-6)
    before = reader.read()
    camera.SetPosition(1e-10, 0.0, 1e-6)
    camera.SetFocalPoint(1e-10, 0.0, 0.0)
    assert reader.read().differs_from(before) is True


def test_camera_move_beyond_tolerance_differs(reader, camera):
    before = reader.read()
    camera.Dolly(1.1)
    assert reader.read().differs_from(before) is True


def test_projection_switch_differs(reader, camera):
    before = reader.read()
    camera.SetParallelProjection(True)
    assert reader.read().differs_from(before) is True


def test_plane_origin_change_differs(reader, plane):
    before = reader.read()
    x, y, z = plane.GetOrigin()
    plane.SetOrigin(x + 0.25, y, z)
    assert reader.read().differs_from(before) is True


def test_plane_highlight_change_differs(reader, plane):
    before = reader.read()
    plane.SetRepresentationState(vtkImplicitPlaneRepresentation.Pushing)
    assert reader.read().differs_from(before) is True


def test_plane_bounds_change_differs(reader, plane):
    before = reader.read()
    plane.SetWidgetBounds([-2.0, 2.0, -2.0, 2.0, -2.0, 2.0])
    assert reader.read().differs_from(before) is True


def test_orientation_highlight_change_differs(reader, orientation):
    before = reader.read()
    orientation.SetContainerVisibility(not orientation.GetContainerVisibility())
    assert reader.read().differs_from(before) is True


def test_camera_source_is_called_on_every_read():
    cameras = [vtkCamera(), vtkCamera()]
    cameras[1].Dolly(1.1)
    calls = iter(cameras)
    reader = ViewParameterReader(lambda: next(calls), ())
    assert reader.read().differs_from(reader.read()) is True


def test_unsupported_representation_raises(camera):
    with pytest.raises(TypeError):
        ViewParameterReader(lambda: camera, (vtkSphereRepresentation(),))
