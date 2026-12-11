"""
Tests for GpuSelectionPicker: part and cell parity with the reference picker
on drawn surface scenes, cell parity on sub-pixel slivers at a sphere's pole,
the nearest depth within a ring, seeing through non-part props, and restoring
their flags.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

# Registers the OpenGL2 factory overrides, so vtkRenderWindow() is concrete.
import vtkmodules.vtkRenderingOpenGL2  # noqa: F401
from vtkmodules.vtkCommonCore import reference, vtkPoints
from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPlane, vtkPolyData
from vtkmodules.vtkFiltersSources import vtkSphereSource
from vtkmodules.vtkIOXML import vtkXMLMultiBlockDataReader
from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper, vtkRenderer, vtkRenderWindow

from ansys.visor.viewer.renderer.gpu_selection_picker import GpuSelectionPicker
from ansys.visor.viewer.vtk.picking.pick_request import PickRequest
from ansys.visor.viewer.vtk.picking.reference_picker import ReferencePicker
from ansys.visor.viewer.vtk.picking.screen_candidates import world_to_display_matrix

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

    def gpu_cell(self, x, y, radius_css=6.0):
        picker = GpuSelectionPicker(self.renderer, lambda: self.parts)
        return picker.pick_cell(PickRequest(x=x, y=y, radius_css=radius_css, pixel_scale=1.0))

    def reference_cell(self, x, y, radius_css=6.0):
        picker = ReferencePicker(self.renderer, lambda: self.parts)
        return picker.pick_cell(PickRequest(x=x, y=y, radius_css=radius_css, pixel_scale=1.0))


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


# ---------------------------------------------------------------------------
# Cell picks: parity with the reference picker
# ---------------------------------------------------------------------------


def _on_cell(hit, position):
    """True when position lies on hit's cell, edges included, within 1e-10 of the part's bounds diagonal."""
    cell = hit.dataset.GetCell(hit.cell_id)
    distance2 = reference(0.0)
    cell.EvaluatePosition(
        list(position), [0.0, 0.0, 0.0], reference(0), [0.0, 0.0, 0.0], distance2, [0.0] * cell.GetNumberOfPoints()
    )
    limit = 1e-10 * hit.dataset.GetLength()
    return float(distance2) <= limit * limit


def _cell_mismatches(scene, pixels):
    """(pixel, reference, gpu) wherever the nodes differ, or neither holds: the positions agree within 1e-9 and the cells are equal or the reference position is on the GPU cell; the GPU position is on the GPU cell and projects within 0.01 px of the reference position."""
    world_to_display = world_to_display_matrix(scene.renderer)

    def display_xy(position):
        homogeneous = world_to_display @ np.array([*position, 1.0])
        return homogeneous[:2] / homogeneous[3]

    mismatches = []
    for pixel in pixels:
        reference_hit = scene.reference_cell(*pixel)
        gpu = scene.gpu_cell(*pixel)
        if reference_hit is None or gpu is None:
            if reference_hit is not gpu:
                mismatches.append((pixel, reference_hit, gpu))
            continue
        exact = gpu.position == pytest.approx(reference_hit.position, abs=1e-9) and (
            gpu.cell_id == reference_hit.cell_id or _on_cell(gpu, reference_hit.position)
        )
        drawn = (
            _on_cell(gpu, gpu.position)
            and np.linalg.norm(display_xy(gpu.position) - display_xy(reference_hit.position)) <= 0.01
        )
        if gpu.node_id != reference_hit.node_id or not (exact or drawn):
            mismatches.append(
                (
                    pixel,
                    (reference_hit.node_id, reference_hit.cell_id, reference_hit.position),
                    (gpu.node_id, gpu.cell_id, gpu.position),
                )
            )
    return mismatches


@pytest.mark.parametrize("scene_name", list(_SCENES))
def test_gpu_cell_pick_matches_the_reference(scene_name):
    """Every pixel of a drawn 20 × 20 window, at the 6 px miss radius: the GPU node, cell and position are the reference's."""
    scene = _SCENES[scene_name]()
    scene.window.Render()
    pixels = [(x, y) for y in range(20) for x in range(20)]

    assert {scene.reference_cell(*pixel) is None for pixel in pixels} == {True, False}
    assert _cell_mismatches(scene, pixels) == []


def _offset_pole_scene():
    """Orthographic down -z onto the north pole of a resolution-512 sphere, 0.002 units per pixel, shifted off the meridian lattice, drawn."""
    offset = (0.000317, 0.000211)
    scene = _Scene(
        20, 20, position=(offset[0], offset[1], 10.0), focal_point=(offset[0], offset[1], 0.0), parallel_scale=0.02
    )
    scene.add(1, _sphere(0.5, 512))
    scene.window.Render()
    return scene


def test_gpu_cell_pick_matches_the_reference_at_the_pole():
    """Every cell is a sub-pixel sliver of the pole fan or the rings next to it."""
    scene = _offset_pole_scene()
    pixels = [(x, y) for y in range(20) for x in range(20)]

    assert _cell_mismatches(scene, pixels) == []


def test_gpu_cell_pick_never_uses_the_reference_on_a_drawn_window(monkeypatch):
    """With the reference picker raising, every pixel of the drawn offset pole view still hits the front surface."""
    scene = _offset_pole_scene()

    def raise_(self, request):
        raise AssertionError("reference pick_cell called")

    monkeypatch.setattr(ReferencePicker, "pick_cell", raise_)
    hits = [scene.gpu_cell(x, y) for y in range(20) for x in range(20)]

    assert all(hit is not None and hit.node_id == 1 and hit.position[2] > 0.0 for hit in hits)


@pytest.mark.parametrize(
    ("pixel", "centre"),
    [((2, 2), (-0.015, -0.015)), ((9, 9), (-0.001, -0.001))],
    ids=["outer", "inner"],
)
def test_gpu_cell_pick_hits_the_front_on_a_shared_edge(pixel, centre):
    """Down -z onto the pole of a resolution-512 sphere, centred, 0.002 units per pixel: a diagonal pixel's centre lies on a meridian edge, and the hit is that centre on the front surface."""
    scene = _Scene(20, 20, position=(0.0, 0.0, 10.0), focal_point=(0.0, 0.0, 0.0), parallel_scale=0.02)
    scene.add(1, _sphere(0.5, 512))
    scene.window.Render()

    position = scene.gpu_cell(*pixel).position

    assert position[:2] == pytest.approx(centre, abs=1e-9)
    assert position[2] > 0.0


def test_gpu_cell_pick_restores_pickable_flags():
    """After a cell pick every prop's flag reads as before: the part hit 1, a part outside the disc 1, a pickable non-part 1, an unpickable one 0."""
    scene = _flat_scene()
    part = scene.add(4, _quad(-0.5, 0.5, -0.5, 0.5, 0.0))
    far_part = scene.add(5, _quad(0.8, 1.0, 0.8, 1.0, 0.0))
    pickable = scene.add_prop(_quad(-2.0, 2.0, -2.0, 2.0, 0.5))
    unpickable = scene.add_prop(_quad(-2.0, 2.0, -2.0, 2.0, 0.6))
    unpickable.PickableOff()
    scene.window.Render()

    assert scene.gpu_cell(10, 10, radius_css=2.0).node_id == 4
    assert (part.GetPickable(), far_part.GetPickable(), pickable.GetPickable(), unpickable.GetPickable()) == (
        1,
        1,
        1,
        0,
    )
