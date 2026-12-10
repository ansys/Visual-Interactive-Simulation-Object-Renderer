# ©2026, ANSYS Inc part of Synopsys. Unauthorized use, distribution or duplication is prohibited.
"""End-to-end regression tests for remote rendering (SERVER rendering mode).

In SERVER mode the Visor server renders the scene and streams JPEG frames to the
browser, so the browser must never download the VTK wasm bundle. CLIENT mode is
used as a control: it must download the wasm bundle and render into WebGL.

Every test starts its own Visor instance (function scope) through visor_factory,
so only one instance is alive at a time and no state leaks between tests.

Test cases (story #240):
  - TC-1 (#241) TestServerStartup: SERVER startup without wasm, first frame,
    triggered frame after a resize, and first frame after a reload.
  - TC-2 (#242) TestPerPartStateRefresh: visibility, opacity and color survive reload.
  - TC-3 (#243) TestCameraInteraction: SERVER gestures persist and CLIENT property edits preserve camera.
  - TC-4 (#244) TestLiveApiChanges: live API updates and the #238 empty-scene rendering regression.
"""

import json
import math
import re
import time
import uuid
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import Iterator

import numpy as np
import pytest
from PIL import Image, ImageDraw
from playwright.sync_api import Page, expect
from vtkmodules.util.numpy_support import vtk_to_numpy
from vtkmodules.vtkCommonDataModel import vtkCompositeDataSet
from vtkmodules.vtkIOXML import vtkXMLMultiBlockDataReader

from ansys.visor.viewer import Visor
from tests.helpers.comparison.image_diff import ensure_same_size_and_mode, rms_diff
from tests.helpers.utils.canvas import DEFAULT_CANVAS_SELECTOR
from tests.helpers.utils.remote import (
    FRAME_AFTER_ACTION_MS,
    camera_from_state,
    cameras_close,
    drag_in_viewer,
    frame_count,
    open_viewer,
    reload_and_wait_for_frame,
    saved_state,
    stream_img,
    wait_for_new_frames,
    wait_for_state,
)
from tests.helpers.utils.ui_selectors import (
    UI_TIMEOUT_MS,
    bottom_panel,
    canvas_container,
    color_picker,
    get_color_value,
    get_opacity_value,
    legend_range,
    legend_range_input,
    opacity_slider,
    properties_panel,
    select_color_by,
    select_tree_node,
    tree_node_by_name,
    tree_panel,
)
from tests.helpers.utils.visor_instance import start_visor_instance

pytestmark = [pytest.mark.regression, pytest.mark.remote]

# ===========================================================================
# Test data and constants
# ===========================================================================

# Sphere scene: one dataset with 3 blocks of 3 leaf parts
SPHERE = Path("examples/assets/vtk_scene_sphere_l2_b3_r32_v3_c1_z3.vtm")
SPHERE_META = Path("examples/assets/vtk_scene_sphere_l2_b3_r32_v3_c1_z3.json")
SPHERE_NAME = "vtk_scene_sphere_l2_b3_r32_v3_c1_z3"
SPHERE_PARTS = [
    f"level_1_block_{block}_part_{part}"
    for block in range(3)
    for part in range(3)
]

# Indirect parameters for the remote_visor fixture
SERVER_SPHERE = {"mode": "server", "asset_path": str(SPHERE), "metadata_path": str(SPHERE_META)}
CLIENT_SPHERE = {**SERVER_SPHERE, "mode": "client"}

# Viewport after the deliberate resize; differs from remote.VIEWPORT so the
# viewer reports a new size and the server renders a new frame
RESIZED_VIEWPORT = {"width": 1200, "height": 800}

# Per-part state refresh tolerances
PART_A = "level_1_block_0_part_0"
PART_B = "level_1_block_1_part_0"
PART_C = "level_1_block_2_part_0"
UNTOUCHED_PARTS = [part for part in SPHERE_PARTS if part not in (PART_A, PART_B, PART_C)]
META_OPACITY = {
    name: values["opacity"] for name, values in json.loads(SPHERE_META.read_text("utf-8"))["state"]["parts"].items()
}
STATE_ABS_TOL = 1e-6
COLOR_ABS_TOL = 1e-3
UI_OPACITY_ABS_TOL = 0.01

