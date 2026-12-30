"""Payload for the ``export_animation`` scene trigger."""

from pydantic import BaseModel, ConfigDict, Field


class ExportAnimationPayload(BaseModel):
    """Export a transient dataset animation to a server-side path."""

    model_config = ConfigDict(populate_by_name=True)

    dataset_id: int = Field(alias="datasetId", ge=0)
    export_path: str = Field(alias="exportPath", min_length=1)
    filename: str = Field(min_length=1)