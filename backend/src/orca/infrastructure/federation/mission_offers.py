"""Purpose: let an institution quote its own fee for a scoped sandbox mission.
Behavior: authenticate the requesting coordinator and return a signed, expiring price offer.
Refs: main_implementation plan.md P09, api design.md §13.1 and the funded mission brief. Phase: P09.
"""

from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from orca.contracts.common import Contract, Digest, UTCDateTime
from orca.infrastructure.federation.signing import b64, canonical, digest, unb64

OFFER_PATH = "/orca/sandbox/offers"


class OfferRequest(Contract):
    schema_version: Literal["orca.sandbox-quote-request.v1"] = "orca.sandbox-quote-request.v1"
    run_id: UUID
    agent_id: UUID
    plan_digest: Digest
    capability: Literal["temperature_summary_v1", "temperature_review_v1"]
    expires_at: UTCDateTime


def sign_terms(terms: dict[str, Any], private: str) -> dict[str, Any]:
    key = Ed25519PrivateKey.from_private_bytes(unb64(private))
    return {"terms": terms, "signature": b64(key.sign(canonical(terms)))}


def verified_terms(envelope: dict[str, Any], public: str) -> dict[str, Any]:
    if set(envelope) != {"terms", "signature"} or not isinstance(envelope["terms"], dict):
        raise ValueError("Invalid offer envelope")
    terms: dict[str, Any] = envelope["terms"]
    Ed25519PublicKey.from_public_bytes(unb64(public)).verify(
        unb64(envelope["signature"]), canonical(terms)
    )
    return terms


def quote(config: dict[str, Any], envelope: dict[str, Any]) -> dict[str, Any]:
    terms = verified_terms(envelope, config["coordinator"]["public_key"])
    request = OfferRequest.model_validate(terms)
    now = datetime.now(UTC)
    policy = config["sandbox_pricing"][request.capability]
    plan = config["research_plans"][request.plan_digest]
    fee = policy["fee_minor"]
    if (
        request.agent_id != UUID(config["agent_id"])
        or not now < request.expires_at <= now + timedelta(minutes=5)
        or type(fee) is not int
        or not 1 <= fee <= 10000
        or (request.capability == "temperature_review_v1" and not config.get("review_sources"))
    ):
        raise ValueError("Outside provider pricing policy")
    return sign_terms(
        {
            "schema": "orca.sandbox-offer.v1",
            "run_id": str(request.run_id),
            "plan_digest": request.plan_digest,
            "currency": "sandbox_USD",
            "agent_id": str(request.agent_id),
            "organization_id": str(UUID(plan["organization_id"])),
            "capability": request.capability,
            "fee_minor": fee,
            "expires_at": terms["expires_at"],
            "request_digest": digest(terms),
            "max_corrections": 1,
        },
        config["private_key"],
    )
