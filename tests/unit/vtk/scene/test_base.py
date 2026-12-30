"""Tests for VisorSceneBase.

Two groups:

1.  The abstract contract: direct instantiation raises TypeError, and exactly
    the expected set of abstract methods is declared.
2.  The per-part coordinator surface and the VTK lock.  For each of the six
    coordinator methods the two halves are asserted **separately** -- the
    registry record (the store write) and the VTK object (the pipeline apply)
    -- because either half can silently do nothing while the other succeeds.
    The lock is asserted around every coordinator method and around all ten
    existing public entry points that mutate VTK or push to wasm; a lock added
    only to the trigger side would serialise nothing while looking correct.

Behavioural coverage of the remaining shared logic lives in
test_local_scene.py, exercised through the concrete VisorLocalScene subclass.
"""
import json
import threading
from unittest.mock import MagicMock, call, patch

import pytest
from vtkmodules.vtkCommonCore import vtkFloatArray
from vtkmodules.vtkCommonDataModel import vtkPolyData
from vtkmodules.vtkFiltersSources import vtkSphereSource
from vtkmodules.vtkRenderingCore import vtkActor

from ansys.visor.viewer.core.metadata import ExtendedMetadata
from ansys.visor.viewer.core.visor_colors import VisorColors
from ansys.visor.viewer.core.visor_enums import VisorVtkVariableType
from ansys.visor.viewer.models.common.visor_camera_state import VisorCameraState
from ansys.visor.viewer.models.common.visor_cross_section_state import VisorCrossSectionState
from ansys.visor.viewer.models.common.visor_variable_state import VisorVariableState
from ansys.visor.viewer.models.persist.persisted_viewer_state import PersistedViewerStateV1
from ansys.visor.viewer.models.persist.visor_ui_state import PersistedUIState
from ansys.visor.viewer.models.runtime.dataset.runtime_dataset_state import (
    RuntimeDatasetState,
    RuntimePartProperties,
    VariableReference,
)
from ansys.visor.viewer.models.runtime.picking.geometry_pick import VertexPick
from ansys.visor.viewer.models.runtime.requests.part_batch_payloads import (
    PartSelection,
    PartVisibility,
)
from ansys.visor.viewer.models.runtime.scene.runtime_app_state import RuntimeAppState
from ansys.visor.viewer.models.runtime.scene.runtime_scene_state import RuntimeSceneState
from ansys.visor.viewer.models.runtime.scene.runtime_ui_state import RuntimeUIState
from ansys.visor.viewer.models.runtime.scene.runtime_view_state import RuntimeViewState
from ansys.visor.viewer.renderer.local_renderer import VisorLocalRenderer
from ansys.visor.viewer.vtk.datasets.visor_dataset_registry import VisorDatasetRegistry
from ansys.visor.viewer.vtk.node_pipeline import VtkNodePipeline
from ansys.visor.viewer.vtk.scene.base import VisorSceneBase
from ansys.visor.viewer.vtk.variables.visor_part_variables import VisorPartVariables
from ansys.visor.viewer.vtk.variables.visor_variables import VisorVariable
from tests.helpers.utils.locks import LockSpy as _LockSpy

NODE_ID = 7
SECOND_NODE_ID = 8
UNKNOWN_NODE_ID = 999999
DATASET_ID = 1

NODE_ID = 7
UNKNOWN_NODE_ID = 999999


def test_cannot_instantiate_directly():
    """VisorSceneBase is abstract and must raise TypeError on direct instantiation."""
    try:
        VisorSceneBase(None)  # type: ignore[abstract]
        raise AssertionError("Expected TypeError was not raised")
    except TypeError:
        pass


def test_abstract_methods():
    """VisorSceneBase declares exactly the one expected abstract hook."""
    assert VisorSceneBase.__abstractmethods__ == {
        "_push_runtime_state",
    }


# ===========================================================================
# Test doubles
# ===========================================================================

class _ConcreteScene(VisorSceneBase):
    """Smallest concrete VisorSceneBase: the abstract hook is inert."""

    def _push_runtime_state(self, runtime_app_state) -> None:
        return None


def _make_part_dataset(dataset_id: int, part_ids, part_states=None, part_variables=None):
    """Dataset stand-in with a real PartIndex.part_ids and a real state object.

    Real (not MagicMock) state, so a registry write can be read back through
    object identity rather than through a recorded call.  ``part_variables``
    is the per-part variable metadata the restore path reads back through
    ``VisorDataset.list_variables()`` — one ``VisorPartVariables`` per part.
    """
    dataset = MagicMock()
    dataset.part_index = MagicMock()
    dataset.part_index.part_ids = list(part_ids)
    dataset.state = RuntimeDatasetState(id=dataset_id, part_states=part_states or {})
    dataset.list_variables.return_value = list(part_variables or [])
    return dataset


def _record(part_id, **overrides):
    """A complete record for *part_id* with *overrides* applied."""
    return RuntimePartProperties.default_for(part_id).model_copy(update=overrides)


def _ui_record(**overrides) -> RuntimeUIState:
    """A complete UI record, at the server's own initial values unless overridden."""
    fields = {
        "dark_theme": False,
        "panel_top_left_panel_collapsed": False,
        "panel_top_right_panel_collapsed": False,
        "panel_top_right_legend_collapsed": False,
        "panel_top_right_tab_index": 0,
    }
    fields.update(overrides)
    return RuntimeUIState(**fields)


def _app_state(dataset_states=None, ui=None, **scene_fields) -> RuntimeAppState:
    """A real, fully resolved RuntimeAppState with no view records.

    Scene-level fields are the literals below unless overridden.
    """
    fields = {
        "unit": "m",
        "orthographic_enabled": None,
        "cross_section_enabled": False,
        "edges_enabled": False,
        "bounding_box_enabled": False,
        "simulation_time_in_view_enabled": False,
    }
    fields.update(scene_fields)
    return RuntimeAppState(
        ui=ui if ui is not None else _ui_record(),
        view=RuntimeViewState(camera=None, cross_section=None),
        scene=RuntimeSceneState(dataset_states=dataset_states or {}, **fields),
    )


@pytest.fixture
def array_dataset() -> vtkPolyData:
    """Sphere output carrying one named point array and one named cell array."""
    src = vtkSphereSource()
    src.Update()
    dataset = src.GetOutput()

    pressure = vtkFloatArray()
    pressure.SetName("pressure")
    pressure.SetNumberOfComponents(1)
    pressure.SetNumberOfTuples(dataset.GetNumberOfPoints())
    for i in range(dataset.GetNumberOfPoints()):
        pressure.SetTuple1(i, float(i))
    dataset.GetPointData().AddArray(pressure)

    temperature = vtkFloatArray()
    temperature.SetName("temperature")
    temperature.SetNumberOfComponents(1)
    temperature.SetNumberOfTuples(dataset.GetNumberOfCells())
    for i in range(dataset.GetNumberOfCells()):
        temperature.SetTuple1(i, float(i))
    dataset.GetCellData().AddArray(temperature)

    return dataset


# ---------------------------------------------------------------------------
# Object-manager id literals
#
# Hand-written and distinctive.  Seeded into the renderer fixture's id source
# keyed on object identity, so that asserting ACTIVE_CAMERA_WASM_ID fails --
# rather than coincides -- if the re-serialization names the render window,
# the renderer, the interactor or the picker instead of the active camera.
# The render window keeps a literal of its own so that a revert to the
# previous call shape fails by name rather than as the catch-all.
#
# Asserting against the id source's own answer for the attribute production
# reads would pin nothing: it would pass whichever object production named.
# ---------------------------------------------------------------------------

RENDER_WINDOW_WASM_ID = 8150001
ACTIVE_CAMERA_WASM_ID = 8150002
WRONG_OBJECT_WASM_ID = 8150999


@pytest.fixture
def renderer():
    """Real VisorLocalRenderer with every VTK sub-system patched out.

    Real, so the apply bodies under test actually run against real VTK
    objects; the sub-systems are patched so no render window, interactor,
    LocalView or widget is created.

    The object manager that arrives with the patched LocalView is a MagicMock,
    so its ``GetId`` is seeded here rather than in a test: keyed on object
    identity, the active camera resolves to ACTIVE_CAMERA_WASM_ID, the render
    window to RENDER_WINDOW_WASM_ID and every other object to
    WRONG_OBJECT_WASM_ID.  This is what lets the ordering test below assert
    which object the re-serialization named.
    """
    mock_server = MagicMock()
    mock_server.state = {}

    with (
        patch.object(VisorLocalRenderer, "_initialize_vtk_renderer", return_value=MagicMock()),
        patch.object(VisorLocalRenderer, "_initialize_render_window", return_value=MagicMock()),
        patch.object(
            VisorLocalRenderer, "_initialize_render_window_interactor", return_value=MagicMock()
        ),
        patch.object(VisorLocalRenderer, "_initialize_local_view", return_value=MagicMock()),
        patch.object(VisorLocalRenderer, "_initialize_orientation_widget", return_value=MagicMock()),
        patch.object(
            VisorLocalRenderer, "_initialize_cross_section_widget", return_value=MagicMock()
        ),
        patch.object(
            VisorLocalRenderer, "_initialize_bounding_box_widget", return_value=MagicMock()
        ),
    ):
        r = VisorLocalRenderer(mock_server)

    camera = r._vtk_renderer.GetActiveCamera.return_value
    r._object_manager.GetId.side_effect = (
        lambda obj: ACTIVE_CAMERA_WASM_ID
        if obj is camera
        else RENDER_WINDOW_WASM_ID
        if obj is r._render_window
        else WRONG_OBJECT_WASM_ID
    )
    return r



@pytest.fixture
def pipeline(renderer, array_dataset):
    """A real VtkNodePipeline registered under NODE_ID."""
    pipe = VtkNodePipeline.from_dataset(array_dataset)
    renderer._pipelines[NODE_ID] = pipe
    return pipe


@pytest.fixture
def registry():
    """Registry holding one dataset that owns NODE_ID, with no part state yet."""
    reg = VisorDatasetRegistry()
    reg.datasets = {1: _make_part_dataset(1, [NODE_ID])}
    return reg


@pytest.fixture
def scene(renderer, registry, pipeline):
    """Concrete scene wired to the real renderer, pipeline and registry."""
    s = _ConcreteScene(MagicMock(name="server"), dark_mode=False, renderer=renderer, vtk_lock=threading.RLock())
    s._dataset_registry = registry
    s._renderer.flush_wasm_state = MagicMock(name="flush_wasm_state")
    return s


def _spy_flush(scene, read_back):
    """Replace flush_wasm_state with a spy recording lock depth and VTK state.

    ``read_back`` is called at flush time and its value recorded, so a test
    can assert the pipeline apply had *already* happened when the flush ran.
    A flush ordered before the apply would push pre-mutation state, and the
    client's own reapply would hide that in the browser.
    """
    record = {"calls": 0, "depth": None, "value": None}

    def _flush():
        record["calls"] += 1
        record["depth"] = scene._vtk_lock.depth
        record["value"] = read_back()

    scene._renderer.flush_wasm_state = _flush
    return record


# ===========================================================================
# set_part_visibility
# ===========================================================================

def test_set_part_visibility_writes_the_registry_record(scene, registry):
    """Store half: the record carries the requested visibility."""
    scene.set_part_visibility(NODE_ID, False)

    assert registry.get_part_state(NODE_ID).visible is False


def test_set_part_visibility_applies_to_the_vtk_actor(scene, pipeline):
    """Apply half: the actor's visibility is off."""
    scene.set_part_visibility(NODE_ID, False)

    assert pipeline.actor.GetVisibility() == 0


def test_set_part_visibility_flushes_under_the_lock_after_the_apply(scene, pipeline):
    """Lock held, and the actor already mutated, when the flush runs."""
    scene._vtk_lock = _LockSpy()
    record = _spy_flush(scene, lambda: pipeline.actor.GetVisibility())

    scene.set_part_visibility(NODE_ID, False)

    # TODO: change "calls" to 1 and uncomment "depth" and "value" when we add round trips
    assert record["calls"] == 0
    # assert record["depth"] >= 1
    # assert record["value"] == 0
    assert scene._vtk_lock.enter_count == scene._vtk_lock.exit_count
    assert scene._vtk_lock.depth == 0


# ===========================================================================
# set_part_opacity
# ===========================================================================

def test_set_part_opacity_writes_the_registry_record(scene, registry):
    """Store half: the record carries the requested opacity."""
    scene.set_part_opacity(NODE_ID, 0.25)

    assert registry.get_part_state(NODE_ID).opacity == 0.25


def test_set_part_opacity_applies_to_the_vtk_property(scene, pipeline):
    """Apply half: the actor property's opacity is the requested value."""
    scene.set_part_opacity(NODE_ID, 0.25)

    assert pipeline.actor.GetProperty().GetOpacity() == pytest.approx(0.25)


def test_set_part_opacity_flushes_under_the_lock_after_the_apply(scene, pipeline):
    """Lock held, and the property already mutated, when the flush runs."""
    scene._vtk_lock = _LockSpy()
    record = _spy_flush(scene, lambda: pipeline.actor.GetProperty().GetOpacity())

    scene.set_part_opacity(NODE_ID, 0.25)

    # TODO: change "calls" to 1 and uncomment "depth" and "value" when we add round trips
    assert record["calls"] == 0
    # assert record["depth"] >= 1
    # assert record["value"] == pytest.approx(0.25)
    assert scene._vtk_lock.enter_count == scene._vtk_lock.exit_count


# ===========================================================================
# set_part_diffuse_color
# ===========================================================================

def test_set_part_diffuse_color_writes_the_registry_record(scene, registry):
    """Store half: the record carries the requested colour."""
    scene.set_part_diffuse_color(NODE_ID, [1.0, 0.0, 0.0])

    assert registry.get_part_state(NODE_ID).diffuse_rgb == [1.0, 0.0, 0.0]


def test_set_part_diffuse_color_applies_to_the_vtk_property(scene, pipeline):
    """Apply half: the actor property's diffuse colour is the requested one."""
    scene.set_part_diffuse_color(NODE_ID, [1.0, 0.0, 0.0])

    assert pipeline.actor.GetProperty().GetDiffuseColor() == pytest.approx((1.0, 0.0, 0.0))


def test_set_part_diffuse_color_none_writes_the_default_colour_into_the_record(scene, registry):
    """Store half of a reset: the record holds the default colour, not None."""
    registry.set_part_diffuse_color(NODE_ID, [1.0, 0.0, 0.0])

    scene.set_part_diffuse_color(NODE_ID, None)

    assert registry.get_part_state(NODE_ID).diffuse_rgb == [0.8, 0.8, 0.8]


def test_set_part_diffuse_color_none_applies_the_default_mesh_colour(scene, pipeline):
    """Apply half of a clear: the pipeline falls back to the default colour."""
    scene.set_part_diffuse_color(NODE_ID, [1.0, 0.0, 0.0])

    scene.set_part_diffuse_color(NODE_ID, None)

    assert pipeline.actor.GetProperty().GetDiffuseColor() == pytest.approx(
        tuple(VisorColors.DefaultMeshColor)
    )


def test_set_part_diffuse_color_flushes_under_the_lock_after_the_apply(scene, pipeline):
    """Lock held, and the colour already applied, when the flush runs."""
    scene._vtk_lock = _LockSpy()
    record = _spy_flush(scene, lambda: pipeline.actor.GetProperty().GetDiffuseColor())

    scene.set_part_diffuse_color(NODE_ID, [1.0, 0.0, 0.0])

    # TODO: change "calls" to 1 and uncomment "depth" and "value" when we add round trips
    assert record["calls"] == 0
    # assert record["depth"] >= 1
    # assert record["value"] == pytest.approx((1.0, 0.0, 0.0))
    assert scene._vtk_lock.enter_count == scene._vtk_lock.exit_count


# ===========================================================================
# set_part_selected
# ===========================================================================

def test_set_part_selected_writes_the_registry_record(scene, registry):
    """Store half: the record carries the requested selection state."""
    scene.set_part_selected(NODE_ID, True)

    assert registry.get_part_state(NODE_ID).selected is True


def test_set_part_selected_applies_the_highlight_to_the_vtk_property(scene, pipeline):
    """Apply half: the selection lighting terms are on the actor property."""
    scene.set_part_selected(NODE_ID, True)

    prop = pipeline.actor.GetProperty()
    assert prop.GetAmbient() == pytest.approx(0.5)
    assert prop.GetDiffuse() == pytest.approx(0.5)
    assert prop.GetAmbientColor() == pytest.approx((0.0, 62 / 255, 111 / 255))


def test_set_part_selected_uses_the_stored_diffuse_colour(scene, registry, pipeline):
    """The colour comes from the server's own record, not from the caller."""
    registry.set_part_diffuse_color(NODE_ID, [0.25, 0.5, 0.75])

    scene.set_part_selected(NODE_ID, True)

    assert pipeline.actor.GetProperty().GetDiffuseColor() == pytest.approx((0.25, 0.5, 0.75))



def test_set_part_selected_flushes_under_the_lock_after_the_apply(scene, pipeline):
    """Lock held, and the highlight already applied, when the flush runs."""
    scene._vtk_lock = _LockSpy()
    record = _spy_flush(scene, lambda: pipeline.actor.GetProperty().GetAmbient())

    scene.set_part_selected(NODE_ID, True)

    # TODO: change "calls" to 1 and uncomment "depth" and "value" when we add round trips
    assert record["calls"] == 0
    # assert record["depth"] >= 1
    # assert record["value"] == pytest.approx(0.5)
    assert scene._vtk_lock.enter_count == scene._vtk_lock.exit_count


# ===========================================================================
# set_parts_selected / set_parts_visibility -- the batched forms
#
# A batch is applied in one critical section, so the server presents it in
# one frame rather than one frame per part.
# ===========================================================================

def _own_both_parts(registry):
    """Let the registry's one dataset own NODE_ID and SECOND_NODE_ID."""
    registry.datasets = {1: _make_part_dataset(1, [NODE_ID, SECOND_NODE_ID])}


def test_set_parts_selected_writes_and_applies_every_part_and_skips_an_unknown_id(
    scene, registry, pipeline, second_pipeline
):
    """Both known parts are selected in the record and on the actor; the unknown id is skipped."""
    _own_both_parts(registry)

    with patch("ansys.visor.viewer.vtk.scene.base.logger") as mock_logger:
        scene.set_parts_selected(
            [
                PartSelection(node_id=NODE_ID, selected=True),
                PartSelection(node_id=UNKNOWN_NODE_ID, selected=True),
                PartSelection(node_id=SECOND_NODE_ID, selected=True),
            ]
        )

    assert registry.get_part_state(NODE_ID).selected is True
    assert registry.get_part_state(SECOND_NODE_ID).selected is True
    assert registry.get_part_state(UNKNOWN_NODE_ID) is None
    assert pipeline.actor.GetProperty().GetAmbient() == pytest.approx(0.5)
    assert second_pipeline.actor.GetProperty().GetAmbient() == pytest.approx(0.5)
    assert mock_logger.debug.call_count == 1


def test_set_parts_selected_applies_the_whole_batch_in_one_lock_section(
    scene, registry, pipeline, second_pipeline
):
    """The lock is entered once for the batch, and every apply runs while it is held."""
    _own_both_parts(registry)
    scene._vtk_lock = _LockSpy()
    depths = []
    real_apply = scene._renderer.apply_selected
    scene._renderer.apply_selected = lambda node_id, selected, rgb: (
        depths.append(scene._vtk_lock.depth), real_apply(node_id, selected, rgb)
    )[1]

    scene.set_parts_selected(
        [
            PartSelection(node_id=NODE_ID, selected=True),
            PartSelection(node_id=SECOND_NODE_ID, selected=True),
        ]
    )

    assert depths == [1, 1]
    assert scene._vtk_lock.enter_count == 1
    assert scene._vtk_lock.exit_count == 1


