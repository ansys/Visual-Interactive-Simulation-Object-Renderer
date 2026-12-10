"""
IPartPicker
===========
The backend-neutral picking seam: a part, or a part cell, under a pick request.
"""

from __future__ import annotations

from typing import Protocol

from ansys.visor.viewer.vtk.picking.part_cell_hit import PartCellHit
from ansys.visor.viewer.vtk.picking.pick_request import PickRequest


class IPartPicker(Protocol):
    """Backend-neutral picker; owns no window, so a PARAVIEW backend can implement it later."""

    def pick_part(self, request: PickRequest) -> int | None:
        """The node id of the part hit at the exact pixel, else the nearest in the miss disc; None on a miss."""

    def pick_cell(self, request: PickRequest) -> PartCellHit | None:
        """The part cell hit in the same order as pick_part; the hit position lies on the cell."""
