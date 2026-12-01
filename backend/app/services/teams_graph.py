"""Read-only Microsoft Graph client for delegated Teams data."""
import asyncio
import base64
import json
import logging
import time
from urllib.parse import quote, urlparse

import httpx
from authlib.integrations.starlette_client import OAuth
from sqlalchemy import select, update

from app.core.config import settings
from app.models.teams import TeamsConnection
from app.services.teams_common import TeamsError, decrypt, encrypt

GRAPH = "https://graph.microsoft.com/v1.0"
DELEGATED_SCOPES = (
    "openid profile email offline_access Chat.Read Team.ReadBasic.All "
    "Channel.ReadBasic.All ChannelMessage.Read.All Files.Read.All"
)
REQUIRED_GRAPH_SCOPES = {
    "Chat.Read", "Team.ReadBasic.All", "Channel.ReadBasic.All", "ChannelMessage.Read.All"
}
REQUIRED_ATTACHMENT_SCOPES = {"Files.Read.All"}
logger = logging.getLogger(__name__)


def _trusted_microsoft_file_host(hostname: str | None) -> bool:
    host = (hostname or "").lower()
    return host.endswith((".sharepoint.com", ".sharepoint-df.com", ".1drv.com", ".onedrive.com"))


def graph_url(path: str) -> str:
    if not isinstance(path, str):
        raise TeamsError("teams_invalid_graph_continuation", 502)
    url = path if path.startswith("https://") else GRAPH + path
    parsed = urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "graph.microsoft.com"
        or not parsed.path.startswith("/v1.0/")
        or parsed.fragment
        or parsed.username
    ):
        raise TeamsError("teams_invalid_graph_continuation", 502)
    return url


def oauth_client():
    registry = OAuth()
    registry.register(
        name="teams",
        client_id=settings.TEAMS_CLIENT_ID,
        client_secret=settings.TEAMS_CLIENT_SECRET,
        server_metadata_url=(
            f"https://login.microsoftonline.com/{settings.TEAMS_TENANT_ID}"
            "/v2.0/.well-known/openid-configuration"
        ),
        client_kwargs={"scope": DELEGATED_SCOPES, "code_challenge_method": "S256"},
    )
    return registry.teams


def has_required_scopes(token: dict) -> bool:
    granted = {part for part in str(token.get("scope", "")).split() if part}
    return REQUIRED_GRAPH_SCOPES.issubset(granted)


def has_attachment_scopes(token: dict) -> bool:
    granted = {part for part in str(token.get("scope", "")).split() if part}
    return REQUIRED_ATTACHMENT_SCOPES.issubset(granted)


async def refresh_token(refresh: str) -> dict:
    url = (
        f"https://login.microsoftonline.com/{settings.TEAMS_TENANT_ID}"
        "/oauth2/v2.0/token"
    )
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            response = await client.post(
                url,
                data={
                    "client_id": settings.TEAMS_CLIENT_ID,
                    "client_secret": settings.TEAMS_CLIENT_SECRET,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh,
                    "scope": DELEGATED_SCOPES,
                },
            )
        if response.status_code != 200:
            raise TeamsError("teams_connection_expired", 401)
        token = response.json()
        if not isinstance(token.get("access_token"), str):
            raise TeamsError("teams_invalid_microsoft_response", 502)
        if not has_required_scopes(token):
            raise TeamsError("teams_consent_required", 403)
        token["expires_at"] = time.time() + int(token.get("expires_in", 3600))
        return token
    except TeamsError:
        raise
    except (httpx.HTTPError, ValueError, TypeError):
        raise TeamsError("teams_microsoft_unavailable", 503) from None


