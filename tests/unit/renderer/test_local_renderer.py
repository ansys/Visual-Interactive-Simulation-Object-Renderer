"""
Unit tests for IRenderer / VisorLocalRenderer.

Coverage targets
----------------
1.  Node lifecycle  -- register_node / deregister_node (the non-trivial seam).
2.  Interface conformance -- NullRenderer and VisorLocalRenderer both satisfy
    IRenderer's abstract contract.
3.  Per-part visual mutations -- visibility, opacity, diffuse colour,
    selection and colour variable all resolve the pipeline and delegate to
    VtkNodePipeline (their VTK effects are asserted in
    tests/unit/vtk/test_node_pipeline.py), then re-serialize the object they
    wrote; edge visibility fans out over every pipeline and re-serializes
    each property.
4.  Camera -- reset_camera, sync_camera / get_camera_state, set_projection,
    each re-serializing the active camera without notifying the client.
5.  Render / flush delegation.
6.  Cross-section plane -- the record, the two VTK writes, the two-id
    re-serialization, and the seed.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from vtkmodules.vtkCommonCore import vtkFloatArray
from vtkmodules.vtkCommonDataModel import vtkPlane
from vtkmodules.vtkFiltersSources import vtkSphereSource
from vtkmodules.vtkRenderingCore import vtkCamera, vtkRenderWindowInteractor

from ansys.visor.viewer.core.visor_enums import VisorVtkVariableType
from ansys.visor.viewer.models.common.visor_camera_state import VisorCameraState
from ansys.visor.viewer.models.runtime.picking.geometry_pick import NoGeometryPick, VertexPick
from ansys.visor.viewer.renderer.base import IRenderer
from ansys.visor.viewer.renderer.local_renderer import VisorLocalRenderer
from ansys.visor.viewer.renderer.null_renderer import NullRenderer
from ansys.visor.viewer.vtk.node_pipeline import VtkNodePipeline
from ansys.visor.viewer.vtk.widgets.visor_cross_section import VisorCrossSectionWidget

# ---------------------------------------------------------------------------
# Camera double
#
# Hand-written rather than a MagicMock: reset_camera reads the active camera
# back into a VisorCameraState, and pydantic rejects Mock attributes.
#
# No literal below matches a vtkCamera construction default -- view angle 30.0
# is the trap -- so an assertion against these values can still fail if the
# double is ever pointed at a real vtkRenderer.
# ---------------------------------------------------------------------------

CAMERA_DOUBLE_POSITION = [11.0, 12.0, 13.0]
CAMERA_DOUBLE_FOCAL_POINT = [14.0, 15.0, 16.0]
CAMERA_DOUBLE_VIEW_UP = [17.0, 18.0, 19.0]
CAMERA_DOUBLE_CLIPPING_RANGE = [21.0, 22.0]
CAMERA_DOUBLE_PARALLEL_PROJECTION = 1
CAMERA_DOUBLE_VIEW_ANGLE = 23.0
CAMERA_DOUBLE_PARALLEL_SCALE = 24.0


class _CameraDouble:
    """Stand-in for vtkCamera.

    Getters return the literals above, so ``_read_pipeline_camera`` produces a
    valid VisorCameraState.  Setters append to ``calls`` so
    ``_write_camera_fields`` can be asserted on by value *and* by order.
    """

    def __init__(self):
        self.calls = []

    # -- getters, read by _read_pipeline_camera --

    def GetPosition(self): # noqa: N802
        return tuple(CAMERA_DOUBLE_POSITION)

    def GetFocalPoint(self): # noqa: N802
        return tuple(CAMERA_DOUBLE_FOCAL_POINT)

    def GetViewUp(self): # noqa: N802
        return tuple(CAMERA_DOUBLE_VIEW_UP)

    def GetClippingRange(self): # noqa: N802
        return tuple(CAMERA_DOUBLE_CLIPPING_RANGE)

    def GetParallelProjection(self): # noqa: N802
        return CAMERA_DOUBLE_PARALLEL_PROJECTION

    def GetViewAngle(self): # noqa: N802
        return CAMERA_DOUBLE_VIEW_ANGLE

    def GetParallelScale(self): # noqa: N802
        return CAMERA_DOUBLE_PARALLEL_SCALE

    # -- setters, written by _write_camera_fields --

    def SetPosition(self, value): # noqa: N802
        self.calls.append(("SetPosition", value))

    def SetFocalPoint(self, value): # noqa: N802
        self.calls.append(("SetFocalPoint", value))

    def SetViewUp(self, value): # noqa: N802
        self.calls.append(("SetViewUp", value))

    def SetClippingRange(self, value): # noqa: N802
        self.calls.append(("SetClippingRange", value))

    def SetParallelProjection(self, value): # noqa: N802
        self.calls.append(("SetParallelProjection", value))

    def SetViewAngle(self, value): # noqa: N802
        self.calls.append(("SetViewAngle", value))

    def SetParallelScale(self, value): # noqa: N802
        self.calls.append(("SetParallelScale", value))


# ---------------------------------------------------------------------------
# Object-manager id literals
#
# One literal per object, so asserting ACTIVE_CAMERA_WASM_ID fails -- rather
# than coincides -- if production names the render window, the renderer, the
# interactor or the picker instead.  The render window keeps its own literal
# so a revert to the previous call shape fails by name, not as the catch-all.
# ---------------------------------------------------------------------------

RENDER_WINDOW_WASM_ID = 8150001
ACTIVE_CAMERA_WASM_ID = 8150002
WRONG_OBJECT_WASM_ID = 8150999

# One literal per part object, so a re-serialization that names the actor
# where the property was written -- or the mapper, or another part's
# property -- fails by id rather than coinciding.
MAPPER_WASM_ID = 8150003
ACTOR_WASM_ID = 8150004
PROPERTY_WASM_ID = 8150005
SECOND_PROPERTY_WASM_ID = 8150006


def _real_pipeline() -> VtkNodePipeline:
    """A real VtkNodePipeline over a sphere, so recorded values are real VTK reads."""
    source = vtkSphereSource()
    source.Update()
    return VtkNodePipeline.from_dataset(source.GetOutput())


def _record_served(renderer, readers: dict) -> list:
    """Key ``GetId`` on *readers*' objects and record ``(id, read())`` at each re-serialization.

    *readers* maps an id literal to ``(vtk_object, read)``.  Any other object
    resolves to ``WRONG_OBJECT_WASM_ID`` and is recorded with ``None``, so a
    re-serialization of the wrong object shows up in the list by id.
    """
    renderer._object_manager.GetId.side_effect = lambda obj: next(
        (object_id for object_id, (o, _) in readers.items() if o is obj),
        WRONG_OBJECT_WASM_ID,
    )
    recorded = []
    renderer._object_manager.UpdateStateFromObject.side_effect = lambda object_id: (
        recorded.append(
            (object_id, readers[object_id][1]() if object_id in readers else None)
        )
    )
    return recorded


def _install_real_camera(renderer) -> vtkCamera:
    """Make a real vtkCamera the active camera, keyed to ACTIVE_CAMERA_WASM_ID."""
    camera = vtkCamera()
    renderer._vtk_renderer.GetActiveCamera.return_value = camera
    renderer._object_manager.GetId.side_effect = (
        lambda obj: ACTIVE_CAMERA_WASM_ID
        if obj is camera
        else RENDER_WINDOW_WASM_ID
        if obj is renderer._render_window
        else WRONG_OBJECT_WASM_ID
    )
    return camera



# ---------------------------------------------------------------------------
# Fixture: VisorLocalRenderer with all VTK infrastructure mocked
# ---------------------------------------------------------------------------

@pytest.fixture
def renderer():
    """VisorLocalRenderer whose every VTK sub-system is a MagicMock.

    Each ``_initialize_*`` method is patched so that no real VTK render window,
    interactor, LocalView, or widget is created.  The resulting object has fully
    controllable mock attributes (``_vtk_renderer``, ``_cross_section_widget``,
    etc.) that each test can configure independently.
    """
    mock_server = MagicMock()
    mock_server.state = {}

    vtk_renderer = MagicMock(name="vtk_renderer")
    # _read_pipeline_camera feeds pydantic, which rejects Mock attributes.
    vtk_renderer.GetActiveCamera.return_value = _CameraDouble()
    render_window = MagicMock(name="render_window")
    interactor = MagicMock(name="interactor")
    local_view = MagicMock(name="local_view")
    orientation_widget = MagicMock(name="orientation_widget")
    cross_section_widget = MagicMock(name="cross_section_widget")
    bounding_box_widget = MagicMock(name="bounding_box_widget")

    with (
        patch.object(VisorLocalRenderer, "_initialize_vtk_renderer", return_value=vtk_renderer),
        patch.object(VisorLocalRenderer, "_initialize_render_window", return_value=render_window),
        patch.object(VisorLocalRenderer, "_initialize_render_window_interactor", return_value=interactor),
        patch.object(VisorLocalRenderer, "_initialize_local_view", return_value=local_view),
        patch.object(VisorLocalRenderer, "_initialize_orientation_widget", return_value=orientation_widget),
        patch.object(VisorLocalRenderer, "_initialize_cross_section_widget", return_value=cross_section_widget),
        patch.object(VisorLocalRenderer, "_initialize_bounding_box_widget", return_value=bounding_box_widget),
    ):
        r = VisorLocalRenderer(mock_server)

    # Init adds the geometry highlight's actor; tests count part actors only.
    vtk_renderer.AddActor.reset_mock()
    return r


# ===========================================================================
# 1.  Interface conformance
# ===========================================================================

class TestInterfaceConformance:
    def test_null_renderer_instantiates_without_type_error(self):
        """NullRenderer satisfies IRenderer's full abstract set."""
        r = NullRenderer()
        assert isinstance(r, IRenderer)

    def test_local_renderer_has_no_remaining_abstract_methods(self):
        """VisorLocalRenderer provides a concrete body for every @abstractmethod."""
        assert not VisorLocalRenderer.__abstractmethods__

    def test_null_renderer_has_no_remaining_abstract_methods(self):
        assert not NullRenderer.__abstractmethods__


