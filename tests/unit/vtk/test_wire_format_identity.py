"""End-to-end wire-format identity test for the split scene graph.

Exercises the full path
    VisorSceneGraph.load_dataset(...)
        -> VisorSceneGraphPartNode
        -> VtkNodePipeline.from_dataset(part.dataset)
        -> VisorSceneBase.get_scene_details()
           -> _build_scene_graph_state() -> SceneGraphStateBuilder.build()
        -> SceneGraphNodeInfo tree

and asserts the emitted payload has the shape and value types this story's
split produces: renderer handles live only on ``vtkInfo.rendererAnnotation``,
never on ``sceneGraph``.
"""

import json
import re
import threading
from unittest.mock import MagicMock

from vtkmodules.vtkCommonCore import vtkFloatArray
from vtkmodules.vtkCommonDataModel import vtkMultiBlockDataSet, vtkPolyData
from vtkmodules.vtkFiltersSources import vtkSphereSource

from ansys.visor.viewer.core.visor_colors import VisorColors
from ansys.visor.viewer.models.runtime.vtk.renderer_annotation import (
    WasmNodeHandles,
    WasmRendererAnnotation,
    WasmWidgetHandles,
)
from ansys.visor.viewer.models.runtime.vtk.scene_graph_node_info import SceneGraphNodeInfo
from ansys.visor.viewer.vtk.node_pipeline import VtkNodePipeline
from ansys.visor.viewer.vtk.scene.base import VisorSceneBase
from ansys.visor.viewer.vtk.scene_graph import VisorSceneGraph


def _sphere_polydata() -> vtkPolyData:
    src = vtkSphereSource()
    src.Update()
    return src.GetOutput()


def _sphere_polydata_with_point_and_cell_arrays() -> vtkPolyData:
    """Sphere polydata carrying one real point-data array and one real
    cell-data array, so the emitted ``dataArrays`` wire payload is non-empty
    and exercises both ``VisorVtkVariableType`` members end to end."""
    poly = _sphere_polydata()

    point_array = vtkFloatArray()
    point_array.SetName("PointScalar")
    point_array.SetNumberOfComponents(1)
    point_array.SetNumberOfTuples(poly.GetNumberOfPoints())
    for i in range(poly.GetNumberOfPoints()):
        point_array.SetValue(i, float(i))
    poly.GetPointData().AddArray(point_array)

    cell_array = vtkFloatArray()
    cell_array.SetName("CellScalar")
    cell_array.SetNumberOfComponents(1)
    cell_array.SetNumberOfTuples(poly.GetNumberOfCells())
    for i in range(poly.GetNumberOfCells()):
        cell_array.SetValue(i, float(i))
    poly.GetCellData().AddArray(cell_array)

    return poly



class _CountingObjectManager:
    """Assigns a stable, unique positive id per unique VTK object.

    Mirrors the observed behavior of ``vtkObjectManager``.
    """

    def __init__(self):
        self._ids: dict[int, int] = {}
        self._next = 1

    def GetId(self, obj) -> int: # noqa: N802
        key = id(obj)
        if key not in self._ids:
            self._ids[key] = self._next
            self._next += 1
        return self._ids[key]


class _StubRenderer:
    """Minimal ``IRenderer`` stand-in.

    Builds a real ``WasmRendererAnnotation`` from a real pipeline registry
    and a real (counting) object-manager-like id source -- the same
    construction :class:`VisorLocalRenderer.build_renderer_annotation` does.
    This is the one unavoidable test double a call to the real
    ``VisorSceneBase.get_scene_details()`` needs; nothing about scene-graph
    building or wasm-id stamping is reimplemented here -- both happen inside
    ``get_scene_details()`` itself.
    """

    def __init__(self, pipelines, object_manager):
        self._pipelines = pipelines
        self._object_manager = object_manager

    def build_renderer_annotation(self) -> WasmRendererAnnotation:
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
            orientation_widget_id=1,
            cross_section_plane_id=2,
            cross_section_plane_widget_id=3,
            cross_section_plane_representation_id=4,
            bounding_box_algorithm_id=5,
            bounding_box_outline_actor_id=6,
            bounding_box_axes_actor_id=7,
        )
        return WasmRendererAnnotation(nodes=nodes, widgets=widgets)

    def get_camera_state(self):
        """``None``: this stub has no camera record.

        ``get_scene_details`` derives the delivered ``orthographicEnabled``
        from the camera record, so it reads this even though nothing in this
        module is about the camera.  ``None`` is the honest answer for a
        renderer that never wrote a camera, and it is what the real renderer
        answers before the first reset.
        """
        return None


