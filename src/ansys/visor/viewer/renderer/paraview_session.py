"""
ParaView session
================
The ``paraview.simple`` operations Visor uses, behind one seam.

:class:`ParaviewSession` is what :class:`ParaviewRenderer` programs against,
so it is testable without ParaView.  :class:`PvSimpleSession` implements it
over ``paraview.simple`` and is the only module that imports ``paraview``; it
imports inside its constructor, so importing this module never imports
ParaView.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Protocol

from ansys.visor.viewer.core.errors import PvserverConnectionError, VisorAddDatasetError
from ansys.visor.viewer.core.visor_logging import VisorDefaultLogger
from ansys.visor.viewer.models.common.visor_camera_state import VisorCameraState

if TYPE_CHECKING:
    from vtkmodules.vtkRenderingCore import vtkCamera, vtkRenderWindow

    from ansys.visor.viewer.core.pvserver_address import PvserverAddress

logger = VisorDefaultLogger(__name__)

PvSource = Any
"""A ParaView source proxy on pvserver; opaque outside the session."""

PvRepresentation = Any
"""A ParaView representation proxy in the session's view; opaque outside the session."""

PvLookupTable = Any
"""A ParaView lookup-table proxy on pvserver; opaque outside the session."""

PVSERVER_CONNECT_TIMEOUT_S: int = 10
"""Seconds ``Connect`` retries before giving up on an unreachable pvserver."""

REMOTE_RENDER_THRESHOLD_MB: float = 0.0
"""Geometry size above which the view renders on pvserver; 0 renders every frame there."""

LOD_THRESHOLD_MB: float = 0.0
"""Geometry size above which an interactive render draws ParaView's LOD geometry; 0 draws it at every size."""

SELECTED_DEPTH_BIAS: float = 1e-4
"""Clip-space depth by which a representation drawn over coincident surfaces is pulled towards the camera.

Large enough that the representation wins the depth test against the same
faces drawn by another representation, small enough that it does not show
through a surface in front of it.
"""

_POSITION_VC_TAG = "//VTK::PositionVC::Impl"


class ParaviewSession(Protocol):
    """The paraview.simple operations Visor uses, behind one seam so the renderer is testable without ParaView."""

    @property
    def render_window(self) -> vtkRenderWindow:
        """The view's client-side render window, which the RCA capture reads."""

    def open(self, path: str) -> PvSource:
        """Open path on pvserver."""

    def show(self, source: PvSource) -> PvRepresentation:
        """Show source in the view with scalar colouring off and scalars mapped to colours before interpolation."""

    def delete(self, source: PvSource) -> None:
        """Hide and delete source on pvserver."""

    def extract_blocks(self, source: PvSource, selectors: list[str]) -> PvSource:
        """A new ExtractBlock of source keeping the blocks at selectors."""

    def set_extracted_blocks(self, extract: PvSource, selectors: list[str]) -> None:
        """Make the blocks at selectors the ones extract keeps."""

    def draw_over_coincident_surfaces(self, rep: PvRepresentation) -> None:
        """Pull rep's depth towards the camera by SELECTED_DEPTH_BIAS, to draw it over faces another rep draws."""

    def point_count(self, source: PvSource) -> int:
        """Number of points pvserver reports for source."""

    def block_point_count(self, source: PvSource, selector: str) -> int:
        """Number of points pvserver reports for the block of source at selector."""

    def set_property(self, rep: PvRepresentation, name: str, value: object) -> None:
        """Write one representation property."""

    def clear_color(self, rep: PvRepresentation) -> None:
        """ColorBy None."""

    def new_color_map(
        self,
        component: int,
        tint_rgb: tuple[float, float, float] | None = None,
        tint_strength: float = 0.0,
    ) -> PvLookupTable:
        """A new lookup table in the VTK modes' colours, each mixed by tint_strength towards tint_rgb, mapping component, ``-1`` for magnitude, that ParaView never rescales."""

    def rescale_color_map(self, lut: PvLookupTable, lo: float, hi: float) -> None:
        """Rescale lut's transfer function to [lo, hi]."""

    def delete_color_map(self, lut: PvLookupTable) -> None:
        """Delete lut on pvserver."""

    def write_camera(self, camera: VisorCameraState) -> None:
        """Write the view camera properties and rotate about its focal point."""

    def read_camera(self) -> VisorCameraState:
        """Read the view camera properties."""

    def active_camera(self) -> vtkCamera:
        """The view's client-side camera, which the interactor moves."""

    def reset_camera(self, bounds: list[float]) -> None:
        """ResetCamera to bounds and rotate about their centre."""

    def set_center_of_rotation(self, point: list[float]) -> None:
        """Make the view's interaction rotate about point, without marking the view modified."""

    def set_background(self, rgb: tuple[float, float, float]) -> None:
        """Set the view background, ignoring the palette."""

    def set_viewport_size(self, width: int, height: int) -> None:
        """Set ViewSize."""

    def needs_update(self) -> bool:
        """True when the next render updates the view, after which the next interactive render rebuilds the LOD geometry."""

    def render(self) -> None:
        """Render(view): only ParaviewRenderer.draw_frame calls this."""

    def render_interactive(self) -> None:
        """InteractiveRender(view): ParaView renders at its interactive level of detail and image reduction."""