# ===========================================================================
# 2.  Node lifecycle  (register_node / deregister_node)
# ===========================================================================

class TestNodeLifecycle:

    # ------------------------------------------------------------------
    # register_node
    # ------------------------------------------------------------------

    def test_register_node_calls_from_dataset_with_node_dataset(self, renderer):
        """register_node builds the pipeline from the node's dataset."""
        node = MagicMock()
        node.id = 10
        dataset = MagicMock(name="dataset")
        mock_pipe = MagicMock(name="pipeline")

        with patch(
            "ansys.visor.viewer.renderer.pipeline_renderer.VtkNodePipeline.from_dataset",
            return_value=mock_pipe,
        ) as mock_from_ds:
            renderer.register_node(node, dataset)

        mock_from_ds.assert_called_once_with(dataset)

    def test_register_node_stores_pipeline_keyed_by_node_id(self, renderer):
        """Pipeline is registered under node.id in the internal registry."""
        node = MagicMock()
        node.id = 99
        mock_pipe = MagicMock(name="pipeline")

        with patch(
            "ansys.visor.viewer.renderer.pipeline_renderer.VtkNodePipeline.from_dataset",
            return_value=mock_pipe,
        ):
            renderer.register_node(node, MagicMock())

        assert renderer._pipelines[99] is mock_pipe

    def test_register_node_attaches_cross_section_clipping_plane(self, renderer):
        """Pipeline's clipping plane is set to the cross-section widget's plane."""
        node = MagicMock()
        node.id = 7
        mock_pipe = MagicMock(name="pipeline")

        with patch(
            "ansys.visor.viewer.renderer.pipeline_renderer.VtkNodePipeline.from_dataset",
            return_value=mock_pipe,
        ):
            renderer.register_node(node, MagicMock())

        mock_pipe.set_clipping_plane.assert_called_once_with(
            renderer._cross_section_widget.plane
        )

    def test_register_node_disables_scalar_visibility(self, renderer):
        """Mapper scalar visibility is turned off immediately after pipeline creation."""
        node = MagicMock()
        node.id = 5
        mock_pipe = MagicMock(name="pipeline")

        with patch(
            "ansys.visor.viewer.renderer.pipeline_renderer.VtkNodePipeline.from_dataset",
            return_value=mock_pipe,
        ):
            renderer.register_node(node, MagicMock())

        mock_pipe.mapper.SetScalarVisibility.assert_called_once_with(False)

    def test_register_node_adds_actor_to_vtk_renderer(self, renderer):
        """Actor is added to the VTK renderer so it appears in the scene."""
        node = MagicMock()
        node.id = 3
        mock_pipe = MagicMock(name="pipeline")

        with patch(
            "ansys.visor.viewer.renderer.pipeline_renderer.VtkNodePipeline.from_dataset",
            return_value=mock_pipe,
        ):
            renderer.register_node(node, MagicMock())

        renderer._vtk_renderer.AddActor.assert_called_once_with(mock_pipe.actor)

    def test_register_node_is_idempotent(self, renderer):
        """Calling register_node twice for the same node does not create a duplicate."""
        node = MagicMock()
        node.id = 1
        mock_pipe = MagicMock(name="pipeline")

        with patch(
            "ansys.visor.viewer.renderer.pipeline_renderer.VtkNodePipeline.from_dataset",
            return_value=mock_pipe,
        ) as mock_from_ds:
            renderer.register_node(node, MagicMock())
            renderer.register_node(node, MagicMock())  # second call -- must be ignored

        # Pipeline factory called only once; registry still has exactly one entry.
        mock_from_ds.assert_called_once()
        assert len(renderer._pipelines) == 1
        # Actor attached only once.
        renderer._vtk_renderer.AddActor.assert_called_once()

    # ------------------------------------------------------------------
    # deregister_node
    # ------------------------------------------------------------------

    def test_deregister_node_removes_actor_from_vtk_renderer(self, renderer):
        """deregister_node removes the actor from the VTK renderer."""
        node_id = 20
        mock_pipe = MagicMock(name="pipeline")
        renderer._pipelines[node_id] = mock_pipe

        renderer.deregister_node(node_id)

        renderer._vtk_renderer.RemoveActor.assert_called_once_with(mock_pipe.actor)

    def test_deregister_node_removes_pipeline_from_registry(self, renderer):
        """Pipeline is gone from the registry after deregistration."""
        node_id = 21
        renderer._pipelines[node_id] = MagicMock(name="pipeline")

        renderer.deregister_node(node_id)

        assert node_id not in renderer._pipelines

    def test_deregister_node_silently_ignores_unknown_id(self, renderer):
        """deregister_node is a no-op when the node was never registered."""
        renderer.deregister_node(9999)  # must not raise
        renderer._vtk_renderer.RemoveActor.assert_not_called()

    def test_register_then_deregister_leaves_empty_registry(self, renderer):
        """Full lifecycle: register one node then deregister it; registry is empty."""
        node = MagicMock()
        node.id = 55
        mock_pipe = MagicMock(name="pipeline")

        with patch(
            "ansys.visor.viewer.renderer.pipeline_renderer.VtkNodePipeline.from_dataset",
            return_value=mock_pipe,
        ):
            renderer.register_node(node, MagicMock())

        renderer.deregister_node(55)

        assert renderer._pipelines == {}
        renderer._vtk_renderer.RemoveActor.assert_called_once_with(mock_pipe.actor)

    # ------------------------------------------------------------------
    # deregister_all
    # ------------------------------------------------------------------

    def test_deregister_all_empties_registry_and_detaches_all_actors(self, renderer):
        """deregister_all removes every pipeline and detaches every actor."""
        mock_pipe_1 = MagicMock(name="pipeline1")
        mock_pipe_2 = MagicMock(name="pipeline2")
        renderer._pipelines[1] = mock_pipe_1
        renderer._pipelines[2] = mock_pipe_2

        renderer.deregister_all()

        assert renderer._pipelines == {}
        renderer._vtk_renderer.RemoveActor.assert_any_call(mock_pipe_1.actor)
        renderer._vtk_renderer.RemoveActor.assert_any_call(mock_pipe_2.actor)
        assert renderer._vtk_renderer.RemoveActor.call_count == 2

    # ------------------------------------------------------------------
    # pick locators
    # ------------------------------------------------------------------

    def test_register_node_queues_a_pick_locator(self, renderer):
        """A newly registered part waits for its pick locator."""
        node = MagicMock()
        node.id = 4

        with patch(
            "ansys.visor.viewer.renderer.pipeline_renderer.VtkNodePipeline.from_dataset",
            return_value=MagicMock(name="pipeline"),
        ):
            renderer.register_node(node, MagicMock())

        assert renderer.has_pending_locators is True

    def test_deregister_node_drops_the_queued_pick_locator(self, renderer):
        """A deregistered part no longer waits for a pick locator."""
        node = MagicMock()
        node.id = 4

        with patch(
            "ansys.visor.viewer.renderer.pipeline_renderer.VtkNodePipeline.from_dataset",
            return_value=MagicMock(name="pipeline"),
        ):
            renderer.register_node(node, MagicMock())
        renderer.deregister_node(4)

        assert renderer.has_pending_locators is False

    def test_build_next_locator_builds_a_registered_part(self, renderer):
        """A registered real part gets a fresh locator after one build step, and none remains queued."""
        renderer._cross_section_widget.plane = vtkPlane()
        node = MagicMock()
        node.id = 8
        source = vtkSphereSource()
        source.Update()
        renderer.register_node(node, source.GetOutput())

        assert renderer.build_next_locator() is True
        assert renderer.has_pending_locators is False
        assert renderer.build_next_locator() is False
        mapper_input = renderer._pipelines[8].mapper.GetInputDataObject(0, 0)
        assert renderer._locators.locator_for(8, mapper_input) is not None