# Camera interaction tolerances and probe settings
CAMERA_FIELDS = (
    "position",
    "focalPoint",
    "viewUp",
    "clippingRange",
    "parallelProjection",
    "viewAngle",
    "parallelScale",
)
CAMERA_REL_TOL = 1e-3
ZOOM_REL_TOL = 1e-3
WHEEL_DELTA_Y = -120
PROBE_PART = "level_1_block_1_part_1"
PROBE_OPACITY = 0.5

# Live API test data and tolerances
MANY_BLOCKS = Path("tests/files/many_blocks/many_blocks.vtm")
API_PART = "level_1_block_0_part_0"
VAR = "gradient_variable_0"
VAR_ID = "POINT::gradient_variable_0::1"
SCALE = 10
STATE_REL_TOL = 1e-3
UI_REL_TOL = 1e-2
RULER_BAND_PX = 150
ORIENTATION_PAD_PX = 8
CAPTURE_SETTLE_RMS = {"server": 0.1, "client": 0.1}
# Local Python 3.13 calibration: zero independent-start noise and 1.231/1.224 sphere-empty RMS.
SCENE_MARGIN_RMS = {"server": 0.1, "client": 0.1}
MIN_REFERENCE_SEPARATION_RMS = {"server": 0.62, "client": 0.61}


# ===========================================================================
# Private helpers
# ===========================================================================

def _collect_page_errors(page: Page) -> list[str]:
    """Record console errors and uncaught page errors; return the live list."""
    errors: list[str] = []

    def _on_console(msg) -> None:
        if msg.type == "error":
            errors.append(f"console: {msg.text}")

    def _on_page_error(err) -> None:
        errors.append(f"pageerror: {err}")

    page.on("console", _on_console)
    page.on("pageerror", _on_page_error)
    return errors


def _assert_no_page_errors(errors: list[str], allow: tuple[str, ...] = ()) -> None:
    """Fail listing every recorded error that no *allow* regex matches."""
    unexpected = []
    for error in errors:
        is_allowed = any(re.search(pattern, error) for pattern in allow)
        if not is_allowed:
            unexpected.append(error)
    assert unexpected == [], "Unexpected console or page errors:\n" + "\n".join(unexpected)


def _assert_sphere_tree(page: Page) -> None:
    """The tree shows the sphere dataset and its 9 leaf parts (exact names)."""
    expect(tree_node_by_name(page, SPHERE_NAME, exact=True)).to_be_visible(timeout=UI_TIMEOUT_MS)
    for part_name in SPHERE_PARTS:
        expect(tree_node_by_name(page, part_name, exact=True)).to_be_visible(timeout=UI_TIMEOUT_MS)


# ===========================================================================
# TC-2: per-part state refresh
# ===========================================================================

SHOW_ICON_D = "M12 9C"
HIDE_ICON_D = "M2 5.27"


def _part_state(state: dict, dataset: str, part: str) -> dict:
    """Return one part's persisted state, reporting available names on lookup failure."""
    datasets = state.get("scene", {}).get("dataset_states", {})
    if dataset not in datasets:
        raise KeyError(f"Dataset {dataset!r} not found; available datasets: {list(datasets)}")
    parts = datasets[dataset].get("parts", {})
    if part not in parts:
        raise KeyError(f"Part {part!r} not found in {dataset!r}; available parts: {list(parts)}")
    return parts[part]


def _tree_node_visible(page: Page, name: str) -> bool:
    """Read the exact tree row's eye icon and return its visibility state."""
    path = tree_node_by_name(page, name, exact=True).locator("td:nth-child(3) svg path").first
    icon_d = path.get_attribute("d")
    if icon_d and icon_d.startswith(SHOW_ICON_D):
        return True
    if icon_d and icon_d.startswith(HIDE_ICON_D):
        return False
    raise AssertionError(f"{name}: unknown visibility icon d={icon_d!r}")