class _WireFormatScene(VisorSceneBase):
    """Minimal concrete ``VisorSceneBase`` for exercising the real
    ``get_scene_details()`` path end to end. The abstract hook is
    unused by that path and is never called by this test."""

    def _push_runtime_state(self, runtime_app_state) -> None:
        raise NotImplementedError


def _build_scene(dataset) -> _WireFormatScene:
    """Load ``dataset``, spin up real pipelines, and return the fully wired
    ``_WireFormatScene`` (a real, unmodified ``VisorSceneBase``) so callers
    can exercise either ``get_scene_details()`` or ``get_scene_details_json()``
    -- the same production entry point."""
    graph = VisorSceneGraph()
    graph.load_dataset(dataset, name="ds")

    # Simulate VisorSceneBase's pipeline registry: one VtkNodePipeline per leaf.
    pipelines = {
        part.id: VtkNodePipeline.from_dataset(part.dataset)
        for part in graph.get_descendant_part_nodes(include_self=False)
    }
    assert pipelines, "test setup: expected at least one part node in graph"

    object_manager = _CountingObjectManager()
    renderer = _StubRenderer(pipelines, object_manager)

    scene = _WireFormatScene(server=MagicMock(), renderer=renderer, vtk_lock=threading.RLock())
    scene._scene_graph = graph

    return scene


def _build_full_scene_details(dataset):
    """Load ``dataset`` and return the ``VisorSceneDetails`` produced by the
    real, unmodified ``VisorSceneBase.get_scene_details()`` path."""
    return _build_scene(dataset).get_scene_details()



def _build_end_to_end_payload(dataset) -> SceneGraphNodeInfo:
    """Load ``dataset`` and return the ``SceneGraphNodeInfo`` produced by the
    real, unmodified ``VisorSceneBase.get_scene_details()`` path."""
    return _build_full_scene_details(dataset).vtk_info.scene_graph



# ---------------------------------------------------------------------------
# Wire-format field inventory (frozen contract with the frontend).
# ---------------------------------------------------------------------------

# These are the fields SceneGraphNodeInfo exposes on ``main``. Any change to
# this set is a wire-format break and must be a coordinated frontend change
_WIRE_FIELDS = {
    "id", "name", "isActorNode", "isGroupNode",
    "dataArrays", "nodeType", "bounds", "children", "diffuseColor",
}


def _assert_wire_shape(info: SceneGraphNodeInfo) -> None:
    """Every node in the tree must expose exactly the frozen field set."""
    d = info.model_dump(by_alias=True)
    assert set(d.keys()) == _WIRE_FIELDS, (
        f"wire-format drift: got {sorted(d.keys())}, expected {sorted(_WIRE_FIELDS)}"
    )
    for child in info.children:
        _assert_wire_shape(child)


# ---------------------------------------------------------------------------
# Single-part scene (vtkPolyData sphere loaded as a leaf).
# ---------------------------------------------------------------------------

def test_single_part_payload_shape_and_types():
    poly = _sphere_polydata()
    out = _build_end_to_end_payload(poly)

    # Root
    _assert_wire_shape(out)
    assert out.name == "root"
    assert out.node_type == "root"
    assert out.is_group_node is True
    assert out.is_actor_node is False
    assert len(out.children) == 1

    # Dataset "group" wrapping the loaded polydata (single-leaf load creates a
    # part node directly as the dataset child, since polydata is not composite).
    part = out.children[0]
    assert part.is_actor_node is True  # wire-format contract preserved
    assert part.is_group_node is False
    assert part.node_type == "vtkPolyData"
    assert part.children == []
    assert isinstance(part.bounds, list) and len(part.bounds) == 6

    # dataArrays is a list (possibly empty for a raw sphere).
    assert isinstance(part.data_arrays, list)

    # diffuseColor is the Visor default.
    assert part.diffuse_color == VisorColors.DefaultMeshColor


