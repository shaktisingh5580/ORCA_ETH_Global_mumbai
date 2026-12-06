"""Purpose: expose bounded P09 remote research intent and transport status contracts.
Behavior: distinguish verified transport artifacts from scientific acceptance and remote cancellation.
Refs: main_implementation plan.md P09.3 and P13.2; api design.md §§3.6,17.1. Phase: P09/P13.
"""

from typing import Any, Literal
from uuid import UUID

from pydantic import Field, FiniteFloat

from orca.contracts.common import Contract, Digest, Money, UTCDateTime


class ProviderTemperatureSummary(Contract):
    method: Literal["arithmetic_mean/1.0"]
    count: int = Field(strict=True, ge=2, le=1000)
    mean_celsius: FiniteFloat = Field(strict=True)
    input_digest: Digest
    source_mode: Literal["operator_approved_values"]
    scientific_scope: Literal["supplied_values_only"]


class ObservationToolReceipt(Contract):
    tool: Literal["orca.observations.read"]
    transport: Literal["stdio"]
    protocol_version: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    grant_digest: Digest
    result_digest: Digest


class ProviderSummaryReview(Contract):
    verdict: Literal["matched", "challenged"]
    artifact_digest: Digest
    grant_digest: Digest
    input_digest: Digest
    recomputed_mean_celsius: str = Field(
        pattern=r"^-?[0-9]+(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]+)?$", max_length=192
    )
    absolute_difference_celsius: str = Field(
        pattern=r"^[0-9]+(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]+)?$", max_length=192
    )
    comparison_tolerance_celsius: Literal["1E-9"]
    count: int = Field(strict=True, ge=2, le=1000)


class CreateRemoteDispatch(Contract):
    allow_fallback: bool = False
    agent_id: UUID
    capability_id: str = Field(min_length=1, max_length=100)
    method_id: str = Field(min_length=1, max_length=120)
    budget_usd: Money
    endpoint: str | None = Field(default=None, max_length=500)
    fallback_from: UUID | None = None


class RemoteDispatchSummary(Contract):
    id: UUID
    run_id: UUID
    agent_id: UUID
    capability_id: str
    method_id: str
    state: Literal[
        "queued", "leased", "completed", "failed", "cancelled", "reconciliation_required"
    ]
    created_at: UTCDateTime
    updated_at: UTCDateTime


class RemoteDispatchView(RemoteDispatchSummary):
    binding_version: UUID
    plan_digest: Digest
    dataset_ids: list[UUID]
    budget_usd: Money
    generation: int
    grant_digest: Digest | None
    result_digest: Digest | None
    verified_response: dict[str, Any] | None
    error_code: str | None
    scientific_acceptance: Literal["not_evaluated"] = "not_evaluated"
    remote_cancellation_confirmed: bool = False
    endpoint: str | None = None
    fallback_from: UUID | None = None


class RemoteDispatchEvent(Contract):
    sequence: int
    kind: str
    run_id: UUID
    agent_id: UUID
    binding_version: UUID
    generation: int
    state: str
    grant_digest: Digest | None
    result_digest: Digest | None
    remote_task_id: str | None
    remote_context_id: str | None
    error_code: str | None
    remote_cancellation_confirmed: bool
    observed_at: UTCDateTime


class RemoteDispatchHistory(Contract):
    items: list[RemoteDispatchEvent]
    next_after: int | None