def _toggle_tree_node_visibility(page: Page, name: str, expected: bool) -> None:
    """Click a tree row's eye button and poll until its icon reflects *expected*."""
    row = tree_node_by_name(page, name, exact=True)
    row.locator("td:nth-child(3) button").click(timeout=UI_TIMEOUT_MS)
    deadline = time.monotonic() + UI_TIMEOUT_MS / 1000
    last_icon = None
    while time.monotonic() < deadline:
        try:
            if _tree_node_visible(page, name) is expected:
                return
        except AssertionError as exc:
            last_icon = str(exc)
            if "unknown visibility icon" not in last_icon:
                raise
        time.sleep(0.1)
    raise AssertionError(f"{name}: visibility did not become {expected}; last icon={last_icon!r}")


def _assert_edited_parts(state: dict) -> None:
    """Check the persisted edits to the three TC-2 parts."""
    assert _part_state(state, SPHERE_NAME, PART_A)["visible"] is False
    assert _part_state(state, SPHERE_NAME, PART_B)["opacity"] == pytest.approx(0.3, abs=STATE_ABS_TOL)
    assert _part_state(state, SPHERE_NAME, PART_C)["diffuse_rgb"] == pytest.approx([1.0, 0.0, 0.0], abs=COLOR_ABS_TOL)


def _assert_untouched_parts(state: dict, baseline: dict) -> None:
    """Check untouched parts retain their metadata opacity and appearance."""
    for part in UNTOUCHED_PARTS:
        got = _part_state(state, SPHERE_NAME, part)
        reference = _part_state(baseline, SPHERE_NAME, part)
        assert got["opacity"] == pytest.approx(reference["opacity"], abs=STATE_ABS_TOL), part
        assert got["visible"] is True, part
        assert got["diffuse_rgb"] == pytest.approx(reference["diffuse_rgb"], abs=STATE_ABS_TOL), part


# ===========================================================================
# TC-3: camera interaction
# ===========================================================================


def _client_camera(page: Page) -> dict:
    """Read the CLIENT renderer camera fields from the live browser."""
    camera = page.evaluate("() => window.__visorState.getCameraStateAsync()")
    return {field: camera[field] for field in CAMERA_FIELDS}


def _camera_zoom(camera: dict) -> float:
    """Return a projection-aware camera zoom value."""
    if camera["parallelProjection"]:
        return camera["parallelScale"]
    return math.dist(camera["position"], camera["focalPoint"])


# ===========================================================================
# TC-4: live API changes and #238 rendering comparison
# ===========================================================================


class Issue238EmptyScene(AssertionError):  # noqa: N818 - required issue-specific exception in the plan
    """The #238 subject is not closer to the sphere reference than the empty scene."""


def _part_point_data(path: Path, part_name: str, array_name: str) -> np.ndarray:
    """Read one named leaf's point-data array from a VTK multiblock file."""
    reader = vtkXMLMultiBlockDataReader()
    reader.SetFileName(str(path))
    reader.Update()

    iterator = reader.GetOutput().NewIterator()
    iterator.VisitOnlyLeavesOn()
    iterator.SkipEmptyNodesOn()
    iterator.InitTraversal()
    while not iterator.IsDoneWithTraversal():
        metadata = iterator.GetCurrentMetaData()
        name = metadata.Get(vtkCompositeDataSet.NAME()) if metadata else None
        if name == part_name:
            block = iterator.GetCurrentDataObject()
            array = block.GetPointData().GetArray(array_name)
            if array is None:
                raise KeyError(f"Point array {array_name!r} not found for part {part_name!r}")
            return vtk_to_numpy(array).copy()
        iterator.GoToNextItem()
    raise KeyError(f"Part {part_name!r} not found in {path}")


