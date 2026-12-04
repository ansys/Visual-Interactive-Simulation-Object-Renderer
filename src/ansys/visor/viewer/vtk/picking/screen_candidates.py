"""
Screen candidates
=================
Projection of part cells to display coordinates, the screen-space prefilter
for the miss disc, and the pixel-centre caster both pick passes share.

A 2D cell is hit at a pixel centre when a tolerance-0 ray through that centre
meets it, or when the ray meets the plane of a polygon on the polygon, edges
included, so a ray along an edge shared by two cells still hits.  A 1D or 0D
cell is hit when the centre lies within half the part's drawn line width or
point size of the projected cell.  Every hit is ordered by display depth, and
a hit on the clipped side of a clipping plane is no hit.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Sequence

import numpy as np
from vtkmodules.util.numpy_support import numpy_to_vtk, numpy_to_vtkIdTypeArray, vtk_to_numpy
from vtkmodules.vtkCommonCore import reference, vtkPoints
from vtkmodules.vtkCommonDataModel import vtkCell, vtkCellArray, vtkPolyData, vtkPolygon, vtkQuad, vtkTriangle
from vtkmodules.vtkRenderingCore import vtkActor, vtkCellPicker, vtkPolyDataMapper, vtkRenderer

from ansys.visor.viewer.vtk.picking.part_cell_hit import PartCellHit

DEPTH_EPSILON: float = 1e-9
"""Display depths closer than this are equal, so the hit met first in ring order wins."""

ON_CELL_EPSILON: float = 1e-10
"""A point lies on a cell when its distance to the cell is within this fraction of the part's bounds diagonal."""


def world_to_display_matrix(renderer: vtkRenderer) -> np.ndarray:
    """4×4 homogeneous world → display matrix of renderer's window: x, y in device px (pixel i spans [i, i+1)), z depth in [0, 1]."""
    camera = renderer.GetActiveCamera()
    composite = camera.GetCompositeProjectionTransformMatrix(renderer.GetTiledAspectRatio(), -1.0, 1.0)
    world_to_ndc = np.array([[composite.GetElement(i, j) for j in range(4)] for i in range(4)])
    width, height = renderer.GetRenderWindow().GetSize()
    vx0, vy0, vx1, vy1 = renderer.GetViewport()
    sx = (vx1 - vx0) * width / 2.0
    sy = (vy1 - vy0) * height / 2.0
    ndc_to_display = np.array(
        [
            [sx, 0.0, 0.0, vx0 * width + sx],
            [0.0, sy, 0.0, vy0 * height + sy],
            [0.0, 0.0, 0.5, 0.5],
            [0.0, 0.0, 0.0, 1.0],
        ]
    )
    return ndc_to_display @ world_to_ndc


def _homogeneous_display(points: np.ndarray, world_to_display: np.ndarray) -> np.ndarray:
    """(N, 4) homogeneous display coordinates of (N, 3) world points."""
    return points @ world_to_display[:, :3].T + world_to_display[:, 3]


def _points(polydata: vtkPolyData) -> np.ndarray:
    """(N, 3) float64 world points of polydata; empty when it has none."""
    points = polydata.GetPoints()
    if points is None:
        return np.empty((0, 3))
    return vtk_to_numpy(points.GetData()).astype(np.float64, copy=False)


def _cell_arrays(polydata: vtkPolyData) -> tuple[vtkCellArray, vtkCellArray, vtkCellArray, vtkCellArray]:
    """The four cell arrays in vtkPolyData cell-id order: verts, lines, polys, strips."""
    return (polydata.GetVerts(), polydata.GetLines(), polydata.GetPolys(), polydata.GetStrips())


def display_ray(display_to_world: np.ndarray, cx: float, cy: float) -> tuple[np.ndarray, np.ndarray]:
    """World points of a display point on the near (depth 0) and far (depth 1) planes."""
    near = display_to_world @ np.array([cx, cy, 0.0, 1.0])
    far = display_to_world @ np.array([cx, cy, 1.0, 1.0])
    return near[:3] / near[3], far[:3] / far[3]


def _display_depth(position: Sequence[float], world_to_display: np.ndarray) -> float:
    """Display depth of a world point."""
    homogeneous = world_to_display @ np.array([position[0], position[1], position[2], 1.0])
    return float(homogeneous[2] / homogeneous[3])