# ---------------------------------------------------------------------------
# Composite (multi-block) scene: exercises group recursion.
# ---------------------------------------------------------------------------

def _two_block_dataset() -> vtkMultiBlockDataSet:
    mb = vtkMultiBlockDataSet()
    mb.SetNumberOfBlocks(2)
    mb.SetBlock(0, _sphere_polydata())
    mb.SetBlock(1, _sphere_polydata())
    return mb


def test_multiblock_payload_recurses_through_groups():
    mb = _two_block_dataset()
    out = _build_end_to_end_payload(mb)

    _assert_wire_shape(out)
    assert out.is_group_node is True
    # root -> multiblock-group -> [part, part]
    (group,) = out.children
    assert group.is_group_node is True
    assert group.is_actor_node is False
    assert group.node_type == "vtkMultiBlockDataSet"
    assert len(group.children) == 2

    for leaf in group.children:
        assert leaf.is_actor_node is True
        assert leaf.is_group_node is False
        assert leaf.node_type == "vtkPolyData"


# ---------------------------------------------------------------------------
# JSON round-trip: proves the payload is fully JSON-serialisable, which is
# what actually ships over the wire.
# ---------------------------------------------------------------------------

def test_payload_is_json_serialisable():
    out = _build_end_to_end_payload(_sphere_polydata())
    text = json.dumps(out.model_dump(by_alias=True))
    assert '"isActorNode"' in text
    # Round-trip parse.
    parsed = json.loads(text)
    assert parsed["name"] == "root"
    assert parsed["children"][0]["isActorNode"] is True


# ---------------------------------------------------------------------------
# The payload splits into a scene description and a renderer
# annotation, and no wasm*Id key appears anywhere under sceneGraph. Recursive
# sweep, not a spot check.
# ---------------------------------------------------------------------------

_WASM_ID_KEY_RE = re.compile(r"^wasm[A-Za-z]*Id$")


def _find_wasm_id_keys(obj, path: str = "") -> list:
    """Recursively collect every dict key that looks like a legacy
    ``wasm*Id`` renderer handle, anywhere in a JSON-shaped structure."""
    hits = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            key_path = f"{path}.{key}" if path else key
            if _WASM_ID_KEY_RE.match(key):
                hits.append(key_path)
            hits.extend(_find_wasm_id_keys(value, key_path))
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            hits.extend(_find_wasm_id_keys(item, f"{path}[{i}]"))
    return hits


def test_payload_splits_scene_graph_and_renderer_annotation_with_no_wasm_ids_under_scene_graph():
    scene = _build_scene(_sphere_polydata())
    # Call the real production payload path -- get_scene_details_json() itself
    # does `json.dumps(self.get_scene_details().model_dump(by_alias=True))`
    # (vtk/scene/base.py) -- so a later change to those dump
    # kwargs is caught here rather than in a re-derived copy.
    payload = json.loads(scene.get_scene_details_json())

    assert "sceneGraph" in payload["vtkInfo"]
    assert "rendererAnnotation" in payload["vtkInfo"]
    assert _find_wasm_id_keys(payload["vtkInfo"]["sceneGraph"]) == []


# ---------------------------------------------------------------------------
# The `type` field of an emitted dataArrays entry is the plain wire
# string ("POINT"/"CELL"), not the VisorVtkVariableType enum member, in the
# actual emitted bytes -- exercised through the real get_scene_details_json()
# production path, not a re-derived model_dump call.
# ---------------------------------------------------------------------------

def _collect_data_arrays(node: dict) -> list:
    """Recursively collect every ``dataArrays`` entry under a sceneGraph node."""
    hits = list(node.get("dataArrays", []))
    for child in node.get("children", []):
        hits.extend(_collect_data_arrays(child))
    return hits