@contextmanager
def _page_must_not_reload(page: Page) -> Iterator[None]:
    """Fail if the current document is replaced during an API operation."""
    token = uuid.uuid4().hex
    page.evaluate("(value) => { window.__visorMark = value; }", token)
    yield
    assert page.evaluate("() => window.__visorMark") == token, "page navigated during live API changes"


def _viewer_capture(page: Page, mode: str) -> tuple[Image.Image, list[tuple[int, int, int, int]]]:
    """Capture a stable viewer image and return the overlay masks in image coordinates."""
    viewer = canvas_container(page)
    deadline = time.monotonic() + FRAME_AFTER_ACTION_MS / 1000
    previous = Image.open(BytesIO(viewer.screenshot(animations="disabled", timeout=FRAME_AFTER_ACTION_MS))).convert(
        "RGB"
    )
    last_rms = None
    while time.monotonic() < deadline:
        current = Image.open(BytesIO(viewer.screenshot(animations="disabled", timeout=FRAME_AFTER_ACTION_MS))).convert(
            "RGB"
        )
        previous, current = ensure_same_size_and_mode(previous, current)
        last_rms, _ = rms_diff(previous, current)
        if last_rms <= CAPTURE_SETTLE_RMS[mode]:
            break
        previous = current
    else:
        raise AssertionError(f"Viewer image did not settle in {FRAME_AFTER_ACTION_MS} ms; last RMS={last_rms!r}")

    container_box = viewer.bounding_box()
    assert container_box is not None, "viewer container has no bounding box"
    boxes = []
    for panel in (tree_panel(page), properties_panel(page)):
        panel_box = panel.bounding_box()
        if panel_box:
            boxes.append(
                (
                    round(panel_box["x"] - container_box["x"]),
                    round(panel_box["y"] - container_box["y"]),
                    round(panel_box["x"] + panel_box["width"] - container_box["x"]),
                    round(panel_box["y"] + panel_box["height"] - container_box["y"]),
                )
            )

    toolbar_box = bottom_panel(page).bounding_box()
    if toolbar_box:
        boxes.append(
            (
                round(toolbar_box["x"] - container_box["x"]),
                round(toolbar_box["y"] - container_box["y"] - RULER_BAND_PX),
                round(toolbar_box["x"] + toolbar_box["width"] - container_box["x"]),
                round(toolbar_box["y"] + toolbar_box["height"] - container_box["y"]),
            )
        )

    orientation_side = math.ceil(0.15 * min(current.width, current.height)) + ORIENTATION_PAD_PX
    boxes.append((0, current.height - orientation_side, orientation_side, current.height))
    return current.copy(), boxes


def _masked_rms(a: Image.Image, b: Image.Image, boxes: list[tuple[int, int, int, int]]) -> float:
    """Compare viewer images after blacking out all known overlays."""
    a, b = ensure_same_size_and_mode(a, b)
    a, b = a.copy(), b.copy()
    for image in (a, b):
        draw = ImageDraw.Draw(image)
        for left, top, right, bottom in boxes:
            bounds = (
                max(0, left),
                max(0, top),
                min(image.width, right),
                min(image.height, bottom),
            )
            if bounds[0] < bounds[2] and bounds[1] < bounds[3]:
                draw.rectangle(bounds, fill=(0, 0, 0))
    return rms_diff(a, b)[0]


# ===========================================================================
# Fixtures
# ===========================================================================

