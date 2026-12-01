import asyncio
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.sessions import SessionMiddleware
from starlette.routing import Route

from app.api import (
    activity,
    announcements,
    approvals,
    attachments,
    assets,
    audit,
    analytics,
    ai_help,
    companies,
    branding,
    bookings,
    campaigns,
    calendar,
    cafe,
    cards,
    checklists,
    crm,
    demo,
    intake,
    ideas,
    departments,
    knowledge,
    landing,
    leave,
    lost_found,
    me as me_api,
    people,
    notifications,
    compensation,
    custom_fields,
    hr,
    hr_documents,
    api_tokens,
    approval_workflows,
    benefits,
    backups,
    engagement,
    expenses,
    payroll,
    training,
    webhooks,
    performance,
    phones,
    profiles,
    purchases,
    recruiting,
    reports,
    subscriptions,
    timekeeping,
    pm,
    pm_decisions,
    pm_requirements,
    pm_import,
    pm_mcp,
    pm_reports,
    pm_share,
    pm_tokens,
    pm_workspace,
    products,
    qrcodes,
    service_desk,
    settings as settings_api,
    shares,
    sharepoint,
    sharepoint_compliance,
    shortener,
    signatures,
    tasks,
    teams,
    tracker,
    transfers,
    users,
    visitors,
    views,
    worklog,
    workspace,
)
from app.api.qrcodes import scan_redirect
from app.api.shortener import redirect_short_link
from app.auth.router import router as auth_router
from app.core.config import settings
from app.core.database import get_db
from app.core.permissions import require_enabled, require_feature, require_module
from app.services.storage import ensure_media_root


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Seed defaults and own background jobs for the full application lifetime."""
    from app.core.config import assert_production_secrets
    from app.core.database import AsyncSessionLocal
    from app.services.bootstrap import (
        ensure_default_admin,
        ensure_default_departments,
        ensure_default_leave_types,
    )

    # Fail fast rather than boot production with a forgeable default SECRET_KEY.
    assert_production_secrets(settings)

    async with AsyncSessionLocal() as db:
        # Production starts with only the bootstrap admin; sample departments and
        # leave types remain development/test conveniences.
        await ensure_default_admin(db)
        if settings.ENVIRONMENT != "production":
            await ensure_default_departments(db)
            await ensure_default_leave_types(db)
        if settings.SHAREPOINT_ENABLED:
            from app.services.sharepoint.compliance import (
                reconcile_company_matches, reconcile_optional_fact_reviews,
            )

            await reconcile_company_matches(db)
            await reconcile_optional_fact_reviews(db)
            await db.commit()

    tasks: list[asyncio.Task] = []
    if settings.RUN_SCHEDULER:
        from app.services.scheduler import start_scheduler

        tasks = start_scheduler()
    if settings.SHAREPOINT_ENABLED:
        from app.services.sharepoint.worker import worker_loop

        tasks.append(asyncio.create_task(worker_loop()))
    app.state.scheduler_tasks = tasks
    try:
        # The project tracker's MCP endpoint needs its session manager running.
        async with pm_mcp.running():
            yield
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(
    title=settings.APP_NAME,
    version="0.1.0",
    description="Internal company platform with Azure SSO.",
    lifespan=lifespan,
)


from app.services.sharepoint.common import SharePointError
from app.services.teams_common import TeamsError
from starlette.responses import JSONResponse


@app.exception_handler(SharePointError)
async def sharepoint_error_handler(request: Request, error: SharePointError):
    return JSONResponse({"detail": error.code}, status_code=error.status, headers={"Cache-Control": "no-store"})


@app.exception_handler(TeamsError)
async def teams_error_handler(request: Request, error: TeamsError):
    return JSONResponse({"detail": error.code}, status_code=error.status, headers={"Cache-Control": "no-store"})


@app.middleware("http")
async def private_microsoft_responses(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith(("/api/sharepoint", "/api/teams")):
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        response.headers["Referrer-Policy"] = "no-referrer"
    return response

app.add_middleware(
    SessionMiddleware,
    secret_key=settings.SECRET_KEY,
    https_only=settings.ENVIRONMENT.lower() == "production",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _capture_request_base(request, call_next):
    """Record the public origin of each request so generated links (QR, short
    links, card pages, SSO redirects) use the host the app was actually reached
    on — unless PUBLIC_BASE_URL / FRONTEND_BASE_URL are set explicitly."""
    from app.core.urls import set_request_base

    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    if host:
        set_request_base(f"{proto}://{host}")
    return await call_next(request)


# Serve ONLY genuinely-public media subtrees as static files: card photos and
# company logos, which are embedded as <img> on public pages. Everything else
# under MEDIA_ROOT — HR documents, approval/ticket attachments, expense receipts,
# résumés, personal workspace files, brand documents, and passcode-gated
# marketing assets/brochures — is sensitive and is served exclusively through
# the authenticated (or passcode-enforcing) /api download handlers. Mounting the
# whole MEDIA_ROOT would let anyone fetch those files by path with no auth,
# bypassing every permission, passcode, expiry and revocation check.
ensure_media_root()
_PUBLIC_MEDIA_SUBTREES = ("cards", "brands")
for _sub in _PUBLIC_MEDIA_SUBTREES:
    _dir = Path(settings.MEDIA_ROOT) / _sub
    _dir.mkdir(parents=True, exist_ok=True)
    app.mount(
        f"{settings.MEDIA_URL}/{_sub}",
        StaticFiles(directory=str(_dir)),
        name=f"media-{_sub}",
    )


@app.get("/health", tags=["meta"])
async def health() -> dict:
    return {"status": "ok", "app": settings.APP_NAME}


# ---- API routers (all behind Azure SSO except the explicit /public ones) ----
api_prefix = "/api"


def _mod(key: str):
    """Router-level dependency that gates a feature module by permission."""
    return [Depends(require_module(key))]


def _feat(key: str):
    """Gate a named part of a module: the user needs the module, and both the
    module and the feature must be switched on org-wide."""
    return [Depends(require_feature(key))]


def _on(key: str):
    """Gate only on the org-wide switch, leaving the router's own in-handler
    authorization untouched (used where employees reach their own records)."""
    return [Depends(require_enabled(key))]


# Open to any active, authenticated user (foundational/shared surfaces).
app.include_router(auth_router, prefix=api_prefix)
app.include_router(users.router, prefix=api_prefix)
app.include_router(analytics.router, prefix=api_prefix)
app.include_router(companies.router, prefix=api_prefix)
app.include_router(settings_api.router, prefix=api_prefix)
app.include_router(audit.router, prefix=api_prefix)
app.include_router(activity.router, prefix=api_prefix)
app.include_router(views.router, prefix=api_prefix)
app.include_router(departments.router, prefix=api_prefix)
app.include_router(demo.router, prefix=api_prefix)
app.include_router(notifications.router, prefix=api_prefix)
app.include_router(me_api.router, prefix=api_prefix)
app.include_router(profiles.router, prefix=api_prefix)
app.include_router(hr_documents.router, prefix=api_prefix)
app.include_router(compensation.router, prefix=api_prefix)
app.include_router(performance.router, prefix=api_prefix)
app.include_router(payroll.router, prefix=api_prefix, dependencies=_on("hr.payroll"))
app.include_router(benefits.router, prefix=api_prefix, dependencies=_on("hr.benefits"))
app.include_router(expenses.router, prefix=api_prefix)
app.include_router(training.router, prefix=api_prefix)
app.include_router(engagement.router, prefix=api_prefix)
app.include_router(webhooks.router, prefix=api_prefix)
app.include_router(approval_workflows.router, prefix=api_prefix)
app.include_router(approval_workflows.steps_router, prefix=api_prefix)
app.include_router(api_tokens.router, prefix=api_prefix)
app.include_router(api_tokens.public_router, prefix=api_prefix)
app.include_router(backups.router, prefix=api_prefix)
app.include_router(hr.router, prefix=api_prefix, dependencies=_mod("hr"))
app.include_router(reports.router, prefix=api_prefix, dependencies=_feat("hr.reports"))
app.include_router(recruiting.router, prefix=api_prefix, dependencies=_mod("recruiting"))
app.include_router(custom_fields.router, prefix=api_prefix)
app.include_router(attachments.router, prefix=api_prefix)

# Public (no auth) surfaces.
app.include_router(cards.public_router, prefix=api_prefix)
app.include_router(assets.public_router, prefix=api_prefix)
app.include_router(products.public_router, prefix=api_prefix)
app.include_router(landing.public_router, prefix=api_prefix)
app.include_router(transfers.public_router, prefix=api_prefix)
app.include_router(pm_share.public_router, prefix=api_prefix)
app.include_router(shares.public_router, prefix=api_prefix)
app.include_router(shares.search_router, prefix=api_prefix)
app.include_router(intake.public_router, prefix=api_prefix)
app.include_router(visitors.public_router, prefix=api_prefix)

# Module-gated feature routers (403 unless the user has the permission).
app.include_router(cards.router, prefix=api_prefix, dependencies=_mod("cards"))
app.include_router(assets.router, prefix=api_prefix, dependencies=_mod("marketing_assets"))
app.include_router(branding.router, prefix=api_prefix, dependencies=_mod("branding"))
app.include_router(products.router, prefix=api_prefix, dependencies=_mod("products"))
app.include_router(qrcodes.router, prefix=api_prefix, dependencies=_mod("qrcodes"))
app.include_router(landing.router, prefix=api_prefix, dependencies=_mod("landing_pages"))
app.include_router(signatures.router, prefix=api_prefix, dependencies=_mod("signatures"))
app.include_router(shortener.router, prefix=api_prefix, dependencies=_mod("shortener"))
app.include_router(transfers.router, prefix=api_prefix, dependencies=_mod("transfers"))
app.include_router(tracker.router, prefix=api_prefix, dependencies=_mod("asset_tracker"))
app.include_router(
    phones.router, prefix=api_prefix, dependencies=_feat("asset_tracker.phone_lines")
)
app.include_router(subscriptions.router, prefix=api_prefix, dependencies=_mod("subscriptions"))
app.include_router(timekeeping.router, prefix=api_prefix, dependencies=_mod("attendance"))
app.include_router(crm.router, prefix=api_prefix, dependencies=_mod("crm"))
app.include_router(intake.router, prefix=api_prefix, dependencies=_feat("crm.web_inbox"))
app.include_router(campaigns.router, prefix=api_prefix, dependencies=_mod("campaigns"))
app.include_router(shares.router, prefix=api_prefix, dependencies=_mod("shared"))
app.include_router(tasks.router, prefix=api_prefix, dependencies=_mod("tasks"))
app.include_router(
    checklists.router, prefix=api_prefix, dependencies=_mod("routine_checks")
)
app.include_router(
    checklists.runs_router, prefix=api_prefix, dependencies=_mod("routine_checks")
)
app.include_router(tasks.projects_router, prefix=api_prefix, dependencies=_mod("tasks"))
app.include_router(pm_workspace.router, prefix=api_prefix, dependencies=_mod("projects"))
app.include_router(pm.router, prefix=api_prefix, dependencies=_mod("projects"))
app.include_router(pm_decisions.router, prefix=api_prefix, dependencies=_mod("projects"))
app.include_router(pm_requirements.router, prefix=api_prefix, dependencies=_mod("projects"))
app.include_router(pm_reports.router, prefix=api_prefix, dependencies=_mod("projects"))
app.include_router(pm_import.router, prefix=api_prefix, dependencies=_mod("projects"))
app.include_router(pm_share.router, prefix=api_prefix, dependencies=_mod("projects"))
app.include_router(pm_tokens.router, prefix=api_prefix, dependencies=_mod("projects"))
# AI assistants (MCP, Streamable HTTP). Authenticates its own personal tokens.
app.mount(f"{api_prefix}/mcp", pm_mcp.mcp_asgi_app())
app.router.routes.insert(0, Route(f"{api_prefix}/mcp", endpoint=pm_mcp.mcp_exact_path_app(f"{api_prefix}/mcp"), methods=["GET", "POST", "DELETE"]))
app.include_router(approvals.router, prefix=api_prefix, dependencies=_mod("approvals"))
app.include_router(leave.router, prefix=api_prefix, dependencies=_feat("approvals.leave"))
app.include_router(service_desk.router, prefix=api_prefix, dependencies=_mod("service_desk"))
app.include_router(knowledge.router, prefix=api_prefix, dependencies=_mod("knowledge"))
app.include_router(sharepoint.router, prefix=api_prefix, dependencies=_mod("sharepoint_intelligence"))
app.include_router(sharepoint_compliance.router, prefix=api_prefix, dependencies=_mod("sharepoint_intelligence"))
app.include_router(teams.router, prefix=api_prefix, dependencies=_mod("teams_assistant"))
app.include_router(announcements.router, prefix=api_prefix, dependencies=_mod("announcements"))
app.include_router(people.router, prefix=api_prefix, dependencies=_mod("people_ops"))
app.include_router(worklog.router, prefix=api_prefix, dependencies=_mod("worklog"))
app.include_router(workspace.router, prefix=api_prefix, dependencies=_mod("workspace"))
app.include_router(cafe.router, prefix=api_prefix, dependencies=_mod("cafe"))
app.include_router(bookings.router, prefix=api_prefix, dependencies=_mod("bookings"))
app.include_router(visitors.router, prefix=api_prefix, dependencies=_mod("visitors"))
app.include_router(purchases.router, prefix=api_prefix, dependencies=_mod("purchases"))
app.include_router(calendar.router, prefix=api_prefix, dependencies=_mod("calendar"))
app.include_router(ideas.router, prefix=api_prefix, dependencies=_mod("ideas"))
app.include_router(ai_help.router, prefix=api_prefix, dependencies=_mod("ai_help"))
app.include_router(lost_found.router, prefix=api_prefix, dependencies=_mod("lost_found"))


# ---- Public short-link redirect (feature #8): https://host/s/{code} ----
# GET + HEAD so link previews, uptime checks and crawlers work.
@app.api_route("/s/{code}", methods=["GET", "HEAD"], tags=["url-shortener"])
async def short_link_redirect(
    code: str, request: Request, db: AsyncSession = Depends(get_db)
):
    return await redirect_short_link(code, request, db)


# ---- Dynamic QR scan redirect: https://host/q/{qr_id} ----
@app.api_route("/q/{qr_id}", methods=["GET", "HEAD"], tags=["qr-codes"])
async def qr_scan_redirect(
    qr_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db)
):
    return await scan_redirect(qr_id, request, db)
