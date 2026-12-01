"""
GpuSelectionPicker
==================
Part picking by one hardware-selector actor pass over the miss disc around
the click, on a window that has been drawn.  Cell picking adds a cell pass
over the parts that pass found, and casts the reference picker's exact rays
on the cells the GPU drew; a GPU cell id is a candidate, never the answer.
"""

from __future__ import annotations

import math
import time
from contextlib import contextmanager
from typing import Callable, Iterator, Mapping

import numpy as np
from vtkmodules.util.numpy_support import vtk_to_numpy
from vtkmodules.vtkCommonCore import reference, vtkFloatArray
from vtkmodules.vtkCommonDataModel import vtkDataObject, vtkPolyData, vtkPolygon, vtkSelectionNode
from vtkmodules.vtkRenderingCore import vtkActor, vtkHardwareSelector, vtkRenderer

from ansys.visor.viewer.core.visor_logging import VisorDefaultLogger
from ansys.visor.viewer.vtk.picking.part_cell_hit import PartCellHit
from ansys.visor.viewer.vtk.picking.pick_request import PickRequest
from ansys.visor.viewer.vtk.picking.reference_picker import ReferencePicker
from ansys.visor.viewer.vtk.picking.screen_candidates import (
    DEPTH_EPSILON,
    CandidateRayCaster,
    PickTarget,
    world_to_display_matrix,
)

logger = VisorDefaultLogger(__name__)


@contextmanager
def _only_parts_pickable(renderer: vtkRenderer, parts: Mapping[vtkActor, int]) -> Iterator[None]:
    """Make the parts the only pickable view props of renderer; every prop's flag is restored on exit, however the body ends."""
    props = renderer.GetViewProps()
    saved = [
        (prop, prop.GetPickable())
        for prop in (props.GetItemAsObject(i) for i in range(props.GetNumberOfItems()))
    ]
    try:
        for prop, _ in saved:
            prop.SetPickable(1 if prop in parts else 0)
        yield
    finally:
        for prop, pickable in saved:
            prop.SetPickable(pickable)


class ActorPass:
    """One hardware-selector actor pass over a window rectangle: the part drawn at each pixel and its depth."""

    def __init__(
        self,
        selector: vtkHardwareSelector,
        parts: Mapping[vtkActor, int],
        area: tuple[int, int, int, int],
        depths: vtkFloatArray,
    ) -> None:
        """Hold a captured selector, the parts it drew, its area (x0, y0, x1, y1) and the area's z-buffer, row by row from y0."""
        self._selector = selector
        self._parts = parts
        self._area = area
        self._depths = depths

    @classmethod
    def capture(
        cls, renderer: vtkRenderer, parts: Mapping[vtkActor, int], area: tuple[int, int, int, int]
    ) -> ActorPass | None:
        """Render one selection pass over area (x0, y0, x1, y1) with only the parts pickable, then restore every prop's flag; None when the capture fails."""
        selector = vtkHardwareSelector()
        selector.SetRenderer(renderer)
        selector.SetFieldAssociation(vtkDataObject.FIELD_ASSOCIATION_CELLS)
        selector.SetActorPassOnly(True)
        selector.SetArea(*area)
        with _only_parts_pickable(renderer, parts):
            captured = selector.CaptureBuffers()
        if not captured:
            selector.ClearBuffers()
            return None
        depths = vtkFloatArray()
        renderer.GetRenderWindow().GetZbufferData(*area, depths)
        return cls(selector, parts, area, depths)

    def part_at(self, x: int, y: int) -> tuple[float, int] | None:
        """(depth, node id) of the part drawn at a pixel of the area; None for background."""
        x0, y0, x1, y1 = self._area
        if not (x0 <= x <= x1 and y0 <= y <= y1):
            return None
        selection = self._selector.GenerateSelection(x, y, x, y)
        if selection.GetNumberOfNodes() == 0:
            return None
        node_id = self._parts.get(selection.GetNode(0).GetProperties().Get(vtkSelectionNode.PROP()))
        if node_id is None:
            return None
        return (self._depths.GetValue((y - y0) * (x1 - x0 + 1) + (x - x0)), node_id)

    def parts_drawn(self) -> dict[vtkActor, int]:
        """The parts drawn anywhere in the area (actor → node id)."""
        selection = self._selector.GenerateSelection(*self._area)
        drawn: dict[vtkActor, int] = {}
        for index in range(selection.GetNumberOfNodes()):
            prop = selection.GetNode(index).GetProperties().Get(vtkSelectionNode.PROP())
            node_id = self._parts.get(prop)
            if node_id is not None:
                drawn[prop] = node_id
        return drawn

    def release(self) -> None:
        """Free the selector's buffers."""
        self._selector.ClearBuffers()


