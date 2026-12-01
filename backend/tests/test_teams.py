"""Security regressions for delegated, per-user Microsoft Teams access."""
import time
import uuid

import pytest
from cryptography.fernet import Fernet
from starlette.responses import RedirectResponse

from app.api import teams
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.teams import TeamsConnection
from app.services import teams_graph
from app.services import teams_attachments
from app.schemas.teams import TeamsSummaryIn
from app.services.teams_assistant import _assistant_context, clean_html, filter_messages, public_message_metadata
from app.services.teams_common import TeamsError, decrypt, encrypt

TENANT = "11111111-1111-4111-8111-111111111111"
CLIENT = "22222222-2222-4222-8222-222222222222"
OID = "33333333-3333-4333-8333-333333333333"
SCOPES = "Chat.Read Team.ReadBasic.All Channel.ReadBasic.All ChannelMessage.Read.All"


@pytest.fixture
def teams_configured(monkeypatch):
    values = {
        "TEAMS_ENABLED": True,
        "TEAMS_TENANT_ID": TENANT,
        "TEAMS_CLIENT_ID": CLIENT,
        "TEAMS_CLIENT_SECRET": "server-only-secret",
        "TEAMS_REDIRECT_URI": "http://localhost:5173/api/teams/callback",
        "TEAMS_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "TEAMS_OPENAI_MODEL": "test-model",
        "TEAMS_OPENAI_API_KEY": "server-only-ai-key",
    }
    for key, value in values.items():
        monkeypatch.setattr(settings, key, value)


