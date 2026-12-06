"""Purpose: provide P05's PostgreSQL-backed run queue, leases, fencing and reservations.
Behavior: atomically enqueue approved runs, reserve plan budget and reject stale worker completion.
Refs: main_implementation plan.md P05.2/P08.1; api design.md §§5.1, 18.1; Phase: P05/P08.
"""

import json
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from orca.application.projects import IdempotencyConflict
from orca.contracts.research_plans import TypedPlan
from orca.contracts.science_evidence import ScienceEvidenceManifest
from orca.infrastructure.events.postgres_outbox import PostgresRunEvents
from orca.science.manifests import verify_manifest
from orca.science.registry import METHOD_REGISTRY, MethodRegistry

_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
MAX_ORGANIZATION_RUNS_PER_MINUTE = 10


class RunRateLimitExceeded(Exception):
    """The tenant has reached its durable rolling run-start limit."""


@dataclass(frozen=True, slots=True)
class EnqueuedRun:
    """Validated internal enqueue request; authorization belongs to the calling application service."""

    investigation_id: UUID
    plan_id: UUID
    approved_digest: str
    plan_budget: Decimal
    execution_budget: Decimal
    request_digest: str
    idempotency_key: str
    actor: str
    payload: dict[str, object]


@dataclass(frozen=True, slots=True)
class QueueReceipt:
    run_id: UUID
    job_id: UUID
    reservation_id: UUID
    state: str


@dataclass(frozen=True, slots=True)
class ClaimedJob:
    job_id: UUID
    run_id: UUID
    attempt_id: UUID
    lease_token: UUID
    generation: int
    payload: dict[str, Any]


