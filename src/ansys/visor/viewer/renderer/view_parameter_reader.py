"""
ViewParameterReader
===================
Reads the parameters a pointer event can change on screen: the camera, and
each widget representation's pose and highlight.  A streamed view compares two
reads to decide whether an interaction needs a frame.

Every read is a getter on a camera or a representation; nothing updates a
pipeline or reads geometry.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Sequence

from vtkmodules.vtkInteractionWidgets import vtkCameraOrientationRepresentation, vtkImplicitPlaneRepresentation

if TYPE_CHECKING:
    from vtkmodules.vtkInteractionWidgets import vtkWidgetRepresentation
    from vtkmodules.vtkRenderingCore import vtkCamera

CAMERA_TOLERANCE: float = 1e-9
"""Largest difference in any camera value still read as no change, in scene units or degrees.

A still click after a drag leaves noise in the last digits of the view-up vector.
"""

WidgetParameters = tuple[object, ...]
"""One widget representation's parameters, compared exactly."""


@dataclass(frozen=True)
class CameraParameters:
    """The camera values that move the image."""

    position: tuple[float, float, float]
    focal_point: tuple[float, float, float]
    view_up: tuple[float, float, float]
    view_angle: float
    parallel_scale: float
    parallel_projection: bool

    @classmethod
    def read(cls, camera: vtkCamera) -> CameraParameters:
        """The camera's current values."""
        return cls(
            position=tuple(camera.GetPosition()),
            focal_point=tuple(camera.GetFocalPoint()),
            view_up=tuple(camera.GetViewUp()),
            view_angle=camera.GetViewAngle(),
            parallel_scale=camera.GetParallelScale(),
            parallel_projection=bool(camera.GetParallelProjection()),
        )

    def close_to(self, other: CameraParameters, tolerance: float) -> bool:
        """True when the projection matches and every other value is within tolerance of other's."""
        if self.parallel_projection != other.parallel_projection:
            return False
        mine = (*self.position, *self.focal_point, *self.view_up, self.view_angle, self.parallel_scale)
        theirs = (*other.position, *other.focal_point, *other.view_up, other.view_angle, other.parallel_scale)
        return all(abs(a - b) <= tolerance for a, b in zip(mine, theirs))


def _plane_parameters(rep: vtkImplicitPlaneRepresentation) -> WidgetParameters:
    """Visibility, origin, normal, the widget bounds a scale drag changes, and the representation state that selects the highlighted part."""
    return (
        bool(rep.GetVisibility()),
        tuple(rep.GetOrigin()),
        tuple(rep.GetNormal()),
        tuple(rep.GetWidgetBounds()),
        rep.GetRepresentationState(),
    )


def _orientation_parameters(rep: vtkCameraOrientationRepresentation) -> WidgetParameters:
    """Visibility, hover state, the highlighted handle, and whether the hover container shows."""
    return (
        bool(rep.GetVisibility()),
        rep.GetInteractionState(),
        rep.GetPickedAxis(),
        rep.GetPickedDir(),
        bool(rep.GetContainerVisibility()),
    )


_WIDGET_PARAMETER_READERS: tuple[tuple[type, Callable[[object], WidgetParameters]], ...] = (
    (vtkImplicitPlaneRepresentation, _plane_parameters),
    (vtkCameraOrientationRepresentation, _orientation_parameters),
)
"""Each supported representation class and the function that reads its parameters."""


def _parameter_reader_for(rep: vtkWidgetRepresentation) -> Callable[[object], WidgetParameters]:
    """The parameter reader for rep's class; raises TypeError when there is none."""
    for cls, reader in _WIDGET_PARAMETER_READERS:
        if isinstance(rep, cls):
            return reader
    raise TypeError(f"no parameter reader for {type(rep).__name__}")


@dataclass(frozen=True)
class ViewParameters:
    """What a pointer event can change on screen: the camera and each widget representation's parameters."""

    camera: CameraParameters
    widgets: tuple[WidgetParameters, ...]

    def differs_from(self, other: ViewParameters) -> bool:
        """True when the camera moved beyond CAMERA_TOLERANCE or any widget's parameters changed."""
        return not self.camera.close_to(other.camera, CAMERA_TOLERANCE) or self.widgets != other.widgets


class ViewParameterReader:
    """Reads ViewParameters from a camera source and a fixed set of widget representations."""

    _camera_source: Callable[[], vtkCamera]
    _widgets: tuple[tuple[vtkWidgetRepresentation, Callable[[object], WidgetParameters]], ...]

    def __init__(
        self,
        camera_source: Callable[[], vtkCamera],
        widget_representations: Sequence[vtkWidgetRepresentation],
    ) -> None:
        """Both required; the camera source is called on every read.  Raises TypeError for an unsupported representation."""
        self._camera_source = camera_source
        self._widgets = tuple((rep, _parameter_reader_for(rep)) for rep in widget_representations)

    def read(self) -> ViewParameters:
        """The current camera and widget parameters; caller holds the scene lock."""
        return ViewParameters(
            camera=CameraParameters.read(self._camera_source()),
            widgets=tuple(reader(rep) for rep, reader in self._widgets),
        )
