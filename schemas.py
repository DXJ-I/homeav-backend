"""Typed response envelopes shared by HomeAV API routes."""
from __future__ import annotations
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field


class StrictResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProviderStatus(StrictResponse):
    name: Literal["jellyfin", "navidrome", "seerr", "audiomuse"]
    status: Literal["connected", "not_configured", "error"]
    message: str


class ProviderConnectionsResponse(StrictResponse):
    providers: list[ProviderStatus]


class MediaPage(StrictResponse):
    # Media fields vary by provider; the stable pagination envelope is strictly validated.
    items: list[dict[str, Any]] = Field(default_factory=list)
    total: int = Field(ge=0)
    start_index: int = Field(ge=0)