@pytest.fixture
def visor_factory(request):
    """
    Return make(mode, asset_path=None, metadata_path=None, *, before_start=None),
    which starts a Visor instance in *mode* and returns (visor, url).

    Unlike the module-scoped visor_server fixture in tests/e2e/conftest.py, this
    factory starts fresh instances per test and can start multiple in one test.
    - asset_path=None starts an empty scene.
    - before_start(visor), if given, runs after the instance is built and before
      it starts (used to change the scene before the server starts).

    Teardown stops every running instance in reverse order. Each stop has its own
    try, so one failing stop does not leak the others; all failures are raised
    together at the end.
    """
    host = request.config.getoption("--host")
    instances: list[Visor] = []

    def make(mode, asset_path=None, metadata_path=None, *, before_start=None):
        def prepare(visor: Visor) -> None:
            instances.append(visor)
            if before_start is not None:
                before_start(visor)

        visor, url = start_visor_instance(
            host,
            asset_path,
            metadata_path,
            rendering_mode=mode,
            before_start=prepare,
        )
        return visor, url

    yield make

    stop_errors = []
    for visor in reversed(instances):
        # stop() raises on an instance that is not running
        if not visor.running:
            continue
        try:
            visor.stop()
        except Exception as e:
            stop_errors.append(f"{visor.url}: {e!r}")
    if stop_errors:
        raise RuntimeError("Failed to stop Visor instance(s):\n" + "\n".join(stop_errors))


@pytest.fixture
def remote_visor(request, visor_factory):
    """
    Start one Visor instance from an indirect parameter and return (visor, url, mode).

    Specify in test via:
    @pytest.mark.parametrize(
        "remote_visor",
        [{"mode": "server", "asset_path": "...", "metadata_path": "..."}],
        indirect=True,
    )
    """
    spec = request.param
    mode = spec["mode"]
    visor, url = visor_factory(mode, spec.get("asset_path"), spec.get("metadata_path"))
    return visor, url, mode


@pytest.fixture
def page_errors(page):
    """Live list of console errors and page errors recorded during the test."""
    return _collect_page_errors(page)


# ===========================================================================
# TC-1 (#241): SERVER startup, no wasm, first frame, triggered frame, reload
# ===========================================================================

class TestServerStartup:
    """TC-1 (#241): SERVER startup streams images, never loads wasm, survives resize and reload."""

    @pytest.mark.parametrize("remote_visor", [SERVER_SPHERE], indirect=True, ids=["server_sphere"])
    def test_server_mode_streams_without_wasm(self, remote_visor, page: Page, page_errors):
        """SERVER mode: no wasm and no WebGL canvas, one frame on load, resize and reload."""
        _, url, mode = remote_visor

        # Load: first frame within the startup budget, assert no wasm, assert scene tree shown
        wasm = open_viewer(page, url, mode)
        assert wasm == [], f"SERVER mode downloaded wasm: {wasm}"
        assert page.locator(DEFAULT_CANVAS_SELECTOR).count() == 0, "SERVER mode created a WebGL canvas"
        _assert_sphere_tree(page)

        # Resize: the viewer reports a new size, so the server must stream a new frame
        frames_before_resize = frame_count(page)
        page.set_viewport_size(RESIZED_VIEWPORT)
        wait_for_new_frames(page, since=frames_before_resize)

        # Reload: first frame again within a fresh budget, still no wasm
        reload_and_wait_for_frame(page, mode)
        assert wasm == [], f"SERVER mode downloaded wasm after reload: {wasm}"
        assert page.locator(DEFAULT_CANVAS_SELECTOR).count() == 0, "SERVER mode created a WebGL canvas after reload"
        _assert_sphere_tree(page)

        _assert_no_page_errors(page_errors)

    @pytest.mark.parametrize("remote_visor", [CLIENT_SPHERE], indirect=True, ids=["client_sphere"])
    def test_client_mode_control_loads_wasm(self, remote_visor, page: Page, page_errors):
        """CLIENT control: Verify that the request recorder detects Wasm in CLIENT mode."""
        _, url, mode = remote_visor

        wasm = open_viewer(page, url, mode)
        assert wasm, "Verify that the request recorder detects Wasm in CLIENT mode."
        assert stream_img(page).count() == 0, "CLIENT mode shows a SERVER stream image"

        _assert_no_page_errors(page_errors)


# ===========================================================================
# TC-2 (#242): per-part state survives browser refresh in both modes
# ===========================================================================


