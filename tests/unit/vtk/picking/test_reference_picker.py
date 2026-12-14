"""
Tests for ReferencePicker: the exact pass, the miss disc, the 1D/0D half-width rule and clipping.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from vtkmodules.vtkCommonCore import reference, vtkPoints
from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkGenericCell, vtkPlane, vtkPolyData
from vtkmodules.vtkFiltersSources import vtkSphereSource
from vtkmodules.vtkIOXML import vtkXMLMultiBlockDataReader
from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper, vtkRenderer, vtkRenderWindow

from ansys.visor.viewer.vtk.picking import reference_picker
from ansys.visor.viewer.vtk.picking.pick_request import PickRequest
from ansys.visor.viewer.vtk.picking.reference_picker import ReferencePicker

_MANY_BLOCKS = Path(__file__).parents[3] / "files" / "many_blocks" / "many_blocks.vtm"

# The shared z of the many_blocks faces between flat blocks 59 (below) and 51 (above).
_Z_59_51 = 1.6002000570297241


class _Scene:
    """A never-rendered window holding one renderer, and the part actors (actor → node id) picked in it."""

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

    def add(self, node_id, polydata, *, clip=None, line_width=1.0, point_size=1.0) -> vtkActor:
        """Add a part; clip is an (origin, normal) plane keeping n·(p − o) >= 0."""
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
        return actor

    def pick(self, x, y, radius_css=6.0, pixel_scale=1.0):
        picker = ReferencePicker(self.renderer, lambda: self.parts)
        return picker.pick_cell(PickRequest(x=x, y=y, radius_css=radius_css, pixel_scale=pixel_scale))

    def display(self, point):
        self.renderer.SetWorldPoint(*point, 1.0)
        self.renderer.WorldToDisplay()
        return self.renderer.GetDisplayPoint()


def _flat_scene(size=100):
    """Orthographic, camera at z = 10, 50 px per unit at size 100: pixel (50, 50) centres on world (0.01, 0.01)."""
    return _Scene(size, size, position=(0.0, 0.0, 10.0), focal_point=(0.0, 0.0, 0.0))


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


def _line(a, b):
    return _polydata([a, b], lines=[(0, 1)])


def _vertex(p):
    return _polydata([p], verts=[(0,)])


def _sphere(radius, resolution, centre=(0.0, 0.0, 0.0)):
    source = vtkSphereSource()
    source.SetRadius(radius)
    source.SetCenter(*centre)
    source.SetThetaResolution(resolution)
    source.SetPhiResolution(resolution)
    source.Update()
    return source.GetOutput()


def _node_cell(hit):
    return None if hit is None else (hit.node_id, hit.cell_id)


# ---------------------------------------------------------------------------
# Exact pass
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("clip_front", "expected"),
    [(False, 1), (True, 2)],
    ids=["unclipped", "clipped"],
)
def test_exact_pass_takes_the_nearest_unclipped_part(clip_front, expected):
    scene = _flat_scene()
    clip = ((0.0, 0.0, 0.0), (0.0, 0.0, -1.0)) if clip_front else None
    scene.add(1, _quad(-1.0, 1.0, -1.0, 1.0, 0.5), clip=clip)
    scene.add(2, _quad(-1.0, 1.0, -1.0, 1.0, -0.5))

    assert scene.pick(50, 50).node_id == expected


@pytest.mark.parametrize(
    ("set_front", "expected"),
    [
        (lambda actor: actor.VisibilityOff(), 2),
        (lambda actor: actor.GetProperty().SetOpacity(0.0), 2),
        (lambda actor: actor.GetProperty().SetOpacity(0.5), 1),
    ],
    ids=["hidden", "transparent", "translucent"],
)
def test_unseen_front_part_is_picked_through(set_front, expected):
    scene = _flat_scene()
    set_front(scene.add(1, _quad(-1.0, 1.0, -1.0, 1.0, 0.5)))
    scene.add(2, _quad(-1.0, 1.0, -1.0, 1.0, -0.5))

    assert scene.pick(50, 50).node_id == expected


@pytest.mark.parametrize(
    "hide",
    [lambda actor: actor.VisibilityOff(), lambda actor: actor.GetProperty().SetOpacity(0.0)],
    ids=["hidden", "transparent"],
)
def test_unseen_parts_are_not_picked(hide):
    """Neither pass reaches an unseen part: the quad starts 2 px from the centre."""
    scene = _flat_scene()
    hide(scene.add(1, _quad(0.04, 1.0, -1.0, 1.0, 0.0)))

    assert scene.pick(50, 50) is None


def test_pick_part_is_the_node_of_pick_cell():
    scene = _flat_scene()
    scene.add(4, _quad(0.04, 1.0, -1.0, 1.0, 0.0))
    picker = ReferencePicker(scene.renderer, lambda: scene.parts)

    assert picker.pick_part(PickRequest(x=50, y=50, radius_css=6.0, pixel_scale=1.0)) == 4


def test_part_outside_the_square_is_skipped_before_the_cell_prefilter(monkeypatch):
    """A quad wholly right of the disc square (display x 90 to 95) never reaches candidate_cells; the quad under the pixel is hit."""
    scene = _flat_scene()
    scene.add(1, _quad(0.8, 0.9, -0.1, 0.1, 0.0))
    under = _quad(-0.1, 0.1, -0.1, 0.1, 0.0)
    scene.add(2, under)
    prefiltered = []
    real = reference_picker.candidate_cells

    def record(polydata, world_to_display, square):
        prefiltered.append(polydata)
        return real(polydata, world_to_display, square)

    monkeypatch.setattr(reference_picker, "candidate_cells", record)

    hit = scene.pick(50, 50)

    assert (_node_cell(hit), prefiltered) == ((2, 0), [under])


# ---------------------------------------------------------------------------
# Miss disc
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("clip_front", "expected"),
    [(False, 1), (True, 2)],
    ids=["unclipped", "clipped"],
)
def test_miss_pass_skips_clipped_cells(clip_front, expected):
    """The front quad starts 2 px right of the centre, the back quad 4 px; a clipped front quad is not reached."""
    scene = _flat_scene()
    clip = ((0.0, 0.0, 0.0), (0.0, 0.0, -1.0)) if clip_front else None
    scene.add(1, _quad(0.04, 1.0, -1.0, 1.0, 0.5), clip=clip)
    scene.add(2, _quad(0.08, 1.0, -1.0, 1.0, -0.5))

    assert scene.pick(50, 50).node_id == expected


def test_miss_pass_takes_the_nearest_ring_over_the_nearest_depth():
    """The back quad starts 2 px away, the front quad 4 px: the nearer ring wins."""
    scene = _flat_scene()
    scene.add(1, _quad(0.08, 1.0, -1.0, 1.0, 0.5))
    scene.add(2, _quad(0.04, 1.0, -1.0, 1.0, -0.5))

    assert scene.pick(50, 50).node_id == 2


@pytest.mark.parametrize(
    ("left_edge", "expected"),
    [(-0.04, 2), (-0.06, 1)],
    ids=["tie_goes_to_first_in_ring", "nearer_ring"],
)
def test_miss_pass_ring_order(left_edge, expected):
    """Quad 1 starts 3 px right; quad 2 ends 3 px left (a tie at equal depth, met first in (dy, dx) order) or 4 px left."""
    scene = _flat_scene()
    scene.add(1, _quad(0.06, 1.0, -1.0, 1.0, 0.0))
    scene.add(2, _quad(-1.0, left_edge, -1.0, 1.0, 0.0))

    assert scene.pick(50, 50).node_id == expected


def test_miss_pass_equal_distance_goes_to_the_nearer_depth():
    """Quads 3 px right (in front) and 3 px left (behind, met first in (dy, dx) order): the nearer depth wins."""
    scene = _flat_scene()
    scene.add(1, _quad(0.06, 1.0, -1.0, 1.0, 0.5))
    scene.add(2, _quad(-1.0, -0.04, -1.0, 1.0, -0.5))

    assert scene.pick(50, 50).node_id == 1


@pytest.mark.parametrize(
    ("x", "expected"),
    [(44, 1), (43, None)],
    ids=["6px_hit", "7px_miss"],
)
def test_miss_pass_reaches_radius_px(x, expected):
    """The quad's nearest pixel centre is 50.5: 6 px from pixel 44, 7 px from pixel 43."""
    scene = _flat_scene()
    scene.add(1, _quad(0.0, 1.0, -1.0, 1.0, 0.0))

    hit = scene.pick(x, 50)

    assert (None if hit is None else hit.node_id) == expected