class PvSimpleSession:
    """ParaviewSession over paraview.simple; connects on construction."""

    def __init__(self, pvserver: PvserverAddress) -> None:
        """Connect to pvserver, create the render view, set LODThreshold and RemoteRenderThreshold 0, stop interaction from rendering and draw the client-side window offscreen; raise PvserverConnectionError naming the address.

        ``Connect`` does not raise on an unreachable server: it retries for
        its timeout and returns ``None``.  The timeout is passed explicitly so
        the failure is bounded, and ``None`` is turned into the raise.

        By default each event the interactor handles makes the view render on
        pvserver, and the end of a gesture makes a still render, none of which
        is captured.  With ``EnableRenderOnInteraction`` off, an event only
        moves the camera, and the capture's render is the frame's one render.

        Without ``--force-offscreen-rendering`` the client-side window is an
        on-screen window, which the windowing system clamps to the screen, so
        a ViewSize larger than the screen would be read back smaller and the
        captured frame would not match the canvas.
        """
        from paraview import simple

        self._simple = simple
        connection = simple.Connect(
            ds_host=pvserver.host, ds_port=pvserver.port, timeout=PVSERVER_CONNECT_TIMEOUT_S
        )
        if connection is None:
            raise PvserverConnectionError(f"Could not connect to pvserver at {pvserver}")
        self._view = simple.CreateView("RenderView")
        self._view.LODThreshold = LOD_THRESHOLD_MB
        logger.info("LODThreshold set to %s", self._view.LODThreshold)
        self._view.RemoteRenderThreshold = REMOTE_RENDER_THRESHOLD_MB
        logger.info("RemoteRenderThreshold set to %s", self._view.RemoteRenderThreshold)
        self._view.EnableRenderOnInteraction = 0
        self._render_window = self._view.GetClientSideObject().GetRenderWindow()
        self._render_window.SetOffScreenRendering(1)

    def disconnect(self) -> None:
        """Disconnect from pvserver."""
        self._simple.Disconnect()

    @property
    def render_window(self) -> vtkRenderWindow:
        """The view's client-side render window, which the RCA capture reads."""
        return self._render_window

    def open(self, path: str) -> PvSource:
        """Open path on pvserver and update it; raise VisorAddDatasetError when no reader opens it."""
        source = self._simple.OpenDataFile(path)
        if source is None:
            raise VisorAddDatasetError("pvserver found no reader for the file", input_path=path)
        source.UpdatePipeline()
        return source

    def show(self, source: PvSource) -> PvRepresentation:
        """Show source in the view with scalar colouring off and scalars mapped to colours before interpolation.

        With ``InterpolateScalarsBeforeMapping`` off, a colour map is applied
        as vertex colours rather than as a colour texture, so the number of
        distinct maps is not bounded by the GPU's texture units.
        """
        rep = self._simple.Show(source, self._view)
        rep.InterpolateScalarsBeforeMapping = 0
        self.clear_color(rep)
        return rep

    def delete(self, source: PvSource) -> None:
        """Hide and delete source on pvserver."""
        self._simple.Hide(source, self._view)
        self._simple.Delete(source)

    def extract_blocks(self, source: PvSource, selectors: list[str]) -> PvSource:
        """A new ExtractBlock of source keeping the blocks at selectors.

        The extract renames the blocks it keeps, so a selector of source
        does not address the same block in the extract.
        """
        return self._simple.ExtractBlock(Input=source, Selectors=list(selectors))

    def set_extracted_blocks(self, extract: PvSource, selectors: list[str]) -> None:
        """Make the blocks at selectors the ones extract keeps."""
        extract.Selectors = list(selectors)

    def draw_over_coincident_surfaces(self, rep: PvRepresentation) -> None:
        """Pull rep's depth towards the camera by SELECTED_DEPTH_BIAS through a vertex shader replacement.

        Only rep's shader changes, so the representation drawing the same
        faces is not rebuilt; a global coincident-topology offset would move
        both by the same amount.
        """
        rep.ShaderReplacements = self.depth_bias_replacements()
        rep.UseShaderReplacements = 1

    @staticmethod
    def depth_bias_replacements() -> str:
        """The ShaderReplacements JSON that subtracts SELECTED_DEPTH_BIAS from the clip-space depth of every vertex.

        The replacement runs before VTK's own and keeps the tag it replaces,
        so VTK still expands the tag to the vertex's clip-space position.
        """
        return json.dumps(
            [
                {
                    "type": "vertex",
                    "original": _POSITION_VC_TAG,
                    "replacement": f"{_POSITION_VC_TAG}\n  gl_Position.z -= {SELECTED_DEPTH_BIAS!r} * gl_Position.w;\n",
                    "replaceFirst": True,
                    "replaceAll": False,
                }
            ]
        )

    def point_count(self, source: PvSource) -> int:
        """Number of points pvserver reports for source."""
        return source.GetDataInformation().GetNumberOfPoints()

    def block_point_count(self, source: PvSource, selector: str) -> int:
        """Number of points pvserver reports for the block of source at selector, read from its hierarchy."""
        return source.SMProxy.GetSubsetDataInformation(0, selector, "Hierarchy").GetNumberOfPoints()

    def set_property(self, rep: PvRepresentation, name: str, value: object) -> None:
        """Write one representation property."""
        setattr(rep, name, value)

    def clear_color(self, rep: PvRepresentation) -> None:
        """ColorBy None, by clearing the colour array name.

        ``ColorBy(rep, None)`` raises when the rep is not coloured by an
        array, because it reads the association back as ``NONE``; clearing
        the name turns scalar colouring off in either state.
        """
        rep.ColorArrayName = ["POINTS", ""]

    def new_color_map(
        self,
        component: int,
        tint_rgb: tuple[float, float, float] | None = None,
        tint_strength: float = 0.0,
    ) -> PvLookupTable:
        """A new lookup table mapping component, ``-1`` for magnitude, that ParaView never rescales.

        The table is not registered under an array name, so no other
        representation coloured by the same array picks it up.  Its colours
        are those of the VTK modes' table, each mixed by tint_strength
        towards tint_rgb when one is given; ParaView's default preset is not
        used.
        """
        lut = self._simple.CreateLookupTable()
        lut.AutomaticRescaleRangeMode = "Never"
        self._write_visor_colors(lut, tint_rgb, tint_strength)
        if component == -1:
            lut.VectorMode = "Magnitude"
        else:
            lut.VectorMode = "Component"
            lut.VectorComponent = component
        return lut

    @staticmethod
    def _write_visor_colors(
        lut: PvLookupTable, tint_rgb: tuple[float, float, float] | None, tint_strength: float
    ) -> None:
        """Make lut map as the VTK modes' table does: its colours as RGB points, discretized to its size.

        Each table colour is placed at its normalised index, so the
        discretized map samples exactly that colour and indexes values as
        the VTK table does at every range.  With tint_rgb, each colour is
        first mixed by tint_strength towards it.
        """
        from vtkmodules.vtkCommonCore import vtkLookupTable

        from ansys.visor.viewer.vtk.node_pipeline import LOOKUP_TABLE_HUE_RANGE

        table = vtkLookupTable()
        table.SetHueRange(*LOOKUP_TABLE_HUE_RANGE)
        table.Build()
        count = table.GetNumberOfTableValues()
        points: list[float] = []
        for index in range(count):
            rgb = table.GetTableValue(index)[:3]
            if tint_rgb is not None:
                rgb = tuple(c + (t - c) * tint_strength for c, t in zip(rgb, tint_rgb))
            points += [index / (count - 1), *rgb]
        lut.ColorSpace = "RGB"
        lut.RGBPoints = points
        lut.NumberOfTableValues = count
        lut.Discretize = 1

    def rescale_color_map(self, lut: PvLookupTable, lo: float, hi: float) -> None:
        """Rescale lut's transfer function to [lo, hi]."""
        lut.RescaleTransferFunction(lo, hi)

    def delete_color_map(self, lut: PvLookupTable) -> None:
        """Delete lut on pvserver."""
        self._simple.Delete(lut)

    def write_camera(self, camera: VisorCameraState) -> None:
        """Write the view camera properties and rotate about its focal point; ParaView recomputes the clipping range at render."""
        view = self._view
        view.CameraPosition = list(camera.position)
        view.CameraFocalPoint = list(camera.focal_point)
        view.CameraViewUp = list(camera.view_up)
        view.CameraViewAngle = camera.view_angle
        view.CameraParallelScale = camera.parallel_scale
        view.CameraParallelProjection = 1 if camera.parallel_projection else 0
        self.set_center_of_rotation(camera.focal_point)

    def read_camera(self) -> VisorCameraState:
        """Read the view's client-side camera, which the interactor moves.

        The proxy's camera properties lag a gesture until they are
        synchronised, so the camera object is read instead.
        """
        camera = self.active_camera()
        return VisorCameraState(
            position=list(camera.GetPosition()),
            focal_point=list(camera.GetFocalPoint()),
            view_up=list(camera.GetViewUp()),
            clipping_range=list(camera.GetClippingRange()),
            parallel_projection=bool(camera.GetParallelProjection()),
            view_angle=camera.GetViewAngle(),
            parallel_scale=camera.GetParallelScale(),
        )

    def active_camera(self) -> vtkCamera:
        """The view's client-side camera, which the interactor moves."""
        return self._view.GetActiveCamera()

    def reset_camera(self, bounds: list[float]) -> None:
        """ResetCamera to bounds on the view proxy and rotate about their centre.

        ``paraview.simple.ResetCamera`` renders the view; this does not, so
        rendering stays on the capture path.  The bounds are passed as six
        arguments: a single sequence matches several overloads.

        ParaView's interaction rotates about the client-side view's centre of
        rotation, not the camera's focal point, and resetting the camera
        leaves it where it was.  Setting it to the centre of the bounds puts
        it on the focal point the reset chose.
        """
        bounds = [float(b) for b in bounds]
        self._view.ResetCamera(*bounds)
        self.set_center_of_rotation([(bounds[i] + bounds[i + 1]) / 2.0 for i in (0, 2, 4)])

    def set_center_of_rotation(self, point: list[float]) -> None:
        """Make the view's interaction rotate about point, written to the client-side view only.

        The client-side view forwards it to the interactor styles that move
        the camera.  The proxy's ``CenterOfRotation`` is never written: a write
        marks the view modified, so the next render updates the view and the
        next interactive render rebuilds the LOD geometry; and ParaView sends
        a proxy property to the view only when it is written, so the proxy's
        stale value is never sent over this one.
        """
        x, y, z = (float(c) for c in point)
        self._view.GetClientSideObject().SetCenterOfRotation(x, y, z)

    def set_background(self, rgb: tuple[float, float, float]) -> None:
        """Set the view background, ignoring the palette."""
        self._view.UseColorPaletteForBackground = 0
        self._view.Background = list(rgb)

    def set_viewport_size(self, width: int, height: int) -> None:
        """Set ViewSize."""
        self._view.ViewSize = [width, height]

    def needs_update(self) -> bool:
        """The view proxy's GetNeedsUpdate: True when the next render updates the view.

        A render that updates the view marks the LOD geometry for a rebuild,
        which the next interactive render makes.
        """
        return bool(self._view.SMProxy.GetNeedsUpdate())

    def render(self) -> None:
        """Render(view): only ParaviewRenderer.draw_frame calls this."""
        self._simple.Render(self._view)

    def render_interactive(self) -> None:
        """InteractiveRender(view): ParaView renders at its interactive level of detail and image reduction.

        Unlike ``Render``, this neither makes an interactor nor resets the
        camera on a first render; a still render has always come first.
        """
        self._view.InteractiveRender()
