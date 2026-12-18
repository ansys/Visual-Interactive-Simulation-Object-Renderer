"""
VisorLocalRenderer
==================
:class:`VtkPipelineRenderer` implementation for the wasm / :class:`LocalView`
backend.

Owns the LocalView and its object manager, and publishes each written VTK
object by re-serializing it into the state the wasm client fetches.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from trame_server import Server
from trame_vtklocal.widgets.vtklocal import LocalView
from vtkmodules.vtkCommonCore import vtkObject
from vtkmodules.vtkCommonDataModel import vtkDataObject
from vtkmodules.vtkRenderingCore import (
    vtkPropPicker,
    vtkRenderer,
    vtkRenderWindow,
)
from vtkmodules.vtkSerializationManager import vtkObjectManager

from ansys.visor.viewer.config import settings
from ansys.visor.viewer.core.perf_timer import PerfTimer
from ansys.visor.viewer.core.visor_colors import VisorColors
from ansys.visor.viewer.core.visor_logging import VisorDefaultLogger
from ansys.visor.viewer.models.runtime.vtk.renderer_annotation import (
    WasmNodeHandles,
    WasmRendererAnnotation,
    WasmWidgetHandles,
)
from ansys.visor.viewer.renderer.pipeline_renderer import VtkPipelineRenderer
from ansys.visor.viewer.vtk.picking.locator_cache import LocatorCache
from ansys.visor.viewer.vtk.picking.locator_picker import LocatorPicker
from ansys.visor.viewer.vtk.picking.part_picker import IPartPicker
from ansys.visor.viewer.vtk.picking.reference_picker import ReferencePicker
from ansys.visor.viewer.vtk.widgets.visor_bounding_box import VisorBoundingBox
from ansys.visor.viewer.vtk.widgets.visor_cross_section import VisorCrossSectionWidget
from ansys.visor.viewer.vtk.widgets.visor_orientation import VisorOrientationWidget

if TYPE_CHECKING:
    from ansys.visor.viewer.vtk.scene_graph import VisorSceneGraphPartNode

logger = VisorDefaultLogger(__name__)

DATA_ONLY_UPDATE_OPTION: str = "dataOnly"
"""``LocalView.update`` option the client reads to update its objects without rebuilding its frontend."""


class VisorLocalRenderer(VtkPipelineRenderer):
    """IRenderer backend that owns the local wasm / LocalView VTK pipeline."""

    _server: Server
    _local_view: LocalView
    _object_manager: vtkObjectManager
    _locators: LocatorCache

    def __init__(self, server: Server):
        """Build the full local-mode VTK infrastructure and seed wasm state."""
        self._server = server
        self._locators = LocatorCache(settings.pick_locator_budget_bytes)
        super().__init__()

        # Wasm state seeding: the ids and names the client reads to bind to
        # this render window, renderer, interactor and picker.
        self._server.state["wasm_ids"] = {
            "renderWindowId": self._local_view.get_wasm_id(self._render_window),
            "rendererId": self._local_view.get_wasm_id(self._vtk_renderer),
            "interactorId": self._local_view.register_vtk_object(self._render_window_interactor),
            "pickerId": self._local_view.register_vtk_object(vtkPropPicker()),
        }
        self._server.state["wasm_ref_name"] = self._local_view.ref_name
        self._server.state["perf_logging"] = settings.perf_logging


    # ------------------------------------------------------------------
    # Node lifecycle and pick locators
    # ------------------------------------------------------------------

    def register_node(self, node: "VisorSceneGraphPartNode", dataset: vtkDataObject) -> None:
        """See :meth:`IRenderer.register_node`; a newly registered part is queued for a pick locator."""
        if node.id in self._pipelines:
            return
        super().register_node(node, dataset)
        self._locators.queue(node.id, self._pipelines[node.id].actor)

    def deregister_node(self, node_id: int) -> None:
        """See :meth:`IRenderer.deregister_node`; the part's pick locator is dropped."""
        super().deregister_node(node_id)
        self._locators.drop(node_id)

    def build_next_locator(self) -> bool:
        """Build the next queued part's pick locator, or skip it if it does not fit the budget; False when none was queued."""
        return self._locators.build_next()

    @property
    def has_pending_locators(self) -> bool:
        """True while a part waits for its pick locator."""
        return self._locators.has_pending

    def _view_picker(self, renderer: vtkRenderer) -> IPartPicker:
        """The locator picker for a view renderer; parts without a fresh locator are picked as the reference picks them."""
        return LocatorPicker(ReferencePicker(renderer, self._part_actors), self._locators)

    # ------------------------------------------------------------------
    # IRenderer: wire contract
    # ------------------------------------------------------------------

    def build_renderer_annotation(self) -> WasmRendererAnnotation:
        """See :meth:`IRenderer.build_renderer_annotation`.

        Per-node handles are stamped with ``object_manager.GetId`` on the
        registered pipeline's own objects -- not a re-keyed or re-indexed id
        space.
        """
        get_id = self._object_manager.GetId
        nodes = {
            str(node_id): WasmNodeHandles(
                actor_id=get_id(pipe.actor),
                property_id=get_id(pipe.actor.GetProperty()),
                mapper_id=get_id(pipe.mapper),
            )
            for node_id, pipe in self._pipelines.items()
        }
        widgets = WasmWidgetHandles(
            orientation_widget_id=self._orientation_widget.widget_wasm_id,
            cross_section_plane_id=self._cross_section_widget.plane_wasm_id,
            cross_section_plane_widget_id=self._cross_section_widget.plane_widget_wasm_id,
            cross_section_plane_representation_id=(
                self._cross_section_widget.plane_representation_wasm_id
            ),
            bounding_box_algorithm_id=self._bounding_box_widget.box_algorithm_wasm_id,
            bounding_box_outline_actor_id=self._bounding_box_widget.outline_wasm_actor_id,
            bounding_box_axes_actor_id=self._bounding_box_widget.axes_wasm_actor_id,
        )
        return WasmRendererAnnotation(nodes=nodes, widgets=widgets)

    # ------------------------------------------------------------------
    # VtkPipelineRenderer: publish hooks
    # ------------------------------------------------------------------

    def _publish_part_mapper(self, node_id: int) -> None:
        """Make the state served to the client current for one part's mapper.

        A mapper write without this leaves the served cache holding the old
        content under a new version number, so the next client fetch gets the
        pre-write range.  **Serialize only; do not notify.**  An unknown
        *node_id* is a logged no-op.

        Names the mapper's id alone, derived with ``GetId`` on the object as
        :meth:`_publish_camera` derives the camera's; the id lookup
        and the unregistered-object skip are :meth:`_publish_object`'s.
        """
        pipe = self._pipelines.get(node_id)
        if pipe is None:
            logger.debug(
                "_publish_part_mapper: no pipeline for node %s; skipping.", node_id
            )
            return
        self._publish_object(pipe.mapper)

    def _publish_object(self, vtk_object: vtkObject) -> None:
        """Re-serialize one VTK object into the state served to the client.

        ``vtklocal`` advertises each object's modification time off the live
        object but serves its content from a serialization cache, so a write
        without this publishes a new version number against the old content.
        **Serialize only; do not notify.**

        An id of ``0`` is one the store has never held (the ROOT sentinel);
        naming it degrades to an error-logged no-op in VTK, so it is skipped
        here with a debug line and the next full serialization carries the
        object.
        """
        object_id = self._object_manager.GetId(vtk_object)
        if object_id == 0:
            logger.debug(
                "_publish_object: %s is not registered yet; skipping.",
                vtk_object.GetClassName(),
            )
            return
        self._object_manager.UpdateStateFromObject(object_id)

    def _publish_camera(self) -> None:
        """Make the state served to the client current for the camera.

        ``vtklocal`` advertises each object's modification time off the live
        VTK object but serves state out of a serialization cache, so a write
        to the pipeline camera without this call publishes a new
        version number against the old content: the client fetches the
        pre-write camera and applies it over the one just installed.

        ``UpdateStateFromObject`` re-serializes the single already-registered
        id it is given and commits its dependency edges again; a mid-tree node
        re-serialized on its own stays reachable from its parent, so naming
        one id is safe.  It is narrower than ``UpdateStatesFromObjects``,
        which serializes from the roots it is given and registers objects the
        store has not seen: an id the store has never held answers ``GetId``
        ``0``, the ROOT sentinel, and the call degrades to an error-logged
        no-op.

        No ``js_call``: that lives in ``LocalView.update``, so this
        serialises without re-opening the rebuild race
        ``_push_runtime_state`` refuses.
        """
        self._object_manager.UpdateStateFromObject(
            self._object_manager.GetId(self._vtk_renderer.GetActiveCamera())
        )

    def _publish_cross_section(self) -> None:
        """Make the state served to the client current for the plane.

        Two ids, named one at a time, each derived the way
        :meth:`_publish_camera` derives the camera's: ``GetId`` on the
        object itself, not the id ``register_vtk_object`` returned.  Deriving
        it this way means the equivalence of those two id spaces never has to
        be established.

        The plane is the clip function every pipeline holds; the
        representation is the visible handle and is also what the client
        reads on save.  A plane-only re-serialise leaves the client saving a
        stale handle.

        The widget id is deliberately not named: ``set_origin`` and
        ``set_normal`` do not write the widget, whose changing state is
        enablement.
        """
        self._object_manager.UpdateStateFromObject(
            self._object_manager.GetId(self._cross_section_widget.plane)
        )
        self._object_manager.UpdateStateFromObject(
            self._object_manager.GetId(self._cross_section_widget.plane_representation)
        )

    def _present_geometry_highlight(self) -> None:
        """Push the whole render window as data only; see :meth:`push_without_rebuild`."""
        self.push_without_rebuild()

    def _initial_highlight_pixel_scale(self) -> float:
        """1.0 until the client reports its device pixel ratio."""
        return 1.0

    # ------------------------------------------------------------------
    # IRenderer: widget visibility
    #
    # ``set_cross_section_visibility`` and ``set_bounding_box_visibility``
    # stay no-ops: those widgets are driven client-side via the wasm mirror,
    # and nothing in LOCAL reads their enablement.
    # ------------------------------------------------------------------

    def set_cross_section_visibility(self, visible: bool) -> None:
        """No-op: the widget's enablement is driven client-side."""

    def set_bounding_box_visibility(self, visible: bool) -> None:
        """No-op: the widget's enablement is driven client-side."""

    # ------------------------------------------------------------------
    # IRenderer: render
    # ------------------------------------------------------------------

    def render(self) -> None:
        """See :meth:`IRenderer.render`."""
        timer = PerfTimer("render", logger)
        with timer.phase("RenderWindow.Render"):
            self._render_window.Render()
        with timer.phase("LocalView.update"):
            self._local_view.update()
        timer.log()

    def render_without_rebuild(self) -> None:
        """Render the window, then push it as data only so the wasm frontend is not rebuilt.

        Renders on the calling thread, as :meth:`render` does; the push is
        :meth:`push_without_rebuild`.
        """
        self._render_window.Render()
        self.push_without_rebuild()

    # ------------------------------------------------------------------
    # Local-only: window render, wasm flush, frontend addressing
    # ------------------------------------------------------------------

    def render_window_only(self) -> None:
        """Render the VTK window without flushing to the frontend."""
        self._render_window.Render()

    def flush_wasm_state(self) -> None:
        """Push current VTK object state to the wasm client via ``LocalView.update()`` without re-rendering."""
        self._local_view.update()

    def republish_part_pipeline_data(self, node_id: int) -> None:
        """Re-serialize in-place point/cell array edits for one part through the existing publish hooks.

        Used after registry writes that copy into an existing ``vtkDataSet`` without
        replacing the pipeline.  Does not call ``RenderWindow.Render``.
        """
        pipe = self._pipelines.get(node_id)
        if pipe is None:
            logger.debug(
                "republish_part_pipeline_data: no pipeline for node %s; skipping.", node_id
            )
            return
        in_data = pipe.base_algorithm.GetInput()
        if in_data is not None:
            self._publish_object(in_data)
        pipe.base_algorithm.Update()
        output = pipe.base_algorithm.GetOutputDataObject(0)
        if output is not None:
            self._publish_object(output)
        pipe.mapper.Modified()
        self._publish_part_mapper(node_id)

    def push_without_rebuild(self) -> None:
        """Push the whole render window to the wasm client as data only, so its frontend is not rebuilt; renders nothing.

        No object is named, so the window and everything it holds is sent,
        including an actor that has just become visible.

        The window is not rendered: this runs on the trigger thread, while the
        window's GL context is current on the thread that rendered it first
        (the API caller's), and a context is current on one thread at a time.
        Only serialisation is needed: the wasm client draws the pushed state.
        """
        self._local_view.update(**{DATA_ONLY_UPDATE_OPTION: True})

    @property
    def frontend_ref_name(self) -> str:
        """Name by which the LocalView is addressed in ``server.js_call``."""
        return self._local_view.ref_name

    # ------------------------------------------------------------------
    # VtkPipelineRenderer: backend hooks and init helpers
    # ------------------------------------------------------------------

    @property
    def background_rgb(self) -> tuple[float, float, float]:
        """The colour the window clears to."""
        return VisorColors.BackgroundColor

    def _prepare_widgets(self) -> None:
        """Build the LocalView the widgets register with, and take its object manager."""
        self._local_view = self._initialize_local_view()
        self._object_manager = self._local_view.object_manager

    def _initialize_render_window(self) -> vtkRenderWindow:
        render_window = vtkRenderWindow()
        render_window.AddRenderer(self._vtk_renderer)
        render_window.ShowWindowOff()
        render_window.SetMultiSamples(0)
        render_window.SetEnableTranslucentSurface(True)
        return render_window

    def _initialize_local_view(self) -> LocalView:
        return LocalView(
            self._render_window,
            trame_server=self._server,
            throttle_rate=4,
            eager_sync=True,
            listeners=("wasm_listeners", {}),
        )

    def _initialize_orientation_widget(self) -> VisorOrientationWidget:
        widget = super()._initialize_orientation_widget()
        widget.register_with_local_view(self._local_view)
        return widget

    def _initialize_cross_section_widget(self) -> VisorCrossSectionWidget:
        widget = super()._initialize_cross_section_widget()
        widget.register_with_local_view(self._local_view)
        return widget

    def _initialize_bounding_box_widget(self) -> VisorBoundingBox:
        widget = super()._initialize_bounding_box_widget()
        widget.register_with_local_view(self._local_view)
        return widget

