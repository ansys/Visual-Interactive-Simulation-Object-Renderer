"""
Tests for LocatorCache and LocatorPicker: the budget, the key, and parity with the reference picker.
"""

from __future__ import annotations

import math
from pathlib import Path
from unittest.mock import patch

import pytest
from vtkmodules.util.numpy_support import vtk_to_numpy
from vtkmodules.vtkCommonCore import vtkFloatArray, vtkPoints
from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPlane, vtkPolyData
from vtkmodules.vtkFiltersCore import vtkAppendFilter
from vtkmodules.vtkFiltersSources import vtkPlaneSource, vtkSphereSource
from vtkmodules.vtkIOXML import vtkXMLMultiBlockDataReader
from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper, vtkRenderer, vtkRenderWindow

from ansys.visor.viewer.vtk.node_pipeline import VtkNodePipeline
from ansys.visor.viewer.vtk.picking.locator_cache import LocatorCache
from ansys.visor.viewer.vtk.picking.locator_picker import LocatorPicker
from ansys.visor.viewer.vtk.picking.pick_request import PickRequest
from ansys.visor.viewer.vtk.picking.reference_picker import ReferencePicker
from ansys.visor.viewer.vtk.picking.screen_candidates import bounds_meet_square, world_to_display_matrix

_MANY_BLOCKS = Path(__file__).parents[3] / "files" / "many_blocks" / "many_blocks.vtm"

# The shared z of the many_blocks faces between flat blocks 59 (below) and 51 (above).
_Z_59_51 = 1.6002000570297241

_UNLIMITED = 1 << 40


class _Scene:
    """A never-rendered window holding one renderer, the part actors (actor → node id) picked in it, and their locator cache."""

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
        budget_bytes=_UNLIMITED,
    ):
        self.window = vtkRenderWindow()
        self.window.SetOffScreenRendering(1)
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
        self.cache = LocatorCache(budget_bytes)

    def add(self, node_id, polydata, *, clip=None, line_width=1.0, point_size=1.0, located=True) -> vtkActor:
        """Add a part, queued for a locator when located; clip is an (origin, normal) plane keeping n·(p − o) >= 0."""
        mapper = vtkPolyDataMapper()
        mapper.SetInputData(polydata)
        if clip is not None:
            plane = vtkPlane()
            plane.SetOrigin(*clip[0])
            plane.SetNormal(*clip[1])
            mapper.AddClippingPlane(plane)
        actor = vtkActor()
        actor.SetMapper(mapper)
        actor.GetProperty().SetLineWidth(line_width)
        actor.GetProperty().SetPointSize(point_size)
        self.parts[actor] = node_id
        if located:
            self.cache.queue(node_id, actor)
        return actor

    def build_all(self):
        while self.cache.build_next():
            pass
        return self

    def reference(self):
        return ReferencePicker(self.renderer, lambda: self.parts)

    def locator_picker(self):
        return LocatorPicker(self.reference(), self.cache)

    def pick(self, x, y, radius_css=6.0, pixel_scale=1.0):
        return self.locator_picker().pick_cell(PickRequest(x=x, y=y, radius_css=radius_css, pixel_scale=pixel_scale))

    def reference_pick(self, x, y, radius_css=6.0, pixel_scale=1.0):
        return self.reference().pick_cell(PickRequest(x=x, y=y, radius_css=radius_css, pixel_scale=pixel_scale))

    def display(self, point):
        self.renderer.SetWorldPoint(*point, 1.0)
        self.renderer.WorldToDisplay()
        return self.renderer.GetDisplayPoint()


def _flat_scene(size=100, **kwargs):
    """Orthographic, camera at z = 10, 50 px per unit at size 100."""
    return _Scene(size, size, position=(0.0, 0.0, 10.0), focal_point=(0.0, 0.0, 0.0), **kwargs)


