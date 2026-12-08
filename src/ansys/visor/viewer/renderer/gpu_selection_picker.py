"""
GpuSelectionPicker
==================
Part picking by one hardware-selector actor pass over the miss disc around
the click, on a window that has been drawn.
"""

from __future__ import annotations

import math
import time
from contextlib import contextmanager
from typing import Callable, Iterator, Mapping

from vtkmodules.vtkCommonCore import vtkFloatArray
from vtkmodules.vtkCommonDataModel import vtkDataObject, vtkSelectionNode
from vtkmodules.vtkRenderingCore import vtkActor, vtkHardwareSelector, vtkRenderer

from ansys.visor.viewer.core.visor_logging import VisorDefaultLogger
from ansys.visor.viewer.vtk.picking.part_cell_hit import PartCellHit
from ansys.visor.viewer.vtk.picking.pick_request import PickRequest
from ansys.visor.viewer.vtk.picking.reference_picker import ReferencePicker
from ansys.visor.viewer.vtk.picking.screen_candidates import DEPTH_EPSILON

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

    def release(self) -> None:
        """Free the selector's buffers."""
        self._selector.ClearBuffers()


class GpuSelectionPicker:
    """Picks the parts of a drawn window with one actor pass; picks cells with the reference picker."""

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
        area = self._capture_area(request, width, height)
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
        """The reference picker's cell hit."""
        return self._reference.pick_cell(request)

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
    def _capture_area(request: PickRequest, width: int, height: int) -> tuple[int, int, int, int] | None:
        """The pixel rectangle (x0, y0, x1, y1) holding the request pixel and every disc pixel, cut to the window; None when nothing is left."""
        reach = int(math.floor(request.radius_px))
        x0, x1 = max(0, request.x - reach), min(width - 1, request.x + reach)
        y0, y1 = max(0, request.y - reach), min(height - 1, request.y + reach)
        if x0 > x1 or y0 > y1:
            return None
        return (x0, y0, x1, y1)
