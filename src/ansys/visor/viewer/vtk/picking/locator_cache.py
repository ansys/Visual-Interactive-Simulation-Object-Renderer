"""
LocatorCache
============
Per-part cell locators for picking, built one part at a time within a byte
budget estimated from each part's cell count.

A locator is built over the part mapper's input, so its cell ids are the ids
the pick casters use.  It stays fresh while that polydata is the same object
and its points array and four cell arrays are the same objects at the same
modification times; an in-place variable update changes none of them.
"""

from __future__ import annotations

import time

import numpy as np
from vtkmodules.vtkCommonCore import vtkIdList, vtkObject
from vtkmodules.vtkCommonDataModel import vtkPolyData, vtkStaticCellLocator
from vtkmodules.vtkRenderingCore import vtkActor

from ansys.visor.viewer.core.visor_logging import VisorDefaultLogger
from ansys.visor.viewer.vtk.picking.screen_candidates import PickTarget

logger = VisorDefaultLogger(__name__)

LOCATOR_BYTES_PER_CELL: float = 74.0
"""The largest measured vtkStaticCellLocator cost per cell."""


class PartLocator:
    """A vtkStaticCellLocator over one part's mapper input, with the key that says when it is stale."""

    def __init__(self, polydata: vtkPolyData) -> None:
        """Build the locator over polydata and record its key."""
        self._locator = vtkStaticCellLocator()
        self._locator.SetDataSet(polydata)
        self._locator.BuildLocator()
        self._key = self._key_of(polydata)

    @staticmethod
    def _key_of(polydata: vtkPolyData) -> tuple[vtkPolyData, tuple[tuple[vtkObject | None, int], ...]]:
        """The polydata, and (object, MTime) of its points array and its verts, lines, polys and strips arrays.

        The polydata's own MTime is not in the key: it moves whenever its
        point or cell data is modified.
        """
        points = polydata.GetPoints()
        arrays = (
            None if points is None else points.GetData(),
            polydata.GetVerts(),
            polydata.GetLines(),
            polydata.GetPolys(),
            polydata.GetStrips(),
        )
        return polydata, tuple((array, -1 if array is None else array.GetMTime()) for array in arrays)

    def is_fresh_for(self, polydata: vtkPolyData) -> bool:
        """True while the polydata is the same object and its points array and four cell arrays are the same objects at the same MTimes."""
        held_polydata, held_arrays = self._key
        now_polydata, now_arrays = self._key_of(polydata)
        return held_polydata is now_polydata and all(
            held is now and held_time == now_time
            for (held, held_time), (now, now_time) in zip(held_arrays, now_arrays)
        )

    def cells_along(self, near: np.ndarray, far: np.ndarray, tolerance: float) -> np.ndarray:
        """Cell ids whose locator buckets the segment near → far meets, widened by tolerance."""
        ids = vtkIdList()
        self._locator.FindCellsAlongLine(near.tolist(), far.tolist(), tolerance, ids)
        return np.array([ids.GetId(index) for index in range(ids.GetNumberOfIds())], dtype=np.int64)


class LocatorCache:
    """Per-part locators within a byte budget; parts that do not fit stay on the reference picker."""

    def __init__(self, budget_bytes: int) -> None:
        """Hold at most budget_bytes of estimated locator memory."""
        self._budget_bytes = budget_bytes
        self._queued: dict[int, vtkActor] = {}
        self._built: dict[int, tuple[vtkActor, PartLocator, int]] = {}

    def fits(self, cell_count: int) -> bool:
        """used + cell_count × LOCATOR_BYTES_PER_CELL ≤ budget."""
        return self.used_bytes + cell_count * LOCATOR_BYTES_PER_CELL <= self._budget_bytes

    def queue(self, node_id: int, actor: vtkActor) -> None:
        """Queues the part for a build; a no-op if it is already queued or built."""
        if node_id in self._queued or node_id in self._built:
            return
        self._queued[node_id] = actor

    def build_next(self) -> bool:
        """Builds the first queued part that fits, or drops it from the queue if it does not; False when nothing was queued."""
        if not self._queued:
            return False
        node_id = next(iter(self._queued))
        actor = self._queued.pop(node_id)
        polydata = PickTarget.whole_part(node_id, actor).dataset
        cell_count = polydata.GetNumberOfCells()
        if not self.fits(cell_count):
            logger.info(
                "pick locator skipped: node %d, %d cells need %.1f MB, %.1f MB of %.1f MB in use",
                node_id,
                cell_count,
                cell_count * LOCATOR_BYTES_PER_CELL / 1e6,
                self.used_bytes / 1e6,
                self._budget_bytes / 1e6,
            )
            return True
        started = time.perf_counter()
        locator = PartLocator(polydata)
        estimate = int(cell_count * LOCATOR_BYTES_PER_CELL)
        self._built[node_id] = (actor, locator, estimate)
        logger.debug(
            "pick locator built: node %d, %d cells, %.1f MB estimated, %.1f ms",
            node_id,
            cell_count,
            estimate / 1e6,
            (time.perf_counter() - started) * 1000.0,
        )
        return True

    def locator_for(self, node_id: int, polydata: vtkPolyData) -> PartLocator | None:
        """The fresh locator; None if absent; a stale one is dropped and its part re-queued."""
        entry = self._built.get(node_id)
        if entry is None:
            return None
        actor, locator, _ = entry
        if locator.is_fresh_for(polydata):
            return locator
        del self._built[node_id]
        self._queued[node_id] = actor
        logger.debug("pick locator stale: node %d, re-queued", node_id)
        return None

    def drop(self, node_id: int) -> None:
        """Forgets the part's locator and queue entry."""
        self._queued.pop(node_id, None)
        self._built.pop(node_id, None)

    @property
    def has_pending(self) -> bool:
        """True while a part is queued."""
        return bool(self._queued)

    @property
    def used_bytes(self) -> int:
        """Estimated bytes of the built locators."""
        return sum(estimate for _, _, estimate in self._built.values())