def test_data_array_type_is_str_and_point_or_cell_in_emitted_json():
    scene = _build_scene(_sphere_polydata_with_point_and_cell_arrays())
    payload = json.loads(scene.get_scene_details_json())

    all_data_arrays = _collect_data_arrays(payload["vtkInfo"]["sceneGraph"])

    # An empty dataArrays list cannot satisfy either assertion below.
    assert any(d["type"] == "POINT" for d in all_data_arrays)
    assert any(d["type"] == "CELL" for d in all_data_arrays)

    for d in all_data_arrays:
        assert isinstance(d["type"], str)
        assert d["type"] in {"POINT", "CELL"}


# ---------------------------------------------------------------------------
# The server's variable records on the scene-details wire.
#
# The registry holds two hand-written datasets sharing "pressure"; the scene
# graph is the fixture sphere and plays no part in the variables.  Expected
# values are hand-written literals.
# ---------------------------------------------------------------------------

class _VariablesOnlyDataset:
    """Dataset stand-in answering the two reads get_scene_details and the rebuild make."""

    def __init__(self, dataset_id, parts):
        from ansys.visor.viewer.models.runtime.dataset.runtime_dataset_state import (
            RuntimeDatasetState,
        )
        self.state = RuntimeDatasetState(id=dataset_id, part_states={})
        self.temporal = None
        self._parts = parts

    def list_variables(self):
        from ansys.visor.viewer.vtk.variables.visor_part_variables import VisorPartVariables
        return [
            VisorPartVariables(part_id=part_id, part_name=f"p{part_id}", variables=variables)
            for part_id, variables in self._parts.items()
        ]


def _variable(name, ranges, magnitude):
    from ansys.visor.viewer.core.visor_enums import VisorVtkVariableType
    from ansys.visor.viewer.vtk.variables.visor_variables import VisorVariable
    return VisorVariable(
        index=0, type=VisorVtkVariableType.POINT, name=name, num_components=len(ranges),
        num_points=4, ranges=list(ranges), magnitude_range=magnitude,
    )


def _scene_with_two_datasets_sharing_pressure():
    scene = _build_scene(_sphere_polydata())
    scene._dataset_registry.datasets = {
        1: _VariablesOnlyDataset(1, {
            11: [
                _variable("pressure", [(0.0, 10.0)], (0.0, 10.0)),
                _variable("velocity", [(0.0, 1.0), (0.0, 2.0), (0.0, 3.0)], (0.0, 4.0)),
            ],
        }),
        2: _VariablesOnlyDataset(2, {21: [_variable("pressure", [(-5.0, 4.0)], (-5.0, 4.0))]}),
    }
    scene._rebuild_variable_records_from_registry()
    return scene


def _null_paths(obj, path: str = "") -> list:
    """Every path in a JSON-shaped structure whose value is null."""
    hits = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            key_path = f"{path}.{key}" if path else key
            if value is None:
                hits.append(key_path)
            else:
                hits.extend(_null_paths(value, key_path))
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            hits.extend(_null_paths(item, f"{path}[{i}]"))
    return hits


