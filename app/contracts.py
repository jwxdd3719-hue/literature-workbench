"""Shared policies for API inputs and structured model output."""
from pydantic import BaseModel, ConfigDict


class ClosedModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Strict(ClosedModel):
    model_config = ConfigDict(strict=True)