def _polydata(points, verts=(), lines=(), polys=()):
    vtk_points = vtkPoints()
    for point in points:
        vtk_points.InsertNextPoint(*point)
    polydata = vtkPolyData()
    polydata.SetPoints(vtk_points)
    for setter, cells in ((polydata.SetVerts, verts), (polydata.SetLines, lines), (polydata.SetPolys, polys)):
        array = vtkCellArray()
        for cell in cells:
            array.InsertNextCell(len(cell), cell)
        setter(array)
    return polydata


def _quad(x0, x1, y0, y1, z):
    return _polydata([(x0, y0, z), (x1, y0, z), (x1, y1, z), (x0, y1, z)], polys=[(0, 1, 2, 3)])


def _sphere(radius, resolution, centre=(0.0, 0.0, 0.0)):
    source = vtkSphereSource()
    source.SetRadius(radius)
    source.SetCenter(*centre)
    source.SetThetaResolution(resolution)
    source.SetPhiResolution(resolution)
    source.Update()
    return source.GetOutput()


def _grid(x_cells, y_cells):
    """A square of x_cells × y_cells quads spanning [-1, 1]² at z = 0."""
    source = vtkPlaneSource()
    source.SetOrigin(-1.0, -1.0, 0.0)
    source.SetPoint1(1.0, -1.0, 0.0)
    source.SetPoint2(-1.0, 1.0, 0.0)
    source.SetResolution(x_cells, y_cells)
    source.Update()
    return source.GetOutput()


def _hit_key(hit):
    return None if hit is None else (hit.node_id, hit.cell_id)


# ---------------------------------------------------------------------------
# Budget
# ---------------------------------------------------------------------------


def test_fits_uses_cell_count_times_74_bytes():
    cache = LocatorCache(7400)

    assert cache.fits(100)
    assert not cache.fits(101)


def test_fits_counts_the_built_locators():
    scene = _flat_scene(budget_bytes=7400)
    scene.add(1, _grid(5, 10))
    scene.build_all()

    assert scene.cache.used_bytes == 3700
    assert scene.cache.fits(50)
    assert not scene.cache.fits(51)


def test_build_next_returns_false_when_nothing_is_queued():
    assert LocatorCache(7400).build_next() is False


def test_over_budget_part_is_never_built_and_picks_via_the_reference():
    scene = _flat_scene(budget_bytes=7399)
    actor = scene.add(1, _grid(10, 10))

    assert scene.cache.build_next() is True
    assert not scene.cache.has_pending
    assert scene.cache.used_bytes == 0
    assert scene.cache.locator_for(1, actor.GetMapper().GetInput()) is None
    with patch.object(ReferencePicker, "pick_cell", autospec=True, side_effect=ReferencePicker.pick_cell) as reference:
        assert _hit_key(scene.pick(50, 50)) == (1, 55)
    assert reference.call_count == 1


# ---------------------------------------------------------------------------
# Lifecycle and key
# ---------------------------------------------------------------------------


def test_queue_is_a_no_op_for_a_built_part():
    scene = _flat_scene()
    actor = scene.add(1, _grid(2, 2))
    scene.build_all()

    scene.cache.queue(1, actor)

    assert not scene.cache.has_pending


def test_drop_forgets_the_part():
    scene = _flat_scene()
    built = scene.add(1, _grid(2, 2))
    scene.build_all()
    scene.add(2, _grid(2, 2))

    scene.cache.drop(1)
    scene.cache.drop(2)

    assert scene.cache.locator_for(1, built.GetMapper().GetInput()) is None
    assert scene.cache.used_bytes == 0
    assert not scene.cache.has_pending


def test_remove_and_add_rebuilds():
    scene = _flat_scene()
    actor = scene.add(1, _grid(2, 2))
    scene.build_all()
    polydata = actor.GetMapper().GetInput()
    first = scene.cache.locator_for(1, polydata)

    scene.cache.drop(1)
    scene.cache.queue(1, actor)
    scene.build_all()

    second = scene.cache.locator_for(1, polydata)
    assert first is not None
    assert second is not None
    assert second is not first


def _sphere_with_variable():
    polydata = _sphere(1.0, 16)
    values = vtkFloatArray()
    values.SetName("t")
    values.SetNumberOfTuples(polydata.GetNumberOfPoints())
    values.Fill(0.0)
    polydata.GetPointData().AddArray(values)
    return polydata, values