# ===========================================================================
# 3a-bis.  Scene-wide widget state: set_edges_visible
#
#      The VTK effect lives on VtkNodePipeline and is asserted in
#      tests/unit/vtk/test_node_pipeline.py.  What is asserted here is the
#      fan-out: every registered pipeline, no node-id resolution, and no
#      guard branch for an empty registry.
# ===========================================================================

class TestGlobalEdgeVisibility:

    def test_set_edges_visible_fans_out_over_every_pipeline(self, renderer):
        """Every registered pipeline is told, with the value as given.

        Three pipelines under non-contiguous ids, so a body that iterated a
        range or resolved a node id rather than iterating the registry's
        values fails here.
        """
        pipes = {4: MagicMock(name="pipe-4"), 9: MagicMock(name="pipe-9"),
                 17: MagicMock(name="pipe-17")}
        renderer._pipelines.update(pipes)

        assert renderer.set_edges_visible(True) is None

        for pipe in pipes.values():
            pipe.set_edge_visibility.assert_called_once_with(True)

    def test_set_edges_visible_with_no_pipelines_is_a_no_op(self, renderer):
        """An empty scene is a no-op by iteration, not by guard.

        Pinned because the contract says there is no logged-no-op branch here:
        a later session adding one would be adding a branch that can only ever
        be wrong, and this test says the empty case is already handled.
        """
        renderer._pipelines.clear()

        with patch(
            "ansys.visor.viewer.renderer.pipeline_renderer.logger"
        ) as mock_logger:
            assert renderer.set_edges_visible(True) is None

        assert mock_logger.debug.call_count == 0
        assert mock_logger.warning.call_count == 0

    def test_set_edges_visible_serves_every_part_properly(self, renderer):
        """Every part's property is re-serialized by its own id, each with the flag already written.

        Two real pipelines, each property keyed to its own literal, seeded with
        edges off.  Compared as a sorted list so the pin is on "every part,
        once, with the new value", not on registry iteration order.
        """
        first, second = _real_pipeline(), _real_pipeline()
        first_prop, second_prop = first.actor.GetProperty(), second.actor.GetProperty()
        first_prop.SetEdgeVisibility(0)
        second_prop.SetEdgeVisibility(0)
        renderer._pipelines.update({4: first, 9: second})
        recorded = _record_served(renderer, {
            PROPERTY_WASM_ID: (first_prop, first_prop.GetEdgeVisibility),
            SECOND_PROPERTY_WASM_ID: (second_prop, second_prop.GetEdgeVisibility),
        })

        renderer.set_edges_visible(True)

        assert sorted(recorded) == [(PROPERTY_WASM_ID, 1), (SECOND_PROPERTY_WASM_ID, 1)]


# ===========================================================================
# 3b.  Delegated apply bodies: visibility, opacity, diffuse colour,
#      selection, colour variable
#
#      The VTK effects of these live on VtkNodePipeline and are asserted in
#      tests/unit/vtk/test_node_pipeline.py.  What is asserted here is that
#      the renderer resolved the pipeline and delegated with the arguments
#      it was given, and that an unknown node id is a logged no-op.
# ===========================================================================

