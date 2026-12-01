"""Per-user OAuth and read-only endpoints for the Teams Personal Assistant."""
import logging
import time
from typing import Literal
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import RedirectResponse

from app.auth.deps import get_current_user
from app.core.config import settings
from app.core.database import get_db
from app.models.teams import TeamsConnection
from app.schemas.teams import TeamsSummaryIn
from app.services.activity import record
from app.services.teams_assistant import public_message_metadata, summarize
from app.services.teams_common import (
    TeamsError,
    attachments_configured,
    configuration_errors,
    encrypt,
    require_config,
    scope_key,
)
from app.services.teams_graph import (
    TeamsGraphClient,
    delegated_token,
    has_required_scopes,
    oauth_client,
)


async def same_origin(request: Request):
    if request.method not in ("POST", "PUT", "DELETE", "PATCH"):
        return
    origin = request.headers.get("origin")
    allowed = set(settings.cors_origins) | {str(request.base_url).rstrip("/")}
    if settings.PUBLIC_BASE_URL:
        allowed.add(settings.PUBLIC_BASE_URL.rstrip("/"))
    variants = set()
    for item in allowed:
        if "localhost" in item:
            variants.add(item.replace("localhost", "127.0.0.1"))
        elif "127.0.0.1" in item:
            variants.add(item.replace("127.0.0.1", "localhost"))
    allowed |= variants
    if request.headers.get("sec-fetch-site") == "cross-site" or (origin and origin not in allowed):
        raise TeamsError("invalid_request_origin", 403)


router = APIRouter(prefix="/teams", tags=["teams"], dependencies=[Depends(same_origin)])


def connection_return(value: str | None) -> str:
    try:
        target = urlsplit(value or "/teams")
        if target.scheme or target.netloc or target.path != "/teams":
            return "/teams"
        return "/teams"
    except (TypeError, ValueError):
        return "/teams"