def _unstructured_sphere_with_variable():
    append = vtkAppendFilter()
    append.SetInputData(_sphere(1.0, 16))
    append.Update()
    grid = append.GetOutput()
    values = vtkFloatArray()
    values.SetName("t")
    values.SetNumberOfTuples(grid.GetNumberOfPoints())
    values.Fill(0.0)
    grid.GetPointData().AddArray(values)
    return grid, values


@pytest.mark.parametrize(
    "build", [_sphere_with_variable, _unstructured_sphere_with_variable], ids=["polydata", "unstructured_grid"]
)
def test_variable_update_keeps_the_locator(build):
    """An in-place point-data update re-executes the node pipeline but leaves the locator's key unchanged."""
    dataset, values = build()
    pipe = VtkNodePipeline.from_dataset(dataset)
    cache = LocatorCache(_UNLIMITED)
    cache.queue(1, pipe.actor)
    cache.build_next()
    pipe.mapper.Update()
    locator = cache.locator_for(1, pipe.mapper.GetInputDataObject(0, 0))

    vtk_to_numpy(values)[:] = 7.0
    values.Modified()
    pipe.mapper.Update()

    assert locator is not None
    assert cache.locator_for(1, pipe.mapper.GetInputDataObject(0, 0)) is locator
    assert not cache.has_pending


def test_replaced_points_array_makes_the_locator_stale_and_requeues():
    scene = _flat_scene()
    actor = scene.add(1, _grid(2, 2))
    scene.build_all()
    polydata = actor.GetMapper().GetInput()
    moved = vtkPoints()
    moved.DeepCopy(polydata.GetPoints())

    polydata.SetPoints(moved)

    assert scene.cache.locator_for(1, polydata) is None
    assert scene.cache.has_pending
    scene.build_all()
    assert scene.cache.locator_for(1, polydata) is not None


# ---------------------------------------------------------------------------
# Picking
# ---------------------------------------------------------------------------


def test_locator_pick_skips_the_whole_part_prefilter():
    """With every part located, no whole-part screen prefilter runs."""
    scene = _flat_scene()
    scene.add(1, _grid(10, 10))
    scene.build_all()

    with patch(
        "ansys.visor.viewer.vtk.picking.reference_picker.candidate_cells", side_effect=AssertionError("prefiltered")
    ):
        assert _hit_key(scene.pick(50, 50)) == (1, 55)
        assert _hit_key(scene.pick(1, 50)) == (1, 50)


def test_located_part_outside_the_disc_square_is_not_cast():
    """Of two located quads, only the one whose projected bounds meet the disc square gets ray candidates."""
    scene = _flat_scene()
    scene.add(1, _quad(-0.2, 0.2, -0.2, 0.2, 0.0))
    scene.add(2, _quad(0.8, 0.9, 0.8, 0.9, 0.0))
    scene.build_all()

    with patch.object(LocatorPicker, "_located_target", side_effect=LocatorPicker._located_target) as cast:
        assert _hit_key(scene.pick(50, 50)) == (1, 0)

    assert [call.args[0].node_id for call in cast.call_args_list] == [1]


def test_bounds_meet_square_keeps_a_part_with_a_corner_behind_the_eye():
    """A quad crossing the eye plane of a perspective camera is kept, wherever its ahead corners project."""
    scene = _Scene(20, 20, position=(0.0, 0.0, 4.0), focal_point=(0.0, 0.0, 0.0), parallel=False)
    behind = _polydata([(5.0, 5.0, 6.0), (6.0, 5.0, 6.0), (6.0, 6.0, -6.0)], polys=[(0, 1, 2)])

    assert bounds_meet_square(behind, world_to_display_matrix(scene.renderer), (0.0, 1.0, 0.0, 1.0))


