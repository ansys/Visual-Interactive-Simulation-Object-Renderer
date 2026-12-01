"""
LocatorPicker
=============
ReferencePicker semantics with each located part's ray candidates taken from
its cell locator instead of the whole-part screen prefilter.

The exact pixel is cast first, on the cells along its ray; only on a miss are
the disc rings cast, on the cells along every disc pixel's ray.  The first
ring with any hit wins either way, so the answer is the reference's.  A part's
1D and 0D cells are hit by projected half-width, not by a ray, so they are
prefiltered on screen over their own points only.  A located part whose
projected bounds miss the disc square has no candidate there and is skipped.
"""

from __future__ import annotations

import time
from typing import Sequence

import numpy as np
from vtkmodules.vtkRenderingCore import vtkActor

from ansys.visor.viewer.core.visor_logging import VisorDefaultLogger
from ansys.visor.viewer.vtk.picking.locator_cache import LocatorCache, PartLocator
from ansys.visor.viewer.vtk.picking.part_cell_hit import PartCellHit
from ansys.visor.viewer.vtk.picking.pick_request import PickRequest
from ansys.visor.viewer.vtk.picking.reference_picker import ReferencePicker
from ansys.visor.viewer.vtk.picking.screen_candidates import (
    ON_CELL_EPSILON,
    CandidateRayCaster,
    PickTarget,
    bounds_meet_square,
    display_ray,
    line_candidate_cells,
    world_to_display_matrix,
)

logger = VisorDefaultLogger(__name__)


class LocatorPicker:
    """ReferencePicker semantics; parts with a fresh locator take their ray candidates from it, the rest from the reference prefilter."""

    def __init__(self, reference: ReferencePicker, cache: LocatorCache) -> None:
        """Pick with reference's renderer and parts; cache supplies each part's locator."""
        self._reference = reference
        self._cache = cache

    def pick_part(self, request: PickRequest) -> int | None:
        """The node id of pick_cell's hit; None on a miss."""
        hit = self.pick_cell(request)
        return None if hit is None else hit.node_id

    def pick_cell(self, request: PickRequest) -> PartCellHit | None:
        """The exact-pixel hit, else the first-ring nearest hit over the disc; reference.pick_cell when no part is located."""
        started = time.perf_counter()
        parts = self._reference.visible_parts()
        located: dict[vtkActor, tuple[PickTarget, PartLocator]] = {}
        for actor, node_id in parts.items():
            whole = PickTarget.whole_part(node_id, actor)
            locator = self._cache.locator_for(node_id, whole.dataset)
            if locator is not None:
                located[actor] = (whole, locator)
        if not located:
            return self._reference.pick_cell(request)

        renderer = self._reference.renderer
        world_to_display = world_to_display_matrix(renderer)
        display_to_world = np.linalg.inv(world_to_display)
        prefiltered = [
            target
            for target in (
                self._reference.prefiltered_target(node_id, actor, request, world_to_display)
                for actor, node_id in parts.items()
                if actor not in located
            )
            if target is not None
        ]
        squares = [(whole, locator, request.disc_square(whole.line_margin_px())) for whole, locator in located.values()]
        in_square = [entry for entry in squares if bounds_meet_square(entry[0].dataset, world_to_display, entry[2])]
        rings = self._reference.rings(request)

        hit = None
        candidates = 0
        stage = 0
        for stage, cast in enumerate([rings[:1], rings[1:]], start=1):
            if not cast:
                break
            rays = [display_ray(display_to_world, px + 0.5, py + 0.5) for ring in cast for px, py in ring]
            targets = [
                target
                for target in (
                    self._located_target(whole, locator, rays, world_to_display, square)
                    for whole, locator, square in in_square
                )
                if target is not None
            ]
            candidates += sum(int(target.part_cell_ids.size) for target in targets)
            hit = CandidateRayCaster([*targets, *prefiltered]).first_hit(renderer, cast)
            if hit is not None:
                break
        logger.debug(
            "locator pick (%d, %d): located %d, in square %d, prefiltered %d, candidates %d, stage %d, %.1f ms",
            request.x,
            request.y,
            len(located),
            len(in_square),
            len(parts) - len(located),
            candidates,
            stage,
            (time.perf_counter() - started) * 1000.0,
        )
        return hit

    @staticmethod
    def _located_target(
        whole: PickTarget,
        locator: PartLocator,
        rays: Sequence[tuple[np.ndarray, np.ndarray]],
        world_to_display: np.ndarray,
        square: tuple[float, float, float, float],
    ) -> PickTarget | None:
        """A candidate target of the part's cells along the rays plus its 1D/0D cells in the square; None if empty."""
        tolerance = ON_CELL_EPSILON * whole.dataset.GetLength()
        found = [locator.cells_along(near, far, tolerance) for near, far in rays]
        found.append(line_candidate_cells(whole.dataset, world_to_display, square))
        cell_ids = np.unique(np.concatenate(found))
        return PickTarget.candidates(whole.node_id, whole.actor, cell_ids) if cell_ids.size else None
