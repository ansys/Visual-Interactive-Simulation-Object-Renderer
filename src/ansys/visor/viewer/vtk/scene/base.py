"""VTK scene management for Visor Viewer."""

import json
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Sequence

from trame_server import Server

from ansys.visor.viewer.core.metadata import ExtendedMetadata
from ansys.visor.viewer.core.perf_timer import PerfTimer
from ansys.visor.viewer.core.visor_enums import VisorVtkVariableType
from ansys.visor.viewer.core.visor_logging import VisorDefaultLogger
from ansys.visor.viewer.core.visor_types import VisorDatasetType
from ansys.visor.viewer.models.common.visor_camera_state import VisorCameraState
from ansys.visor.viewer.models.common.visor_variable_record import (
    VisorVariableRecord,
    VisorVariableRecords,
)
from ansys.visor.viewer.models.common.visor_variable_state import VisorVariableState
from ansys.visor.viewer.models.persist.persisted_viewer_state import PersistedViewerStateV1
from ansys.visor.viewer.models.runtime.dataset.runtime_dataset_state import RuntimePartProperties
from ansys.visor.viewer.models.runtime.picking.geometry_pick import GeometryPick
from ansys.visor.viewer.models.runtime.requests.part_batch_payloads import (
    PartSelection,
    PartVisibility,
)
from ansys.visor.viewer.models.runtime.scene.runtime_app_state import RuntimeAppState
from ansys.visor.viewer.models.runtime.scene.runtime_scene_state import RuntimeSceneState
from ansys.visor.viewer.models.runtime.scene.runtime_ui_state import RuntimeUIState
from ansys.visor.viewer.models.runtime.scene.runtime_view_state import RuntimeViewState
from ansys.visor.viewer.models.runtime.visor_scene_details import VisorSceneDetails
from ansys.visor.viewer.renderer.base import IRenderer
from ansys.visor.viewer.renderer.gl_context_lock import SceneLock
from ansys.visor.viewer.vtk.datasets.visor_dataset import VisorDataset
from ansys.visor.viewer.vtk.datasets.visor_dataset_registry import VisorDatasetRegistry
from ansys.visor.viewer.vtk.scene.scene_graph_state_builder import SceneGraphStateBuilder
from ansys.visor.viewer.vtk.scene.visor_state_mapper import VisorStateMapper
from ansys.visor.viewer.vtk.scene_graph import VisorSceneGraph
from ansys.visor.viewer.vtk.variables.visor_part_variables import VisorPartVariables
from ansys.visor.viewer.vtk.export.simulation_time_format import format_simulation_time
from ansys.visor.viewer.vtk.variables.visor_variable_update import VisorVariableUpdate

logger = VisorDefaultLogger(__name__)


@dataclass(frozen=True)
class _ColorVariableBinding:
    """A part's resolved color-variable reference: the record, the slot, and that slot's effective range."""

    part_id: int
    record: VisorVariableRecord
    component: int
    min_val: float
    max_val: float

    def matches(self, association: VisorVtkVariableType, array_name: str) -> bool:
        """Return whether *association* and *array_name* name this binding's array."""
        return association is self.record.type and array_name == self.record.array_name

    def apply_to(self, renderer: IRenderer) -> None:
        """Configure the part's mapper at this range and re-serialize it; caller holds ``_vtk_lock``."""
        renderer.apply_color_variable(
            self.part_id,
            self.record.type,
            self.record.array_name,
            self.component,
            self.min_val,
            self.max_val,
        )


