"""
Tests for the screen-space projection, the candidate prefilter and the pixel-centre caster.
"""

from __future__ import annotations

import numpy as np
import pytest
from vtkmodules.vtkCommonCore import VTK_FLOAT, vtkPoints
from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPlane, vtkPlaneCollection, vtkPolyData
from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper, vtkRenderer, vtkRenderWindow

from ansys.visor.viewer.vtk.picking.screen_candidates import (
    CandidateRayCaster,
    PickTarget,
    candidate_cells,
    world_to_display_matrix,
)


def _renderer(width, height, *, parallel, viewport=(0.0, 0.0, 1.0, 1.0), view_angle=30.0):
    """A never-rendered window of this size and its one renderer, camera at z = 10 looking at the origin, clipping range [1, 19]."""
    window = vtkRenderWindow()
    window.SetOffScreenRendering(1)
    window.SetSize(width, height)
    renderer = vtkRenderer()
    renderer.SetViewport(*viewport)
    window.AddRenderer(renderer)
    camera = renderer.GetActiveCamera()
    camera.SetPosition(0.0, 0.0, 10.0)
    camera.SetFocalPoint(0.0, 0.0, 0.0)
    camera.SetViewUp(0.0, 1.0, 0.0)
    camera.SetParallelProjection(parallel)
    camera.SetParallelScale(1.0)
    camera.SetViewAngle(view_angle)
    camera.SetClippingRange(1.0, 19.0)
    return window, renderer


def _display(world_to_display, point):
    homogeneous = world_to_display @ np.array([*point, 1.0])
    return homogeneous[:3] / homogeneous[3]


@pytest.mark.parametrize(
    ("parallel", "view_angle", "size", "viewport", "world", "expected"),
    [
        (True, 30.0, (200, 100), (0.0, 0.0, 1.0, 1.0), (1.0, 0.5, 0.0), (150.0, 75.0, 0.5)),
        (True, 30.0, (200, 100), (0.0, 0.0, 1.0, 1.0), (-2.0, -1.0, 4.0), (0.0, 0.0, 5.0 / 18.0)),
        (False, 90.0, (100, 100), (0.0, 0.0, 1.0, 1.0), (0.0, 0.0, 0.0), (50.0, 50.0, 0.95)),
        (False, 90.0, (100, 100), (0.0, 0.0, 1.0, 1.0), (5.0, 0.0, 5.0), (100.0, 50.0, 152.0 / 180.0)),
        (True, 30.0, (200, 100), (0.5, 0.0, 1.0, 1.0), (0.0, 0.0, 0.0), (150.0, 50.0, 0.5)),
    ],
    ids=["ortho_point", "ortho_corner", "persp_focal", "persp_edge", "ortho_right_viewport"],
)
def test_world_to_display_matrix(parallel, view_angle, size, viewport, world, expected):
    window, renderer = _renderer(*size, parallel=parallel, viewport=viewport, view_angle=view_angle)

    assert _display(world_to_display_matrix(renderer), world) == pytest.approx(expected, abs=1e-9)


@pytest.mark.parametrize("parallel", [True, False], ids=["ortho", "persp"])
def test_world_to_display_matrix_agrees_with_vtk(parallel):
    window, renderer = _renderer(120, 80, parallel=parallel, viewport=(0.25, 0.1, 0.9, 0.8))
    world = (0.3, -0.2, 1.7)
    renderer.SetWorldPoint(*world, 1.0)
    renderer.WorldToDisplay()

    assert _display(world_to_display_matrix(renderer), world) == pytest.approx(renderer.GetDisplayPoint(), abs=1e-9)


def _polydata(points, verts=(), lines=(), polys=(), strips=()):
    """Polydata with these points and cells; each cell is a tuple of point ids."""
    vtk_points = vtkPoints()
    for point in points:
        vtk_points.InsertNextPoint(*point)
    polydata = vtkPolyData()
    polydata.SetPoints(vtk_points)
    for setter, cells in (
        (polydata.SetVerts, verts),
        (polydata.SetLines, lines),
        (polydata.SetPolys, polys),
        (polydata.SetStrips, strips),
    ):
        array = vtkCellArray()
        for cell in cells:
            array.InsertNextCell(len(cell), cell)
        setter(array)
    return polydata


