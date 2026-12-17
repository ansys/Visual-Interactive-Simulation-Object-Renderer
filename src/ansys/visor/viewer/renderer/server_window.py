"""
VisorRcaWindow
==============
trame-rca remote-controlled area over an :class:`RcaRenderTarget`.

trame-rca's scheduler reads :attr:`VisorRcaWindow.img_cols_rows` on the event
loop thread, and its resize and interaction RPCs arrive on the same thread.
Every VTK touch here (resize, interaction, ``Render()`` and read-back) happens
only while holding the scene lock, taken without blocking.  When another thread
holds the lock, the window returns the last frame (or a background placeholder
before the first), asks for a retry, and keeps the deferred size and events for
the next frame that gets the lock.

An interaction event is forwarded when it arrives if the lock is free, between
two reads of the view parameters; the window asks for a frame only when they
differ, or at the end of a gesture during which they did.  A frame that
forwards queued events makes the same comparison, so a gesture's change is
remembered whichever path forwarded it.  trame-rca's own
render after every event is turned off, so a still click renders nothing.

A forwarded batch that ends a gesture (a button release or a wheel step) has
the renderer record and publish the pipeline camera, and record a dragged
cross-section plane, once, in the same locked section, after the batch.

A wheel event whose ``spinY`` sums several steps is forwarded as one unit step
per whole step, so each step zooms.

The first forwarded batch of a gesture that changes the view parameters, and
does not end the gesture, has the renderer enter interactive rendering; the
batch that ends the gesture has it leave, before the frame that batch is
captured in.  A wheel batch ends its gesture, so it never enters.
"""

from __future__ import annotations

from typing import Callable

import numpy as np
from numpy.typing import NDArray
from trame_rca.rca.protocol import RemoteControlledAreaProtocol

from ansys.visor.viewer.renderer.gl_context_lock import SceneLock
from ansys.visor.viewer.renderer.streamed_protocols import INITIAL_WINDOW_SIZE, RcaRenderTarget
from ansys.visor.viewer.renderer.view_parameter_reader import ViewParameterReader

GESTURE_END_EVENT_TYPES: frozenset[str] = frozenset(
    {"LeftButtonRelease", "MiddleButtonRelease", "RightButtonRelease", "MouseWheel"}
)
"""Forwarded event types after which a gesture's camera change is complete.

trame-rca drops a release with no matching press before it reaches the window,
so each gesture forwards one release.
"""


def unit_wheel_steps(event: dict) -> list[dict]:
    """One MouseWheel per whole step of spinY, each spinY ±1 at the event's position; any other event, or a single step, unchanged."""
    if event["type"] != "MouseWheel" or abs(event.get("spinY", 0)) < 2:
        return [event]
    sign = 1 if event["spinY"] > 0 else -1
    return [{**event, "spinY": sign} for _ in range(round(abs(event["spinY"])))]


