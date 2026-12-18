"""VTKHDF temporal (time-series) helpers."""

from __future__ import annotations

import os

from vtkmodules.vtkCommonDataModel import vtkCompositeDataSet, vtkDataObject, vtkDataSet
from vtkmodules.vtkIOHDF import vtkHDFReader

from ansys.visor.viewer.core.visor_logging import VisorDefaultLogger
from ansys.visor.viewer.vtk.io.client_dataset_normalizer import ClientDatasetNormalizer

logger = VisorDefaultLogger(__name__)


def is_vtkhdf_path(file_path: str) -> bool:
    """Return whether *file_path* has a ``.vtkhdf`` extension (case-insensitive)."""
    return os.path.splitext(os.path.basename(file_path).lower())[1] == ".vtkhdf"


def vtkhdf_number_of_steps(file_path: str) -> int:
    """Return the number of time steps in a VTKHDF file (``1`` when not temporal)."""
    if not os.path.exists(file_path):
        msg = f"file does not exist: {file_path}"
        logger.error(msg)
        raise RuntimeError(msg)

    reader = vtkHDFReader()
    reader.SetFileName(file_path)
    reader.UpdateInformation()
    try:
        return max(1, int(reader.GetNumberOfSteps()))
    finally:
        del reader


def vtkhdf_read_step(file_path: str, step: int) -> vtkDataSet | vtkCompositeDataSet:
    """Read one time step from a VTKHDF file and return an owned deep copy."""
    if not os.path.exists(file_path):
        msg = f"file does not exist: {file_path}"
        logger.error(msg)
        raise RuntimeError(msg)

    reader = vtkHDFReader()
    reader.SetFileName(file_path)
    reader.UpdateInformation()
    number_of_steps = reader.GetNumberOfSteps()
    if number_of_steps <= 0:
        reader.Update()
    else:
        if step < 0 or step >= number_of_steps:
            msg = f"time step {step} out of range [0, {number_of_steps - 1}] for file {file_path}"
            logger.error(msg)
            raise RuntimeError(msg)
        reader.SetStep(step)
        reader.Update()

    output: vtkDataSet | vtkCompositeDataSet = reader.GetOutput()
    if not isinstance(output, (vtkDataSet, vtkCompositeDataSet)):
        msg = f"VTKHDF file contains an unsupported dataset type ({type(output).__name__}): {file_path}"
        logger.error(msg)
        raise RuntimeError(msg)

    copy: vtkDataObject = output.NewInstance()
    copy.DeepCopy(output)
    del reader

    replaced = ClientDatasetNormalizer.normalize_dataset_for_client(copy)
    if replaced:
        logger.info(
            "Normalized %d array(s) of VTKHDF dataset '%s' step %s to fixed-width types for the client.",
            replaced,
            file_path,
            step,
        )
    return copy  # type: ignore[return-value]