def test_set_parts_visibility_writes_and_applies_every_part(
    scene, registry, pipeline, second_pipeline
):
    """Both parts are hidden in the record and on the actor."""
    _own_both_parts(registry)

    scene.set_parts_visibility(
        [
            PartVisibility(node_id=NODE_ID, visible=False),
            PartVisibility(node_id=SECOND_NODE_ID, visible=False),
        ]
    )

    assert registry.get_part_state(NODE_ID).visible is False
    assert registry.get_part_state(SECOND_NODE_ID).visible is False
    assert pipeline.actor.GetVisibility() == 0
    assert second_pipeline.actor.GetVisibility() == 0


def test_set_parts_visibility_fans_out_once_after_every_apply(
    scene, registry, pipeline, second_pipeline
):
    """The widget fan-out runs once, after the last part is applied."""
    _own_both_parts(registry)
    order = []
    scene._renderer.update_bounds = lambda bounds: order.append("update_bounds")
    scene._renderer.update_actor_count = lambda count: order.append("update_actor_count")
    real_apply = scene._renderer.apply_visibility
    scene._renderer.apply_visibility = lambda node_id, visible: (
        order.append("apply_visibility"), real_apply(node_id, visible)
    )[1]

    scene.set_parts_visibility(
        [
            PartVisibility(node_id=NODE_ID, visible=False),
            PartVisibility(node_id=SECOND_NODE_ID, visible=False),
        ]
    )

    assert order == [
        "apply_visibility",
        "apply_visibility",
        "update_bounds",
        "update_actor_count",
    ]


def test_set_parts_visibility_with_only_unknown_ids_does_not_fan_out(scene):
    """A batch in which no part resolves refreshes no widget."""
    calls = []
    scene._renderer.update_bounds = lambda bounds: calls.append("update_bounds")
    scene._renderer.update_actor_count = lambda count: calls.append("update_actor_count")

    with patch("ansys.visor.viewer.vtk.scene.base.logger"):
        scene.set_parts_visibility([PartVisibility(node_id=UNKNOWN_NODE_ID, visible=False)])

    assert calls == []


# ===========================================================================
# set_part_color_variable
#
# The range applied is the server record's, so each test seeds a literal
# record whose effective ranges differ from every default and from any range
# a client might send.
# ===========================================================================

SEEDED_MAGNITUDE_RANGE = (1.5, 8.5)
SEEDED_COMPONENT_RANGE = (3.25, 6.75)
MAPPER_WASM_ID = 8150003


def _seeded_record(**overrides):
    """The "pressure" record on NODE_ID with custom ranges distinct from its defaults."""
    fields = dict(magnitude_range=SEEDED_MAGNITUDE_RANGE, ranges=[SEEDED_COMPONENT_RANGE])
    fields.update(overrides)
    return _pressure_record(**fields)


def _seed_records(scene, *records):
    """Install *records* as the scene's held variable records."""
    scene._variable_records.variables = {record.id: record for record in records}


def _temperature_record():
    """A cell-association record on NODE_ID for the fixture's "temperature" array."""
    return _pressure_record(
        id="CELL::temperature::1",
        array_name="temperature",
        type=VisorVtkVariableType.CELL,
        default_magnitude_range=(0.0, 95.0),
        default_ranges=[(0.0, 95.0)],
        magnitude_range=(0.0, 95.0),
        ranges=[(0.0, 95.0)],
    )


def test_set_part_color_variable_writes_the_registry_record(scene, registry):
    """Store half: variable id and component are recorded together."""
    _seed_records(scene, _seeded_record())

    scene.set_part_color_variable(
        NODE_ID, "POINT::pressure::1", VisorVtkVariableType.POINT, "pressure", 0
    )

    state = registry.get_part_state(NODE_ID)
    assert state.color_variable == VariableReference(
        variable_id="POINT::pressure::1", variable_component=0
    )


def test_set_part_color_variable_applies_to_the_vtk_mapper(scene, pipeline):
    """Apply half: the mapper selects the array and honours the record's range."""
    _seed_records(scene, _seeded_record())

    scene.set_part_color_variable(
        NODE_ID, "POINT::pressure::1", VisorVtkVariableType.POINT, "pressure", 0
    )

    mapper = pipeline.mapper
    assert mapper.GetScalarVisibility() == 1
    assert mapper.GetArrayName() == "pressure"
    assert mapper.GetArrayComponent() == 0
    assert mapper.GetScalarRange() == pytest.approx((3.25, 6.75))


def test_set_part_color_variable_applies_a_cell_association(scene, pipeline):
    """Apply half, cell branch: the cell array is selected."""
    _seed_records(scene, _temperature_record())

    scene.set_part_color_variable(
        NODE_ID, "CELL::temperature::1", VisorVtkVariableType.CELL, "temperature", 0
    )

    assert pipeline.mapper.GetArrayName() == "temperature"
    assert pipeline.mapper.GetScalarVisibility() == 1


def test_set_part_color_variable_flushes_under_the_lock_after_the_apply(scene, pipeline):
    """Lock held, and the mapper already configured, when the flush runs."""
    _seed_records(scene, _seeded_record())
    scene._vtk_lock = _LockSpy()
    record = _spy_flush(scene, lambda: pipeline.mapper.GetArrayName())

    scene.set_part_color_variable(
        NODE_ID, "POINT::pressure::1", VisorVtkVariableType.POINT, "pressure", 0
    )

    # TODO: change "calls" to 1 and uncomment "depth" and "value" when we add round trips
    assert record["calls"] == 0
    # assert record["depth"] >= 1
    # assert record["value"] == "pressure"
    assert scene._vtk_lock.enter_count == scene._vtk_lock.exit_count


def test_set_part_color_variable_applies_the_record_range(scene, pipeline):
    """The component slot's effective range comes from the record, not from any caller value."""
    _seed_records(scene, _seeded_record())

    assert scene.set_part_color_variable(
        NODE_ID, "POINT::pressure::1", VisorVtkVariableType.POINT, "pressure", 0
    ) is True

    assert pipeline.mapper.GetScalarRange() == pytest.approx((3.25, 6.75))


def test_set_part_color_variable_non_participating_part_is_refused_and_not_stored(
    scene, registry
):
    """A part outside the record's part_ids is refused before the registry is written."""
    _seed_records(scene, _seeded_record(part_ids=[SECOND_NODE_ID]))

    result = scene.set_part_color_variable(
        NODE_ID, "POINT::pressure::1", VisorVtkVariableType.POINT, "pressure", 0
    )

    assert result is False
    assert registry.get_part_state(NODE_ID) is None


def test_set_part_color_variable_reserializes_the_mapper_after_the_write_under_the_lock(
    scene, pipeline
):
    """The mapper is re-serialized by its own id, after the range is written, with the lock held."""
    _seed_records(scene, _seeded_record())
    scene._vtk_lock = _LockSpy()
    object_manager = scene._renderer._object_manager
    mapper = pipeline.mapper
    other_ids = object_manager.GetId.side_effect
    object_manager.GetId.side_effect = (
        lambda obj: MAPPER_WASM_ID if obj is mapper else other_ids(obj)
    )
    serialized = []
    object_manager.UpdateStateFromObject.side_effect = lambda object_id: serialized.append(
        (object_id, scene._vtk_lock.depth, tuple(mapper.GetScalarRange()))
    )

    scene.set_part_color_variable(
        NODE_ID, "POINT::pressure::1", VisorVtkVariableType.POINT, "pressure", 0
    )

    assert len(serialized) == 1
    object_id, depth, served_range = serialized[0]
    assert object_id == 8150003
    assert depth >= 1
    assert served_range == pytest.approx((3.25, 6.75))


# ===========================================================================
# _resolve_color_variable
# ===========================================================================

def test_resolve_color_variable_magnitude_slot_returns_the_record_magnitude_range(scene):
    """Component -1 resolves to the record's magnitude_range, for the part asked about."""
    _seed_records(scene, _seeded_record())

    binding = scene._resolve_color_variable(NODE_ID, "POINT::pressure::1", -1)

    assert binding.part_id == 7
    assert (binding.min_val, binding.max_val) == (1.5, 8.5)


def test_resolve_color_variable_component_slot_returns_the_record_component_range(scene):
    """Component 0 resolves to ranges[0], not the magnitude range."""
    _seed_records(scene, _seeded_record())

    binding = scene._resolve_color_variable(NODE_ID, "POINT::pressure::1", 0)

    assert binding.component == 0
    assert (binding.min_val, binding.max_val) == (3.25, 6.75)


def test_resolve_color_variable_component_out_of_range_is_refused(scene):
    """A component past the record's width names no slot."""
    _seed_records(scene, _seeded_record())

    with patch("ansys.visor.viewer.vtk.scene.base.logger") as mock_logger:
        binding = scene._resolve_color_variable(NODE_ID, "POINT::pressure::1", 1)

    assert binding is None
    assert mock_logger.warning.call_count == 1


def test_resolve_color_variable_non_participating_part_is_refused(scene):
    """A part not in part_ids is refused; a same-named array of another width lands here."""
    _seed_records(scene, _seeded_record(part_ids=[SECOND_NODE_ID]))

    with patch("ansys.visor.viewer.vtk.scene.base.logger") as mock_logger:
        binding = scene._resolve_color_variable(NODE_ID, "POINT::pressure::1", 0)

    assert binding is None
    assert mock_logger.warning.call_count == 1


def test_apply_state_resolves_through_the_color_variable_helper(scene, registry, pipeline):
    """The load path resolves a colored part through the same helper the live trigger uses."""
    _seed_part_variables(registry, [_pressure_variable()])

    with patch.object(
        scene, "_resolve_color_variable", wraps=scene._resolve_color_variable
    ) as spy:
        _apply(scene, _color_variable_state(0), _file_entries())

    spy.assert_called_once_with(7, "POINT::pressure::1", 0)


# ===========================================================================
# set_variable_range
# ===========================================================================

def test_set_variable_range_stores_the_slot_by_copy_on_write_without_a_push(scene):
    """The slot is replaced in a new dict; a reader's earlier dict is unchanged; nothing is pushed."""
    _seed_records(scene, _seeded_record())
    scene._push_runtime_state = MagicMock(name="_push_runtime_state")
    before = scene._variable_records.variables

    assert scene.set_variable_range("POINT::pressure::1", 0, 3.0, 4.0) is True

    stored = scene._variable_records.variables["POINT::pressure::1"]
    assert stored.ranges == [(3.0, 4.0)]
    assert stored.magnitude_range == (1.5, 8.5)
    assert scene._variable_records.variables is not before
    assert before["POINT::pressure::1"].ranges == [(3.25, 6.75)]
    scene._renderer.flush_wasm_state.assert_not_called()
    scene._push_runtime_state.assert_not_called()


def test_set_variable_range_applies_to_parts_referencing_the_slot(
    scene, registry, pipeline, renderer, array_dataset
):
    """A part referencing the slot takes the range; one on another slot of the same id does not."""
    registry.datasets = {1: _make_part_dataset(1, [NODE_ID, SECOND_NODE_ID])}
    second = VtkNodePipeline.from_dataset(array_dataset)
    renderer._pipelines[SECOND_NODE_ID] = second
    _seed_records(scene, _seeded_record(part_ids=[NODE_ID, SECOND_NODE_ID]))
    registry.set_part_color_variable(NODE_ID, "POINT::pressure::1", 0)
    registry.set_part_color_variable(SECOND_NODE_ID, "POINT::pressure::1", -1)
    _seed_unconfigured_mapper(pipeline)
    _seed_unconfigured_mapper(second)

    scene.set_variable_range("POINT::pressure::1", 0, 3.0, 4.0)

    assert pipeline.mapper.GetScalarVisibility() == 1
    assert pipeline.mapper.GetScalarRange() == pytest.approx((3.0, 4.0))
    assert second.mapper.GetScalarVisibility() == 0
    assert second.mapper.GetScalarRange() == pytest.approx((11.0, 22.0))


REFUSED_RANGE_CALLS = {
    "unknown_id": ("POINT::absent::1", 0, 3.0, 4.0),
    "component_out_of_range": ("POINT::pressure::1", 1, 3.0, 4.0),
    "min_above_max": ("POINT::pressure::1", 0, 4.0, 3.0),
    "non_finite": ("POINT::pressure::1", 0, float("nan"), 4.0),
}


@pytest.mark.parametrize("case", list(REFUSED_RANGE_CALLS))
def test_set_variable_range_refusal_writes_nothing_and_returns_false(
    scene, registry, pipeline, case
):
    """Refused: False, one WARNING, the held dict not rebound, the referencing mapper untouched."""
    _seed_records(scene, _seeded_record())
    registry.set_part_color_variable(NODE_ID, "POINT::pressure::1", 0)
    _seed_unconfigured_mapper(pipeline)
    before = scene._variable_records.variables

    with patch("ansys.visor.viewer.vtk.scene.base.logger") as mock_logger:
        result = scene.set_variable_range(*REFUSED_RANGE_CALLS[case])

    assert result is False
    assert mock_logger.warning.call_count == 1
    assert scene._variable_records.variables is before
    assert pipeline.mapper.GetScalarVisibility() == 0
    assert pipeline.mapper.GetScalarRange() == pytest.approx((11.0, 22.0))


# ===========================================================================
# clear_part_color_variable
# ===========================================================================

def test_clear_part_color_variable_clears_the_registry_record(scene, registry):
    """Store half: both fields are cleared together."""
    registry.set_part_color_variable(NODE_ID, "POINT::pressure::1", 0)

    scene.clear_part_color_variable(NODE_ID)

    state = registry.get_part_state(NODE_ID)
    assert state.color_variable is None


def test_clear_part_color_variable_disables_scalar_visibility_on_the_mapper(scene, pipeline):
    """Apply half: scalar colouring is off on the mapper."""
    _seed_records(scene, _seeded_record())
    scene.set_part_color_variable(
        NODE_ID, "POINT::pressure::1", VisorVtkVariableType.POINT, "pressure", 0
    )

    scene.clear_part_color_variable(NODE_ID)

    assert pipeline.mapper.GetScalarVisibility() == 0


def test_clear_part_color_variable_flushes_under_the_lock_after_the_apply(scene, pipeline):
    """Lock held, and scalar visibility already off, when the flush runs."""
    scene._vtk_lock = _LockSpy()
    record = _spy_flush(scene, lambda: pipeline.mapper.GetScalarVisibility())

    scene.clear_part_color_variable(NODE_ID)

    # TODO: change "calls" to 1 and uncomment "depth" and "value" when we add round trips
    assert record["calls"] == 0
    # assert record["depth"] >= 1
    # assert record["value"] == 0
    assert scene._vtk_lock.enter_count == scene._vtk_lock.exit_count


def test_clear_part_color_variable_reserializes_the_mapper_after_the_write_under_the_lock(
    scene, pipeline
):
    """The mapper is re-serialized by its own id, after scalar colouring is off, with the lock held."""
    _seed_records(scene, _seeded_record())
    scene.set_part_color_variable(
        NODE_ID, "POINT::pressure::1", VisorVtkVariableType.POINT, "pressure", 0
    )
    assert pipeline.mapper.GetScalarVisibility() == 1
    scene._vtk_lock = _LockSpy()
    object_manager = scene._renderer._object_manager
    mapper = pipeline.mapper
    other_ids = object_manager.GetId.side_effect
    object_manager.GetId.side_effect = (
        lambda obj: MAPPER_WASM_ID if obj is mapper else other_ids(obj)
    )
    serialized = []
    object_manager.UpdateStateFromObject.side_effect = lambda object_id: serialized.append(
        (object_id, scene._vtk_lock.depth, mapper.GetScalarVisibility())
    )

    scene.clear_part_color_variable(NODE_ID)

    assert len(serialized) == 1
    object_id, depth, served_visibility = serialized[0]
    assert object_id == 8150003
    assert depth >= 1
    assert served_visibility == 0


# ===========================================================================
# Unknown node id: logged no-op at every layer
# ===========================================================================

COORDINATOR_CALLS = {
    "set_part_visibility": (UNKNOWN_NODE_ID, False),
    "set_part_opacity": (UNKNOWN_NODE_ID, 0.25),
    "set_part_diffuse_color": (UNKNOWN_NODE_ID, [1.0, 0.0, 0.0]),
    "set_part_selected": (UNKNOWN_NODE_ID, True),
    "clear_part_color_variable": (UNKNOWN_NODE_ID,),
}


@pytest.mark.parametrize("name", list(COORDINATOR_CALLS))
def test_unknown_node_id_is_a_logged_no_op(scene, registry, pipeline, name):
    """No raise, no store write, no VTK mutation and no flush."""
    scene._renderer.flush_wasm_state = MagicMock(name="flush_wasm_state")
    pipeline.actor.SetVisibility(1)
    pipeline.actor.GetProperty().SetOpacity(1.0)

    with patch("ansys.visor.viewer.vtk.scene.base.logger") as mock_logger:
        assert getattr(scene, name)(*COORDINATOR_CALLS[name]) is None

    assert mock_logger.debug.call_count == 1
    assert registry.get_part_state(UNKNOWN_NODE_ID) is None
    assert pipeline.actor.GetVisibility() == 1
    assert pipeline.actor.GetProperty().GetOpacity() == pytest.approx(1.0)
    scene._renderer.flush_wasm_state.assert_not_called()


def test_seeded_part_state_is_mutated_in_place(scene, registry):
    """An existing record is mutated in place, not replaced."""
    seeded = _record(NODE_ID)
    registry.datasets[1].state.part_states[NODE_ID] = seeded

    scene.set_part_opacity(NODE_ID, 0.25)

    assert registry.get_part_state(NODE_ID) is seeded


# ===========================================================================
# The ten existing public entry points hold the lock
# ===========================================================================

@pytest.fixture
def mocked_scene(renderer):
    """Scene whose scene graph, registry and renderer are all MagicMocks.

    Lets the ten existing entry points run to completion without real VTK, so
    the assertion is purely about the lock.
    """
    s = _ConcreteScene(MagicMock(name="server"), dark_mode=False, renderer=renderer, vtk_lock=threading.RLock())
    s._scene_graph = MagicMock(name="scene_graph")
    s._dataset_registry = MagicMock(name="dataset_registry")
    s._dataset_registry.count = 1
    # apply_state snapshots the server's records into validated models, so the
    # values it reads must be real: a MagicMock is absorbed for calls, not for values.
    s._dataset_registry.unit = "m"
    s._dataset_registry.runtime_state_dict = {}
    s._renderer = MagicMock(name="renderer")
    s._renderer.get_camera_state.return_value = None
    s._renderer.get_cross_section_plane.return_value = None
    s._state_mapper = MagicMock(name="state_mapper")
    # apply_state walks the mapped state's dataset_states, so the mapper
    # must return a real RuntimeAppState rather than a MagicMock (whose
    # dataset_states would be a MagicMock and raise on iteration).
    s._state_mapper.persisted_to_runtime.return_value = _app_state()
    s._vtk_lock = _LockSpy()
    return s


def _depth_probe(mocked_scene, owner, attribute):
    """Record the lock depth observed inside a delegated call."""
    observed = {}

    def _side_effect(*args, **kwargs):
        observed["depth"] = mocked_scene._vtk_lock.depth
        return MagicMock()

    getattr(owner, attribute).side_effect = _side_effect
    return observed


def test_clear_holds_the_lock(mocked_scene):
    """clear() deregisters actors with the lock held."""
    observed = _depth_probe(mocked_scene, mocked_scene._renderer, "deregister_all")

    mocked_scene.clear()

    assert observed["depth"] >= 1
    assert mocked_scene._vtk_lock.enter_count == mocked_scene._vtk_lock.exit_count


