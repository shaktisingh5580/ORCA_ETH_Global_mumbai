"""Purpose: serve research routes and truthful operational metadata.
Behavior: readiness probes the database and approved science policy while failing closed.
Refs: api design.md §§3.1,3.10,14; main_implementation plan.md P08.1/P09.1; Phase: P01/P08/P09.
"""

import base64
import secrets
from time import perf_counter
from typing import Any, Literal
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBearer
from sqlalchemy import text
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from orca.api.dashboard import install_dashboard, install_facility
from orca.api.errors import Problem, problem_response, validation_error
from orca.api.routers.agents import directory_router
from orca.api.routers.agents import router as agents_router
from orca.api.routers.benchmarks import router as benchmarks_router
from orca.api.routers.catalog import router as catalog_router
from orca.api.routers.companion import preferences_router
from orca.api.routers.companion import router as companion_router
from orca.api.routers.companion_reply import router as companion_reply_router
from orca.api.routers.demo import router as demo_router
from orca.api.routers.ens import binding_router as ens_binding_router
from orca.api.routers.ens import router as ens_router
from orca.api.routers.evidence import router as evidence_router
from orca.api.routers.federation import router as federation_router
from orca.api.routers.files import router as files_router
from orca.api.routers.fitness import router as fitness_router
from orca.api.routers.identity import router as identity_router
from orca.api.routers.investigations import router as investigations_router
from orca.api.routers.invitations import router as invitations_router
from orca.api.routers.network import router as network_router
from orca.api.routers.normalization import router as normalization_router
from orca.api.routers.operations import operation_router, usage_router
from orca.api.routers.operations import router as operations_router
from orca.api.routers.organizations import router as organizations_router
from orca.api.routers.projects import router as projects_router
from orca.api.routers.prototype import router as prototype_router
from orca.api.routers.reasoning import router as reasoning_router
from orca.api.routers.remote_dispatches import router as remote_dispatches_router
from orca.api.routers.reports import router as reports_router
from orca.api.routers.reviews import router as reviews_router
from orca.api.routers.science import router as science_router
from orca.api.routers.snapshot_requests import router as snapshot_requests_router
from orca.api.routers.snapshots import router as snapshots_router
from orca.api.routers.source_probes import router as source_probes_router
from orca.api.routers.workspace_access import router as workspace_access_router
from orca.config import Settings
from orca.contracts.common import APIMetadata, Liveness, ReadinessReport
from orca.infrastructure.auth.access_logging import install_invitation_redaction
from orca.infrastructure.auth.oidc import OIDCVerifier
from orca.infrastructure.auth.supabase import SupabaseVerifier
from orca.infrastructure.db.engine import create_runtime_engine
from orca.infrastructure.federation.coordinator import load_public_coordinator
from orca.infrastructure.federation.runtime import load_runtime
from orca.infrastructure.storage.composition import snapshot_store, upload_store
from orca.infrastructure.telemetry.http import emit_http
from orca.science.approval_bundle import load_approval_bundle
from orca.science.registry import METHOD_REGISTRY