class TestDelegatedApplyBodies:

    # ------------------------------------------------------------------
    # apply_visibility
    # ------------------------------------------------------------------

    def test_apply_visibility_delegates_to_pipeline(self, renderer):
        """The visibility flag is passed straight through."""
        pipe = MagicMock(name="pipeline")
        renderer._pipelines[4] = pipe

        renderer.apply_visibility(4, True)

        pipe.set_visibility.assert_called_once_with(True)

    def test_apply_visibility_unknown_node_id_is_logged_no_op(self, renderer):
        """An unregistered node id logs at debug, does not raise, delegates nothing."""
        pipe = MagicMock(name="pipeline")
        renderer._pipelines[4] = pipe

        with patch(
            "ansys.visor.viewer.renderer.pipeline_renderer.logger"
        ) as mock_logger:
            renderer.apply_visibility(9999, False)  # must not raise

        mock_logger.debug.assert_called_once()
        pipe.set_visibility.assert_not_called()

    # ------------------------------------------------------------------
    # apply_opacity
    # ------------------------------------------------------------------

    def test_apply_opacity_delegates_to_pipeline(self, renderer):
        """The opacity value is passed straight through."""
        pipe = MagicMock(name="pipeline")
        renderer._pipelines[4] = pipe

        renderer.apply_opacity(4, 0.25)

        pipe.set_opacity.assert_called_once_with(0.25)

    def test_apply_opacity_unknown_node_id_is_logged_no_op(self, renderer):
        """An unregistered node id logs at debug, does not raise, delegates nothing."""
        pipe = MagicMock(name="pipeline")
        renderer._pipelines[4] = pipe

        with patch(
            "ansys.visor.viewer.renderer.pipeline_renderer.logger"
        ) as mock_logger:
            renderer.apply_opacity(9999, 0.25)  # must not raise

        mock_logger.debug.assert_called_once()
        pipe.set_opacity.assert_not_called()

    # ------------------------------------------------------------------
    # apply_diffuse_color
    # ------------------------------------------------------------------

    def test_apply_diffuse_color_delegates_to_pipeline(self, renderer):
        """r, g, b are passed straight through."""
        pipe = MagicMock(name="pipeline")
        renderer._pipelines[4] = pipe

        renderer.apply_diffuse_color(4, 1.0, 0.0, 0.0)

        pipe.set_diffuse_color.assert_called_once_with(1.0, 0.0, 0.0)

    def test_apply_diffuse_color_unknown_node_id_is_logged_no_op(self, renderer):
        """An unregistered node id logs at debug, does not raise, delegates nothing."""
        pipe = MagicMock(name="pipeline")
        renderer._pipelines[4] = pipe

        with patch(
            "ansys.visor.viewer.renderer.pipeline_renderer.logger"
        ) as mock_logger:
            renderer.apply_diffuse_color(9999, 1.0, 0.0, 0.0)  # must not raise

        mock_logger.debug.assert_called_once()
        pipe.set_diffuse_color.assert_not_called()

    # ------------------------------------------------------------------
    # apply_selected
    # ------------------------------------------------------------------

    def test_apply_selected_delegates_to_pipeline(self, renderer):
        """Selection state and the given colour are passed straight through."""
        pipe = MagicMock(name="pipeline")
        renderer._pipelines[4] = pipe

        renderer.apply_selected(4, True, [1.0, 0.0, 0.0])

        pipe.set_selected.assert_called_once_with(True, [1.0, 0.0, 0.0])

    def test_apply_selected_unknown_node_id_is_logged_no_op(self, renderer):
        """An unregistered node id logs at debug, does not raise, delegates nothing."""
        pipe = MagicMock(name="pipeline")
        renderer._pipelines[4] = pipe

        with patch(
            "ansys.visor.viewer.renderer.pipeline_renderer.logger"
        ) as mock_logger:
            renderer.apply_selected(9999, True, [1.0, 0.0, 0.0])  # must not raise

        mock_logger.debug.assert_called_once()
        pipe.set_selected.assert_not_called()

    # ------------------------------------------------------------------
    # apply_color_variable
    # ------------------------------------------------------------------

    def test_apply_color_variable_delegates_with_given_arguments(self, renderer):
        """The association is forwarded unchanged with the array, component and range."""
        pipe = MagicMock(name="pipeline")
        renderer._pipelines[4] = pipe

        renderer.apply_color_variable(
            4, VisorVtkVariableType.POINT, "pressure", 1, 0.0, 7.5
        )

        pipe.set_color_variable.assert_called_once_with(
            VisorVtkVariableType.POINT, "pressure", 1, 0.0, 7.5
        )

    def test_apply_color_variable_unknown_node_id_is_logged_no_op(self, renderer):
        """An unregistered node id logs at debug, does not raise, delegates nothing."""
        pipe = MagicMock(name="pipeline")
        renderer._pipelines[4] = pipe

        with patch(
            "ansys.visor.viewer.renderer.pipeline_renderer.logger"
        ) as mock_logger:
            renderer.apply_color_variable(
                9999, VisorVtkVariableType.POINT, "pressure", 1, 0.0, 7.5
            )  # must not raise

        mock_logger.debug.assert_called_once()
        pipe.set_color_variable.assert_not_called()

    def test_apply_color_variable_serializes_the_mapper_after_the_write(self, renderer):
        """The mapper is re-serialized by its own id, once, with the new range already written."""
        source = vtkSphereSource()
        source.Update()
        dataset = source.GetOutput()
        pressure = vtkFloatArray()
        pressure.SetName("pressure")
        pressure.SetNumberOfComponents(1)
        pressure.SetNumberOfTuples(dataset.GetNumberOfPoints())
        for i in range(dataset.GetNumberOfPoints()):
            pressure.SetTuple1(i, float(i))
        dataset.GetPointData().AddArray(pressure)
        pipe = VtkNodePipeline.from_dataset(dataset)
        pipe.mapper.SetScalarRange(11.0, 22.0)
        renderer._pipelines[4] = pipe
        renderer._object_manager.GetId.side_effect = (
            lambda obj: 8150003 if obj is pipe.mapper else WRONG_OBJECT_WASM_ID
        )
        recorded = []
        renderer._object_manager.UpdateStateFromObject.side_effect = (
            lambda object_id: recorded.append((object_id, tuple(pipe.mapper.GetScalarRange())))
        )

        renderer.apply_color_variable(
            4, VisorVtkVariableType.POINT, "pressure", 0, 2.0, 8.0
        )

        assert recorded == [(8150003, (2.0, 8.0))]

    # ------------------------------------------------------------------
    # clear_color_variable
    # ------------------------------------------------------------------

    def test_clear_color_variable_delegates_to_pipeline(self, renderer):
        pipe = MagicMock(name="pipeline")
        renderer._pipelines[4] = pipe

        renderer.clear_color_variable(4)

        pipe.clear_color_variable.assert_called_once_with()

    def test_clear_color_variable_unknown_node_id_is_logged_no_op(self, renderer):
        """An unregistered node id logs at debug, does not raise, delegates nothing."""
        pipe = MagicMock(name="pipeline")
        renderer._pipelines[4] = pipe

        with patch(
            "ansys.visor.viewer.renderer.pipeline_renderer.logger"
        ) as mock_logger:
            renderer.clear_color_variable(9999)  # must not raise

        mock_logger.debug.assert_called_once()
        pipe.clear_color_variable.assert_not_called()

    def test_clear_color_variable_serializes_the_mapper_after_the_write(self, renderer):
        """The mapper is re-serialized by its own id, once, with scalar colouring already off."""
        source = vtkSphereSource()
        source.Update()
        pipe = VtkNodePipeline.from_dataset(source.GetOutput())
        pipe.mapper.SetScalarVisibility(True)
        renderer._pipelines[4] = pipe
        renderer._object_manager.GetId.side_effect = (
            lambda obj: 8150003 if obj is pipe.mapper else WRONG_OBJECT_WASM_ID
        )
        recorded = []
        renderer._object_manager.UpdateStateFromObject.side_effect = (
            lambda object_id: recorded.append((object_id, pipe.mapper.GetScalarVisibility()))
        )

        renderer.clear_color_variable(4)

        assert recorded == [(8150003, 0)]

    # ------------------------------------------------------------------
    # What the client is served after each per-part write
    #
    # Real pipeline, ids keyed on object identity, the value read at the
    # moment of re-serialization.  Each seed differs from the value written,
    # so a re-serialization placed before the write records the seed.
    # ------------------------------------------------------------------

    def test_apply_visibility_serves_the_written_visibility(self, renderer):
        """The actor is re-serialized by its own id, once, with the visibility already written."""
        pipe = _real_pipeline()
        actor = pipe.actor
        actor.SetVisibility(1)
        renderer._pipelines[4] = pipe
        recorded = _record_served(renderer, {
            ACTOR_WASM_ID: (actor, actor.GetVisibility),
        })

        renderer.apply_visibility(4, False)

        assert recorded == [(ACTOR_WASM_ID, 0)]

    def test_apply_opacity_serves_the_written_opacity(self, renderer):
        """The property is re-serialized by its own id, once, with the opacity already written."""
        pipe = _real_pipeline()
        prop = pipe.actor.GetProperty()
        prop.SetOpacity(0.9)
        renderer._pipelines[4] = pipe
        recorded = _record_served(renderer, {
            ACTOR_WASM_ID: (pipe.actor, pipe.actor.GetVisibility),
            PROPERTY_WASM_ID: (prop, prop.GetOpacity),
        })

        renderer.apply_opacity(4, 0.25)

        assert recorded == [(PROPERTY_WASM_ID, 0.25)]

    def test_apply_diffuse_color_serves_the_written_color(self, renderer):
        """The property is re-serialized by its own id, once, with the colour already written."""
        pipe = _real_pipeline()
        prop = pipe.actor.GetProperty()
        prop.SetDiffuseColor(0.1, 0.2, 0.3)
        renderer._pipelines[4] = pipe
        recorded = _record_served(renderer, {
            ACTOR_WASM_ID: (pipe.actor, pipe.actor.GetVisibility),
            PROPERTY_WASM_ID: (prop, prop.GetDiffuseColor),
        })

        renderer.apply_diffuse_color(4, 0.75, 0.5, 0.25)

        assert recorded == [(PROPERTY_WASM_ID, (0.75, 0.5, 0.25))]

    def test_apply_selected_serves_the_written_lighting_terms(self, renderer):
        """The property is re-serialized by its own id, once, with every term set_selected writes.

        Diffuse, ambient, ambient colour and diffuse colour: the selected
        branch writes all four, and each is seeded to a value it does not
        write.  The selection ambient colour is the production constant,
        written out here as a literal.
        """
        pipe = _real_pipeline()
        prop = pipe.actor.GetProperty()
        prop.SetDiffuse(1.0)
        prop.SetAmbient(0.0)
        prop.SetAmbientColor(0.9, 0.9, 0.9)
        prop.SetDiffuseColor(0.1, 0.2, 0.3)
        renderer._pipelines[4] = pipe
        recorded = _record_served(renderer, {
            ACTOR_WASM_ID: (pipe.actor, pipe.actor.GetVisibility),
            PROPERTY_WASM_ID: (
                prop,
                lambda: (
                    prop.GetDiffuse(),
                    prop.GetAmbient(),
                    prop.GetAmbientColor(),
                    prop.GetDiffuseColor(),
                ),
            ),
        })

        renderer.apply_selected(4, True, [0.75, 0.5, 0.25])

        assert len(recorded) == 1
        object_id, (diffuse, ambient, ambient_color, diffuse_color) = recorded[0]
        assert object_id == PROPERTY_WASM_ID
        assert diffuse == 0.5
        assert ambient == 0.5
        assert ambient_color == pytest.approx((0 / 255, 62 / 255, 111 / 255))
        assert diffuse_color == (0.75, 0.5, 0.25)