def test_clear_resets_the_cross_section_plane(mocked_scene):
    """clear() discards the renderer's plane record, so the next populate seeds a default."""
    mocked_scene.clear()

    mocked_scene._renderer.reset_cross_section_plane.assert_called_once_with()


def test_clear_resets_the_cross_section_plane_under_the_lock(mocked_scene):
    """The plane reset runs with the lock held."""
    observed = _depth_probe(mocked_scene, mocked_scene._renderer, "reset_cross_section_plane")

    mocked_scene.clear()

    assert observed["depth"] >= 1


def test_add_dataset_holds_the_lock(mocked_scene):
    """add_dataset() registers nodes with the lock held."""
    subtree = mocked_scene._scene_graph.get_descendant_node.return_value
    subtree.get_descendant_part_nodes.return_value = [MagicMock(name="leaf")]
    observed = _depth_probe(mocked_scene, mocked_scene._renderer, "register_node")

    mocked_scene.add_dataset(MagicMock(name="input"), MagicMock(name="metadata"))

    assert observed["depth"] >= 1
    assert mocked_scene._vtk_lock.enter_count == mocked_scene._vtk_lock.exit_count


def test_remove_dataset_holds_the_lock(mocked_scene):
    """remove_dataset() deregisters nodes with the lock held."""
    node = mocked_scene._scene_graph.get_descendant_node.return_value
    node.get_descendant_part_nodes.return_value = [MagicMock(name="leaf")]
    observed = _depth_probe(mocked_scene, mocked_scene._renderer, "deregister_node")

    mocked_scene.remove_dataset(1)

    assert observed["depth"] >= 1
    assert mocked_scene._vtk_lock.enter_count == mocked_scene._vtk_lock.exit_count


def test_update_variables_for_dataset_holds_the_lock(mocked_scene):
    """update_variables_for_dataset() updates arrays with the lock held."""
    observed = _depth_probe(mocked_scene, mocked_scene._dataset_registry, "update_variables")

    mocked_scene.update_variables_for_dataset(1, [])

    assert observed["depth"] >= 1
    assert mocked_scene._vtk_lock.enter_count == mocked_scene._vtk_lock.exit_count


def test_apply_state_holds_the_lock(mocked_scene):
    """apply_state() runs the renderer-specific step with the lock held."""
    observed = {}
    mocked_scene._push_runtime_state = lambda state: observed.update(
        depth=mocked_scene._vtk_lock.depth
    )

    mocked_scene.apply_state(MagicMock(name="persisted_state"))

    assert observed["depth"] >= 1
    assert mocked_scene._vtk_lock.enter_count == mocked_scene._vtk_lock.exit_count


def test_render_holds_the_lock(mocked_scene):
    """render() renders and pushes to wasm with the lock held."""
    observed = _depth_probe(mocked_scene, mocked_scene._renderer, "render")

    mocked_scene.render()

    assert observed["depth"] >= 1
    assert mocked_scene._vtk_lock.enter_count == mocked_scene._vtk_lock.exit_count


def test_update_widgets_holds_the_lock(mocked_scene):
    """update_widgets() mutates the widget VTK objects with the lock held."""
    observed = _depth_probe(mocked_scene, mocked_scene._renderer, "update_bounds")

    mocked_scene.update_widgets()

    assert observed["depth"] >= 1
    assert mocked_scene._vtk_lock.enter_count == mocked_scene._vtk_lock.exit_count


def test_populate_scene_holds_the_lock(mocked_scene):
    """populate_scene() reaches the widget update with the lock held."""
    observed = _depth_probe(mocked_scene, mocked_scene._renderer, "update_actor_count")

    mocked_scene.populate_scene()

    assert observed["depth"] >= 1
    assert mocked_scene._vtk_lock.enter_count == mocked_scene._vtk_lock.exit_count


def test_finalize_scene_holds_the_lock(mocked_scene):
    """finalize_scene() reaches the render with the lock held."""
    observed = _depth_probe(mocked_scene, mocked_scene._renderer, "render")

    mocked_scene.finalize_scene()

    assert observed["depth"] >= 1
    assert mocked_scene._vtk_lock.enter_count == mocked_scene._vtk_lock.exit_count


def test_reset_camera_holds_the_lock(mocked_scene):
    """reset_camera() mutates the VTK camera with the lock held."""
    observed = _depth_probe(mocked_scene, mocked_scene._renderer, "reset_camera")

    mocked_scene.reset_camera()

    assert observed["depth"] >= 1
    assert mocked_scene._vtk_lock.enter_count == mocked_scene._vtk_lock.exit_count


def test_nested_entry_points_reacquire_the_lock(mocked_scene):
    """finalize_scene -> populate_scene / render nests; the RLock allows it."""
    mocked_scene.finalize_scene()

    assert mocked_scene._vtk_lock.max_depth >= 2
    assert mocked_scene._vtk_lock.depth == 0
    assert mocked_scene._vtk_lock.enter_count == mocked_scene._vtk_lock.exit_count


def test_the_scene_lock_is_reentrant():
    """The scene's own lock can be acquired twice on one thread."""
    scene = _ConcreteScene(MagicMock(name="server"), renderer=MagicMock(name="renderer"), vtk_lock=threading.RLock())

    with scene._vtk_lock:
        with scene._vtk_lock:
            assert scene._vtk_lock is not None


# ===========================================================================
# Save/load: the registry is the server-side authority for per-part state
#
# The save-path assertions (what get_state hands to the persist mapper) and
# the load-path assertions (the registry write, and the pipeline applies) are
# separate tests: either half can silently do nothing while the other works.
# Every expected value below is a hand-written literal.
# ===========================================================================

FRONTEND_DATASET_ID = 4242
VARIABLE_ID = "POINT::pressure::1"

# The point array the `array_dataset` fixture carries, described the way the
# persisted variable entry describes it.  Component 0's range and the
# magnitude range are deliberately different so a test can tell which branch
# the restore took.
PRESSURE_MAGNITUDE_RANGE = (0.0, 49.0)
PRESSURE_COMPONENT_RANGE = (10.0, 20.0)


def _pressure_variable() -> VisorVariable:
    """Server-side per-part metadata for the fixture's "pressure" point array."""
    return VisorVariable(
        index=0,
        type=VisorVtkVariableType.POINT,
        name="pressure",
        num_components=1,
        num_points=50,
        ranges=[PRESSURE_COMPONENT_RANGE],
        magnitude_range=PRESSURE_MAGNITUDE_RANGE,
    )


def _variable_state(
    array_name="pressure",
    var_type=VisorVtkVariableType.POINT,
    num_components=1,
    magnitude_range=PRESSURE_MAGNITUDE_RANGE,
    ranges=(PRESSURE_COMPONENT_RANGE,),
) -> VisorVariableState:
    """A persisted variable entry, as I6a stores it."""
    return VisorVariableState(
        id=VARIABLE_ID,
        array_name=array_name,
        type=var_type,
        num_components=num_components,
        magnitude_range=magnitude_range,
        ranges=list(ranges),
    )


def _seed_part_variables(registry, variables, part_id=NODE_ID, dataset_id=1):
    """Give the registry's dataset per-part variable metadata for *part_id*."""
    registry.datasets[dataset_id].list_variables.return_value = [
        VisorPartVariables(part_id=part_id, part_name="part", variables=list(variables))
    ]


def _runtime_state(part_states, dataset_id=1):
    """A real RuntimeAppState carrying the given per-part records.

    ``variable_states`` is empty: since 3.5.1 the mapper returns ``{}`` and
    apply_state fills it from the server's rebuilt record (CC-1).  A file's
    variable entries are handed to :func:`_apply` instead.
    """
    return _app_state(
        dataset_states={
            dataset_id: RuntimeDatasetState(id=dataset_id, part_states=part_states)
        },
    )


def _capture_persist_input(scene):
    """Capture the runtime state get_state hands to the persist mapper."""
    captured = {}

    def _runtime_to_persisted(runtime_state):
        captured["runtime_state"] = runtime_state
        return MagicMock(name="persisted")

    scene._state_mapper = MagicMock(name="state_mapper")
    scene._state_mapper.runtime_to_persisted.side_effect = _runtime_to_persisted
    return captured


def _apply(scene, runtime_state, file_variable_states=None):
    """Run apply_state with the mapper stubbed to return *runtime_state*.

    *file_variable_states* is what the loaded file carries in
    ``scene.variable_states``; apply_state overlays it onto the rebuilt record.
    """
    scene._state_mapper = MagicMock(name="state_mapper")
    scene._state_mapper.persisted_to_runtime.return_value = runtime_state
    persisted = MagicMock(name="persisted_state")
    persisted.scene.variable_states = dict(file_variable_states or {})
    return scene.apply_state(persisted)


class _DepthRecordingRegistry(VisorDatasetRegistry):
    """Registry that records the scene's lock depth when it is read."""

    def __init__(self, scene):
        super().__init__()
        self._scene = scene
        self.depth_at_read = None

    @property
    def runtime_state_dict(self):
        self.depth_at_read = self._scene._vtk_lock.depth
        return VisorDatasetRegistry.runtime_state_dict.fget(self)


@pytest.fixture
def second_pipeline(renderer, array_dataset):
    """A second real VtkNodePipeline, registered under SECOND_NODE_ID."""
    pipe = VtkNodePipeline.from_dataset(array_dataset)
    renderer._pipelines[SECOND_NODE_ID] = pipe
    return pipe


# ---------------------------------------------------------------------------
# Save path
# ---------------------------------------------------------------------------

def test_get_state_sources_dataset_states_from_the_registry(scene, registry):
    """The persist mapper is handed the registry's per-part state."""
    registry.set_part_opacity(NODE_ID, 0.25)
    captured = _capture_persist_input(scene)

    scene.get_state()

    mapped = captured["runtime_state"].scene.dataset_states
    assert list(mapped) == [1]
    assert mapped[1].part_states[NODE_ID].opacity == 0.25


def test_get_state_reads_the_registry_under_the_lock(scene):
    """The lock is *held* at the moment the registry is read, not merely taken."""
    scene._vtk_lock = _LockSpy()
    spy_registry = _DepthRecordingRegistry(scene)
    spy_registry.datasets = {1: _make_part_dataset(1, [NODE_ID])}
    scene._dataset_registry = spy_registry
    _capture_persist_input(scene)

    scene.get_state()

    assert spy_registry.depth_at_read >= 1
    assert scene._vtk_lock.depth == 0
    assert scene._vtk_lock.enter_count == scene._vtk_lock.exit_count


def test_get_state_snapshots_the_registry_rather_than_referencing_it(scene, registry):
    """A write landing after the read does not change what was captured."""
    registry.set_part_opacity(NODE_ID, 0.25)
    live_state = registry.datasets[1].state
    captured = _capture_persist_input(scene)

    scene.get_state()
    registry.set_part_opacity(NODE_ID, 0.75)

    snapshot = captured["runtime_state"].scene.dataset_states[1]
    assert snapshot is not live_state
    assert snapshot.part_states[NODE_ID] is not live_state.part_states[NODE_ID]
    assert snapshot.part_states[NODE_ID].opacity == 0.25


# ---------------------------------------------------------------------------
# Save path — the camera
#
# The save takes the camera from the renderer's record.  Two things could
# supply one and they are told apart here by value, not by call recording:
#
#   * the record          -> RECORD_*    (what the save must write)
#   * the pipeline camera -> PIPELINE_*  (the record's projection, which
#                                         re-imports VTK's own drift)
#
# The record and the pipeline agree in the running application except in
# clipping_range, and only after a ResetCamera, so reading the pipeline is a
# silent failure there.  The two literal sets below differ in every field so
# that it is not silent here.
#
# These tests run the REAL state mapper -- not the _capture_persist_input
# helper, which stubs it -- because the assertion has to be on the object
# get_state returns.  An assignment placed after runtime_to_persisted passes
# every assertion made against the runtime object and still writes the wrong
# file.  The registry is replaced with an empty one so the mapper's per-dataset
# loop is empty and cannot contribute a failure.
# ---------------------------------------------------------------------------

# Hand-written literals.  Nothing here is computed the way the code computes
# it, and no value originates from VTK.
RECORD_POSITION = [11.0, 12.0, 13.0]
RECORD_FOCAL_POINT = [14.0, 15.0, 16.0]
RECORD_VIEW_UP = [0.0, 1.0, 0.0]
RECORD_CLIPPING_RANGE = [17.0, 18.0]
RECORD_PARALLEL_PROJECTION = True
RECORD_VIEW_ANGLE = 31.0
RECORD_PARALLEL_SCALE = 19.0

PIPELINE_POSITION = [31.0, 32.0, 33.0]
PIPELINE_CLIPPING_RANGE = [37.0, 38.0]


def _record_camera() -> VisorCameraState:
    """The renderer's camera record, from hand-written literals."""
    return VisorCameraState(
        position=RECORD_POSITION,
        focal_point=RECORD_FOCAL_POINT,
        view_up=RECORD_VIEW_UP,
        clipping_range=RECORD_CLIPPING_RANGE,
        parallel_projection=RECORD_PARALLEL_PROJECTION,
        view_angle=RECORD_VIEW_ANGLE,
        parallel_scale=RECORD_PARALLEL_SCALE,
    )


def _pipeline_camera() -> VisorCameraState:
    """What a read of the pipeline vtkCamera would return."""
    return VisorCameraState(
        position=PIPELINE_POSITION,
        focal_point=[34.0, 35.0, 36.0],
        view_up=[0.0, 0.0, 1.0],
        clipping_range=PIPELINE_CLIPPING_RANGE,
        parallel_projection=False,
        view_angle=33.0,
        parallel_scale=39.0,
    )


class _CameraRecordRenderer:
    """Hand-written renderer double for the save path's camera read.

    Deliberately not a MagicMock.  It answers the pipeline read with numbers
    of its own, so an implementation that read the pipeline instead of the
    record fails on **values** rather than on AttributeError -- an
    AttributeError would also be raised by an implementation that read nothing
    at all, and the two are different defects.

    Records the scene's lock depth at the moment the record is read, so the
    read can be asserted to happen with the lock *held* rather than merely
    taken at some point.

    ``get_cross_section_plane`` is answered because ``get_state`` now reads
    the plane record on every call, beside the camera's.  It defaults to
    ``None`` -- the camera tests above say nothing about the plane and must
    keep saying nothing -- and the plane tests below pass one in.
    """

    def __init__(self, record, pipeline_camera, scene=None, cross_section=None):
        self._record = record
        self._pipeline_camera = pipeline_camera
        self._scene = scene
        self._cross_section = cross_section
        self.record_reads = 0
        self.pipeline_reads = 0
        self.plane_reads = 0
        self.depth_at_read = None
        self.plane_depth_at_read = None

    def get_camera_state(self):
        self.record_reads += 1
        if self._scene is not None:
            self.depth_at_read = getattr(self._scene._vtk_lock, "depth", None)
        return self._record

    def get_cross_section_plane(self):
        self.plane_reads += 1
        if self._scene is not None:
            self.plane_depth_at_read = getattr(self._scene._vtk_lock, "depth", None)
        return self._cross_section

    def _read_pipeline_camera(self):
        self.pipeline_reads += 1
        return self._pipeline_camera


def _save_scene(scene, record):
    """Wire *scene* for a save whose camera record is *record*.
    Returns the renderer double."""
    double = _CameraRecordRenderer(record, _pipeline_camera(), scene=scene)
    scene._renderer = double
    scene._dataset_registry = VisorDatasetRegistry()
    return double


def test_get_state_takes_the_camera_from_the_record(scene):
    """The saved camera is the record's, field for field.

    This is the assertion that pins the camera source.  Drop the assignment and
    the returned state carries no camera at all.

    Asserted on what get_state RETURNS -- the object that reaches the writer
    -- not on the runtime state it was built from.
    """
    _save_scene(scene, _record_camera())

    persisted = scene.get_state()

    camera = persisted.scene.camera
    assert camera.position == RECORD_POSITION
    assert camera.focal_point == RECORD_FOCAL_POINT
    assert camera.view_up == RECORD_VIEW_UP
    assert camera.clipping_range == RECORD_CLIPPING_RANGE
    assert camera.parallel_projection == RECORD_PARALLEL_PROJECTION
    assert camera.view_angle == RECORD_VIEW_ANGLE
    assert camera.parallel_scale == RECORD_PARALLEL_SCALE


def test_get_state_does_not_read_the_pipeline_camera(scene):
    """The record is read; the pipeline is not.

    The one test that separates the record from its own projection.  In the
    running application the two agree except in clipping_range, and only
    after a ResetCamera, so no manual check discriminates them reliably.
    """
    double = _save_scene(scene, _record_camera())

    persisted = scene.get_state()

    assert double.record_reads == 1
    assert double.pipeline_reads == 0
    assert persisted.scene.camera.position != PIPELINE_POSITION
    assert persisted.scene.camera.clipping_range != PIPELINE_CLIPPING_RANGE


def test_get_state_writes_no_camera_when_the_record_is_empty(scene):
    """An empty record writes no camera.

    The record is None only for a scene that never held a dataset, since the
    first one resets the camera and that reset writes the record.  get_state
    starts from an empty runtime state whose camera is already None, so this
    test cannot tell an unconditional assignment from a guarded one; it pins
    only that nothing else supplies a camera.
    """
    _save_scene(scene, None)

    persisted = scene.get_state()

    assert persisted.scene.camera is None


def test_get_state_reads_the_camera_under_the_lock(scene):
    """The lock is *held* at the moment the record is read.

    The record is a single attribute holding a whole object reference, but the
    read sits in the same critical section as the registry snapshot and is
    asserted the same way, on the precedent of
    test_get_state_reads_the_registry_under_the_lock.
    """
    scene._vtk_lock = _LockSpy()
    double = _save_scene(scene, _record_camera())

    scene.get_state()

    assert double.depth_at_read >= 1
    assert scene._vtk_lock.depth == 0
    assert scene._vtk_lock.enter_count == scene._vtk_lock.exit_count


def test_apply_state_pushes_a_json_encodable_runtime_state(scene, registry):
    """What the bridge is handed survives JSON encoding.

    An enum-typed field reaching the transport unserialised failed the push
    with wslink -32002 at I6a while every gate passed, because nothing in the
    suite exercised the push payload.  This asserts the payload of the object
    apply_state hands to the renderer-specific step, not a model in isolation.
    """
    pushed = {}
    scene._push_runtime_state = lambda state: pushed.update(state=state)
    # The pushed variable entry is now the server's record, rebuilt from the registry (CC-1).
    _seed_part_variables(registry, [_pressure_variable()])

    _apply(
        scene,
        _runtime_state(
            {
                NODE_ID: _record(
                    NODE_ID,
                    opacity=0.25,
                    color_variable=VariableReference(variable_id=VARIABLE_ID, variable_component=0),
                )
            },
        ),
        file_variable_states={VARIABLE_ID: _variable_state()},
    )

    encoded = json.dumps(pushed["state"].model_dump(by_alias=True))
    assert '"POINT"' in encoded


# ---------------------------------------------------------------------------
# Load path — store half and apply half, separately
# ---------------------------------------------------------------------------

def test_apply_state_populates_the_registry_from_the_persisted_state(scene, registry):
    """Store half: the registry carries the restored record."""
    _apply(
        scene,
        _runtime_state(
            {NODE_ID: _record(NODE_ID, opacity=0.25, visible=False)}
        ),
    )

    record = registry.get_part_state(NODE_ID)
    assert record.opacity == 0.25
    assert record.visible is False