def test_candidate_cells_keeps_cells_meeting_the_square_in_id_order():
    """At 50 px per unit the square [44, 56]² holds the vertex (id 0) and quad A (id 2), not the line (id 1) or quad B (id 3)."""
    window, renderer = _renderer(100, 100, parallel=True)
    polydata = _polydata(
        [
            (0.0, 0.0, 0.0),
            (0.8, 0.8, 0.0),
            (0.9, 0.9, 0.0),
            (-0.1, -0.1, 0.0),
            (0.1, -0.1, 0.0),
            (0.1, 0.1, 0.0),
            (-0.1, 0.1, 0.0),
            (0.8, -0.1, 0.0),
            (0.9, -0.1, 0.0),
            (0.9, 0.1, 0.0),
            (0.8, 0.1, 0.0),
        ],
        verts=[(0,)],
        lines=[(1, 2)],
        polys=[(3, 4, 5, 6), (7, 8, 9, 10)],
    )

    found = candidate_cells(polydata, world_to_display_matrix(renderer), (44.0, 56.0, 44.0, 56.0))

    assert found.tolist() == [0, 2]


def test_candidate_cells_keeps_a_cell_reaching_behind_the_eye():
    """A triangle far off to the side but with a point behind the camera at z = 10 is always a candidate."""
    window, renderer = _renderer(100, 100, parallel=False)
    polydata = _polydata(
        [(5.0, 5.0, 0.0), (6.0, 5.0, 0.0), (5.0, 5.0, 12.0), (5.0, 6.0, 0.0), (6.0, 6.0, 0.0), (5.0, 6.5, 0.0)],
        polys=[(0, 1, 2), (3, 4, 5)],
    )

    found = candidate_cells(polydata, world_to_display_matrix(renderer), (44.0, 56.0, 44.0, 56.0))

    assert found.tolist() == [0]


def test_candidate_cells_empty_polydata():
    window, renderer = _renderer(100, 100, parallel=True)

    assert candidate_cells(vtkPolyData(), world_to_display_matrix(renderer), (0.0, 1.0, 0.0, 1.0)).size == 0


def test_candidate_cells_keeps_a_cell_spanning_the_square_with_no_point_inside():
    """A thin quad from display x 25 to 75 crosses the square [44, 56]² with every point outside it; the same quad above the square does not."""
    window, renderer = _renderer(100, 100, parallel=True)
    polydata = _polydata(
        [
            (-0.5, -0.01, 0.0),
            (0.5, -0.01, 0.0),
            (0.5, 0.01, 0.0),
            (-0.5, 0.01, 0.0),
            (-0.5, 0.5, 0.0),
            (0.5, 0.5, 0.0),
            (0.5, 0.6, 0.0),
            (-0.5, 0.6, 0.0),
        ],
        polys=[(0, 1, 2, 3), (4, 5, 6, 7)],
    )

    found = candidate_cells(polydata, world_to_display_matrix(renderer), (44.0, 56.0, 44.0, 56.0))

    assert found.tolist() == [0]


def test_candidate_cells_mixed_triangles_and_quads_in_id_order():
    """Polygons of 3 and 4 points: the triangle (id 0) and quad (id 3) at the centre meet the square [44, 56]², the quad (id 1) and triangle (id 2) at display x 90 to 95 do not."""
    window, renderer = _renderer(100, 100, parallel=True)
    polydata = _polydata(
        [
            (-0.1, -0.1, 0.0),
            (0.1, -0.1, 0.0),
            (0.0, 0.1, 0.0),
            (0.8, -0.1, 0.0),
            (0.9, -0.1, 0.0),
            (0.9, 0.1, 0.0),
            (0.8, 0.1, 0.0),
            (-0.05, -0.05, 0.0),
            (0.05, -0.05, 0.0),
            (0.05, 0.05, 0.0),
            (-0.05, 0.05, 0.0),
        ],
        polys=[(0, 1, 2), (3, 4, 5, 6), (3, 4, 5), (7, 8, 9, 10)],
    )

    found = candidate_cells(polydata, world_to_display_matrix(renderer), (44.0, 56.0, 44.0, 56.0))

    assert found.tolist() == [0, 3]


def test_candidate_cells_keeps_a_cell_touching_the_square_edge():
    """The square [50, 60] × [40, 60]: quad 0 ends at display x 50, on the square's left edge, and is kept; quad 1 ends at x 49 and is not."""
    window, renderer = _renderer(100, 100, parallel=True)
    polydata = _polydata(
        [
            (-0.5, -0.1, 0.0),
            (0.0, -0.1, 0.0),
            (0.0, 0.1, 0.0),
            (-0.5, 0.1, 0.0),
            (-0.5, -0.1, 0.0),
            (-0.02, -0.1, 0.0),
            (-0.02, 0.1, 0.0),
            (-0.5, 0.1, 0.0),
        ],
        polys=[(0, 1, 2, 3), (4, 5, 6, 7)],
    )

    found = candidate_cells(polydata, world_to_display_matrix(renderer), (50.0, 60.0, 40.0, 60.0))

    assert found.tolist() == [0]


