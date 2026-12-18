"""Unit tests for VTKHDF temporal I/O."""

import os

import numpy as np
import pytest
from vtkmodules.util.numpy_support import vtk_to_numpy

from ansys.visor.viewer.vtk.io.dataset_inplace_copy import inplace_copy_vtk_data_object
from ansys.visor.viewer.vtk.io.file_to_dataset import file_to_dataset
from ansys.visor.viewer.vtk.io.vtkhdf_temporal import vtkhdf_number_of_steps

_PISTON_ROD = os.path.join(os.path.dirname(__file__), "..", "..", "..", "files", "piston_rod.vtkhdf")


@pytest.mark.skipif(not os.path.exists(_PISTON_ROD), reason="piston_rod.vtkhdf fixture missing")
def test_vtkhdf_number_of_steps_piston_rod():
    assert vtkhdf_number_of_steps(_PISTON_ROD) == 3


@pytest.mark.skipif(not os.path.exists(_PISTON_ROD), reason="piston_rod.vtkhdf fixture missing")
def test_file_to_dataset_step_reads_different_von_mises():
    step0 = file_to_dataset(_PISTON_ROD, step=0)
    step2 = file_to_dataset(_PISTON_ROD, step=2)
    a0 = vtk_to_numpy(step0.GetPointData().GetArray("vonMises"))
    a2 = vtk_to_numpy(step2.GetPointData().GetArray("vonMises"))
    assert a0.shape == a2.shape
    assert np.max(np.abs(a0 - a2)) > 0


@pytest.mark.skipif(not os.path.exists(_PISTON_ROD), reason="piston_rod.vtkhdf fixture missing")
def test_inplace_copy_updates_von_mises_without_replacing_object():
    target = file_to_dataset(_PISTON_ROD, step=0)
    source = file_to_dataset(_PISTON_ROD, step=2)
    target_id = id(target)
    before = vtk_to_numpy(target.GetPointData().GetArray("vonMises")).copy()
    inplace_copy_vtk_data_object(target, source)
    after = vtk_to_numpy(target.GetPointData().GetArray("vonMises"))
    assert id(target) == target_id
    assert np.max(np.abs(before - after)) > 0
    assert np.allclose(after, vtk_to_numpy(source.GetPointData().GetArray("vonMises")))