ON_CELL_EPSILON: float = 1e-10
"""A point lies on a cell when its distance to the cell is within this fraction of the part's bounds diagonal."""


class CellPass:
    """One hardware-selector cell pass over a window rectangle: the cells each part drew there, and the cell drawn at each pixel."""

    def __init__(
        self, selector: vtkHardwareSelector, parts: Mapping[vtkActor, int], cells: Mapping[vtkActor, np.ndarray]
    ) -> None:
        """Hold a captured selector, the parts it drew and each one's sorted, unique drawn cell ids."""
        self._selector = selector
        self._parts = parts
        self._cells = cells
        self._unverified = False

    @classmethod
    def capture(
        cls, renderer: vtkRenderer, parts: Mapping[vtkActor, int], area: tuple[int, int, int, int]
    ) -> CellPass | None:
        """Render one cell-id selection over area (x0, y0, x1, y1) with only the parts pickable, then restore every prop's flag; None when the capture fails."""
        selector = vtkHardwareSelector()
        selector.SetRenderer(renderer)
        selector.SetFieldAssociation(vtkDataObject.FIELD_ASSOCIATION_CELLS)
        selector.SetActorPassOnly(False)
        selector.SetArea(*area)
        with _only_parts_pickable(renderer, parts):
            captured = selector.CaptureBuffers()
        if not captured:
            selector.ClearBuffers()
            return None
        selection = selector.GenerateSelection(*area)
        found: dict[vtkActor, list[np.ndarray]] = {}
        for index in range(selection.GetNumberOfNodes()):
            node = selection.GetNode(index)
            prop = node.GetProperties().Get(vtkSelectionNode.PROP())
            ids = node.GetSelectionList()
            if prop in parts and ids is not None and ids.GetNumberOfTuples():
                found.setdefault(prop, []).append(vtk_to_numpy(ids).astype(np.int64))
        cells = {actor: np.unique(np.concatenate(chunks)) for actor, chunks in found.items()}
        return cls(selector, parts, cells)

    def targets(self) -> list[PickTarget]:
        """One candidates target per part that drew a cell, on exactly those cells."""
        return [PickTarget.candidates(self._parts[actor], actor, ids) for actor, ids in self._cells.items()]

    @property
    def cell_count(self) -> int:
        """Candidate cells over all parts."""
        return sum(int(ids.size) for ids in self._cells.values())

    @property
    def verified(self) -> bool:
        """False once drawn_hit has found a surface cell drawn at a pixel that the pixel's ray does not meet."""
        return not self._unverified

    def drawn_hit(self, display_to_world: np.ndarray, x: int, y: int) -> PartCellHit | None:
        """The 2D cell drawn at pixel (x, y), where the ray through its centre meets the cell's plane on the cell within ON_CELL_EPSILON; None otherwise, and a 2D cell drawn there that the ray does not meet marks the pass unverified."""
        selection = self._selector.GenerateSelection(x, y, x, y)
        near, far = self._ray(display_to_world, x + 0.5, y + 0.5)
        for index in range(selection.GetNumberOfNodes()):
            node = selection.GetNode(index)
            actor = node.GetProperties().Get(vtkSelectionNode.PROP())
            node_id = self._parts.get(actor)
            ids = node.GetSelectionList()
            if node_id is None or ids is None or ids.GetNumberOfTuples() == 0:
                continue
            dataset = PickTarget.whole_part(node_id, actor).dataset
            cell_id = int(ids.GetValue(0))
            if not self._is_surface_cell(dataset, cell_id):
                continue
            position = self._ray_on_cell(dataset, cell_id, near, far)
            if position is None:
                self._unverified = True
                continue
            return PartCellHit(node_id=node_id, cell_id=cell_id, position=position, dataset=dataset)
        return None

    def release(self) -> None:
        """Free the selector's buffers."""
        self._selector.ClearBuffers()

    @staticmethod
    def _ray(display_to_world: np.ndarray, cx: float, cy: float) -> tuple[np.ndarray, np.ndarray]:
        """World points of a display point on the near (depth 0) and far (depth 1) planes."""
        near = display_to_world @ np.array([cx, cy, 0.0, 1.0])
        far = display_to_world @ np.array([cx, cy, 1.0, 1.0])
        return near[:3] / near[3], far[:3] / far[3]

    @staticmethod
    def _is_surface_cell(dataset: vtkPolyData, cell_id: int) -> bool:
        """True when cell_id names a 2D cell of dataset."""
        return 0 <= cell_id < dataset.GetNumberOfCells() and dataset.GetCell(cell_id).GetCellDimension() == 2

    @staticmethod
    def _ray_on_cell(
        dataset: vtkPolyData, cell_id: int, near: np.ndarray, far: np.ndarray
    ) -> tuple[float, float, float] | None:
        """Where the segment near → far meets the plane of a 2D cell, when that point lies on the cell, edges included, within ON_CELL_EPSILON of the bounds diagonal."""
        cell = dataset.GetCell(cell_id)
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
        limit = ON_CELL_EPSILON * dataset.GetLength()
        if float(distance2) > limit * limit:
            return None
        return (float(point[0]), float(point[1]), float(point[2]))