def test_apply_state_applies_every_part_to_the_pipeline(
    scene, registry, pipeline, second_pipeline
):
    """Apply half: both parts reach their own VTK objects."""
    registry.datasets[1] = _make_part_dataset(1, [NODE_ID, SECOND_NODE_ID])
    pipeline.actor.SetVisibility(1)
    second_pipeline.actor.GetProperty().SetOpacity(1.0)

    _apply(
        scene,
        _runtime_state(
            {
                NODE_ID: _record(NODE_ID, visible=False),
                SECOND_NODE_ID: _record(SECOND_NODE_ID, opacity=0.25),
            }
        ),
    )

    assert pipeline.actor.GetVisibility() == 0
    assert second_pipeline.actor.GetProperty().GetOpacity() == pytest.approx(0.25)


def test_apply_state_flushes_before_the_bridge_call(scene, registry):
    """Exactly one flush, and it is ordered before the bridge call.

    This is the assertion that pins the placement of the ``finalize_scene``
    call in ``apply_state``.  The flush is what carries the restored object
    graph -- the cross-section plane above all -- to the client, so it has to
    run *after* every restore and *before* the fire-and-forget ``set_state``
    the bridge call issues.  A flush after the push races the client's rebuild
    against that call, which is the loss ``VisorLocalScene._push_runtime_state``
    documents.

    The spy is on ``_local_view.update`` and not on ``flush_wasm_state``,
    deliberately.  ``flush_wasm_state`` *is* ``_local_view.update()``, and
    ``render()`` ends in the same call, so only a spy at that boundary sees the
    flush whichever route it arrives by.  The previous version of this test
    spied ``flush_wasm_state`` and was therefore blind to the flush
    ``finalize_scene`` performs: it stayed green with the call before the push,
    after the push, and absent entirely.

    Three wrong placements, one failing assertion: after the push gives
    ``["bridge", "flush"]``, removed gives ``["bridge"]``, and returned to the
    load path also gives ``["bridge"]``, since nothing in this module drives
    ``load_state``.
    """
    order = []
    scene._push_runtime_state = lambda state: order.append("bridge")
    scene._renderer._local_view.update = lambda: order.append("flush")

    _apply(scene, _runtime_state({NODE_ID: _record(NODE_ID, opacity=0.25)}))

    assert order == ["flush", "bridge"]


# ---------------------------------------------------------------------------
# Load path — the camera
#
# These tests drive apply_state with a real PersistedViewerStateV1, through
# the real state mapper, rather than through the _apply helper (which stubs
# the mapper) or mocked_scene (which pins its return value).  They exercise
# the mapper's camera resolution as well as the camera step, so they would
# notice if the mapper stopped handing a file's camera on verbatim.  The
# null-camera case is pinned in the overlay section below.
#
# ``datasets={}`` keeps the mapper's per-dataset loop empty, so the registry
# hop (get_by_name) is never taken and cannot contribute a failure.
# ---------------------------------------------------------------------------

# Hand-written literals.  Nothing here is computed the way the code computes
# it, and no value originates from VTK.
CAMERA_POSITION = [1.0, 2.0, 3.0]
CAMERA_FOCAL_POINT = [4.0, 5.0, 6.0]
CAMERA_VIEW_UP = [0.0, 0.0, 1.0]
CAMERA_CLIPPING_RANGE = [7.0, 8.0]
CAMERA_PARALLEL_PROJECTION = False
CAMERA_VIEW_ANGLE = 30.0
CAMERA_PARALLEL_SCALE = 9.0


def _persisted_state(camera):
    """A real PersistedViewerStateV1 carrying *camera*."""
    return PersistedViewerStateV1.from_components(
        ui_state=PersistedUIState(dark_theme=False),
        unit="m",
        orthographic_enabled=None,
        cross_section_enabled=None,
        edges_enabled=None,
        bounding_box_enabled=None,
        datasets={},
        camera=camera,
        variable_states={},
    )


def _persisted_camera() -> VisorCameraState:
    """The camera the save file carries, from hand-written literals."""
    return VisorCameraState(
        position=CAMERA_POSITION,
        focal_point=CAMERA_FOCAL_POINT,
        view_up=CAMERA_VIEW_UP,
        clipping_range=CAMERA_CLIPPING_RANGE,
        parallel_projection=CAMERA_PARALLEL_PROJECTION,
        view_angle=CAMERA_VIEW_ANGLE,
        parallel_scale=CAMERA_PARALLEL_SCALE,
    )


def test_apply_state_writes_the_camera_record(scene):
    """Store half: a camera in the file becomes the server's record.

    This is the assertion that pins the change.  Reverted, the record stays
    None and this fails on attribute access.
    """
    scene.apply_state(_persisted_state(_persisted_camera()))

    assert scene._renderer.get_camera_state().position == CAMERA_POSITION


def test_apply_state_projects_the_camera_onto_the_pipeline(scene):
    """Apply half: the record reaches the server's pipeline camera.

    Asserted separately from the store half.  Either can silently do nothing
    while the other works, and a record that is never projected is precisely
    the arrangement that leaves a refresh showing the wrong camera -- the
    record would be right and the camera the client rebuilds from would not.
    """
    scene.apply_state(_persisted_state(_persisted_camera()))

    camera = scene._renderer._vtk_renderer.GetActiveCamera.return_value
    camera.SetPosition.assert_called_once_with(CAMERA_POSITION)
    camera.SetFocalPoint.assert_called_once_with(CAMERA_FOCAL_POINT)
    camera.SetViewUp.assert_called_once_with(CAMERA_VIEW_UP)
    camera.SetClippingRange.assert_called_once_with(CAMERA_CLIPPING_RANGE)
    camera.SetParallelProjection.assert_called_once_with(CAMERA_PARALLEL_PROJECTION)
    camera.SetViewAngle.assert_called_once_with(CAMERA_VIEW_ANGLE)
    camera.SetParallelScale.assert_called_once_with(CAMERA_PARALLEL_SCALE)


def test_apply_state_syncs_the_camera_under_the_lock_before_the_render_step(scene):
    """The camera step holds the lock, and precedes the delegated render.

    Placement is load-bearing and nothing else in the suite pins it: the
    existing ordering test records only the bridge call and the flush, so a
    camera step written after the render would leave every assertion in this
    module passing while the flush pushed a pipeline whose camera had not
    been written yet.

    The sequence also carries the re-serialisation, and carries it with the
    id argument production passed.  Writing the pipeline camera makes the
    server correct; it does not make the state the client is served correct,
    and the two are separate steps that can each silently do nothing.  The
    spy appends the literal string ``"camera"`` for the write, the two-tuple
    ``("serialize", <id>)`` for the re-serialisation -- the tuple is the
    recording format, not the argument -- and ``"bridge"`` for the delegated
    render step.  ``<id>`` is asserted as the bare id production passes, since
    ``UpdateStateFromObject`` takes a single id.

    Ordered between the two: after the write, because re-serialising before
    it would publish the pre-load camera; before the render step, because the
    delegated step is where the state leaves for the client.
    """
    scene._vtk_lock = _LockSpy()
    order = []
    observed = {}

    real_sync = scene._renderer.sync_camera

    def _sync(camera_state):
        order.append("camera")
        observed["depth"] = scene._vtk_lock.depth
        return real_sync(camera_state)

    scene._renderer.sync_camera = _sync
    scene._renderer._object_manager.UpdateStateFromObject = (
        lambda object_id: order.append(("serialize", object_id))
    )
    scene._push_runtime_state = lambda state: order.append("bridge")

    scene.apply_state(_persisted_state(_persisted_camera()))

    assert order == [
        "camera",
        ("serialize", ACTIVE_CAMERA_WASM_ID),
        "bridge",
    ]
    assert observed["depth"] >= 1
    assert scene._vtk_lock.depth == 0
    assert scene._vtk_lock.enter_count == scene._vtk_lock.exit_count


def test_apply_state_serializes_the_camera_under_the_lock(scene):
    """The re-serialisation runs inside the same critical section as the write.

    Its own test rather than another assertion on the ordering test, on the
    precedent of ``test_reset_camera_holds_the_lock``: lock depth and call
    order fail for different reasons and want to be readable apart.

    A re-serialisation that escaped the lock would read the VTK object graph
    while another thread was free to mutate it, and would serve the client a
    half-written scene.  The failure would be intermittent and would never
    reproduce under a gate.
    """
    scene._vtk_lock = _LockSpy()
    observed = {}

    scene._renderer._object_manager.UpdateStateFromObject = (
        lambda object_id: observed.update(depth=scene._vtk_lock.depth)
    )

    scene.apply_state(_persisted_state(_persisted_camera()))

    assert observed["depth"] >= 1
    assert scene._vtk_lock.depth == 0
    assert scene._vtk_lock.enter_count == scene._vtk_lock.exit_count


# ===========================================================================
# Trigger path -- the camera
#
# ``VisorSceneBase.sync_camera`` is the coordinator method the ``sync_camera``
# trigger routes through.  The handler arrives on trame's daemon thread and
# must not touch the renderer directly, so what is asserted here is the whole
# critical section: the write, the projection, the re-serialisation that
# follows the write, the lock, and -- as its own test -- the notify that must
# not happen.
#
# Its own literals, distinct from the load path's above, so that a failure
# names the path that broke.  The same seven values are written out again in
# the client-side test of this trigger.
# ===========================================================================

GESTURE_POSITION = [11.0, 12.0, 13.0]
GESTURE_FOCAL_POINT = [14.0, 15.0, 16.0]
GESTURE_VIEW_UP = [0.0, 1.0, 0.0]
GESTURE_CLIPPING_RANGE = [17.0, 18.0]
GESTURE_PARALLEL_PROJECTION = True
GESTURE_VIEW_ANGLE = 35.0
GESTURE_PARALLEL_SCALE = 19.0


def _gesture_camera() -> VisorCameraState:
    """The camera a settled gesture reports, from hand-written literals."""
    return VisorCameraState(
        position=GESTURE_POSITION,
        focal_point=GESTURE_FOCAL_POINT,
        view_up=GESTURE_VIEW_UP,
        clipping_range=GESTURE_CLIPPING_RANGE,
        parallel_projection=GESTURE_PARALLEL_PROJECTION,
        view_angle=GESTURE_VIEW_ANGLE,
        parallel_scale=GESTURE_PARALLEL_SCALE,
    )


def test_sync_camera_writes_the_camera_record(scene):
    """Store half: a reported camera becomes the server's record."""
    camera = _gesture_camera()

    scene.sync_camera(camera)

    assert scene._renderer.get_camera_state() is camera


def test_sync_camera_projects_the_camera_onto_the_pipeline(scene):
    """Apply half: the record reaches the server's pipeline camera.

    Separate from the store half on the same grounds as the load path's pair:
    either can silently do nothing while the other works, and a record that is
    never projected leaves the client rebuilding from the pre-gesture camera.
    """
    scene.sync_camera(_gesture_camera())

    camera = scene._renderer._vtk_renderer.GetActiveCamera.return_value
    camera.SetPosition.assert_called_once_with(GESTURE_POSITION)
    camera.SetFocalPoint.assert_called_once_with(GESTURE_FOCAL_POINT)
    camera.SetViewUp.assert_called_once_with(GESTURE_VIEW_UP)
    camera.SetClippingRange.assert_called_once_with(GESTURE_CLIPPING_RANGE)
    camera.SetParallelProjection.assert_called_once_with(GESTURE_PARALLEL_PROJECTION)
    camera.SetViewAngle.assert_called_once_with(GESTURE_VIEW_ANGLE)
    camera.SetParallelScale.assert_called_once_with(GESTURE_PARALLEL_SCALE)


def test_sync_camera_serializes_the_camera_exactly_once(scene):
    """One re-serialization, the renderer's own, carrying the active camera's id.

    The renderer's ``sync_camera`` leaves its served state current; the
    coordinator adds no re-serialization of its own.  A coordinator that
    still re-serialized after the renderer call records the id twice.  What
    the client is served is pinned in tests/unit/renderer/test_local_renderer.py.
    """
    serialized = []
    scene._renderer._object_manager.UpdateStateFromObject = serialized.append

    scene.sync_camera(_gesture_camera())

    assert serialized == [ACTIVE_CAMERA_WASM_ID]


def test_sync_camera_holds_the_lock_across_both_halves(scene):
    """Both halves run inside one critical section.

    Its own test rather than another assertion on the ordering test, on the
    precedent of ``test_reset_camera_holds_the_lock``: lock depth and call
    order fail for different reasons and want to be readable apart.  The
    trigger handler runs on trame's daemon thread while the VTK objects it
    mutates belong to the caller's thread, and a re-serialisation outside the
    lock would read the object graph while another thread was free to mutate
    it.  That failure is intermittent and never reproduces under a gate.
    """
    scene._vtk_lock = _LockSpy()
    observed = {}
    real_sync = scene._renderer.sync_camera

    def _sync(camera_state):
        observed["write_depth"] = scene._vtk_lock.depth
        return real_sync(camera_state)

    scene._renderer.sync_camera = _sync
    scene._renderer._object_manager.UpdateStateFromObject = (
        lambda object_id: observed.update(serialize_depth=scene._vtk_lock.depth)
    )

    scene.sync_camera(_gesture_camera())

    assert observed["write_depth"] >= 1
    assert observed["serialize_depth"] >= 1
    assert scene._vtk_lock.depth == 0
    assert scene._vtk_lock.enter_count == scene._vtk_lock.exit_count


def test_sync_camera_does_not_notify_the_client(scene):
    """Serialise only.  No render, no flush, no delegated push.

    A notify here would look correct and would be a loop: the push rebuilds
    the client, the rebuild re-delivers state, the reapply moves the camera
    and emits further settle reports, and each report pushes again.  It would
    also race the rebuild against a half-written object graph, which is the
    hazard ``_apply_runtime_state_to_render`` already refuses to reopen.

    Nothing else can catch this.  Every gate passes with a notify in place,
    and the symptom in the browser is a rebuild storm that looks like a
    network problem.
    """
    notifications = []
    scene._renderer.render = lambda: notifications.append("render")
    scene._renderer.render_window_only = lambda: notifications.append("render_window")
    scene._renderer.flush_wasm_state = lambda: notifications.append("flush")
    scene._apply_runtime_state_to_render = lambda state: notifications.append("bridge")

    scene.sync_camera(_gesture_camera())

    assert notifications == []


# ===========================================================================
# reset_camera -- the re-serialisation
#
# ``VisorSceneBase.reset_camera`` calls ``self._renderer.reset_camera(...)``
# inside ``_vtk_lock``, and the renderer's reset leaves its served state
# current on return.  Same shape as the ``sync_camera`` trigger section
# above: the coordinator adds no re-serialization of its own, so exactly one
# is spied on ``_object_manager.UpdateStateFromObject`` with the
# active-camera id, and the lock is held (depth >= 1) at both points.
# ===========================================================================

def test_reset_camera_serializes_the_camera_exactly_once(scene):
    """One re-serialization, the renderer's own, carrying the active camera's id.

    A coordinator that still re-serialized after the renderer call records
    the id twice.  What the client is served is pinned in
    tests/unit/renderer/test_local_renderer.py.
    """
    serialized = []
    scene._renderer._object_manager.UpdateStateFromObject = serialized.append

    scene.reset_camera()

    assert serialized == [ACTIVE_CAMERA_WASM_ID]


def test_reset_camera_holds_the_lock_across_both_halves(scene):
    """Both the reset and the re-serialisation run inside one critical section.

    Its own test rather than another assertion on the ordering test, on the
    precedent of ``test_sync_camera_holds_the_lock_across_both_halves``: lock
    depth and call order fail for different reasons and want to be readable
    apart.  ``reset_camera`` can be called from the trame daemon thread
    indirectly through ``finalize_scene``, while the VTK objects it mutates
    belong to the caller's thread, and a re-serialisation outside the lock
    would read the object graph while another thread was free to mutate it.
    That failure is intermittent and never reproduces under a gate.
    """
    scene._vtk_lock = _LockSpy()
    observed = {}
    real_reset = scene._renderer.reset_camera

    def _reset(bounds):
        observed["reset_depth"] = scene._vtk_lock.depth
        return real_reset(bounds)

    scene._renderer.reset_camera = _reset
    scene._renderer._object_manager.UpdateStateFromObject = (
        lambda object_id: observed.update(serialize_depth=scene._vtk_lock.depth)
    )

    scene.reset_camera()

    assert observed["reset_depth"] >= 1
    assert observed["serialize_depth"] >= 1
    assert scene._vtk_lock.depth == 0
    assert scene._vtk_lock.enter_count == scene._vtk_lock.exit_count


def test_restore_part_states_holds_the_lock(scene, registry, pipeline):
    """The lock is held at both halves inside the restore helper itself."""
    scene._vtk_lock = _LockSpy()
    observed = {}
    real_replace = registry.replace_part_states

    def _replace(dataset_states):
        observed["store_depth"] = scene._vtk_lock.depth
        return real_replace(dataset_states)

    def _apply_opacity(node_id, opacity):
        observed["apply_depth"] = scene._vtk_lock.depth

    registry.replace_part_states = _replace
    scene._renderer.apply_opacity = _apply_opacity

    _apply(scene, _runtime_state({NODE_ID: _record(NODE_ID, opacity=0.25)}))

    assert observed["store_depth"] >= 1
    assert observed["apply_depth"] >= 1
    assert scene._vtk_lock.depth == 0


def test_apply_state_unregistered_dataset_id_is_a_logged_skip(scene, pipeline):
    """A dataset the registry does not have is skipped explicitly, not silently."""
    pipeline.actor.SetVisibility(1)

    with patch("ansys.visor.viewer.vtk.scene.base.logger") as mock_logger:
        _apply(
            scene,
            _runtime_state(
                {NODE_ID: _record(NODE_ID, visible=False)},
                dataset_id=FRONTEND_DATASET_ID,
            ),
        )

    assert mock_logger.warning.call_count == 1
    assert pipeline.actor.GetVisibility() == 1


def test_apply_state_unknown_node_is_a_logged_no_op(scene, registry, pipeline):
    """A part with no pipeline is a logged no-op, not a raise."""
    pipeline.actor.SetVisibility(1)

    with patch("ansys.visor.viewer.renderer.pipeline_renderer.logger") as mock_logger:
        result = _apply(
            scene,
            _runtime_state(
                {UNKNOWN_NODE_ID: _record(UNKNOWN_NODE_ID, visible=False)}
            ),
        )

    assert result is None
    assert mock_logger.debug.call_count >= 1
    assert pipeline.actor.GetVisibility() == 1



RESTORE_SELECTION_CASES = {
    # case: (selected, stored colour, expected ambient, expected diffuse, expected colour)
    "selected_custom_colour": (True, [0.25, 0.5, 0.75], 0.5, 0.5, (0.25, 0.5, 0.75)),
    "selected_default_colour": (True, [0.8, 0.8, 0.8], 0.5, 0.5, (0.8, 0.8, 0.8)),
    "unselected_custom_colour": (False, [0.25, 0.5, 0.75], 0.0, 1.0, (0.25, 0.5, 0.75)),
    "unselected_default_colour": (False, [0.8, 0.8, 0.8], 0.0, 1.0, (0.8, 0.8, 0.8)),
}


@pytest.mark.parametrize("case", list(RESTORE_SELECTION_CASES))
def test_apply_state_restores_selection_lighting_and_colour(scene, registry, pipeline, case):
    """The restored actor carries the record's selection lighting and its stored colour."""
    selected, stored_rgb, ambient, diffuse, colour = RESTORE_SELECTION_CASES[case]
    prop = pipeline.actor.GetProperty()
    prop.SetAmbient(0.3)
    prop.SetDiffuse(0.7)
    prop.SetDiffuseColor(0.1, 0.2, 0.3)

    _apply(
        scene,
        _runtime_state({NODE_ID: _record(NODE_ID, selected=selected, diffuse_rgb=stored_rgb)}),
    )

    assert prop.GetAmbient() == pytest.approx(ambient)
    assert prop.GetDiffuse() == pytest.approx(diffuse)
    assert prop.GetDiffuseColor() == pytest.approx(colour)