async def delegated_token(db, user, *, require_attachments: bool = False) -> str:
    connection = await db.get(TeamsConnection, user.id)
    if (
        not connection
        or connection.tenant_id.lower() != settings.TEAMS_TENANT_ID.lower()
        or connection.client_id.lower() != settings.TEAMS_CLIENT_ID.lower()
        or not connection.object_id
    ):
        raise TeamsError("teams_connection_required", 401)
    if user.azure_oid and connection.object_id.lower() != user.azure_oid.lower():
        raise TeamsError("teams_account_mismatch", 403)
    token = decrypt(connection.token_cipher)
    if token.get("expires_at", 0) <= time.time() + 60:
        if not token.get("refresh_token"):
            raise TeamsError("teams_connection_expired", 401)
        refreshed = await refresh_token(token["refresh_token"])
        refreshed.setdefault("refresh_token", token["refresh_token"])
        result = await db.execute(
            update(TeamsConnection)
            .where(
                TeamsConnection.user_id == user.id,
                TeamsConnection.token_version == connection.token_version,
            )
            .values(
                token_cipher=encrypt(refreshed),
                token_version=connection.token_version + 1,
            )
        )
        if result.rowcount:
            await db.commit()
            token = refreshed
        else:
            await db.rollback()
            current = (
                await db.execute(select(TeamsConnection).where(TeamsConnection.user_id == user.id))
            ).scalar_one_or_none()
            if not current:
                raise TeamsError("teams_connection_required", 401)
            token = decrypt(current.token_cipher)
    if require_attachments and not has_attachment_scopes(token):
        raise TeamsError("teams_attachment_consent_required", 403)
    access = token.get("access_token")
    if not isinstance(access, str) or not access:
        raise TeamsError("teams_connection_expired", 401)
    return access


