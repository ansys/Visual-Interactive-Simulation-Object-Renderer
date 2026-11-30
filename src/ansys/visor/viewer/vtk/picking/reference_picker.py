"""
ReferencePicker
===============
The CPU reference picker: the exact pixel first, then the nearest part in the
miss disc around it.
"""

from __future__ import annotations

from typing import Callable, Mapping

from vtkmodules.vtkRenderingCore import vtkActor, vtkRenderer

from ansys.visor.viewer.vtk.picking.part_cell_hit import PartCellHit
from ansys.visor.viewer.vtk.picking.pick_request import PickRequest
from ansys.visor.viewer.vtk.picking.screen_candidates import (
    CandidateRayCaster,
    PickTarget,
    candidate_cells,
    world_to_display_matrix,
)


class ReferencePicker:
    """
    Picks the visible parts of one renderer at a PickRequest.

    The exact pass casts at the pixel centre on every visible part.  On a miss,
    the miss pass casts at each pixel centre of the disc of radius_px, ring by
    ring nearest first, on the cells whose projected bounds meet the disc, and
    returns the nearest-depth hit of the first ring with any hit.
    """

    def __init__(self, renderer: vtkRenderer, part_actors: Callable[[], Mapping[vtkActor, int]]) -> None:
        """Pick in renderer, among the part actors (actor → node id) part_actors returns at each pick."""
        self._renderer = renderer
        self._part_actors = part_actors

    def pick_part(self, request: PickRequest) -> int | None:
        """The node id of pick_cell's hit; None on a miss."""
        hit = self.pick_cell(request)
        return None if hit is None else hit.node_id

    def pick_cell(self, request: PickRequest) -> PartCellHit | None:
        """The exact-pixel hit, else the miss-disc hit; None when both miss."""
        parts = self._visible_parts()
        if not parts:
            return None
        hit = self._exact_hit(parts, request)
        if hit is not None:
            return hit
        return self._miss_hit(parts, request)

    def _visible_parts(self) -> dict[vtkActor, int]:
        """The part actors drawn now: visible and not fully transparent."""
        return {
            actor: node_id
            for actor, node_id in self._part_actors().items()
            if actor.GetVisibility() and actor.GetProperty().GetOpacity() > 0.0
        }

    def _exact_hit(self, parts: Mapping[vtkActor, int], request: PickRequest) -> PartCellHit | None:
        """The nearest hit at the request's own pixel centre."""
        targets = [PickTarget.whole_part(node_id, actor) for actor, node_id in parts.items()]
        return CandidateRayCaster(targets).first_hit(self._renderer, [[(request.x, request.y)]])

    def _miss_hit(self, parts: Mapping[vtkActor, int], request: PickRequest) -> PartCellHit | None:
        """The first-ring nearest hit over the disc, cast on prefiltered candidate cells only."""
        width, height = self._renderer.GetRenderWindow().GetSize()
        rings = request.disc_rings(width, height)
        if not rings:
            return None
        world_to_display = world_to_display_matrix(self._renderer)
        targets = []
        for actor, node_id in parts.items():
            whole = PickTarget.whole_part(node_id, actor)
            cell_ids = candidate_cells(whole.dataset, world_to_display, request.disc_square(whole.line_margin_px()))
            if cell_ids.size:
                targets.append(PickTarget.candidates(node_id, actor, cell_ids))
        return CandidateRayCaster(targets).first_hit(self._renderer, rings)