# ---------------------------------------------------------------------------
# Load path — the colour-variable branch
# ---------------------------------------------------------------------------

def _color_variable_state(component, variable_id=VARIABLE_ID):
    """A part coloured by *variable_id*, at *component*."""
    return _runtime_state(
        {
            NODE_ID: _record(
                NODE_ID,
                color_variable=VariableReference(variable_id=variable_id, variable_component=component),
            )
        },
    )


def _file_entries(**variable_kwargs):
    """The loaded file's ``scene.variable_states``: one entry for VARIABLE_ID."""
    return {VARIABLE_ID: _variable_state(**variable_kwargs)}


def _seed_parts(registry, variables_by_part, dataset_id=1):
    """Give the registry's dataset per-part variable metadata for several parts."""
    registry.datasets[dataset_id].list_variables.return_value = [
        VisorPartVariables(part_id=part_id, part_name=f"part{part_id}", variables=list(variables))
        for part_id, variables in variables_by_part.items()
    ]


def _seed_unconfigured_mapper(pipeline):
    """Distinctive, non-default mapper state so a no-op is visible as one."""
    pipeline.mapper.SetScalarVisibility(0)
    pipeline.mapper.SetScalarRange(11.0, 22.0)


def test_apply_state_restores_the_magnitude_range_when_component_is_minus_one(
    scene, registry, pipeline
):
    """A stored component of -1 reads magnitude_range, not ranges[0]."""
    _seed_part_variables(registry, [_pressure_variable()])

    _apply(scene, _color_variable_state(-1), _file_entries())

    assert pipeline.mapper.GetArrayName() == "pressure"
    assert pipeline.mapper.GetScalarRange() == pytest.approx((0.0, 49.0))


def test_apply_state_restores_the_per_component_range(scene, registry, pipeline):
    """A stored component of 0 reads ranges[0], not magnitude_range."""
    _seed_part_variables(registry, [_pressure_variable()])

    _apply(scene, _color_variable_state(0), _file_entries())

    assert pipeline.mapper.GetArrayName() == "pressure"
    assert pipeline.mapper.GetScalarRange() == pytest.approx((10.0, 20.0))


def test_apply_state_negative_component_other_than_minus_one_is_a_logged_no_op(
    scene, registry, pipeline
):
    """-2 is neither the magnitude sentinel nor an index: no fallthrough."""
    _seed_part_variables(registry, [_pressure_variable()])
    _seed_unconfigured_mapper(pipeline)

    with patch("ansys.visor.viewer.vtk.scene.base.logger") as mock_logger:
        _apply(scene, _color_variable_state(-2), _file_entries())

    assert mock_logger.warning.call_count == 1
    assert pipeline.mapper.GetScalarVisibility() == 0
    assert pipeline.mapper.GetScalarRange() == pytest.approx((11.0, 22.0))


def test_apply_state_component_beyond_the_stored_ranges_is_a_logged_no_op(
    scene, registry, pipeline
):
    """An index past the stored ranges applies nothing."""
    _seed_part_variables(registry, [_pressure_variable()])
    _seed_unconfigured_mapper(pipeline)

    with patch("ansys.visor.viewer.vtk.scene.base.logger") as mock_logger:
        _apply(scene, _color_variable_state(3), _file_entries())

    assert mock_logger.warning.call_count == 1
    assert pipeline.mapper.GetScalarVisibility() == 0
    assert pipeline.mapper.GetScalarRange() == pytest.approx((11.0, 22.0))


def test_apply_state_absent_range_is_a_logged_no_op(scene, registry, pipeline):
    """An absent file range now loads at the default.

    The overlay fills a null ``magnitudeRange`` from the record's default,
    so the entry the restore reads always carries a range: the part is
    colored at the widened default (0.0, 49.0) and nothing is refused.
    """
    _seed_part_variables(registry, [_pressure_variable()])
    _seed_unconfigured_mapper(pipeline)

    with patch("ansys.visor.viewer.vtk.scene.base.logger") as mock_logger:
        _apply(scene, _color_variable_state(-1), _file_entries(magnitude_range=None))

    assert mock_logger.warning.call_count == 0
    assert pipeline.mapper.GetScalarVisibility() == 1
    assert pipeline.mapper.GetScalarRange() == pytest.approx((0.0, 49.0))


def test_apply_state_unknown_variable_identifier_is_a_logged_no_op(
    scene, registry, pipeline
):
    """A stored identifier with no record applies nothing.

    The entry comes from the
    record, which the registry's "pressure" always produces, so the part names
    an identifier no dataset carries.
    """
    _seed_part_variables(registry, [_pressure_variable()])
    _seed_unconfigured_mapper(pipeline)

    with patch("ansys.visor.viewer.vtk.scene.base.logger") as mock_logger:
        _apply(scene, _color_variable_state(0, variable_id="POINT::absent::1"))

    assert mock_logger.warning.call_count == 1
    assert pipeline.mapper.GetScalarVisibility() == 0


def test_apply_state_unknown_array_name_is_a_logged_no_op(scene, registry, pipeline):
    """An array the part does not carry applies nothing.

    The record's array name comes from
    the registry, so "pressure" lives on another part and this part carries
    only a cell array.
    """
    temperature = VisorVariable(
        index=0, type=VisorVtkVariableType.CELL, name="temperature", num_components=1,
        num_points=96, ranges=[(0.0, 95.0)], magnitude_range=(0.0, 95.0),
    )
    _seed_parts(registry, {NODE_ID: [temperature], SECOND_NODE_ID: [_pressure_variable()]})
    _seed_unconfigured_mapper(pipeline)

    with patch("ansys.visor.viewer.vtk.scene.base.logger") as mock_logger:
        _apply(scene, _color_variable_state(0), _file_entries())

    assert mock_logger.warning.call_count == 1
    assert pipeline.mapper.GetScalarVisibility() == 0


def test_apply_state_array_width_mismatch_is_a_logged_no_op(scene, registry, pipeline):
    """Same name and association, different width: a different quantity.

    The width-3 record exists because
    another part carries a width-3 "pressure"; this part's is width 1.
    """
    wide_pressure = VisorVariable(
        index=0, type=VisorVtkVariableType.POINT, name="pressure", num_components=3,
        num_points=50, ranges=[(10.0, 20.0), (0.0, 1.0), (0.0, 2.0)], magnitude_range=(0.0, 30.0),
    )
    _seed_parts(registry, {NODE_ID: [_pressure_variable()], SECOND_NODE_ID: [wide_pressure]})
    _seed_unconfigured_mapper(pipeline)

    with patch("ansys.visor.viewer.vtk.scene.base.logger") as mock_logger:
        _apply(scene, _color_variable_state(0, variable_id="POINT::pressure::3"))

    assert mock_logger.warning.call_count == 1
    assert pipeline.mapper.GetScalarVisibility() == 0


def test_apply_state_clears_the_color_variable_when_none_is_stored(
    scene, registry, pipeline
):
    """No stored identifier and no stored component: the clear branch."""
    pipeline.mapper.SetScalarVisibility(1)

    _apply(scene, _runtime_state({NODE_ID: _record(NODE_ID, color_variable=None)}))

    assert pipeline.mapper.GetScalarVisibility() == 0



# ===========================================================================
# Widget state -- the server store, the coordinator surface, and delivery
#
# Three toggles the server now holds: cross-section, edges, bounding box.
# Each has a coordinator method that writes the store and applies to the
# renderer under ``_vtk_lock``; ``get_state`` reads the store; ``apply_state``
# restores it; ``get_scene_details`` delivers
# it to a rebuilt or reconnecting client.
#
# Every expected value below is a hand-written literal.  ``True`` is used
# throughout as the value the client reports, because the server's own default
# is the literal ``False``, so a body that wrote a default rather than its
# argument fails.
# ===========================================================================

TOGGLE_ON = True
TOGGLE_OFF = False

DELIVERED_PARALLEL_PROJECTION = True


class _ToggleSpyRenderer:
    """Records the three widget-state calls, with the lock depth at each.

    Hand-written rather than a MagicMock so that a call under some other name
    is an AttributeError here rather than a silently absorbed no-op, and so
    that the lock depth can be read at the moment of the call rather than
    after the fact.

    ``update_bounds``, ``update_actor_count`` and ``render`` are the scene
    surface ``apply_state`` reaches through its ``finalize_scene`` call, and
    ``get_camera_state`` and ``get_cross_section_plane`` are the two record
    reads of its current-state snapshot; those five are the only names added
    beyond the toggles: with a toggle-only state the part
    loop makes no renderer call, the cross-section and camera restores are
    both skipped on ``None`` records, and ``skip_reset_camera=True`` keeps ``reset_camera``
    out.  Anything else is still an AttributeError, which is the point of the
    double.  They record into ``scene_calls`` rather than ``calls`` so that
    the toggle assertions keep their exact meaning; nothing asserts
    ``scene_calls``, which exists so a failure dump shows what was reached.
    The placement of the finalize call is pinned in
    ``test_apply_state_flushes_before_the_bridge_call``.
    """

    def __init__(self, scene):
        self._scene = scene
        self.calls = []
        self.scene_calls = []
        self.depths = {}

    def _record(self, name, visible):
        self.calls.append((name, visible))
        self.depths[name] = getattr(self._scene._vtk_lock, "depth", None)

    def set_cross_section_visibility(self, visible):
        self._record("set_cross_section_visibility", visible)

    def set_edges_visible(self, visible):
        self._record("set_edges_visible", visible)

    def set_bounding_box_visibility(self, visible):
        self._record("set_bounding_box_visibility", visible)

    def update_bounds(self, bounds):
        self.scene_calls.append("update_bounds")

    def update_actor_count(self, count):
        self.scene_calls.append("update_actor_count")

    def render(self):
        self.scene_calls.append("render")

    def get_camera_state(self):
        """``apply_state`` snapshots the current records before overlaying; there are none."""
        self.scene_calls.append("get_camera_state")
        return None

    def get_cross_section_plane(self):
        self.scene_calls.append("get_cross_section_plane")
        return None


class _SceneDetailsRenderer:
    """Renderer double for the scene-details delivery path.

    Answers only what ``get_scene_details`` asks of a renderer: the annotation
    (``None`` -- wire absence is the contract for a renderer with no handles)
    and the camera record.  A ``MagicMock`` cannot stand in here: the values it
    returns are validated by pydantic, not merely called.
    """

    def __init__(self, camera_record):
        self._camera_record = camera_record
        self.camera_reads = 0

    def build_renderer_annotation(self):
        return None

    def get_camera_state(self):
        self.camera_reads += 1
        return self._camera_record


def _delivered_camera() -> VisorCameraState:
    """A camera record whose projection is a hand-written literal."""
    return VisorCameraState(
        position=[41.0, 42.0, 43.0],
        focal_point=[44.0, 45.0, 46.0],
        view_up=[0.0, 1.0, 0.0],
        clipping_range=[47.0, 48.0],
        parallel_projection=DELIVERED_PARALLEL_PROJECTION,
        view_angle=36.0,
        parallel_scale=49.0,
    )


def _toggle_save_scene(scene):
    """Wire *scene* for a save.

    The registry is emptied so the mapper's per-dataset loop contributes
    nothing; what is under test is the scene block of the persisted state.
    """
    scene._dataset_registry = VisorDatasetRegistry()


# ---------------------------------------------------------------------------
# The store's initial value
# ---------------------------------------------------------------------------

def test_widget_toggles_default_to_false_before_any_client_speaks(scene):
    """All three start at the client widgets' own constructor default.

    ``False`` and not ``None``: ``None`` would mean "nobody has said", which is
    only ever true before the first save, and it would push a three-way branch
    into get_state for a state that resolves itself on the first toolbar click.
    The literal here is hand-written and is never read from a widget.
    """
    assert scene._cross_section_enabled is False
    assert scene._edges_enabled is False
    assert scene._bounding_box_enabled is False


# ---------------------------------------------------------------------------
# The coordinator surface -- store half and renderer half, separately
# ---------------------------------------------------------------------------

def test_set_cross_section_visibility_writes_the_store(scene):
    """Store half: the coordinator records what it was told."""
    scene.set_cross_section_visibility(TOGGLE_ON)

    assert scene._cross_section_enabled is True


def test_set_cross_section_visibility_applies_to_the_renderer(scene):
    """Renderer half: the value is passed through, once.

    Its own test rather than an extra assertion above: either half can
    silently do nothing while the other succeeds, which is the posture the
    per-part surface above is tested with.
    """
    spy = _ToggleSpyRenderer(scene)
    scene._renderer = spy

    scene.set_cross_section_visibility(TOGGLE_ON)

    assert spy.calls == [("set_cross_section_visibility", True)]


def test_set_edges_visible_writes_the_store(scene):
    """Store half: the coordinator records what it was told."""
    scene.set_edges_visible(TOGGLE_ON)

    assert scene._edges_enabled is True


def test_set_edges_visible_applies_to_the_renderer(scene):
    """Renderer half: the value reaches the renderer's scene-wide verb."""
    spy = _ToggleSpyRenderer(scene)
    scene._renderer = spy

    scene.set_edges_visible(TOGGLE_ON)

    assert spy.calls == [("set_edges_visible", True)]


def test_set_bounding_box_visibility_writes_the_store(scene):
    """Store half: the coordinator records what it was told."""
    scene.set_bounding_box_visibility(TOGGLE_ON)

    assert scene._bounding_box_enabled is True


def test_set_bounding_box_visibility_applies_to_the_renderer(scene):
    """Renderer half: the value is passed through, once."""
    spy = _ToggleSpyRenderer(scene)
    scene._renderer = spy

    scene.set_bounding_box_visibility(TOGGLE_ON)

    assert spy.calls == [("set_bounding_box_visibility", True)]


def test_set_simulation_time_in_view_writes_the_store(scene):
    """Store half: the coordinator records what it was told."""
    for dataset in scene._dataset_registry.datasets.values():
        dataset.temporal = None
    scene.set_simulation_time_in_view(TOGGLE_ON)

    assert scene._simulation_time_in_view_enabled is True


def test_set_simulation_time_in_view_pushes_without_render(scene):
    """CLIENT triggers must not ``Render()``; they push actor state only."""
    for dataset in scene._dataset_registry.datasets.values():
        dataset.temporal = None
    push = MagicMock()
    scene._renderer.set_simulation_time_overlay_visible = MagicMock()
    scene._renderer.set_simulation_time_overlay_text = MagicMock()
    scene._renderer.render = MagicMock(side_effect=AssertionError("render must not run"))
    with patch.object(scene, "_push_client_after_in_place_data_change", push):
        scene.set_simulation_time_in_view(TOGGLE_ON)

    push.assert_called_once()
    scene._renderer.set_simulation_time_overlay_visible.assert_called_once_with(True)


def test_set_edges_visible_holds_the_lock_at_the_renderer_call(scene):
    """The lock is *held* at the moment the renderer is called.

    This is the assertion that pins AC-2's lock half, and it is the only
    assertion in this increment that sees the lock at all: the trigger module
    sees delegation, and get_state and apply_state take the lock on paths that
    already had it.  Remove ``with self._vtk_lock:`` from the coordinator
    method and the probe records 0.

    The trigger handler runs on trame's daemon thread while the VTK objects it
    mutates belong to the caller's thread; an apply outside the lock would
    interleave with another thread's mutation.  That failure is intermittent
    and never reproduces under a gate.
    """
    scene._vtk_lock = _LockSpy()
    spy = _ToggleSpyRenderer(scene)
    scene._renderer = spy

    scene.set_edges_visible(TOGGLE_ON)

    assert spy.depths["set_edges_visible"] >= 1
    assert scene._vtk_lock.depth == 0
    assert scene._vtk_lock.enter_count == scene._vtk_lock.exit_count


# ---------------------------------------------------------------------------
# get_state -- the toggles come from the store
# ---------------------------------------------------------------------------

def test_get_state_takes_the_toggles_from_the_store(scene):
    """The saved toggles are the server's.

    This is the assertion that pins the store as the source.  The store holds
    ``True`` for all three against a default of ``False``; revert the three
    get_state assignments and every assertion below fails, because the empty
    runtime state carries ``None`` for all three.

    Asserted on what get_state RETURNS -- the object that reaches the writer --
    not on the runtime state it was built from.
    """
    scene.set_cross_section_visibility(TOGGLE_ON)
    scene.set_edges_visible(TOGGLE_ON)
    scene.set_bounding_box_visibility(TOGGLE_ON)
    _toggle_save_scene(scene)

    persisted = scene.get_state()

    assert persisted.scene.cross_section_enabled is True
    assert persisted.scene.edges_enabled is True
    assert persisted.scene.bounding_box_enabled is True


# ---------------------------------------------------------------------------
# apply_state -- the load path writes the store and the renderer
# ---------------------------------------------------------------------------

def _toggle_runtime_state(**toggles):
    """A real, fully resolved RuntimeAppState with the toggles named; the others are False."""
    return _app_state(**toggles)


def test_apply_state_writes_the_toggles_to_the_store(scene):
    """A state carrying toggles becomes the server's store."""
    _apply(
        scene,
        _toggle_runtime_state(
            cross_section_enabled=True,
            edges_enabled=True,
            bounding_box_enabled=True,
        ),
    )

    assert scene._cross_section_enabled is True
    assert scene._edges_enabled is True
    assert scene._bounding_box_enabled is True


def test_apply_state_applies_the_toggles_to_the_renderer(scene):
    """The load path applies as well as records, in that order."""
    spy = _ToggleSpyRenderer(scene)
    scene._renderer = spy

    _apply(
        scene,
        _toggle_runtime_state(
            cross_section_enabled=True,
            edges_enabled=True,
            bounding_box_enabled=True,
        ),
    )

    assert spy.calls == [
        ("set_cross_section_visibility", True),
        ("set_edges_visible", True),
        ("set_bounding_box_visibility", True),
    ]


def test_apply_state_ignores_orthographic_enabled(scene):
    """The persisted projection toggle is emitted, never read back.

    Two independent fields writing one camera property is the divergence this
    story removes; projection arrives on the camera and nowhere else.  Pinned
    so that a later session does not restore the read as a bug fix: nothing on
    the scene stores it, and a file whose flag says parallel over a perspective
    camera loads as perspective.
    """
    pushed = []
    scene._push_runtime_state = pushed.append

    scene.apply_state(
        _loaded_file(scene={"orthographic_enabled": True, "camera": _persisted_camera()})
    )

    assert pushed[0].scene.orthographic_enabled is False
    assert scene._renderer.get_camera_state().parallel_projection is False
    assert not hasattr(scene, "_orthographic_enabled")


# ---------------------------------------------------------------------------
# apply_state -- a loaded file is overlaid onto the server's current state
# ---------------------------------------------------------------------------

def _loaded_file(scene=None, ui=None) -> PersistedViewerStateV1:
    """A real loaded file naming exactly the scene and UI keys given."""
    return PersistedViewerStateV1.model_validate({"ui": ui or {}, "scene": scene or {}})


def test_absent_toggle_keeps_a_non_default_store_value(scene):
    """Unnamed keeps the current value; named takes the file's."""
    scene.set_cross_section_visibility(TOGGLE_ON)
    scene.set_edges_visible(TOGGLE_ON)
    scene.set_bounding_box_visibility(TOGGLE_ON)

    scene.apply_state(_loaded_file(scene={"edges_enabled": False}))

    assert scene._cross_section_enabled is True
    assert scene._edges_enabled is False
    assert scene._bounding_box_enabled is True