class GpuSelectionPicker:
    """Picks the parts of a drawn window with one actor pass, and cells with an actor pass, a cell pass and exact rays on the cells drawn."""

    def __init__(self, renderer: vtkRenderer, part_actors: Callable[[], Mapping[vtkActor, int]]) -> None:
        """Pick in renderer, among the part actors (actor → node id) part_actors returns at each pick."""
        self._renderer = renderer
        self._part_actors = part_actors
        self._reference = ReferencePicker(renderer, part_actors)

    def pick_part(self, request: PickRequest) -> int | None:
        """The part at the pixel, else the nearest-depth part of the first disc ring with a hit; None, with a warning, on a window never drawn, or when the capture fails.

        Equal depths, within DEPTH_EPSILON, go to the first pixel in ring
        order.  The pass renders the window once, outside the streamed
        frames; the next streamed frame re-renders before it is read.
        """
        window = self._renderer.GetRenderWindow()
        # A selection pass on a window that has never been drawn aborts the process.
        if window.GetNeverRendered():
            return self._no_pick("part", request, "the window has never been drawn")
        parts = self._visible_parts()
        if not parts:
            return None
        width, height = window.GetSize()
        area = self._capture_area(request, width, height, 0)
        if area is None:
            return None
        start = time.perf_counter()
        actor_pass = ActorPass.capture(self._renderer, parts, area)
        logger.debug(
            "gpu part pick (%d, %d): area %dx%d, capture %.2f ms",
            request.x,
            request.y,
            area[2] - area[0] + 1,
            area[3] - area[1] + 1,
            (time.perf_counter() - start) * 1000.0,
        )
        if actor_pass is None:
            return self._no_pick("part", request, "actor pass capture failed")
        try:
            return self._first_part(actor_pass, request, width, height)
        finally:
            actor_pass.release()

    def pick_cell(self, request: PickRequest) -> PartCellHit | None:
        """Reference order (exact pixel, then first disc ring with a hit, nearest depth) cast on the cells the GPU drew around the pixel; the reference answer on a never-drawn window or a failed capture.

        The actor pass finds the parts drawn over the disc grown by one
        pixel; the cell pass, with only those parts pickable, gives the
        cells they drew there.  Depth is the ray's, not the z-buffer's.
        """
        window = self._renderer.GetRenderWindow()
        # A selection pass on a window that has never been drawn aborts the process.
        if window.GetNeverRendered():
            return self._reference.pick_cell(request)
        parts = self._visible_parts()
        if not parts:
            return None
        width, height = window.GetSize()
        # One pixel beyond the disc, so a GPU id one cell off at the disc edge still reaches the verifier.
        area = self._capture_area(request, width, height, 1)
        if area is None:
            return None
        start = time.perf_counter()
        actor_pass = ActorPass.capture(self._renderer, parts, area)
        if actor_pass is None:
            logger.warning(
                "gpu cell pick (%d, %d): actor pass capture failed; using the reference picker", request.x, request.y
            )
            return self._reference.pick_cell(request)
        try:
            drawn = actor_pass.parts_drawn()
        finally:
            actor_pass.release()
        actor_ms = (time.perf_counter() - start) * 1000.0
        if not drawn:
            return None
        start = time.perf_counter()
        cell_pass = CellPass.capture(self._renderer, drawn, area)
        cell_ms = (time.perf_counter() - start) * 1000.0
        if cell_pass is None:
            logger.warning(
                "gpu cell pick (%d, %d): cell pass capture failed; using the reference picker", request.x, request.y
            )
            return self._reference.pick_cell(request)
        start = time.perf_counter()
        try:
            targets = cell_pass.targets()
            candidates_ms = (time.perf_counter() - start) * 1000.0
            start = time.perf_counter()
            display_to_world = np.linalg.inv(world_to_display_matrix(self._renderer))
            rings = [[(request.x, request.y)], *request.disc_rings(width, height)]
            hit = CandidateRayCaster(targets).first_hit_with_drawn(
                self._renderer, rings, lambda px, py: cell_pass.drawn_hit(display_to_world, px, py)
            )
        finally:
            cell_pass.release()
        verify_ms = (time.perf_counter() - start) * 1000.0
        logger.debug(
            "gpu cell pick (%d, %d): area %dx%d, actor pass %.2f ms, cell pass %.2f ms, %d candidates, "
            "candidates %.2f ms, verify %.2f ms",
            request.x,
            request.y,
            area[2] - area[0] + 1,
            area[3] - area[1] + 1,
            actor_ms,
            cell_ms,
            cell_pass.cell_count,
            candidates_ms,
            verify_ms,
        )
        if not cell_pass.verified:
            logger.debug(
                "gpu cell pick (%d, %d): a drawn cell missed its pixel's ray; reference pick among the parts drawn",
                request.x,
                request.y,
            )
            return self._reference_cell_among(drawn, request)
        return hit

    def _reference_cell_among(self, parts: Mapping[vtkActor, int], request: PickRequest) -> PartCellHit | None:
        """The reference picker's cell hit with only these parts pickable."""
        return ReferencePicker(self._renderer, lambda: parts).pick_cell(request)

    def _visible_parts(self) -> dict[vtkActor, int]:
        """The part actors drawn now: visible and not fully transparent, as the reference picker sees them."""
        return {
            actor: node_id
            for actor, node_id in self._part_actors().items()
            if actor.GetVisibility() and actor.GetProperty().GetOpacity() > 0.0
        }

    @staticmethod
    def _no_pick(kind: str, request: PickRequest, reason: str) -> None:
        """Log a warning that the kind pick at the request pixel made no pick, and why; always None."""
        logger.warning("gpu %s pick (%d, %d): %s; no pick", kind, request.x, request.y, reason)
        return None

    @staticmethod
    def _first_part(actor_pass: ActorPass, request: PickRequest, width: int, height: int) -> int | None:
        """The exact pixel's part, else the nearest-depth part of the first ring with any part."""
        hit = actor_pass.part_at(request.x, request.y)
        if hit is not None:
            return hit[1]
        for ring in request.disc_rings(width, height):
            best: tuple[float, int] | None = None
            for px, py in ring:
                found = actor_pass.part_at(px, py)
                if found is not None and (best is None or found[0] < best[0] - DEPTH_EPSILON):
                    best = found
            if best is not None:
                return best[1]
        return None

    @staticmethod
    def _capture_area(
        request: PickRequest, width: int, height: int, margin: int
    ) -> tuple[int, int, int, int] | None:
        """The pixel rectangle (x0, y0, x1, y1) holding the request pixel and every disc pixel, grown by margin, cut to the window; None when nothing is left."""
        reach = int(math.floor(request.radius_px)) + margin
        x0, x1 = max(0, request.x - reach), min(width - 1, request.x + reach)
        y0, y1 = max(0, request.y - reach), min(height - 1, request.y + reach)
        if x0 > x1 or y0 > y1:
            return None
        return (x0, y0, x1, y1)
