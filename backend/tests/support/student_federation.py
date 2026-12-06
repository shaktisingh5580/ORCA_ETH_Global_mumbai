"""Purpose: run the institutional mission reference over separately keyed A2A processes.
Behavior: discover quoted services, delegate signed tasks, review evidence and settle sandbox fees.
Refs: main_implementation plan.md P09/P13, api design.md §17.1 and the funded mission brief.
"""

import argparse
import asyncio
import json
import multiprocessing
import os
import socket
import sqlite3
from collections.abc import Callable
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import UUID, uuid4

import httpx
import uvicorn
from a2a.client.errors import A2AClientHTTPError, A2AClientTimeoutError
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from mission_roster import load_roster

from orca.application.federation import (
    ResearchDispatchScope,
    ResearchGrant,
    SignedResearchGrant,
    sign_grant,
    verify_grant,
)
from orca.application.mission_settlement import SandboxMissionLedger
from orca.infrastructure.federation.coordinator import FederationCoordinator
from orca.infrastructure.federation.mission_offers import (
    OFFER_PATH,
    OfferRequest,
    sign_terms,
    verified_terms,
)
from orca.infrastructure.federation.research_a2a_client import (
    ResearchRequestNotSent,
    dispatch_research_task,
    read_research_result,
    verified_artifact,
)
from orca.infrastructure.federation.signing import b64, digest
from orca.institution_provider import card, create_provider


def keypair() -> tuple[str, str]:
    key = Ed25519PrivateKey.generate()
    return b64(key.public_key().public_bytes_raw()), b64(key.private_bytes_raw())


def local_identity(path: Path, name: str) -> tuple[str, str, str, str]:
    """One operator owns these demonstration keys. Stable lab IDs also group receipts across runs."""
    with closing(sqlite3.connect(path)) as db, db:
        os.chmod(path, 0o600)
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS identities(name TEXT PRIMARY KEY, agent TEXT, org TEXT, public TEXT, private TEXT)"
        )
        row = db.execute(
            "SELECT agent,org,public,private FROM identities WHERE name=?", (name,)
        ).fetchone()
        if row is None:
            row = (str(uuid4()), str(uuid4()), *keypair())
            db.execute("INSERT INTO identities VALUES(?,?,?,?,?)", (name, *row))
        return row


def serve(config: dict, directory: Path, listener: socket.socket) -> None:
    app = create_provider(config, directory)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    server.run(sockets=[listener])


def stop(process: multiprocessing.Process) -> None:
    if process.is_alive():
        process.terminate()
    process.join(timeout=10)
    if process.is_alive():
        process.kill()
        process.join()
    process.close()


class Loopback(httpx.AsyncHTTPTransport):
    """Route exactly one test hostname to one preallocated loopback port."""

    def __init__(
        self,
        hostname: str,
        port: int,
        lose_reply: bool = False,
        observe: Callable[[dict], None] | None = None,
    ):
        super().__init__()
        self.hostname, self.port, self.lose_reply = hostname, port, lose_reply
        self.submissions = 0
        self.observe = observe

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != self.hostname:
            raise ValueError("Request outside student lab")
        request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self.port)
        is_submission = (
            request.method == "POST" and json.loads(request.content)["method"] == "message/send"
        )
        self.submissions += int(is_submission)
        response = await super().handle_async_request(request)
        if request.method == "POST" and self.observe:
            body = json.loads(request.content)
            params = body.get("params", {})
            msg = params.get("message", {})
            self.observe(
                {
                    "rpc_method": body["method"],
                    "rpc_id": str(body["id"]),
                    "message_id": msg.get("messageId"),
                    "lookup_task": params.get("id"),
                    "request_digest": digest(params),
                    "http_status": response.status_code,
                }
            )
        if is_submission and self.lose_reply:
            await response.aread()
            await response.aclose()
            raise httpx.ReadTimeout(
                "Student exercise: response dropped after submission", request=request
            )
        return response