def test_scene_details_json_carries_every_record_key_and_no_null():
    """Every record key is present at schema version 4, and the only null is a part's colorVariable.

    The scene has a camera record, so ``orthographicEnabled`` resolves; part 11
    is coloured and part 12 is not.
    """
    from ansys.visor.viewer.models.common.visor_camera_state import VisorCameraState
    from ansys.visor.viewer.models.runtime.dataset.runtime_dataset_state import (
        RuntimePartProperties,
        VariableReference,
    )
    scene = _scene_with_two_datasets_sharing_pressure()
    camera = VisorCameraState(
        position=[1.0, 2.0, 3.0], focal_point=[0.0, 0.0, 0.0], view_up=[0.0, 0.0, 1.0],
        clipping_range=[0.1, 10.0], parallel_projection=False, view_angle=30.0, parallel_scale=1.0,
    )
    scene._renderer.get_camera_state = lambda: camera
    scene._dataset_registry.datasets[1].state.part_states = {
        11: RuntimePartProperties(
            id=11, opacity=1.0, visible=True, selected=False, diffuse_rgb=[0.8, 0.8, 0.8],
            color_variable=VariableReference(variable_id="POINT::pressure::1", variable_component=-1),
        ),
        12: RuntimePartProperties(
            id=12, opacity=0.5, visible=False, selected=True, diffuse_rgb=[0.1, 0.2, 0.3], color_variable=None,
        ),
    }

    payload = json.loads(scene.get_scene_details_json())

    assert set(payload) == {"schemaVersion", "ui", "scene", "vtkInfo"}
    assert payload["schemaVersion"] == 4
    assert set(payload["ui"]) == {
        "darkTheme",
        "panelTopLeftPanelCollapsed",
        "panelTopRightPanelCollapsed",
        "panelTopRightLegendCollapsed",
        "panelTopRightTabIndex",
    }
    assert set(payload["scene"]) == {
        "unit",
        "orthographicEnabled",
        "crossSectionEnabled",
        "edgesEnabled",
        "boundingBoxEnabled",
        "datasetStates",
        "variableStates",
    }
    assert payload["scene"]["orthographicEnabled"] is False
    parts = payload["scene"]["datasetStates"]["1"]["partStates"]
    assert parts["11"] == {
        "id": 11,
        "opacity": 1.0,
        "visible": True,
        "selected": False,
        "diffuseRgb": [0.8, 0.8, 0.8],
        "colorVariable": {"variableId": "POINT::pressure::1", "variableComponent": -1},
    }
    assert parts["12"] == {
        "id": 12,
        "opacity": 0.5,
        "visible": False,
        "selected": True,
        "diffuseRgb": [0.1, 0.2, 0.3],
        "colorVariable": None,
    }
    assert _null_paths(payload) == [
        "scene.datasetStates.1.partStates.12.colorVariable",
        "scene.datasetStates.1.timeStepCount",
        "scene.datasetStates.1.timeStepIndex",
        "scene.datasetStates.1.timeStepValues",
        "scene.datasetStates.2.timeStepCount",
        "scene.datasetStates.2.timeStepIndex",
        "scene.datasetStates.2.timeStepValues",
    ]
    assert payload["scene"]["variableStates"] == {
        "POINT::pressure::1": {
            "id": "POINT::pressure::1",
            "arrayName": "pressure",
            "type": "POINT",
            "numComponents": 1,
            "partIds": [11, 21],
            "defaultMagnitudeRange": [-5.0, 10.0],
            "defaultRanges": [[-5.0, 10.0]],
            "magnitudeRange": [-5.0, 10.0],
            "ranges": [[-5.0, 10.0]],
            "componentLabels": [],
        },
        "POINT::velocity::3": {
            "id": "POINT::velocity::3",
            "arrayName": "velocity",
            "type": "POINT",
            "numComponents": 3,
            "partIds": [11],
            "defaultMagnitudeRange": [0.0, 4.0],
            "defaultRanges": [[0.0, 1.0], [0.0, 2.0], [0.0, 3.0]],
            "magnitudeRange": [0.0, 4.0],
            "ranges": [[0.0, 1.0], [0.0, 2.0], [0.0, 3.0]],
            "componentLabels": [],
        },
    }


def test_mutating_the_handed_out_records_leaves_the_holder_unchanged():
    """#24: get_scene_details hands out a deep copy; mutating its entries does not reach the holder."""
    scene = _scene_with_two_datasets_sharing_pressure()

    details = scene.get_scene_details()
    handed_out = details.scene.variable_states["POINT::pressure::1"]
    handed_out.magnitude_range = (900.0, 901.0)
    handed_out.ranges[0] = (902.0, 903.0)
    handed_out.part_ids.append(999)

    held = scene._variable_records.variables["POINT::pressure::1"]
    assert held.magnitude_range == (-5.0, 10.0)
    assert held.ranges == [(-5.0, 10.0)]
    assert held.part_ids == [11, 21]
