"""
Server level of detail
======================

A decimated mesh per part, drawn by the SERVER renderer while the camera moves.

Each part keeps its actor and property; only the actor's mapper is swapped
between the part's full mapper and a second mapper fed from a quadric
clustering of the part's geometry filter.  Edge visibility, colour, opacity,
selection and visibility therefore follow the part with no extra code.
"""

from contextlib import contextmanager
from typing import Dict, Iterator

from vtkmodules.vtkFiltersCore import vtkQuadricClustering
from vtkmodules.vtkRenderingCore import vtkPolyDataMapper

from ansys.visor.viewer.vtk.node_pipeline import VtkNodePipeline

LOD_DIVISIONS: int = 85
"""Quadric-clustering bins per axis: ParaView's int(150 * LODResolution) + 10 at its default 0.5."""


class PartLevelOfDetail:
    """One part's decimated mesh and the mapper that draws it, fed from the part's geometry filter."""

    def __init__(self, pipe: VtkNodePipeline) -> None:
        """Connect a quadric clustering to pipe.base_algorithm and an LOD mapper to it; builds nothing."""
        self._pipe = pipe

        self.decimator = vtkQuadricClustering()
        self.decimator.SetUseInputPoints(1)
        self.decimator.SetCopyCellData(1)
        self.decimator.SetUseInternalTriangles(0)
        self.decimator.SetNumberOfDivisions(LOD_DIVISIONS, LOD_DIVISIONS, LOD_DIVISIONS)
        self.decimator.SetInputConnection(pipe.base_algorithm.GetOutputPort())

        self.lod_mapper = vtkPolyDataMapper()
        self.lod_mapper.SetInputConnection(self.decimator.GetOutputPort())

    @property
    def is_current(self) -> bool:
        """True when the decimated mesh was built after the last change to the part's input or filters."""
        base_algorithm = self._pipe.base_algorithm
        changed = max(
            base_algorithm.GetInput().GetMTime(),
            base_algorithm.GetMTime(),
            self.decimator.GetMTime(),
        )
        return self.decimator.GetOutput().GetUpdateTime() >= changed

    @property
    def is_shown(self) -> bool:
        """True while the part's actor draws the LOD mapper."""
        return self._pipe.actor.GetMapper() is self.lod_mapper

    def build(self) -> None:
        """Bring the decimated mesh up to date; a no-op when current."""
        if not self.is_current:
            self.decimator.Update()

    def show(self) -> None:
        """Mirror the full mapper onto the LOD mapper, then draw the actor with the LOD mapper."""
        self.mirror()
        self._pipe.actor.SetMapper(self.lod_mapper)

    def mirror(self) -> None:
        """ShallowCopy the full mapper, then reconnect the decimator, which the copy overwrites."""
        self.lod_mapper.ShallowCopy(self._pipe.mapper)
        self.lod_mapper.SetInputConnection(self.decimator.GetOutputPort())

    def restore(self) -> None:
        """Draw the actor with the part's full mapper."""
        self._pipe.actor.SetMapper(self._pipe.mapper)


class ServerLevelOfDetail:
    """The parts' LOD meshes, keyed by node id: shown for a camera gesture, built when idle."""

    def __init__(self) -> None:
        """Track no parts, not interactive."""
        self._parts: Dict[int, PartLevelOfDetail] = {}
        self._interactive = False

    def add(self, node_id: int, pipe: VtkNodePipeline) -> None:
        """Track a new part's LOD; builds nothing; an id already tracked is left as it is."""
        if node_id not in self._parts:
            self._parts[node_id] = PartLevelOfDetail(pipe)

    def remove(self, node_id: int) -> None:
        """Restore and stop tracking the part; an unknown id is a no-op."""
        part = self._parts.pop(node_id, None)
        if part is not None:
            part.restore()

    def part(self, node_id: int) -> PartLevelOfDetail:
        """The tracked part's LOD; KeyError for an unknown id."""
        return self._parts[node_id]

    @property
    def interactive(self) -> bool:
        """True between enter and leave."""
        return self._interactive

    @property
    def stale_count(self) -> int:
        """How many tracked parts have a LOD that is not current."""
        return sum(1 for part in self._parts.values() if not part.is_current)

    def enter(self) -> None:
        """Show every current part's LOD; a stale part stays at full detail."""
        self._interactive = True
        for part in self._parts.values():
            if part.is_current:
                part.show()

    def leave(self) -> None:
        """Restore every part to full detail."""
        self._interactive = False
        for part in self._parts.values():
            part.restore()

    def refresh(self, node_id: int) -> None:
        """Re-mirror the part when it is shown; else nothing, including for an unknown id."""
        part = self._parts.get(node_id)
        if part is not None and part.is_shown:
            part.mirror()

    @contextmanager
    def full_detail(self) -> Iterator[None]:
        """Restore every part for the block, then show again the parts that were shown."""
        shown = [part for part in self._parts.values() if part.is_shown]
        for part in shown:
            part.restore()
        try:
            yield
        finally:
            for part in shown:
                part.show()

    def build_stale(self) -> int:
        """Build every stale part's LOD; return how many were built."""
        stale = [part for part in self._parts.values() if not part.is_current]
        for part in stale:
            part.build()
        return len(stale)