def _clipping_planes(actor: vtkActor) -> list[tuple[np.ndarray, np.ndarray]]:
    """(origin, normal) of each clipping plane on the actor's mapper."""
    planes = actor.GetMapper().GetClippingPlanes()
    if planes is None:
        return []
    return [
        (np.array(planes.GetItem(i).GetOrigin()), np.array(planes.GetItem(i).GetNormal()))
        for i in range(planes.GetNumberOfItems())
    ]


def _kept_by_planes(world: np.ndarray, planes: Sequence[tuple[np.ndarray, np.ndarray]]) -> np.ndarray:
    """True where a world point (rows of an (N, 3) array) lies on the kept side of every clipping plane."""
    kept = np.ones(len(world), dtype=bool)
    for origin, normal in planes:
        kept &= (world - origin) @ normal >= 0.0
    return kept


def _offsets_connectivity(cells: vtkCellArray) -> tuple[np.ndarray, np.ndarray]:
    """The cell array's offsets (n + 1) and connectivity as int64 arrays."""
    offsets = vtk_to_numpy(cells.GetOffsetsArray()).astype(np.int64, copy=False)
    connectivity = vtk_to_numpy(cells.GetConnectivityArray()).astype(np.int64, copy=False)
    return offsets, connectivity


def _cell_point_ids(cells: vtkCellArray, local_ids: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(point count of each chosen cell, their point ids in cell order) as int64, slicing the raw arrays before any cast."""
    if local_ids.size == 0:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int64)
    offsets = vtk_to_numpy(cells.GetOffsetsArray())
    connectivity = vtk_to_numpy(cells.GetConnectivityArray())
    starts = offsets[local_ids].astype(np.int64)
    lengths = offsets[local_ids + 1].astype(np.int64) - starts
    within = np.arange(lengths.sum()) - np.repeat(np.cumsum(lengths) - lengths, lengths)
    return lengths, connectivity[np.repeat(starts, lengths) + within].astype(np.int64)


def _projected_xy(points: np.ndarray, world_to_display: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(display x, display y, ahead of the eye) of (N, 3) world points; x and y are meaningless where not ahead."""
    homogeneous = _homogeneous_display(points, world_to_display)
    w = homogeneous[:, 3]
    ahead = w > 0.0
    safe_w = np.where(ahead, w, 1.0)
    return homogeneous[:, 0] / safe_w, homogeneous[:, 1] / safe_w, ahead


def _outcodes(
    xs: np.ndarray, ys: np.ndarray, ahead: np.ndarray, square: tuple[float, float, float, float]
) -> np.ndarray:
    """Per point, a uint8 with one bit for each side of the square (x0, x1, y0, y1) the point lies strictly beyond; 0 for a point at or behind the eye."""
    x0, x1, y0, y1 = square
    codes = (xs < x0).view(np.uint8)
    codes = codes | ((xs > x1).view(np.uint8) << 1)
    codes |= (ys < y0).view(np.uint8) << 2
    codes |= (ys > y1).view(np.uint8) << 3
    codes[~ahead] = 0
    return codes


def _cells_meeting(cells: vtkCellArray, codes: np.ndarray) -> np.ndarray:
    """Local ids of the array's cells whose projected bbox meets the square: no side has every point of the cell beyond it.  A point at or behind the eye has code 0, so its cells are always kept."""
    count = cells.GetNumberOfCells()
    if not count:
        return np.empty(0, dtype=np.int64)
    size = cells.IsHomogeneous()
    if size > 0:
        # Every cell has size points: AND the codes column by column, with no per-cell reduction.
        connectivity = vtk_to_numpy(cells.GetConnectivityArray()).reshape(count, size)
        beyond = codes[connectivity[:, 0]]
        for column in range(1, size):
            beyond &= codes[connectivity[:, column]]
        return np.flatnonzero(beyond == 0)
    offsets, connectivity = _offsets_connectivity(cells)
    starts = offsets[:-1]
    filled = np.flatnonzero(offsets[1:] > starts)
    if not filled.size:
        return np.empty(0, dtype=np.int64)
    beyond = np.bitwise_and.reduceat(codes[connectivity], starts[filled])
    return filled[beyond == 0]


def candidate_cells(
    polydata: vtkPolyData, world_to_display: np.ndarray, square: tuple[float, float, float, float]
) -> np.ndarray:
    """Ids of cells whose projected bbox meets the square, in vtkPolyData id order (verts, lines, polys, strips); a cell with a point at or behind the eye is always a candidate."""
    xs, ys, ahead = _projected_xy(_points(polydata), world_to_display)
    codes = _outcodes(xs, ys, ahead, square)
    found: list[np.ndarray] = []
    first_id = 0
    for cells in _cell_arrays(polydata):
        found.append(first_id + _cells_meeting(cells, codes))
        first_id += cells.GetNumberOfCells()
    return np.concatenate(found)


def line_candidate_cells(
    polydata: vtkPolyData, world_to_display: np.ndarray, square: tuple[float, float, float, float]
) -> np.ndarray:
    """The verts and lines among candidate_cells' ids, projecting only the points those cells use."""
    verts, lines = polydata.GetVerts(), polydata.GetLines()
    if verts.GetNumberOfCells() + lines.GetNumberOfCells() == 0:
        return np.empty(0, dtype=np.int64)
    points = _points(polydata)
    used = np.unique(np.concatenate([_offsets_connectivity(cells)[1] for cells in (verts, lines)]))
    xs = np.zeros(len(points))
    ys = np.zeros(len(points))
    ahead = np.ones(len(points), dtype=bool)
    xs[used], ys[used], ahead[used] = _projected_xy(points[used], world_to_display)
    codes = _outcodes(xs, ys, ahead, square)
    return np.concatenate(
        (
            _cells_meeting(verts, codes),
            verts.GetNumberOfCells() + _cells_meeting(lines, codes),
        )
    )


def bounds_meet_square(
    polydata: vtkPolyData, world_to_display: np.ndarray, square: tuple[float, float, float, float]
) -> bool:
    """True when the polydata has cells and its projected bounding box meets the square, or a bounds corner is at or behind the eye.

    Every cell candidate_cells keeps lies within the bounds, so a part for
    which this is False has no candidate in the square.
    """
    if not polydata.GetNumberOfCells():
        return False
    x_min, x_max, y_min, y_max, z_min, z_max = polydata.GetBounds()
    corners = np.array([(x, y, z) for x in (x_min, x_max) for y in (y_min, y_max) for z in (z_min, z_max)])
    xs, ys, ahead = _projected_xy(corners, world_to_display)
    if not ahead.all():
        return True
    x0, x1, y0, y1 = square
    return bool(xs.max() >= x0 and xs.min() <= x1 and ys.max() >= y0 and ys.min() <= y1)


@dataclass(frozen=True, eq=False)
class PickTarget:
    """An actor rays are cast on, standing for one part: the part's node id and mapper input, and the part cell id of each of the actor's cells."""

    node_id: int
    dataset: vtkPolyData
    actor: vtkActor
    part_cell_ids: np.ndarray | None

    @classmethod
    def whole_part(cls, node_id: int, actor: vtkActor) -> "PickTarget":
        """The part's own actor and every cell; no extraction."""
        return cls(node_id, cls._mapper_input(actor), actor, None)

    @classmethod
    def candidates(cls, node_id: int, actor: vtkActor, cell_ids: np.ndarray) -> "PickTarget":
        """A temporary actor on polydata of only the cells cell_ids (sorted and unique) and their points, sharing the part's property and the mapper's clipping planes."""
        dataset = cls._mapper_input(actor)
        cell_ids = np.asarray(cell_ids, dtype=np.int64)
        chosen: list[tuple[np.ndarray, np.ndarray]] = []
        first = 0
        for cells in _cell_arrays(dataset):
            count = cells.GetNumberOfCells()
            local = cell_ids[(cell_ids >= first) & (cell_ids < first + count)] - first
            chosen.append(_cell_point_ids(cells, local))
            first += count
        point_ids = np.unique(np.concatenate([ids for _, ids in chosen]))
        subset = vtkPolyData()
        points = vtkPoints()
        if dataset.GetPoints() is not None and point_ids.size:
            # Fancy indexing copies only the chosen points and keeps their dtype.
            points.SetData(numpy_to_vtk(vtk_to_numpy(dataset.GetPoints().GetData())[point_ids], deep=True))
        subset.SetPoints(points)
        cell_arrays = []
        for lengths, ids in chosen:
            array = vtkCellArray()
            offsets = np.concatenate(([0], np.cumsum(lengths))).astype(np.int64)
            array.SetData(
                numpy_to_vtkIdTypeArray(offsets, deep=True),
                numpy_to_vtkIdTypeArray(np.searchsorted(point_ids, ids).astype(np.int64), deep=True),
            )
            cell_arrays.append(array)
        subset.SetVerts(cell_arrays[0])
        subset.SetLines(cell_arrays[1])
        subset.SetPolys(cell_arrays[2])
        subset.SetStrips(cell_arrays[3])
        mapper = vtkPolyDataMapper()
        mapper.SetInputData(subset)
        planes = actor.GetMapper().GetClippingPlanes()
        if planes is not None:
            mapper.SetClippingPlanes(planes)
        temporary = vtkActor()
        temporary.SetMapper(mapper)
        temporary.SetProperty(actor.GetProperty())
        return cls(node_id, dataset, temporary, cell_ids)

    @staticmethod
    def _mapper_input(actor: vtkActor) -> vtkPolyData:
        """The part mapper's input, brought up to date."""
        mapper = actor.GetMapper()
        mapper.Update()
        return mapper.GetInputDataObject(0, 0)

    def part_cell_id(self, actor_cell_id: int) -> int:
        """The part cell id of a cell of this target's actor."""
        if self.part_cell_ids is None:
            return int(actor_cell_id)
        return int(self.part_cell_ids[actor_cell_id])

    def line_cell_ids(self) -> np.ndarray:
        """Part cell ids of this target's 1D and 0D cells (verts and lines come first in vtkPolyData id order)."""
        bound = self.dataset.GetNumberOfVerts() + self.dataset.GetNumberOfLines()
        if self.part_cell_ids is None:
            return np.arange(bound, dtype=np.int64)
        return self.part_cell_ids[self.part_cell_ids < bound]

    def line_margin_px(self) -> float:
        """Half the part's drawn line width or point size when it has 1D or 0D cells, else 0."""
        if self.dataset.GetNumberOfVerts() + self.dataset.GetNumberOfLines() == 0:
            return 0.0
        prop = self.actor.GetProperty()
        return max(prop.GetLineWidth(), prop.GetPointSize()) / 2.0


class ProjectedLineCells:
    """A target's 1D and 0D cells in display coordinates, under the clipping planes they are drawn with."""

    def __init__(self, target: PickTarget, world_to_display: np.ndarray) -> None:
        """Project the target's vertices and line segments once, for any number of pixel centres."""
        dataset = target.dataset
        prop = target.actor.GetProperty()
        self._half_line = prop.GetLineWidth() / 2.0
        self._half_point = prop.GetPointSize() / 2.0
        self._planes = _clipping_planes(target.actor)
        points = _points(dataset)
        ids = target.line_cell_ids()
        n_verts = dataset.GetNumberOfVerts()

        vert_ids = ids[ids < n_verts]
        self._vertex_cells, vertex_points = self._cell_points(dataset.GetVerts(), vert_ids, vert_ids)
        self._vertex_world = points[vertex_points]
        self._vertex_display = _homogeneous_display(self._vertex_world, world_to_display)

        line_ids = ids[ids >= n_verts]
        self._segment_cells, first, second = self._cell_segments(dataset.GetLines(), line_ids - n_verts, line_ids)
        self._segment_a = points[first]
        self._segment_b = points[second]
        self._display_a = _homogeneous_display(self._segment_a, world_to_display)
        self._display_b = _homogeneous_display(self._segment_b, world_to_display)

    @staticmethod
    def _cell_points(cells: vtkCellArray, local_ids: np.ndarray, part_ids: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """(part cell id, point id) of every point of the chosen cells."""
        if local_ids.size == 0:
            return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int64)
        offsets, connectivity = _offsets_connectivity(cells)
        starts = offsets[local_ids]
        lengths = offsets[local_ids + 1] - starts
        within = np.arange(lengths.sum()) - np.repeat(np.cumsum(lengths) - lengths, lengths)
        return np.repeat(part_ids, lengths), connectivity[np.repeat(starts, lengths) + within]

    @staticmethod
    def _cell_segments(
        cells: vtkCellArray, local_ids: np.ndarray, part_ids: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """(part cell id, first point id, second point id) of every segment of the chosen polylines."""
        if local_ids.size == 0:
            empty = np.empty(0, dtype=np.int64)
            return empty, empty, empty
        offsets, connectivity = _offsets_connectivity(cells)
        starts = offsets[local_ids]
        segments = np.maximum(offsets[local_ids + 1] - starts - 1, 0)
        within = np.arange(segments.sum()) - np.repeat(np.cumsum(segments) - segments, segments)
        first = np.repeat(starts, segments) + within
        return np.repeat(part_ids, segments), connectivity[first], connectivity[first + 1]

    def _drawn(self, world: np.ndarray, depth: np.ndarray) -> np.ndarray:
        """True where a world point lies on the kept side of every clipping plane and inside the depth range."""
        return (depth >= 0.0) & (depth <= 1.0) & _kept_by_planes(world, self._planes)

    def nearest_at(self, centre: tuple[float, float]) -> tuple[int, tuple[float, float, float], float] | None:
        """(part cell id, world position, depth) of the nearest unclipped 1D/0D cell within half its drawn width of centre."""
        c = np.array(centre)
        cell_ids: list[np.ndarray] = []
        positions: list[np.ndarray] = []
        depths: list[np.ndarray] = []

        if self._vertex_cells.size:
            w = self._vertex_display[:, 3]
            ahead = w > 0.0
            safe_w = np.where(ahead, w, 1.0)
            xy = self._vertex_display[:, :2] / safe_w[:, None]
            depth = self._vertex_display[:, 2] / safe_w
            near = ahead & (np.linalg.norm(xy - c, axis=1) <= self._half_point)
            near &= self._drawn(self._vertex_world, depth)
            cell_ids.append(self._vertex_cells[near])
            positions.append(self._vertex_world[near])
            depths.append(depth[near])

        if self._segment_cells.size:
            wa = self._display_a[:, 3]
            wb = self._display_b[:, 3]
            ahead = (wa > 0.0) & (wb > 0.0)
            safe_a = np.where(ahead, wa, 1.0)
            safe_b = np.where(ahead, wb, 1.0)
            pa = self._display_a[:, :2] / safe_a[:, None]
            pb = self._display_b[:, :2] / safe_b[:, None]
            span = pb - pa
            length2 = np.einsum("ij,ij->i", span, span)
            s = np.where(
                length2 > 0.0, np.einsum("ij,ij->i", c - pa, span) / np.where(length2 > 0.0, length2, 1.0), 0.0
            )
            s = np.clip(s, 0.0, 1.0)
            closest = pa + s[:, None] * span
            near = ahead & (np.linalg.norm(closest - c, axis=1) <= self._half_line)
            # Screen-linear s to world-linear t, so the point is the perspective-correct one.
            t = s * safe_a / ((1.0 - s) * safe_b + s * safe_a)
            world = self._segment_a + t[:, None] * (self._segment_b - self._segment_a)
            homogeneous = self._display_a + t[:, None] * (self._display_b - self._display_a)
            depth = homogeneous[:, 2] / np.where(ahead, homogeneous[:, 3], 1.0)
            near &= self._drawn(world, depth)
            cell_ids.append(self._segment_cells[near])
            positions.append(world[near])
            depths.append(depth[near])

        if not cell_ids:
            return None
        all_depths = np.concatenate(depths)
        if all_depths.size == 0:
            return None
        best = int(np.argmin(all_depths))
        position = np.concatenate(positions)[best]
        return (
            int(np.concatenate(cell_ids)[best]),
            (float(position[0]), float(position[1]), float(position[2])),
            float(all_depths[best]),
        )


class ProjectedSurfaceCells:
    """A target's polygon cells with their display bounding boxes, for the edge-inclusive ray test at pixel centres."""

    BOX_MARGIN_PX: float = 0.5
    """A polygon is tested at a pixel centre within this many px of its projected bounding box."""

    def __init__(self, target: PickTarget, world_to_display: np.ndarray) -> None:
        """Project the points of the target's polygons once (indexing raw arrays, no whole-part copy)."""
        dataset = target.dataset
        first = dataset.GetNumberOfVerts() + dataset.GetNumberOfLines()
        bound = first + dataset.GetNumberOfPolys()
        if target.part_cell_ids is None:
            ids = np.arange(first, bound, dtype=np.int64)
        else:
            ids = target.part_cell_ids[(target.part_cell_ids >= first) & (target.part_cell_ids < bound)]
        self._world_to_display = world_to_display
        self._diagonal = dataset.GetLength()
        self._planes = _clipping_planes(target.actor)
        self._cell_ids = np.empty(0, dtype=np.int64)
        if ids.size == 0:
            return
        lengths, point_ids = _cell_point_ids(dataset.GetPolys(), ids - first)
        filled = lengths > 0
        ids, lengths = ids[filled], lengths[filled]
        if ids.size == 0:
            return
        begin = np.cumsum(lengths) - lengths
        world = vtk_to_numpy(dataset.GetPoints().GetData())[point_ids].astype(np.float64)
        homogeneous = _homogeneous_display(world, world_to_display)
        w = homogeneous[:, 3]
        ahead = w > 0.0
        safe_w = np.where(ahead, w, 1.0)
        xs = homogeneous[:, 0] / safe_w
        ys = homogeneous[:, 1] / safe_w
        behind = ~np.logical_and.reduceat(ahead, begin)
        self._x0 = np.where(behind, -np.inf, np.minimum.reduceat(xs, begin))
        self._x1 = np.where(behind, np.inf, np.maximum.reduceat(xs, begin))
        self._y0 = np.where(behind, -np.inf, np.minimum.reduceat(ys, begin))
        self._y1 = np.where(behind, np.inf, np.maximum.reduceat(ys, begin))
        self._cell_ids = ids
        self._begin = begin
        self._lengths = lengths
        self._world = world

    @property
    def size(self) -> int:
        """Number of polygons tested."""
        return int(self._cell_ids.size)

    def nearest_at(
        self, centre: tuple[float, float], near: np.ndarray, far: np.ndarray
    ) -> tuple[int, tuple[float, float, float], float] | None:
        """(part cell id, world position, depth) of the nearest unclipped polygon that the ray near → far meets on the cell, edges included, within ON_CELL_EPSILON × the part's bounds diagonal."""
        if self._cell_ids.size == 0:
            return None
        cx, cy = centre
        margin = self.BOX_MARGIN_PX
        boxed = np.flatnonzero(
            (self._x0 <= cx + margin) & (self._x1 >= cx - margin) & (self._y0 <= cy + margin) & (self._y1 >= cy - margin)
        )
        best: tuple[int, tuple[float, float, float], float] | None = None
        for index in boxed:
            begin = int(self._begin[index])
            points = self._world[begin : begin + int(self._lengths[index])]
            position = self.ray_on_cell(self._cell_of(points), self._diagonal, near, far)
            if position is None or not _kept_by_planes(np.array([position]), self._planes)[0]:
                continue
            depth = _display_depth(position, self._world_to_display)
            if best is None or depth < best[2]:
                best = (int(self._cell_ids[index]), position, depth)
        return best

    @staticmethod
    def ray_on_cell(
        cell: vtkCell, diagonal: float, near: np.ndarray, far: np.ndarray
    ) -> tuple[float, float, float] | None:
        """Where near → far meets the cell's plane, when that point is on the cell within ON_CELL_EPSILON × diagonal."""
        normal = [0.0, 0.0, 0.0]
        vtkPolygon.ComputeNormal(cell.GetPoints(), normal)
        n = np.array(normal)
        direction = far - near
        denominator = float(n @ direction)
        if denominator == 0.0:
            return None
        first = np.array(cell.GetPoints().GetPoint(0))
        t = float(n @ (first - near)) / denominator
        if not 0.0 <= t <= 1.0:
            return None
        point = near + t * direction
        closest = [0.0, 0.0, 0.0]
        sub_id = reference(0)
        pcoords = [0.0, 0.0, 0.0]
        distance2 = reference(0.0)
        weights = [0.0] * cell.GetNumberOfPoints()
        if cell.EvaluatePosition(point.tolist(), closest, sub_id, pcoords, distance2, weights) < 0:
            return None
        limit = ON_CELL_EPSILON * diagonal
        if float(distance2) > limit * limit:
            return None
        return (float(point[0]), float(point[1]), float(point[2]))

    @staticmethod
    def _cell_of(points: np.ndarray) -> vtkCell:
        """The cell vtkPolyData would give these polygon points: a triangle, a quad, or a polygon."""
        count = len(points)
        cell = vtkTriangle() if count == 3 else vtkQuad() if count == 4 else vtkPolygon()
        cell.GetPointIds().SetNumberOfIds(count)
        cell.GetPoints().SetNumberOfPoints(count)
        for index, point in enumerate(points):
            cell.GetPointIds().SetId(index, index)
            cell.GetPoints().SetPoint(index, float(point[0]), float(point[1]), float(point[2]))
        return cell


class CandidateRayCaster:
    """Nearest hit at pixel centres among targets: a tolerance-0 ray and the edge-inclusive plane test on 2D cells, the half-width rule on 1D/0D cells, ordered by display depth."""

    def __init__(self, targets: Sequence[PickTarget]) -> None:
        """Cast on these targets; their actors need not be in the renderer picked through."""
        self._targets = list(targets)

    def first_hit(self, renderer: vtkRenderer, rings: Sequence[Sequence[tuple[int, int]]]) -> PartCellHit | None:
        """The nearest-depth hit of the first ring with any hit."""
        return self.first_hit_with_drawn(renderer, rings, self._nothing_drawn)

    def first_hit_with_drawn(
        self,
        renderer: vtkRenderer,
        rings: Sequence[Sequence[tuple[int, int]]],
        drawn_hit: Callable[[int, int], PartCellHit | None],
    ) -> PartCellHit | None:
        """As first_hit, with drawn_hit's answer at each pixel no ray or plane test hit competing by depth with the other pixels' hits."""
        if not self._targets:
            return None
        world_to_display = world_to_display_matrix(renderer)
        display_to_world = np.linalg.inv(world_to_display)
        picker = vtkCellPicker()
        picker.SetTolerance(0.0)
        picker.InitializePickList()
        by_actor: dict[vtkActor, PickTarget] = {}
        for target in self._targets:
            picker.AddPickList(target.actor)
            by_actor[target.actor] = target
        picker.PickFromListOn()
        line_cells = [
            (target, ProjectedLineCells(target, world_to_display))
            for target in self._targets
            if target.line_cell_ids().size
        ]
        surface_cells = [
            (target, projected)
            for target, projected in ((target, ProjectedSurfaceCells(target, world_to_display)) for target in self._targets)
            if projected.size
        ]

        for ring in rings:
            best: tuple[float, PartCellHit] | None = None
            for px, py in ring:
                cx, cy = px + 0.5, py + 0.5
                ray_hit = False
                if picker.Pick(cx, cy, 0.0, renderer):
                    target = by_actor.get(picker.GetActor())
                    if target is not None:
                        ray_hit = True
                        position = tuple(picker.GetPickPosition())
                        depth = self._depth(position, world_to_display)
                        if best is None or depth < best[0] - DEPTH_EPSILON:
                            best = (
                                depth,
                                PartCellHit(
                                    node_id=target.node_id,
                                    cell_id=target.part_cell_id(picker.GetCellId()),
                                    position=position,
                                    dataset=target.dataset,
                                ),
                            )
                if surface_cells:
                    near, far = display_ray(display_to_world, cx, cy)
                    for target, projected in surface_cells:
                        found = projected.nearest_at((cx, cy), near, far)
                        if found is None:
                            continue
                        ray_hit = True
                        cell_id, position, depth = found
                        if best is None or depth < best[0] - DEPTH_EPSILON:
                            best = (
                                depth,
                                PartCellHit(
                                    node_id=target.node_id, cell_id=cell_id, position=position, dataset=target.dataset
                                ),
                            )
                drawn = None if ray_hit else drawn_hit(px, py)
                if drawn is not None:
                    depth = self._depth(drawn.position, world_to_display)
                    if best is None or depth < best[0] - DEPTH_EPSILON:
                        best = (depth, drawn)
                for target, projected in line_cells:
                    found = projected.nearest_at((cx, cy))
                    if found is None:
                        continue
                    cell_id, position, depth = found
                    if best is None or depth < best[0] - DEPTH_EPSILON:
                        best = (
                            depth,
                            PartCellHit(
                                node_id=target.node_id, cell_id=cell_id, position=position, dataset=target.dataset
                            ),
                        )
            if best is not None:
                return best[1]
        return None

    @staticmethod
    def _nothing_drawn(x: int, y: int) -> PartCellHit | None:
        """No drawn hit at any pixel."""
        return None

    @staticmethod
    def _depth(position: Sequence[float], world_to_display: np.ndarray) -> float:
        """Display depth of a world point."""
        return _display_depth(position, world_to_display)
