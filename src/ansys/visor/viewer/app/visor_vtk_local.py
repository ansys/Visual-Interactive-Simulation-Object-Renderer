"""
VisorVTKLocal
=============
A :class:`~ansys.visor.viewer.app.visor_vtk.VisorVTK` subclass selected when
``rendering_mode=RenderingMode.CLIENT``.

This implementation uses **VTK-WASM** (via trame-vtklocal / LocalView) for
client-side rendering in the browser.

All lifecycle logic (start/stop, add/remove dataset, save/load state, …) is
inherited from :class:`~ansys.visor.viewer.app.visor_vtk.VisorVTK`.
This class only wires the CLIENT-specific scene and trame app.
"""

from __future__ import annotations

from ansys.visor.viewer.app.trame.local_app import LocalApp
from ansys.visor.viewer.app.visor_vtk import VisorVTK
from ansys.visor.viewer.config import settings
from ansys.visor.viewer.core.visor_logging import VisorDefaultLogger, get_trame_logger
from ansys.visor.viewer.vtk.scene.local_scene import VisorLocalScene

logger = VisorDefaultLogger(__name__)


class VisorVTKLocal(VisorVTK):
    """
    Visor interface for VTK CLIENT mode: browser-side rendering via VTK-WASM.

    All public API is inherited from :class:`VisorVTK`.  Only the rendering
    wiring (scene, trame app) is specific to this class.

    Use ``Visor(rendering_mode=RenderingMode.CLIENT)`` to obtain an instance.
    """

    def _initialize_rendering(self, standalone: bool, trame_log_dir: str | None) -> None:
        """Wire up the CLIENT scene, and LocalApp."""
        dark_mode = self._dark_mode if self._dark_mode is not None else settings.default_dark_mode

        self._scene = VisorLocalScene(
            self.server, dark_mode=dark_mode, schedule=self._server_manager.async_runner.call_soon
        )

        self._trame_app = LocalApp(
            self.server,
            lambda: self._scene.get_scene_details_json(),
            standalone,
            trame_logger=get_trame_logger(trame_log_dir),
            # The scene satisfies LocalApp's LocalSceneMutationApi protocol
            # structurally: the coordinator methods carry exactly the names
            # and signatures the triggers call.
            scene_mutation_api=self._scene,
            get_variable_records_json=self._scene.get_variable_records_json,
            pick_geometry_in_view=self._scene.pick_geometry_in_view,
            pick_part_in_view=self._scene.pick_part_in_view,
        )

    def _post_scene_change_hook(self) -> None:
        """Client mode signals through LocalView.update and set_state; nothing to bump."""

    def _post_data_change_hook(self) -> None:
        """Client mode signals through the data-only LocalView.update the operation already pushed; nothing to bump."""