def create_app(settings: Settings) -> FastAPI:
    install_invitation_redaction()
    app = FastAPI(
        title="ORCA research foundation",
        version="0.2.0",
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    app.add_exception_handler(RequestValidationError, validation_error)  # type: ignore[arg-type]
    if settings.cors_origins or settings.cors_local_development or settings.cors_lan_development:
        development_hosts = []
        if settings.cors_local_development:
            development_hosts.append(r"localhost|127\.0\.0\.1")
        if settings.cors_lan_development:
            development_hosts.append(
                r"10\.(?:[0-9]{1,3}\.){2}[0-9]{1,3}|192\.168\.[0-9]{1,3}\.[0-9]{1,3}|172\.(?:1[6-9]|2[0-9]|3[01])\.[0-9]{1,3}\.[0-9]{1,3}"
            )
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_origins),
            allow_origin_regex=r"^http://(?:" + "|".join(development_hosts) + r")(?::[0-9]{1,5})?$"
            if development_hosts
            else None,
            allow_credentials=False,
            allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "Idempotency-Key",
                "If-Match",
                "X-Request-ID",
                "X-Organization-ID",
            ],
            expose_headers=["ETag", "X-Request-ID"],
        )
    app.state.snapshot_worker_enabled = settings.acquisition_enabled
    app.state.science_registry = METHOD_REGISTRY
    app.state.science_policies = {}
    app.state.science_codebooks = {}
    if settings.review_export_signing_key is not None:
        encoded = settings.review_export_signing_key.get_secret_value()
        raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        app.state.review_export_signing_key = Ed25519PrivateKey.from_private_bytes(raw)
        app.state.review_export_key_id = settings.review_export_key_id
    if settings.science_approval_bundle_file:
        registry, policies, codebooks = load_approval_bundle(settings.science_approval_bundle_file)
        app.state.science_registry = registry
        app.state.science_policies = policies
        app.state.science_codebooks = codebooks
    app.state.source_probes_enabled = settings.source_probes_enabled
    app.state.acquisition_sources = settings.acquisition_sources
    app.state.organization_creation_enabled = settings.organization_creation_enabled
    app.state.invitation_signing_key = settings.invitation_signing_key
    if settings.file_uploads_enabled:
        app.state.upload_store = upload_store(settings)
    if settings.prototype_enabled:
        app.state.prototype_settings = settings
    app.state.agent_onboarding_enabled = settings.agent_onboarding_enabled
    if settings.federation_coordinator_public_key is not None:
        app.state.onboarding_coordinator = load_public_coordinator(settings)
    if settings.network_enabled:
        app.state.network_runtime = load_runtime(settings)
    if settings.research_demo_enabled:
        app.state.demo_snapshot_store = snapshot_store(settings)
    if settings.database_url:
        app.state.runtime_engine = create_runtime_engine(settings.database_url)
    if settings.auth_mode == "supabase" and settings.oidc_issuer and settings.supabase_anon_key:
        app.state.oidc_verifier = SupabaseVerifier(
            settings.oidc_issuer, settings.supabase_anon_key.get_secret_value()
        )
    elif settings.oidc_issuer and settings.oidc_audience and settings.oidc_jwks_url:
        app.state.oidc_verifier = OIDCVerifier(
            settings.oidc_issuer, settings.oidc_audience, settings.oidc_jwks_url
        )
    install_facility(app, settings)
    app.include_router(projects_router)
    app.include_router(identity_router)
    app.include_router(organizations_router)
    app.include_router(workspace_access_router)
    app.include_router(files_router)
    app.include_router(federation_router)
    app.include_router(ens_router)
    app.include_router(ens_binding_router)
    app.include_router(invitations_router)
    app.include_router(catalog_router)
    app.include_router(fitness_router)
    app.include_router(snapshots_router)
    app.include_router(snapshot_requests_router)
    app.include_router(science_router)
    app.include_router(source_probes_router)
    app.include_router(investigations_router)
    app.include_router(remote_dispatches_router)
    app.include_router(evidence_router)
    app.include_router(reviews_router)
    app.include_router(benchmarks_router)
    app.include_router(reports_router)
    app.include_router(operations_router)
    app.include_router(operation_router)
    app.include_router(usage_router)
    if settings.companion_enabled:
        app.include_router(companion_router)
        app.include_router(companion_reply_router)
        if settings.companion_model_enabled and settings.gemini_api_key:
            app.state.companion_model_key = settings.gemini_api_key
            app.state.companion_model_name = settings.gemini_model
            app.state.companion_model_limits = (
                settings.companion_model_user_per_minute,
                settings.companion_model_organization_per_minute,
            )
        app.include_router(preferences_router)
    if settings.research_demo_enabled:
        app.include_router(demo_router)
    if settings.prototype_enabled:
        app.include_router(prototype_router)
        app.include_router(normalization_router)
        app.include_router(reasoning_router)
        install_dashboard(app, settings)
    if settings.prototype_enabled or settings.agent_onboarding_enabled:
        app.include_router(agents_router)
        app.include_router(directory_router)
    if settings.network_enabled:
        app.include_router(network_router)

    @app.middleware("http")
    async def request_id(request: Request, call_next: RequestResponseEndpoint) -> Response:
        request.state.request_id = str(uuid4())
        started = perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            emit_http(request, request.state.request_id, 500, started)
            raise
        emit_http(request, request.state.request_id, response.status_code, started)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["Cache-Control"] = "no-store"
        return response

    def permitted(request: Request) -> bool:
        actual = request.headers.get("Authorization", "")
        expected = "Bearer " + settings.monitoring_token.get_secret_value()
        return secrets.compare_digest(actual.encode(), expected.encode())

    def denied(request: Request) -> JSONResponse:
        response = problem_response(
            Problem(
                type="urn:orca:problem:unauthorized",
                title="Unauthorized",
                status=401,
                detail="Monitoring authorization required",
                code="UNAUTHENTICATED",
                request_id=request.state.request_id,
            )
        )
        response.headers["WWW-Authenticate"] = "Bearer"
        return response

    metadata: dict[str, Any] = {
        "x-orca-phase": "P01",
        "x-orca-implementation-status": "IMPLEMENTED",
    }
    monitor = HTTPBearer(
        scheme_name="MonitoringBearer",
        auto_error=False,
        description="Operational monitoring token; not application user authentication",
    )
    unauthorized = {
        "description": "Monitoring authorization required",
        "content": {"application/problem+json": {"schema": Problem.model_json_schema()}},
    }

    @app.get("/livez", response_model=Liveness, operation_id="get_livez", openapi_extra=metadata)
    def live() -> Liveness:
        return Liveness()

    @app.get(
        "/readyz",
        response_model=ReadinessReport,
        operation_id="get_readyz",
        responses={401: unauthorized, 503: {"model": ReadinessReport}},
        dependencies=[Depends(monitor)],
        openapi_extra=metadata,
    )
    def ready(request: Request) -> Response:
        if not permitted(request):
            return denied(request)
        database_status: Literal["not_implemented", "ready", "unavailable"] = "not_implemented"
        database = getattr(app.state, "runtime_engine", None)
        if database is not None:
            try:
                with database.connect() as connection:
                    connection.execute(text("SELECT 1"))
                database_status = "ready"
            except Exception:
                database_status = "unavailable"
        body = ReadinessReport(
            components={
                "core_backend": "not_implemented",
                "database": database_status,
                "approved_science": "ready" if app.state.science_policies else "unavailable",
            },
            release_profile="research-foundation",
            blocked_gates=["G02"],
        )
        return JSONResponse(body.model_dump(mode="json"), status_code=503)

    @app.get(
        "/v1/meta", response_model=APIMetadata, operation_id="get_meta", openapi_extra=metadata
    )
    def meta() -> APIMetadata:
        return APIMetadata(
            revision="3.2.0-research-scope",
            release_profile="research-foundation",
            enabled_capabilities=[],
        )

    @app.get(
        "/openapi.json",
        operation_id="get_openapi",
        openapi_extra=metadata,
        responses={401: unauthorized},
        dependencies=[] if settings.docs_public else [Depends(monitor)],
    )
    def schema(request: Request) -> Response:
        if not settings.docs_public and not permitted(request):
            return denied(request)
        return JSONResponse(app.openapi())

    return app
