"""
Tests for GpuSelectionPicker: parity with the reference picker on drawn
surface scenes, the nearest depth within a ring, seeing through non-part
props, and restoring their flags.
"""

from __future__ import annotations

from pathlib import Path

import pytest

# Registers the OpenGL2 factory overrides, so vtkRenderWindow() is concrete.
import vtkmodules.vtkRenderingOpenGL2  # noqa: F401
from vtkmodules.vtkCommonCore import vtkPoints
from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPlane, vtkPolyData
from vtkmodules.vtkFiltersSources import vtkSphereSource
from vtkmodules.vtkIOXML import vtkXMLMultiBlockDataReader
from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper, vtkRenderer, vtkRenderWindow

from ansys.visor.viewer.renderer.gpu_selection_picker import GpuSelectionPicker
from ansys.visor.viewer.vtk.picking.pick_request import PickRequest
from ansys.visor.viewer.vtk.picking.reference_picker import ReferencePicker

_MANY_BLOCKS = Path(__file__).parents[2] / "files" / "many_blocks" / "many_blocks.vtm"

# The shared z of the many_blocks faces between flat blocks 59 (below) and 51 (above).
_Z_59_51 = 1.6002000570297241


class _Scene:
    """An off-screen window holding one renderer and the part actors (actor → node id) drawn in it."""

    def __init__(
        self,
        width,
        height,
        *,
        position,
        focal_point,
        view_up=(0.0, 1.0, 0.0),
        parallel=True,
        parallel_scale=1.0,
        view_angle=30.0,
        clipping_range=(1.0, 19.0),
    ):
        self.window = vtkRenderWindow()
        self.window.SetOffScreenRendering(1)
        self.window.SetMultiSamples(0)
        self.window.SetSize(width, height)
        self.renderer = vtkRenderer()
        self.window.AddRenderer(self.renderer)
        camera = self.renderer.GetActiveCamera()
        camera.SetPosition(*position)
        camera.SetFocalPoint(*focal_point)
        camera.SetViewUp(*view_up)
        camera.SetParallelProjection(parallel)
        camera.SetParallelScale(parallel_scale)
        camera.SetViewAngle(view_angle)
        camera.SetClippingRange(*clipping_range)
        self.parts: dict[vtkActor, int] = {}

    def add(self, node_id, polydata, *, clip=None) -> vtkActor:
        """Add a part to the renderer; clip is an (origin, normal) plane keeping n·(p − o) >= 0."""
        actor = self.add_prop(polydata, clip=clip)
        self.parts[actor] = node_id
        return actor

    def add_prop(self, polydata, *, clip=None) -> vtkActor:
        """Add an actor that is not a part."""
        mapper = vtkPolyDataMapper()
        mapper.SetInputData(polydata)
        if clip is not None:
            plane = vtkPlane()
            plane.SetOrigin(*clip[0])
            plane.SetNormal(*clip[1])
            mapper.AddClippingPlane(plane)
        actor = vtkActor()
        actor.SetMapper(mapper)
        self.renderer.AddActor(actor)
        return actor

    def gpu_pick(self, x, y, radius_css=6.0):
        picker = GpuSelectionPicker(self.renderer, lambda: self.parts)
        return picker.pick_part(PickRequest(x=x, y=y, radius_css=radius_css, pixel_scale=1.0))

    def reference_pick(self, x, y, radius_css=6.0):
        picker = ReferencePicker(self.renderer, lambda: self.parts)
        return picker.pick_part(PickRequest(x=x, y=y, radius_css=radius_css, pixel_scale=1.0))


def _flat_scene(size=20):
    """Orthographic, camera at z = 10, looking down -z."""
    return _Scene(size, size, position=(0.0, 0.0, 10.0), focal_point=(0.0, 0.0, 0.0))


def _quad(x0, x1, y0, y1, z):
    points = vtkPoints()
    for point in ((x0, y0, z), (x1, y0, z), (x1, y1, z), (x0, y1, z)):
        points.InsertNextPoint(*point)
    polys = vtkCellArray()
    polys.InsertNextCell(4, (0, 1, 2, 3))
    polydata = vtkPolyData()
    polydata.SetPoints(points)
    polydata.SetPolys(polys)
    return polydata


def _sphere(radius, resolution, centre=(0.0, 0.0, 0.0)):
    source = vtkSphereSource()
    source.SetRadius(radius)
    source.SetCenter(*centre)
    source.SetThetaResolution(resolution)
    source.SetPhiResolution(resolution)
    source.Update()
    return source.GetOutput()


def _many_blocks():
    """(flat index, polydata) of each many_blocks leaf."""
    reader = vtkXMLMultiBlockDataReader()
    reader.SetFileName(str(_MANY_BLOCKS))
    reader.Update()
    iterator = reader.GetOutput().NewTreeIterator()
    iterator.VisitOnlyLeavesOn()
    iterator.InitTraversal()
    leaves = []
    while not iterator.IsDoneWithTraversal():
        leaves.append((iterator.GetCurrentFlatIndex(), iterator.GetCurrentDataObject()))
        iterator.GoToNextItem()
    return leaves


# ---------------------------------------------------------------------------
# Parity with the reference picker
# ---------------------------------------------------------------------------