class TeamsGraphClient:
    def __init__(self, token: str):
        self.token = token

    async def get(self, path: str) -> dict:
        url = graph_url(path)
        for attempt in range(3):
            try:
                async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
                    response = await client.get(
                        url, headers={"Authorization": f"Bearer {self.token}"}
                    )
                if response.status_code == 401:
                    raise TeamsError("teams_connection_expired", 401)
                if response.status_code == 403:
                    raise TeamsError("teams_consent_or_access_denied", 403)
                if response.status_code == 404:
                    raise TeamsError("teams_resource_not_accessible", 403)
                if response.status_code == 400:
                    # Do not log the Graph URL, response body, or token. URLs can contain
                    # opaque Teams identifiers and Graph errors can echo request details.
                    logger.warning("Teams Graph rejected a delegated read request (HTTP 400)")
                    raise TeamsError("teams_graph_invalid_request", 502)
                if response.status_code in (429, 503):
                    retry = response.headers.get("Retry-After", "1")
                    delay = int(retry) if retry.isdigit() else 2 ** attempt
                    if attempt == 2 or delay > 15:
                        raise TeamsError("teams_graph_throttled", 503)
                    await asyncio.sleep(max(1, delay))
                    continue
                if response.status_code != 200 or len(response.content) > 4 * 1024 * 1024:
                    logger.warning(
                        "Teams Graph delegated read failed with unexpected HTTP status %s",
                        response.status_code,
                    )
                    raise TeamsError("teams_graph_request_failed", 502)
                data = json.loads(response.content)
                if not isinstance(data, dict):
                    raise ValueError()
                return data
            except TeamsError:
                raise
            except (httpx.HTTPError, ValueError, TypeError):
                raise TeamsError("teams_graph_unavailable", 503) from None
        raise TeamsError("teams_graph_unavailable", 503)

    async def shared_drive_item(self, share_url: str) -> dict:
        """Resolve a file reference returned by a freshly-read Teams message.

        A Teams file attachment contains a SharePoint/OneDrive sharing URL, not
        a Graph item ID. Resolving it through `/shares` is a live delegated
        permission check and avoids trusting a caller supplied Drive ID.
        """
        parsed = urlparse(share_url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or not _trusted_microsoft_file_host(parsed.hostname)
        ):
            raise TeamsError("teams_attachment_not_accessible", 403)
        encoded = base64.urlsafe_b64encode(share_url.encode()).decode().rstrip("=")
        value = await self.get(
            "/shares/u!" + encoded + "/driveItem?"
            "$select=id,name,size,file,webUrl,parentReference"
        )
        parent = value.get("parentReference")
        if not isinstance(parent, dict) or not isinstance(parent.get("driveId"), str):
            raise TeamsError("teams_attachment_not_accessible", 403)
        if not isinstance(value.get("id"), str) or not isinstance(value.get("file"), dict):
            raise TeamsError("teams_attachment_not_accessible", 403)
        return value

    async def download_drive_item(self, drive_id: str, item_id: str, maximum: int) -> bytes:
        """Bounded download of a Graph-verified drive item without logging URLs."""
        if not drive_id or not item_id or maximum <= 0:
            raise TeamsError("teams_attachment_not_accessible", 403)
        url = graph_url(
            f"/drives/{quote(drive_id, safe='')}/items/{quote(item_id, safe='')}/content"
        )
        try:
            async with httpx.AsyncClient(timeout=45, follow_redirects=False) as client:
                response = await client.get(url, headers={"Authorization": f"Bearer {self.token}"})
                if response.status_code == 401:
                    raise TeamsError("teams_connection_expired", 401)
                if response.status_code in (403, 404):
                    raise TeamsError("teams_attachment_not_accessible", 403)
                if response.status_code not in (301, 302, 303, 307, 308):
                    raise TeamsError("teams_attachment_download_failed", 502)
                location = response.headers.get("location")
                parsed = urlparse(location or "")
                # Graph generates this short-lived download URL. No bearer token
                # is forwarded to it, and it must still be HTTPS with no userinfo.
                if (
                    parsed.scheme != "https"
                    or not _trusted_microsoft_file_host(parsed.hostname)
                    or parsed.username
                    or parsed.password
                ):
                    raise TeamsError("teams_attachment_download_failed", 502)
                async with client.stream("GET", location) as download:
                    if download.status_code != 200:
                        raise TeamsError("teams_attachment_download_failed", 502)
                    declared = download.headers.get("content-length")
                    if declared and (not declared.isdigit() or int(declared) > maximum):
                        raise TeamsError("teams_attachment_too_large", 422)
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in download.aiter_bytes():
                        total += len(chunk)
                        if total > maximum:
                            raise TeamsError("teams_attachment_too_large", 422)
                        chunks.append(chunk)
                    return b"".join(chunks)
        except TeamsError:
            raise
        except httpx.HTTPError:
            raise TeamsError("teams_attachment_download_failed", 502) from None

    async def hosted_content_ids(self, message_path: str) -> set[str]:
        """List hosted content owned by one already-authorized Teams message.

        Teams uses hosted content for images pasted into a message.  The
        message path always comes from a fresh Graph message read, rather than
        from the browser, and the returned IDs are used only as a second live
        ownership check before a download.
        """
        values = await self.collection(f"{message_path}/hostedContents", limit=50)
        return {
            value["id"] for value in values
            if isinstance(value.get("id"), str) and value["id"]
        }

    async def download_hosted_content(
        self, message_path: str, hosted_content_id: str, maximum: int
    ) -> tuple[str, bytes]:
        """Download bounded image bytes owned by a verified Teams message."""
        if not message_path or not hosted_content_id or maximum <= 0:
            raise TeamsError("teams_attachment_not_accessible", 403)
        url = graph_url(
            f"{message_path}/hostedContents/{quote(hosted_content_id, safe='')}/$value"
        )
        try:
            async with httpx.AsyncClient(timeout=45, follow_redirects=False) as client:
                async with client.stream(
                    "GET", url, headers={"Authorization": f"Bearer {self.token}"}
                ) as response:
                    if response.status_code == 401:
                        raise TeamsError("teams_connection_expired", 401)
                    if response.status_code in (403, 404):
                        raise TeamsError("teams_attachment_not_accessible", 403)
                    if response.status_code != 200:
                        raise TeamsError("teams_attachment_download_failed", 502)
                    declared = response.headers.get("content-length")
                    if declared and (not declared.isdigit() or int(declared) > maximum):
                        raise TeamsError("teams_attachment_too_large", 422)
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > maximum:
                            raise TeamsError("teams_attachment_too_large", 422)
                        chunks.append(chunk)
                    return response.headers.get("content-type", "").lower(), b"".join(chunks)
        except TeamsError:
            raise
        except httpx.HTTPError:
            raise TeamsError("teams_attachment_download_failed", 502) from None

    async def collection(self, path: str, *, limit: int, max_pages: int = 10) -> list[dict]:
        items: list[dict] = []
        next_link: str | None = path
        seen: set[str] = set()
        for _ in range(max_pages):
            if not next_link or next_link in seen or len(items) >= limit:
                break
            seen.add(next_link)
            page = await self.get(next_link)
            values = page.get("value", [])
            if not isinstance(values, list):
                raise TeamsError("teams_invalid_microsoft_response", 502)
            items.extend(item for item in values if isinstance(item, dict))
            candidate = page.get("@odata.nextLink")
            next_link = candidate if isinstance(candidate, str) else None
        return items[:limit]

    async def chats(self) -> list[dict]:
        return await self.collection(
            # Microsoft Graph List chats supports $top and $expand, but not
            # $select. Asking for $select causes Graph to return HTTP 400.
            "/me/chats?$top=50&$expand=members",
            limit=200,
        )

    async def assert_chat_access(self, chat_id: str) -> None:
        value = await self.get(f"/chats/{quote(chat_id, safe='')}")
        if value.get("id") != chat_id:
            raise TeamsError("teams_resource_not_accessible", 403)

    async def joined_teams(self) -> list[dict]:
        # List joinedTeams does not support OData query parameters.
        return await self.collection(
            "/me/joinedTeams", limit=200
        )

    async def associated_teams(self) -> list[dict]:
        # Associated teams include a host team when the user is a member of one
        # of its shared channels. This remains scoped to /me, never the tenant.
        return await self.collection("/me/teamwork/associatedTeams", limit=200)

    async def available_teams(self) -> list[dict]:
        """Return this delegated user's direct and associated Teams once each."""
        direct = await self.joined_teams()
        associated = await self.associated_teams()
        merged: dict[str, dict] = {}
        for item in [*direct, *associated]:
            # associatedTeamInfo uses teamId while a Team object uses id.
            team_id = item.get("id") or item.get("teamId")
            if not isinstance(team_id, str) or not team_id:
                continue
            normalized = {**item, "id": team_id}
            existing = merged.get(team_id)
            if existing is None:
                merged[team_id] = normalized
                continue
            # Keep direct Team fields and fill only values it did not provide.
            for key, value in normalized.items():
                if value not in (None, "", [], {}) and existing.get(key) in (None, "", [], {}):
                    existing[key] = value
        return list(merged.values())

    async def assert_team_access(self, team_id: str) -> None:
        if not any(item.get("id") == team_id for item in await self.available_teams()):
            raise TeamsError("teams_resource_not_accessible", 403)

    async def channels(self, team_id: str) -> list[dict]:
        await self.assert_team_access(team_id)
        # List channels supports $select but not $top.
        return await self.collection(
            f"/teams/{quote(team_id, safe='')}/channels?"
            "$select=id,displayName,description,membershipType,webUrl",
            limit=200,
        )

    async def assert_channel_access(self, team_id: str, channel_id: str) -> None:
        if not any(item.get("id") == channel_id for item in await self.channels(team_id)):
            raise TeamsError("teams_resource_not_accessible", 403)

    async def chat_messages(self, chat_id: str, limit: int = 200) -> list[dict]:
        await self.assert_chat_access(chat_id)
        path = f"/chats/{quote(chat_id, safe='')}/messages?$top=50"
        values = await self.collection(
            path, limit=limit
        )
        message_prefix = f"/chats/{quote(chat_id, safe='')}/messages/"
        return [
            {**item, "_teams_message_path": message_prefix + quote(item["id"], safe="")}
            for item in values
            if isinstance(item.get("id"), str)
        ]

    async def channel_messages(self, team_id: str, channel_id: str, limit: int = 200) -> list[dict]:
        await self.assert_channel_access(team_id, channel_id)
        roots = await self.collection(
            f"/teams/{quote(team_id, safe='')}/channels/{quote(channel_id, safe='')}"
            "/messages?$top=50&$expand=replies",
            limit=limit,
        )
        result: list[dict] = []
        for root in roots:
            root_id = root.get("id")
            if not isinstance(root_id, str):
                continue
            message_prefix = (
                f"/teams/{quote(team_id, safe='')}/channels/{quote(channel_id, safe='')}"
                f"/messages/{quote(root_id, safe='')}"
            )
            result.append({**root, "_teams_message_path": message_prefix})
            replies = root.get("replies", [])
            if isinstance(replies, list):
                result.extend(
                    {
                        **reply,
                        "_teams_message_path": (
                            message_prefix + "/replies/" + quote(reply["id"], safe="")
                        ),
                    }
                    for reply in replies
                    if isinstance(reply, dict) and isinstance(reply.get("id"), str)
                )
            if len(result) >= limit:
                break
        return result[:limit]
