"""
Unit tests for IdleWarmUp.

Each test builds an IdleWarmUp over a recording bridge that keeps delayed
calls without running them, a real re-entrant lock, a stub window and a stub
warm.  Expected values are hand-written literals.
"""

from __future__ import annotations

import threading

import pytest

from ansys.visor.viewer.vtk.scene.idle_warm_up import IdleWarmUp
from tests.helpers.utils.locks import LOCK_TIMEOUT_S, lock_held_by_another_thread


class _RecordingBridge:
    """Records delayed calls without running them."""

    def __init__(self) -> None:
        self.later: list[tuple[float, object]] = []

    def call_later(self, delay_s, callback) -> None:
        self.later.append((delay_s, callback))


class _Window:
    """Stands in for the streaming window; only is_idle is read."""

    def __init__(self) -> None:
        self.is_idle = True


class _Warm:
    """Counts calls; optionally runs a probe inside each call."""

    def __init__(self) -> None:
        self.calls = 0
        self.probe = None

    def __call__(self) -> None:
        self.calls += 1
        if self.probe is not None:
            self.probe()


def _free_elsewhere(lock) -> bool:
    """True when a thread other than the caller's can take the lock without blocking."""
    result: list[bool] = []

    def try_acquire() -> None:
        acquired = lock.acquire(blocking=False)
        if acquired:
            lock.release()
        result.append(acquired)

    probe = threading.Thread(target=try_acquire, daemon=True)
    probe.start()
    probe.join(LOCK_TIMEOUT_S)
    return result[0]


@pytest.fixture
def bridge() -> _RecordingBridge:
    return _RecordingBridge()


@pytest.fixture
def lock() -> threading.RLock:
    return threading.RLock()


@pytest.fixture
def window() -> _Window:
    return _Window()


@pytest.fixture
def warm() -> _Warm:
    return _Warm()


@pytest.fixture
def warm_up(bridge, lock, window, warm) -> IdleWarmUp:
    return IdleWarmUp(bridge, lock, window, warm)


def test_an_arm_schedules_one_warm_up_without_warming(warm_up, bridge, warm):
    warm_up.arm()
    assert ([delay for delay, _ in bridge.later], warm.calls) == ([0.5], 0)


def test_an_idle_warm_up_warms_once(warm_up, bridge, warm):
    warm_up.arm()
    _, fire = bridge.later[0]

    fire()

    assert (warm.calls, len(bridge.later)) == (1, 1)


def test_a_warm_up_with_the_lock_held_elsewhere_arms_again_without_warming(warm_up, bridge, lock, warm):
    warm_up.arm()
    _, fire = bridge.later[0]

    with lock_held_by_another_thread(lock):
        fire()

    assert (warm.calls, len(bridge.later)) == (0, 2)


def test_a_warm_up_with_the_window_busy_arms_again_without_warming(warm_up, bridge, window, warm):
    warm_up.arm()
    _, fire = bridge.later[0]
    window.is_idle = False

    fire()

    assert (warm.calls, len(bridge.later)) == (0, 2)


def test_a_superseded_warm_up_does_nothing(warm_up, bridge, warm):
    warm_up.arm()
    warm_up.arm()
    _, first = bridge.later[0]

    first()

    assert (warm.calls, len(bridge.later)) == (0, 2)


def test_a_warm_runs_holding_the_lock(warm_up, bridge, lock, warm):
    seen_free: list[bool] = []
    warm.probe = lambda: seen_free.append(_free_elsewhere(lock))
    warm_up.arm()
    _, fire = bridge.later[0]

    fire()

    assert seen_free == [False]


def test_a_warm_up_leaves_the_lock_free(warm_up, bridge, lock):
    warm_up.arm()
    _, fire = bridge.later[0]

    fire()

    assert _free_elsewhere(lock) is True
