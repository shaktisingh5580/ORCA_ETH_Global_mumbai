"""Purpose: operate a funded local mission with separate institutional demonstration providers.
Behavior: persist actual A2A activity, evidence, sandbox settlement and operator dispositions.
Refs: main_implementation plan.md P08.3/P09/P13 and frontend.md. Phase: P08/P09/P13.
"""

import argparse
import asyncio
import sqlite3
import threading
from contextlib import ExitStack, asynccontextmanager, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal
from uuid import UUID, uuid4

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from mission_archive import MissionArchive
from mission_observations import load_mur_study
from mission_roster import load_roster, register
from pydantic import BaseModel, ConfigDict, Field, model_validator
from student_federation import rehearse, verify_report


class Exercise(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenario: Literal["normal", "fallback", "lost-reply"]
    challenge: bool = False
    resolve_challenge: bool = False
    source: Literal["synthetic", "noaa_mur"] = "synthetic"
    budget_cents: int = Field(default=25, strict=True, ge=1, le=10000)
    readings: tuple[Annotated[float, Field(strict=True, ge=-5, le=50)], ...] = Field(
        default=(26, 28), min_length=2, max_length=100
    )

    @model_validator(mode="after")
    def validate_source(self):
        if self.resolve_challenge and not self.challenge:
            raise ValueError("A correction needs a controlled discrepancy.")
        if self.source == "noaa_mur" and (self.challenge or "readings" in self.model_fields_set):
            raise ValueError("The NOAA study uses the original preserved readings.")
        return self


class LocalProvider(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=2, max_length=40)
    role: Literal["analyst", "reviewer"]
    fee_minor: int = Field(strict=True, ge=1, le=100)


def application(port: int, state_dir: Path | None = None) -> FastAPI:
    root = state_dir or Path(__file__).resolve().parents[3] / ".cache/mission-control"
    archive = MissionArchive(root)
    jobs = set()

    @asynccontextmanager
    async def lifespan(app):
        # One owner per archive; SQLite releases this separate lock if the process dies.
        with closing(sqlite3.connect(root / "owner.sqlite", timeout=0)) as owner:
            owner.execute("BEGIN EXCLUSIVE")
            for row in archive.list("running"):
                archive.reconcile(row["run_id"], "Recovered after a workspace restart")
            yield
            for job in list(jobs):
                await asyncio.to_thread(job.join)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    origin = f"http://127.0.0.1:{port}"

    def run(args: Exercise, run_id: UUID) -> None:
        try:
            readings, source = (
                load_mur_study() if args.source == "noaa_mur" else (args.readings, None)
            )
            with ExitStack() as stack:
                directory = Path(stack.enter_context(TemporaryDirectory()))
                report = asyncio.run(
                    rehearse(
                        args.scenario,
                        directory,
                        stack,
                        args.challenge,
                        archive.observe,
                        readings,
                        run_id=run_id,
                        ledger=archive.ledger,
                        budget_cents=args.budget_cents,
                        resolve_challenge=args.resolve_challenge,
                        source=source,
                        roster_path=root / "providers.sqlite",
                        checkpoint=archive.checkpoint,
                        identity_path=root / "demo-identities.sqlite",
                    )
                )
            verify_report(report)
            archive.checkpoint(report)
            archive.finish(
                str(run_id),
                "complete"
                if report["finance"]["state"] == "settled"
                else report["finance"]["state"],
            )
        except Exception as error:
            archive.reconcile(str(run_id), str(error)[:300] or type(error).__name__)

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        from starlette.responses import PlainTextResponse

        if request.headers.get("host") != f"127.0.0.1:{port}" or (
            request.method != "GET" and request.headers.get("origin") != origin
        ):
            return PlainTextResponse("Use the local mission workspace.", status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        )
        return response

    @app.get("/")
    def home() -> FileResponse:
        return FileResponse(Path(__file__).with_name("student_workspace.html"))

    @app.get("/workspace.js")
    @app.get("/student_workspace.js")
    def script() -> FileResponse:
        return FileResponse(
            Path(__file__).with_name("student_workspace.js"), media_type="text/javascript"
        )

    @app.get("/workspace.css")
    @app.get("/student_workspace.css")
    def styles() -> FileResponse:
        return FileResponse(
            Path(__file__).with_name("student_workspace.css"), media_type="text/css"
        )

    @app.get("/state")
    def current() -> dict:
        recent = archive.list()
        return archive.get(recent[0]["run_id"]) if recent else {"status": "idle", "events": []}

    @app.get("/runs")
    def history():
        return {"runs": archive.list()}

    @app.get("/economy")
    def economy():
        return archive.ledger.economy()

    @app.get("/providers")
    def providers():
        return {"providers": load_roster(root / "providers.sqlite")}

    @app.post("/providers", status_code=201)
    def add_provider(provider: LocalProvider):
        try:
            register(root / "providers.sqlite", provider.name, provider.role, provider.fee_minor)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        return provider

    @app.get("/settlement-key")
    def settlement_key():
        return {
            "currency": "sandbox_USD",
            "algorithm": "Ed25519",
            "public_key": archive.ledger.public_key(),
        }

    @app.get("/runs/{run_id}")
    def mission(run_id: UUID):
        try:
            return archive.get(str(run_id))
        except KeyError:
            raise HTTPException(404, "Unknown mission") from None

    @app.get("/runs/{run_id}/report.json")
    def evidence(run_id: UUID):
        report = mission(run_id)["report"]
        if not report:
            raise HTTPException(404, "Evidence has not been recorded.")
        return report

    @app.get("/runs/{run_id}/contributions/{task_id}")
    def public_intent(run_id: UUID, task_id: UUID):
        account = mission(run_id)["finance"] or {}
        for receipt in account.get("receipts", []):
            if receipt["status"] == "confirmed" and receipt["task_id"] == str(task_id):
                return {
                    "kind": "contribution",
                    "lifetimeSeconds": 7 * 86400,
                    "attributes": {
                        "taskId": str(task_id),
                        "settlementMode": "sandbox",
                        "artifactDigest": receipt["artifact_digest"],
                        "reviewDigest": receipt["review_digest"],
                        "receiptDigest": receipt["receipt_id"],
                    },
                }
        raise HTTPException(404, "No confirmed sandbox contribution for this task.")

    @app.get("/runs/{run_id}/receipts/{task_id}")
    def signed_receipt(run_id: UUID, task_id: UUID):
        finance = mission(run_id)["finance"] or {}
        for receipt in finance.get("receipts", []):
            if receipt["task_id"] == str(task_id) and receipt.get("ledger_attestation"):
                return receipt
        raise HTTPException(404, "No signed sandbox receipt recorded for this task.")

    @app.post("/runs/{run_id}/reject")
    def reject(run_id: UUID):
        state = mission(run_id)
        if state["status"] not in {"challenged", "rejected"}:
            raise HTTPException(409, "Wait for the completed challenge review.")
        if state["status"] == "challenged":
            f = archive.ledger.reject(str(run_id))
            archive.finish(
                str(run_id),
                "rejected",
                action="Challenge upheld; remaining funds refunded",
                finance=f,
            )
        return mission(run_id)

    @app.get("/report.json")
    def report() -> dict:
        data = current().get("report")
        if not data:
            raise HTTPException(404, "Complete an investigation to download its record.")
        return data

    @app.post("/runs", status_code=202)
    def start(args: Exercise) -> dict:
        run_id = uuid4()
        try:
            archive.begin(str(run_id), args.scenario)
        except sqlite3.IntegrityError:
            raise HTTPException(409, "A collaboration is already running.") from None
        job = threading.Thread(target=run, args=(args, run_id), daemon=False)
        jobs.difference_update([j for j in jobs if not j.is_alive()])
        jobs.add(job)
        job.start()
        return {"status": "running", "run_id": str(run_id)}

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--state-dir", type=Path)
    args = parser.parse_args()
    uvicorn.run(application(args.port, args.state_dir), host="127.0.0.1", port=args.port)