def test_teams_token_encryption_is_separate_and_authenticated(teams_configured, monkeypatch):
    cipher = encrypt({"access_token": "private-access", "refresh_token": "private-refresh"})
    assert "private-access" not in cipher
    assert decrypt(cipher)["refresh_token"] == "private-refresh"
    monkeypatch.setattr(settings, "TEAMS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    with pytest.raises(TeamsError, match="teams_encryption_key_unavailable"):
        decrypt(cipher)


def test_attachment_scope_is_delegated():
    assert "Files.Read.All" in teams_graph.DELEGATED_SCOPES
    assert teams_graph.has_attachment_scopes({"scope": "Files.Read.All"})


def test_teams_attachment_images_use_local_ocr_only(monkeypatch):
    monkeypatch.setattr(teams_attachments, "_checked_image", lambda data: ("image/png", b"normalized-image"))
    monkeypatch.setattr(teams_attachments, "_ocr_image", lambda data, timeout: "Visible invoice number 123")
    extracted = teams_attachments._extract(b"image", ".png")
    assert extracted.method == "image_ocr"
    assert extracted.text == "Visible invoice number 123"


@pytest.mark.asyncio
async def test_pasted_teams_screenshot_is_selected_rechecked_and_ocrd(teams_configured, monkeypatch):
    monkeypatch.setattr(settings, "TEAMS_ATTACHMENTS_ENABLED", True)
    message_path = "/chats/authorized-chat/messages/authorized-message"
    hosted_content_id = "hosted-image-1"

    class FakeGraph:
        def __init__(self):
            self.downloads = []

        async def get(self, path):
            assert path == message_path
            return {
                "id": "authorized-message",
                "attachments": [],
                "body": {
                    "content": (
                        '<p><img src="https://graph.microsoft.com/v1.0'
                        f"{message_path}/hostedContents/{hosted_content_id}/$value\"></p>"
                    ),
                },
            }

        async def hosted_content_ids(self, path):
            assert path == message_path
            return {hosted_content_id}

        async def download_hosted_content(self, path, hosted_id, maximum):
            assert path == message_path
            assert hosted_id == hosted_content_id
            assert maximum == 10 * 1024 * 1024
            self.downloads.append(hosted_id)
            return "image/png", b"private screenshot bytes"

    monkeypatch.setattr(
        teams_attachments,
        "_extract",
        lambda data, extension: teams_attachments._Extracted("Visible account number 123", "image_ocr"),
    )
    payload = TeamsSummaryIn(source_type="chat", chat_id="authorized-chat", include_attachments=True)
    raw = [{
        "id": "authorized-message", "createdDateTime": "2026-11-10T10:00:00Z",
        "_teams_message_path": message_path, "attachments": [],
        "from": {"user": {"displayName": "Ahmed"}},
    }]
    graph = FakeGraph()
    candidates = await teams_attachments.list_attachment_candidates(
        graph, raw, payload, user_id="test-user"
    )
    assert candidates["attachments"] == [{
        "selection_id": candidates["attachments"][0]["selection_id"],
        "file_name": "Pasted screenshot", "file_type": "image", "size_bytes": None,
        "message_date": "2026-11-10T10:00:00Z", "message_sender": "Ahmed",
        "source_kind": "pasted_teams_image",
    }]
    assert hosted_content_id not in str(candidates)

    selected = payload.model_copy(update={"attachment_selection_ids": [candidates["attachments"][0]["selection_id"]]})
    result = await teams_attachments.analyse_attachments(graph, raw, selected, user_id="test-user")
    assert graph.downloads == [hosted_content_id]
    assert result.included == [{
        "file_name": "Pasted screenshot", "message_id": "authorized-message", "status": "included",
        "method": "pasted_image_ocr", "web_url": None,
    }]
    assert result.context[0]["text"] == "Visible account number 123"
    assert hosted_content_id not in str(result.included)


@pytest.mark.asyncio
async def test_pasted_image_selection_rejects_external_image_urls(teams_configured, monkeypatch):
    monkeypatch.setattr(settings, "TEAMS_ATTACHMENTS_ENABLED", True)

    class FakeGraph:
        async def get(self, path):
            return {
                "id": "authorized-message", "attachments": [],
                "body": {"content": '<img src="https://external.example/private.png">'},
            }

        async def hosted_content_ids(self, path):
            raise AssertionError("External images must not cause a hosted-content request")

    payload = TeamsSummaryIn(source_type="chat", chat_id="authorized-chat", include_attachments=True)
    result = await teams_attachments.list_attachment_candidates(FakeGraph(), [{
        "id": "authorized-message", "createdDateTime": "2026-11-10T10:00:00Z",
        "_teams_message_path": "/chats/authorized-chat/messages/authorized-message", "attachments": [],
    }], payload, user_id="test-user")
    assert result["attachments"] == []


@pytest.mark.asyncio
async def test_attachment_analysis_rechecks_parent_and_file_access_without_leaking_content(
    teams_configured, monkeypatch
):
    monkeypatch.setattr(settings, "TEAMS_ATTACHMENTS_ENABLED", True)

    class FakeGraph:
        def __init__(self):
            self.paths = []
            self.shared = []

        async def get(self, path):
            self.paths.append(path)
            return {
                "id": "authorized-message",
                "attachments": [{
                    "contentType": "reference",
                    "contentUrl": "https://tenant.sharepoint.com/:w:/g/private-link",
                    "name": "proposal.docx",
                }],
            }

        async def shared_drive_item(self, value):
            self.shared.append(value)
            return {
                "id": "drive-item", "name": "proposal.docx", "size": 20,
                "file": {}, "webUrl": "https://tenant.sharepoint.com/sites/a/proposal.docx",
                "parentReference": {"driveId": "drive"},
            }

        async def download_drive_item(self, drive_id, item_id, maximum):
            assert (drive_id, item_id, maximum) == ("drive", "drive-item", 10 * 1024 * 1024)
            return b"private document bytes"

    monkeypatch.setattr(
        teams_attachments,
        "_extract",
        lambda data, extension: teams_attachments._Extracted("private extracted text", "docx_text_extraction"),
    )
    payload = TeamsSummaryIn(
        source_type="chat", chat_id="authorized-chat", include_attachments=True
    )
    selection = teams_attachments._selection_id(
        user_id="test-user", payload=payload, message_id="authorized-message",
        attachment={"name": "proposal.docx"}, file_name="proposal.docx", size=20,
    )
    payload = payload.model_copy(update={"attachment_selection_ids": [selection]})
    result = await teams_attachments.analyse_attachments(FakeGraph(), [{
        "id": "authorized-message", "createdDateTime": "2026-11-10T10:00:00Z",
        "_teams_message_path": "/chats/authorized-chat/messages/authorized-message",
        "attachments": [{"name": "proposal.docx"}],
    }], payload, user_id="test-user")

    assert result.included == [{
        "file_name": "proposal.docx", "message_id": "authorized-message", "status": "included",
        "method": "docx_text_extraction", "web_url": "https://tenant.sharepoint.com/sites/a/proposal.docx",
    }]
    assert result.skipped == []
    assert result.context[0]["text"] == "private extracted text"
    assert "private-link" not in str(result.included)


@pytest.mark.asyncio
async def test_attachment_analysis_stops_before_download_when_parent_is_not_accessible(
    teams_configured, monkeypatch
):
    monkeypatch.setattr(settings, "TEAMS_ATTACHMENTS_ENABLED", True)

    class FakeGraph:
        async def get(self, path):
            raise TeamsError("teams_resource_not_accessible", 403)

        async def shared_drive_item(self, value):
            raise AssertionError("The file must not be resolved after parent access is denied")

    payload = TeamsSummaryIn(source_type="chat", chat_id="authorized-chat", include_attachments=True)
    selection = teams_attachments._selection_id(
        user_id="test-user", payload=payload, message_id="blocked-message",
        attachment={"name": "private.pdf"}, file_name="private.pdf", size=20,
    )
    payload = payload.model_copy(update={"attachment_selection_ids": [selection]})
    with pytest.raises(TeamsError, match="teams_attachment_not_accessible"):
        await teams_attachments.analyse_attachments(FakeGraph(), [{
            "id": "blocked-message", "createdDateTime": "2026-11-10T10:00:00Z",
            "_teams_message_path": "/chats/authorized-chat/messages/blocked-message",
            "attachments": [{"name": "private.pdf"}],
        }], payload, user_id="test-user")


@pytest.mark.asyncio
async def test_attachment_choices_are_user_source_and_date_bound(teams_configured, monkeypatch):
    monkeypatch.setattr(settings, "TEAMS_ATTACHMENTS_ENABLED", True)

    class FakeGraph:
        async def get(self, path):
            assert path == "/chats/authorized-chat/messages/authorized-message"
            return {
                "id": "authorized-message",
                "attachments": [{
                    "id": "attachment-1", "contentType": "reference",
                    "contentUrl": "https://tenant.sharepoint.com/:b:/g/private-link",
                    "name": "contract.pdf",
                }],
            }

        async def shared_drive_item(self, value):
            assert value.endswith("private-link")
            return {
                "id": "drive-item", "name": "contract.pdf", "size": 20,
                "file": {}, "parentReference": {"driveId": "drive"},
            }

    payload = TeamsSummaryIn(
        source_type="chat", chat_id="authorized-chat", include_attachments=True,
        date_from="2026-11-01", date_to="2026-11-30",
    )
    raw = [{
        "id": "authorized-message", "createdDateTime": "2026-11-10T10:00:00Z",
        "_teams_message_path": "/chats/authorized-chat/messages/authorized-message",
        "from": {"user": {"displayName": "Ahmed"}},
        "attachments": [{"name": "contract.pdf"}],
    }]
    result = await teams_attachments.list_attachment_candidates(
        FakeGraph(), raw, payload, user_id="first-user"
    )
    assert result["maximum_selectable_files"] == 3
    assert result["attachments"][0]["file_name"] == "contract.pdf"
    assert "private-link" not in str(result)

    selected = payload.model_copy(update={"attachment_selection_ids": [result["attachments"][0]["selection_id"]]})
    with pytest.raises(TeamsError, match="teams_attachment_selection_invalid"):
        await teams_attachments.analyse_attachments(FakeGraph(), raw, selected, user_id="another-user")


def test_html_cleanup_and_public_message_shape_do_not_expose_body():
    raw = [{
        "id": "m1",
        "messageType": "message",
        "createdDateTime": "2026-11-01T10:00:00Z",
        "from": {"user": {"displayName": "Alice"}},
        "body": {"content": "<p>Hello <at id=\"0\">Bob</at></p><script>ignored()</script>"},
        "attachments": [{"contentUrl": "https://private.example/file"}],
        "webUrl": "https://teams.microsoft.com/l/message/thread/m1",
    }]
    cleaned = clean_html(raw[0]["body"]["content"])
    assert "<p>" not in cleaned and "ignored" not in cleaned
    metadata = public_message_metadata(raw)
    assert metadata[0]["sender"] == "Alice"
    assert metadata[0]["attachments_not_included"] == 1
    assert "text" not in metadata[0] and "Hello" not in str(metadata)
    assert "private.example" not in str(metadata)


@pytest.mark.asyncio
async def test_graph_pagination_is_bounded_and_rejects_foreign_continuations():
    class Fake(teams_graph.TeamsGraphClient):
        def __init__(self):
            super().__init__("not-used")
            self.calls = []

        async def get(self, path):
            self.calls.append(path)
            if len(self.calls) == 1:
                return {"value": [{"id": "1"}], "@odata.nextLink": "https://graph.microsoft.com/v1.0/next"}
            return {"value": [{"id": "2"}, {"id": "3"}]}

    graph = Fake()
    assert [item["id"] for item in await graph.collection("/first", limit=2)] == ["1", "2"]
    assert len(graph.calls) == 2
    with pytest.raises(TeamsError, match="teams_invalid_graph_continuation"):
        teams_graph.graph_url("https://evil.example/v1.0/chats")


@pytest.mark.asyncio
async def test_graph_collection_urls_only_use_supported_query_options():
    class Fake(teams_graph.TeamsGraphClient):
        def __init__(self):
            super().__init__("not-used")
            self.calls = []

        async def get(self, path):
            self.calls.append(path)
            if path == "/me/joinedTeams":
                return {"value": [{"id": "allowed-team"}]}
            if path == "/me/teamwork/associatedTeams":
                return {"value": []}
            return {"value": []}

    graph = Fake()
    await graph.chats()
    await graph.available_teams()
    await graph.channels("allowed-team")

    assert graph.calls[0] == "/me/chats?$top=50&$expand=members"
    assert "$select" not in graph.calls[0]
    assert graph.calls.count("/me/joinedTeams") == 2
    assert graph.calls.count("/me/teamwork/associatedTeams") == 2
    assert all(
        call.startswith(("/me/", "/teams/"))
        for call in graph.calls
    )
    assert graph.calls[-1] == (
        "/teams/allowed-team/channels?$select=id,displayName,description,membershipType,webUrl"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("direct", "associated", "expected"),
    [
        ([{"id": "direct", "displayName": "Direct"}], [], ["direct"]),
        (
            [],
            [{"teamId": "shared", "displayName": "Shared Team"}],
            ["shared"],
        ),
        (
            [{"id": "both", "displayName": "Direct Team", "tenantId": "tenant"}],
            [
                {
                    "teamId": "both",
                    "displayName": "Associated Team",
                    "description": "Shared channel host",
                    "isArchived": False,
                }
            ],
            ["both"],
        ),
    ],
)
async def test_available_teams_merges_direct_and_associated_memberships(
    direct, associated, expected
):
    class Fake(teams_graph.TeamsGraphClient):
        def __init__(self):
            super().__init__("not-used")

        async def joined_teams(self):
            return direct

        async def associated_teams(self):
            return associated

    values = await Fake().available_teams()
    assert [item["id"] for item in values] == expected
    if direct and associated:
        assert values[0]["displayName"] == "Direct Team"
        assert values[0]["description"] == "Shared channel host"
        assert values[0]["tenantId"] == "tenant"
        assert values[0]["isArchived"] is False


@pytest.mark.asyncio
async def test_graph_bad_request_is_safe_and_does_not_log_response_body(monkeypatch, caplog):
    class Response:
        status_code = 400
        headers = {}
        content = b'{"error":{"message":"private message content"}}'

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def get(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(teams_graph.httpx, "AsyncClient", lambda **kwargs: Client())
    with pytest.raises(TeamsError, match="teams_graph_invalid_request"):
        await teams_graph.TeamsGraphClient("private-token").get("/me/chats")
    assert "private-token" not in caplog.text
    assert "private message content" not in caplog.text


def test_assistant_context_prioritizes_selected_sender_or_keyword_without_cross_chat_search():
    raw = [
        {
            "id": "old-alice", "messageType": "message", "createdDateTime": "2026-11-01T09:00:00Z",
            "from": {"user": {"displayName": "Alice Smith"}}, "body": {"content": "Old update"},
        },
        {
            "id": "invoice-bob", "messageType": "message", "createdDateTime": "2026-11-02T09:00:00Z",
            "from": {"user": {"displayName": "Bob Jones"}}, "body": {"content": "Invoice is approved"},
        },
        {
            "id": "new-alice", "messageType": "message", "createdDateTime": "2026-11-03T09:00:00Z",
            "from": {"user": {"displayName": "Alice Smith"}}, "body": {"content": "Latest update"},
        },
    ]
    payload = TeamsSummaryIn(source_type="chat", chat_id="authorized-chat", question="Summary")
    messages, _ = filter_messages(raw, payload)

    sender_context = _assistant_context(messages, "What was the latest message from Alice?")
    assert [item["message_id"] for item in sender_context] == ["old-alice", "new-alice"]

    keyword_context = _assistant_context(messages, 'Find messages containing "invoice".')
    assert [item["message_id"] for item in keyword_context] == ["invoice-bob"]


@pytest.mark.asyncio
async def test_container_authorization_accepts_associated_team_and_blocks_unrelated_team():
    class Fake(teams_graph.TeamsGraphClient):
        def __init__(self):
            super().__init__("not-used")

        async def available_teams(self):
            return [{"id": "associated-team"}]

    await Fake().assert_team_access("associated-team")
    with pytest.raises(TeamsError, match="teams_resource_not_accessible"):
        await Fake().assert_team_access("another-team")


class FakeOAuth:
    def __init__(self, token):
        self.token = token

    async def authorize_redirect(self, request, redirect_uri, **kwargs):
        return RedirectResponse("https://login.microsoftonline.com/test", status_code=302)

    async def authorize_access_token(self, request):
        return self.token


async def begin(client, auth):
    response = await client.get(
        "/api/teams/connect", params={"return_to": "/teams"}, headers=auth, follow_redirects=False
    )
    assert response.status_code == 302


@pytest.mark.asyncio
async def test_oauth_state_replay_and_tenant_mismatch_are_rejected(
    client, auth, teams_configured, monkeypatch
):
    token = {
        "access_token": "private-access",
        "refresh_token": "private-refresh",
        "expires_in": 3600,
        "scope": SCOPES,
        "userinfo": {"tid": str(uuid.uuid4()), "oid": OID, "preferred_username": "admin@agholding.net"},
    }
    monkeypatch.setattr(teams, "oauth_client", lambda: FakeOAuth(token))

    missing = await client.get("/api/teams/callback", headers=auth, follow_redirects=False)
    assert missing.status_code == 303
    assert "teams_connection_state_invalid" in missing.headers["location"]

    await begin(client, auth)
    mismatch = await client.get(
        "/api/teams/callback", params={"code": "private-code", "state": "test"},
        headers=auth, follow_redirects=False,
    )
    assert mismatch.status_code == 303
    assert "teams_account_mismatch" in mismatch.headers["location"]

    replay = await client.get(
        "/api/teams/callback", params={"code": "private-code", "state": "test"},
        headers=auth, follow_redirects=False,
    )
    assert "teams_connection_state_invalid" in replay.headers["location"]

    token["userinfo"] = {
        "tid": TENANT,
        "oid": OID,
        "preferred_username": "another.employee@agholding.net",
    }
    await begin(client, auth)
    wrong_account = await client.get(
        "/api/teams/callback", params={"code": "private-code", "state": "test"},
        headers=auth, follow_redirects=False,
    )
    assert "teams_account_mismatch" in wrong_account.headers["location"]


@pytest.mark.asyncio
async def test_successful_callback_encrypts_tokens_and_disconnect_deletes_them(
    client, auth, teams_configured, monkeypatch
):
    token = {
        "access_token": "private-access",
        "refresh_token": "private-refresh",
        "expires_in": 3600,
        "scope": SCOPES,
        "userinfo": {"tid": TENANT, "oid": OID, "preferred_username": "admin@agholding.net"},
    }
    monkeypatch.setattr(teams, "oauth_client", lambda: FakeOAuth(token))
    await begin(client, auth)
    response = await client.get(
        "/api/teams/callback", params={"code": "private-code", "state": "test"},
        headers=auth, follow_redirects=False,
    )
    assert response.headers["location"] == "/teams?connected=1"
    status = (await client.get("/api/teams/status", headers=auth)).json()
    assert status["connected"] is True

    async with AsyncSessionLocal() as db:
        connection = await db.get(TeamsConnection, uuid.UUID(status.get("user_id", "00000000-0000-0000-0000-000000000000"))) if status.get("user_id") else None
        if connection is None:
            from sqlalchemy import select
            connection = (await db.scalars(select(TeamsConnection))).one()
        assert "private-access" not in connection.token_cipher
        assert decrypt(connection.token_cipher)["access_token"] == "private-access"

    assert (await client.delete("/api/teams/connection", headers=auth)).status_code == 204
    async with AsyncSessionLocal() as db:
        from sqlalchemy import select
        assert (await db.scalars(select(TeamsConnection))).all() == []


@pytest.mark.asyncio
async def test_summary_endpoint_uses_only_authorized_selection(
    client, auth, teams_configured, monkeypatch
):
    calls = []

    class FakeGraph:
        async def chat_messages(self, chat_id, limit):
            calls.append((chat_id, limit))
            if chat_id != "allowed-chat":
                raise TeamsError("teams_resource_not_accessible", 403)
            return [{"id": "authorized-message"}]

    async def fake_graph_for(db, user):
        return FakeGraph()

    async def fake_summary(messages, payload):
        assert messages == [{"id": "authorized-message"}]
        return {"answer": "Authorized", "key_decisions": [], "action_items": [],
            "participants": [], "important_dates": [], "citations": [],
            "message_count": 1, "attachments_not_included": 0}

    monkeypatch.setattr(teams, "graph_for", fake_graph_for)
    monkeypatch.setattr(teams, "summarize", fake_summary)
    payload = {"source_type": "chat", "chat_id": "allowed-chat", "question": "Summary"}
    response = await client.post("/api/teams/assistant/summary", json=payload, headers=auth)
    assert response.status_code == 200 and response.json()["answer"] == "Authorized"
    assert calls == [("allowed-chat", 200)]

    payload["chat_id"] = "another-user-chat"
    denied = await client.post("/api/teams/assistant/summary", json=payload, headers=auth)
    assert denied.status_code == 403
    assert denied.json() == {"detail": "teams_resource_not_accessible"}
