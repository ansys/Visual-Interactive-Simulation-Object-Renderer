"""Model for metadata for a variable on a dataset part in a Visor visualization."""

from typing import List, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_serializer

from ansys.visor.viewer.core.visor_enums import VisorVtkVariableType


class VisorVariableState(BaseModel):
    """
    Represents the state of all Visor variables, currently including the ranges
    for each individual component, and for the magnitude.

    Note: Currently the frontend aggregates global variables across all datasets and dataset parts loaded in the
     scene at a given time.  It generates the ID from three properties that, combined, form
    a unique identifier for the variable: the variable name, type (POINT/CELL), and number of components, and computes
    the ranges across all datasets/parts that contain that variable.

    ``array_name``, ``type`` and ``num_components`` are those same three identifying properties, carried
    explicitly (rather than only opaquely inside ``id``) so a consumer can act on them without parsing the
    client-built identifier.

    This is the persisted entry: the identity plus the effective ranges at save time, and VTK component
    labels when present.  The backend owns the variables as :class:`VisorVariableRecord`
    (``visor_variable_record.py``), and this model is that record's persisted projection
    (``VisorVariableRecord.to_variable_state``).  The id value is stable across sessions.
    """
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(...)
    array_name: str = Field(..., alias="arrayName")
    type: VisorVtkVariableType = Field(...)
    num_components: int = Field(..., alias="numComponents")
    magnitude_range: Tuple[float, float] | None = Field(default=None, alias="magnitudeRange")
    ranges: List[Tuple[float, float]] = Field(default_factory=list)
    component_labels: List[str] = Field(default_factory=list, alias="componentLabels")

    @field_serializer("type")
    def _serialize_type(self, value: VisorVtkVariableType) -> str:
        """Emit the wire value (e.g. "POINT"/"CELL") for both dict-mode and JSON-mode dumps."""
        return value.value