async def rehearse(
    scenario: str,
    work: Path,
    stack: ExitStack,
    challenge: bool,
    observe: Callable[[dict], None] | None = None,
    readings: tuple[float, ...] = (26, 28),
    *,
    run_id: UUID | None = None,
    ledger: SandboxMissionLedger | None = None,
    budget_cents: int = 25,
    roster_path: Path | None = None,
    resolve_challenge: bool = False,
    checkpoint: Callable[[dict], None] | None = None,
    source: dict | None = None,
    identity_path: Path | None = None,
) -> dict:
    now = datetime.now(timezone.utc)
    identity_path = identity_path or work / "demo-identities.sqlite"
    coordinator_id, _, public, private = local_identity(identity_path, "Coordinator")
    coordinator = FederationCoordinator(UUID(coordinator_id), "coordinator", public, private)
    run_id = run_id or uuid4()
    mission = str(run_id)
    project, dataset = uuid4(), uuid4()
    ledger = ledger or SandboxMissionLedger(work / "sandbox.sqlite")
    source = source or {
        "kind": "synthetic",
        "label": "Operator-supplied synthetic Celsius readings",
    }
    plan = digest(
        {
            "operation": "calculate-and-review",
            "dataset": str(dataset),
            "run": str(run_id),
            "observations": digest(list(readings)),
            "source": digest(source),
        }
    )
    events: list[dict] = []
    labs: dict[str, dict] = {}

    def event(actor: str, action: str, **evidence: Any) -> None:
        record = {
            "run_id": mission,
            "sequence": len(events) + 1,
            "time": datetime.now(timezone.utc).isoformat(),
            "actor": actor,
            "action": action,
            **evidence,
        }
        events.append(record)
        if observe:
            observe(record)
        print(f"{record['sequence']:02}  {actor:<15} {action}", flush=True)

    event("Coordinator", "Task opened", plan_digest=plan, budget_cents=budget_cents, source=source)
    for entry in load_roster(roster_path):
        name = entry["name"]
        agent_id, org_id, agent_public, agent_private = local_identity(identity_path, name)
        org = UUID(org_id)
        hostname = "lab-" + digest(name)[7:23] + ".example"
        directory = work / hostname
        directory.mkdir()
        reviewer = entry["role"] == "reviewer"
        capability = "temperature_review_v1" if reviewer else "temperature_summary_v1"
        config = {
            "name": name,
            "endpoint": f"https://{hostname}/a2a",
            "key_id": hostname,
            "private_key": agent_private,
            "public_key": agent_public,
            "agent_id": agent_id,
            "research_binding_version": str(uuid4()),
            "coordinator": coordinator.public_descriptor(),
            "research_plans": {
                plan: {
                    "organization_id": str(org),
                    "project_id": str(project),
                    "dataset_ids": [str(dataset)],
                    "unit": "C",
                    "values": [*readings[:-1], readings[-1] + 1]
                    if challenge and not reviewer
                    else list(readings),
                }
            },
        }
        if reviewer:
            config["review_sources"] = {
                str(lab["agent"]["id"]): {
                    **lab["agent"]["registration"],
                    "binding_version": str(lab["agent"]["binding_version"]),
                    "organization_id": str(lab["agent"]["organization_id"]),
                }
                for lab in labs.values()
                if lab["role"] == "analyst"
            }
        config["research_input_mode"] = "mcp_stdio"
        config["research_evidence_ui"] = "a2ui/1.0"
        config["sandbox_pricing"] = {capability: {"fee_minor": entry["fee_minor"]}}
        local_input = {
            key: config[key]
            for key in (
                "endpoint",
                "agent_id",
                "research_binding_version",
                "coordinator",
                "research_plans",
            )
        }
        input_path = directory / "research-mcp.json"
        input_path.write_text(json.dumps(local_input), encoding="utf-8")
        policy = {
            "schema": "orca.provider-release.v1",
            "plans": {
                plan: {
                    "rights_record_digest": digest(source),
                    "min_samples": 2,
                }
            },
        }
        (directory / "research-policy.json").write_text(json.dumps(policy), encoding="utf-8")
        listener = stack.enter_context(socket.socket())
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.listen()
        process = multiprocessing.get_context("spawn").Process(
            target=serve, args=(config, directory, listener)
        )
        process.start()
        stack.callback(stop, process)
        agent = {
            "id": UUID(config["agent_id"]),
            "organization_id": org,
            "binding_version": UUID(config["research_binding_version"]),
            "state": "active",
            "qualification_expires_at": now + timedelta(hours=1),
            "research_dispatch_enabled": True,
            "registration": {
                "endpoint": config["endpoint"],
                "capability": capability,
                "card_digest": digest(
                    card(config).model_dump(mode="json", by_alias=True, exclude_none=True)
                ),
                "public_key": agent_public,
                "key_id": hostname,
            },
        }
        labs[name] = {
            "agent": agent,
            "host": hostname,
            "port": port,
            "process": process,
            "role": entry["role"],
            "input_path": input_path,
            "listener": listener,
        }

    async def ready(lab: dict) -> None:
        async with httpx.AsyncClient(trust_env=False, timeout=1) as client:
            async with asyncio.timeout(60):
                while True:
                    try:
                        response = await client.get(
                            f"http://127.0.0.1:{lab['port']}/.well-known/agent-card.json"
                        )
                        response.raise_for_status()
                        raw_card = response.json()
                        reg = lab["agent"]["registration"]
                        if digest(raw_card) != reg["card_digest"] or reg["capability"] not in {
                            skill["id"] for skill in raw_card["skills"]
                        }:
                            raise ValueError("Agent Card mismatches the registered service")
                        request = OfferRequest(
                            run_id=run_id,
                            agent_id=lab["agent"]["id"],
                            plan_digest=plan,
                            capability=reg["capability"],
                            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                        ).model_dump(mode="json")
                        offer = await client.post(
                            f"http://127.0.0.1:{lab['port']}{OFFER_PATH}",
                            json=sign_terms(request, private),
                        )
                        offer.raise_for_status()
                        signed = offer.json()
                        terms = verified_terms(signed, reg["public_key"])
                        if (
                            terms["request_digest"] != digest(request)
                            or terms["currency"] != "sandbox_USD"
                            or terms["schema"] != "orca.sandbox-offer.v1"
                            or terms["run_id"] != mission
                            or terms["plan_digest"] != plan
                            or terms["agent_id"] != str(lab["agent"]["id"])
                            or terms["organization_id"] != str(lab["agent"]["organization_id"])
                            or terms["capability"] != reg["capability"]
                            or terms["expires_at"] != request["expires_at"]
                            or type(terms["fee_minor"]) is not int
                            or not 1 <= terms["fee_minor"] <= 100
                            or terms["max_corrections"] != 1
                        ):
                            raise ValueError("Service quote differs from requested mandate")
                        lab["offer"] = signed
                        lab["listener"].close()
                        return
                    except httpx.TransportError:
                        await asyncio.sleep(0.15)

    await asyncio.gather(*(ready(lab) for lab in labs.values()))
    providers = [
        {
            "name": name,
            "role": lab["role"],
            "agent_id": str(lab["agent"]["id"]),
            "organization_id": str(lab["agent"]["organization_id"]),
            "key_id": lab["agent"]["registration"]["key_id"],
            "public_key": lab["agent"]["registration"]["public_key"],
            "fee_minor": lab["offer"]["terms"]["fee_minor"],
            "offer_digest": digest(lab["offer"]),
        }
        for name, lab in labs.items()
    ]
    participants = [
        {
            **p,
            "capability": labs[p["name"]]["agent"]["registration"]["capability"],
            "offer_digest": digest(labs[p["name"]]["offer"]),
        }
        for p in providers
    ]
    event(
        "Coordinator",
        "Agent Cards and signed offers verified",
        participants=participants,
        category="discovery",
        offers=[lab["offer"] for lab in labs.values()],
    )
    analysts = sorted(
        (p for p in providers if p["role"] == "analyst"), key=lambda p: p["fee_minor"]
    )
    reviewer = min((p for p in providers if p["role"] == "reviewer"), key=lambda p: p["fee_minor"])
    analyst = analysts[0]
    # Only reserve for alternatives permitted by the sponsor's published budget.
    eligible = [p for p in analysts if p["fee_minor"] + reviewer["fee_minor"] <= budget_cents]
    ledger.fund_sponsor("mission-control", 100_000, reference="workspace-opening-v1")
    finance = ledger.propose(
        mission,
        sponsor="mission-control",
        budget_minor=budget_cents,
        coordinator=coordinator.public_descriptor(),
        providers=[*(eligible or [analyst]), reviewer],
        plan_digest=plan,
        commission_bps=1000,
    )
    event(
        "Coordinator",
        "Service fees proposed",
        category="finance",
        financial_state="proposed",
        finance=finance,
    )
    finance = ledger.reserve(mission)
    event(
        "Coordinator",
        "Sandbox funds reserved",
        category="finance",
        financial_state="reserved",
        amount_cents=finance["reserved_minor"],
        finance=finance,
    )
    if scenario == "fallback":
        failed = labs[analyst["name"]]["process"]
        failed.terminate()
        failed.join(timeout=10)
        if failed.is_alive():
            raise RuntimeError("Could not stop the selected demonstration service")
    ledger.start(mission)

    async def assign(name: str, package: dict | None = None) -> tuple[dict, dict]:
        lab = labs[name]
        agent = lab["agent"]
        reg = agent["registration"]
        org = agent["organization_id"]
        grant = ResearchGrant(
            audience_agent_id=agent["id"],
            binding_version=agent["binding_version"],
            organization_id=org,
            project_id=project,
            run_id=run_id,
            task_id=uuid4(),
            capability_id=reg["capability"],
            approved_plan_digest=plan,
            method_id="arithmetic_mean/1.0",
            dataset_ids=[dataset],
            max_cost_usd=Decimal(lab["offer"]["terms"]["fee_minor"]) / 100,
            offer_digest=digest(lab["offer"]),
            agreement_digest=finance["terms_digest"],
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=3),
            endpoint=reg["endpoint"],
            review_of=package["verified_response"]["artifact_digest"] if package else None,
        )
        signed = sign_grant(grant, coordinator.private_key, coordinator.key_id)
        scope = ResearchDispatchScope(
            agent_id=agent["id"],
            binding_version=agent["binding_version"],
            organization_id=org,
            project_id=project,
            run_id=run_id,
            task_id=grant.task_id,
            capability_id=reg["capability"],
            approved_plan_digest=plan,
            approved_method_id=grant.method_id,
            permitted_dataset_ids={dataset},
            available_budget_usd=grant.max_cost_usd,
            service_eligible=True,
            research_dispatch_enabled=True,
        )

        def wire(fields: dict) -> None:
            event(
                "Coordinator",
                "A2A task exchange"
                if fields["rpc_method"] == "message/send"
                else "A2A task readback",
                recipient=name,
                category="message",
                task_id=str(grant.task_id),
                grant_digest=signed.grant_digest,
                **fields,
            )

        transport = Loopback(
            lab["host"], lab["port"], scenario == "lost-reply" and name == analyst["name"], wire
        )
        event(
            "Coordinator",
            "Review assigned" if package else "Analysis assigned",
            recipient=name,
            task_id=str(grant.task_id),
            grant_digest=signed.grant_digest,
            parent_artifact=grant.review_of,
            category="assignment",
            capability=grant.capability_id,
            provider_id=str(agent["id"]),
            offer_digest=digest(lab["offer"]),
        )
        try:
            result = await dispatch_research_task(
                signed,
                agent,
                scope,
                coordinator.id,
                public,
                private,
                coordinator.key_id,
                transport=transport,
                review_package=package,
                accepted_offer=lab["offer"],
            )
        except ResearchRequestNotSent:
            event(name, "Unavailable before submission", submissions=transport.submissions)
            raise
        except (A2AClientHTTPError, A2AClientTimeoutError, httpx.TransportError):
            if not transport.submissions:
                raise
            event("Coordinator", "Outcome uncertain; reading original task", recipient=name)
            result = await read_research_result(
                signed,
                reg,
                coordinator,
                None,
                transport=Loopback(lab["host"], lab["port"], observe=wire),
            )
        if receipt := result["artifact"].get("tool_receipt"):
            event(
                name,
                "Signed MCP read receipt",
                category="tool",
                task_id=str(grant.task_id),
                grant_digest=signed.grant_digest,
                tool_receipt=receipt,
            )
        event(
            name,
            "Signed review received" if package else "Signed analysis received",
            task_id=str(grant.task_id),
            remote_task=result["a2a_task_id"],
            artifact=result["artifact_digest"],
            submissions=transport.submissions,
            category="evidence",
            provider_id=str(agent["id"]),
            grant_digest=signed.grant_digest,
            parent_artifact=grant.review_of,
            result=result["artifact"]["result"],
            presentation=result["artifact"]["presentation"],
        )
        return signed.model_dump(mode="json", exclude_none=True), result

    async def exchange() -> dict:
        nonlocal analyst
        for index, candidate in enumerate(eligible):
            if index:
                event(
                    "Coordinator",
                    "Reassigned to eligible alternate",
                    recipient=candidate["name"],
                    plan_digest=plan,
                )
            try:
                original, analysis = await assign(candidate["name"])
                analyst = candidate
                break
            except ResearchRequestNotSent:
                if index + 1 == len(eligible):
                    raise
        else:
            raise ValueError("Budget does not cover an eligible analyst and independent reviewer")
        review_grant, review = await assign(
            reviewer["name"], {"signed_grant": original, "verified_response": analysis}
        )
        verdict = review["artifact"]["result"]
        event(
            reviewer["name"],
            verdict["verdict"].capitalize(),
            category="review",
            review_of=verdict["artifact_digest"],
            difference=verdict["absolute_difference_celsius"],
        )
        return {
            "profile": "Demonstration providers · loopback A2A · sandbox settlement",
            "scenario": scenario,
            "run_id": str(run_id),
            "project_id": str(project),
            "dataset_id": str(dataset),
            "observation_digest": digest(list(readings)),
            "source": source,
            "verdict": verdict,
            "analyst_artifact": analysis["signed_artifact"],
            "reviewer_artifact": review["signed_artifact"],
            "coordinator": coordinator.public_descriptor(),
            "analyst_grant": original,
            "reviewer_grant": review_grant,
            "provider_keys": {
                str(lab["agent"]["id"]): {
                    "public_key": lab["agent"]["registration"]["public_key"],
                    "key_id": lab["agent"]["registration"]["key_id"],
                }
                for lab in labs.values()
            },
        }

    history: list[dict] = []
    for attempt in range(2):
        report = await exchange()
        verify_report(report)
        if checkpoint:
            checkpoint(report)
        finance = ledger.settle(mission, report)
        event(
            "Coordinator",
            "Sandbox receipts confirmed",
            category="finance",
            financial_state="confirmed",
            finance=finance,
            review_digest=digest(report["reviewer_artifact"]["payload"]),
        )
        if finance["state"] != "challenged" or not resolve_challenge or attempt:
            return {**report, "events": events, "finance": finance, "prior_reviews": history}
        history.append(report)
        # The sponsor authorized one correction using the original submitted observations.
        # Update the operator-owned input replica; both institutions must perform fresh work.
        source_path = labs[analyst["name"]]["input_path"]
        corrected = json.loads(source_path.read_text(encoding="utf-8"))
        corrected["research_plans"][plan]["values"] = list(readings)
        source_path.write_text(json.dumps(corrected), encoding="utf-8")
        eligible = [analyst]
        event(
            analyst["name"],
            "Corrected local input replica",
            category="correction",
            observations_digest=digest(list(readings)),
            previous_review=digest(report["reviewer_artifact"]["payload"]),
        )
    raise RuntimeError("Correction limit exceeded")