def test_miss_radius_scales_with_pixel_scale():
    scene = _flat_scene()
    scene.add(1, _quad(0.0, 1.0, -1.0, 1.0, 0.0))

    assert scene.pick(38, 50, pixel_scale=2.0).node_id == 1
    assert scene.pick(37, 50, pixel_scale=2.0) is None


def test_miss_pass_excludes_pixels_outside_the_window():
    """Pixel 0's disc reaches x = -6, where the quad lies, but those pixels are outside the window."""
    scene = _flat_scene()
    scene.add(1, _quad(-2.0, -1.0, -1.0, 1.0, 0.0))

    assert scene.pick(0, 50) is None


def test_miss_pass_reaches_a_wide_vertex_beyond_the_disc():
    """A 5 px point 7 px right of the centre: the disc pixel 6 px right lies within its half size."""
    scene = _flat_scene()
    scene.add(1, _vertex((0.15, 0.01, 0.0)), point_size=5.0)

    assert _node_cell(scene.pick(50, 50)) == (1, 0)


def test_miss_pass_reaches_a_line():
    scene = _flat_scene()
    scene.add(1, _line((-1.0, 0.07, 0.0), (1.0, 0.07, 0.0)))

    hit = scene.pick(50, 50)

    assert _node_cell(hit) == (1, 0)
    # vtkPoints stores float32: 0.07 is held as 0.0700000003.
    assert hit.position[1] == pytest.approx(0.07, abs=1e-7)


