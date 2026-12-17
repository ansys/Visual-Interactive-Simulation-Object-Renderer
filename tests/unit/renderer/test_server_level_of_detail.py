"""Unit tests for PartLevelOfDetail and ServerLevelOfDetail."""

import pytest
from vtkmodules.vtkCommonCore import vtkPoints
from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData
from vtkmodules.vtkFiltersSources import vtkSphereSource

from ansys.visor.viewer.core.visor_enums import VisorVtkVariableType
from ansys.visor.viewer.renderer.server_level_of_detail import ServerLevelOfDetail
from ansys.visor.viewer.vtk.node_pipeline import VtkNodePipeline

PART_ID = 1
OTHER_PART_ID = 2


def _sphere_pipe() -> VtkNodePipeline:
    """A part pipeline over a default sphere, which carries a 3-component ``Normals`` point array."""
    src = vtkSphereSource()
    src.Update()
    return VtkNodePipeline.from_dataset(src.GetOutput())


@pytest.fixture
def pipe() -> VtkNodePipeline:
    return _sphere_pipe()


@pytest.fixture
def lod(pipe) -> ServerLevelOfDetail:
    lod = ServerLevelOfDetail()
    lod.add(PART_ID, pipe)
    return lod


def test_enter_draws_a_current_part_at_lod(pipe, lod):
    lod.build_stale()

    lod.enter()

    assert pipe.actor.GetMapper() is lod.part(PART_ID).lod_mapper


def test_leave_draws_the_full_mapper(pipe, lod):
    lod.build_stale()
    lod.enter()

    lod.leave()

    assert pipe.actor.GetMapper() is pipe.mapper


def test_enter_leaves_a_stale_part_at_full_detail(pipe, lod):
    lod.build_stale()
    pipe.base_algorithm.GetInput().GetPointData().GetArray("Normals").Modified()

    lod.enter()

    assert (lod.stale_count, pipe.actor.GetMapper() is pipe.mapper) == (1, True)


def test_enter_builds_nothing(lod):
    lod.enter()

    assert lod.part(PART_ID).is_current is False


def test_mirror_keeps_the_decimator_input_and_the_component(pipe, lod):
    pipe.set_color_variable(VisorVtkVariableType.POINT, "Normals", 2, 0.0, 1.0)
    lod.build_stale()

    lod.enter()

    part = lod.part(PART_ID)
    producer = part.lod_mapper.GetInputConnection(0, 0).GetProducer()
    assert (producer is part.decimator, part.lod_mapper.GetArrayComponent()) == (True, 2)


def test_a_vertex_only_part_keeps_its_vertices():
    points = vtkPoints()
    verts = vtkCellArray()
    for xyz in [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)]:
        verts.InsertNextCell(1)
        verts.InsertCellPoint(points.InsertNextPoint(*xyz))
    dataset = vtkPolyData()
    dataset.SetPoints(points)
    dataset.SetVerts(verts)
    lod = ServerLevelOfDetail()
    lod.add(PART_ID, VtkNodePipeline.from_dataset(dataset))

    lod.build_stale()

    assert lod.part(PART_ID).decimator.GetOutput().GetNumberOfVerts() == 3


def test_full_detail_restores_inside_and_reshows_only_shown_parts(pipe, lod):
    stale_pipe = _sphere_pipe()
    lod.build_stale()
    lod.add(OTHER_PART_ID, stale_pipe)
    lod.enter()

    with lod.full_detail():
        inside = (pipe.actor.GetMapper() is pipe.mapper, stale_pipe.actor.GetMapper() is stale_pipe.mapper)

    after = (
        pipe.actor.GetMapper() is lod.part(PART_ID).lod_mapper,
        stale_pipe.actor.GetMapper() is stale_pipe.mapper,
    )
    assert (inside, after) == ((True, True), (True, True))