class TestPerPartStateRefresh:
    """TC-2 (#242): per-part visibility, opacity and color survive browser reload."""

    @pytest.mark.parametrize("remote_visor", [SERVER_SPHERE, CLIENT_SPHERE], ids=["server", "client"], indirect=True)
    def test_part_state_survives_reload(self, remote_visor, page: Page, page_errors, tmp_path):
        """Check saved state and visible UI before and after reload."""
        visor, url, mode = remote_visor
        open_viewer(page, url, mode)
        baseline = saved_state(visor, tmp_path)
        for part in UNTOUCHED_PARTS:
            assert _part_state(baseline, SPHERE_NAME, part)["opacity"] == pytest.approx(
                META_OPACITY[part], abs=STATE_ABS_TOL
            )

        _toggle_tree_node_visibility(page, PART_A, expected=False)
        wait_for_state(visor, tmp_path, lambda state: _part_state(state, SPHERE_NAME, PART_A)["visible"] is False)

        select_tree_node(page, PART_B)
        opacity_slider(page).fill("30")
        wait_for_state(
            visor,
            tmp_path,
            lambda state: abs(_part_state(state, SPHERE_NAME, PART_B)["opacity"] - 0.3) <= STATE_ABS_TOL,
        )

        select_tree_node(page, PART_C)
        color_picker(page).fill("#ff0000")
        wait_for_state(
            visor,
            tmp_path,
            lambda state: _part_state(state, SPHERE_NAME, PART_C)["diffuse_rgb"][0] > 1 - COLOR_ABS_TOL,
        )

        before = saved_state(visor, tmp_path)
        reload_and_wait_for_frame(page, mode)
        after = saved_state(visor, tmp_path)
        for state in (before, after):
            _assert_edited_parts(state)
            _assert_untouched_parts(state, baseline)

        assert _tree_node_visible(page, PART_A) is False
        select_tree_node(page, PART_B)
        assert get_opacity_value(page) == pytest.approx(0.3, abs=UI_OPACITY_ABS_TOL)
        select_tree_node(page, PART_C)
        assert get_color_value(page).lower() == "#ff0000"
        _assert_no_page_errors(page_errors)


# ===========================================================================
# TC-3 (#243): gestures drive the SERVER camera and preserve CLIENT camera
# ===========================================================================


class TestCameraInteraction:
    """TC-3 (#243): gestures persist the SERVER camera and property changes preserve CLIENT camera."""

    @pytest.mark.parametrize("remote_visor", [SERVER_SPHERE], ids=["server"], indirect=True)
    def test_server_gestures_drive_camera_and_survive_reload(self, remote_visor, page: Page, page_errors, tmp_path):
        """Check that each SERVER gesture changes the persisted camera and triggers a frame."""
        visor, url, mode = remote_visor
        open_viewer(page, url, mode)
        camera_a = camera_from_state(saved_state(visor, tmp_path))

        frames_before_drag = frame_count(page)
        drag_in_viewer(page)
        wait_for_new_frames(page, since=frames_before_drag)
        camera_b = camera_from_state(
            wait_for_state(
                visor,
                tmp_path,
                lambda state: not cameras_close(camera_from_state(state), camera_a),
            )
        )

        box = canvas_container(page).bounding_box()
        assert box is not None, "viewer container has no bounding box"
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        frames_before_wheel = frame_count(page)
        page.mouse.wheel(0, WHEEL_DELTA_Y)
        wait_for_new_frames(page, since=frames_before_wheel)

        zoom_b = _camera_zoom(camera_b)

        def camera_zoomed(state: dict) -> bool:
            camera = camera_from_state(state)
            return (
                camera["parallelProjection"] == camera_b["parallelProjection"]
                and abs(_camera_zoom(camera) - zoom_b) > ZOOM_REL_TOL * zoom_b
            )

        camera_c = camera_from_state(wait_for_state(visor, tmp_path, camera_zoomed))
        reload_and_wait_for_frame(page, mode)
        camera_d = camera_from_state(saved_state(visor, tmp_path))
        assert cameras_close(camera_d, camera_c, rel=CAMERA_REL_TOL), (
            f"camera not restored after reload: {camera_d} != {camera_c}"
        )
        _assert_no_page_errors(page_errors)

    @pytest.mark.parametrize("remote_visor", [CLIENT_SPHERE], ids=["client"], indirect=True)
    def test_property_change_keeps_camera(self, remote_visor, page: Page, page_errors, tmp_path):
        """Check a CLIENT property edit leaves the browser camera unchanged."""
        visor, url, _ = remote_visor
        open_viewer(page, url, "client")
        camera_a = camera_from_state(saved_state(visor, tmp_path))
        drag_in_viewer(page)
        wait_for_state(
            visor,
            tmp_path,
            lambda state: not cameras_close(camera_from_state(state), camera_a),
        )
        camera_b = _client_camera(page)

        select_tree_node(page, PROBE_PART)
        opacity_slider(page).fill("50")
        wait_for_state(
            visor,
            tmp_path,
            lambda state: abs(_part_state(state, SPHERE_NAME, PROBE_PART)["opacity"] - PROBE_OPACITY) <= STATE_ABS_TOL,
        )
        camera_c = _client_camera(page)
        assert cameras_close(camera_b, camera_c, rel=CAMERA_REL_TOL), (
            f"camera moved on property change: {camera_b} != {camera_c}"
        )
        _assert_no_page_errors(page_errors)


