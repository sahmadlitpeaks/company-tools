# Microsoft Teams Personal Assistant

The Teams Assistant is an optional, read-only module. Each Company Tools user
connects their own Microsoft work account. The backend uses only that user's
delegated Microsoft Graph token, so Graph applies the same chat, team, channel,
and private-channel access that Microsoft Teams applies to the signed-in user.

This integration is separate from SharePoint Intelligence and from the
`TEAMS_WEBHOOK_URL` outbound notification setting.

## Entra app registration

Create or approve an Entra app registration for the Company Tools backend. Add
these Microsoft Graph **delegated** permissions:

```text
openid
profile
email
offline_access
Chat.Read
Team.ReadBasic.All
Channel.ReadBasic.All
ChannelMessage.Read.All
Files.Read.All
```

`Files.Read.All` is delegated: it allows the connected user to read files they
can already access, and is used only after a user explicitly requests document
analysis for their selected conversation. Do not add application permissions
such as `Chat.Read.All` or application `Files.Read.All`. An Entra
administrator must grant tenant consent where the tenant policy or permission
requires it; `ChannelMessage.Read.All` and `Files.Read.All` may require
administrator consent. Users who connected before the file scope was added must
disconnect and reconnect after consent is granted.

Register these Web redirect URIs exactly:

```text
http://localhost:5173/api/teams/callback
https://workspace.agholding.net/api/teams/callback
```

The URI sent by the app and the URI in Entra must match character-for-character.
Keep the client secret in the backend environment only.

## Backend configuration

For Vite local development, add the following to `backend/.env`:

```dotenv
TEAMS_ENABLED=true
TEAMS_TENANT_ID=<company-tenant-uuid>
TEAMS_CLIENT_ID=<entra-app-client-uuid>
TEAMS_CLIENT_SECRET=<secret-value>
TEAMS_REDIRECT_URI=http://localhost:5173/api/teams/callback
TEAMS_ENCRYPTION_KEY=<fernet-key>
TEAMS_OPENAI_MODEL=<approved-model>
TEAMS_OPENAI_API_KEY=<server-side-api-key>

# Optional attachment analysis. Keep disabled until Graph file consent and
# operational limits are approved.
TEAMS_ATTACHMENTS_ENABLED=false
TEAMS_ATTACHMENTS_MAX_FILES=3
TEAMS_ATTACHMENTS_MAX_FILE_BYTES=10485760
TEAMS_ATTACHMENTS_MAX_PAGES=20
TEAMS_ATTACHMENTS_MAX_TEXT_CHARS=50000
TEAMS_ATTACHMENTS_OCR_TIMEOUT_SECONDS=60
```

Generate a separate Fernet key with:

```powershell
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

For production, use:

```dotenv
TEAMS_REDIRECT_URI=https://workspace.agholding.net/api/teams/callback
```

Run `python -m alembic upgrade head` after deployment and restart the backend.
The feature remains disabled when `TEAMS_ENABLED=false`.

## Security and data flow

1. The authenticated Company Tools user starts `/api/teams/connect`.
2. OAuth state, nonce, and PKCE are handled in the signed backend session.
3. The callback validates the tenant and Microsoft object ID before saving.
4. Access and refresh tokens are encrypted in `teams_connections`, one row per
   Company Tools user.
5. Every list or summary request reloads that user's connection and calls Graph
   with that delegated token. The Team list combines direct Teams
   (`/me/joinedTeams`) and Teams associated through shared channels
   (`/me/teamwork/associatedTeams`), deduplicated by Team ID. Arbitrary
   chat/team/channel IDs are checked for current access before messages are
   read; the integration never queries a tenant-wide Team directory.
6. Messages are fetched into memory with page and count limits. Channel replies
   are included. Teams HTML and system events are removed.
7. Only selected authorized text is sent to the configured AI provider with
   `store=false`. Message bodies are not written to PostgreSQL and are not
   returned by the message-list endpoints.
8. Disconnect deletes the locally stored encrypted credentials. A user or Entra
   administrator can separately revoke the app's Microsoft consent/sessions.

## Asking about a conversation

The user first selects one chat, group chat, or Team channel that Microsoft
Graph returned for their delegated connection. The assistant then fetches a
bounded, current set of text messages only from that selected source for each
question. It does not silently search every company conversation.

Supported questions include concise summaries, decisions and action items,
keyword searches such as `Find messages containing "invoice"`, and latest
message questions such as `What was Ahmed's latest message?`. A latest-message
question prioritizes the named participant's authorized messages before the AI
is called. Results cite the original Teams message when Graph provides a safe
Teams URL.

The browser can show the current page's prior questions and answers to make the
experience conversational. This view is cleared when the source changes or the
page is left; it is not written to PostgreSQL as Teams message history.

## Optional attachment analysis

Attachment analysis is disabled by default and must be explicitly selected for
each question. The user first finds attachments in one selected chat or channel
and date range, then chooses the exact files to include (maximum three by
default). Attachment choices are short-lived and bound to that user, source,
and date range. Before each download, the backend re-reads the parent Teams
message and resolves the file with the connected user's delegated Graph token.

Supported in this version:

```text
PDF (.pdf)
Microsoft Word (.docx)
Images/screenshots (.png, .jpg, .jpeg, .webp)
```

PDF selectable text and DOCX paragraphs/tables are extracted in memory. A
scanned PDF, uploaded image, or screenshot pasted directly into a Teams message
is processed temporarily by the local Tesseract OCR
engine (English and Arabic, where the runtime language data is installed).
Files, extracted text, OCR output, and AI attachment context are never written
to PostgreSQL. Unsupported types—including voice notes, videos, recordings,
Excel, PowerPoint, ZIP files, and legacy `.doc` files—are skipped.

Tesseract OCR extracts visible text, labels, numbers, and notes locally. Charts,
diagrams, layout relationships, and image meaning are not interpreted in this
version. The feature does not send or edit any Teams message or file.

Pasted screenshots are Teams hosted content, not a normal uploaded file. The
assistant discovers them only from the selected source's verified message body,
checks the hosted-content record again through Microsoft Graph with the current
user's delegated token, and downloads only the exact screenshot the user
selects. This does not use SharePoint Intelligence credentials.

## API surface

OAuth and connection:

```text
GET    /api/teams/status
GET    /api/teams/connect?return_to=/teams
GET    /api/teams/callback
DELETE /api/teams/connection
```

Read-only Teams data and assistant:

```text
GET  /api/teams/chats
GET  /api/teams/chats/{chat_id}/messages
GET  /api/teams/teams
GET  /api/teams/teams/{team_id}/channels
GET  /api/teams/teams/{team_id}/channels/{channel_id}/messages
GET  /api/teams/attachments
POST /api/teams/assistant/summary
```

The attachment-list request accepts only a selected source and optional UTC date
range. It returns safe file metadata and short-lived selection IDs; it does not
return file text, download URLs, message text, or Graph responses. The summary
request includes only selected IDs, plus a chat ID or team/channel pair, optional
date range, and question. The response contains an answer, decisions, actions,
participants, important dates, and validated Teams message links when Graph
supplies them.