class VisorRcaWindow:
    """trame-rca area over an RcaRenderTarget that touches VTK only while holding the scene lock."""

    _capture: RemoteControlledAreaProtocol
    _renderer: RcaRenderTarget
    _vtk_lock: SceneLock
    _reschedule: Callable[[], None]
    _request_frame: Callable[[], None]
    _view_parameter_reader: ViewParameterReader
    _pending_size: tuple[int, int] | None
    _last_size: tuple[int, int]
    _pixel_scale_source: Callable[[], float] | None
    _pending_events: list[dict]
    _gesture_changed: bool
    _interactive: bool
    _last_frame: tuple[NDArray, int, int] | None

    def __init__(
        self,
        capture: RemoteControlledAreaProtocol,
        renderer: RcaRenderTarget,
        vtk_lock: SceneLock,
        reschedule: Callable[[], None],
        request_frame: Callable[[], None],
        view_parameter_reader: ViewParameterReader,
    ) -> None:
        """All six required."""
        self._capture = capture
        self._renderer = renderer
        self._vtk_lock = vtk_lock
        self._reschedule = reschedule
        self._request_frame = request_frame
        self._view_parameter_reader = view_parameter_reader
        self._pending_size = None
        self._last_size = INITIAL_WINDOW_SIZE
        self._pixel_scale_source = None
        self._pending_events = []
        self._gesture_changed = False
        self._interactive = False
        self._last_frame = None

    def bind_pixel_scale(self, source: Callable[[], float]) -> None:
        """Bind, once, the read of the client's device pixels per CSS pixel; a second bind raises."""
        if self._pixel_scale_source is not None:
            raise RuntimeError("the pixel scale source is already bound")
        self._pixel_scale_source = source

    def _read_pixel_scale(self) -> float:
        """The bound source's current value; raises when nothing is bound."""
        if self._pixel_scale_source is None:
            raise RuntimeError("the pixel scale is read before bind_pixel_scale")
        return self._pixel_scale_source()

    @property
    def img_cols_rows(self) -> tuple[NDArray, int, int]:
        """Render and capture under the lock; when another thread holds it, return the last frame and reschedule."""
        if not self._vtk_lock.acquire(blocking=False):
            self._reschedule()
            if self._last_frame is not None:
                return self._last_frame
            return self._placeholder()
        try:
            if self._pending_events:
                self._apply_deferred_and_compare()
            else:
                self._apply_deferred()
            frame = self._capture.img_cols_rows
            self._last_frame = frame
            return frame
        finally:
            self._vtk_lock.release()

    def process_resize_event(self, width: int, height: int) -> None:
        """Record the size; the last size recorded is applied under the lock at the next frame."""
        self._pending_size = (width, height)
        self._last_size = (width, height)

    @property
    def is_idle(self) -> bool:
        """True when no event or size waits to be applied and no gesture is rendering interactively."""
        return not self._pending_events and self._pending_size is None and not self._interactive

    def process_interaction_event(self, event: dict) -> None:
        """Queue the event and, when the lock is free, forward the queue now and request a frame only when the view changed; when it is busy, ask for a retry frame, which forwards it."""
        self._pending_events.append(event)
        if not self._vtk_lock.acquire(blocking=False):
            self._reschedule()
            return
        try:
            if self._apply_deferred_and_compare():
                self._request_frame()
        finally:
            self._vtk_lock.release()

    def _apply_deferred_and_compare(self) -> bool:
        """Read the view parameters, apply deferred work, read them again, then enter or leave interactive rendering; True when they differ, or at a gesture end after a changed batch; caller holds the lock."""
        ends_gesture = any(event["type"] in GESTURE_END_EVENT_TYPES for event in self._pending_events)
        before = self._view_parameter_reader.read()
        self._apply_deferred()
        changed = self._view_parameter_reader.read().differs_from(before)
        self._track_interactive_rendering(changed, ends_gesture)
        needs_frame = changed or (ends_gesture and self._gesture_changed)
        self._gesture_changed = (self._gesture_changed or changed) and not ends_gesture
        return needs_frame

    def _track_interactive_rendering(self, changed: bool, ends_gesture: bool) -> None:
        """Enter interactive rendering at the first view change of a gesture and leave it at the gesture end; caller holds the lock."""
        if ends_gesture:
            if self._interactive:
                self._renderer.leave_interactive_rendering()
                self._interactive = False
        elif changed and not self._interactive:
            self._renderer.enter_interactive_rendering()
            self._interactive = True

    def _apply_deferred(self) -> None:
        """Apply the last size, forward queued events in order with summed wheel steps as unit steps, then record a gesture end once if any forwarded event ends one; caller holds the lock."""
        if self._pending_size is not None:
            self._renderer.set_viewport_size(*self._pending_size)
            self._renderer.set_pixel_scale(self._read_pixel_scale())
            self._pending_size = None
        events, self._pending_events = self._pending_events, []
        for event in events:
            for step in unit_wheel_steps(event):
                self._capture.process_interaction_event(step)
        if any(event["type"] in GESTURE_END_EVENT_TYPES for event in events):
            self._record_gesture_end()

    def _record_gesture_end(self) -> None:
        """Record and publish what a finished gesture changed; caller holds the lock."""
        self._renderer.record_pipeline_camera()
        self._renderer.record_cross_section_plane()

    def _placeholder(self) -> tuple[NDArray, int, int]:
        """A frame of the renderer's background at the last recorded size, (300, 300) before any."""
        cols, rows = self._last_size
        rgb = tuple(round(c * 255) for c in self._renderer.background_rgb)
        return np.full((rows, cols, 3), rgb, dtype=np.uint8), cols, rows