def _stacked_quads():
    scene = _flat_scene()
    scene.add(1, _quad(-0.6, 0.2, -0.6, 0.2, 0.3))
    scene.add(2, _quad(-0.2, 0.6, -0.4, 0.4, -0.2))
    return scene


def _clipped_quads():
    scene = _flat_scene()
    scene.add(1, _quad(-0.5, 0.5, -0.5, 0.5, 0.3), clip=((0.1, 0.0, 0.0), (-1.0, 0.0, 0.0)))
    scene.add(2, _quad(0.3, 0.7, -0.5, 0.5, 0.0))
    return scene


def _spheres():
    scene = _Scene(
        20, 20, position=(0.0, 0.0, 4.0), focal_point=(0.0, 0.0, 0.0), parallel=False, clipping_range=(1.0, 10.0)
    )
    scene.add(1, _sphere(0.5, 32))
    scene.add(2, _sphere(0.3, 32, centre=(0.6, 0.4, -0.5)))
    return scene


def _many_blocks_edge():
    """Orthographic, looking down -y at the blocks' +y faces across the 59/51 boundary, z up."""
    focal_point = (0.157, 0.0, _Z_59_51)
    scene = _Scene(
        20,
        20,
        position=(focal_point[0], 5.0, focal_point[2]),
        focal_point=focal_point,
        view_up=(0.0, 0.0, 1.0),
        parallel_scale=0.076 * 20 / 200.0,
        clipping_range=(4.0, 6.0),
    )
    for flat_index, block in _many_blocks():
        bounds = block.GetBounds()
        if bounds[5] >= _Z_59_51 - 0.01 and bounds[4] <= _Z_59_51 + 0.01:
            scene.add(flat_index, block)
    return scene


def _stacked_quads_front_opacity(opacity):
    def build():
        scene = _stacked_quads()
        front = next(actor for actor, node_id in scene.parts.items() if node_id == 1)
        front.GetProperty().SetOpacity(opacity)
        return scene

    return build


_SCENES = {
    "stacked_quads": _stacked_quads,
    "clipped_quads": _clipped_quads,
    "spheres": _spheres,
    "many_blocks_edge": _many_blocks_edge,
    "translucent_front": _stacked_quads_front_opacity(0.5),
    "transparent_front": _stacked_quads_front_opacity(0.0),
}


@pytest.mark.parametrize("scene_name", list(_SCENES))
def test_gpu_part_pick_matches_the_reference(scene_name):
    """Every pixel of a drawn 20 × 20 window, at the 6 px miss radius: the GPU part is the reference part."""
    scene = _SCENES[scene_name]()
    scene.window.Render()
    pixels = [(x, y) for y in range(20) for x in range(20)]

    reference = {pixel: scene.reference_pick(*pixel) for pixel in pixels}
    gpu = {pixel: scene.gpu_pick(*pixel) for pixel in pixels}

    assert {found for found in reference.values()} - {None}
    assert None in reference.values()
    assert [(pixel, reference[pixel], gpu[pixel]) for pixel in pixels if gpu[pixel] != reference[pixel]] == []


# ---------------------------------------------------------------------------
# Depth within a ring
# ---------------------------------------------------------------------------


def test_gpu_part_pick_takes_the_nearest_depth_in_the_first_ring():
    """At 10 px per unit, pixel (10, 10) misses; ring d² = 9 holds a back-quad pixel 3 rows below, first in ring order, and a front-quad pixel 3 rows above."""
    scene = _flat_scene()
    scene.add(1, _quad(-1.0, 1.0, 0.31, 1.0, 0.5))
    scene.add(2, _quad(-1.0, 1.0, -1.0, -0.21, -0.5))
    scene.window.Render()

    assert (scene.reference_pick(10, 10), scene.gpu_pick(10, 10)) == (1, 1)


# ---------------------------------------------------------------------------
# Non-part props
# ---------------------------------------------------------------------------


def test_gpu_part_pick_sees_through_a_non_part_prop():
    """A pickable quad that is not a part covers the window in front of the part; the part is still picked."""
    scene = _flat_scene()
    scene.add(4, _quad(-0.5, 0.5, -0.5, 0.5, 0.0))
    scene.add_prop(_quad(-2.0, 2.0, -2.0, 2.0, 0.5))
    scene.window.Render()

    assert scene.gpu_pick(10, 10, radius_css=0.0) == 4


def test_gpu_part_pick_restores_pickable_flags():
    """After a pick every prop's pickable flag reads as before: a pickable non-part 1, an unpickable one 0, the part 1."""
    scene = _flat_scene()
    part = scene.add(4, _quad(-0.5, 0.5, -0.5, 0.5, 0.0))
    pickable = scene.add_prop(_quad(-2.0, 2.0, -2.0, 2.0, 0.5))
    unpickable = scene.add_prop(_quad(-2.0, 2.0, -2.0, 2.0, 0.6))
    unpickable.PickableOff()
    scene.window.Render()

    assert scene.gpu_pick(10, 10) == 4
    assert (part.GetPickable(), pickable.GetPickable(), unpickable.GetPickable()) == (1, 1, 0)
