"""
ServerRenderer
==============
:class:`VtkPipelineRenderer` implementation for server-side rendering.

Owns an off-screen VTK pipeline and presents each write by asking a
:class:`FrameRequester` for a streamed frame.  It never calls ``Render()``
itself: every render happens on the streaming path, under the scene lock.
The one exception is a part pick on a drawn window, whose selection pass
renders the window once, under the caller's scene lock; that render is
never streamed, since every streamed frame re-renders before it is read.
Each camera and cross-section plane write also hands the record to a
:class:`ViewRecordPublisher`, since a client of a streamed view has no camera
or plane of its own to read.
While a gesture is under way, every part whose decimated mesh is current
draws it; picks always run on the full meshes.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Callable

# Registers the OpenGL2 factory overrides, so vtkRenderWindow() is a
# concrete off-screen-capable window rather than the abstract base.
import vtkmodules.vtkRenderingOpenGL2  # noqa: F401
from vtkmodules.vtkCommonCore import vtkObject
from vtkmodules.vtkCommonDataModel import vtkDataObject
from vtkmodules.vtkInteractionWidgets import vtkWidgetRepresentation
from vtkmodules.vtkRenderingCore import vtkCamera, vtkRenderWindow

from ansys.visor.viewer.core.visor_logging import VisorDefaultLogger
from ansys.visor.viewer.models.runtime.picking.geometry_pick import GeometryPick
from ansys.visor.viewer.renderer.gpu_selection_picker import GpuSelectionPicker
from ansys.visor.viewer.renderer.pipeline_renderer import VtkPipelineRenderer
from ansys.visor.viewer.renderer.server_level_of_detail import ServerLevelOfDetail
from ansys.visor.viewer.renderer.streamed_protocols import (
    INITIAL_WINDOW_SIZE,
    FrameRequester,
    ViewRecordPublisher,
)
from ansys.visor.viewer.vtk.picking.part_picker import IPartPicker

if TYPE_CHECKING:
    from ansys.visor.viewer.vtk.scene_graph import VisorSceneGraphPartNode

logger = VisorDefaultLogger(__name__)


class ServerRenderer(VtkPipelineRenderer):
    """Off-screen VTK pipeline whose writes are presented by requesting a streamed frame."""

    _background_rgb: tuple[float, float, float]
    _frame_requester: FrameRequester
    _view_record_publisher: ViewRecordPublisher
    _bounding_box_visible: bool
    _level_of_detail: ServerLevelOfDetail
    _arm_lod_warm: Callable[[], None] | None

    def __init__(
        self,
        background_rgb: tuple[float, float, float],
        frame_requester: FrameRequester,
        view_record_publisher: ViewRecordPublisher,
    ) -> None:
        """Build the off-screen pipeline; every write ends in a frame request, every camera or plane write also publishes the record."""
        # All three are read during the base build: the background by
        # _initialize_vtk_renderer, the requester and publisher by any publish hook.
        self._background_rgb = background_rgb
        self._frame_requester = frame_requester
        self._view_record_publisher = view_record_publisher
        self._bounding_box_visible = False
        self._level_of_detail = ServerLevelOfDetail()
        self._arm_lod_warm = None
        super().__init__()
        self._cross_section_widget.link_plane_to_handle()
        self._orientation_widget.animate_off()

    # ------------------------------------------------------------------
    # Server-only surface
    # ------------------------------------------------------------------

    @property
    def render_window(self) -> vtkRenderWindow:
        """The window the RCA capture reads."""
        return self._render_window

    def active_camera(self) -> vtkCamera:
        """The renderer's active camera, which the interactor moves."""
        return self._vtk_renderer.GetActiveCamera()

    @property
    def widget_representations(self) -> tuple[vtkWidgetRepresentation, ...]:
        """The orientation and plane widgets' representations, whose pose and highlight a pointer event can change."""
        return (
            self._orientation_widget.representation,
            self._cross_section_widget.plane_representation,
        )

    def set_viewport_size(self, width: int, height: int) -> None:
        """Resize the window and its interactor to the client canvas in device pixels, and fit the orientation widget to it.

        Requests no frame: the resize path that calls this schedules its own.
        """
        self._render_window_interactor.UpdateSize(width, height)
        self._orientation_widget.fit_to_window(width, height)

    def set_background_rgb(self, background_rgb: tuple[float, float, float]) -> None:
        """Clear to this colour from the next frame.

        Requests no frame: the caller requests one once its other writes are done.
        """
        self._background_rgb = background_rgb
        self._vtk_renderer.SetBackground(background_rgb)

    def record_pipeline_camera(self) -> None:
        """Record the pipeline camera through the ``sync_camera`` step and publish it; requests no frame.

        The step is :meth:`sync_camera`'s without its frame request: the
        caller decides whether the gesture needs a frame.  Takes no lock; the
        caller holds the scene lock.
        """
        self._write_camera(self._read_pipeline_camera())
        self._publish_camera_record()

    def record_cross_section_plane(self) -> None:
        """Record a dragged clip plane through the ``sync_cross_section_plane`` step and publish it; requests no frame.

        Does nothing when no drag step ran since the last call.  Reads the
        clip plane, not the handle: the handle clamps its origin to the widget
        bounds and normalises its normal, so reading it would rewrite a loaded
        plane that no drag touched.  The step is
        :meth:`sync_cross_section_plane`'s without its frame request: the
        caller decides whether the gesture needs a frame.  Takes no lock; the
        caller holds the scene lock.
        """
        if not self._cross_section_widget.take_handle_moved():
            return
        plane = self._cross_section_widget.plane
        self._write_cross_section(list(plane.GetOrigin()), list(plane.GetNormal()))
        self._publish_cross_section_record()

    def enter_interactive_rendering(self) -> None:
        """Draw every part whose LOD is current at LOD until leave; a stale part draws full and arms the warm-up; builds nothing; requests no frame."""
        stale = self._level_of_detail.stale_count
        self._level_of_detail.enter()
        parts = len(self._pipelines)
        logger.debug("server LOD: enter, %d of %d parts at LOD", parts - stale, parts)
        if stale > 0 and self._arm_lod_warm is not None:
            self._arm_lod_warm()

    def leave_interactive_rendering(self) -> None:
        """Draw every part at full detail; requests no frame (the window requests the gesture-end frame)."""
        self._level_of_detail.leave()

    def bind_lod_warm(self, arm: Callable[[], None]) -> None:
        """Bind, once, what a gesture that finds a stale LOD calls; a second bind raises."""
        if self._arm_lod_warm is not None:
            raise RuntimeError("the LOD warm-up arm is already bound")
        self._arm_lod_warm = arm

    def warm_lod(self) -> None:
        """Build every stale LOD; renders nothing; caller holds the scene lock."""
        stale_ids = [
            node_id
            for node_id in self._pipelines
            if not self._level_of_detail.part(node_id).is_current
        ]
        start = time.perf_counter()
        built = self._level_of_detail.build_stale()
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        if built == 0:
            return
        input_cells = sum(
            self._pipelines[node_id].base_algorithm.GetOutput().GetNumberOfCells()
            for node_id in stale_ids
        )
        output_cells = sum(
            self._level_of_detail.part(node_id).decimator.GetOutput().GetNumberOfCells()
            for node_id in stale_ids
        )
        logger.debug(
            "server LOD: built %d parts, %d cells to %d cells in %.0f ms",
            built,
            input_cells,
            output_cells,
            elapsed_ms,
        )

    # ------------------------------------------------------------------
    # IRenderer: node lifecycle
    # ------------------------------------------------------------------

    def register_node(
        self, node: "VisorSceneGraphPartNode", dataset: vtkDataObject
    ) -> None:
        """See VtkPipelineRenderer.register_node; then track the new part's LOD, unbuilt."""
        super().register_node(node, dataset)
        self._level_of_detail.add(node.id, self._pipelines[node.id])

    def deregister_node(self, node_id: int) -> None:
        """Stop tracking the part's LOD, then remove it as VtkPipelineRenderer does."""
        self._level_of_detail.remove(node_id)
        super().deregister_node(node_id)

    # ------------------------------------------------------------------
    # IRenderer: wire contract
    # ------------------------------------------------------------------

    def build_renderer_annotation(self) -> None:
        """None: no client-side handles."""
        return None

    # ------------------------------------------------------------------
    # IRenderer: widget visibility
    # ------------------------------------------------------------------

    def set_cross_section_visibility(self, visible: bool) -> None:
        """Turn the plane widget on or off, then request a frame."""
        if visible:
            self._cross_section_widget.turn_on()
        else:
            self._cross_section_widget.turn_off()
        self._frame_requester.request_frame()

    def set_bounding_box_visibility(self, visible: bool) -> None:
        """Show or hide the outline, then request a frame; remembered for part-count changes."""
        self._bounding_box_visible = visible
        self._apply_bounding_box_visibility()
        self._frame_requester.request_frame()

    def update_bounds(self, bounds: list[float]) -> None:
        """See :meth:`VtkPipelineRenderer.update_bounds`; then publish the plane record, which the first call seeds; requests no frame.

        Publishes after the base call, so the first call publishes the seeded
        record rather than ``None``.
        """
        super().update_bounds(bounds)
        self._publish_cross_section_record()

    def update_actor_count(self, count: int) -> None:
        """Record the part count and re-apply the remembered outline visibility.

        The outline's ``show`` does nothing while the part count is zero, so a
        visibility set before any part exists takes effect only here.
        """
        super().update_actor_count(count)
        self._apply_bounding_box_visibility()

    def _apply_bounding_box_visibility(self) -> None:
        """Hide the outline, then show it if remembered visible; show() is a no-op with no parts."""
        self._bounding_box_widget.hide()
        if self._bounding_box_visible:
            self._bounding_box_widget.show()

    # ------------------------------------------------------------------
    # IRenderer: render
    # ------------------------------------------------------------------

    def render(self) -> None:
        """Request a frame; never renders on the calling thread."""
        self._frame_requester.request_frame()

    def render_without_rebuild(self) -> None:
        """Request a frame; a frame never rebuilds the client frontend."""
        self._frame_requester.request_frame()

    # ------------------------------------------------------------------
    # VtkPipelineRenderer: publish hooks
    # ------------------------------------------------------------------

    def _publish_object(self, vtk_object: vtkObject) -> None:
        """Request a frame showing the written object."""
        self._frame_requester.request_frame()

    def _publish_part_mapper(self, node_id: int) -> None:
        """Re-mirror the part's LOD when it is shown, then request a frame showing the written mapper."""
        self._level_of_detail.refresh(node_id)
        self._frame_requester.request_frame()

    def _publish_camera(self) -> None:
        """Publish the camera record, then request a frame from the written camera."""
        self._publish_camera_record()
        self._frame_requester.request_frame()

    def _publish_camera_record(self) -> None:
        """Hand the camera record to the record publisher; requests no frame."""
        self._view_record_publisher.publish_camera(self.get_camera_state())

    def _publish_cross_section(self) -> None:
        """Publish the plane record, then request a frame showing the written plane."""
        self._publish_cross_section_record()
        self._frame_requester.request_frame()

    def _publish_cross_section_record(self) -> None:
        """Hand the plane record to the record publisher; requests no frame."""
        self._view_record_publisher.publish_cross_section(self.get_cross_section_plane())

    def _present_geometry_highlight(self) -> None:
        """Request a frame showing the written highlight."""
        self._frame_requester.request_frame()

    def _initial_highlight_pixel_scale(self) -> float:
        """1.0 until the first resize; the window then sets the client's ratio."""
        return 1.0

    # ------------------------------------------------------------------
    # VtkPipelineRenderer: picking
    # ------------------------------------------------------------------

    def _window_picker(self) -> IPartPicker:
        """The streamed window's picker: parts and cells by hardware selection, cells verified by exact rays."""
        return GpuSelectionPicker(self._vtk_renderer, self._part_actors)

    def pick_part_at(self, x: int, y: int) -> int | None:
        """See VtkPipelineRenderer.pick_part_at; always on the full meshes."""
        with self._level_of_detail.full_detail():
            return super().pick_part_at(x, y)

    def pick_geometry_at(self, x: int, y: int, mode: str) -> GeometryPick:
        """See VtkPipelineRenderer.pick_geometry_at; always on the full meshes."""
        with self._level_of_detail.full_detail():
            return super().pick_geometry_at(x, y, mode)

    # ------------------------------------------------------------------
    # VtkPipelineRenderer: backend hooks
    # ------------------------------------------------------------------

    @property
    def background_rgb(self) -> tuple[float, float, float]:
        """The colour the window clears to."""
        return self._background_rgb

    def _initialize_render_window(self) -> vtkRenderWindow:
        render_window = vtkRenderWindow()
        render_window.SetOffScreenRendering(1)
        render_window.ShowWindowOff()
        render_window.SetMultiSamples(0)
        render_window.SetSize(*INITIAL_WINDOW_SIZE)
        render_window.AddRenderer(self._vtk_renderer)
        return render_window

    def _prepare_widgets(self) -> None:
        """Stop the interactor from rendering, before any widget is turned on."""
        self._render_window_interactor.EnableRenderOff()


