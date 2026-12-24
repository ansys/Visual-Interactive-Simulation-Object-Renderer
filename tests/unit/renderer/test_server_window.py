"""
Unit tests for VisorRcaWindow.

The renderer is a real ServerRenderer, never rendered.  The capture is a
recording double whose ``img_cols_rows`` returns a hand-written frame.  The lock
is a real ``threading.RLock`` held, where a test needs it held, by a second
thread: the lock is re-entrant, so a hold on the test's own thread would let the
window's non-blocking acquire succeed.  The view parameters are read by a real
ViewParameterReader over the renderer's camera and widget representations;
the capture's ``on_event`` hook stands in for an event that moves the camera.
"""

from __future__ import annotations

import threading
from typing import Callable
from unittest.mock import MagicMock, call, patch

import numpy as np
import pytest

from ansys.visor.viewer.renderer.server_renderer import ServerRenderer
from ansys.visor.viewer.renderer.server_window import VisorRcaWindow
from ansys.visor.viewer.renderer.view_parameter_reader import ViewParameterReader
from tests.helpers.utils.locks import LOCK_TIMEOUT_S, lock_held_by_another_thread

EVENT_1 = {"type": "LeftButtonPress", "x": 10, "y": 20}
EVENT_2 = {"type": "MouseMove", "x": 15, "y": 25}
EVENT_3 = {"type": "LeftButtonRelease", "x": 15, "y": 25}


class _RecordingFrameRequester:
    """Counts frame requests."""

    def __init__(self) -> None:
        self.count = 0

    def request_frame(self) -> None:
        self.count += 1


class _RecordingCapture:
    """Counts captures, returns one literal frame, and records forwarded events."""

    def __init__(self, frame) -> None:
        self.frame = frame
        self.captures = 0
        self.events: list[dict] = []
        self.on_capture: Callable[[], None] | None = None
        self.on_event: Callable[[dict], None] | None = None

    @property
    def img_cols_rows(self):
        self.captures += 1
        if self.on_capture is not None:
            self.on_capture()
        return self.frame

    def process_resize_event(self, width: int, height: int) -> None:
        raise AssertionError("the window resizes through the renderer, not the capture")

    def process_interaction_event(self, event: dict) -> None:
        self.events.append(event)
        if self.on_event is not None:
            self.on_event(event)


class _RecordingReschedule:
    """Counts reschedule calls."""

    def __init__(self) -> None:
        self.count = 0

    def __call__(self) -> None:
        self.count += 1


def _acquired_by_another_thread(lock) -> bool:
    """Try a non-blocking acquire from a probe thread; release it if taken."""
    result: list[bool] = []

    def probe() -> None:
        acquired = lock.acquire(blocking=False)
        if acquired:
            lock.release()
        result.append(acquired)

    prober = threading.Thread(target=probe, daemon=True)
    prober.start()
    prober.join(LOCK_TIMEOUT_S)
    assert result, "the probe thread did not finish"
    return result[0]


@pytest.fixture
def renderer() -> ServerRenderer:
    return ServerRenderer((0.2, 0.4, 0.6), _RecordingFrameRequester(), MagicMock(name="camera_publisher"))


@pytest.fixture
def frame():
    return (np.array([[[1, 2, 3], [4, 5, 6], [7, 8, 9]]], dtype=np.uint8), 3, 1)


@pytest.fixture
def capture(frame) -> _RecordingCapture:
    return _RecordingCapture(frame)


@pytest.fixture
def lock() -> threading.RLock:
    return threading.RLock()


@pytest.fixture
def reschedule() -> _RecordingReschedule:
    return _RecordingReschedule()


@pytest.fixture
def requester() -> _RecordingFrameRequester:
    """The window's frame requester, apart from the renderer's."""
    return _RecordingFrameRequester()


def _build_window(capture, renderer, lock, reschedule, requester=None) -> VisorRcaWindow:
    return VisorRcaWindow(
        capture,
        renderer,
        lock,
        reschedule,
        (requester or _RecordingFrameRequester()).request_frame,
        ViewParameterReader(renderer.active_camera, renderer.widget_representations),
    )


@pytest.fixture
def window(capture, renderer, lock, reschedule, requester) -> VisorRcaWindow:
    bound = _build_window(capture, renderer, lock, reschedule, requester)
    bound.bind_pixel_scale(lambda: 1.0)
    return bound


def test_held_lock_does_not_capture(window, capture, lock):
    with lock_held_by_another_thread(lock):
        window.img_cols_rows
    assert capture.captures == 0


def test_held_lock_returns_last_frame(window, frame, lock):
    assert window.img_cols_rows is frame
    with lock_held_by_another_thread(lock):
        result = window.img_cols_rows
    assert result is frame


def test_held_lock_before_first_frame_returns_placeholder(window, lock):
    with lock_held_by_another_thread(lock):
        result = window.img_cols_rows
    assert result[0].dtype == np.uint8
    assert np.array_equal(result[0], np.full((300, 300, 3), (51, 102, 153), np.uint8))
    assert result[1:] == (300, 300)


