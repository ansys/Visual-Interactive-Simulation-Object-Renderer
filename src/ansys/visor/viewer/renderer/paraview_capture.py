"""
ParaviewCapture
===============
trame-rca capture over a ParaView view's client-side render window.

The base area renders the raw window before each capture.  Drawing through
the renderer instead renders the view proxy, so pvserver renders and
composites the frame the window then holds.  The renderer makes the writes
held back until the frame first, and renders interactively or still as it
was last told.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from trame_rca.rca import VtkRemoteControlledArea

if TYPE_CHECKING:
    from collections.abc import Callable

    from vtkmodules.vtkRenderingCore import vtkRenderWindow


class ParaviewCapture(VtkRemoteControlledArea):
    """trame-rca area over the view's client-side render window that renders through ParaView."""

    def __init__(self, render_window: vtkRenderWindow, draw_frame: Callable[[], None]) -> None:
        """Capture render_window; draw_frame renders the view so pvserver renders the frame."""
        super().__init__(render_window)
        self._draw_frame = draw_frame

    def _render(self) -> None:
        """Draw the frame through draw_frame, timed as trame-rca's render."""
        with self._timer_render:
            self._draw_frame()