# ---------------------------------------------------------------------------
# 1D and 0D cells at the pixel centre
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("offset_px", "line_width", "hit"),
    [(0.4, 1.0, True), (0.6, 1.0, False), (1.4, 3.0, True), (1.6, 3.0, False)],
    ids=["width1_0.4px", "width1_0.6px", "width3_1.4px", "width3_1.6px"],
)
def test_line_is_hit_within_half_its_width(offset_px, line_width, hit):
    scene = _flat_scene()
    y = (0.5 + offset_px) / 50.0
    scene.add(1, _line((-1.0, y, 0.0), (1.0, y, 0.0)), line_width=line_width)

    assert _node_cell(scene.pick(50, 50, radius_css=0.0)) == ((1, 0) if hit else None)


@pytest.mark.parametrize(
    ("point", "hit"),
    [((0.016, 0.016, 0.0), True), ((0.018, 0.018, 0.0), False)],
    ids=["0.42px", "0.57px"],
)
def test_vertex_is_hit_within_half_its_size(point, hit):
    scene = _flat_scene()
    scene.add(1, _vertex(point))

    assert _node_cell(scene.pick(50, 50, radius_css=0.0)) == ((1, 0) if hit else None)


def test_clipped_line_is_not_hit():
    scene = _flat_scene()
    scene.add(1, _line((-1.0, 0.01, 0.0), (1.0, 0.01, 0.0)), clip=((-0.1, 0.0, 0.0), (-1.0, 0.0, 0.0)))

    assert scene.pick(50, 50, radius_css=0.0) is None


@pytest.mark.parametrize(
    ("line_z", "expected"),
    [(0.5, 2), (-0.5, 1)],
    ids=["line_in_front", "line_behind"],
)
def test_line_and_surface_ordered_by_depth(line_z, expected):
    scene = _flat_scene()
    scene.add(1, _quad(-1.0, 1.0, -1.0, 1.0, 0.0))
    scene.add(2, _line((-1.0, 0.01, line_z), (1.0, 0.01, line_z)))

    assert scene.pick(50, 50, radius_css=0.0).node_id == expected


def test_line_hit_position_projects_to_the_closest_point_on_screen():
    """A line receding in perspective: the hit is the world point whose projection is the screen-closest point to the centre."""
    scene = _Scene(100, 100, position=(0.0, 0.0, 4.0), focal_point=(0.0, 0.0, 0.0), parallel=False)
    a, b = (-1.0, 0.002, -3.0), (1.0, 0.002, 1.0)
    scene.add(1, _line(a, b), line_width=3.0)

    hit = scene.pick(50, 50, radius_css=0.0)

    pa, pb = scene.display(a)[:2], scene.display(b)[:2]
    span = (pb[0] - pa[0], pb[1] - pa[1])
    s = ((50.5 - pa[0]) * span[0] + (50.5 - pa[1]) * span[1]) / (span[0] ** 2 + span[1] ** 2)
    closest = (pa[0] + s * span[0], pa[1] + s * span[1])
    assert scene.display(hit.position)[:2] == pytest.approx(closest, abs=1e-6)


# ---------------------------------------------------------------------------
# Pixel centre on real data
# ---------------------------------------------------------------------------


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
    return scene


@pytest.mark.parametrize(
    ("y", "expected"),
    [(100, 51), (99, 59)],
    ids=["centre_quarter_above", "centre_three_quarters_below"],
)
def test_many_blocks_picks_the_block_under_the_pixel_centre(y, expected):
    """The 59/51 boundary lies at display y = 100.25: row 100's centre is a quarter pixel above it, row 99's three quarters below."""
    scene = _many_blocks_scene(100, 200, (0.0, 0.0, _Z_59_51 - 0.00019))

    assert scene.pick(50, y, radius_css=0.0).node_id == expected


def _sphere_scene():
    scene = _Scene(
        200, 200, position=(0.0, 0.0, 4.0), focal_point=(0.0, 0.0, 0.0), parallel=False, clipping_range=(1.0, 10.0)
    )
    scene.add(1, _sphere(1.0, 512))
    return scene


@pytest.mark.parametrize(("x", "y"), [(100, 100), (190, 100)], ids=["centre", "rim"])
def test_sphere_hit_projects_to_the_pixel_centre(x, y):
    scene = _sphere_scene()

    hit = scene.pick(x, y, radius_css=0.0)

    assert scene.display(hit.position)[:2] == pytest.approx((x + 0.5, y + 0.5), abs=1e-6)