def test_held_lock_requests_one_retry(window, lock, reschedule):
    window.img_cols_rows
    assert reschedule.count == 0
    with lock_held_by_another_thread(lock):
        window.img_cols_rows
    assert reschedule.count == 1


def test_capture_runs_under_the_lock(window, capture, lock):
    probes: list[bool] = []
    capture.on_capture = lambda: probes.append(_acquired_by_another_thread(lock))
    window.img_cols_rows
    assert probes == [False]


def test_lock_released_after_frame(window, lock):
    window.img_cols_rows
    assert _acquired_by_another_thread(lock) is True


def test_resize_applied_under_lock_only(window, renderer, lock):
    window.process_resize_event(64, 48)
    assert renderer.render_window.GetSize() == (300, 300)
    with lock_held_by_another_thread(lock):
        window.img_cols_rows
    assert renderer.render_window.GetSize() == (300, 300)
    window.img_cols_rows
    assert renderer.render_window.GetSize() == (64, 48)


def test_resize_coalesces_to_last_size(window, renderer, lock):
    with patch.object(renderer, "set_viewport_size", wraps=renderer.set_viewport_size) as spy:
        with lock_held_by_another_thread(lock):
            window.process_resize_event(64, 48)
            window.process_resize_event(80, 60)
            window.img_cols_rows
        window.img_cols_rows
    assert spy.call_args_list == [call(80, 60)]
    assert renderer.render_window.GetSize() == (80, 60)


def test_resize_applies_the_bound_pixel_scale(capture, renderer, lock, reschedule):
    scale = {"value": 2.0}
    bound = _build_window(capture, renderer, lock, reschedule)
    bound.bind_pixel_scale(lambda: scale["value"])
    with patch.object(renderer, "set_pixel_scale") as spy:
        bound.process_resize_event(64, 48)
        bound.img_cols_rows
        scale["value"] = 3.0
        bound.process_resize_event(64, 48)
        bound.img_cols_rows
    assert spy.call_args_list == [call(2.0), call(3.0)]


def test_resize_before_the_pixel_scale_is_bound_raises(capture, renderer, lock, reschedule):
    unbound = _build_window(capture, renderer, lock, reschedule)
    unbound.process_resize_event(64, 48)
    with pytest.raises(RuntimeError):
        unbound.img_cols_rows


def test_pixel_scale_binds_once(window):
    with pytest.raises(RuntimeError):
        window.bind_pixel_scale(lambda: 2.0)


def test_deferred_events_in_order_none_dropped(window, capture, lock):
    with lock_held_by_another_thread(lock):
        window.process_interaction_event(EVENT_1)
        window.img_cols_rows
        window.process_interaction_event(EVENT_2)
        window.img_cols_rows
        window.process_interaction_event(EVENT_3)
        assert capture.events == []
    window.img_cols_rows
    assert capture.events == [
        {"type": "LeftButtonPress", "x": 10, "y": 20},
        {"type": "MouseMove", "x": 15, "y": 25},
        {"type": "LeftButtonRelease", "x": 15, "y": 25},
    ]
    window.img_cols_rows
    assert capture.events == [
        {"type": "LeftButtonPress", "x": 10, "y": 20},
        {"type": "MouseMove", "x": 15, "y": 25},
        {"type": "LeftButtonRelease", "x": 15, "y": 25},
    ]


def test_gesture_end_recorded_under_lock_only(window, renderer, lock):
    with patch.object(renderer, "record_pipeline_camera") as spy:
        with lock_held_by_another_thread(lock):
            window.process_interaction_event(EVENT_3)
            window.img_cols_rows
            assert spy.call_count == 0
        window.img_cols_rows
    assert spy.call_count == 1


def _dolly_on_move(renderer: ServerRenderer) -> Callable[[dict], None]:
    """An on_event hook that moves the camera on each MouseMove, as a drag would."""

    def move(event: dict) -> None:
        if event["type"] == "MouseMove":
            renderer.active_camera().Dolly(1.1)

    return move


def test_still_click_forwards_now_and_requests_no_frame(window, capture, requester):
    window.process_interaction_event(EVENT_1)
    window.process_interaction_event(EVENT_3)
    assert (requester.count, capture.captures, capture.events) == (0, 0, [EVENT_1, EVENT_3])


def test_camera_change_requests_a_frame(window, capture, renderer, requester):
    capture.on_event = _dolly_on_move(renderer)
    window.process_interaction_event(EVENT_2)
    assert (requester.count, capture.captures) == (1, 0)


def test_still_release_after_a_drag_requests_the_final_frame(window, capture, renderer, requester):
    capture.on_event = _dolly_on_move(renderer)
    for event in (EVENT_1, EVENT_2, EVENT_3):
        window.process_interaction_event(event)
    assert requester.count == 2


