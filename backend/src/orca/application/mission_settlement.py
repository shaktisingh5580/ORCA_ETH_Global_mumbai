"""Purpose: reserve sandbox mission funds and settle signed institutional contributions.
Behavior: serialize mandates, evidence, receipts and balanced transfers in a local SQLite ledger.
Refs: main_implementation plan.md P05/P09/P13 and the ORCA product vision, funded missions.
Phase: P09/P13 extension. The local operator controls this sandbox. No external payment rail.
"""

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from orca.application.federation import SignedResearchGrant, verify_grant
from orca.infrastructure.federation.research_a2a_client import verified_artifact
from orca.infrastructure.federation.settlement_receipt import attest_receipt
from orca.infrastructure.federation.signing import b64, digest, unb64

CURRENCY = "sandbox_USD"
ROLES = {"analyst": "temperature_summary_v1", "reviewer": "temperature_review_v1"}
MAX_BALANCE = 100_000_000
DAILY_RESERVATION_LIMIT_MINOR = 100_000


def _amount(value: int, maximum: int, *, zero: bool = False) -> int:
    if type(value) is not int or not (0 if zero else 1) <= value <= maximum:
        raise ValueError("Amount must be an integer within the sandbox mandate")
    return value


def _text(value: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 160 or not value.isprintable():
        raise ValueError("Expected a bounded, printable identifier")
    return value


def _key(record: dict[str, Any]) -> dict[str, str]:
    raw = unb64(_text(record["public_key"]))
    if len(raw) != 32:
        raise ValueError("Expected an Ed25519 verification key")
    return {"public_key": b64(raw), "key_id": _text(record["key_id"])}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _balance(db: sqlite3.Connection, account: str) -> int:
    return int(
        db.execute(
            """SELECT COALESCE((SELECT SUM(amount) FROM sandbox_transfers WHERE credit=?),0)
                - COALESCE((SELECT SUM(amount) FROM sandbox_transfers WHERE debit=?),0)""",
            (account, account),
        ).fetchone()[0]
    )


def _transfer(
    db: sqlite3.Connection,
    reference: str,
    run_id: str | None,
    kind: str,
    debit: str,
    credit: str,
    amount: int,
) -> None:
    if amount:
        db.execute(
            "INSERT INTO sandbox_transfers VALUES(?,?,?,?,?,?,?)",
            (reference, run_id, kind, debit, credit, amount, _now()),
        )


def _verified_contributions(terms: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    """Trust only pre-authorized keys. An exported report's key ring is informational."""
    coordinator = terms["coordinator"]
    if report.get("run_id") != terms["run_id"]:
        raise ValueError("Evidence belongs to another mission")
    offers = {p["agent_id"]: p for p in terms["providers"]}
    contributions = {}
    grants = {}
    bodies = {}
    for role, capability in ROLES.items():
        signed = SignedResearchGrant.model_validate(report[role + "_grant"])
        grant = verify_grant(signed, coordinator["public_key"], coordinator["key_id"])
        provider = offers.get(str(grant.audience_agent_id))
        if (
            not provider
            or provider["role"] != role
            or str(grant.organization_id) != provider["organization_id"]
            or str(grant.run_id) != terms["run_id"]
            or grant.capability_id != capability
            or grant.approved_plan_digest != terms["plan_digest"]
            or grant.method_id != "arithmetic_mean/1.0"
            or grant.max_cost_usd * 100 < provider["fee_minor"]
            or (
                terms.get("agreement_version") == 2
                and (
                    grant.agreement_digest != digest(terms)
                    or grant.offer_digest != provider["offer_digest"]
                    or grant.max_cost_usd * 100 != provider["fee_minor"]
                )
            )
        ):
            raise ValueError("Contribution outside the authorized plan, counterparty or fee")
        envelope = report[role + "_artifact"]
        payload = envelope["payload"]
        response = verified_artifact(
            {
                "result": {
                    "kind": "task",
                    "id": payload["a2a_task_id"],
                    "contextId": payload["a2a_context_id"],
                    "status": {"state": "completed"},
                    "artifacts": [{"parts": [{"kind": "data", "data": envelope}]}],
                }
            },
            signed,
            provider,
        )
        grants[role] = signed
        bodies[role] = response["artifact"]["result"]
        contributions[role] = {
            "role": role,
            "provider_id": provider["agent_id"],
            "provider_name": provider["name"],
            "organization_id": provider["organization_id"],
            "gross_minor": provider["fee_minor"],
            "task_id": str(grant.task_id),
            "grant_digest": signed.grant_digest,
            "artifact_digest": response["artifact_digest"],
        }
    analyst, reviewer = grants["analyst"].grant, grants["reviewer"].grant
    verdict = bodies["reviewer"]
    if (
        analyst.project_id != reviewer.project_id
        or analyst.dataset_ids != reviewer.dataset_ids
        or analyst.task_id == reviewer.task_id
        or analyst.review_of is not None
        or reviewer.review_of != contributions["analyst"]["artifact_digest"]
        or verdict["grant_digest"] != grants["analyst"].grant_digest
        or verdict != report.get("verdict")
        or "mean_celsius" not in bodies["analyst"]
    ):
        raise ValueError("Signed review does not reference the delivered contribution")
    # Check internal consistency before honoring the reviewer's decision. The independent
    # reviewer retains the raw observations; its input digest and count are signed.
    summary = bodies["analyst"]
    recomputed = Decimal(verdict["recomputed_mean_celsius"])
    reported = Decimal(str(summary["mean_celsius"]))
    if not recomputed.is_finite() or not -10_000 < recomputed < 10_000:
        raise ValueError("Review contains an invalid temperature")
    with localcontext() as context:
        context.prec = 80
        difference = abs(recomputed - reported)
    matched = (
        summary["count"] == verdict["count"]
        and summary["input_digest"] == verdict["input_digest"]
        and difference <= Decimal(verdict["comparison_tolerance_celsius"])
    )
    if (
        difference != Decimal(verdict["absolute_difference_celsius"])
        or (verdict["verdict"] == "matched") != matched
    ):
        raise ValueError("Signed review contradicts its comparison evidence")
    return {"verdict": verdict["verdict"], "contributions": contributions}


class SandboxMissionLedger:
    """An explicitly funded, local simulation of a settlement rail using integer USD cents."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sandbox_missions(
                    run_id TEXT PRIMARY KEY, terms TEXT NOT NULL, state TEXT NOT NULL,
                    evidence_digest TEXT, opened_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sandbox_transfers(
                    reference TEXT PRIMARY KEY, run_id TEXT, kind TEXT NOT NULL, debit TEXT NOT NULL,
                    credit TEXT NOT NULL, amount INTEGER NOT NULL CHECK(amount>0), at TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS sandbox_debits ON sandbox_transfers(debit);
                CREATE INDEX IF NOT EXISTS sandbox_credits ON sandbox_transfers(credit);
                CREATE INDEX IF NOT EXISTS sandbox_transfers_run ON sandbox_transfers(run_id);
                CREATE TABLE IF NOT EXISTS sandbox_receipts(
                    run_id TEXT NOT NULL, role TEXT NOT NULL, receipt_id TEXT NOT NULL UNIQUE,
                    data TEXT NOT NULL, PRIMARY KEY(run_id,role));
                CREATE TABLE IF NOT EXISTS sandbox_evidence(
                    run_id TEXT NOT NULL, evidence_digest TEXT NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY(run_id,evidence_digest));
                CREATE TABLE IF NOT EXISTS sandbox_issuer(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), private_key BLOB NOT NULL);
            """)
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM sandbox_issuer").fetchone() is None:
                key = Ed25519PrivateKey.generate()
                db.execute("INSERT INTO sandbox_issuer VALUES(1,?)", (key.private_bytes_raw(),))
            db.commit()

    @staticmethod
    def _issuer(db: sqlite3.Connection) -> Ed25519PrivateKey:
        raw = db.execute("SELECT private_key FROM sandbox_issuer WHERE singleton=1").fetchone()[0]
        return Ed25519PrivateKey.from_private_bytes(raw)

    def public_key(self) -> str:
        with self._transaction(write=False) as db:
            return b64(self._issuer(db).public_key().public_bytes_raw())

    @contextmanager
    def _transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def fund_sponsor(self, sponsor: str, amount_minor: int, *, reference: str) -> int:
        """Apply one operator-issued sandbox allocation; reusing its reference cannot mint twice."""
        account = "institution/" + _text(sponsor)
        amount = _amount(amount_minor, MAX_BALANCE)
        allocation = "allocation/" + digest([account, _text(reference)])
        with self._transaction() as db:
            previous = db.execute(
                "SELECT amount FROM sandbox_transfers WHERE reference=?", (allocation,)
            ).fetchone()
            if previous is None:
                if _balance(db, account) + amount > MAX_BALANCE:
                    raise ValueError("Sandbox balance limit exceeded")
                _transfer(db, allocation, None, "allocation", "sandbox/issuer", account, amount)
            elif previous[0] != amount:
                raise ValueError("Allocation reference already binds a different amount")
            return _balance(db, account)

    def propose(
        self,
        run_id: str,
        *,
        sponsor: str,
        budget_minor: int,
        plan_digest: str,
        coordinator: dict[str, Any],
        providers: list[dict[str, Any]],
        commission_bps: int = 500,
    ) -> dict[str, Any]:
        run_id = str(UUID(run_id))
        sponsor = _text(sponsor)
        budget = _amount(budget_minor, MAX_BALANCE)
        _amount(commission_bps, 10_000, zero=True)
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", plan_digest) or not 2 <= len(providers) <= 50:
            raise ValueError("Invalid plan or provider roster")
        pin = _key(coordinator)
        seen_keys = {pin["public_key"]}
        ids: set[str] = set()
        organizations: dict[str, str] = {}
        offers: list[dict[str, Any]] = []
        for p in providers:
            key = _key(p)
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", p.get("offer_digest", "")):
                raise ValueError("Missing the verified provider offer digest")
            agent_id, org = str(UUID(p["agent_id"])), str(UUID(p["organization_id"]))
            role = p["role"]
            if (
                role not in ROLES
                or agent_id in ids
                or key["public_key"] in seen_keys
                or sponsor in (org, agent_id)
                or organizations.get(org, role) != role
            ):
                raise ValueError("Mission needs distinct arms-length institutional contributors")
            ids.add(agent_id)
            seen_keys.add(key["public_key"])
            organizations[org] = role
            offers.append(
                dict(
                    key,
                    agent_id=agent_id,
                    organization_id=org,
                    role=role,
                    name=_text(p["name"]),
                    fee_minor=_amount(p["fee_minor"], 10_000, zero=True),
                    offer_digest=p["offer_digest"],
                )
            )
        if set(organizations.values()) != set(ROLES):
            raise ValueError("Mission requires an analyst and a separate reviewer")
        ceiling = sum(max(p["fee_minor"] for p in offers if p["role"] == role) for role in ROLES)
        if ceiling > budget:
            raise ValueError("Quoted fees exceed the authorized mission budget")
        terms = {
            "agreement_version": 2,
            "run_id": run_id,
            "sponsor": sponsor,
            "budget_minor": budget,
            "plan_digest": plan_digest,
            "commission_bps": commission_bps,
            "coordinator": pin,
            "providers": sorted(offers, key=lambda p: p["agent_id"]),
        }
        with self._transaction() as db:
            row = db.execute(
                "SELECT terms FROM sandbox_missions WHERE run_id=?", (run_id,)
            ).fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO sandbox_missions VALUES(?,?,'proposed',NULL,?)",
                    (run_id, json.dumps(terms, sort_keys=True), _now()),
                )
            elif json.loads(row[0]) != terms:
                raise ValueError("Mission already has different financial terms")
            return self._snapshot(db, run_id)

    @staticmethod
    def _mission(db: sqlite3.Connection, run_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM sandbox_missions WHERE run_id=?", (run_id,)).fetchone()
        if not isinstance(row, sqlite3.Row):
            raise KeyError("Unknown sandbox mission")
        return row

    def _transition(self, run_id: str, target: str, allowed: set[str]) -> dict[str, Any]:
        with self._transaction() as db:
            mission = self._mission(db, run_id)
            if mission["state"] == target:
                return self._snapshot(db, run_id)
            if mission["state"] not in allowed:
                raise ValueError(f"Cannot enter {target} from {mission['state']}")
            terms = json.loads(mission["terms"])
            sponsor, escrow = "institution/" + terms["sponsor"], "reserve/" + run_id
            if target == "reserved":
                budget = terms["budget_minor"]
                if _balance(db, sponsor) < budget:
                    raise ValueError("Insufficient available sandbox funds")
                reserved_today = db.execute(
                    "SELECT COALESCE(SUM(amount),0) FROM sandbox_transfers WHERE debit=? "
                    "AND kind='reserve' AND at>=?",
                    (sponsor, datetime.now(UTC).date().isoformat()),
                ).fetchone()[0]
                if reserved_today + budget > DAILY_RESERVATION_LIMIT_MINOR:
                    raise ValueError("Sponsor's daily sandbox reservation limit exceeded")
                _transfer(db, "reserve/" + run_id, run_id, "reserve", sponsor, escrow, budget)
            elif target in ("cancelled", "rejected"):
                _transfer(
                    db,
                    target + "/" + run_id,
                    run_id,
                    "refund",
                    escrow,
                    sponsor,
                    _balance(db, escrow),
                )
            db.execute("UPDATE sandbox_missions SET state=? WHERE run_id=?", (target, run_id))
            return self._snapshot(db, run_id)

    def reserve(self, run_id: str) -> dict[str, Any]:
        return self._transition(run_id, "reserved", {"proposed"})

    def start(self, run_id: str) -> dict[str, Any]:
        return self._transition(run_id, "executing", {"reserved"})

    def hold(self, run_id: str) -> dict[str, Any]:
        return self._transition(run_id, "reconciliation_required", {"executing"})

    def cancel(self, run_id: str) -> dict[str, Any]:
        return self._transition(run_id, "cancelled", {"proposed", "reserved"})

    def reject(self, run_id: str) -> dict[str, Any]:
        """Explicit operator resolution of a signed challenge; keep the reviewer's earnings."""
        return self._transition(run_id, "rejected", {"challenged"})

    def settle(self, run_id: str, report: dict[str, Any]) -> dict[str, Any]:
        with self._transaction() as db:
            mission = self._mission(db, run_id)
            terms = json.loads(mission["terms"])
            proof = _verified_contributions(terms, report)
            fingerprint = digest(proof)
            if db.execute(
                "SELECT 1 FROM sandbox_evidence WHERE run_id=? AND evidence_digest=?",
                (run_id, fingerprint),
            ).fetchone():
                return self._snapshot(db, run_id)
            if mission["state"] not in ("executing", "reconciliation_required", "challenged"):
                raise ValueError("Mission has no open reservation eligible for settlement")
            contributions = proof["contributions"]
            if mission["state"] == "challenged":
                earlier = db.execute(
                    "SELECT data FROM sandbox_evidence WHERE run_id=? AND evidence_digest=?",
                    (run_id, mission["evidence_digest"]),
                ).fetchone()
                previous = json.loads(earlier[0])["proof"]["contributions"]
                if any(
                    previous[r]["provider_id"] != contributions[r]["provider_id"] for r in ROLES
                ):
                    raise ValueError("A correction requires the original contracted providers")
            compact_report = {
                k: report[k]
                for k in (
                    "analyst_grant",
                    "analyst_artifact",
                    "reviewer_grant",
                    "reviewer_artifact",
                )
            }
            db.execute(
                "INSERT INTO sandbox_evidence VALUES(?,?,?)",
                (run_id, fingerprint, json.dumps({"proof": proof, "signed": compact_report})),
            )
            matched = proof["verdict"] == "matched"
            ledger_state = "settled" if matched else "challenged"
            escrow = "reserve/" + run_id
            review_digest = contributions["reviewer"]["artifact_digest"]
            for role in ("reviewer", "analyst") if matched else ("reviewer",):
                if db.execute(
                    "SELECT 1 FROM sandbox_receipts WHERE run_id=? AND role=?", (run_id, role)
                ).fetchone():
                    continue
                item = contributions[role]
                gross = item["gross_minor"]
                fee = gross * terms["commission_bps"] // 10_000
                if gross > _balance(db, escrow):
                    raise ValueError("Contribution exceeds remaining reserve")
                receipt = {
                    **item,
                    "run_id": run_id,
                    "currency": CURRENCY,
                    "status": "confirmed",
                    "review_digest": review_digest,
                    "verdict": proof["verdict"],
                    "commission_minor": fee,
                    "net_minor": gross - fee,
                    "terms_digest": digest(terms),
                    "confirmed_at": _now(),
                }
                receipt_id = digest(receipt)
                receipt["receipt_id"] = receipt_id
                receipt["ledger_attestation"] = attest_receipt(receipt, self._issuer(db))
                db.execute(
                    "INSERT INTO sandbox_receipts VALUES(?,?,?,?)",
                    (run_id, role, receipt_id, json.dumps(receipt)),
                )
                _transfer(
                    db,
                    receipt_id + "/net",
                    run_id,
                    "payout",
                    escrow,
                    "institution/" + item["organization_id"],
                    gross - fee,
                )
                _transfer(
                    db, receipt_id + "/fee", run_id, "commission", escrow, "sandbox/platform", fee
                )
            hold = 0 if matched else contributions["analyst"]["gross_minor"]
            surplus = _balance(db, escrow) - hold
            if surplus < 0:
                raise ValueError("Insufficient reserve for challenged contribution")
            _transfer(
                db,
                "unused/" + fingerprint,
                run_id,
                "refund",
                escrow,
                "institution/" + terms["sponsor"],
                surplus,
            )
            db.execute(
                "UPDATE sandbox_missions SET state=?,evidence_digest=? WHERE run_id=?",
                (ledger_state, fingerprint, run_id),
            )
            return self._snapshot(db, run_id)

    def _snapshot(self, db: sqlite3.Connection, run_id: str) -> dict[str, Any]:
        mission = self._mission(db, run_id)
        terms = json.loads(mission["terms"])
        totals = dict(
            db.execute(
                "SELECT kind,SUM(amount) FROM sandbox_transfers WHERE run_id=? GROUP BY kind",
                (run_id,),
            ).fetchall()
        )
        receipts = [
            json.loads(r[0])
            for r in db.execute(
                "SELECT data FROM sandbox_receipts WHERE run_id=? ORDER BY role", (run_id,)
            )
        ]
        net, fee, refund = (totals.get(k, 0) for k in ("payout", "commission", "refund"))
        funded = totals.get("reserve", 0)
        reserved = _balance(db, "reserve/" + run_id)
        return {
            "run_id": run_id,
            "state": mission["state"],
            "currency": CURRENCY,
            "sponsor": terms["sponsor"],
            "budget_minor": terms["budget_minor"],
            "funded_minor": funded,
            "reserved_minor": reserved,
            "provider_net_minor": net,
            "commission_minor": fee,
            "refund_minor": refund,
            "commission_bps": terms["commission_bps"],
            "terms_digest": digest(terms),
            "evidence_digest": mission["evidence_digest"],
            "reconciled": funded == reserved + net + fee + refund,
            "receipts": receipts,
        }

    def get(self, run_id: str) -> dict[str, Any]:
        with self._transaction(write=False) as db:
            return self._snapshot(db, run_id)

    def economy(self) -> dict[str, Any]:
        """Aggregate the local sandbox book from committed receipts and transfers only."""
        with self._transaction(write=False) as db:
            receipts = [
                json.loads(r[0])
                for r in db.execute("SELECT data FROM sandbox_receipts ORDER BY rowid")
            ]
            institutions: dict[str, dict[str, Any]] = {}
            for receipt in receipts:
                org = receipt["organization_id"]
                row = institutions.setdefault(
                    org,
                    {
                        "organization_id": org,
                        "provider_name": receipt["provider_name"],
                        "paid_tasks": 0,
                        "earned_minor": 0,
                    },
                )
                row["paid_tasks"] += int(receipt["gross_minor"] > 0)
                row["earned_minor"] += receipt["net_minor"]
            summaries = [
                self._snapshot(db, row[0])
                for row in db.execute("SELECT run_id FROM sandbox_missions ORDER BY opened_at DESC")
            ]
            return {
                "currency": CURRENCY,
                "institutions": list(institutions.values()),
                "missions": len(summaries),
                "funded_missions": sum(s["funded_minor"] > 0 for s in summaries),
                "settlement_volume_minor": sum(r["gross_minor"] for r in receipts),
                "commission_minor": sum(r["commission_minor"] for r in receipts),
                "reserved_minor": sum(s["reserved_minor"] for s in summaries),
                "refund_minor": sum(s["refund_minor"] for s in summaries),
            }
