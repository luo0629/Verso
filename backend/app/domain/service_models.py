"""Deployment-owned exact model declarations."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.domain.agent_model import AgentModelCapabilities


class ImagePromptPolicy(BaseModel):
    """Character budgets and request fields supported by an exact image route."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    supports_negative_prompt: bool = False
    max_prompt_length: int | None = Field(default=None, ge=16)
    max_negative_prompt_length: int | None = Field(default=None, ge=1)


DEFAULT_IMAGE_PROMPT = ImagePromptPolicy()


class ServiceModelPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["text", "image", "video", "speech"]
    supplier: str = Field(min_length=1, max_length=40)
    base_url: str = Field(min_length=1, max_length=500)
    model: str = Field(min_length=1, max_length=160)
    protocol: str = Field(min_length=1, max_length=40)
    agent_capabilities: AgentModelCapabilities | None = None
    image_probe_references: int = Field(default=1, strict=True, ge=1, le=3)
    image_prompt: ImagePromptPolicy = DEFAULT_IMAGE_PROMPT


def matching_policy(
    policies: list[ServiceModelPolicy], configuration: dict
) -> ServiceModelPolicy | None:
    return next(
        (
            policy
            for policy in policies
            if all(
                (
                    getattr(policy, field).rstrip("/")
                    if field == "base_url"
                    else getattr(policy, field)
                )
                == (
                    str(configuration.get(field, "")).rstrip("/")
                    if field == "base_url"
                    else configuration.get(field)
                )
                for field in ("kind", "supplier", "base_url", "model", "protocol")
            )
        ),
        None,
    )