def verify_report(report: dict) -> str:
    """Verify internal signature and handoff consistency using the exported public keys."""
    coordinator = report["coordinator"]
    verified = {}
    grants = {}
    for role in ("analyst", "reviewer"):
        signed = SignedResearchGrant.model_validate(report[role + "_grant"])
        grant = verify_grant(signed, coordinator["public_key"], coordinator["key_id"])
        if str(grant.run_id) != report["run_id"]:
            raise ValueError("Grant belongs to another run")
        artifact = report[role + "_artifact"]
        payload = artifact["payload"]
        task = {
            "kind": "task",
            "status": {"state": "completed"},
            "id": payload["a2a_task_id"],
            "contextId": payload["a2a_context_id"],
            "artifacts": [{"parts": [{"kind": "data", "data": artifact}]}],
        }
        verified[role] = verified_artifact(
            {"result": task}, signed, report["provider_keys"][str(grant.audience_agent_id)]
        )
        grants[role] = grant
    analysis, review = grants["analyst"], grants["reviewer"]
    result = verified["reviewer"]["artifact"]["result"]
    if (
        analysis.audience_agent_id == review.audience_agent_id
        or report["provider_keys"][str(analysis.audience_agent_id)]["public_key"]
        == report["provider_keys"][str(review.audience_agent_id)]["public_key"]
        or analysis.capability_id != "temperature_summary_v1"
        or review.capability_id != "temperature_review_v1"
        or analysis.project_id != review.project_id
        or analysis.organization_id == review.organization_id
        or analysis.dataset_ids != review.dataset_ids
        or analysis.approved_plan_digest != review.approved_plan_digest
        or review.review_of != verified["analyst"]["artifact_digest"]
        or result["grant_digest"] != report["analyst_grant"]["grant_digest"]
        or result != report["verdict"]
    ):
        raise ValueError("Broken analyst-to-reviewer evidence link")
    if "source" in report and (
        report["project_id"] != str(analysis.project_id)
        or [report["dataset_id"]] != [str(uid) for uid in analysis.dataset_ids]
        or digest(
            {
                "operation": "calculate-and-review",
                "dataset": report["dataset_id"],
                "run": report["run_id"],
                "observations": report["observation_digest"],
                "source": digest(report["source"]),
            }
        )
        != analysis.approved_plan_digest
    ):
        raise ValueError("Source context differs from the approved plan")
    return str(result["verdict"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--scenario", choices=["normal", "fallback", "lost-reply"], default="fallback"
    )
    parser.add_argument(
        "--challenge", action="store_true", help="Introduce a synthetic analyst replica discrepancy"
    )
    parser.add_argument("--resolve-challenge", action="store_true")
    parser.add_argument("--registry", type=Path)
    parser.add_argument("--budget-cents", type=int, default=25)
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--verify", type=Path, help="Check a downloaded record against its included public keys"
    )
    args = parser.parse_args()
    if args.verify:
        print(
            "Verified analyst and reviewer signatures:",
            verify_report(json.loads(args.verify.read_text(encoding="utf-8-sig"))),
        )
        return
    with ExitStack() as stack:
        directory = Path(stack.enter_context(TemporaryDirectory()))
        report = asyncio.run(
            rehearse(
                args.scenario,
                directory,
                stack,
                args.challenge,
                roster_path=args.registry,
                budget_cents=args.budget_cents,
                resolve_challenge=args.resolve_challenge,
            )
        )
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("Verified reviewer verdict:", verify_report(report))


if __name__ == "__main__":
    main()
