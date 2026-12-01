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

    The cells whose projected bounds meet the square holding the disc of
    radius_px are prefiltered once.  Rays are cast on them at the pixel centre
    first, then at each pixel centre of the disc, ring by ring nearest first;
    the nearest-depth hit of the first ring with any hit is returned.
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
        return self._disc_hit(parts, request)

    def _visible_parts(self) -> dict[vtkActor, int]:
        """The part actors drawn now: visible and not fully transparent."""
        return {
            actor: node_id
            for actor, node_id in self._part_actors().items()
            if actor.GetVisibility() and actor.GetProperty().GetOpacity() > 0.0
        }

    def _disc_hit(self, parts: Mapping[vtkActor, int], request: PickRequest) -> PartCellHit | None:
        """The exact-pixel hit, else the first-ring nearest hit over the disc, cast on prefiltered candidate cells only."""
        width, height = self._renderer.GetRenderWindow().GetSize()
        rings = [[(request.x, request.y)], *request.disc_rings(width, height)]
        world_to_display = world_to_display_matrix(self._renderer)
        targets = []
        for actor, node_id in parts.items():
            whole = PickTarget.whole_part(node_id, actor)
            cell_ids = candidate_cells(whole.dataset, world_to_display, request.disc_square(whole.line_margin_px()))
            if cell_ids.size:
                targets.append(PickTarget.candidates(node_id, actor, cell_ids))
        return CandidateRayCaster(targets).first_hit(self._renderer, rings)
