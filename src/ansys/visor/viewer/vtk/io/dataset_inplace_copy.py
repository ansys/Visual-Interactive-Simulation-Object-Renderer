"""Copy point/cell data (and points when present) between VTK datasets in place."""

from __future__ import annotations

import numpy as np
from vtkmodules.util.numpy_support import vtk_to_numpy
from vtkmodules.vtkCommonDataModel import vtkCompositeDataSet, vtkDataObject, vtkDataSet, vtkPointSet

from ansys.visor.viewer.core.visor_helpers import is_composite_dataset
from ansys.visor.viewer.core.visor_logging import VisorDefaultLogger

logger = VisorDefaultLogger(__name__)


def inplace_copy_vtk_data_object(target: vtkDataObject, source: vtkDataObject) -> None:
    """Overwrite *target* arrays and geometry from *source*, preserving VTK object identity."""
    if type(target) is not type(source):
        msg = (
            f"VTK dataset type mismatch: target is {type(target).__name__}, "
            f"source is {type(source).__name__}"
        )
        logger.error(msg)
        raise ValueError(msg)

    if is_composite_dataset(target):
        _inplace_copy_composite(target, source)  # type: ignore[arg-type]
        return

    if not isinstance(target, vtkDataSet) or not isinstance(source, vtkDataSet):
        msg = "Only vtkDataSet and vtkCompositeDataSet targets are supported."
        logger.error(msg)
        raise ValueError(msg)

    _inplace_copy_vtk_dataset(target, source)


def _inplace_copy_composite(target: vtkCompositeDataSet, source: vtkCompositeDataSet) -> None:
    if target.GetNumberOfBlocks() != source.GetNumberOfBlocks():
        raise ValueError(
            f"Composite block count mismatch: target has {target.GetNumberOfBlocks()}, "
            f"source has {source.GetNumberOfBlocks()}."
        )

    it_t = target.NewIterator()
    it_s = source.NewIterator()
    it_t.SkipEmptyNodesOn()
    it_s.SkipEmptyNodesOn()
    while not it_t.IsDoneWithTraversal() and not it_s.IsDoneWithTraversal():
        block_t = it_t.GetCurrentDataObject()
        block_s = it_s.GetCurrentDataObject()
        if block_t is None or block_s is None:
            it_t.GoToNextItem()
            it_s.GoToNextItem()
            continue
        inplace_copy_vtk_data_object(block_t, block_s)
        it_t.GoToNextItem()
        it_s.GoToNextItem()


def _inplace_copy_vtk_dataset(target: vtkDataSet, source: vtkDataSet) -> None:
    if target.GetNumberOfPoints() != source.GetNumberOfPoints():
        raise ValueError(
            f"Point count mismatch: target has {target.GetNumberOfPoints()}, "
            f"source has {source.GetNumberOfPoints()}."
        )
    if target.GetNumberOfCells() != source.GetNumberOfCells():
        raise ValueError(
            f"Cell count mismatch: target has {target.GetNumberOfCells()}, "
            f"source has {source.GetNumberOfCells()}."
        )

    if isinstance(target, vtkPointSet) and isinstance(source, vtkPointSet):
        target_points = target.GetPoints()
        source_points = source.GetPoints()
        if target_points is not None and source_points is not None:
            t_buf = vtk_to_numpy(target_points.GetData())
            s_buf = vtk_to_numpy(source_points.GetData())
            np.copyto(t_buf, s_buf, casting="unsafe")
            target_points.Modified()

    _inplace_copy_data_attributes(target.GetPointData(), source.GetPointData(), "point")
    _inplace_copy_data_attributes(target.GetCellData(), source.GetCellData(), "cell")
    target.Modified()


def _inplace_copy_data_attributes(target_data, source_data, label: str) -> None:
    for i in range(source_data.GetNumberOfArrays()):
        name = source_data.GetArrayName(i)
        if name is None:
            continue
        source_array = source_data.GetArray(name)
        target_array = target_data.GetArray(name)
        if target_array is None:
            logger.warning("Skipping %s array '%s': not present on target dataset.", label, name)
            continue
        if source_array.GetNumberOfTuples() != target_array.GetNumberOfTuples():
            raise ValueError(
                f"{label.capitalize()} array '{name}' tuple count mismatch: "
                f"target has {target_array.GetNumberOfTuples()}, "
                f"source has {source_array.GetNumberOfTuples()}."
            )
        if source_array.GetNumberOfComponents() != target_array.GetNumberOfComponents():
            raise ValueError(
                f"{label.capitalize()} array '{name}' component count mismatch."
            )
        t_buf = vtk_to_numpy(target_array)
        s_buf = vtk_to_numpy(source_array)
        np.copyto(t_buf, s_buf, casting="unsafe")
        target_array.Modified()
    target_data.Modified()