def test_gesture_change_forwarded_by_a_frame_still_requests_the_final_frame(window, capture, renderer, lock, requester):
    capture.on_event = _dolly_on_move(renderer)
    window.process_interaction_event(EVENT_1)
    with lock_held_by_another_thread(lock):
        window.process_interaction_event(EVENT_2)
    window.img_cols_rows
    assert requester.count == 0
    window.process_interaction_event(EVENT_3)
    assert requester.count == 1


def test_next_still_click_after_a_drag_requests_no_frame(window, capture, renderer, requester):
    capture.on_event = _dolly_on_move(renderer)
    for event in (EVENT_1, EVENT_2, EVENT_3, EVENT_1, EVENT_3):
        window.process_interaction_event(event)
    assert requester.count == 2


def test_busy_lock_defers_the_event_and_reschedules(window, capture, lock, reschedule, requester):
    with lock_held_by_another_thread(lock):
        window.process_interaction_event(EVENT_1)
    assert (capture.events, reschedule.count, requester.count) == ([], 1, 0)


def test_summed_wheel_step_forwards_one_unit_step_per_step(window, capture):
    window.process_interaction_event({"type": "MouseWheel", "x": 15, "y": 25, "spinY": 3, "ctrlKey": 1})
    assert capture.events == [
        {"type": "MouseWheel", "x": 15, "y": 25, "spinY": 1, "ctrlKey": 1},
        {"type": "MouseWheel", "x": 15, "y": 25, "spinY": 1, "ctrlKey": 1},
        {"type": "MouseWheel", "x": 15, "y": 25, "spinY": 1, "ctrlKey": 1},
    ]


def test_summed_backward_wheel_step_keeps_its_sign(window, capture):
    window.process_interaction_event({"type": "MouseWheel", "x": 15, "y": 25, "spinY": -2, "ctrlKey": 0})
    assert capture.events == [
        {"type": "MouseWheel", "x": 15, "y": 25, "spinY": -1, "ctrlKey": 0},
        {"type": "MouseWheel", "x": 15, "y": 25, "spinY": -1, "ctrlKey": 0},
    ]


def _log_hooks_and_captures(renderer: ServerRenderer, capture: _RecordingCapture, log: list[str]):
    """Patch the renderer's interactive hooks and the capture so each appends its name to log, in call order."""
    capture.on_capture = lambda: log.append("capture")
    enter = patch.object(renderer, "enter_interactive_rendering", side_effect=lambda: log.append("enter"))
    leave = patch.object(renderer, "leave_interactive_rendering", side_effect=lambda: log.append("leave"))
    return enter, leave


def test_a_drag_enters_interactive_rendering_once_and_leaves_before_the_final_capture(window, capture, renderer):
    capture.on_event = _dolly_on_move(renderer)
    log: list[str] = []
    enter, leave = _log_hooks_and_captures(renderer, capture, log)
    with enter, leave:
        for event in (EVENT_1, EVENT_2, EVENT_2, EVENT_3):
            window.process_interaction_event(event)
            window.img_cols_rows
    assert log == ["capture", "enter", "capture", "capture", "leave", "capture"]


def test_a_wheel_step_never_enters_interactive_rendering(window, capture, renderer):
    def dolly(event: dict) -> None:
        renderer.active_camera().Dolly(1.1)

    capture.on_event = dolly
    log: list[str] = []
    enter, leave = _log_hooks_and_captures(renderer, capture, log)
    with enter, leave:
        window.process_interaction_event({"type": "MouseWheel", "x": 15, "y": 25, "spinY": 1, "ctrlKey": 0})
        window.img_cols_rows
    assert log == ["capture"]


def test_a_release_forwarded_by_a_frame_leaves_before_that_capture(window, capture, renderer, lock):
    capture.on_event = _dolly_on_move(renderer)
    log: list[str] = []
    enter, leave = _log_hooks_and_captures(renderer, capture, log)
    with enter, leave:
        window.process_interaction_event(EVENT_1)
        window.process_interaction_event(EVENT_2)
        with lock_held_by_another_thread(lock):
            window.process_interaction_event(EVENT_3)
        window.img_cols_rows
    assert log == ["enter", "leave", "capture"]


def test_a_new_window_is_idle(window):
    assert window.is_idle is True


def test_a_deferred_event_makes_the_window_busy_until_forwarded(window, lock):
    with lock_held_by_another_thread(lock):
        window.process_interaction_event(EVENT_1)
    assert window.is_idle is False
    window.img_cols_rows
    assert window.is_idle is True


def test_a_pending_size_makes_the_window_busy_until_applied(window):
    window.process_resize_event(64, 48)
    assert window.is_idle is False
    window.img_cols_rows
    assert window.is_idle is True


def test_a_drag_makes_the_window_busy_until_its_release(window, capture, renderer):
    capture.on_event = _dolly_on_move(renderer)
    window.process_interaction_event(EVENT_1)
    window.process_interaction_event(EVENT_2)
    assert window.is_idle is False
    window.process_interaction_event(EVENT_3)
    assert window.is_idle is True
