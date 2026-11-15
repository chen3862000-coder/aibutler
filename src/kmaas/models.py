from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


def to_camel(value: str) -> str:
    first, *rest = value.split("_")
    return first + "".join(part.capitalize() for part in rest)


class ResourceBudget(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)

    requests_cpu: str = "2"
    requests_memory: str = "4Gi"
    limits_cpu: str = "4"
    limits_memory: str = "8Gi"
    requests_storage: str = "20Gi"


class TenantMember(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)

    principal_id: str = Field(min_length=1, max_length=128)
    role: Literal["tenant-viewer", "model-developer"] = "tenant-viewer"


class ModelGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)

    name: str = Field(min_length=1, max_length=63)
    model_service_ref: str = Field(min_length=1, max_length=128)
    enabled: bool = True
    external_provider_allowed: bool = False
    max_requests_per_minute: int | None = Field(default=None, ge=1)


class TenantSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)

    display_name: str = Field(min_length=1, max_length=128)
    enabled: bool = True
    isolation_profile: Literal["shared-namespace"] = "shared-namespace"
    allowed_models: list[str] = Field(default_factory=list, max_length=100)
    allowed_principals: list[str] = Field(default_factory=list, max_length=500)
    # None means "preserve the existing grants" on update; create treats it as empty.
    model_grants: list[ModelGrant] | None = Field(default=None, max_length=100)
    members: list[TenantMember] = Field(default_factory=list, max_length=200)
    resources: ResourceBudget = Field(default_factory=ResourceBudget)
    budget_usd_monthly: float = Field(default=0, ge=0)
    tokens_per_minute: int = Field(default=0, ge=0)
    monthly_token_budget: int = Field(default=0, ge=0)
    max_pods: int = Field(default=20, ge=1, le=1000)
    max_services: int = Field(default=20, ge=1, le=500)
    max_pvcs: int = Field(default=10, ge=0, le=100)
    max_gpu: int = Field(default=0, ge=0, le=128)
    deletion_policy: Literal["retain", "delete"] = "retain"


class TenantCreate(TenantSpec):
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{1,47}$")

    @field_validator("allowed_models")
    @classmethod
    def unique_models(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("allowed_models must be unique")
        return values


class TenantUpdate(TenantSpec):
    pass


class TenantView(BaseModel):
    name: str
    namespace: str
    spec: TenantSpec
    status: dict = Field(default_factory=dict)


class ModelServiceSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)

    model_name: str = Field(min_length=1, max_length=63)
    version: str = Field(default="1", min_length=1, max_length=128)
    runtime: str = Field(min_length=1, max_length=128)
    protocol: Literal["openai-v1", "kserve-v1", "http-json-v1"]
    image: str = Field(min_length=1, max_length=512)
    port: int = Field(ge=1, le=65535)
    command: list[str] = Field(default_factory=list, max_length=32)
    args: list[str] = Field(default_factory=list, max_length=64)
    env: list[dict[str, str]] = Field(default_factory=list, max_length=32)
    resources: dict[str, Any] = Field(default_factory=dict)
    node_selector: dict[str, str] = Field(default_factory=dict)
    tolerations: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    capabilities: dict[str, Any] = Field(default_factory=dict)
    replicas: int = Field(default=1, ge=1, le=10)
    max_replicas: int = Field(default=1, ge=1, le=10)
    enabled: bool = True


def is_valid_namespace(value: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", value)) and len(value) <= 63