# ===========================================================================
# TC-4 (#244): live API changes and the #238 empty-scene rendering regression
# ===========================================================================


class TestLiveApiChanges:
    """TC-4 (#244): Python API changes reach an open page without a reload."""

    @pytest.mark.parametrize("remote_visor", [SERVER_SPHERE, CLIENT_SPHERE], ids=["server", "client"], indirect=True)
    def test_api_changes_without_reload(self, remote_visor, page: Page, page_errors, tmp_path):
        """Check add, remove and update_variables through the existing browser page."""
        visor, url, mode = remote_visor
        open_viewer(page, url, mode)

        with _page_must_not_reload(page):
            frames_before_add = frame_count(page)
            many_blocks_id = visor.add_dataset(str(MANY_BLOCKS))
            expect(tree_node_by_name(page, "many_blocks", exact=True)).to_be_visible(timeout=UI_TIMEOUT_MS)
            if mode == "server":
                wait_for_new_frames(page, since=frames_before_add)
            wait_for_state(
                visor,
                tmp_path,
                lambda state: "many_blocks" in state["scene"]["dataset_states"],
            )

            frames_before_remove = frame_count(page)
            visor.remove_dataset(many_blocks_id)
            expect(tree_node_by_name(page, "many_blocks", exact=True)).to_have_count(0, timeout=UI_TIMEOUT_MS)
            expect(tree_node_by_name(page, SPHERE_NAME, exact=True)).to_be_visible(timeout=UI_TIMEOUT_MS)
            if mode == "server":
                wait_for_new_frames(page, since=frames_before_remove)
            wait_for_state(
                visor,
                tmp_path,
                lambda state: list(state["scene"]["dataset_states"]) == [SPHERE_NAME],
            )

            select_tree_node(page, API_PART)
            select_color_by(page, VAR, VAR_ID)
            old_state = wait_for_state(
                visor,
                tmp_path,
                lambda state: _part_state(state, SPHERE_NAME, API_PART)["color_by"] == VAR_ID,
            )
            old_max = old_state["scene"]["variable_states"][VAR_ID]["ranges"][0][1]
            data = _part_point_data(SPHERE, API_PART, VAR)
            expected_max = SCALE * float(data.max())
            assert expected_max > old_max, "scaled part max must raise the dataset range"
            old_ui_max = legend_range_input(page, "Max").input_value()

            sphere_id = next(iter(visor.list_datasets()))
            part_id = next(
                variable.part_id for variable in visor.list_variables(sphere_id) if variable.part_name == API_PART
            )
            visor.update_variables(
                sphere_id,
                [
                    {
                        "type": "POINT",
                        "name": VAR,
                        "num_components": 1,
                        "data": SCALE * data,
                        "part_id": part_id,
                    }
                ],
            )
            wait_for_state(
                visor,
                tmp_path,
                lambda state: math.isclose(
                    state["scene"]["variable_states"][VAR_ID]["ranges"][0][1],
                    expected_max,
                    rel_tol=STATE_REL_TOL,
                ),
            )
            expect(legend_range_input(page, "Max")).not_to_have_value(old_ui_max, timeout=UI_TIMEOUT_MS)
            page.wait_for_function(
                """({expected, tolerance}) => {
                    const panel = document.querySelector('.theme-panel-1:has(input[type="color"])');
                    if (!panel) return false;
                    const label = Array.from(panel.querySelectorAll('label')).find((candidate) =>
                        Array.from(candidate.querySelectorAll('div')).some(
                            (div) => div.textContent.trim() === 'Max'
                        )
                    );
                    const input = label && label.querySelector('input[type="text"]');
                    const value = Number(input && input.value);
                    return Number.isFinite(value)
                        && Math.abs(value - expected) <= Math.abs(expected) * tolerance;
                }""",
                arg={"expected": expected_max, "tolerance": UI_REL_TOL},
                timeout=UI_TIMEOUT_MS,
            )
            assert legend_range(page)[1] == pytest.approx(expected_max, rel=UI_REL_TOL)

        _assert_no_page_errors(page_errors)

    @pytest.mark.parametrize("mode", ["server", "client"], ids=["server", "client"])
    @pytest.mark.xfail(
        strict=True,
        raises=Issue238EmptyScene,
        reason="#238: start after add_dataset may render an empty viewer",
    )
    def test_start_after_add_dataset_renders_scene(self, mode, visor_factory, page: Page, page_errors, tmp_path):
        """Compare the #238 subject with normal sphere and empty-scene references."""
        visor, url = visor_factory(
            mode,
            str(SPHERE),
            str(SPHERE_META),
            before_start=lambda instance: instance.add_dataset(str(MANY_BLOCKS)),
        )
        open_viewer(page, url, mode)
        assert [dataset["name"] for dataset in visor.list_datasets().values()] == [SPHERE_NAME]
        expect(tree_node_by_name(page, SPHERE_NAME, exact=True)).to_be_visible(timeout=UI_TIMEOUT_MS)
        expect(tree_node_by_name(page, "many_blocks", exact=True)).to_have_count(0)
        _assert_no_page_errors(page_errors)

        scene = saved_state(visor, tmp_path)["scene"]
        diagnostics = {key: scene.get(key) for key in ("camera", "cross_section", "cross_section_enabled")}
        subject, boxes = _viewer_capture(page, mode)
        visor.stop()

        references = {}
        for name, inputs in (("sphere", (SPHERE, SPHERE_META)), ("empty", ())):
            reference_inputs = tuple(str(path) for path in inputs)
            reference, reference_url = visor_factory(mode, *reference_inputs)
            open_viewer(page, reference_url, mode)
            if inputs:
                _assert_sphere_tree(page)
            references[name], reference_boxes = _viewer_capture(page, mode)
            boxes.extend(reference_boxes)
            reference.stop()

        _assert_no_page_errors(page_errors)
        separation = _masked_rms(references["sphere"], references["empty"], boxes)
        assert separation >= MIN_REFERENCE_SEPARATION_RMS[mode], f"calibration references too similar: {separation:.2f}"

        sphere_distance = _masked_rms(subject, references["sphere"], boxes)
        empty_distance = _masked_rms(subject, references["empty"], boxes)
        if empty_distance - sphere_distance < SCENE_MARGIN_RMS[mode]:
            raise Issue238EmptyScene(
                f"subject is not closer to the sphere: d_sphere={sphere_distance:.2f}, "
                f"d_empty={empty_distance:.2f}, state={diagnostics}"
            )