@pytest.mark.parametrize(
    ("x", "y", "exact_hit"),
    [(100, 100, True), (190, 100, True), (199, 100, False)],
    ids=["centre", "rim", "miss_pass"],
)
def test_geometry_pick_position_lies_on_the_picked_cell(x, y, exact_hit):
    scene = _sphere_scene()
    assert (scene.pick(x, y, radius_css=0.0) is not None) == exact_hit

    hit = scene.pick(x, y)

    cell = vtkGenericCell()
    hit.dataset.GetCell(hit.cell_id, cell)
    closest = [0.0, 0.0, 0.0]
    sub_id = reference(0)
    pcoords = [0.0, 0.0, 0.0]
    dist2 = reference(0.0)
    weights = [0.0] * cell.GetNumberOfPoints()
    cell.EvaluatePosition(hit.position, closest, sub_id, pcoords, dist2, weights)
    assert math.sqrt(dist2.get()) < 1e-9


@pytest.mark.parametrize(
    ("pixel", "centre"),
    [((2, 2), (-0.015, -0.015)), ((9, 9), (-0.001, -0.001))],
    ids=["outer", "inner"],
)
def test_reference_pick_hits_the_front_on_a_shared_edge(pixel, centre):
    """Down -z onto the pole of a resolution-512 sphere, centred, 0.002 units per pixel: a diagonal pixel's centre lies on a meridian edge, and the hit is that centre on the front surface."""
    scene = _Scene(20, 20, position=(0.0, 0.0, 10.0), focal_point=(0.0, 0.0, 0.0), parallel_scale=0.02)
    scene.add(1, _sphere(0.5, 512))

    position = scene.pick(*pixel).position

    assert position[:2] == pytest.approx(centre, abs=1e-9)
    assert position[2] > 0.0


# ---------------------------------------------------------------------------
# Miss pass against a brute-force oracle
# ---------------------------------------------------------------------------


def _scene_stacked_quads():
    scene = _Scene(20, 20, position=(0.0, 0.0, 10.0), focal_point=(0.0, 0.0, 0.0))
    scene.add(1, _quad(-0.6, 0.2, -0.6, 0.2, 0.3))
    scene.add(2, _quad(-0.2, 0.6, -0.4, 0.4, -0.2))
    return scene


def _scene_clipped_quads():
    scene = _Scene(20, 20, position=(0.0, 0.0, 10.0), focal_point=(0.0, 0.0, 0.0))
    scene.add(1, _quad(-0.5, 0.5, -0.5, 0.5, 0.3), clip=((0.1, 0.0, 0.0), (-1.0, 0.0, 0.0)))
    scene.add(2, _quad(0.3, 0.7, -0.5, 0.5, 0.0))
    return scene


def _scene_lines_and_quad():
    scene = _Scene(20, 20, position=(0.0, 0.0, 10.0), focal_point=(0.0, 0.0, 0.0))
    scene.add(1, _quad(-0.8, -0.2, -0.5, 0.5, 0.0))
    lines = _polydata(
        [(0.0, -0.8, 0.2), (0.7, 0.6, 0.2), (0.5, -0.6, 0.1)],
        verts=[(2,)],
        lines=[(0, 1)],
    )
    scene.add(2, lines, line_width=3.0, point_size=4.0)
    return scene


def _scene_spheres():
    scene = _Scene(
        20, 20, position=(0.0, 0.0, 4.0), focal_point=(0.0, 0.0, 0.0), parallel=False, clipping_range=(1.0, 10.0)
    )
    scene.add(1, _sphere(0.5, 32))
    scene.add(2, _sphere(0.3, 32, centre=(0.6, 0.4, -0.5)))
    return scene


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


@pytest.mark.parametrize("radius_px", [1.0, 2.5, 4.0], ids=["r1", "r2.5", "r4"])
@pytest.mark.parametrize("scene_name", list(_SCENES))
def test_miss_pass_matches_brute_force(scene_name, radius_px):
    scene = _SCENES[scene_name]()
    exact = {}
    for y in range(20):
        for x in range(20):
            hit = scene.pick(x, y, radius_css=0.0)
            exact[(x, y)] = None if hit is None else (scene.display(hit.position)[2], _node_cell(hit))
    misses = [pixel for pixel, found in exact.items() if found is None]
    assert misses and len(misses) < 400

    results = [
        (pixel, _node_cell(scene.pick(*pixel, radius_css=radius_px)), _oracle(scene, exact, *pixel, radius_px))
        for pixel in misses
    ]

    assert any(want is not None for _, _, want in results)
    assert [result for result in results if result[1] != result[2]] == []
