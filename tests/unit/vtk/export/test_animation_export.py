"""Unit tests for transient animation export."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

import numpy as np
import pytest

from ansys.visor.viewer.vtk.export.animation_export import export_temporal_animation


class _Temporal:
    def __init__(self, steps: int) -> None:
        self.number_of_steps = steps
        self.current_step = 0
        self.time_values = [float(i) for i in range(steps)]


class _Dataset:
    def __init__(self, steps: int) -> None:
        self.name = "transient"
        self.temporal = _Temporal(steps)


class _Registry:
    def __init__(self, dataset: _Dataset) -> None:
        self.datasets = {0: dataset}


class _RenderWindow:
    def GetSize(self) -> tuple[int, int]:
        return (640, 480)


class _Renderer:
    def __init__(self) -> None:
        self.render_window = _RenderWindow()
        self.viewport_sizes: list[tuple[int, int]] = []

    def set_viewport_size(self, width: int, height: int) -> None:
        self.viewport_sizes.append((width, height))

    def set_simulation_time_overlay_visible(self, _visible: bool) -> None:
        pass

    def set_simulation_time_overlay_text(self, _text: str) -> None:
        pass

    def capture_rgb_frame(self) -> np.ndarray:
        return np.zeros((8, 8, 3), dtype=np.uint8)


def test_export_loads_steps_without_pushing_to_client(tmp_path):
    loads: list[tuple[int, bool]] = []
    renderer = _Renderer()
    scene = MagicMock()
    scene._dataset_registry = _Registry(_Dataset(3))
    scene._simulation_time_in_view_enabled = False
    scene._renderer = renderer
    scene._vtk_lock = threading.RLock()
    scene._sync_simulation_time_overlay_for_dataset = MagicMock()

    def record_load(_dataset_id: int, step: int, *, push_to_client: bool) -> None:
        loads.append((step, push_to_client))

    scene._load_time_step_for_dataset = record_load

    output = tmp_path / "anim.gif"
    with scene._vtk_lock:
        result = export_temporal_animation(scene, 0, output)

    assert output.is_file()
    assert result["frame_count"] == 3
    assert loads == [(0, False), (1, False), (2, False), (0, False)]
    assert renderer.viewport_sizes[0] == (1280, 720)
    assert renderer.viewport_sizes[-1] == (640, 480)


def test_export_rejects_non_transient_dataset(tmp_path):
    scene = MagicMock()
    scene._dataset_registry = _Registry(_Dataset(1))
    scene._renderer = _Renderer()
    scene._vtk_lock = threading.RLock()

    with scene._vtk_lock:
        with pytest.raises(ValueError, match="multiple time steps"):
            export_temporal_animation(scene, 0, tmp_path / "x.gif")