def test_bounds_meet_square_is_false_for_a_part_without_cells():
    scene = _flat_scene()
    no_cells = _polydata([(0.0, 0.0, 0.0)])

    assert not bounds_meet_square(no_cells, world_to_display_matrix(scene.renderer), (0.0, 100.0, 0.0, 100.0))


def test_mixed_located_and_prefiltered_parts_match_the_reference():
    """The front quad is located, the back one is not; every pixel and radius picks as the reference does."""
    scene = _Scene(20, 20, position=(0.0, 0.0, 10.0), focal_point=(0.0, 0.0, 0.0))
    scene.add(1, _quad(-0.6, 0.2, -0.6, 0.2, 0.3))
    scene.add(2, _quad(-0.2, 0.6, -0.4, 0.4, -0.2), located=False)
    scene.build_all()

    found = set()
    for radius_css in (0.0, 4.0):
        for y in range(20):
            for x in range(20):
                want = _hit_key(scene.reference_pick(x, y, radius_css=radius_css))
                assert _hit_key(scene.pick(x, y, radius_css=radius_css)) == want
                found.add(None if want is None else want[0])

    assert found == {None, 1, 2}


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


def _many_blocks_scene(width, height, focal_point, *, z_window=None):
    """Orthographic, looking down -y at the blocks' +y faces, z up, 1315.8 px per unit at height 200."""
    scene = _Scene(
        width,
        height,
        position=(focal_point[0], 5.0, focal_point[2]),
        focal_point=focal_point,
        view_up=(0.0, 0.0, 1.0),
        parallel_scale=0.076 * height / 200.0,
        clipping_range=(4.0, 6.0),
    )
    for flat_index, block in _many_blocks():
        bounds = block.GetBounds()
        if z_window is None or (bounds[5] >= z_window[0] and bounds[4] <= z_window[1]):
            scene.add(flat_index, block)
    return scene.build_all()


@pytest.mark.parametrize(
    ("y", "expected"),
    [(100, 51), (99, 59)],
    ids=["centre_quarter_above", "centre_three_quarters_below"],
)
def test_locator_many_blocks_boundary_pin(y, expected):
    """The 59/51 boundary lies at display y = 100.25: row 100's centre is a quarter pixel above it, row 99's three quarters below."""
    scene = _many_blocks_scene(100, 200, (0.0, 0.0, _Z_59_51 - 0.00019))

    assert scene.pick(50, y, radius_css=0.0).node_id == expected


@pytest.mark.parametrize(
    ("pixel", "centre"),
    [((2, 2), (-0.015, -0.015)), ((9, 9), (-0.001, -0.001))],
    ids=["outer", "inner"],
)
def test_locator_shared_edge_pin(pixel, centre):
    """Down -z onto the pole of a resolution-512 sphere, centred, 0.002 units per pixel: a diagonal pixel's centre lies on a meridian edge, and the hit is that centre on the front surface."""
    scene = _Scene(20, 20, position=(0.0, 0.0, 10.0), focal_point=(0.0, 0.0, 0.0), parallel_scale=0.02)
    scene.add(1, _sphere(0.5, 512))
    scene.build_all()

    position = scene.pick(*pixel).position

    assert position[:2] == pytest.approx(centre, abs=1e-9)
    assert position[2] > 0.0


def _scene_stacked_quads():
    scene = _Scene(20, 20, position=(0.0, 0.0, 10.0), focal_point=(0.0, 0.0, 0.0))
    scene.add(1, _quad(-0.6, 0.2, -0.6, 0.2, 0.3))
    scene.add(2, _quad(-0.2, 0.6, -0.4, 0.4, -0.2))
    return scene.build_all()


def _scene_clipped_quads():
    scene = _Scene(20, 20, position=(0.0, 0.0, 10.0), focal_point=(0.0, 0.0, 0.0))
    scene.add(1, _quad(-0.5, 0.5, -0.5, 0.5, 0.3), clip=((0.1, 0.0, 0.0), (-1.0, 0.0, 0.0)))
    scene.add(2, _quad(0.3, 0.7, -0.5, 0.5, 0.0))
    return scene.build_all()


