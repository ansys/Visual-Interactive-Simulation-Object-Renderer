"""Info for a Visor dataset."""

from pydantic import BaseModel, Field


class VisorDatasetInfo(BaseModel):
    """
    Info for a Visor dataset.
    """
    id: int = Field(...)
    name: str = Field(...)
    unit: str = Field(...)
    file_path: str | None = None
    metadata_path: str | None = None
    time_step_count: int | None = Field(
        default=None,
        description="Number of VTKHDF time steps when the dataset is temporal.",
    )
    time_step_index: int | None = Field(
        default=None,
        description="Active VTKHDF time step index (0-based) when the dataset is temporal.",
    )

