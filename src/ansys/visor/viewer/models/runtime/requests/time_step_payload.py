"""Payload for the ``set_time_step`` scene trigger."""

from pydantic import BaseModel, ConfigDict, Field


class SetTimeStepPayload(BaseModel):
    """Select a VTKHDF time step on a loaded dataset."""

    model_config = ConfigDict(populate_by_name=True)

    dataset_id: int = Field(alias="datasetId", ge=0)
    step: int = Field(ge=0)