class VisorSceneBase(ABC):
    """
    Abstract coordinator for a Visor viewer scene.

    Owns the **scene description** side of the application:

    * :class:`VisorSceneGraph`      – the pure scene-graph node tree
    * :class:`VisorDatasetRegistry` – dataset metadata, variables, unit
    * :class:`VisorStateMapper`     – persisted ↔ runtime state conversion

    All **rendering** concerns are delegated to an injected :class:`IRenderer`
    implementation (``self._renderer``): VTK pipeline objects, actor
    lifecycle, camera, and scene-state serialisation.

    Subclasses must implement one abstract hook, which captures the difference
    in *state delivery* between rendering backends:

    * :meth:`_push_runtime_state` — wasm path calls a JS
      ``set_state``; server-rendering path re-colours the background from
      the restored theme and requests a frame; headless is a no-op.

    The saved state is built here, from the server's own records, for every
    backend; no backend asks a client for it.

    This separation means that adding a new rendering backend requires only:

    1. A new :class:`IRenderer` implementation.
    2. A new :class:`VisorSceneBase` subclass that overrides the hook.
    """

    _server: Server
    _scene_graph: VisorSceneGraph | None
    _dataset_registry: VisorDatasetRegistry
    _renderer: IRenderer
    _state_mapper: VisorStateMapper
    _cross_section_enabled: bool
    _edges_enabled: bool
    _bounding_box_enabled: bool
    _simulation_time_in_view_enabled: bool
    _ui_state: RuntimeUIState
    _variable_records: VisorVariableRecords

    def __init__(
            self,
            server: Server,
            dark_mode: bool = False,
            renderer: IRenderer | None = None,
            *,
            vtk_lock: SceneLock,
    ):
        """Initialize the scene coordinator around the injected *renderer* and scene lock *vtk_lock*."""
        logger.debug("Initializing %s", type(self).__name__)

        # The server's UI record, held as a model like the camera record.
        # Built first because ``dark_mode`` is a property over its
        # ``dark_theme`` field.
        #
        # The theme comes from the constructor; the four panel fields match
        # the client panels' own mount defaults (collapsed=False,
        # tab_index=0), so a get_state before the client has spoken reports
        # what the client would.  They're initialised rather than left unset
        # because the payload dump excludes ``None``, and an unset field
        # would be omitted, letting the client fall back to its own default
        # instead of the server's record.
        #
        # Written only by the four panel triggers and the load path, always
        # as absolute values, never toggles.  Projection is deliberately
        # absent here: it's derived from the camera record, not stored twice.
        #
        # The same values are the defaults a loaded file's null UI field
        # resolves to; the mapper keeps its own copy of them below.
        ui_defaults = RuntimeUIState(
            dark_theme=dark_mode,
            panel_top_left_panel_collapsed=False,
            panel_top_right_panel_collapsed=False,
            panel_top_right_legend_collapsed=False,
            panel_top_right_tab_index=0,
        )
        self._ui_state = ui_defaults.model_copy()

        # The server's variable records, keyed by composed identifier.  Created once
        # here and never rebound.  Written only by _replace_variable_records,
        # _load_variable_records and set_variable_range, under _vtk_lock, by assigning a new dict
        # (copy-on-write) so the unlocked readers in get_scene_details and
        # get_variable_records_json never see a dict change size.  Handed out only as
        # model_copy(deep=True): a shallow copy would share the dict and its entries.
        self._variable_records = VisorVariableRecords()

        # Server-tracked widget toggles.  Absolute values, never toggles.
        # Initialised to the client widgets' own constructor defaults so a
        # get_state before the client has ever spoken reports what the client
        # would report.  Projection is deliberately absent: it is derived from
        # the camera record, so a fourth field here would be the second source
        # that derivation exists to remove.
        self._cross_section_enabled: bool = False
        self._edges_enabled: bool = False
        self._bounding_box_enabled: bool = False
        self._simulation_time_in_view_enabled: bool = False


        self._server = server
        self._scene_graph = None

        # Serialises every server-side VTK mutation and wasm push.
        #
        # @trigger handlers run on the trame server's daemon background-thread
        # event loop, while the VTK objects they mutate are created and also
        # mutated from the caller's (notebook/main) thread.  Re-entrant because
        # the locked paths nest: finalize_scene -> populate_scene ->
        # update_widgets, finalize_scene -> render, and the per-part
        # coordinator methods -> apply -> flush.  Injected because a scene
        # whose window is drawn on another thread needs a lock that also
        # releases the GL context (GlContextLock).
        self._vtk_lock = vtk_lock

        self._dataset_registry = self._initialize_dataset_registry()

        if renderer is not None:
            self._renderer = renderer
        else:
            raise TypeError(
                f"{type(self).__name__} must supply a renderer to VisorSceneBase.__init__"
            )

        self._initialize_scene_graph()
        self._state_mapper = VisorStateMapper(self._dataset_registry, ui_defaults)

    # =========================================================================
    # Abstract hook — subclasses differ on state delivery
    # =========================================================================

    @abstractmethod
    def _push_runtime_state(self, runtime_app_state: "RuntimeAppState") -> None:
        """
        Push a runtime app state onto the renderer / frontend after the
        shared per-part state has already been restored.

        * Wasm path: ``render_window_only()`` + JS ``set_state`` call.
        * Server-rendering path: re-colour the background from the restored
          theme, then request a frame.  The camera is already projected by
          the view restore that precedes this hook.
        * Headless path: no-op.
        """

    # =========================================================================
    # Public properties
    # =========================================================================

    @property
    def dataset_count(self) -> int:
        """Number of datasets registered in the scene."""
        return self._dataset_registry.count

    @property
    def dark_mode(self) -> bool:
        """Whether the viewer is in dark theme.

        A property over the UI record's ``dark_theme`` field rather than a
        separate attribute, so the theme has exactly one holder.
        """
        return self._ui_state.dark_theme

    @dark_mode.setter
    def dark_mode(self, dark_mode: bool) -> None:
        """Set the theme on the UI record."""
        self._ui_state.dark_theme = dark_mode

    @property
    def datasets(self) -> dict[int, VisorDataset]:
        """List of datasets registered in the scene."""
        return self._dataset_registry.datasets

    def list_all_dataset_info(self) -> dict[int, dict]:
        """Convenience: metadata snapshot for UI without parts."""
        return self._dataset_registry.list_info()

    def get_state(self) -> PersistedViewerStateV1:
        """
        Build the current viewer state from the server's own records and
        return it as a :class:`PersistedViewerStateV1`.

        No client is consulted, so a save works with no browser connected.
        The records are read by :meth:`_current_runtime_state`, which the load
        path also reads as the base it overlays a file onto.
        """
        return self._state_mapper.runtime_to_persisted(self._current_runtime_state())

    def _current_runtime_state(self) -> RuntimeAppState:
        """
        Snapshot the server's own records as a :class:`RuntimeAppState`; takes ``_vtk_lock``.

        Per-part state comes from the registry.  The registry hands out live
        ``RuntimeDatasetState`` objects that the per-part setters mutate from the
        trame daemon thread, so each one is deep-copied under the lock.

        The widget toggles come from this object's own store, and the UI record
        is a copy of this object's own record, so a panel trigger landing after
        the call cannot mutate the snapshot.

        The camera comes from the renderer's record, which is authoritative, rather than
        from the pipeline ``vtkCamera``: the pipeline is the
        record's projection, and reading it back would re-import whatever drift
        VTK introduced -- ``ResetCamera`` rewrites ``clipping_range``.  A
        ``None`` record means no camera was ever written.  The cross-section
        plane is taken from the renderer's record on the same terms.  Both are
        deep copies: the renderer writes its camera record in place on a
        projection change.

        ``orthographic_enabled`` is derived from the camera record, not stored
        separately, so it can't disagree with the camera.

        Variables and unit are the server's: the variable records and the
        registry's unit.
        """
        with self._vtk_lock:
            dataset_states = {
                dataset_id: dataset_state.model_copy(deep=True)
                for dataset_id, dataset_state in self._dataset_registry.runtime_state_dict.items()
            }
            camera = self._renderer.get_camera_state()
            cross_section = self._renderer.get_cross_section_plane()
            camera = camera.model_copy(deep=True) if camera is not None else None
            cross_section = cross_section.model_copy(deep=True) if cross_section is not None else None
            return RuntimeAppState(
                ui=self._ui_state.model_copy(),
                view=RuntimeViewState(camera=camera, cross_section=cross_section),
                scene=RuntimeSceneState(
                    unit=self._dataset_registry.unit,
                    orthographic_enabled=camera.parallel_projection if camera is not None else None,
                    cross_section_enabled=self._cross_section_enabled,
                    edges_enabled=self._edges_enabled,
                    bounding_box_enabled=self._bounding_box_enabled,
                    simulation_time_in_view_enabled=self._simulation_time_in_view_enabled,
                    dataset_states=dataset_states,
                    variable_states=self._variable_records.model_copy(deep=True).variables,
                ),
            )

    def apply_state(self, state: PersistedViewerStateV1):
        """
        Apply a saved viewer state.

        The mapper overlays the file onto the server's current state, once;
        each ``_restore_*`` step then writes what it resolved, unconditionally:
        the server's own copy of that class, and the VTK objects that the
        state drives.

        The renderer-speific delivery step is delegated to :meth:`_push_runtime_state`,
        and runs last, once every record above it has been written.

        Holds ``_vtk_lock`` for the whole body, including the delegated render step.
        """
        with self._vtk_lock:
            runtime_app_state = self._state_mapper.persisted_to_runtime(state, self._current_runtime_state())

            # Variable records: rebuilt from the registry and overlaid with the file's
            # ranges, then placed on the runtime state for the push, all before
            # _restore_part_states, which resolves each colored part against the held record.
            self._load_variable_records(state.scene.variable_states)
            runtime_app_state.scene.variable_states = self._variable_records.model_copy(deep=True).variables

            # One call per state class: updates the server's stored state and its VTK objects.
            self._restore_part_states(runtime_app_state)
            self._restore_scene_state(runtime_app_state.scene)
            self._restore_ui_state(runtime_app_state.ui)
            self._restore_view_state(runtime_app_state.view)

            # Finalize here, not on the load path.  On a cold load -- viewer started with no dataset,
            # then a state loaded -- load_state adds the datasets and only then calls apply_state, so a
            # finalize on the load path syncs wasm from a scene that predates every restore above: the
            # client was served a scene with no cross-section plane, and neither the plane nor its
            # handle ever rendered.  Finalizing here syncs after the restores.
            #
            # Before _push_runtime_state, never after.  finalize_scene -> render() ends in
            # LocalView.update(), the same wasm flush flush_wasm_state performs; placed after the push
            # it *is* the flush the note below refuses, racing the client's rebuild against the
            # fire-and-forget set_state.  See VisorLocalScene._push_runtime_state, which is written on
            # the assumption that the full render and wasm sync have already happened by the time it runs.
            #
            # Correct only after _restore_view_state: populate_scene reaches IRenderer.update_bounds,
            # which writes an existing cross-section record back to the widget rather than seeding from
            # the widget's defaults.  With no record -- which is what the load path had on a cold load --
            # that branch seeds the defaults instead.
            if self.dataset_count > 0:
                self.finalize_scene(skip_reset_camera=True)


            # The server's copy is now current; deliver it to the rendering backend.
            # wasm: set_state() to the browser; RCA: a rendered frame; headless: no-op.
            self._push_runtime_state(runtime_app_state)

            # Note: There is intentionally no wasm flush here: the bridge call is fire-and-forget, so a flush
            # at this point races the client's rebuild against a half-written object graph.

    def get_scene_details(self) -> VisorSceneDetails:
        """Return the VisorState.

        How a rebuilt or reconnecting client learns the server's widget
        toggles; the client branches that apply these fields already existed
        and were dead only because nothing populated them.

        ``orthographic_enabled`` is derived from the camera record, not
        stored, so it can't disagree with the camera. ``None`` means
        "nothing was ever written."

        No ``_vtk_lock``: the reads here (three booleans, one camera field)
        aren't consumed as a mutually consistent snapshot, and locking a
        request-path read against the trigger thread belongs with the
        round-trip/thread-affinity work, not here. Accepted exposure: one
        stale field in a delivered payload.  For the same reason this does not
        read :meth:`_current_runtime_state`, which takes the lock and also
        reads the plane, a record the details never carry.

        The UI record is passed as a copy and never as the instance, for the
        reason :meth:`get_state` gives: a panel trigger landing after this
        call would otherwise mutate a payload already served.

        The variable records are passed as a deep copy of the holder, also
        without the lock: writers rebind ``variables`` to a new dict, so this
        read sees either the old dict or the new one, never one in flux.
        """
        if self._scene_graph is None:
            self._initialize_scene_graph()
        annotation = self._renderer.build_renderer_annotation()
        scene_graph_state = self._build_scene_graph_state()
        camera_record = self._renderer.get_camera_state()
        return VisorSceneDetails.from_components(
            ui=self._ui_state.model_copy(),
            scene=RuntimeSceneState(
                unit=self._dataset_registry.unit,
                orthographic_enabled=(
                    camera_record.parallel_projection if camera_record is not None else None
                ),
                cross_section_enabled=self._cross_section_enabled,
                edges_enabled=self._edges_enabled,
                bounding_box_enabled=self._bounding_box_enabled,
                simulation_time_in_view_enabled=self._simulation_time_in_view_enabled,
                dataset_states=self._dataset_registry.runtime_state_dict,
                variable_states=self._variable_records.model_copy(deep=True).variables,
            ),
            scene_graph_state=scene_graph_state,
            renderer_annotation=annotation,
        )

    def get_scene_details_json(self) -> str:
        """Return the VisorVtkPipelineState as JSON string."""
        return json.dumps(self.get_scene_details().model_dump(by_alias=True))

    def get_variable_records_json(self) -> str:
        """Return the held variable records as JSON, keyed by composed identifier, dumped by alias.

        Read without ``_vtk_lock``: every writer replaces the holder's dict whole
        under the lock and never mutates it or its entries, so the dict read
        here is a complete snapshot.
        """
        variables = self._variable_records.model_copy(deep=True).variables
        return json.dumps(
            {variable_id: record.model_dump(by_alias=True) for variable_id, record in variables.items()}
        )

    def clear(self):
        """Remove all actors from the renderer and reset the scene.

        Also discards the renderer's cross-section plane record, so the next
        populate places a default plane on the new scene's bounds.

        Holds ``_vtk_lock``: deregistering actors mutates the VTK renderer.
        """
        with self._vtk_lock:
            if self._scene_graph is not None:
                self._renderer.deregister_all()
            self._renderer.reset_cross_section_plane()
            self._dataset_registry.clear()
            self._scene_graph = None
            self._rebuild_variable_records_from_registry()

    def populate_scene(self):
        """Update widgets to reflect the current scene contents.

        Actor attach is done per-leaf inside :meth:`add_dataset` via
        :meth:`IRenderer.register_node`, so this method only refreshes the
        widget bounds and count.

        Holds ``_vtk_lock``: the widget refresh mutates VTK widget objects.
        """
        with self._vtk_lock:
            if self._scene_graph is None:
                self._initialize_scene_graph()
            self.update_widgets()

    def finalize_scene(self, skip_reset_camera: bool = False):
        """Populate the scene, reset the camera if applicable, then render.

        Holds ``_vtk_lock`` across all three steps; the nested acquisitions in
        :meth:`populate_scene`, :meth:`reset_camera` and :meth:`render` are
        re-entrant on the same thread.
        """
        with self._vtk_lock:
            self.populate_scene()

            if not skip_reset_camera:
                # if there is one or zero datasets in the scene, reset the camera
                if self._dataset_registry.count <= 1:
                    self.reset_camera()

            self.render()

    def update_widgets(self):
        """Reset the widgets to fit the scene graph bounds.

        Holds ``_vtk_lock``: the widget bounds update mutates the
        cross-section representation/plane and the bounding-box outline.
        """
        with self._vtk_lock:
            if self._scene_graph is None:
                msg = "Scene graph has not been initialized, cannot reset widgets and camera."
                logger.error(msg)
                raise RuntimeError(msg)

            self._update_widget_bounds()
            self._update_actor_count()

    def check_dataset(self, input: VisorDatasetType) -> None:
        """Raise ValueError if this scene cannot display the dataset; every dataset is accepted here."""

    def add_dataset(self, input: VisorDatasetType, metadata: ExtendedMetadata) -> int:
        """Set the input dataset and metadata for the scene graph.

        The dataset is first passed to :meth:`check_dataset`, whose
        ``ValueError`` leaves the scene unchanged.

        Each part's record, seeded from the metadata when the dataset is
        registered, is applied to that part's pipeline through
        :meth:`_apply_part_state` once the variable records are rebuilt, so a
        colour reference resolves.  Each apply re-serializes the object it
        wrote; nothing is pushed from here.

        Holds ``_vtk_lock``: node registration attaches actors to the VTK
        renderer.
        """
        with self._vtk_lock:
            if input is None:
                msg = "Input dataset is None, cannot load dataset."
                logger.error(msg)
                raise ValueError(msg)

            self.check_dataset(input)

            # Ensure unique dataset name
            dataset_name = self._dataset_registry.get_sanitized_metadata_name(metadata)

            # Initialize the scene graph if it does not exist
            if self._scene_graph is None:
                self._initialize_scene_graph()

            # Load the dataset into the scene graph
            dataset_id = self._scene_graph.load_dataset(input, dataset_name)

            # Register each leaf's pipeline with the renderer.  The same list object
            # is the positional seed below, so the PartIndex entries and the
            # renderer's pipeline keys are the same node IDs by construction.
            node_ids: list[int] | None = None
            subtree = self._scene_graph.get_descendant_node(dataset_id, include_self=True)
            if subtree is not None:
                part_nodes = subtree.get_descendant_part_nodes(include_self=True)
                for leaf in part_nodes:
                    self._renderer.register_node(leaf, leaf.dataset)

                # Seed PartIndex positionally with scene-graph node IDs so that
                # part_id == scene-graph node ID, which is the contract the frontend
                # relies on to apply per-part state (opacity etc.).
                node_ids = [leaf.id for leaf in part_nodes]

            self._dataset_registry.add(dataset_id, dataset_name, input, node_ids, metadata)
            self._rebuild_variable_records_from_registry()

            dataset = self._dataset_registry.datasets.get(dataset_id)
            if dataset is None:
                logger.warning(
                    "add_dataset: dataset %s is not registered; its part state was not applied.", dataset_id
                )
            else:
                for part_id, part_state in dataset.state.part_states.items():
                    self._apply_part_state(part_id, part_state)

            return dataset_id

    def remove_dataset(self, dataset_id: int):
        """Remove a dataset from the scene graph.

        Holds ``_vtk_lock``: node deregistration detaches actors from the VTK
        renderer.
        """
        with self._vtk_lock:
            if self._scene_graph is None:
                msg = "Scene graph has not been initialized, cannot load dataset."
                logger.error(msg)
                raise RuntimeError(msg)

            # Deregister each leaf's pipeline from the renderer before dropping
            # the subtree from the scene graph.
            node = self._scene_graph.get_descendant_node(dataset_id)
            if node is None:
                msg = f"Dataset with id {dataset_id} not found in scene graph."
                logger.error(msg)
                raise ValueError(msg)

            for leaf in node.get_descendant_part_nodes(include_self=True):
                self._renderer.deregister_node(leaf.id)

            # Remove dataset from the scene graph
            self._scene_graph.remove_dataset(dataset_id)

            # Unregister the dataset
            self._dataset_registry.remove(dataset_id)
            self._rebuild_variable_records_from_registry()

    def list_variables_for_dataset(self, dataset_id: int) -> List[VisorPartVariables]:
        return self._dataset_registry.list_variables(dataset_id)

    def update_variables_for_dataset(self, dataset_id: int, variables: List[VisorVariableUpdate]) -> None:
        """Update the variables for the dataset in the scene graph.

        Holds ``_vtk_lock``: the registry update writes into VTK arrays in
        place and the render pushes to wasm.
        """
        with self._vtk_lock:
            timer = PerfTimer("update_variables_for_dataset", logger, dataset=dataset_id)

            with timer.phase("dataset_registry.update"):
                self._dataset_registry.update_variables(dataset_id, variables)

            # Refresh cached variable metadata on part nodes without re-wiring
            # the VTK pipeline (which would call SetInputConnection + mark the
            # mapper Modified, causing unnecessary re-serialisation of geometry
            # that has not changed).
            dataset_node = self._scene_graph.get_descendant_node(dataset_id)
            with timer.phase("update_descendant_parts"):
                dataset_node.refresh_descendant_variable_metadata(include_self=True)

            # After the reload and the metadata refresh: the defaults follow the new
            # data, an unedited slot follows its default and a custom slot is kept.
            self._rebuild_variable_records_from_registry()

            self._republish_in_place_dataset_pipelines(dataset_id)

            # Data only: the frontend is updated in place, never rebuilt.
            with timer.phase("render"):
                self._renderer.render_without_rebuild()

            timer.log()

    def set_time_step(self, dataset_id: int, step: int) -> None:
        """SceneMutationApi entry point for the ``set_time_step`` trigger."""
        self.set_time_step_for_dataset(dataset_id, step)

    def set_time_step_for_dataset(self, dataset_id: int, step: int) -> None:
        """Load a VTKHDF time step in place and refresh variable metadata.

        Same shape as :meth:`update_variables_for_dataset`, but the active
        colour map range on each part is left unchanged: only field arrays are
        re-serialized so wasm colours reflect the new step through the legend
        range already on the mapper.
        """
        with self._vtk_lock:
            self._load_time_step_for_dataset(dataset_id, step, push_to_client=True)

    def _load_time_step_for_dataset(
        self, dataset_id: int, step: int, *, push_to_client: bool
    ) -> None:
        """Apply a time step under ``_vtk_lock``; caller must already hold the lock."""
        timer = PerfTimer("set_time_step_for_dataset", logger, dataset=dataset_id, step=step)

        with timer.phase("dataset_registry.set_time_step"):
            self._dataset_registry.set_time_step(dataset_id, step)

        dataset_node = self._scene_graph.get_descendant_node(dataset_id)
        with timer.phase("update_descendant_parts"):
            dataset_node.refresh_descendant_variable_metadata(include_self=True)

        self._sync_variable_records_from_registry_without_reconcile()
        self._republish_in_place_dataset_pipelines(dataset_id)

        if push_to_client:
            with timer.phase("push_to_client"):
                self._push_client_after_in_place_data_change()

        self._sync_simulation_time_overlay_for_dataset(dataset_id)
        timer.log()

    def _republish_in_place_dataset_pipelines(self, dataset_id: int) -> None:
        """After in-place VTK edits, re-serialize each part pipeline (CLIENT local renderer only)."""
        dataset = self._dataset_registry.datasets.get(dataset_id)
        if dataset is None:
            return
        republish = getattr(self._renderer, "republish_part_pipeline_data", None)
        if not callable(republish):
            return
        for part_id in dataset.part_index.part_ids:
            republish(part_id)

    def _push_client_after_in_place_data_change(self) -> None:
        """Notify the client after in-place VTK field or time-step edits.

        Trigger handlers run on trame's thread.  On CLIENT,
        :meth:`~ansys.visor.viewer.renderer.local_renderer.VisorLocalRenderer.push_without_rebuild`
        serializes without ``RenderWindow.Render`` — the same pattern as geometry highlight.
        SERVER falls back to :meth:`render` (streamed frame).
        """
        push_without_rebuild = getattr(self._renderer, "push_without_rebuild", None)
        if callable(push_without_rebuild):
            push_without_rebuild()
            return
        self._renderer.render()

    def _rebuild_variable_records_from_registry(self) -> None:
        """Rebuild the held records from the registry, carrying custom ranges, then reconcile part references;
        under ``_vtk_lock``.

        Used at add, remove, clear and variable update.  A slot at its default
        follows the new default; a custom slot keeps its range.
        """
        with self._vtk_lock:
            records = VisorVariableRecords.from_registry(self._dataset_registry, self._variable_records).variables
            self._replace_variable_records(records)

    def _sync_variable_records_from_registry_without_reconcile(self) -> None:
        """Refresh held variable records from the registry without reconciling part colour maps.

        Used after VTKHDF time-step loads so mapper scalar ranges stay fixed while
        array metadata on the server catches up.
        """
        with self._vtk_lock:
            records = VisorVariableRecords.from_registry(
                self._dataset_registry, self._variable_records
            ).variables
            self._variable_records.variables = records
            logger.debug("variable records synced from registry: %d records", len(records))

    def _rebuild_variable_records_keeping_ranges(self) -> None:
        """Rebuild the held records from the registry, every existing slot keeping its effective range, then
        reconcile part references; under ``_vtk_lock``.

        Used at update.  The default ranges are recomputed from the new data.
        """
        with self._vtk_lock:
            records = VisorVariableRecords.from_registry_keeping_ranges(
                self._dataset_registry, self._variable_records
            ).variables
            self._replace_variable_records(records)

    def _replace_variable_records(self, records: Dict[str, VisorVariableRecord]) -> None:
        """Swap *records* into the holder, then reconcile part references against the replaced dict;
        under ``_vtk_lock``.

        Assigns a new dict to the holder (copy-on-write); never mutates the live
        dict or its entries, so the dict it replaces is still intact when it is
        handed to :meth:`_reconcile_part_color_variables` as the previous records.
        """
        with self._vtk_lock:
            previous = self._variable_records.variables
            self._variable_records.variables = records
            logger.debug("variable records rebuilt from registry: %d records", len(records))
            self._reconcile_part_color_variables(previous)

    def _reconcile_part_color_variables(self, previous: Dict[str, VisorVariableRecord]) -> None:
        """Re-apply or clear each part's color variable against the current records, skipping a part whose
        effective range is unchanged from *previous*.  Caller holds the scene lock.

        Only a part with a colour-variable reference is reconciled.  A
        reference that resolves is
        re-applied through :meth:`_ColorVariableBinding.apply_to`, unless the
        part participated in the same record in *previous* at the same range.
        A reference that no longer resolves is cleared through
        :meth:`clear_part_color_variable`, which clears the store, resets the
        mapper and re-serializes it.
        """
        references = [
            (part_id, part_state.color_variable.variable_id, part_state.color_variable.variable_component)
            for dataset in list(self._dataset_registry.datasets.values())
            for part_id, part_state in list(dataset.state.part_states.items())
            if part_state.color_variable is not None
        ]
        for part_id, variable_id, component in references:
            binding = self._resolve_color_variable(part_id, variable_id, component)
            if binding is None:
                self.clear_part_color_variable(part_id)
                logger.debug(
                    "reconcile: part %s cleared; '%s' component %s no longer resolves.",
                    part_id, variable_id, component
                )
                continue
            old_record = previous.get(variable_id)
            if (
                    old_record is not None
                    and part_id in old_record.part_ids
                    and old_record.range_for(component) == (binding.min_val, binding.max_val)
            ):
                continue
            binding.apply_to(self._renderer)
            logger.debug(
                "reconcile: part %s re-applied at '%s' component %s [%g, %g].",
                part_id, variable_id, component, binding.min_val, binding.max_val
            )

    def _load_variable_records(self, file_states: Dict[str, VisorVariableState]) -> None:
        """Build the held records fresh from the registry and overlay the file's ranges; under ``_vtk_lock``.

        Used at load.  Assigns a new dict to the holder (copy-on-write); never
        mutates the live dict or its entries.
        """
        with self._vtk_lock:
            records = VisorVariableRecords.from_file(self._dataset_registry, file_states).variables
            self._variable_records.variables = records
            logger.debug("variable records loaded from file: %d records", len(records))

    def render(self):
        """Delegate to the renderer backend.

        Holds ``_vtk_lock``: renders the VTK window and pushes to wasm.
        """
        with self._vtk_lock:
            self._renderer.render()

    def reset_camera(self):
        """Reset the camera to fit the scene graph bounds.

        Holds ``_vtk_lock``: mutates the VTK renderer's camera.
        """
        with self._vtk_lock:
            if self._scene_graph is None:
                logger.debug("Scene graph not initialized; skipping camera reset.")
                return

            self._renderer.reset_camera(self._scene_graph.bounds)

    def sync_camera(self, camera_state: VisorCameraState) -> None:
        """Record a camera the frontend reported, and project it.

        The trigger path's coordinator method.  It is the camera twin of the
        per-part coordinator surface below: the trigger handler arrives on
        trame's daemon thread and must route through a method that takes
        ``_vtk_lock``, never call the renderer directly.

        The renderer's write runs in one critical section and, on return,
        leaves the state it serves current.  The backend advertises a version
        number read from the live VTK object while serving content from a
        cache, so a write that left the cache stale would publish a new
        version against old content: the client would then fetch the
        *pre*-gesture camera and apply it over the one the user just set, and
        a refresh would show the framing they moved away from.

        What this method deliberately does **not** do is notify.  No
        ``render()``, no ``flush_wasm_state()``, no ``set_state``.  A push here
        rebuilds the client, the rebuild re-delivers state, the reapply moves
        the camera and emits further settle reports, and each report pushes
        again.  It would also race the rebuild against a half-written object
        graph -- the hazard ``_apply_runtime_state_to_render`` already refuses
        to reopen.  Serialising without notifying is the whole point.
        """
        with self._vtk_lock:
            self._renderer.sync_camera(camera_state)

    def sync_cross_section_plane(
        self, origin: list[float], normal: list[float]
    ) -> None:
        """Record a cross-section plane the frontend reported, and project it.

        One critical section, the served state current on return, no notify
        -- for the reasons :meth:`sync_camera` gives.  The plane has exactly
        one delivery channel to a rebuilt or reconnecting client, the wasm
        state fetch, so a plane whose served state is stale is simply not
        delivered and the user's drag reappears where it started after a page
        reload.
        """
        with self._vtk_lock:
            self._renderer.sync_cross_section_plane(origin, normal)


    # =========================================================================
    # Per-part visual state — coordinator surface
    #
    # Each method does both halves of its trigger, in this order and all under
    # ``_vtk_lock``: write the registry record, apply to the server's VTK
    # pipeline.  Nothing is pushed to the client from here.  The client applies
    # its own change, and a push at this layer rebuilds the client, which
    # re-delivers state and fires further triggers.  Presenting a server-originated
    # change is the renderer's, since it is not mode-agnostic.
    # An unresolvable node id is a logged no-op at the apply layer.
    #
    # Every value that arrives here is absolute, never relative: the caller
    # always supplies the target value, never a toggle or a delta.
    # =========================================================================

    def set_part_visibility(self, node_id: int, visible: bool) -> None:
        """Set whether the part identified by *node_id* is visible.

        Fans out to the widget layer after the apply, so that hiding a part
        reaches the bounds-consuming widgets at all.  The two private helpers
        rather than :meth:`update_widgets`: that method raises ``RuntimeError``
        when the scene graph is ``None``, and a trigger thread is where a raise
        has no caller to handle it, so a path that today logs at debug and
        returns would start raising.  The cost is that a later addition to
        ``update_widgets``' body will not reach here.

        The box will not change size when a part is hidden.  The server's root
        bounds are computed across all loaded datasets with no visibility
        filter, so the same numbers arrive at the widget.  That is the current
        bounds semantics, not a defect in this fan-out.
        """
        with self._vtk_lock:
            if not self._apply_part_visibility(node_id, visible):
                return
            self._update_widget_bounds()
            self._update_actor_count()

    def set_parts_visibility(self, visibilities: Sequence[PartVisibility]) -> None:
        """Set the visibility of several parts in one critical section.

        Each element is applied as :meth:`set_part_visibility` applies one
        part; an unresolvable node id is a logged skip, not a stop.  The widget
        fan-out runs once after the loop, and only when at least one part was
        applied.
        """
        with self._vtk_lock:
            applied = False
            for part in visibilities:
                applied = self._apply_part_visibility(part.node_id, part.visible) or applied
            if not applied:
                return
            self._update_widget_bounds()
            self._update_actor_count()

    def _apply_part_visibility(self, node_id: int, visible: bool) -> bool:
        """Write one part's visibility record and apply it; the caller holds the lock.

        Returns ``False``, after a debug log, when no dataset owns *node_id*.
        """
        if not self._dataset_registry.set_part_visibility(node_id, visible):
            logger.debug("set_part_visibility: no dataset owns node %s; skipping.", node_id)
            return False
        self._renderer.apply_visibility(node_id, visible)
        return True

    def set_part_opacity(self, node_id: int, opacity: float) -> None:
        """Set the opacity of the part identified by *node_id*."""
        with self._vtk_lock:
            if not self._dataset_registry.set_part_opacity(node_id, opacity):
                logger.debug("set_part_opacity: no dataset owns node %s; skipping.", node_id)
                return
            self._renderer.apply_opacity(node_id, opacity)

    def set_part_diffuse_color(self, node_id: int, diffuse_rgb: list[float] | None) -> None:
        """
        Set the custom diffuse colour of the part identified by *node_id*, or
        reset it with ``None``.

        A reset writes the default colour into the record.  Either way the
        pipeline is given the colour the record then holds.
        """
        with self._vtk_lock:
            if diffuse_rgb is None:
                written = self._dataset_registry.reset_part_diffuse_color(node_id)
            else:
                written = self._dataset_registry.set_part_diffuse_color(node_id, diffuse_rgb)
            if not written:
                logger.debug("set_part_diffuse_color: no dataset owns node %s; skipping.", node_id)
                return
            applied_rgb = self._dataset_registry.get_part_state(node_id).diffuse_rgb
            self._renderer.apply_diffuse_color(
                node_id, applied_rgb[0], applied_rgb[1], applied_rgb[2]
            )

    def set_part_selected(self, node_id: int, selected: bool) -> None:
        """
        Select or deselect the part identified by *node_id*.

        No colour crosses the trigger for this class: the server reads the
        part's stored ``diffuse_rgb`` from its own record.  The record is
        guaranteed to exist here — the setter above returned ``True``,
        which means it either found the record or upserted one — so
        ``get_part_state`` cannot return ``None`` at this point.
        """
        with self._vtk_lock:
            self._apply_part_selected(node_id, selected)

    def set_parts_selected(self, selections: Sequence[PartSelection]) -> None:
        """Select or deselect several parts in one critical section.

        Each element is applied as :meth:`set_part_selected` applies one part;
        an unresolvable node id is a logged skip, not a stop.
        """
        with self._vtk_lock:
            for part in selections:
                self._apply_part_selected(part.node_id, part.selected)

    def _apply_part_selected(self, node_id: int, selected: bool) -> None:
        """Write one part's selection record and apply it; the caller holds the lock."""
        if not self._dataset_registry.set_part_selected(node_id, selected):
            logger.debug("set_part_selected: no dataset owns node %s; skipping.", node_id)
            return
        diffuse_rgb = self._dataset_registry.get_part_state(node_id).diffuse_rgb
        self._renderer.apply_selected(node_id, selected, diffuse_rgb)

    def set_part_color_variable(
            self,
            node_id: int,
            variable_id: str,
            association: VisorVtkVariableType,
            array_name: str,
            component: int,
    ) -> bool:
        """
        Colour one part at the record's effective range; False, writing nothing, when refused.

        *variable_id* is stored opaquely and is never parsed here.  It is
        resolved against the held records: the part must participate in it
        and *component* must name one of its slots.  *association* and
        *array_name* must name the record's array.  The range applied is the
        record's, never the caller's.  A refusal logs one WARNING and leaves
        both the registry and the mapper untouched.
        """
        with self._vtk_lock:
            binding = self._resolve_color_variable(node_id, variable_id, component)
            if binding is None:
                return False
            if not binding.matches(association, array_name):
                logger.warning(
                    "set_part_color_variable: %s '%s' does not name the array of '%s' "
                    "(part %s); refused.", association, array_name, variable_id, node_id
                )
                return False
            if not self._dataset_registry.set_part_color_variable(node_id, variable_id, component):
                logger.debug("set_part_color_variable: no dataset owns node %s; skipping.", node_id)
                return False
            binding.apply_to(self._renderer)
            return True

    def set_variable_range(
            self, variable_id: str, component: int, min_val: float, max_val: float
    ) -> bool:
        """
        Store one slot's effective range and apply it to every part referencing that slot; False, writing
        nothing, when refused.

        Refused, with a WARNING, for an unknown id, a component outside
        ``[-1, num_components)``, a non-finite value, or ``min > max``.  The
        entry is replaced by copy-on-write and ``variables`` is rebound, so
        the unlocked reader never sees the live dict change.  Each applied
        mapper is re-serialized inside the lock.  Nothing is pushed: the
        client applied the range before it sent.
        """
        with self._vtk_lock:
            record = self._variable_records.variables.get(variable_id)
            if record is None:
                logger.warning("set_variable_range: no record for '%s'; refused.", variable_id)
                return False
            if not -1 <= component < record.num_components:
                logger.warning(
                    "set_variable_range: component %s is outside [-1, %s) for '%s'; refused.",
                    component, record.num_components, variable_id
                )
                return False
            if not (math.isfinite(min_val) and math.isfinite(max_val)):
                logger.warning(
                    "set_variable_range: non-finite range [%s, %s] for '%s'; refused.",
                    min_val, max_val, variable_id
                )
                return False
            if min_val > max_val:
                logger.warning(
                    "set_variable_range: min %s is above max %s for '%s'; refused.",
                    min_val, max_val, variable_id
                )
                return False

            variables = dict(self._variable_records.variables)
            variables[variable_id] = record.with_range(component, (min_val, max_val))
            self._variable_records.variables = variables
            logger.debug(
                "variable range stored: %s component %d [%g, %g]",
                variable_id, component, min_val, max_val
            )

            for part_id in variables[variable_id].part_ids:
                part_state = self._dataset_registry.get_part_state(part_id)
                if part_state is None:
                    continue
                reference = part_state.color_variable
                if (
                        reference is None
                        or reference.variable_id != variable_id
                        or reference.variable_component != component
                ):
                    continue
                binding = self._resolve_color_variable(part_id, variable_id, component)
                if binding is not None:
                    binding.apply_to(self._renderer)
            return True

    def _resolve_color_variable(
            self, part_id: int, variable_id: str, component: int
    ) -> _ColorVariableBinding | None:
        """
        Resolve a part's reference against the held records; None, with one WARNING, when refused.

        Refused when the id has no record, the part does not participate in
        it, or *component* names no slot.  The id encodes association, name
        and width, so a same-named array of another width is another record
        and fails participation.  Caller holds ``_vtk_lock``.
        """
        record = self._variable_records.variables.get(variable_id)
        if record is None:
            logger.warning(
                "_resolve_color_variable: no record for '%s' (part %s); refused.", variable_id, part_id
            )
            return None
        if part_id not in record.part_ids:
            logger.warning(
                "_resolve_color_variable: part %s does not participate in '%s'; refused.",
                part_id, variable_id
            )
            return None
        value_range = record.range_for(component)
        if value_range is None:
            logger.warning(
                "_resolve_color_variable: component %s names no slot of '%s' (%s components, part %s); "
                "refused.", component, variable_id, record.num_components, part_id
            )
            return None
        return _ColorVariableBinding(
            part_id=part_id,
            record=record,
            component=component,
            min_val=value_range[0],
            max_val=value_range[1],
        )

    def clear_part_color_variable(self, node_id: int) -> None:
        """
        Stop colouring the part identified by *node_id* by a scalar variable.

        The variable reference is cleared atomically in the store (id and
        component together), matching the atomic set.  The renderer's clear
        then re-serializes the mapper inside the lock, as its apply does, so
        the state served to the client is current.
        """
        with self._vtk_lock:
            if not self._dataset_registry.clear_part_color_variable(node_id):
                logger.debug(
                    "clear_part_color_variable: no dataset owns node %s; skipping.", node_id
                )
                return
            self._renderer.clear_color_variable(node_id)

    # =========================================================================
    # Widget state — coordinator surface
    #
    # Each method does both halves of its trigger, in this order and all under
    # ``_vtk_lock``: write the server's record, apply to the server's VTK
    # objects.  Nothing is pushed to the client from here, for the same reason
    # the per-part surface pushes nothing: the client applied its own change
    # before it sent, and a push rebuilds the client, which re-delivers state
    # and fires further triggers.
    #
    # Every value that arrives here is absolute, never relative.
    #
    # None of these is abstract.  The subclasses differ on state authority,
    # not on widget state, and the abstract set is asserted by equality.
    # =========================================================================

    def set_cross_section_visibility(self, visible: bool) -> None:
        """Set whether the cross-section plane is shown.

        The renderer call is a no-op today and is made anyway: the server's
        cross-section widget is driven by the client through the wasm mirror,
        so the store is what is authoritative and delivered, and the call is
        the seam a server-rendering mode would fill.
        """
        with self._vtk_lock:
            self._cross_section_enabled = visible
            self._renderer.set_cross_section_visibility(visible)

    def set_edges_visible(self, visible: bool) -> None:
        """Set whether edges are shown on every part."""
        with self._vtk_lock:
            self._edges_enabled = visible
            self._renderer.set_edges_visible(visible)

    def set_bounding_box_visibility(self, visible: bool) -> None:
        """Set whether the bounding-box outline is shown.

        As with the cross-section, the renderer call is a no-op today and the
        store is the authority.
        """
        with self._vtk_lock:
            self._bounding_box_enabled = visible
            self._renderer.set_bounding_box_visibility(visible)

    def set_simulation_time_in_view(self, visible: bool) -> None:
        """Show or hide the simulation time stamp in the VTK viewport."""
        with self._vtk_lock:
            self._simulation_time_in_view_enabled = visible
            overlay_visible = getattr(self._renderer, "set_simulation_time_overlay_visible", None)
            if callable(overlay_visible):
                overlay_visible(visible)
            if visible:
                for dataset_id, dataset in self._dataset_registry.datasets.items():
                    if dataset.temporal is not None:
                        self._sync_simulation_time_overlay_for_dataset(dataset_id)
                        break
            # Trigger handlers run on trame's thread; CLIENT renderers must not call
            # ``Render()`` here (GLX context is on another thread). Push actor state only.
            self._push_client_after_in_place_data_change()

    def _sync_simulation_time_overlay_for_dataset(self, dataset_id: int) -> None:
        """Update the VTK simulation time label from the dataset's active step."""
        set_text = getattr(self._renderer, "set_simulation_time_overlay_text", None)
        set_visible = getattr(self._renderer, "set_simulation_time_overlay_visible", None)
        if not callable(set_text) or not callable(set_visible):
            return
        if not self._simulation_time_in_view_enabled:
            set_visible(False)
            return
        dataset = self._dataset_registry.datasets.get(dataset_id)
        if dataset is None or dataset.temporal is None:
            set_visible(False)
            return
        step = dataset.temporal.current_step
        value = dataset.temporal.time_values[step]
        set_text(format_simulation_time(value))
        set_visible(True)

    def export_animation(self, dataset_id: int, export_path: str, filename: str) -> dict:
        """Export an animated GIF; *export_path* must be an existing directory on the server."""
        export_dir = Path(export_path)
        if not export_dir.is_dir():
            raise ValueError(f"export_path is not a directory: {export_path}")
        output_file = export_dir / filename
        with self._vtk_lock:
            from ansys.visor.viewer.vtk.export.animation_export import export_temporal_animation

            result = export_temporal_animation(self, dataset_id, output_file)
        self._push_client_after_in_place_data_change()
        return result

    def set_projection(self, parallel: bool) -> None:
        """Set parallel or perspective projection on the camera record.

        No store field, and that is the point: projection lives on the camera
        record and nowhere else, so ``get_state`` derives it rather than
        reading a second copy that could disagree.

        The renderer's write runs in one critical section and, on return,
        leaves the state it serves current, exactly as in
        :meth:`sync_camera`.  Because a projection flip is visually obvious, a
        stale served camera shows up as the view snapping back.

        No notify.  No ``render()``, no ``flush_wasm_state()``, no
        ``set_state``.
        """
        with self._vtk_lock:
            self._renderer.set_projection(parallel)

    def set_geometry_highlight(self, pick: GeometryPick) -> None:
        """Highlight pick's feature in the scene, or clear the highlight when not found.

        No store field: the highlight is transient view state, never saved or
        delivered.  The renderer's call does its own client push, without
        rebuilding the frontend, so there is no notify here.
        """
        with self._vtk_lock:
            self._renderer.show_geometry_highlight(pick)

    # =========================================================================
    # UI panel layout — coordinator surface
    #
    # Same shape as the widget toggles above, minus the renderer half: each
    # writes one store field under ``_vtk_lock`` and stops.  No ``IRenderer``
    # seam to fill, no notify — panel layout is browser-side chrome, and the
    # reasons are the same as above.
    #
    # Every value that arrives here is absolute, never relative.
    # =========================================================================

    def set_panel_top_left_panel_collapsed(self, collapsed: bool) -> None:
        """Record whether the top-left panel is collapsed."""
        with self._vtk_lock:
            self._ui_state.panel_top_left_panel_collapsed = collapsed

    def set_panel_top_right_panel_collapsed(self, collapsed: bool) -> None:
        """Record whether the top-right panel is collapsed."""
        with self._vtk_lock:
            self._ui_state.panel_top_right_panel_collapsed = collapsed

    def set_panel_top_right_legend_collapsed(self, collapsed: bool) -> None:
        """Record whether the top-right legend overlay is collapsed."""
        with self._vtk_lock:
            self._ui_state.panel_top_right_legend_collapsed = collapsed

    def set_panel_top_right_tab_index(self, tab_index: int) -> None:
        """Record which top-right tab is active.

        The value is stored opaquely and is never interpreted here; it is
        only ever handed back to the client's ``applyTabIndex``, which is where
        the range guard lives.
        """
        with self._vtk_lock:
            self._ui_state.panel_top_right_tab_index = tab_index

    def _restore_part_states(self, runtime_app_state: "RuntimeAppState") -> None:
        """
        Restore per-part state from a runtime app state, on the load path.

        Installs the part records of each dataset named in the supplied states, which
        are that dataset's current records overlaid with the loaded entries, one per
        part.  Then applies every part to this process's VTK pipeline through ``IRenderer``.
        Datasets the registry does not hold are skipped and logged.  Every other failure
        is a logged no-op.

        Callers must hold ``_vtk_lock``.
        """
        dataset_states = runtime_app_state.scene.dataset_states or {}

        self._dataset_registry.replace_part_states(dataset_states)

        for dataset_id, dataset_state in dataset_states.items():
            dataset = self._dataset_registry.datasets.get(dataset_id)
            if dataset is None:
                logger.warning(
                    "_restore_part_states: dataset %s is not registered; "
                    "its part state was not applied to the pipeline.", dataset_id
                )
                continue

            for part_id, part_state in dataset_state.part_states.items():
                self._apply_part_state(part_id, part_state)

    def _restore_scene_state(self, scene: RuntimeSceneState) -> None:
        """
        Write the resolved unit and the three widget toggles, on the load path.

        The unit is written unconditionally; the mapper has already resolved
        it against the server's current state.  Each toggle is written only
        when it differs from the server's current value: the mapper resolves
        an absent file field to the current one, so a no-op restore of an
        unnamed toggle would otherwise still re-apply and re-serialize it --
        for edges, every registered part's actor property -- interleaving
        unrelated writes between the camera and plane steps
        :meth:`_restore_view_state` performs next.  A toggle the file does
        change still goes through its coordinator, store first, renderer
        second.

        ``orthographic_enabled`` is not written.  Projection arrives on the
        camera, restored by :meth:`_restore_view_state`.

        Callers must hold ``_vtk_lock``.
        """
        self._dataset_registry.set_unit(scene.unit)
        if scene.cross_section_enabled != self._cross_section_enabled:
            self.set_cross_section_visibility(scene.cross_section_enabled)
        if scene.edges_enabled != self._edges_enabled:
            self.set_edges_visible(scene.edges_enabled)
        if scene.bounding_box_enabled != self._bounding_box_enabled:
            self.set_bounding_box_visibility(scene.bounding_box_enabled)
        if scene.simulation_time_in_view_enabled != self._simulation_time_in_view_enabled:
            self.set_simulation_time_in_view(scene.simulation_time_in_view_enabled)

    def _restore_view_state(self, view: RuntimeViewState) -> None:
        """
        Write the resolved plane and camera, on the load path.

        Each goes through its coordinator, which writes the renderer's record
        and the VTK objects; the renderer leaves the state it serves current
        on return, so a client rebuilt from server state gets them.  Must
        precede the render step.

        A ``None`` record is skipped: the renderer had none to resolve against
        and the file supplied none, so there is nothing to write.

        Callers must hold ``_vtk_lock``.
        """
        if view.cross_section is not None:
            self.sync_cross_section_plane(view.cross_section.origin, view.cross_section.normal)
        if view.camera is not None:
            self.sync_camera(view.camera)

    def _restore_ui_state(self, ui: RuntimeUIState) -> None:
        """
        Replace the UI record with a copy of the resolved one, on the load path.

        Callers must hold ``_vtk_lock``.
        """
        self._ui_state = ui.model_copy()

    def _apply_part_state(self, part_id: int, part_state: RuntimePartProperties) -> None:
        """
        Apply one part record to the pipeline, every field; caller holds ``_vtk_lock``.
        """
        self._renderer.apply_visibility(part_id, part_state.visible)
        self._renderer.apply_opacity(part_id, part_state.opacity)

        rgb = part_state.diffuse_rgb
        self._renderer.apply_diffuse_color(part_id, rgb[0], rgb[1], rgb[2])
        self._renderer.apply_selected(part_id, part_state.selected, rgb)

        self._apply_part_color_variable(part_id, part_state)

    def _apply_part_color_variable(self, part_id: int, part_state: RuntimePartProperties) -> None:
        """
        Apply one part's color-variable reference through the resolve helper, or clear it.

        No reference clears the mapper.  A reference resolves against the
        held records, which must already be current when this runs.  A
        refused reference is a logged no-op; the mapper is re-serialized
        after an applied or cleared one.
        """
        reference = part_state.color_variable
        if reference is None:
            self._renderer.clear_color_variable(part_id)
            return

        binding = self._resolve_color_variable(
            part_id, reference.variable_id, reference.variable_component
        )
        if binding is None:
            return
        binding.apply_to(self._renderer)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _initialize_scene_graph(self):
        """Initialize an empty scene graph."""
        self._scene_graph = VisorSceneGraph()

    def _initialize_dataset_registry(self) -> VisorDatasetRegistry:
        """Initialize the dataset registry to manage datasets in the scene."""
        return VisorDatasetRegistry()

    def _update_widget_bounds(self):
        """Update the cross-section and bounding box widgets with the current scene graph bounds."""
        self._renderer.update_bounds(self._scene_graph.bounds)

    def _update_actor_count(self):
        """Update the bounding box widget with the current part-node count."""
        self._renderer.update_actor_count(self._scene_graph.descendant_part_count())


    def _build_scene_graph_state(self):
        """Assemble the pure scene-graph ``SceneGraphNodeInfo`` tree.

        Structure and metadata only, read from the scene-graph nodes. Renderer
        handles live entirely on the renderer's annotation
        (:meth:`IRenderer.build_renderer_annotation`); this method never reads
        the renderer.
        """
        return SceneGraphStateBuilder(self._scene_graph).build()