def _actor(polydata):
    mapper = vtkPolyDataMapper()
    mapper.SetInputData(polydata)
    actor = vtkActor()
    actor.SetMapper(mapper)
    return actor


def _quad_polydata(x0, x1, y0, y1, z):
    return _polydata([(x0, y0, z), (x1, y0, z), (x1, y1, z), (x0, y1, z)], polys=[(0, 1, 2, 3)])


@pytest.mark.parametrize(
    ("rings", "expected"),
    [
        ([[(0, 0)], [(50, 50)]], 50.5),
        ([[(0, 0)], [(51, 50), (50, 50)]], 51.5),
        ([[(0, 0)], [(1, 1)]], None),
    ],
    ids=["second_ring", "first_of_the_ring", "no_ring"],
)
def test_first_hit_returns_the_first_ring_with_a_hit(rings, expected):
    """A quad over display x, y in [25, 75] at 50 px per unit; equal depth within a ring goes to the first pixel."""
    window, renderer = _renderer(100, 100, parallel=True)
    caster = CandidateRayCaster([PickTarget.whole_part(3, _actor(_quad_polydata(-0.5, 0.5, -0.5, 0.5, 0.0)))])

    hit = caster.first_hit(renderer, rings)

    if expected is None:
        assert hit is None
    else:
        assert (hit.node_id, hit.cell_id) == (3, 0)
        assert _display(world_to_display_matrix(renderer), hit.position)[0] == pytest.approx(expected, abs=1e-9)


def test_candidates_target_maps_extracted_cells_to_part_cells():
    """Cell 0 of the extracted actor is part cell 2."""
    polydata = _polydata(
        [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (1.0, 1.0, 0.0), (0.0, 1.0, 0.0)],
        polys=[(0, 1, 2), (0, 2, 3), (0, 1, 3)],
    )
    target = PickTarget.candidates(4, _actor(polydata), np.array([2], dtype=np.int64))

    assert target.part_cell_id(0) == 2


def test_candidates_target_of_every_cell_maps_cells_to_themselves():
    polydata = _polydata([(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (1.0, 1.0, 0.0)], polys=[(0, 1, 2)], lines=[(0, 1)])
    target = PickTarget.candidates(4, _actor(polydata), np.array([0, 1], dtype=np.int64))

    assert [target.part_cell_id(0), target.part_cell_id(1)] == [0, 1]


def test_candidates_target_cells_match_the_part_cells():
    """Part cells 1 (vert), 3 (line), 5 (poly) and 6 (strip) of seven: the target holds just those, in order, on just their eight points, in float32."""
    polydata = _polydata(
        [(float(k), 10.0 + k, 0.5 * k) for k in range(10)],
        verts=[(0,), (1,)],
        lines=[(1, 2), (2, 3)],
        polys=[(3, 4, 5), (5, 6, 7, 8)],
        strips=[(6, 7, 8, 9)],
    )
    actor = _actor(polydata)
    planes = vtkPlaneCollection()
    planes.AddItem(vtkPlane())
    actor.GetMapper().SetClippingPlanes(planes)

    target = PickTarget.candidates(4, actor, np.array([1, 3, 5, 6], dtype=np.int64))

    subset = target.actor.GetMapper().GetInput()
    assert isinstance(target.actor.GetMapper(), vtkPolyDataMapper)
    assert target.actor.GetMapper().GetClippingPlanes() is planes
    assert target.actor.GetProperty() is actor.GetProperty()
    assert target.dataset is polydata
    assert [target.part_cell_id(i) for i in range(4)] == [1, 3, 5, 6]
    assert subset.GetPoints().GetDataType() == VTK_FLOAT
    assert subset.GetNumberOfPoints() == 8
    counts = [subset.GetNumberOfVerts(), subset.GetNumberOfLines(), subset.GetNumberOfPolys(), subset.GetNumberOfStrips()]
    assert counts == [1, 1, 1, 1]
    cell_points = [
        [subset.GetPoint(subset.GetCell(i).GetPointId(j)) for j in range(subset.GetCell(i).GetNumberOfPoints())]
        for i in range(4)
    ]
    assert cell_points == [
        [(1.0, 11.0, 0.5)],
        [(2.0, 12.0, 1.0), (3.0, 13.0, 1.5)],
        [(5.0, 15.0, 2.5), (6.0, 16.0, 3.0), (7.0, 17.0, 3.5), (8.0, 18.0, 4.0)],
        [(6.0, 16.0, 3.0), (7.0, 17.0, 3.5), (8.0, 18.0, 4.0), (9.0, 19.0, 4.5)],
    ]