def _scene_lines_and_quad():
    scene = _Scene(20, 20, position=(0.0, 0.0, 10.0), focal_point=(0.0, 0.0, 0.0))
    scene.add(1, _quad(-0.8, -0.2, -0.5, 0.5, 0.0))
    lines = _polydata(
        [(0.0, -0.8, 0.2), (0.7, 0.6, 0.2), (0.5, -0.6, 0.1)],
        verts=[(2,)],
        lines=[(0, 1)],
    )
    scene.add(2, lines, line_width=3.0, point_size=4.0)
    return scene.build_all()


def _scene_spheres():
    scene = _Scene(
        20, 20, position=(0.0, 0.0, 4.0), focal_point=(0.0, 0.0, 0.0), parallel=False, clipping_range=(1.0, 10.0)
    )
    scene.add(1, _sphere(0.5, 32))
    scene.add(2, _sphere(0.3, 32, centre=(0.6, 0.4, -0.5)))
    return scene.build_all()


def _scene_many_blocks_edge():
    return _many_blocks_scene(20, 20, (0.157, 0.0, _Z_59_51), z_window=(_Z_59_51 - 0.01, _Z_59_51 + 0.01))


_SCENES = {
    "stacked_quads": _scene_stacked_quads,
    "clipped_quads": _scene_clipped_quads,
    "lines_and_quad": _scene_lines_and_quad,
    "spheres": _scene_spheres,
    "many_blocks_edge": _scene_many_blocks_edge,
}


def _oracle(scene, exact, x, y, radius_px):
    """The exact hit at each disc pixel, first ring with any hit, nearest VTK depth, equal depth to the first in (dy, dx) order."""
    width, height = scene.window.GetSize()
    reach = int(math.floor(radius_px))
    rings = {}
    for dy in range(-reach, reach + 1):
        for dx in range(-reach, reach + 1):
            d2 = dx * dx + dy * dy
            if 0 < d2 <= radius_px * radius_px and 0 <= x + dx < width and 0 <= y + dy < height:
                rings.setdefault(d2, []).append((x + dx, y + dy))
    for d2 in sorted(rings):
        best = None
        for pixel in rings[d2]:
            found = exact[pixel]
            if found is not None and (best is None or found[0] < best[0] - 1e-9):
                best = found
        if best is not None:
            return best[1]
    return None


def _same_hit(located, reference):
    """Node and cell equal, position within 1e-9; or both a miss."""
    if located is None or reference is None:
        return located is reference
    return _hit_key(located) == _hit_key(reference) and located.position == pytest.approx(reference.position, abs=1e-9)


@pytest.mark.parametrize("scene_name", list(_SCENES))
def test_locator_exact_pass_matches_the_reference(scene_name):
    scene = _SCENES[scene_name]()

    mismatches = [
        (x, y)
        for y in range(20)
        for x in range(20)
        if not _same_hit(scene.pick(x, y, radius_css=0.0), scene.reference_pick(x, y, radius_css=0.0))
    ]

    assert mismatches == []


@pytest.mark.parametrize("radius_px", [1.0, 2.5, 4.0], ids=["r1", "r2.5", "r4"])
@pytest.mark.parametrize("scene_name", list(_SCENES))
def test_locator_miss_pass_matches_the_reference_and_brute_force(scene_name, radius_px):
    scene = _SCENES[scene_name]()
    exact = {}
    for y in range(20):
        for x in range(20):
            hit = scene.pick(x, y, radius_css=0.0)
            exact[(x, y)] = None if hit is None else (scene.display(hit.position)[2], _hit_key(hit))
    misses = [pixel for pixel, found in exact.items() if found is None]
    assert misses and len(misses) < 400

    mismatches = []
    reached = False
    for pixel in misses:
        located = scene.pick(*pixel, radius_css=radius_px)
        want = _oracle(scene, exact, *pixel, radius_px)
        reached = reached or want is not None
        if _hit_key(located) != want or not _same_hit(located, scene.reference_pick(*pixel, radius_css=radius_px)):
            mismatches.append(pixel)

    assert reached
    assert mismatches == []