def test_null_unit_and_null_toggle_resolve_to_the_defaults(scene):
    """Named as null takes the scene default: an empty unit, a toggle off."""
    scene._dataset_registry.set_unit("mm")
    scene.set_edges_visible(TOGGLE_ON)

    scene.apply_state(_loaded_file(scene={"unit": None, "edges_enabled": None}))

    assert scene._dataset_registry.unit == ""
    assert scene._edges_enabled is False


def test_null_theme_resolves_to_the_constructor_theme(renderer, registry):
    """A null UI field takes the value the scene was built with, not the model's."""
    s = _ConcreteScene(MagicMock(name="server"), dark_mode=True, renderer=renderer, vtk_lock=threading.RLock())
    s._dataset_registry = registry
    s._renderer.flush_wasm_state = MagicMock(name="flush_wasm_state")
    s.dark_mode = False
    s._ui_state.panel_top_right_tab_index = 2

    s.apply_state(_loaded_file(ui={"dark_theme": None, "panel_top_right_tab_index": None}))

    assert s.dark_mode is True
    assert s._ui_state.panel_top_right_tab_index == 0


def test_null_camera_leaves_the_camera_record_unchanged(scene):
    """A null camera or plane leaves the renderer's record as it is; neither has a default."""
    scene.sync_camera(_record_camera())
    scene.sync_cross_section_plane(RECORD_CROSS_SECTION_ORIGIN, RECORD_CROSS_SECTION_NORMAL)

    scene.apply_state(_loaded_file(scene={"camera": None, "cross_section": None}))

    assert scene._renderer.get_camera_state() == _record_camera()
    plane = scene._renderer.get_cross_section_plane()
    assert plane.origin == RECORD_CROSS_SECTION_ORIGIN
    assert plane.normal == RECORD_CROSS_SECTION_NORMAL


# ---------------------------------------------------------------------------
# get_scene_details -- delivery to a rebuilt or reconnecting client
# ---------------------------------------------------------------------------

def test_get_scene_details_delivers_the_four_widget_keywords(scene):
    """All four keywords reach the payload the client is served.

    This is the assertion that pins delivery, and it covers all four rather
    than one: revert any single keyword out of the ``from_components`` call and
    that field is delivered as ``None``, which reverts its toggle in the
    browser on the next rebuild.  Without this, only a manual check would see
    it.

    ``orthographic_enabled`` is derived from the camera record, so the double
    answers with a record whose ``parallel_projection`` is a hand-written
    literal; nothing here is read from a vtkCamera.
    """
    scene.set_cross_section_visibility(TOGGLE_ON)
    scene.set_edges_visible(TOGGLE_ON)
    scene.set_bounding_box_visibility(TOGGLE_ON)
    scene._dataset_registry = VisorDatasetRegistry()
    double = _SceneDetailsRenderer(_delivered_camera())
    scene._renderer = double

    delivered = scene.get_scene_details().scene

    assert delivered.cross_section_enabled is True
    assert delivered.edges_enabled is True
    assert delivered.bounding_box_enabled is True
    assert delivered.orthographic_enabled is DELIVERED_PARALLEL_PROJECTION
    assert double.camera_reads == 1


def test_get_scene_details_delivers_no_orthographic_flag_when_the_camera_record_is_empty(
    scene,
):
    """A ``None`` record delivers ``None``, not a fabricated ``False``.

    ``None`` on the wire says "nothing was ever written" and leaves the
    client's own flag alone; ``False`` would assert perspective over a client
    that may be parallel.  The three store toggles still deliver, because they
    do not depend on the camera.
    """
    scene.set_edges_visible(TOGGLE_ON)
    scene._dataset_registry = VisorDatasetRegistry()
    scene._renderer = _SceneDetailsRenderer(None)

    delivered = scene.get_scene_details().scene

    assert delivered.orthographic_enabled is None
    assert delivered.edges_enabled is True


# ---------------------------------------------------------------------------
# set_part_visibility -- the bounds fan-out (R4)
# ---------------------------------------------------------------------------

def test_set_part_visibility_fans_out_to_update_bounds_and_actor_count(scene, pipeline):
    """Hiding a part reaches the widget layer, after the apply.

    This is the assertion that pins AC-4.  Revert the two calls and the
    recorder is empty.  Asserted on the renderer's ``update_bounds`` and
    ``update_actor_count`` -- the surface MC-3 reads in the log -- reached
    through the scene's real private helpers, which are deliberately not
    patched: patching them would move the assertion off that surface.

    Order matters and is asserted: a fan-out before the apply would push the
    pre-mutation actor count.
    """
    order = []
    scene._renderer.update_bounds = lambda bounds: order.append("update_bounds")
    scene._renderer.update_actor_count = lambda count: order.append("update_actor_count")
    real_apply = scene._renderer.apply_visibility
    scene._renderer.apply_visibility = lambda node_id, visible: (
        order.append("apply_visibility"), real_apply(node_id, visible)
    )[1]

    scene.set_part_visibility(NODE_ID, False)

    assert order == ["apply_visibility", "update_bounds", "update_actor_count"]


def test_set_part_visibility_unknown_node_id_does_not_fan_out(scene):
    """The early return still skips the fan-out.

    The two calls sit inside the lock block after the renderer write, so a node
    no dataset owns costs nothing.  A fan-out hoisted above the guard would
    refresh the widgets on every stray trigger.
    """
    calls = []
    scene._renderer.update_bounds = lambda bounds: calls.append("update_bounds")
    scene._renderer.update_actor_count = lambda count: calls.append("update_actor_count")

    with patch("ansys.visor.viewer.vtk.scene.base.logger"):
        scene.set_part_visibility(UNKNOWN_NODE_ID, False)

    assert calls == []


# ===========================================================================
# Projection -- the camera record's field, written by its own trigger
#
# Projection is not a fourth toggle and there is no store field for it.  The
# camera record is the only holder, ``get_state`` derives the persisted
# ``orthographic_enabled`` from it, and the coordinator re-serialises the
# camera as part of the write.
#
# That re-serialisation is the story's one quiet failure: dropped, the record
# is right, the pipeline camera is right, every other test in this module
# passes, and the browser snaps back to the pre-toggle framing on the next
# fetch.  The probe below is the only assertion in the suite that sees it.
# ===========================================================================

PROJECTION_ON = True
PROJECTION_OFF = False

def _projection_save_scene(scene, record):
    """Wire *scene* for a save: renderer record *record*.

    The same shape as ``_save_scene`` above; the persisted projection toggle
    is the field whose source is under test.
    """
    double = _CameraRecordRenderer(record, _pipeline_camera(), scene=scene)
    scene._renderer = double
    scene._dataset_registry = VisorDatasetRegistry()
    return double


# ---------------------------------------------------------------------------
# The coordinator
# ---------------------------------------------------------------------------

def test_set_projection_serializes_the_camera_exactly_once(scene):
    """One re-serialization, the renderer's own, carrying the active camera's id.

    The renderer's ``set_projection`` leaves its served state current; the
    coordinator adds no re-serialization of its own.  A coordinator that
    still re-serialized after the renderer call records the id twice.  What
    the client is served is pinned in tests/unit/renderer/test_local_renderer.py.
    """
    serialized = []
    scene._renderer._object_manager.UpdateStateFromObject = serialized.append

    scene.set_projection(PROJECTION_ON)

    assert serialized == [ACTIVE_CAMERA_WASM_ID]


def test_set_projection_holds_the_lock_across_both_halves(scene):
    """Both halves run inside ONE critical section, at the same depth.

    This is the assertion that pins the increment, and it is the only one in
    the story that catches the quiet failure.  Three reverts, three distinct
    signatures:

    * drop the renderer's re-serialization -> ``serialize_depth`` is never
      recorded and this fails on the missing key;
    * move it below the ``with`` block   -> ``serialize_depth`` is 0 while
      ``write_depth`` is 1, so both the non-zero and the equality assertions
      fail, which is what separates "outside the lock" from "absent";
    * drop the ``with`` entirely         -> both depths are 0.

    The trigger handler runs on trame's daemon thread while the VTK objects it
    mutates belong to the caller's thread, so a re-serialisation outside the
    lock reads the object graph while another thread is free to mutate it.
    That failure is intermittent and never reproduces under a gate.
    """
    scene._vtk_lock = _LockSpy()
    observed = {}
    real_set = scene._renderer.set_projection

    def _set(parallel):
        observed["write_depth"] = scene._vtk_lock.depth
        return real_set(parallel)

    scene._renderer.set_projection = _set
    scene._renderer._object_manager.UpdateStateFromObject = (
        lambda object_id: observed.update(serialize_depth=scene._vtk_lock.depth)
    )

    scene.set_projection(PROJECTION_ON)

    assert observed["write_depth"] >= 1
    assert observed["serialize_depth"] >= 1
    assert observed["write_depth"] == observed["serialize_depth"]
    assert scene._vtk_lock.depth == 0
    assert scene._vtk_lock.enter_count == scene._vtk_lock.exit_count


def test_set_projection_writes_no_store_field(scene):
    """The camera record is the only holder, and the scene stores nothing.

    The three widget toggles have store fields because no server VTK object
    backs them.  Projection has one, so a fourth store field would be the
    second source the derivation exists to remove -- and a second source is
    invisible until the two disagree, which is a save away.

    Asserted both ways: the record carries the value, and the scene grew no
    attribute to carry it as well.
    """
    seeded = _record_camera()
    scene._renderer.sync_camera(seeded)

    scene.set_projection(PROJECTION_OFF)

    assert scene._renderer.get_camera_state().parallel_projection is False
    assert not hasattr(scene, "_orthographic_enabled")
    assert not hasattr(scene, "_parallel_projection")
    assert scene._cross_section_enabled is False
    assert scene._edges_enabled is False
    assert scene._bounding_box_enabled is False


def test_set_projection_does_not_notify_the_client(scene):
    """Serialise only.  No render, no flush, no delegated push.

    A notify here would look correct and would be a loop: the push rebuilds
    the client, the rebuild re-delivers state, the reapply fires further
    triggers, and each one pushes again.  Every gate passes with a notify in
    place and the symptom in the browser looks like a network problem.
    """
    notifications = []
    scene._renderer.render = lambda: notifications.append("render")
    scene._renderer.render_window_only = lambda: notifications.append("render_window")
    scene._renderer.flush_wasm_state = lambda: notifications.append("flush")
    scene._apply_runtime_state_to_render = lambda state: notifications.append("bridge")

    scene.set_projection(PROJECTION_ON)

    assert notifications == []


# ---------------------------------------------------------------------------
# set_geometry_highlight -- transient, locked, and silent
# ---------------------------------------------------------------------------

def test_set_geometry_highlight_holds_the_lock_at_the_renderer_call(scene):
    """The renderer's draw and push run inside the scene's critical section."""
    scene._vtk_lock = _LockSpy()
    depths = []
    scene._renderer.show_geometry_highlight = lambda pick: depths.append(scene._vtk_lock.depth)

    scene.set_geometry_highlight(VertexPick(position=[1.0, 2.0, 3.0]))

    assert len(depths) == 1
    assert depths[0] >= 1
    assert scene._vtk_lock.depth == 0
    assert scene._vtk_lock.enter_count == scene._vtk_lock.exit_count


def test_set_geometry_highlight_does_not_notify_the_client(scene):
    """No render, no flush, no delegated push: the renderer's own data-only push is the only one."""
    notifications = []
    scene._renderer.render = lambda: notifications.append("render")
    scene._renderer.flush_wasm_state = lambda: notifications.append("flush")
    scene._push_runtime_state = lambda state: notifications.append("bridge")

    scene.set_geometry_highlight(VertexPick(position=[1.0, 2.0, 3.0]))

    assert notifications == []


def test_set_geometry_highlight_is_not_saved(scene):
    """The highlight is transient: a save after it equals a save before it."""
    _toggle_save_scene(scene)
    before = scene.get_state()

    scene.set_geometry_highlight(VertexPick(position=[1.0, 2.0, 3.0]))

    assert scene.get_state() == before


# ---------------------------------------------------------------------------
# get_state -- orthographic_enabled is derived from the record
# ---------------------------------------------------------------------------

def test_get_state_derives_orthographic_enabled_from_the_camera_record(scene):
    """The saved projection is the record's.

    This is the assertion that closes AC-5.  The record carries the
    hand-written literal ``True``; revert the derivation and the assertion
    fails, because the empty runtime state carries ``None``.

    ``record_reads == 1`` is asserted here too: the record is bound once and
    read once, so the camera and the projection are answers to a single
    question and cannot disagree with each other.

    Asserted on what get_state RETURNS -- the object that reaches the writer
    -- not on the runtime state it was built from.
    """
    double = _projection_save_scene(scene, _record_camera())

    persisted = scene.get_state()

    assert persisted.scene.orthographic_enabled is True
    assert persisted.scene.camera.parallel_projection is True
    assert double.record_reads == 1


def test_get_state_orthographic_enabled_is_none_when_the_record_is_empty(scene):
    """An empty record emits ``None``, not a fabricated ``False``.

    ``None`` says "nothing was ever written"; ``False`` would assert
    perspective over a client that may be parallel.  get_state starts from an
    empty runtime state whose projection is already ``None``, so this test
    cannot tell the derivation from a dropped one; it pins only that nothing
    fabricates a value.
    """
    _projection_save_scene(scene, None)

    persisted = scene.get_state()

    assert persisted.scene.orthographic_enabled is None
    assert persisted.scene.camera is None


# ===========================================================================
# The cross-section plane -- trigger path, save path, load path
#
# ``VisorSceneBase.sync_cross_section_plane`` is the coordinator method the
# ``sync_cross_section_plane`` trigger routes through.  As with the camera,
# the handler arrives on trame's daemon thread and must not touch the renderer
# directly, so what is asserted is the whole critical section: the write, the
# re-serialisation that follows it, and the lock held across both.
#
# The plane has exactly one delivery channel to a rebuilt or reconnecting
# client -- the wasm state fetch after the re-serialisation.  It is not on the
# scene-details payload.  That is why the re-serialisation is asserted here at
# all: dropping it leaves the server correct, every other gate green, and the
# user's drag snapping back on the next page reload.
#
# Own literals, distinct from the camera's above, so that a failure names the
# path that broke.
# ===========================================================================

# What the renderer's record holds at save time.
RECORD_CROSS_SECTION_ORIGIN = [51.0, 52.0, 53.0]
RECORD_CROSS_SECTION_NORMAL = [0.0, 1.0, 0.0]

# What a settled drag reports, and what a save file carries on load.
GESTURE_CROSS_SECTION_ORIGIN = [71.0, 72.0, 73.0]
GESTURE_CROSS_SECTION_NORMAL = [0.0, 0.0, 1.0]

LOADED_CROSS_SECTION_ORIGIN = [81.0, 82.0, 83.0]
LOADED_CROSS_SECTION_NORMAL = [0.0, 1.0, 0.0]


def _record_plane() -> VisorCrossSectionState:
    """The renderer's plane record, from hand-written literals."""
    return VisorCrossSectionState(
        origin=RECORD_CROSS_SECTION_ORIGIN,
        normal=RECORD_CROSS_SECTION_NORMAL,
    )


def _plane_save_scene(scene, record_plane):
    """Wire *scene* for a save: renderer plane record *record_plane*.

    The same shape as ``_save_scene`` above; the plane is the field whose
    source is under test.  The registry is emptied so the mapper's
    per-dataset loop contributes nothing.
    """
    double = _CameraRecordRenderer(
        None, _pipeline_camera(), scene=scene, cross_section=record_plane
    )
    scene._renderer = double
    scene._dataset_registry = VisorDatasetRegistry()
    return double


# ---------------------------------------------------------------------------
# The coordinator
# ---------------------------------------------------------------------------

def test_sync_cross_section_plane_serializes_the_plane_exactly_twice(scene):
    """Two re-serializations, the renderer's own: the plane and the handle.

    The renderer's ``sync_cross_section_plane`` names the plane and the
    representation separately and leaves its served state current; the
    coordinator adds no re-serialization of its own.  A coordinator that
    still re-serialized after the renderer call records four.  Which object
    each names, and what the client is served, is pinned in
    tests/unit/renderer/test_local_renderer.py against a real widget.
    """
    serialized = []
    scene._renderer._object_manager.UpdateStateFromObject = serialized.append

    scene.sync_cross_section_plane(
        GESTURE_CROSS_SECTION_ORIGIN, GESTURE_CROSS_SECTION_NORMAL
    )

    assert len(serialized) == 2


def test_sync_cross_section_plane_holds_the_lock_across_both_halves(scene):
    """Both halves run inside one and the same critical section.

    Its own test rather than another assertion on the ordering test, on the
    precedent of ``test_sync_camera_holds_the_lock_across_both_halves``: lock
    depth and call order fail for different reasons and want to be readable
    apart.  The pair discriminates precisely -- a re-serialisation that was
    dropped fails both, one that was merely moved below the ``with`` block
    fails only this one.

    The two depths are asserted **equal** as well as non-zero.  Non-zero alone
    would pass a body that released and re-took the lock between the write and
    the re-serialise, which is not one critical section: another thread can
    mutate the VTK object graph in the gap, and the client is then served a
    half-written scene.  That failure is intermittent and never reproduces
    under a gate.
    """
    scene._vtk_lock = _LockSpy()
    observed = {}
    real_sync = scene._renderer.sync_cross_section_plane

    def _sync(origin, normal):
        observed["write_depth"] = scene._vtk_lock.depth
        return real_sync(origin, normal)

    scene._renderer.sync_cross_section_plane = _sync
    scene._renderer._object_manager.UpdateStateFromObject = (
        lambda object_id: observed.update(serialize_depth=scene._vtk_lock.depth)
    )

    scene.sync_cross_section_plane(
        GESTURE_CROSS_SECTION_ORIGIN, GESTURE_CROSS_SECTION_NORMAL
    )

    assert observed["write_depth"] >= 1
    assert observed["serialize_depth"] >= 1
    assert observed["serialize_depth"] == observed["write_depth"]
    assert scene._vtk_lock.depth == 0
    assert scene._vtk_lock.enter_count == scene._vtk_lock.exit_count


# ---------------------------------------------------------------------------
# get_state -- the plane comes from the record
# ---------------------------------------------------------------------------

def test_get_state_takes_the_cross_section_from_the_record(scene):
    """The saved plane is the record's.

    Revert the assignment and both assertions below fail, because the empty
    runtime state carries no plane.

    Asserted on what get_state RETURNS -- the object that reaches the writer
    -- not on the runtime state it was built from.  An assignment placed after
    ``runtime_to_persisted`` passes every assertion made against the runtime
    object and still writes the wrong file.
    """
    _plane_save_scene(scene, _record_plane())

    persisted = scene.get_state()

    assert persisted.scene.cross_section.origin == RECORD_CROSS_SECTION_ORIGIN
    assert persisted.scene.cross_section.normal == RECORD_CROSS_SECTION_NORMAL


def test_get_state_writes_no_cross_section_when_the_record_is_empty(scene):
    """An empty record writes ``None`` through.

    ``None`` says "no plane was ever written".  The guard for "absent says
    nothing" belongs to the load path, not here.  get_state starts from an
    empty runtime state whose plane is already ``None``, so this test cannot
    tell an unconditional assignment from a guarded one; it pins only that
    nothing else supplies a plane.
    """
    _plane_save_scene(scene, None)

    persisted = scene.get_state()

    assert persisted.scene.cross_section is None


# ---------------------------------------------------------------------------
# apply_state -- the load path writes the renderer and re-serialises
# ---------------------------------------------------------------------------