# ===========================================================================
# 4.  Camera
# ===========================================================================

class TestCamera:
    def test_reset_camera_delegates_to_vtk_renderer(self, renderer):
        bounds = [0.0, 1.0, 0.0, 1.0, 0.0, 1.0]
        renderer.reset_camera(bounds)
        renderer._vtk_renderer.ResetCamera.assert_called_once_with(bounds)

    def test_get_camera_state_returns_none_initially(self, renderer):
        assert renderer.get_camera_state() is None

    def test_sync_camera_stores_state_for_get(self, renderer):
        cam = MagicMock(name="camera_state")
        renderer.sync_camera(cam)
        assert renderer.get_camera_state() is cam

    def test_reset_camera_writes_the_record(self, renderer):
        """The reset is authoritative and its result becomes the record.

        Pinned by a presence transition, never by values: what ResetCamera
        computes is a VTK product, and no assertion may rest on one.
        """
        assert renderer.get_camera_state() is None

        renderer.reset_camera([0.0, 1.0, 0.0, 1.0, 0.0, 1.0])

        assert renderer.get_camera_state() is not None

    def test_reset_camera_record_is_read_from_the_active_camera(self, renderer):
        """The record is read back from the pipeline, not invented.

        The renderer's ``_vtk_renderer`` is a MagicMock, so ResetCamera
        computes nothing; every expected value here is a hand-written literal
        carried by the camera double, not a value VTK produced.

        This is the only assertion in the suite that can distinguish "read the
        pipeline" from "wrote a constant".  A manual refresh check cannot: the
        refresh reads the pipeline camera, which ResetCamera frames correctly
        whatever went into the record.
        """
        renderer.reset_camera([0.0, 1.0, 0.0, 1.0, 0.0, 1.0])

        record = renderer.get_camera_state()
        assert record.position == CAMERA_DOUBLE_POSITION
        assert record.focal_point == CAMERA_DOUBLE_FOCAL_POINT
        assert record.view_up == CAMERA_DOUBLE_VIEW_UP
        assert record.clipping_range == CAMERA_DOUBLE_CLIPPING_RANGE
        assert record.parallel_projection is True
        assert record.view_angle == CAMERA_DOUBLE_VIEW_ANGLE
        assert record.parallel_scale == CAMERA_DOUBLE_PARALLEL_SCALE

    def test_sync_camera_projects_onto_the_pipeline_camera(self, renderer):
        """The record is projected onto the pipeline camera, in setter order.

        Every expected value is a hand-written literal, chosen distinct from
        the camera double's getters so that a projection reading the pipeline
        instead of the argument would fail rather than coincide.
        """
        camera_state = VisorCameraState(
            position=[1.0, 2.0, 3.0],
            focal_point=[4.0, 5.0, 6.0],
            view_up=[0.0, 0.0, 1.0],
            clipping_range=[7.0, 8.0],
            parallel_projection=False,
            view_angle=31.0,
            parallel_scale=9.0,
        )

        renderer.sync_camera(camera_state)

        camera = renderer._vtk_renderer.GetActiveCamera.return_value
        assert camera.calls == [
            ("SetPosition", [1.0, 2.0, 3.0]),
            ("SetFocalPoint", [4.0, 5.0, 6.0]),
            ("SetViewUp", [0.0, 0.0, 1.0]),
            ("SetClippingRange", [7.0, 8.0]),
            ("SetParallelProjection", False),
            ("SetViewAngle", 31.0),
            ("SetParallelScale", 9.0),
        ]

    def test_sync_camera_stores_the_object_without_copying(self, renderer):
        """Object identity is contractual: no defensive copy on the way in."""
        cam = VisorCameraState(
            position=[1.0, 2.0, 3.0],
            focal_point=[4.0, 5.0, 6.0],
            view_up=[0.0, 0.0, 1.0],
            clipping_range=[7.0, 8.0],
            parallel_projection=False,
            view_angle=31.0,
            parallel_scale=9.0,
        )

        renderer.sync_camera(cam)

        assert renderer.get_camera_state() is cam

    # -- what the client is served after each camera write ------------------
    #
    # A real vtkCamera installed as the active camera, keyed to
    # ACTIVE_CAMERA_WASM_ID; every other object resolves to a different
    # literal, so naming the render window or the renderer fails by id.  The
    # value is read at the moment of re-serialization, and every seed differs
    # from what the call writes.

    def test_sync_camera_serves_the_written_camera(self, renderer):
        """The camera is re-serialized by its own id, once, with the projection already written."""
        camera = _install_real_camera(renderer)
        camera.SetPosition(51.0, 52.0, 53.0)
        camera.SetFocalPoint(54.0, 55.0, 56.0)
        camera.SetParallelProjection(1)
        camera.SetViewAngle(41.0)
        camera.SetParallelScale(19.0)
        recorded = []
        renderer._object_manager.UpdateStateFromObject.side_effect = lambda object_id: (
            recorded.append((
                object_id,
                camera.GetPosition(),
                camera.GetFocalPoint(),
                camera.GetParallelProjection(),
                camera.GetViewAngle(),
                camera.GetParallelScale(),
            ))
        )

        renderer.sync_camera(VisorCameraState(
            position=[1.0, 2.0, 3.0],
            focal_point=[4.0, 5.0, 6.0],
            view_up=[0.0, 0.0, 1.0],
            clipping_range=[7.0, 8.0],
            parallel_projection=False,
            view_angle=31.0,
            parallel_scale=9.0,
        ))

        assert recorded == [
            (ACTIVE_CAMERA_WASM_ID, (1.0, 2.0, 3.0), (4.0, 5.0, 6.0), 0, 31.0, 9.0)
        ]

    def test_reset_camera_serves_the_reset_camera(self, renderer):
        """The camera is re-serialized by its own id, once, after the reset wrote it.

        The VTK renderer is a MagicMock, so ``ResetCamera`` computes nothing;
        its side effect writes a hand-written position instead, and that
        literal is what must be served.  No assertion rests on a value VTK
        computed.
        """
        camera = _install_real_camera(renderer)
        camera.SetPosition(51.0, 52.0, 53.0)
        renderer._vtk_renderer.ResetCamera.side_effect = (
            lambda bounds: camera.SetPosition(41.0, 42.0, 43.0)
        )
        recorded = []
        renderer._object_manager.UpdateStateFromObject.side_effect = lambda object_id: (
            recorded.append((object_id, camera.GetPosition()))
        )

        renderer.reset_camera([0.0, 1.0, 0.0, 1.0, 0.0, 1.0])

        assert recorded == [(ACTIVE_CAMERA_WASM_ID, (41.0, 42.0, 43.0))]

    def test_set_projection_serves_the_written_projection(self, renderer):
        """The camera is re-serialized by its own id, once, with the projection already written."""
        camera = _install_real_camera(renderer)
        camera.SetParallelProjection(0)
        recorded = []
        renderer._object_manager.UpdateStateFromObject.side_effect = lambda object_id: (
            recorded.append((object_id, camera.GetParallelProjection()))
        )

        renderer.set_projection(True)

        assert recorded == [(ACTIVE_CAMERA_WASM_ID, 1)]

    def test_sync_camera_does_not_notify_the_client(self, renderer):
        """Serialise without pushing -- the whole reason this is not a flush.

        ``LocalView.update`` serialises *and* fires the client-side update,
        which rebuilds the scene and races the ``set_state`` that follows on
        the load path.  The scene-level no-notify tests stub the renderer's
        ``render`` and ``flush_wasm_state`` but not ``LocalView.update``, so a
        renderer that called it directly is caught only here.
        """
        renderer.sync_camera(VisorCameraState(
            position=[1.0, 2.0, 3.0],
            focal_point=[4.0, 5.0, 6.0],
            view_up=[0.0, 0.0, 1.0],
            clipping_range=[7.0, 8.0],
            parallel_projection=False,
            view_angle=31.0,
            parallel_scale=9.0,
        ))

        renderer._local_view.update.assert_not_called()

    # -- set_projection -----------------------------------------------------
    #
    # The record half and the pipeline half are separate tests, and the
    # None-record path is two more: either half can silently do nothing while
    # the other succeeds, and the None path's two halves fail for different
    # reasons -- a seeded record is data loss deferred, a guarded pipeline
    # write is a projection that never reaches the view.

    def test_set_projection_writes_the_record_in_place_preserving_identity(
        self, renderer
    ):
        """Record half: the same object, mutated, never replaced.

        This is the assertion that pins Option A against Option B.  Object
        identity through ``get_camera_state`` is contractual -- the
        ``sync_camera`` docstring says callers rely on it -- so a body that
        rebuilt the record with ``model_copy`` would satisfy the value
        assertion and fail the identity one, which is what makes the two
        separable here.

        The record is seeded through ``sync_camera`` from a hand-written
        camera whose ``parallel_projection`` is the literal ``False``, so the
        write is a visible transition rather than a coincidence.
        """
        seeded = VisorCameraState(
            position=[1.0, 2.0, 3.0],
            focal_point=[4.0, 5.0, 6.0],
            view_up=[0.0, 0.0, 1.0],
            clipping_range=[7.0, 8.0],
            parallel_projection=False,
            view_angle=31.0,
            parallel_scale=9.0,
        )
        renderer.sync_camera(seeded)
        before = renderer.get_camera_state()

        renderer.set_projection(True)

        after = renderer.get_camera_state()
        assert before is after
        assert after is seeded
        assert after.parallel_projection is True

    def test_set_projection_writes_false_to_the_record(self, renderer):
        """The other direction, so a body hard-coding ``True`` fails.

        Record half only.  The seed carries ``True`` so that ``False`` is a
        transition and not the value that was already there.
        """
        seeded = VisorCameraState(
            position=[1.0, 2.0, 3.0],
            focal_point=[4.0, 5.0, 6.0],
            view_up=[0.0, 0.0, 1.0],
            clipping_range=[7.0, 8.0],
            parallel_projection=True,
            view_angle=31.0,
            parallel_scale=9.0,
        )
        renderer.sync_camera(seeded)

        renderer.set_projection(False)

        assert renderer.get_camera_state().parallel_projection is False

    def test_set_projection_applies_to_the_pipeline_camera(self, renderer):
        """Pipeline half: exactly one setter call, with the argument.

        Asserted as the whole call list, so a body that also wrote some other
        camera property fails rather than passing on the one call that was
        looked for.  The camera double's setters are recorded after the
        ``sync_camera`` seed is cleared, so the seven projection writes that
        seed performs do not appear here.
        """
        renderer._last_camera_state = None
        camera = renderer._vtk_renderer.GetActiveCamera.return_value
        camera.calls.clear()

        renderer.set_projection(True)

        assert camera.calls == [("SetParallelProjection", True)]

    def test_set_projection_with_no_record_leaves_the_record_none(self, renderer):
        """The ``None`` record is not seeded here, and that is deliberate.

        Sub-option (ii), pinned so a later session does not quietly seed it: a
        projection set before any camera has been written is not saved until
        the next ``reset_camera`` reads the pipeline and imports it.  That
        cost is named in the interface docstring, and this is the assertion
        that holds the tree to it.
        """
        assert renderer.get_camera_state() is None

        renderer.set_projection(True)

        assert renderer.get_camera_state() is None

    def test_set_projection_with_no_record_still_applies_to_the_pipeline(
        self, renderer
    ):
        """...and the pipeline write happens anyway, with one debug line.

        The pipeline write is unconditional, on both branches.  Its own test
        rather than another assertion above: "did not seed the record" and
        "still projected" are different failures, and a body that returned
        early on a ``None`` record would pass the first while leaving the
        toolbar click with no visible effect at all.
        """
        camera = renderer._vtk_renderer.GetActiveCamera.return_value
        camera.calls.clear()

        with patch("ansys.visor.viewer.renderer.base.logger") as log:
            renderer.set_projection(True)

        assert camera.calls == [("SetParallelProjection", True)]
        assert log.debug.call_count == 1


