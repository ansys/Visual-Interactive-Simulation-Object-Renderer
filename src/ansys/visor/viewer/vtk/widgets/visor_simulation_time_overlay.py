"""Simulation time label drawn in the VTK viewport (included in off-screen export)."""

from vtkmodules.vtkRenderingCore import vtkTextActor


class VisorSimulationTimeOverlay:
    """Bottom-left viewport label for the active simulation time."""

    def __init__(self) -> None:
        self._actor = vtkTextActor()
        text_prop = self._actor.GetTextProperty()
        text_prop.SetFontSize(22)
        text_prop.SetColor(1.0, 1.0, 1.0)
        text_prop.ShadowOn()
        text_prop.SetFontFamilyToArial()
        coord = self._actor.GetPositionCoordinate()
        coord.SetCoordinateSystemToNormalizedViewport()
        self._actor.SetPosition(0.02, 0.04)
        self._actor.SetVisibility(False)

    def attach_to_renderer(self, renderer) -> None:
        """Add the 2D actor once to the VTK renderer."""
        # vtkOpenGLRenderer exposes AddViewProp, not AddActor2D (VTK 9.x).
        if hasattr(renderer, "AddActor2D"):
            renderer.AddActor2D(self._actor)
        else:
            renderer.AddViewProp(self._actor)

    def set_visible(self, visible: bool) -> None:
        """Show or hide the label."""
        self._actor.SetVisibility(visible)

    def set_text(self, text: str) -> None:
        """Update the displayed simulation time string."""
        self._actor.SetInput(text or "")