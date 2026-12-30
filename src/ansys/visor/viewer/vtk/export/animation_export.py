"""Write transient VTKHDF animations from the server's VTK render window."""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from ansys.visor.viewer.vtk.export.simulation_time_format import format_simulation_time

# Hard-coded defaults for the first API version (no request parameters yet).
DEFAULT_ANIMATION_FPS = 10
DEFAULT_ANIMATION_WIDTH = 1280
DEFAULT_ANIMATION_HEIGHT = 720


def _write_gif(frames: list, path: Path, fps: int) -> None:
    duration_ms = max(1, int(round(1000 / fps)))
    images = [Image.fromarray(frame) for frame in frames]
    images[0].save(
        path,
        save_all=True,
        append_images=images[1:],
        duration=duration_ms,
        loop=0,
    )


def export_temporal_animation(
    scene,
    dataset_id: int,
    output_file: Path,
    *,
    fps: int = DEFAULT_ANIMATION_FPS,
    width: int = DEFAULT_ANIMATION_WIDTH,
    height: int = DEFAULT_ANIMATION_HEIGHT,
) -> dict:
    """Capture every time step from *scene*'s VTK window and write *output_file*.

    Caller must hold ``scene._vtk_lock``.
    """
    capture = getattr(scene._renderer, "capture_rgb_frame", None)
    if not callable(capture):
        raise RuntimeError("Animation export requires a VTK pipeline renderer with frame capture.")

    dataset = scene._dataset_registry.datasets.get(dataset_id)
    if dataset is None:
        raise ValueError(f"Dataset {dataset_id} is not loaded.")
    temporal = dataset.temporal
    if temporal is None or temporal.number_of_steps < 2:
        raise ValueError(
            f"Dataset '{dataset.name}' is not a transient VTKHDF series with multiple time steps."
        )

    output_file = output_file.resolve()
    suffix = output_file.suffix.lower()
    if suffix not in {".gif", ".GIF"}:
        if suffix == "":
            output_file = output_file.with_suffix(".gif")
        else:
            raise ValueError(
                f"Unsupported animation extension {output_file.suffix!r}; use .gif for this version."
            )

    original_step = temporal.current_step
    render_window = scene._renderer.render_window
    old_size = render_window.GetSize()
    old_visible = scene._simulation_time_in_view_enabled

    frames: list = []
    try:
        scene._renderer.set_viewport_size(width, height)
        for step in range(temporal.number_of_steps):
            scene._load_time_step_for_dataset(dataset_id, step, push_to_client=False)
            if old_visible:
                t = temporal.time_values[step]
                scene._renderer.set_simulation_time_overlay_text(format_simulation_time(t))
                scene._renderer.set_simulation_time_overlay_visible(True)
            frames.append(capture())
    finally:
        scene._load_time_step_for_dataset(dataset_id, original_step, push_to_client=False)
        if old_size[0] > 0 and old_size[1] > 0:
            scene._renderer.set_viewport_size(old_size[0], old_size[1])
        scene._renderer.set_simulation_time_overlay_visible(old_visible)
        if old_visible:
            scene._sync_simulation_time_overlay_for_dataset(dataset_id)

    _write_gif(frames, output_file, fps)
    return {
        "path": str(output_file),
        "frame_count": len(frames),
        "fps": fps,
        "width": width,
        "height": height,
        "simulation_time_shown": old_visible,
    }