# ===========================================================================
# 5.  Render / flush delegation
# ===========================================================================

class TestRenderFlush:
    def test_render_calls_render_window_then_local_view_update(self, renderer):
        renderer.render()
        renderer._render_window.Render.assert_called_once()
        renderer._local_view.update.assert_called_once()

    def test_render_window_only_calls_render_window_not_local_view(self, renderer):
        renderer.render_window_only()
        renderer._render_window.Render.assert_called_once()
        renderer._local_view.update.assert_not_called()

    def test_flush_wasm_state_calls_local_view_update(self, renderer):
        """VisorLocalRenderer overrides the base no-op to push state to wasm."""
        renderer.flush_wasm_state()
        renderer._local_view.update.assert_called_once()


class TestRepublishPartPipelineData:
    """In-place array edits use the same publish hooks as mapper writes."""

    def test_republish_calls_update_and_update_state_from_object(self, renderer):
        mock_pipe = MagicMock()
        mock_pipe.base_algorithm.GetInput.return_value = MagicMock()
        mock_pipe.base_algorithm.GetOutputDataObject.return_value = MagicMock()
        renderer._pipelines[99] = mock_pipe
        renderer._object_manager.GetId = MagicMock(return_value=42)

        renderer.republish_part_pipeline_data(99)

        mock_pipe.base_algorithm.Update.assert_called_once()
        assert renderer._object_manager.UpdateStateFromObject.call_count >= 1


class TestGeometryHighlightPush:
    """The highlight reaches the client as one data-only push of the whole window."""

    def test_set_pushes_once_with_data_only(self, renderer):
        renderer.show_geometry_highlight(VertexPick(position=[1.0, 2.0, 3.0]))
        renderer._local_view.update.assert_called_once_with(dataOnly=True)

    def test_clear_of_a_visible_highlight_pushes_once_with_data_only(self, renderer):
        renderer.show_geometry_highlight(VertexPick(position=[1.0, 2.0, 3.0]))
        renderer._local_view.update.reset_mock()

        renderer.show_geometry_highlight(NoGeometryPick())

        renderer._local_view.update.assert_called_once_with(dataOnly=True)

    def test_set_does_not_render_the_window(self, renderer):
        """The push runs on the trigger thread, which does not own the window's GL context."""
        renderer.show_geometry_highlight(VertexPick(position=[1.0, 2.0, 3.0]))
        renderer._render_window.Render.assert_not_called()
        renderer._local_view.update.assert_called_once_with(dataOnly=True)

    def test_clear_of_a_hidden_highlight_pushes_nothing(self, renderer):
        renderer.show_geometry_highlight(NoGeometryPick())
        renderer._local_view.update.assert_not_called()