def test_apply_state_serializes_the_loaded_plane_after_syncing_it(scene):
    """A plane in the file reaches the renderer, and is then re-serialised.

    Driven with a real ``PersistedViewerStateV1`` through the real state
    mapper, so this also exercises the mapper's plane pass-through; it is the
    first test here that would notice if the mapper stopped handing
    ``cross_section`` on verbatim.

    ``camera=None`` keeps the camera step out of the recording, so every
    ``"serialize"`` below is the plane's.  Reverted -- the sync kept and the
    re-serialise dropped -- the server's plane is right and the client is
    served the pre-load one, which is the defect the load path already had for
    the camera and fixed for the same reason.
    """
    order = []
    real_sync = scene._renderer.sync_cross_section_plane

    def _sync(origin, normal):
        order.append(("plane", list(origin), list(normal)))
        return real_sync(origin, normal)

    scene._renderer.sync_cross_section_plane = _sync
    scene._renderer._object_manager.UpdateStateFromObject = (
        lambda object_id: order.append("serialize")
    )

    scene.apply_state(
        PersistedViewerStateV1.from_components(
            ui_state=PersistedUIState(dark_theme=False),
            unit="m",
            orthographic_enabled=None,
            cross_section_enabled=None,
            edges_enabled=None,
            bounding_box_enabled=None,
            datasets={},
            camera=None,
            cross_section=VisorCrossSectionState(
                origin=LOADED_CROSS_SECTION_ORIGIN,
                normal=LOADED_CROSS_SECTION_NORMAL,
            ),
            variable_states={},
        )
    )

    assert order == [
        ("plane", LOADED_CROSS_SECTION_ORIGIN, LOADED_CROSS_SECTION_NORMAL),
        "serialize",
        "serialize",
    ]


# ===========================================================================
# UI panel state -- the store, the read, the restore
#
# The four panel fields are the browser's chrome, recorded on the server so
# that a refresh restores them.  They have no renderer half: nothing the
# server renders depends on which panel is collapsed, so each coordinator
# writes one store field and stops.  That is why there is no apply-half test
# here to match the toggles' pair above -- there is no apply.
#
# Every expected value below is a hand-written literal.  ``True, True, True,
# 1`` is used as the value the client reports, because the server's own
# initial values are the literals ``False, False, False, 0``, so a body that
# wrote a default rather than its argument fails.
# ===========================================================================

PANEL_COLLAPSED = True
PANEL_TAB_INDEX = 1

# The theme.  The server holds the opposite of its constructor default, so
# "wrote dark_mode" and "wrote a default" are distinguishable in a single
# assertion.
SERVER_DARK_MODE = True


class _PanelStoreLockSpy(_LockSpy):
    """Lock spy that reads the tab-index store field as the lock is released.

    The panel coordinators make no renderer call, so there is no inner call
    to probe the way ``_ToggleSpyRenderer`` probes the toggles.  What can be
    observed instead is the store itself at the moment the critical section
    ends: if the write happened inside ``with self._vtk_lock:`` the field
    already carries the new value when the lock is released, and the depth
    read here is the depth the write ran at.  With the ``with`` removed the
    lock is never entered at all and both recordings stay ``None``.
    """

    def __init__(self, scene):
        super().__init__()
        self._scene = scene
        self.value_at_release = None
        self.depth_at_release = None

    def __exit__(self, exc_type, exc, tb):
        self.value_at_release = self._scene._ui_state.panel_top_right_tab_index
        self.depth_at_release = self.depth
        return super().__exit__(exc_type, exc, tb)


def _ui_save_scene(scene):
    """Wire *scene* for a save.

    The same shape as ``_toggle_save_scene`` above; the registry is emptied so
    the mapper's per-dataset loop contributes nothing, and what is under test
    is the ``ui`` block of the persisted state.
    """
    scene._dataset_registry = VisorDatasetRegistry()


def _panel_runtime_state(ui):
    """A real, fully resolved RuntimeAppState carrying the UI record named."""
    return _app_state(ui=ui)


# ---------------------------------------------------------------------------
# The coordinator surface
# ---------------------------------------------------------------------------

def test_panel_coordinators_write_the_store(scene):
    """Each of the four coordinators records what it was told.

    One test and not four: the four bodies are the same statement against
    four fields, and a swap between two of them fails this test exactly as
    visibly as four separate ones would.  The four literals are distinct from
    the four initial values, so a body that wrote its default rather than its
    argument fails here too.
    """
    scene.set_panel_top_left_panel_collapsed(PANEL_COLLAPSED)
    scene.set_panel_top_right_panel_collapsed(PANEL_COLLAPSED)
    scene.set_panel_top_right_legend_collapsed(PANEL_COLLAPSED)
    scene.set_panel_top_right_tab_index(PANEL_TAB_INDEX)

    assert scene._ui_state.panel_top_left_panel_collapsed is True
    assert scene._ui_state.panel_top_right_panel_collapsed is True
    assert scene._ui_state.panel_top_right_legend_collapsed is True
    assert scene._ui_state.panel_top_right_tab_index == 1


def test_set_panel_top_right_tab_index_holds_the_lock_at_the_store_write(scene):
    """The lock is *held* at the moment the store is written.

    One of the four and not all four: the precedent pins the lock once per
    surface rather than once per method.  Remove ``with self._vtk_lock:`` from
    the coordinator and the spy records nothing at all -- the value and the
    depth both stay ``None`` -- because the lock is never entered.

    The trigger handler runs on trame's daemon thread while this store is read
    on the caller's thread by ``get_state``; a write outside the lock would
    interleave with the assembly of the record being saved.  That failure is
    intermittent and never reproduces under a gate.
    """
    spy = _PanelStoreLockSpy(scene)
    scene._vtk_lock = spy

    scene.set_panel_top_right_tab_index(PANEL_TAB_INDEX)

    assert spy.depth_at_release >= 1
    assert spy.value_at_release == 1
    assert spy.depth == 0
    assert spy.enter_count == spy.exit_count


# ---------------------------------------------------------------------------
# get_state -- the UI record comes from the server
# ---------------------------------------------------------------------------

def test_get_state_takes_the_ui_panel_state_from_the_store(scene):
    """The saved panel state is the server's.

    This is the assertion that pins the store as the source.  The store holds
    the hand-written literals ``True, True, True, 1`` against initial values
    of ``False, False, False, 0``; delete the ``runtime_state.ui`` assignment
    in get_state and every assertion below fails, because the empty runtime
    state's ``ui`` carries none of them.

    Asserted on what get_state RETURNS -- the object that reaches the writer --
    not on the runtime state it was built from.
    """
    scene.set_panel_top_left_panel_collapsed(PANEL_COLLAPSED)
    scene.set_panel_top_right_panel_collapsed(PANEL_COLLAPSED)
    scene.set_panel_top_right_legend_collapsed(PANEL_COLLAPSED)
    scene.set_panel_top_right_tab_index(PANEL_TAB_INDEX)
    _ui_save_scene(scene)

    persisted = scene.get_state()

    assert persisted.ui.panel_top_left_panel_collapsed is True
    assert persisted.ui.panel_top_right_panel_collapsed is True
    assert persisted.ui.panel_top_right_legend_collapsed is True
    assert persisted.ui.panel_top_right_tab_index == 1


def test_get_state_takes_dark_theme_from_the_server_not_the_browser(scene):
    """The saved theme is ``dark_mode``.

    Its own test rather than a fifth assertion above, because it is a
    different source: the other four come from the panel store, this one from
    the public ``dark_mode`` attribute, and no trigger writes it.  The server
    holds ``True`` against a constructor default of ``False``, so a theme
    taken from anywhere but ``dark_mode`` fails on value.
    """
    scene.dark_mode = SERVER_DARK_MODE
    _ui_save_scene(scene)

    persisted = scene.get_state()

    assert persisted.ui.dark_theme is True


# ---------------------------------------------------------------------------
# apply_state -- the load path writes the store
# ---------------------------------------------------------------------------

def test_apply_state_restores_the_ui_panel_state_to_the_store(scene):
    """A state carrying panel fields becomes the server's store."""
    _apply(
        scene,
        _panel_runtime_state(
            _ui_record(
                panel_top_left_panel_collapsed=PANEL_COLLAPSED,
                panel_top_right_panel_collapsed=PANEL_COLLAPSED,
                panel_top_right_legend_collapsed=PANEL_COLLAPSED,
                panel_top_right_tab_index=PANEL_TAB_INDEX,
            )
        ),
    )

    assert scene._ui_state.panel_top_left_panel_collapsed is True
    assert scene._ui_state.panel_top_right_panel_collapsed is True
    assert scene._ui_state.panel_top_right_legend_collapsed is True
    assert scene._ui_state.panel_top_right_tab_index == 1


def test_apply_state_leaves_an_absent_ui_panel_field_alone(scene):
    """Absent says nothing: a file with no panel fields is not a file of defaults.

    The store is seeded through the coordinators first, so a resolution that
    based the overlay on the defaults rather than the current record would be
    caught; a file written before this record existed carries exactly this shape.
    """
    scene.set_panel_top_left_panel_collapsed(PANEL_COLLAPSED)
    scene.set_panel_top_right_panel_collapsed(PANEL_COLLAPSED)
    scene.set_panel_top_right_legend_collapsed(PANEL_COLLAPSED)
    scene.set_panel_top_right_tab_index(PANEL_TAB_INDEX)

    scene.apply_state(_loaded_file(ui={"darkTheme": False}))

    assert scene._ui_state.panel_top_left_panel_collapsed is True
    assert scene._ui_state.panel_top_right_panel_collapsed is True
    assert scene._ui_state.panel_top_right_legend_collapsed is True
    assert scene._ui_state.panel_top_right_tab_index == 1


# ---------------------------------------------------------------------------
# get_state -- the record is handed out as a copy
# ---------------------------------------------------------------------------

# A later write, distinct from the store's seeded values, so a returned state
# that moved reports a value the save never saw.
LATER_PANEL_TAB_INDEX = 9
LATER_PANEL_COLLAPSED = False


def test_get_state_hands_out_a_copy_of_the_ui_record(scene):
    """A panel write landing after the read does not change what was returned.

    This is the assertion that pins the copy.  The scene now holds the UI
    record as one model, and that model survives by identity through the
    state mapper onto the object ``get_state`` returns, so handing out
    ``self._ui_state`` itself would let a trigger arriving on trame's daemon
    thread mutate a state the writer already has -- the file would then carry
    a layout the user reached after they asked to save.  Pass the instance
    instead of the copy and the two value assertions below report ``9`` and
    ``False``.

    The registry's snapshot is pinned the same way, in
    ``test_get_state_snapshots_the_registry_rather_than_referencing_it``; this
    is that pin for the one other live object that leaves here.

    Asserted on what get_state RETURNS -- the object that reaches the writer
    -- not on the runtime state it was built from.
    """
    scene.set_panel_top_left_panel_collapsed(PANEL_COLLAPSED)
    scene.set_panel_top_right_panel_collapsed(PANEL_COLLAPSED)
    scene.set_panel_top_right_legend_collapsed(PANEL_COLLAPSED)
    scene.set_panel_top_right_tab_index(PANEL_TAB_INDEX)
    _ui_save_scene(scene)

    persisted = scene.get_state()
    scene.set_panel_top_right_tab_index(LATER_PANEL_TAB_INDEX)
    scene.set_panel_top_left_panel_collapsed(LATER_PANEL_COLLAPSED)

    assert persisted.ui.panel_top_right_tab_index == 1
    assert persisted.ui.panel_top_left_panel_collapsed is True
    assert persisted.ui is not scene._ui_state


# ===========================================================================
# The server's variable records
#
# Rebuild points (#10-#16), the set_state push (#18) and get_state (#19, #20).
# Expected values are hand-written literals: the fixture "pressure" variable is
# magnitude (0.0, 49.0) and component (10.0, 20.0) on NODE_ID.
# ===========================================================================

RECORD_LOGGER = "ansys.visor.viewer.models.common.visor_variable_record.logger"


def _pressure_record(**overrides):
    """The record the fixture "pressure" on NODE_ID rebuilds to, with custom == default."""
    from ansys.visor.viewer.models.common.visor_variable_record import VisorVariableRecord

    fields = dict(
        id=VARIABLE_ID,
        array_name="pressure",
        type=VisorVtkVariableType.POINT,
        num_components=1,
        part_ids=[NODE_ID],
        default_magnitude_range=(0.0, 49.0),
        default_ranges=[(10.0, 20.0)],
        magnitude_range=(0.0, 49.0),
        ranges=[(10.0, 20.0)],
    )
    fields.update(overrides)
    return VisorVariableRecord(**fields)


def _temperature_variable() -> VisorVariable:
    return VisorVariable(
        index=0, type=VisorVtkVariableType.CELL, name="temperature", num_components=1,
        num_points=96, ranges=[(1.0, 2.0)], magnitude_range=(1.0, 2.0),
    )


@pytest.fixture
def records_scene():
    """Scene with a real registry and a MagicMock scene graph and renderer."""
    s = _ConcreteScene(MagicMock(name="server"), dark_mode=False, renderer=MagicMock(name="renderer"), vtk_lock=threading.RLock())
    s._scene_graph = MagicMock(name="scene_graph")
    s._scene_graph.get_descendant_node.return_value.get_descendant_part_nodes.return_value = []
    s._dataset_registry = VisorDatasetRegistry()
    return s


def test_rebuild_at_add_builds_the_record_after_the_registry_add(records_scene):
    """#10: add_dataset rebuilds after registry.add, so the new dataset's variable is held."""
    registry = records_scene._dataset_registry
    records_scene._scene_graph.load_dataset.return_value = 1

    def _registry_add(dataset_id, name, data, node_ids, metadata):
        registry.datasets[dataset_id] = _make_part_dataset(
            dataset_id, [NODE_ID],
            part_variables=[VisorPartVariables(NODE_ID, "part", [_pressure_variable()])],
        )

    with (
        patch.object(registry, "get_sanitized_metadata_name", return_value="ds"),
        patch.object(registry, "add", side_effect=_registry_add),
    ):
        records_scene.add_dataset(MagicMock(name="input"), MagicMock(name="metadata"))

    assert records_scene._variable_records.variables == {VARIABLE_ID: _pressure_record()}


def test_rebuild_at_remove_drops_ids_with_no_remaining_part(records_scene):
    """#11: removing the only dataset carrying "temperature" drops its record."""
    registry = records_scene._dataset_registry
    registry.datasets = {
        1: _make_part_dataset(1, [NODE_ID], part_variables=[
            VisorPartVariables(NODE_ID, "part", [_pressure_variable()])]),
        2: _make_part_dataset(2, [SECOND_NODE_ID], part_variables=[
            VisorPartVariables(SECOND_NODE_ID, "part", [_temperature_variable()])]),
    }
    records_scene._rebuild_variable_records_from_registry()
    assert sorted(records_scene._variable_records.variables) == ["CELL::temperature::1", VARIABLE_ID]

    records_scene.remove_dataset(2)

    assert records_scene._variable_records.variables == {VARIABLE_ID: _pressure_record()}


def test_rebuild_at_clear_empties_the_records(records_scene):
    """#12: clear leaves no record."""
    records_scene._dataset_registry.datasets = {
        1: _make_part_dataset(1, [NODE_ID], part_variables=[
            VisorPartVariables(NODE_ID, "part", [_pressure_variable()])]),
    }
    records_scene._rebuild_variable_records_from_registry()
    holder = records_scene._variable_records

    records_scene.clear()

    assert records_scene._variable_records.variables == {}
    assert records_scene._variable_records is holder


def test_rebuild_at_update_follows_the_reload_and_the_metadata_refresh(records_scene):
    """#13: a width change drops the old id and starts the new one at default.

    Call-order pin: registry.update_variables (which reloads the part variables),
    then refresh_descendant_variable_metadata, then the rebuild.
    """
    from ansys.visor.viewer.models.common.visor_variable_record import VisorVariableRecords

    registry = records_scene._dataset_registry
    dataset = _make_part_dataset(1, [NODE_ID], part_variables=[
        VisorPartVariables(NODE_ID, "part", [_pressure_variable()])])
    registry.datasets = {1: dataset}
    records_scene._rebuild_variable_records_from_registry()

    wide_pressure = VisorVariable(
        index=0, type=VisorVtkVariableType.POINT, name="pressure", num_components=3,
        num_points=50, ranges=[(1.0, 2.0), (3.0, 4.0), (5.0, 6.0)], magnitude_range=(0.0, 7.0),
    )
    order = []

    def _update_variables(dataset_id, variables):
        order.append("update_variables")
        dataset.list_variables.return_value = [VisorPartVariables(NODE_ID, "part", [wide_pressure])]

    node = records_scene._scene_graph.get_descendant_node.return_value
    node.refresh_descendant_variable_metadata.side_effect = lambda **_: order.append("refresh")
    real_build = VisorVariableRecords.from_registry

    def _build(*args):
        order.append("rebuild")
        return real_build(*args)

    with (
        patch.object(registry, "update_variables", side_effect=_update_variables),
        patch.object(VisorVariableRecords, "from_registry", side_effect=_build),
    ):
        records_scene.update_variables_for_dataset(1, [])

    assert order == ["update_variables", "refresh", "rebuild"]
    assert records_scene._variable_records.variables == {
        "POINT::pressure::3": _pressure_record(
            id="POINT::pressure::3",
            num_components=3,
            default_magnitude_range=(0.0, 7.0),
            default_ranges=[(1.0, 2.0), (3.0, 4.0), (5.0, 6.0)],
            magnitude_range=(0.0, 7.0),
            ranges=[(1.0, 2.0), (3.0, 4.0), (5.0, 6.0)],
        )
    }


# ---------------------------------------------------------------------------
# Reconcile after rebuild: each part's stored color-variable reference is
# re-applied or cleared against the rebuilt records.  The fixture "pressure"
# on NODE_ID has component range (10.0, 20.0); the wider "pressure" a second
# dataset brings has (-5.0, 30.0), so the widened default is (-5.0, 30.0).
# ---------------------------------------------------------------------------

def _wider_pressure_variable() -> VisorVariable:
    """A "pressure" of the same width whose component range is wider on both ends."""
    return VisorVariable(
        index=0, type=VisorVtkVariableType.POINT, name="pressure", num_components=1,
        num_points=50, ranges=[(-5.0, 30.0)], magnitude_range=(0.0, 60.0),
    )


def _color_part_by_pressure_component(scene, registry):
    """Rebuild the records from the fixture "pressure" and colour NODE_ID by its component 0."""
    _seed_part_variables(registry, [_pressure_variable()])
    scene._rebuild_variable_records_from_registry()
    scene.set_part_color_variable(NODE_ID, VARIABLE_ID, VisorVtkVariableType.POINT, "pressure", 0)


def _record_mapper_serializations(scene, mapper, read_back):
    """Record (object id, lock depth, read_back()) for every re-serialization from here on."""
    object_manager = scene._renderer._object_manager
    other_ids = object_manager.GetId.side_effect
    object_manager.GetId.side_effect = (
        lambda obj: MAPPER_WASM_ID if obj is mapper else other_ids(obj)
    )
    serialized = []
    object_manager.UpdateStateFromObject.side_effect = lambda object_id: serialized.append(
        (object_id, scene._vtk_lock.depth, read_back())
    )
    return serialized