def connection_redirect(target: str, error: str | None = None):
    query = {"teams_error" if error else "connected": error or "1"}
    return RedirectResponse(
        connection_return(target) + "?" + urlencode(query),
        status_code=303,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


async def graph_for(db: AsyncSession, user, *, require_attachments: bool = False) -> TeamsGraphClient:
    require_config()
    return TeamsGraphClient(await delegated_token(db, user, require_attachments=require_attachments))


@router.get("/status")
async def status(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    missing = configuration_errors()
    connection = await db.get(TeamsConnection, user.id)
    connected = bool(
        connection
        and connection.tenant_id.lower() == settings.TEAMS_TENANT_ID.lower()
        and connection.client_id.lower() == settings.TEAMS_CLIENT_ID.lower()
        and connection.object_id
        and (not user.azure_oid or connection.object_id.lower() == user.azure_oid.lower())
    )
    return {
        "enabled": settings.TEAMS_ENABLED,
        "configured": not missing,
        "connected": connected,
        "ai_configured": bool(settings.TEAMS_OPENAI_API_KEY and settings.TEAMS_OPENAI_MODEL),
        "attachments_enabled": attachments_configured(),
        "missing": missing if user.is_admin else [],
    }


@router.get("/connect")
async def connect(
    request: Request,
    return_to: str = "/teams",
    user=Depends(get_current_user),
):
    require_config()
    target = connection_return(return_to)
    request.session["teams_user"] = {
        "id": str(user.id),
        "scope": scope_key(),
        "return_to": target,
    }
    try:
        return await oauth_client().authorize_redirect(
            request, settings.TEAMS_REDIRECT_URI, prompt="select_account"
        )
    except Exception:
        request.session.pop("teams_user", None)
        return connection_redirect(target, "teams_connection_failed")


@router.get("/callback")
async def callback(
    request: Request,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    require_config()
    context = request.session.pop("teams_user", None)
    if (
        not isinstance(context, dict)
        or context.get("id") != str(user.id)
        or context.get("scope") != scope_key()
    ):
        return connection_redirect("/teams", "teams_connection_state_invalid")
    target = connection_return(context.get("return_to"))
    stage = "exchange"
    try:
        token = await oauth_client().authorize_access_token(request)
        identity = token.get("userinfo") or {}
        tenant_id = str(identity.get("tid", "")).strip()
        object_id = str(identity.get("oid", "")).strip()
        if tenant_id.lower() != settings.TEAMS_TENANT_ID.lower() or not object_id:
            raise TeamsError("teams_account_mismatch", 403)
        if user.azure_oid and object_id.lower() != user.azure_oid.lower():
            raise TeamsError("teams_account_mismatch", 403)
        microsoft_email = str(
            identity.get("email") or identity.get("preferred_username") or ""
        ).strip().lower()
        if not user.azure_oid and microsoft_email != user.email.strip().lower():
            raise TeamsError("teams_account_mismatch", 403)
        if not token.get("access_token") or not token.get("refresh_token"):
            raise TeamsError("teams_consent_required", 403)
        if not has_required_scopes(token):
            raise TeamsError("teams_consent_required", 403)
        secret = {
            key: token[key]
            for key in ("access_token", "refresh_token", "expires_at", "scope")
            if key in token
        }
        if "expires_at" not in secret:
            secret["expires_at"] = time.time() + int(token.get("expires_in", 3600))
        stage = "save"
        connection = await db.get(TeamsConnection, user.id)
        identity_owner = (
            await db.execute(
                select(TeamsConnection).where(
                    TeamsConnection.tenant_id == tenant_id,
                    TeamsConnection.object_id == object_id,
                    TeamsConnection.user_id != user.id,
                )
            )
        ).scalar_one_or_none()
        if identity_owner:
            raise TeamsError("teams_account_mismatch", 403)
        if connection and (
            connection.tenant_id.lower() != tenant_id.lower()
            or connection.client_id.lower() != settings.TEAMS_CLIENT_ID.lower()
            or connection.object_id.lower() != object_id.lower()
        ):
            raise TeamsError("teams_account_mismatch", 403)
        if not connection:
            connection = TeamsConnection(user_id=user.id, token_version=0)
            db.add(connection)
        connection.tenant_id = tenant_id
        connection.object_id = object_id
        connection.client_id = settings.TEAMS_CLIENT_ID
        connection.token_cipher = encrypt(secret)
        connection.token_version += 1
        record(
            db,
            user=user,
            action="connect",
            entity_type="teams",
            summary="Connected personal Microsoft Teams access",
        )
        await db.commit()
    except TeamsError as error:
        await db.rollback()
        return connection_redirect(target, error.code)
    except Exception as error:
        await db.rollback()
        logging.getLogger(__name__).warning(
            "Teams connection %s failed (%s), user=%s",
            stage,
            type(error).__name__,
            user.id,
        )
        code = "teams_connection_save_failed" if stage == "save" else "teams_connection_failed"
        return connection_redirect(target, code)
    return connection_redirect(target)


@router.delete("/connection", status_code=204)
async def disconnect(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await db.execute(delete(TeamsConnection).where(TeamsConnection.user_id == user.id))
    record(
        db,
        user=user,
        action="disconnect",
        entity_type="teams",
        summary="Disconnected personal Microsoft Teams access",
    )


def _member_names(item: dict) -> list[str]:
    members = item.get("members", [])
    if not isinstance(members, list):
        return []
    return sorted({
        str(member.get("displayName", "")).strip()[:200]
        for member in members
        if isinstance(member, dict) and str(member.get("displayName", "")).strip()
    })


@router.get("/chats")
async def chats(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    values = await (await graph_for(db, user)).chats()
    return [{
        "id": item.get("id"),
        "topic": item.get("topic") or None,
        "chat_type": item.get("chatType") or "unknown",
        "last_updated_at": item.get("lastUpdatedDateTime"),
        "participants": _member_names(item),
    } for item in values if isinstance(item.get("id"), str)]


@router.get("/chats/{chat_id}/messages")
async def chat_messages(
    chat_id: str,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    values = await (await graph_for(db, user)).chat_messages(chat_id, 100)
    return public_message_metadata(values)


@router.get("/teams")
async def available_teams(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    values = await (await graph_for(db, user)).available_teams()
    return [{
        "id": item.get("id"),
        "display_name": str(item.get("displayName") or "Unnamed team")[:200],
        "description": str(item.get("description") or "")[:500],
    } for item in values if isinstance(item.get("id"), str)]


@router.get("/teams/{team_id}/channels")
async def channels(
    team_id: str,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    values = await (await graph_for(db, user)).channels(team_id)
    return [{
        "id": item.get("id"),
        "display_name": str(item.get("displayName") or "Unnamed channel")[:200],
        "description": str(item.get("description") or "")[:500],
        "membership_type": item.get("membershipType") or "standard",
    } for item in values if isinstance(item.get("id"), str)]


@router.get("/teams/{team_id}/channels/{channel_id}/messages")
async def channel_messages(
    team_id: str,
    channel_id: str,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    values = await (await graph_for(db, user)).channel_messages(team_id, channel_id, 100)
    return public_message_metadata(values)


async def source_messages(graph: TeamsGraphClient, payload: TeamsSummaryIn, *, limit: int) -> list[dict]:
    if payload.source_type == "chat":
        return await graph.chat_messages(payload.chat_id or "", limit)
    return await graph.channel_messages(payload.team_id or "", payload.channel_id or "", limit)


@router.get("/attachments")
async def attachment_candidates(
    source_type: Literal["chat", "channel"],
    chat_id: str | None = Query(default=None, min_length=1, max_length=1024),
    team_id: str | None = Query(default=None, min_length=1, max_length=1024),
    channel_id: str | None = Query(default=None, min_length=1, max_length=1024),
    date_from: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    date_to: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # The same strict source/date validation is used by the summary endpoint.
    payload = TeamsSummaryIn(
        source_type=source_type, chat_id=chat_id, team_id=team_id, channel_id=channel_id,
        date_from=date_from, date_to=date_to, question="List attachment choices.",
        include_attachments=True,
    )
    graph = await graph_for(db, user, require_attachments=True)
    messages = await source_messages(graph, payload, limit=200)
    from app.services.teams_attachments import list_attachment_candidates
    return await list_attachment_candidates(graph, messages, payload, user_id=str(user.id))


@router.post("/assistant/summary")
async def assistant_summary(
    payload: TeamsSummaryIn,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    graph = (
        await graph_for(db, user, require_attachments=True)
        if payload.include_attachments
        else await graph_for(db, user)
    )
    messages = await source_messages(graph, payload, limit=200)
    if payload.include_attachments:
        from app.services.teams_attachments import analyse_attachments
        attachments = await analyse_attachments(graph, messages, payload, user_id=str(user.id))
        return await summarize(messages, payload, attachments=attachments)
    return await summarize(messages, payload)
