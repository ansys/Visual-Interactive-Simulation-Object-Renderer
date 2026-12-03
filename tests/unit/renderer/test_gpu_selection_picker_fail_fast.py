"""
Tests for GpuSelectionPicker when no selection pass can be made: on a window
never drawn, or when a capture fails, the pick is None with a warning, is
never handed to the reference picker, and is not retried.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

# Registers the OpenGL2 factory overrides, so vtkRenderWindow() is concrete.
import vtkmodules.vtkRenderingOpenGL2  # noqa: F401
from vtkmodules.vtkCommonCore import vtkPoints
from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData
from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper, vtkRenderer, vtkRenderWindow

from ansys.visor.viewer.renderer import gpu_selection_picker
from ansys.visor.viewer.renderer.gpu_selection_picker import ActorPass, GpuSelectionPicker
from ansys.visor.viewer.vtk.picking.pick_request import PickRequest
from ansys.visor.viewer.vtk.picking.reference_picker import ReferencePicker


class _QuadScene:
    """A 20×20 off-screen window looking down -z at one quad, node 7, that fills the view."""

    def __init__(self):
        self.window = vtkRenderWindow()
        self.window.SetOffScreenRendering(1)
        self.window.SetMultiSamples(0)
        self.window.SetSize(20, 20)
        self.renderer = vtkRenderer()
        self.window.AddRenderer(self.renderer)
        camera = self.renderer.GetActiveCamera()
        camera.SetPosition(0.0, 0.0, 10.0)
        camera.SetFocalPoint(0.0, 0.0, 0.0)
        camera.SetViewUp(0.0, 1.0, 0.0)
        camera.SetParallelProjection(True)
        camera.SetParallelScale(1.0)
        camera.SetClippingRange(1.0, 19.0)
        points = vtkPoints()
        for point in ((-2.0, -2.0, 0.0), (2.0, -2.0, 0.0), (2.0, 2.0, 0.0), (-2.0, 2.0, 0.0)):
            points.InsertNextPoint(*point)
        polys = vtkCellArray()
        polys.InsertNextCell(4, (0, 1, 2, 3))
        polydata = vtkPolyData()
        polydata.SetPoints(points)
        polydata.SetPolys(polys)
        mapper = vtkPolyDataMapper()
        mapper.SetInputData(polydata)
        actor = vtkActor()
        actor.SetMapper(mapper)
        self.renderer.AddActor(actor)
        self.parts = {actor: 7}

    def pick_part(self):
        picker = GpuSelectionPicker(self.renderer, lambda: self.parts)
        return picker.pick_part(PickRequest(x=10, y=10, radius_css=6.0, pixel_scale=1.0))


@pytest.fixture
def logger(monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr(gpu_selection_picker, "logger", logger)
    return logger


@pytest.fixture
def no_reference(monkeypatch):
    def raise_(self, request):
        raise AssertionError("reference pick_part called")

    monkeypatch.setattr(ReferencePicker, "pick_part", raise_)


@pytest.fixture
def captures(monkeypatch):
    """Make every actor pass capture fail; the list records one entry per capture."""
    calls = []

    def fail(cls, renderer, parts, area):
        calls.append(area)
        return None

    monkeypatch.setattr(ActorPass, "capture", classmethod(fail))
    return calls


def _never_drawn(request):
    return _QuadScene()


def _failed_capture(request):
    request.getfixturevalue("captures")
    scene = _QuadScene()
    scene.window.Render()
    return scene


_CASES = pytest.mark.parametrize(
    ("make_scene", "reason"),
    [
        (_never_drawn, "the window has never been drawn"),
        (_failed_capture, "actor pass capture failed"),
    ],
    ids=["never_drawn", "failed_capture"],
)


def test_part_pick_on_the_drawn_quad_is_its_node(no_reference):
    """With nothing failing, the centre pixel of the drawn quad picks node 7 without the reference picker."""
    scene = _QuadScene()
    scene.window.Render()

    assert scene.pick_part() == 7


@_CASES
def test_part_pick_is_no_pick_without_the_reference(request, logger, no_reference, make_scene, reason):
    """The part pick is None, and the reference picker is never called."""
    scene = make_scene(request)

    assert scene.pick_part() is None


@_CASES
def test_part_pick_warns(request, logger, no_reference, make_scene, reason):
    """One warning names the part pick, its pixel and why no pick was made."""
    scene = make_scene(request)

    scene.pick_part()

    logger.warning.assert_called_once_with("gpu %s pick (%d, %d): %s; no pick", "part", 10, 10, reason)


def test_part_pick_never_draws_a_never_drawn_window(logger, no_reference):
    """The pick leaves a never-drawn window never drawn."""
    scene = _QuadScene()

    scene.pick_part()

    assert scene.window.GetNeverRendered() == 1


def test_part_pick_captures_once_after_a_failed_capture(logger, no_reference, captures):
    """A failed actor pass capture is not retried: one capture, over the disc's 13×13 square around (10, 10)."""
    scene = _QuadScene()
    scene.window.Render()

    scene.pick_part()

    assert captures == [(4, 4, 16, 16)]