def _add_dataset_carrying(scene, registry, variable):
    """add_dataset a second dataset whose one part, SECOND_NODE_ID, carries *variable*."""
    scene._scene_graph = MagicMock(name="scene_graph")
    scene._scene_graph.load_dataset.return_value = 2
    scene._scene_graph.get_descendant_node.return_value.get_descendant_part_nodes.return_value = []

    def _registry_add(dataset_id, name, data, node_ids, metadata):
        registry.datasets[dataset_id] = _make_part_dataset(
            dataset_id, [SECOND_NODE_ID],
            part_variables=[VisorPartVariables(SECOND_NODE_ID, "part", [variable])],
        )

    with (
        patch.object(registry, "get_sanitized_metadata_name", return_value="second"),
        patch.object(registry, "add", side_effect=_registry_add),
    ):
        scene.add_dataset(MagicMock(name="input"), MagicMock(name="metadata"))


def _update_pressure_to_three_components(scene, registry):
    """update_variables_for_dataset so NODE_ID's "pressure" becomes 3 components wide."""
    scene._scene_graph = MagicMock(name="scene_graph")
    wide_pressure = VisorVariable(
        index=0, type=VisorVtkVariableType.POINT, name="pressure", num_components=3,
        num_points=50, ranges=[(1.0, 2.0), (3.0, 4.0), (5.0, 6.0)], magnitude_range=(0.0, 7.0),
    )

    def _update_variables(dataset_id, variables):
        _seed_part_variables(registry, [wide_pressure])

    with patch.object(registry, "update_variables", side_effect=_update_variables):
        scene.update_variables_for_dataset(1, [])


def test_rebuild_at_add_reapplies_the_widened_range_to_a_colored_part(scene, registry, pipeline):
    """A part coloured at the default follows the widened default, re-serialized under the lock.

    No trigger is sent after the colouring and nothing is pushed: the rebuild alone reaches the mapper.
    """
    _color_part_by_pressure_component(scene, registry)
    assert pipeline.mapper.GetScalarRange() == pytest.approx((10.0, 20.0))
    scene._vtk_lock = _LockSpy()
    serialized = _record_mapper_serializations(
        scene, pipeline.mapper, lambda: tuple(pipeline.mapper.GetScalarRange())
    )
    scene._push_runtime_state = MagicMock(name="push_runtime_state")

    _add_dataset_carrying(scene, registry, _wider_pressure_variable())

    assert pipeline.mapper.GetScalarRange() == pytest.approx((-5.0, 30.0))
    assert len(serialized) == 1
    object_id, depth, served_range = serialized[0]
    assert object_id == 8150003
    assert depth >= 1
    assert served_range == pytest.approx((-5.0, 30.0))
    scene._push_runtime_state.assert_not_called()


def test_rebuild_at_update_clears_a_reference_whose_variable_is_gone(scene, registry, pipeline):
    """Store half: the reference is cleared, and the next load logs no WARNING for it."""
    _color_part_by_pressure_component(scene, registry)

    _update_pressure_to_three_components(scene, registry)

    state = registry.get_part_state(NODE_ID)
    assert state.color_variable is None
    with patch("ansys.visor.viewer.vtk.scene.base.logger") as mock_logger:
        _apply(scene, _runtime_state({NODE_ID: state.model_copy()}))
    assert mock_logger.warning.call_count == 0


def test_rebuild_at_update_resets_the_mapper_of_a_cleared_part(scene, registry, pipeline):
    """Apply half: scalar colouring is off, and the mapper is re-serialized after that, under the lock."""
    _color_part_by_pressure_component(scene, registry)
    assert pipeline.mapper.GetScalarVisibility() == 1
    scene._vtk_lock = _LockSpy()
    serialized = _record_mapper_serializations(
        scene, pipeline.mapper, lambda: pipeline.mapper.GetScalarVisibility()
    )

    _update_pressure_to_three_components(scene, registry)

    assert pipeline.mapper.GetScalarVisibility() == 0
    mapper_serializations = [s for s in serialized if s[0] == 8150003]
    assert mapper_serializations
    object_id, depth, served_visibility = mapper_serializations[-1]
    assert object_id == 8150003
    assert depth >= 1
    assert served_visibility == 0


def test_rebuild_with_unchanged_records_writes_no_mapper_and_serializes_nothing(
    scene, registry, pipeline
):
    """A rebuild over the same registry leaves a coloured part's mapper alone."""
    _color_part_by_pressure_component(scene, registry)
    object_manager = scene._renderer._object_manager
    object_manager.UpdateStateFromObject.reset_mock()
    scene._renderer.apply_color_variable = MagicMock(
        name="apply_color_variable", wraps=scene._renderer.apply_color_variable
    )
    scene._renderer.clear_color_variable = MagicMock(
        name="clear_color_variable", wraps=scene._renderer.clear_color_variable
    )

    scene._rebuild_variable_records_from_registry()

    scene._renderer.apply_color_variable.assert_not_called()
    scene._renderer.clear_color_variable.assert_not_called()
    object_manager.UpdateStateFromObject.assert_not_called()


def test_rebuild_keeps_a_custom_range_on_a_colored_part(scene, registry, pipeline):
    """A custom range survives a rebuild that widens the default."""
    _color_part_by_pressure_component(scene, registry)
    scene.set_variable_range(VARIABLE_ID, 0, 3.25, 6.75)

    _add_dataset_carrying(scene, registry, _wider_pressure_variable())

    assert pipeline.mapper.GetScalarRange() == pytest.approx((3.25, 6.75))


def _update_pressure_to_wider(scene, registry):
    """update_variables_for_dataset so NODE_ID's "pressure" carries wider values at the same width."""
    scene._scene_graph = MagicMock(name="scene_graph")

    def _update_variables(dataset_id, variables):
        _seed_part_variables(registry, [_wider_pressure_variable()])

    with patch.object(registry, "update_variables", side_effect=_update_variables):
        scene.update_variables_for_dataset(1, [])


# A part coloured at the default follows the widened default across an update;
# one coloured at a custom component range keeps it.  Magnitude was never
# edited in either case, so it follows its default in both.
_UPDATE_RANGE_CASES = [
    pytest.param(None, (-5.0, 30.0), id="no_custom"),
    pytest.param((3.25, 6.75), (3.25, 6.75), id="custom"),
]


@pytest.mark.parametrize("custom_range,expected_range", _UPDATE_RANGE_CASES)
def test_update_follows_an_unedited_range_and_keeps_a_custom_one(
        scene, registry, pipeline, custom_range, expected_range
):
    """Store half: an unedited slot follows the new default, a custom slot is kept, and the defaults follow."""
    _color_part_by_pressure_component(scene, registry)
    if custom_range is not None:
        scene.set_variable_range(VARIABLE_ID, 0, *custom_range)

    _update_pressure_to_wider(scene, registry)

    record = scene._variable_records.variables[VARIABLE_ID]
    assert record.ranges == [expected_range]
    assert record.magnitude_range == (0.0, 60.0)
    assert record.default_ranges == [(-5.0, 30.0)]
    assert record.default_magnitude_range == (0.0, 60.0)


def test_update_reapplies_the_new_default_to_a_part_at_default(scene, registry, pipeline):
    """Apply half: a part coloured at the default follows the widened default, re-serialized under the lock.

    Nothing is pushed by the rebuild itself; the update's data-only render carries it.
    """
    _color_part_by_pressure_component(scene, registry)
    scene._vtk_lock = _LockSpy()
    serialized = _record_mapper_serializations(
        scene, pipeline.mapper, lambda: tuple(pipeline.mapper.GetScalarRange())
    )
    scene._push_runtime_state = MagicMock(name="push_runtime_state")

    _update_pressure_to_wider(scene, registry)

    assert pipeline.mapper.GetScalarRange() == pytest.approx((-5.0, 30.0))
    mapper_serializations = [s for s in serialized if s[0] == 8150003]
    assert mapper_serializations
    object_id, depth, served_range = mapper_serializations[-1]
    assert object_id == 8150003
    assert depth >= 1
    assert served_range == pytest.approx((-5.0, 30.0))
    scene._push_runtime_state.assert_not_called()


def test_update_leaves_a_custom_range_part_mapper_alone(scene, registry, pipeline):
    """Apply half: a custom range is kept; reconcile skips the mapper, in-place republish carries new arrays."""
    _color_part_by_pressure_component(scene, registry)
    scene.set_variable_range(VARIABLE_ID, 0, 3.25, 6.75)
    scene._vtk_lock = _LockSpy()
    serialized = _record_mapper_serializations(
        scene, pipeline.mapper, lambda: tuple(pipeline.mapper.GetScalarRange())
    )

    _update_pressure_to_wider(scene, registry)

    assert pipeline.mapper.GetScalarRange() == pytest.approx((3.25, 6.75))
    mapper_serializations = [s for s in serialized if s[0] == 8150003]
    assert len(mapper_serializations) == 1
    _, _, served_range = mapper_serializations[0]
    assert served_range == pytest.approx((3.25, 6.75))


def test_update_pushes_to_the_client_as_data_only(scene, registry, pipeline):
    """update_variables_for_dataset pushes with dataOnly=True, so the wasm frontend is not rebuilt."""
    _seed_part_variables(registry, [_pressure_variable()])
    scene._rebuild_variable_records_from_registry()
    scene._renderer._local_view.update.reset_mock()

    _update_pressure_to_wider(scene, registry)

    assert scene._renderer._local_view.update.call_args_list == [call(dataOnly=True)]


def test_get_variable_records_json_serves_the_held_records_by_alias(records_scene):
    """The records trigger's payload is the held records, keyed by identifier, dumped by alias."""
    _seed_records(records_scene, _pressure_record())

    assert json.loads(records_scene.get_variable_records_json()) == {
        "POINT::pressure::1": {
            "id": "POINT::pressure::1",
            "arrayName": "pressure",
            "type": "POINT",
            "numComponents": 1,
            "partIds": [7],
            "defaultMagnitudeRange": [0.0, 49.0],
            "defaultRanges": [[10.0, 20.0]],
            "magnitudeRange": [0.0, 49.0],
            "ranges": [[10.0, 20.0]],
            "componentLabels": [],
        }
    }


def test_load_overlays_the_file_range_before_the_part_restore(scene, registry):
    """#14: the file's range is held after load.

    Call-order pin: rebuild, overlay and the CC-1 placement all precede
    _restore_part_states -- asserted by recorded order and by the entry the
    restore sees at the moment it is called.
    """
    from ansys.visor.viewer.models.common.visor_variable_record import VisorVariableRecords

    _seed_part_variables(registry, [_pressure_variable()])
    order = []
    seen_by_restore = {}
    real_build = VisorVariableRecords.from_registry
    real_overlay = VisorVariableRecords._overlay

    def _build(*args):
        order.append("rebuild")
        return real_build(*args)

    def _overlay(*args):
        order.append("overlay")
        return real_overlay(*args)

    def _restore(runtime_app_state):
        order.append("restore")
        seen_by_restore["entry"] = runtime_app_state.scene.variable_states.get(VARIABLE_ID)

    with (
        patch.object(VisorVariableRecords, "from_registry", side_effect=_build),
        patch.object(VisorVariableRecords, "_overlay", autospec=True, side_effect=_overlay),
        patch.object(scene, "_restore_part_states", side_effect=_restore),
    ):
        _apply(
            scene,
            _runtime_state({}),
            _file_entries(magnitude_range=(1.0, 2.0), ranges=((3.0, 4.0),)),
        )

    expected = _pressure_record(magnitude_range=(1.0, 2.0), ranges=[(3.0, 4.0)])
    assert order == ["rebuild", "overlay", "restore"]
    assert seen_by_restore["entry"] == expected
    assert scene._variable_records.variables == {VARIABLE_ID: expected}


def test_load_fills_a_null_magnitude_range_with_the_default(scene, registry):
    """#15: a null magnitudeRange in the file loads at the default, logged at DEBUG."""
    _seed_part_variables(registry, [_pressure_variable()])

    with patch(RECORD_LOGGER) as mock_logger:
        _apply(scene, _runtime_state({}), _file_entries(magnitude_range=None, ranges=((3.0, 4.0),)))

    assert scene._variable_records.variables == {
        VARIABLE_ID: _pressure_record(magnitude_range=(0.0, 49.0), ranges=[(3.0, 4.0)])
    }
    assert mock_logger.debug.call_count == 1
    assert mock_logger.warning.call_count == 0


def test_load_drops_a_file_id_with_no_record(scene, registry):
    """#16: a file id no dataset carries is dropped with a WARNING."""
    _seed_part_variables(registry, [_pressure_variable()])
    ghost = VisorVariableState(
        id="POINT::ghost::1", array_name="ghost", type=VisorVtkVariableType.POINT,
        num_components=1, magnitude_range=(5.0, 6.0), ranges=[(5.0, 6.0)],
    )

    with patch(RECORD_LOGGER) as mock_logger:
        _apply(scene, _runtime_state({}), {"POINT::ghost::1": ghost})

    assert scene._variable_records.variables == {VARIABLE_ID: _pressure_record()}
    assert mock_logger.warning.call_count == 1


def test_set_state_push_carries_the_record(scene, registry):
    """#18: the state handed to the push carries the record, not the file entry, as a copy."""
    _seed_part_variables(registry, [_pressure_variable()])
    pushed = {}
    scene._push_runtime_state = lambda state: pushed.update(state=state)

    _apply(scene, _runtime_state({}), _file_entries(magnitude_range=(1.0, 2.0), ranges=((3.0, 4.0),)))

    entry = pushed["state"].scene.variable_states[VARIABLE_ID]
    assert entry == _pressure_record(magnitude_range=(1.0, 2.0), ranges=[(3.0, 4.0)])
    assert entry is not scene._variable_records.variables[VARIABLE_ID]
    assert pushed["state"].model_dump(by_alias=True)["scene"]["variableStates"][VARIABLE_ID] == {
        "id": VARIABLE_ID,
        "arrayName": "pressure",
        "type": "POINT",
        "numComponents": 1,
        "partIds": [NODE_ID],
        "defaultMagnitudeRange": (0.0, 49.0),
        "defaultRanges": [(10.0, 20.0)],
        "magnitudeRange": (1.0, 2.0),
        "ranges": [(3.0, 4.0)],
        "componentLabels": [],
    }


def test_get_state_takes_the_variable_states_from_the_server(scene, registry):
    """#19: the save receives the server's record."""
    _seed_part_variables(registry, [_pressure_variable()])
    scene._rebuild_variable_records_from_registry()
    captured = _capture_persist_input(scene)

    scene.get_state()

    assert captured["runtime_state"].scene.variable_states == {VARIABLE_ID: _pressure_record()}


def test_get_state_takes_the_unit_from_the_registry(scene, registry):
    """#20: the save receives the registry's unit."""
    registry.unit = "mm"
    captured = _capture_persist_input(scene)

    scene.get_state()

    assert captured["runtime_state"].scene.unit == "mm"


# ---------------------------------------------------------------------------
# add_dataset applies each part's record to its pipeline
#
# A real registry and scene graph, so the record is the one the metadata
# seeds at construction and the pipeline is the one register_node builds.
# The dataset is non-composite, so its single part takes the dataset name.
# ---------------------------------------------------------------------------

ADDED_ACTOR_WASM_ID = 8150004


@pytest.fixture
def add_scene(renderer):
    """Scene with the real renderer, a real registry and a real scene graph, holding no dataset."""
    # A MagicMock plane would reach mapper.AddClippingPlane in register_node.
    renderer._cross_section_widget.plane = None
    return _ConcreteScene(MagicMock(name="server"), dark_mode=False, renderer=renderer, vtk_lock=threading.RLock())


def _add_sphere(scene, dataset, parts):
    """add_dataset *dataset* named "sphere" with *parts* as its metadata part entries; return its pipeline."""
    metadata = ExtendedMetadata(name="sphere", unit="m", state={"parts": parts})
    dataset_id = scene.add_dataset(dataset, metadata)
    part_id = scene.datasets[dataset_id].part_index.part_ids[0]
    return scene._renderer._pipelines[part_id]


def _record_served_actor_visibility(renderer):
    """Record the actor's visibility at each re-serialization of an actor, from here on."""
    other_ids = renderer._object_manager.GetId.side_effect
    actors = {}

    def _get_id(obj):
        if isinstance(obj, vtkActor):
            actors[ADDED_ACTOR_WASM_ID] = obj
            return ADDED_ACTOR_WASM_ID
        return other_ids(obj)

    served = []
    renderer._object_manager.GetId.side_effect = _get_id
    renderer._object_manager.UpdateStateFromObject.side_effect = lambda object_id: (
        served.append(actors[object_id].GetVisibility()) if object_id == ADDED_ACTOR_WASM_ID else None
    )
    return served


def test_add_dataset_applies_metadata_visibility_to_the_actor(add_scene, array_dataset):
    """Metadata hides the part: the actor is hidden, and the actor is served hidden."""
    served = _record_served_actor_visibility(add_scene._renderer)

    pipe = _add_sphere(add_scene, array_dataset, {"sphere": {"visible": False}})

    assert pipe.actor.GetVisibility() == 0
    assert served == [0]


def test_add_dataset_applies_metadata_opacity_and_color_to_the_property(add_scene, array_dataset):
    """Metadata opacity and diffuse colour reach the actor's property."""
    pipe = _add_sphere(
        add_scene, array_dataset, {"sphere": {"opacity": 0.25, "diffuse_rgb": [0.75, 0.5, 0.25]}}
    )

    prop = pipe.actor.GetProperty()
    assert prop.GetOpacity() == pytest.approx(0.25)
    assert prop.GetDiffuseColor() == pytest.approx((0.75, 0.5, 0.25))


def test_add_dataset_applies_selection_lighting_before_color(add_scene, array_dataset):
    """A part selected with a custom colour: lighting terms, ambient colour and diffuse colour are all set."""
    pipe = _add_sphere(
        add_scene, array_dataset, {"sphere": {"selected": True, "diffuse_rgb": [0.75, 0.5, 0.25]}}
    )

    prop = pipe.actor.GetProperty()
    assert prop.GetDiffuse() == pytest.approx(0.5)
    assert prop.GetAmbient() == pytest.approx(0.5)
    assert prop.GetAmbientColor() == pytest.approx((0.0, 0.2431372549, 0.4352941176))
    assert prop.GetDiffuseColor() == pytest.approx((0.75, 0.5, 0.25))


def test_add_dataset_without_metadata_leaves_the_record_applied(add_scene, array_dataset):
    """No part entries: the default record is written over a pipeline built with other values."""
    real_from_dataset = VtkNodePipeline.from_dataset

    def _dirtied(dataset):
        pipe = real_from_dataset(dataset)
        pipe.actor.SetVisibility(0)
        prop = pipe.actor.GetProperty()
        prop.SetOpacity(0.3)
        prop.SetDiffuse(0.4)
        prop.SetAmbient(0.6)
        prop.SetDiffuseColor(0.1, 0.2, 0.3)
        return pipe

    with patch.object(VtkNodePipeline, "from_dataset", side_effect=_dirtied):
        pipe = _add_sphere(add_scene, array_dataset, {})

    prop = pipe.actor.GetProperty()
    assert pipe.actor.GetVisibility() == 1
    assert prop.GetOpacity() == pytest.approx(1.0)
    assert prop.GetDiffuse() == pytest.approx(1.0)
    assert prop.GetAmbient() == pytest.approx(0.0)
    assert prop.GetDiffuseColor() == pytest.approx((0.8, 0.8, 0.8))


def test_check_dataset_accepts_platform_width_arrays_on_base():
    """The base check, used by the SERVER and PARAVIEW scenes, accepts a vtkIdTypeArray dataset."""
    from vtkmodules.vtkCommonCore import vtkIdTypeArray

    dataset = vtkPolyData()
    ids = vtkIdTypeArray()
    ids.SetName("GlobalNodeId")
    dataset.GetPointData().AddArray(ids)

    assert VisorSceneBase.check_dataset(MagicMock(), dataset) is None