class TestHighlightPixelScale:
    """The client's device pixel ratio sizes the highlight the next time it is shown."""

    def test_a_vertex_highlight_after_set_pixel_scale_is_drawn_at_the_scaled_size(self, renderer):
        renderer.set_pixel_scale(2.0)

        renderer.show_geometry_highlight(VertexPick(position=[1.0, 2.0, 3.0]))

        # 21 CSS px vertex diameter at 2 device pixels per CSS pixel.
        assert renderer._geometry_highlight.actor.GetProperty().GetPointSize() == 42.0

    def test_set_pixel_scale_pushes_nothing(self, renderer):
        renderer.set_pixel_scale(2.0)

        renderer._local_view.update.assert_not_called()



# ===========================================================================
# 6.  The cross-section plane record
#
# Hand-written widget double rather than a MagicMock, on the precedent
# ``_CameraDouble`` sets in this module: the seed reads ``GetOrigin`` and
# ``GetNormal`` back into a pydantic model, which rejects Mock attributes, and
# the ordering tests need one shared call list across three widget methods
# rather than three independent recorders.
#
# Every literal below is hand-written.  None is computed the way
# ``_get_default_plane_info`` computes it and none originates from VTK, so no
# assertion here can be satisfied by a VTK-constructed default.
# ===========================================================================

# What the widget's own update_bounds left on the plane, read back by the seed.
SEEDED_PLANE_ORIGIN = [1.0, 2.0, 3.0]
SEEDED_PLANE_NORMAL = [0.0, 0.0, 1.0]

# What a settled drag reports through sync_cross_section_plane.
REPORTED_PLANE_ORIGIN = [4.0, 5.0, 6.0]
REPORTED_PLANE_NORMAL = [0.0, 1.0, 0.0]

# What an already-present record holds when update_bounds runs again.  Every
# component differs from both sets above, so "wrote the record back" and
# "re-seeded from the widget" cannot both pass.
RECORDED_PLANE_ORIGIN = [7.0, 8.0, 9.0]
RECORDED_PLANE_NORMAL = [1.0, 0.0, 0.0]

# What the widget's plane reports on a later populate.  Every component
# differs from the seed's origin, so a record left at the first seed fails.
RESEEDED_PLANE_ORIGIN = [10.0, 11.0, 12.0]
RESEEDED_PLANE_NORMAL = [0.0, 0.0, 1.0]

# One literal per object, so asserting these two fails -- rather than
# coincides -- if production names the widget, the render window or anything
# else.  Distinct from the camera's literals above for the same reason.
CROSS_SECTION_PLANE_WASM_ID = 11
CROSS_SECTION_REPRESENTATION_WASM_ID = 12


class _PlaneDouble:
    """Stand-in for the widget's ``vtkPlane``.

    Answers the two getters the seed reads with hand-written literals, so the
    seeded record is asserted against values that never passed through VTK.
    """

    def GetOrigin(self):  # noqa: N802
        return tuple(SEEDED_PLANE_ORIGIN)

    def GetNormal(self):  # noqa: N802
        return tuple(SEEDED_PLANE_NORMAL)


class _ReseededPlaneDouble:
    """Stand-in for the widget's ``vtkPlane`` after a later populate moved the default."""

    def GetOrigin(self):  # noqa: N802
        return tuple(RESEEDED_PLANE_ORIGIN)

    def GetNormal(self):  # noqa: N802
        return tuple(RESEEDED_PLANE_NORMAL)


class _CrossSectionWidgetDouble:
    """Stand-in for ``VisorCrossSectionWidget``.

    ``calls`` is one shared, ordered list across ``update_bounds``,
    ``set_origin`` and ``set_normal``, because what has to be pinned is their
    order relative to each other and not merely that each happened.

    ``plane`` and ``plane_representation`` are two distinct objects, as on
    the real widget.
    """

    def __init__(self):
        self.calls = []
        self._plane = _PlaneDouble()
        self._plane_representation = object()

    @property
    def plane(self):
        return self._plane

    @property
    def plane_representation(self):
        return self._plane_representation

    def update_bounds(self, bounds):
        self.calls.append(("update_bounds", list(bounds)))

    def set_origin(self, origin):
        self.calls.append(("set_origin", list(origin)))

    def set_normal(self, normal):
        self.calls.append(("set_normal", list(normal)))


@pytest.fixture
def widget(renderer):
    """Install the hand-written cross-section widget double on *renderer*."""
    double = _CrossSectionWidgetDouble()
    renderer._cross_section_widget = double
    return double


BOUNDS = [-1.0, 1.0, -2.0, 2.0, -3.0, 3.0]


