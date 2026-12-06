"""Purpose: issue and verify portable receipts for an explicitly local sandbox ledger.
Behavior: bind the full receipt to the ledger operator's Ed25519 key and sandbox domain.
Refs: main_implementation plan.md P09/P13 and the funded research mission brief. Phase: P09/P13.
"""

import argparse
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from orca.infrastructure.federation.signing import b64, canonical, digest, strict_json, unb64

DOMAIN = "orca.sandbox-ledger-receipt.v1"


def attest_receipt(receipt: dict[str, Any], private_key: Ed25519PrivateKey) -> dict[str, str]:
    signature = private_key.sign(canonical([DOMAIN, receipt["receipt_id"]]))
    return {
        "domain": DOMAIN,
        "public_key": b64(private_key.public_key().public_bytes_raw()),
        "signature": b64(signature),
    }


def verify_receipt(receipt: dict[str, Any], expected_key: str) -> str:
    """Require a separately trusted operator key. The receipt can be verified without ORCA."""
    attestation = receipt.get("ledger_attestation")
    body = {k: v for k, v in receipt.items() if k not in {"receipt_id", "ledger_attestation"}}
    receipt_id = digest(body)
    if (
        not isinstance(attestation, dict)
        or set(attestation) != {"domain", "public_key", "signature"}
        or attestation["domain"] != DOMAIN
        or attestation["public_key"] != expected_key
        or receipt.get("receipt_id") != receipt_id
        or receipt.get("status") != "confirmed"
        or receipt.get("currency") != "sandbox_USD"
    ):
        raise ValueError("Sandbox receipt, issuer or content digest differs")
    try:
        Ed25519PublicKey.from_public_bytes(unb64(expected_key)).verify(
            unb64(attestation["signature"]), canonical([DOMAIN, receipt_id])
        )
    except (ValueError, TypeError, InvalidSignature) as error:
        raise ValueError("Invalid sandbox ledger signature") from error
    return receipt_id


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipt", type=Path)
    parser.add_argument("--public-key", required=True, help="Trusted sandbox ledger public key")
    args = parser.parse_args()
    try:
        print(
            "Verified sandbox receipt",
            verify_receipt(strict_json(args.receipt.read_bytes()), args.public_key),
        )
    except (OSError, TypeError, ValueError, KeyError) as error:
        parser.exit(1, f"Receipt verification failed: {error}\n")
