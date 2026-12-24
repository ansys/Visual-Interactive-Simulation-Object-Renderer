"""
IdleWarmUp
==========
Runs a warm-up callback once a streamed scene has been quiet.

:meth:`IdleWarmUp.arm` schedules the warm :data:`WARM_IDLE_S` later on the
server loop; a later arm supersedes an earlier one.  When the latest arm
fires, the warm runs holding the scene lock, provided the lock is free and the
window is idle.  A busy lock or window arms again.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from ansys.visor.viewer.app.trame.server_loop_bridge import ServerLoopBridge
    from ansys.visor.viewer.renderer.gl_context_lock import SceneLock
    from ansys.visor.viewer.renderer.server_window import VisorRcaWindow

WARM_IDLE_S: float = 0.5
"""Quiet time after the last arm before the warm runs."""


class IdleWarmUp:
    """Runs warm WARM_IDLE_S after the last arm, when the scene lock is free and the window idle; else waits again."""

    _bridge: ServerLoopBridge
    _lock: SceneLock
    _window: VisorRcaWindow
    _warm: Callable[[], None]
    _generation: int

    def __init__(
        self,
        bridge: ServerLoopBridge,
        lock: SceneLock,
        window: VisorRcaWindow,
        warm: Callable[[], None],
    ) -> None:
        """Hold the four collaborators; arms nothing."""
        self._bridge = bridge
        self._lock = lock
        self._window = window
        self._warm = warm
        self._generation = 0

    def arm(self) -> None:
        """Run warm after WARM_IDLE_S, superseding any earlier arm; safe from any thread."""
        self._generation += 1
        generation = self._generation
        self._bridge.call_later(WARM_IDLE_S, lambda: self._fire(generation))

    def _fire(self, generation: int) -> None:
        """Run warm holding the lock when this is the latest arm, the lock is free and the window idle; else arm again."""
        if generation != self._generation:
            return
        if not self._lock.acquire(blocking=False):
            self.arm()
            return
        try:
            if not self._window.is_idle:
                self.arm()
                return
            self._warm()
        finally:
            self._lock.release()
