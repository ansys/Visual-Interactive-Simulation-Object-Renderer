"""VTKHDF temporal (time-series) helpers."""

from __future__ import annotations

import os

from vtkmodules.vtkCommonDataModel import vtkCompositeDataSet, vtkDataObject, vtkDataSet
from vtkmodules.vtkCommonExecutionModel import vtkStreamingDemandDrivenPipeline
from vtkmodules.vtkIOHDF import vtkHDFReader

from ansys.visor.viewer.core.visor_logging import VisorDefaultLogger
from ansys.visor.viewer.vtk.io.client_dataset_normalizer import ClientDatasetNormalizer

logger = VisorDefaultLogger(__name__)


def is_vtkhdf_path(file_path: str) -> bool:
    """Return whether *file_path* has a ``.vtkhdf`` extension (case-insensitive)."""
    return os.path.splitext(os.path.basename(file_path).lower())[1] == ".vtkhdf"


def _time_value_from_reader_output(reader: vtkHDFReader) -> float:
    """Simulation time for the reader's active step after :meth:`Update`."""
    value = float(reader.GetTimeValue())
    output = reader.GetOutput()
    time_array = output.GetFieldData().GetArray("Time") if output is not None else None
    if time_array is not None and time_array.GetNumberOfTuples() > 0:
        value = float(time_array.GetTuple1(0))
    return value


def _vtkhdf_step_time_values_from_reader_information(reader: vtkHDFReader, number_of_steps: int) -> list[float] | None:
    """Read per-step simulation times populated by vtkHDFReader during ``UpdateInformation``."""
    out_info = reader.GetOutputInformation(0)
    if out_info is None:
        return None

    time_steps_key = vtkStreamingDemandDrivenPipeline.TIME_STEPS()
    if not out_info.Has(time_steps_key):
        return None

    length = out_info.Length(time_steps_key)
    if length != number_of_steps:
        logger.warning(
            "VTKHDF TIME_STEPS length %d does not match step count %d; "
            "falling back to per-step vtkHDFReader updates.",
            length,
            number_of_steps,
        )
        return None

    return [float(out_info.Get(time_steps_key, index)) for index in range(length)]


def _vtkhdf_step_time_values_via_reader(reader: vtkHDFReader, number_of_steps: int) -> list[float]:
    """Read simulation times by loading each step (slow on large files)."""
    values: list[float] = []
    for step in range(number_of_steps):
        reader.SetStep(step)
        reader.Update()
        values.append(_time_value_from_reader_output(reader))
    return values


def vtkhdf_step_time_values(file_path: str) -> list[float]:
    """Return simulation time for each VTKHDF step (length equals step count)."""
    if not os.path.exists(file_path):
        msg = f"file does not exist: {file_path}"
        logger.error(msg)
        raise RuntimeError(msg)

    reader = vtkHDFReader()
    reader.SetFileName(file_path)
    reader.UpdateInformation()
    try:
        number_of_steps = max(1, int(reader.GetNumberOfSteps()))
        values = _vtkhdf_step_time_values_from_reader_information(reader, number_of_steps)
        if values is not None:
            logger.debug(
                "Read %d VTKHDF step times from pipeline TIME_STEPS for '%s'.",
                len(values),
                file_path,
            )
            return values

        logger.info(
            "Reading VTKHDF step times via per-step vtkHDFReader updates for '%s' (%d steps).",
            file_path,
            number_of_steps,
        )
        return _vtkhdf_step_time_values_via_reader(reader, number_of_steps)
    finally:
        del reader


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