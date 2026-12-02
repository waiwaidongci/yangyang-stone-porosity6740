"""Request structures for parent-stone withdrawal and slice lineage."""
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class WithdrawalInput(BaseModel):
    """Permissive on purpose: the service normalizes canonical and alias field names."""

    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    parent_stone: str | None = Field(default=None, max_length=64)
    reason: str | None = Field(default=None, max_length=600)
    dataset_id: str | None = None
    slices: list[dict[str, Any]] = Field(default_factory=list)
    slice_ids: list[str] = Field(default_factory=list)
    ids: list[str] = Field(default_factory=list)
    observation_ids: list[str] = Field(default_factory=list)
    aliases: dict[str, Any] = Field(default_factory=dict)
    renames: list[dict[str, Any]] = Field(default_factory=list)


class SliceRegistration(BaseModel):
    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    slice_key: str | None = Field(default=None, max_length=48)
    current_id: str | None = Field(default=None, max_length=48)
    id: str | None = Field(default=None, max_length=48)
    former_ids: list[str] = Field(default_factory=list)
    previous_ids: list[str] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)


class SliceRegistryInput(BaseModel):
    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    slices: list[SliceRegistration] = Field(min_length=1, max_length=500)
    reason: str | None = Field(default=None, max_length=600)