class TestCrossSectionPlane:
    """The record, the two VTK writes, the two-id re-serialise, and the seed."""

    # -- sync_cross_section_plane -------------------------------------------
    #
    # The record half and the VTK half are separate tests: either can silently
    # do nothing while the other succeeds, and a record that is never
    # projected leaves the server's own clip plane where it was while
    # ``get_state`` reports the new one.

    def test_sync_cross_section_plane_writes_the_record(self, renderer, widget):
        """Store half: a reported plane becomes the server's record."""
        renderer.sync_cross_section_plane(REPORTED_PLANE_ORIGIN, REPORTED_PLANE_NORMAL)

        record = renderer.get_cross_section_plane()
        assert record.origin == REPORTED_PLANE_ORIGIN
        assert record.normal == REPORTED_PLANE_NORMAL

    def test_sync_cross_section_plane_writes_both_vtk_objects(self, renderer, widget):
        """Apply half: the origin and the normal both reach the widget.

        Asserted as the whole call list, not with two ``assert_called_with``:
        a body that wrote the origin twice, or that wrote the normal and not
        the origin, is caught by the list and not by the pair.  ``set_origin``
        and ``set_normal`` each write the plane *and* the representation, so
        naming both here is what stops the clip and the handle diverging.
        """
        renderer.sync_cross_section_plane(REPORTED_PLANE_ORIGIN, REPORTED_PLANE_NORMAL)

        assert widget.calls == [
            ("set_origin", REPORTED_PLANE_ORIGIN),
            ("set_normal", REPORTED_PLANE_NORMAL),
        ]

    # -- what the client is served after the plane write --------------------

    def test_sync_cross_section_plane_serves_the_written_plane(self, renderer):
        """The plane and the handle are each re-serialized by their own id, with the plane written.

        A real ``VisorCrossSectionWidget`` over a bare interactor, so the
        plane and the representation are the real VTK objects production
        writes through ``set_origin`` and ``set_normal``.  The widget's own
        ``update_bounds`` leaves a default plane that differs from the
        reported one; nothing is asserted on that default.

        Two entries, plane then handle.  A plane-only re-serialization leaves
        the client saving a stale handle; one placed before the writes records
        the default plane.
        """
        widget = VisorCrossSectionWidget(vtkRenderWindowInteractor())
        widget.update_bounds([-10.0, 10.0, -10.0, 10.0, -10.0, 10.0])
        renderer._cross_section_widget = widget
        plane, representation = widget.plane, widget.plane_representation
        recorded = _record_served(renderer, {
            CROSS_SECTION_PLANE_WASM_ID: (
                plane, lambda: (plane.GetOrigin(), plane.GetNormal())
            ),
            CROSS_SECTION_REPRESENTATION_WASM_ID: (
                representation,
                lambda: (representation.GetOrigin(), representation.GetNormal()),
            ),
        })

        renderer.sync_cross_section_plane(REPORTED_PLANE_ORIGIN, REPORTED_PLANE_NORMAL)

        assert recorded == [
            (CROSS_SECTION_PLANE_WASM_ID, ((4.0, 5.0, 6.0), (0.0, 1.0, 0.0))),
            (CROSS_SECTION_REPRESENTATION_WASM_ID, ((4.0, 5.0, 6.0), (0.0, 1.0, 0.0))),
        ]

    # -- update_bounds: the seed --------------------------------------------

    def test_update_bounds_seeds_the_record_when_there_is_none(self, renderer, widget):
        """With no record, the record is seeded from the widget's own plane.

        This is what lets ``get_state`` assign the plane unconditionally, as
        it does the camera.  Reverted, the record stays ``None`` past the
        first populate and a save of a scene nobody has dragged writes no
        plane at all.
        """
        assert renderer.get_cross_section_plane() is None

        renderer.update_bounds(BOUNDS)

        record = renderer.get_cross_section_plane()
        assert record.origin == SEEDED_PLANE_ORIGIN
        assert record.normal == SEEDED_PLANE_NORMAL

    def test_update_bounds_seeds_after_the_widgets_own_update_bounds(
        self, renderer, widget
    ):
        """The seed reads the plane *after* the widget has rewritten it.

        Its own test, and not an extra assertion above, because the failure is
        different in kind: a seed written before the widget call records the
        *previous* plane, so the record is one populate behind and lags the
        scene by one dataset load.  The values test above still passes in that
        arrangement whenever the two planes happen to agree, which is most of
        the time.

        Asserted on the widget's own ordered call list, with the read-back
        taken after the call returns: the widget call must have been made, and
        the record must hold what the double reports *now*.
        """
        renderer.update_bounds(BOUNDS)

        assert widget.calls == [("update_bounds", BOUNDS)]
        assert renderer.get_cross_section_plane().origin == SEEDED_PLANE_ORIGIN

    # -- update_bounds: an existing record wins -----------------------------
    #
    # ``set_part_visibility`` fans out to ``_update_widget_bounds``, so this
    # method runs on every part toggle and every dataset add, not once per
    # scene.  The two tests below are what stop that fan-out discarding a
    # plane the user dragged.  They are separate because a body that wrote the
    # record back to the widget *and* re-seeded it afterwards passes the first
    # and fails the second.

    def test_update_bounds_with_a_record_writes_the_record_back_to_the_widget(
        self, renderer, widget
    ):
        """An existing record is pushed back over the widget's defaults.

        The widget's own ``update_bounds`` unconditionally rewrites both VTK
        objects to the default plane for the new bounds, so without this
        write-back a part toggle moves the clip and the handle even though the
        record still holds the dragged plane.

        Ordered after the widget call, and asserted as one list for that
        reason: written before it, the widget's defaults win and the drag is
        lost with every assertion on the record still passing.
        """
        renderer.sync_cross_section_plane(RECORDED_PLANE_ORIGIN, RECORDED_PLANE_NORMAL)
        widget.calls.clear()

        renderer.update_bounds(BOUNDS)

        assert widget.calls == [
            ("update_bounds", BOUNDS),
            ("set_origin", RECORDED_PLANE_ORIGIN),
            ("set_normal", RECORDED_PLANE_NORMAL),
        ]

    def test_update_bounds_with_a_record_leaves_the_record_unchanged(
        self, renderer, widget
    ):
        """The record is not re-seeded from the widget when it already exists.

        The negative twin of the test above.  The widget double reports the
        seed literals, which differ in every component from the record's, so a
        body that wrote back *and* then re-seeded passes the write-back test
        and fails this one -- and in the running application would still throw
        the dragged plane away on the next save.
        """
        renderer.sync_cross_section_plane(RECORDED_PLANE_ORIGIN, RECORDED_PLANE_NORMAL)

        renderer.update_bounds(BOUNDS)

        record = renderer.get_cross_section_plane()
        assert record.origin == RECORDED_PLANE_ORIGIN
        assert record.normal == RECORDED_PLANE_NORMAL

    # -- update_bounds: a seeded record follows the bounds ------------------
    #
    # A seeded record is the default plane, not a placement anyone chose.
    # Every mapper clips against it, so it must be re-seeded on every bounds
    # update; a record frozen at the first scene's bounds clips away any
    # dataset added below it.

    def test_update_bounds_with_a_seeded_record_reseeds_the_record(
        self, renderer, widget
    ):
        """A second update_bounds re-reads the widget's plane over a seeded record."""
        renderer.update_bounds(BOUNDS)
        widget._plane = _ReseededPlaneDouble()

        renderer.update_bounds(BOUNDS)

        record = renderer.get_cross_section_plane()
        assert record.origin == RESEEDED_PLANE_ORIGIN
        assert record.normal == RESEEDED_PLANE_NORMAL

    def test_update_bounds_with_a_seeded_record_writes_nothing_back(
        self, renderer, widget
    ):
        """Over a seeded record, the widget keeps the default its own update_bounds wrote."""
        renderer.update_bounds(BOUNDS)
        widget.calls.clear()

        renderer.update_bounds(BOUNDS)

        assert widget.calls == [("update_bounds", BOUNDS)]

    def test_update_bounds_moves_a_seeded_plane_below_a_grown_scene(self, renderer):
        """A real widget's clip plane drops to the new z-minimum when the scene grows downward.

        First bounds z 4..6; grown bounds z -1..6, so the default plane origin
        is the z-midpoint 2.5 less 1.25 times the half-height 3.5.
        """
        widget = VisorCrossSectionWidget(vtkRenderWindowInteractor())
        renderer._cross_section_widget = widget
        renderer.update_bounds([-1.0, 1.0, -1.0, 1.0, 4.0, 6.0])

        renderer.update_bounds([-1.0, 1.0, -1.0, 1.0, -1.0, 6.0])

        assert widget.plane.GetOrigin() == pytest.approx((0.0, 0.0, -1.875))

    # -- reset_cross_section_plane ------------------------------------------

    def test_reset_cross_section_plane_discards_the_record(self, renderer, widget):
        """After a reset there is no record, as before the first populate."""
        renderer.sync_cross_section_plane(RECORDED_PLANE_ORIGIN, RECORDED_PLANE_NORMAL)

        renderer.reset_cross_section_plane()

        assert renderer.get_cross_section_plane() is None

    def test_reset_cross_section_plane_writes_no_vtk_object(self, renderer, widget):
        """The reset touches only the record; the next populate places the plane."""
        renderer.sync_cross_section_plane(RECORDED_PLANE_ORIGIN, RECORDED_PLANE_NORMAL)
        widget.calls.clear()

        renderer.reset_cross_section_plane()

        assert widget.calls == []

    def test_update_bounds_after_reset_reseeds_an_explicit_record(self, renderer, widget):
        """A plane placed before the reset is not restored: the record is seeded from the widget."""
        renderer.sync_cross_section_plane(RECORDED_PLANE_ORIGIN, RECORDED_PLANE_NORMAL)
        renderer.reset_cross_section_plane()

        renderer.update_bounds(BOUNDS)

        record = renderer.get_cross_section_plane()
        assert record.origin == SEEDED_PLANE_ORIGIN
        assert record.normal == SEEDED_PLANE_NORMAL

    def test_update_bounds_after_reset_writes_nothing_back(self, renderer, widget):
        """After a reset the widget keeps its own default; the placed plane is not written back."""
        renderer.sync_cross_section_plane(RECORDED_PLANE_ORIGIN, RECORDED_PLANE_NORMAL)
        renderer.reset_cross_section_plane()
        widget.calls.clear()

        renderer.update_bounds(BOUNDS)

        assert widget.calls == [("update_bounds", BOUNDS)]

    def test_update_bounds_after_reset_places_the_plane_below_the_new_scene(self, renderer):
        """A real widget's clip plane leaves a placed position for the new scene's default.

        The plane is placed at z 5, then reset; the new bounds z -1..1 put the
        default origin at the z-midpoint 0 less 1.25 times the half-height 1.
        """
        widget = VisorCrossSectionWidget(vtkRenderWindowInteractor())
        renderer._cross_section_widget = widget
        renderer.update_bounds([-1.0, 1.0, -1.0, 1.0, 4.0, 6.0])
        renderer.sync_cross_section_plane([0.0, 0.0, 5.0], [0.0, 0.0, 1.0])
        renderer.reset_cross_section_plane()

        renderer.update_bounds([-1.0, 1.0, -1.0, 1.0, -1.0, 1.0])

        assert widget.plane.GetOrigin() == pytest.approx((0.0, 0.0, -1.25))