class PostgresQueue:
    """Tenant-bound queue; every mutation must execute inside one TenantUnitOfWork."""

    def __init__(self, session: Session, tenant: UUID, project: UUID):
        self.session, self.tenant, self.project = session, tenant, project

    def _release_reservation(self, run_id: UUID) -> None:
        """Return reserved budget exactly once in the enclosing transaction."""
        released = (
            self.session.execute(
                text("""UPDATE research.run_budget_reservations SET state='released',
              updated_at=clock_timestamp() WHERE tenant_id=:tenant AND project_id=:project
              AND run_id=:run AND state='reserved' RETURNING plan_id,amount"""),
                {"tenant": self.tenant, "project": self.project, "run": run_id},
            )
            .mappings()
            .one_or_none()
        )
        if released is not None:
            self.session.execute(
                text("""UPDATE research.plan_budget_ledgers
                  SET reserved_amount=reserved_amount-:amount,updated_at=clock_timestamp()
                  WHERE tenant_id=:tenant AND project_id=:project AND plan_id=:plan"""),
                {
                    "tenant": self.tenant,
                    "project": self.project,
                    "plan": released["plan_id"],
                    "amount": released["amount"],
                },
            )

    def enqueue_run(self, command: EnqueuedRun) -> QueueReceipt:
        """Insert run, reservation, queue record and outbox notification atomically."""
        if not 1 <= len(command.idempotency_key) <= 128:
            raise ValueError("invalid idempotency key")
        if command.execution_budget <= 0 or command.plan_budget <= 0:
            raise ValueError("execution and plan budgets must be positive")
        if command.execution_budget > command.plan_budget:
            raise ValueError("execution budget exceeds approved plan budget")
        if not command.approved_digest.startswith("sha256:") or len(command.approved_digest) != 71:
            raise ValueError("approved digest is invalid")

        # Serialize the idempotency lookup and admission under the same tenant lock.
        # Replays must see the committed receipt before quota can reject a new run.
        self.session.execute(
            text("SELECT id FROM iam.organizations WHERE tenant_id=:tenant FOR UPDATE"),
            {"tenant": self.tenant},
        ).scalar_one()
        existing = (
            self.session.execute(
                text("""SELECT id,request_digest,reservation_id FROM research.compute_runs
                  WHERE tenant_id=:tenant AND project_id=:project AND investigation_id=:investigation
                    AND idempotency_key=:key"""),
                {
                    "tenant": self.tenant,
                    "project": self.project,
                    "investigation": command.investigation_id,
                    "key": command.idempotency_key,
                },
            )
            .mappings()
            .one_or_none()
        )
        if existing is not None:
            if existing["request_digest"] != command.request_digest:
                raise IdempotencyConflict()
            job = (
                self.session.execute(
                    text(
                        "SELECT id,state FROM research.job_queue WHERE tenant_id=:tenant AND run_id=:run"
                    ),
                    {"tenant": self.tenant, "run": existing["id"]},
                )
                .mappings()
                .one()
            )
            return QueueReceipt(existing["id"], job["id"], existing["reservation_id"], job["state"])

        approved = self.session.execute(
            text("""SELECT 1 FROM research.plan_approvals
              WHERE tenant_id=:tenant AND project_id=:project AND investigation_id=:investigation
                AND plan_id=:plan AND plan_digest=:digest"""),
            {
                "tenant": self.tenant,
                "project": self.project,
                "investigation": command.investigation_id,
                "plan": command.plan_id,
                "digest": command.approved_digest,
            },
        ).scalar_one_or_none()
        if approved is None:
            raise ValueError("exact approved plan digest is required before enqueue")

        run_limit = self.session.execute(
            text("""SELECT coalesce((SELECT max_runs_per_minute FROM iam.organization_run_quotas
              WHERE tenant_id=:tenant),:default_limit)"""),
            {"tenant": self.tenant, "default_limit": MAX_ORGANIZATION_RUNS_PER_MINUTE},
        ).scalar_one()
        recent_runs = self.session.execute(
            text("""SELECT count(*) FROM research.compute_runs
              WHERE tenant_id=:tenant AND created_at>=clock_timestamp()-interval '60 seconds'"""),
            {"tenant": self.tenant},
        ).scalar_one()
        if recent_runs >= run_limit:
            raise RunRateLimitExceeded()

        run_id, reservation_id, job_id = uuid4(), uuid4(), uuid4()
        self.session.execute(
            text("""INSERT INTO research.compute_runs
              (id,tenant_id,project_id,investigation_id,plan_id,plan_digest,created_by,
               execution_budget,request_digest,idempotency_key,state,stage)
              VALUES(:id,:tenant,:project,:investigation,:plan,:digest,:actor,:budget,:request,:key,
                'QUEUED','queue')"""),
            {
                "id": run_id,
                "tenant": self.tenant,
                "project": self.project,
                "investigation": command.investigation_id,
                "plan": command.plan_id,
                "digest": command.approved_digest,
                "actor": command.actor,
                "budget": command.execution_budget,
                "request": command.request_digest,
                "key": command.idempotency_key,
            },
        )
        self.session.execute(
            text("""INSERT INTO research.plan_budget_ledgers
              (tenant_id,project_id,plan_id,limit_amount,reserved_amount)
              VALUES(:tenant,:project,:plan,:limit,0)
              ON CONFLICT(tenant_id,project_id,plan_id) DO NOTHING"""),
            {
                "tenant": self.tenant,
                "project": self.project,
                "plan": command.plan_id,
                "limit": command.plan_budget,
            },
        )
        reserved = self.session.execute(
            text("""UPDATE research.plan_budget_ledgers SET reserved_amount=reserved_amount+:amount,
              updated_at=clock_timestamp()
              WHERE tenant_id=:tenant AND project_id=:project AND plan_id=:plan
                AND reserved_amount+:amount<=limit_amount RETURNING plan_id"""),
            {
                "tenant": self.tenant,
                "project": self.project,
                "plan": command.plan_id,
                "amount": command.execution_budget,
            },
        ).scalar_one_or_none()
        if reserved is None:
            raise ValueError("approved plan budget is already reserved")
        self.session.execute(
            text("""INSERT INTO research.run_budget_reservations
              (id,tenant_id,project_id,run_id,plan_id,amount,state)
              VALUES(:id,:tenant,:project,:run,:plan,:amount,'reserved')"""),
            {
                "id": reservation_id,
                "tenant": self.tenant,
                "project": self.project,
                "run": run_id,
                "plan": command.plan_id,
                "amount": command.execution_budget,
            },
        )
        self.session.execute(
            text("""UPDATE research.compute_runs SET reservation_id=:reservation
              WHERE tenant_id=:tenant AND id=:run"""),
            {"tenant": self.tenant, "run": run_id, "reservation": reservation_id},
        )
        self.session.execute(
            text("""INSERT INTO research.job_queue
              (id,tenant_id,project_id,run_id,payload,state)
              VALUES(:id,:tenant,:project,:run,CAST(:payload AS jsonb),'queued')"""),
            {
                "id": job_id,
                "tenant": self.tenant,
                "project": self.project,
                "run": run_id,
                "payload": json.dumps(command.payload, sort_keys=True, separators=(",", ":")),
            },
        )
        self.session.execute(
            text("""INSERT INTO research.job_outbox
              (id,tenant_id,project_id,run_id,event_type,payload)
              VALUES(:id,:tenant,:project,:run,'investigation.run.queued',CAST(:payload AS jsonb))"""),
            {
                "id": uuid4(),
                "tenant": self.tenant,
                "project": self.project,
                "run": run_id,
                "payload": json.dumps({"job_id": str(job_id), "run_id": str(run_id)}),
            },
        )
        return QueueReceipt(run_id, job_id, reservation_id, "queued")

    def claim(self, *, lease_seconds: int = 120) -> ClaimedJob | None:
        """Claim one queued or expired lease using database time and row locks."""
        if not 1 <= lease_seconds <= 900:
            raise ValueError("lease duration must be from 1 through 900 seconds")
        row = (
            self.session.execute(
                text("""WITH candidate AS (
              SELECT id FROM research.job_queue WHERE tenant_id=:tenant AND project_id=:project
                AND (state='queued' OR (state='leased' AND lease_until<clock_timestamp()))
              ORDER BY available_at,created_at,id FOR UPDATE SKIP LOCKED LIMIT 1)
              UPDATE research.job_queue q SET state='leased',generation=q.generation+1,
                attempt_id=:attempt,lease_token=:token,
                lease_until=clock_timestamp()+make_interval(secs=>:seconds),updated_at=clock_timestamp()
              FROM candidate c WHERE q.id=c.id AND q.tenant_id=:tenant
              RETURNING q.id,q.run_id,q.attempt_id,q.lease_token,q.generation,q.payload"""),
                {
                    "tenant": self.tenant,
                    "project": self.project,
                    "attempt": uuid4(),
                    "token": uuid4(),
                    "seconds": lease_seconds,
                },
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        self.session.execute(
            text("""UPDATE research.job_attempts SET state='expired',finished_at=clock_timestamp()
              WHERE tenant_id=:tenant AND job_id=:job AND state='leased'"""),
            {"tenant": self.tenant, "job": row["id"]},
        )
        self.session.execute(
            text("""INSERT INTO research.job_attempts
              (id,tenant_id,project_id,job_id,run_id,generation,lease_token,lease_until,state)
              SELECT :attempt,:tenant,:project,id,run_id,:generation,:token,lease_until,'leased'
              FROM research.job_queue WHERE tenant_id=:tenant AND id=:job"""),
            {
                "attempt": row["attempt_id"],
                "tenant": self.tenant,
                "project": self.project,
                "job": row["id"],
                "generation": row["generation"],
                "token": row["lease_token"],
            },
        )
        self.session.execute(
            text("""UPDATE research.compute_runs SET state='RUNNING',stage='leased',updated_at=clock_timestamp()
              WHERE tenant_id=:tenant AND id=:run AND state='QUEUED'"""),
            {"tenant": self.tenant, "run": row["run_id"]},
        )
        return ClaimedJob(
            row["id"],
            row["run_id"],
            row["attempt_id"],
            row["lease_token"],
            row["generation"],
            row["payload"],
        )

    def renew(self, claimed: ClaimedJob, *, lease_seconds: int = 120) -> bool:
        if not 1 <= lease_seconds <= 900:
            raise ValueError("lease duration must be from 1 through 900 seconds")
        changed = self.session.execute(
            text("""UPDATE research.job_queue SET lease_until=clock_timestamp()+make_interval(secs=>:seconds),
              updated_at=clock_timestamp() WHERE tenant_id=:tenant AND id=:job AND state='leased'
              AND attempt_id=:attempt AND lease_token=:token AND generation=:generation
              AND lease_until>clock_timestamp() RETURNING id"""),
            {
                "tenant": self.tenant,
                "job": claimed.job_id,
                "attempt": claimed.attempt_id,
                "token": claimed.lease_token,
                "generation": claimed.generation,
                "seconds": lease_seconds,
            },
        ).scalar_one_or_none()
        if changed is None:
            return False
        self.session.execute(
            text("""UPDATE research.job_attempts SET lease_until=(SELECT lease_until FROM research.job_queue
              WHERE tenant_id=:tenant AND id=:job) WHERE tenant_id=:tenant AND id=:attempt
              AND state='leased' AND lease_token=:token AND generation=:generation"""),
            {
                "tenant": self.tenant,
                "job": claimed.job_id,
                "attempt": claimed.attempt_id,
                "token": claimed.lease_token,
                "generation": claimed.generation,
            },
        )
        return True

    def complete(self, claimed: ClaimedJob) -> bool:
        """Close only the queue attempt; P05.3 publishes a scientific outcome separately."""
        changed = self.session.execute(
            text("""UPDATE research.job_queue SET state='completed',attempt_id=NULL,lease_token=NULL,lease_until=NULL,
              updated_at=clock_timestamp() WHERE tenant_id=:tenant AND id=:job AND state='leased'
              AND attempt_id=:attempt AND lease_token=:token AND generation=:generation
              AND lease_until>clock_timestamp() RETURNING id"""),
            {
                "tenant": self.tenant,
                "job": claimed.job_id,
                "attempt": claimed.attempt_id,
                "token": claimed.lease_token,
                "generation": claimed.generation,
            },
        ).scalar_one_or_none()
        if changed is None:
            return False
        self.session.execute(
            text("""UPDATE research.job_attempts SET state='completed',finished_at=clock_timestamp(),lease_until=NULL
              WHERE tenant_id=:tenant AND id=:attempt AND lease_token=:token AND generation=:generation"""),
            {
                "tenant": self.tenant,
                "attempt": claimed.attempt_id,
                "token": claimed.lease_token,
                "generation": claimed.generation,
            },
        )
        return True

    def _fenced_run(self, claimed: ClaimedJob) -> UUID | None:
        """Lock the active lease before any checkpoint or publication mutation."""
        return self.session.execute(
            text("""SELECT run_id FROM research.job_queue WHERE tenant_id=:tenant
              AND project_id=:project AND id=:job AND state='leased'
              AND attempt_id=:attempt AND lease_token=:token AND generation=:generation
              AND lease_until>clock_timestamp() FOR UPDATE"""),
            {
                "tenant": self.tenant,
                "project": self.project,
                "job": claimed.job_id,
                "attempt": claimed.attempt_id,
                "token": claimed.lease_token,
                "generation": claimed.generation,
            },
        ).scalar_one_or_none()

    def checkpoint(
        self, claimed: ClaimedJob, stage: str, input_digest: str, output_digest: str
    ) -> UUID | None:
        """Persist one immutable, idempotent completed stage under the current lease."""
        if (
            not 1 <= len(stage) <= 64
            or not _SHA256.fullmatch(input_digest)
            or not _SHA256.fullmatch(output_digest)
        ):
            raise ValueError("checkpoint requires a bounded stage and SHA-256 digests")
        if self._fenced_run(claimed) != claimed.run_id:
            return None
        active = self.session.execute(
            text("""SELECT p.plan FROM research.compute_runs r
              JOIN research.investigation_plans p ON p.tenant_id=r.tenant_id
                AND p.project_id=r.project_id AND p.id=r.plan_id
              WHERE r.tenant_id=:tenant AND r.project_id=:project
                AND r.id=:run AND r.state='RUNNING' FOR UPDATE OF r"""),
            {"tenant": self.tenant, "project": self.project, "run": claimed.run_id},
        ).scalar_one_or_none()
        if active is None:
            return None
        plan = TypedPlan.model_validate(active)
        node = next((item for item in plan.nodes if item.node_id == stage), None)
        if node is None:
            raise ValueError("checkpoint stage is not in the approved plan")
        completed = set(
            self.session.execute(
                text("""SELECT stage FROM research.run_stage_checkpoints
              WHERE tenant_id=:tenant AND project_id=:project AND run_id=:run"""),
                {"tenant": self.tenant, "project": self.project, "run": claimed.run_id},
            ).scalars()
        )
        if not set(node.depends_on) <= completed:
            raise ValueError("checkpoint dependencies have not completed")
        identifier = uuid4()
        inserted = self.session.execute(
            text("""INSERT INTO research.run_stage_checkpoints
              (id,tenant_id,project_id,run_id,stage,generation,input_digest,output_digest)
              VALUES(:id,:tenant,:project,:run,:stage,:generation,:input,:output)
              ON CONFLICT(tenant_id,project_id,run_id,stage) DO NOTHING RETURNING id"""),
            {
                "id": identifier,
                "tenant": self.tenant,
                "project": self.project,
                "run": claimed.run_id,
                "stage": stage,
                "generation": claimed.generation,
                "input": input_digest,
                "output": output_digest,
            },
        ).scalar_one_or_none()
        existing = (
            self.session.execute(
                text("""SELECT id,input_digest,output_digest FROM research.run_stage_checkpoints
              WHERE tenant_id=:tenant AND project_id=:project AND run_id=:run AND stage=:stage"""),
                {
                    "tenant": self.tenant,
                    "project": self.project,
                    "run": claimed.run_id,
                    "stage": stage,
                },
            )
            .mappings()
            .one()
        )
        if existing["input_digest"] != input_digest or existing["output_digest"] != output_digest:
            raise ValueError("checkpoint replay differs from immutable stage output")
        self.session.execute(
            text("""UPDATE research.compute_runs SET stage=:stage,updated_at=clock_timestamp()
              WHERE tenant_id=:tenant AND project_id=:project AND id=:run AND state='RUNNING'"""),
            {"tenant": self.tenant, "project": self.project, "run": claimed.run_id, "stage": stage},
        )
        if inserted is not None:
            PostgresRunEvents(self.session, self.tenant, self.project).append(
                claimed.run_id, "run.stage.completed", {"stage": stage}
            )
        return existing["id"]

    def publish_evidence(
        self, claimed: ClaimedJob, manifest_id: UUID, *, registry: MethodRegistry = METHOD_REGISTRY
    ) -> UUID | None:
        """Atomically attach verified immutable evidence and close the fenced attempt."""
        if self._fenced_run(claimed) != claimed.run_id:
            return None
        run = (
            self.session.execute(
                text("""SELECT r.investigation_id,r.state,p.plan FROM research.compute_runs r
              JOIN research.investigation_plans p ON p.tenant_id=r.tenant_id
                AND p.project_id=r.project_id AND p.id=r.plan_id
              WHERE r.tenant_id=:tenant AND r.project_id=:project AND r.id=:run FOR UPDATE OF r"""),
                {"tenant": self.tenant, "project": self.project, "run": claimed.run_id},
            )
            .mappings()
            .one_or_none()
        )
        if run is None or run["state"] != "RUNNING":
            return None
        evidence_row = (
            self.session.execute(
                text("""SELECT manifest,manifest_digest FROM research.science_evidence_manifests
              WHERE tenant_id=:tenant AND project_id=:project AND id=:manifest"""),
                {"tenant": self.tenant, "project": self.project, "manifest": manifest_id},
            )
            .mappings()
            .one_or_none()
        )
        if evidence_row is None:
            raise LookupError("immutable evidence manifest not found")
        manifest = ScienceEvidenceManifest.model_validate(evidence_row["manifest"])
        verify_manifest(manifest)
        if (
            manifest.id != manifest_id
            or manifest.manifest_digest != evidence_row["manifest_digest"]
        ):
            raise ValueError("stored evidence manifest identity differs")
        if manifest.result_status not in {"supported", "insufficient_evidence"}:
            raise ValueError("only completed scientific evidence may be published")
        plan = TypedPlan.model_validate(run["plan"])
        completed_stages: set[str] = set(
            self.session.execute(
                text("""SELECT stage FROM research.run_stage_checkpoints
              WHERE tenant_id=:tenant AND project_id=:project AND run_id=:run"""),
                {"tenant": self.tenant, "project": self.project, "run": claimed.run_id},
            ).scalars()
        )
        if {node.node_id for node in plan.nodes} != completed_stages:
            raise ValueError(
                "all approved plan stages require durable checkpoints before publication"
            )
        if set(plan.source_ids) != {item.snapshot_id for item in manifest.inputs}:
            raise ValueError("evidence snapshots differ from the exact approved plan")
        if manifest.result_status == "supported" and plan.method_hint != manifest.method_id:
            raise ValueError("evidence method differs from the exact approved plan")
        if manifest.result_status == "insufficient_evidence" and manifest.method_id not in {
            plan.method_hint,
            "method_unavailable",
        }:
            raise ValueError("insufficient evidence method identity is not explained by the plan")
        granted: int = self.session.execute(
            text("""SELECT count(*) FROM research.snapshot_project_grants
              WHERE tenant_id=:tenant AND project_id=:project
              AND snapshot_id IN (SELECT snapshot_id FROM research.science_evidence_inputs
                WHERE tenant_id=:tenant AND project_id=:project AND manifest_id=:manifest)
              AND (expires_at IS NULL OR expires_at>clock_timestamp())"""),
            {"tenant": self.tenant, "project": self.project, "manifest": manifest_id},
        ).scalar_one()
        if granted != len(manifest.inputs):
            raise PermissionError("source grant expired or was revoked before publication")
        if manifest.result_status == "supported":
            if (
                plan.data_constraints.get("method_version") != manifest.method_version
                or plan.data_constraints.get("method_code_digest") != manifest.method_code_digest
            ):
                raise ValueError(
                    "supported evidence method version is not pinned by the approved plan"
                )
            method = registry.resolve(
                manifest.method_id, manifest.method_version, manifest.method_code_digest
            )
            baseline_count = sum(item.role == "baseline" for item in manifest.inputs)
            if (
                method.qc_policy_id != manifest.qc_policy_id
                or method.qc_policy_digest != manifest.qc_policy_digest
                or baseline_count != method.required_baseline_years
            ):
                raise ValueError("Evidence quality policy or baseline differs from reviewed method")
        artifact_id = uuid4()
        self.session.execute(
            text("""INSERT INTO research.run_artifacts
              (id,tenant_id,project_id,investigation_id,run_id,evidence_manifest_id,scientific_status)
              VALUES(:id,:tenant,:project,:investigation,:run,:manifest,:status)"""),
            {
                "id": artifact_id,
                "tenant": self.tenant,
                "project": self.project,
                "investigation": run["investigation_id"],
                "run": claimed.run_id,
                "manifest": manifest_id,
                "status": manifest.result_status,
            },
        )
        self.session.execute(
            text("""UPDATE research.compute_runs SET state=:state,stage='evidence_published',
              updated_at=clock_timestamp() WHERE tenant_id=:tenant AND project_id=:project AND id=:run"""),
            {
                "tenant": self.tenant,
                "project": self.project,
                "run": claimed.run_id,
                "state": "SUCCEEDED_SUPPORTED"
                if manifest.result_status == "supported"
                else "SUCCEEDED_INSUFFICIENT",
            },
        )
        if not self.complete(claimed):
            raise RuntimeError("lease changed during evidence publication")
        self._release_reservation(claimed.run_id)
        PostgresRunEvents(self.session, self.tenant, self.project).append(
            claimed.run_id,
            "evidence.published",
            {"artifact_id": str(artifact_id), "status": manifest.result_status},
        )
        return artifact_id

    def finish_inconclusive(self, claimed: ClaimedJob, reason: str) -> bool:
        """Fence an unavailable prerequisite into a durable non-success terminal state."""
        if not 1 <= len(reason) <= 160:
            raise ValueError("bounded terminal reason is required")
        # Lock the queue row before touching the run. A stale worker must never
        # commit a terminal result after cancellation or a newer lease.
        current = self._fenced_run(claimed)
        if current != claimed.run_id:
            return False
        changed = self.session.execute(
            text("""UPDATE research.compute_runs SET state='INCONCLUSIVE',stage=:stage,
              updated_at=clock_timestamp() WHERE tenant_id=:tenant AND id=:run
              AND state='RUNNING' RETURNING id"""),
            {"tenant": self.tenant, "run": claimed.run_id, "stage": f"blocked:{reason}"},
        ).scalar_one_or_none()
        if changed is None:
            return False
        if not self.complete(claimed):
            raise RuntimeError("lease changed during fenced completion")
        self._release_reservation(claimed.run_id)
        PostgresRunEvents(self.session, self.tenant, self.project).append(
            claimed.run_id, "run.inconclusive", {"reason": reason, "status": "inconclusive"}
        )
        return True

    def cancel(self, job_id: UUID) -> bool:
        """Fence a current worker before marking the queue record cancelled."""
        changed = self.session.execute(
            text("""UPDATE research.job_queue SET state='cancelled',generation=generation+1,attempt_id=NULL,
              lease_token=NULL,lease_until=NULL,updated_at=clock_timestamp() WHERE tenant_id=:tenant AND id=:job
              AND state IN ('queued','leased') RETURNING run_id"""),
            {"tenant": self.tenant, "job": job_id},
        ).scalar_one_or_none()
        if changed is None:
            return False
        self.session.execute(
            text("""UPDATE research.job_attempts SET state='cancelled',finished_at=clock_timestamp(),lease_until=NULL
              WHERE tenant_id=:tenant AND job_id=:job AND state='leased'"""),
            {"tenant": self.tenant, "job": job_id},
        )
        self.session.execute(
            text("""UPDATE research.compute_runs SET state='CANCELLED',stage='cancelled',
              updated_at=clock_timestamp() WHERE tenant_id=:tenant AND id=:run AND state IN ('QUEUED','RUNNING')"""),
            {"tenant": self.tenant, "run": changed},
        )
        self._release_reservation(changed)
        PostgresRunEvents(self.session, self.tenant, self.project).append(
            changed, "run.cancelled", {"status": "cancelled"}
        )
        return True

    def retry(self, job_id: UUID) -> bool:
        """Atomically requeue only a safe terminal run with no published result."""
        row = (
            self.session.execute(
                text("""SELECT q.run_id,r.plan_id,r.execution_budget FROM research.job_queue q
              JOIN research.compute_runs r ON r.tenant_id=q.tenant_id AND r.id=q.run_id
              WHERE q.tenant_id=:tenant AND q.project_id=:project AND q.id=:job
              AND q.state='completed' AND r.state IN ('INCONCLUSIVE','FAILED')
              AND r.stage IN ('blocked:source_timeout','blocked:provider_timeout','failed:transient')
              FOR UPDATE OF q,r"""),
                {"tenant": self.tenant, "project": self.project, "job": job_id},
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return False
        reserved = self.session.execute(
            text("""UPDATE research.plan_budget_ledgers
              SET reserved_amount=reserved_amount+:amount,updated_at=clock_timestamp()
              WHERE tenant_id=:tenant AND project_id=:project AND plan_id=:plan
              AND reserved_amount+:amount<=limit_amount RETURNING plan_id"""),
            {
                "tenant": self.tenant,
                "project": self.project,
                "plan": row["plan_id"],
                "amount": row["execution_budget"],
            },
        ).scalar_one_or_none()
        if reserved is None:
            return False
        self.session.execute(
            text("""UPDATE research.run_budget_reservations SET state='reserved',
              updated_at=clock_timestamp() WHERE tenant_id=:tenant AND project_id=:project
              AND run_id=:run AND state='released'"""),
            {"tenant": self.tenant, "project": self.project, "run": row["run_id"]},
        )
        self.session.execute(
            text("""UPDATE research.compute_runs SET state='QUEUED',stage='retry_queued',updated_at=clock_timestamp()
              WHERE tenant_id=:tenant AND id=:run"""),
            {"tenant": self.tenant, "run": row["run_id"]},
        )
        self.session.execute(
            text("""UPDATE research.job_queue SET state='queued',available_at=clock_timestamp(),
              updated_at=clock_timestamp() WHERE tenant_id=:tenant AND id=:job"""),
            {"tenant": self.tenant, "job": job_id},
        )
        PostgresRunEvents(self.session, self.tenant, self.project).append(
            row["run_id"], "run.retry.queued", {"status": "queued"}
        )
        return True
