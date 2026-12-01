"""Ephemeral, delegated Teams attachment extraction.

This module deliberately does not write files or extracted content to the
database. It accepts only messages returned by a freshly-authorized Graph read,
then re-reads every parent message and resolves its file through Graph before
downloading a bounded byte stream.
"""
from __future__ import annotations

import asyncio
import html
import io
import re
import subprocess
import zipfile
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlparse

from itsdangerous import BadData, SignatureExpired, URLSafeTimedSerializer
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from app.core.config import settings
from app.schemas.teams import TeamsSummaryIn
from app.services.teams_common import TeamsError, attachments_configured
from app.services.teams_graph import TeamsGraphClient, _trusted_microsoft_file_host

_SUPPORTED = {".pdf": "pdf", ".docx": "docx", ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image"}
_MAX_PIXELS = 10_000_000
_MAX_DOCX_ARCHIVE_FILES = 4_000
_MAX_DOCX_ARCHIVE_BYTES = 80 * 1024 * 1024
_MAX_ATTACHMENT_CHOICES = 100
_SELECTION_MAX_AGE_SECONDS = 15 * 60
_HOSTED_IMAGE_SOURCE = re.compile(r"<img\b[^>]*\bsrc\s*=\s*([\"'])(?P<url>.*?)\1", re.IGNORECASE)
_HOSTED_IMAGE_RELATIVE = re.compile(r"^\.\./hostedContents/(?P<id>[^/?#]+)/\$value$", re.IGNORECASE)
_HOSTED_IMAGE_GRAPH = re.compile(r"/hostedContents/(?P<id>[^/?#]+)/\$value$", re.IGNORECASE)
_HOSTED_IMAGE_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}


@dataclass
class _Extracted:
    text: str
    method: str


@dataclass
class AttachmentAnalysis:
    context: list[dict]
    included: list[dict]
    skipped: list[dict]
    attachment_count: int


def _safe_file_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    parsed = urlparse(value)
    if (
        parsed.scheme == "https"
        and parsed.hostname
        and not parsed.username
        and not parsed.password
        and _trusted_microsoft_file_host(parsed.hostname)
    ):
        return value
    return None


def _source_claim(payload: TeamsSummaryIn) -> dict[str, str | None]:
    """Bind an opaque attachment choice to one user, source and date range."""
    return {
        "type": payload.source_type,
        "chat": payload.chat_id,
        "team": payload.team_id,
        "channel": payload.channel_id,
        "from": payload.date_from,
        "to": payload.date_to,
    }


def _selection_serializer() -> URLSafeTimedSerializer:
    # SECRET_KEY also signs the authenticated application session.  The separate
    # salt makes a selection token unusable as a session token (and vice versa).
    return URLSafeTimedSerializer(settings.SECRET_KEY, salt="teams-attachment-selection-v1")


def _selection_id(
    *, user_id: str, payload: TeamsSummaryIn, message_id: str, attachment: dict | None,
    file_name: str, size: int, attachment_index: int = 0,
    source_kind: str = "file_attachment", hosted_content_id: str | None = None,
) -> str:
    attachment_id = attachment.get("id") if isinstance(attachment, dict) else None
    return _selection_serializer().dumps({
        "v": 2,
        "u": user_id,
        "s": _source_claim(payload),
        "m": message_id,
        "k": source_kind,
        "a": attachment_id if isinstance(attachment_id, str) else None,
        "h": hosted_content_id if isinstance(hosted_content_id, str) else None,
        "i": attachment_index,
        # This is a signed opaque value returned only to its creator.  It never
        # contains the attachment content URL, Graph token or download URL.
        "n": file_name,
        "o": str((attachment or {}).get("name") or file_name or "Attachment")[:255],
        "z": size,
    })


def _load_selections(values: list[str], *, user_id: str, payload: TeamsSummaryIn) -> list[dict]:
    expected = _source_claim(payload)
    claims: list[dict] = []
    for value in values:
        try:
            claim = _selection_serializer().loads(value, max_age=_SELECTION_MAX_AGE_SECONDS)
        except (BadData, SignatureExpired):
            raise TeamsError("teams_attachment_selection_invalid", 403) from None
        if (
            not isinstance(claim, dict) or claim.get("v") != 2 or claim.get("u") != user_id
            or claim.get("s") != expected or not isinstance(claim.get("m"), str)
            or not isinstance(claim.get("n"), str) or not isinstance(claim.get("o"), str)
            or not isinstance(claim.get("z"), int) or not isinstance(claim.get("i"), int)
            or claim.get("k") not in {"file_attachment", "pasted_teams_image"}
        ):
            raise TeamsError("teams_attachment_selection_invalid", 403)
        if claim["k"] == "pasted_teams_image" and not isinstance(claim.get("h"), str):
            raise TeamsError("teams_attachment_selection_invalid", 403)
        claims.append(claim)
    return claims


def _date_in_range(value: object, payload: TeamsSummaryIn) -> bool:
    if not isinstance(value, str):
        return False
    try:
        created = datetime.fromisoformat(value.replace("Z", "+00:00"))
        created = created if created.tzinfo else created.replace(tzinfo=timezone.utc)
        start = (
            datetime.combine(datetime.fromisoformat(payload.date_from).date(), time.min, timezone.utc)
            if payload.date_from else None
        )
        end = (
            datetime.combine(
                datetime.fromisoformat(payload.date_to).date() + timedelta(days=1),
                time.min,
                timezone.utc,
            ) if payload.date_to else None
        )
        return (not start or created >= start) and (not end or created < end)
    except ValueError:
        return False


def _skip(file_name: str, reason: str) -> dict:
    return {"file_name": file_name[:255] or "Attachment", "status": "skipped", "reason": reason}


def _bounded_add(parts: list[str], value: str, maximum: int) -> None:
    value = re.sub(r"\s+", " ", value).strip()
    if not value:
        return
    remaining = maximum - sum(len(part) for part in parts)
    if remaining <= 0:
        return
    parts.append(value[:remaining])


def _ocr_image(data: bytes, timeout: int) -> str:
    try:
        result = subprocess.run(
            ["tesseract", "stdin", "stdout", "-l", "eng+ara", "--psm", "6"],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise TeamsError("teams_attachment_processing_timed_out", 422) from None
    except FileNotFoundError:
        raise TeamsError("teams_attachment_ocr_unavailable", 503) from None
    if result.returncode:
        raise TeamsError("teams_attachment_ocr_failed", 422)
    return result.stdout.decode("utf-8", errors="replace").strip()


def _checked_image(data: bytes) -> tuple[str, bytes]:
    try:
        from PIL import Image, UnidentifiedImageError
        with Image.open(io.BytesIO(data)) as image:
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > _MAX_PIXELS:
                raise TeamsError("teams_attachment_too_large", 422)
            image.load()
            output = io.BytesIO()
            image.convert("RGB").save(output, format="PNG", optimize=True)
            return "image/png", output.getvalue()
    except TeamsError:
        raise
    except (UnidentifiedImageError, OSError, ValueError):
        raise TeamsError("teams_attachment_unreadable", 422) from None


def _extract_pdf(data: bytes, maximum: int, pages: int, timeout: int) -> _Extracted:
    try:
        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted:
            raise TeamsError("teams_attachment_encrypted", 422)
        if len(reader.pages) > pages:
            raise TeamsError("teams_attachment_page_limit", 422)
        text: list[str] = []
        for page in reader.pages:
            _bounded_add(text, page.extract_text() or "", maximum)
    except TeamsError:
        raise
    except (PdfReadError, OSError, ValueError):
        raise TeamsError("teams_attachment_unreadable", 422) from None

    had_direct_text = bool(text)
    # A scanned PDF has no selectable text. Render its bounded pages in memory
    # for local OCR only; rendered pixels are never sent to an AI provider.
    if not text:
        try:
            import fitz
            document = fitz.open(stream=data, filetype="pdf")
            try:
                for page in document:
                    pixmap = page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5), alpha=False)
                    if pixmap.width * pixmap.height > _MAX_PIXELS:
                        raise TeamsError("teams_attachment_too_large", 422)
                    rendered = pixmap.tobytes("png")
                    _bounded_add(text, _ocr_image(rendered, timeout), maximum)
            finally:
                document.close()
        except TeamsError:
            raise
        except Exception:
            raise TeamsError("teams_attachment_unreadable", 422) from None
    if not text:
        raise TeamsError("teams_attachment_unreadable", 422)
    return _Extracted(
        "\n".join(text)[:maximum],
        "pdf_text_extraction" if had_direct_text else "pdf_ocr",
    )


def _validate_docx(data: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > _MAX_DOCX_ARCHIVE_FILES or sum(item.file_size for item in entries) > _MAX_DOCX_ARCHIVE_BYTES:
                raise TeamsError("teams_attachment_unreadable", 422)
            for item in entries:
                if item.file_size > 20 * 1024 * 1024 or item.file_size > max(1, item.compress_size) * 200:
                    raise TeamsError("teams_attachment_unreadable", 422)
    except TeamsError:
        raise
    except (zipfile.BadZipFile, OSError):
        raise TeamsError("teams_attachment_unreadable", 422) from None


def _extract_docx(data: bytes, maximum: int) -> _Extracted:
    _validate_docx(data)
    try:
        from docx import Document
        document = Document(io.BytesIO(data))
        text: list[str] = []
        for paragraph in document.paragraphs:
            _bounded_add(text, paragraph.text, maximum)
        for table in document.tables:
            for row in table.rows:
                _bounded_add(text, " | ".join(cell.text for cell in row.cells), maximum)
    except TeamsError:
        raise
    except (OSError, ValueError, KeyError):
        raise TeamsError("teams_attachment_unreadable", 422) from None
    if not text:
        raise TeamsError("teams_attachment_unreadable", 422)
    return _Extracted("\n".join(text)[:maximum], "docx_text_extraction")


def _extract(data: bytes, extension: str) -> _Extracted:
    maximum = settings.TEAMS_ATTACHMENTS_MAX_TEXT_CHARS
    if extension == ".pdf":
        return _extract_pdf(
            data,
            maximum,
            settings.TEAMS_ATTACHMENTS_MAX_PAGES,
            settings.TEAMS_ATTACHMENTS_OCR_TIMEOUT_SECONDS,
        )
    if extension == ".docx":
        return _extract_docx(data, maximum)
    _mime, normalized = _checked_image(data)
    text = _ocr_image(normalized, settings.TEAMS_ATTACHMENTS_OCR_TIMEOUT_SECONDS)[:maximum]
    if not text:
        raise TeamsError("teams_attachment_unreadable", 422)
    return _Extracted(text, "image_ocr")


async def _verified_message(graph: TeamsGraphClient, raw: dict) -> dict:
    path = raw.get("_teams_message_path")
    message_id = raw.get("id")
    if not isinstance(path, str) or not isinstance(message_id, str):
        raise TeamsError("teams_attachment_not_accessible", 403)
    try:
        message = await graph.get(path)
    except TeamsError as error:
        if error.code in {"teams_consent_or_access_denied", "teams_resource_not_accessible"}:
            raise TeamsError("teams_attachment_not_accessible", 403) from None
        raise
    if message.get("id") != message_id:
        raise TeamsError("teams_attachment_not_accessible", 403)
    return message


def _matching_attachment(message: dict, claim: dict) -> dict:
    """Find the signed attachment again in a freshly-read parent message."""
    if claim.get("k") != "file_attachment":
        raise TeamsError("teams_attachment_not_accessible", 403)
    attachments = message.get("attachments")
    if not isinstance(attachments, list):
        raise TeamsError("teams_attachment_not_accessible", 403)
    for index, attachment in enumerate(attachments):
        if not isinstance(attachment, dict) or attachment.get("contentType") != "reference":
            continue
        if isinstance(claim.get("a"), str):
            if attachment.get("id") == claim["a"]:
                return attachment
        elif index == claim["i"] and str(attachment.get("name") or "Attachment")[:255] == claim["o"]:
            return attachment
    raise TeamsError("teams_attachment_not_accessible", 403)


def _claim_matches_attachment(attachment: dict, claim: dict, *, attachment_index: int) -> bool:
    if claim.get("k") != "file_attachment" or attachment.get("contentType") != "reference":
        return False
    if isinstance(claim.get("a"), str):
        return attachment.get("id") == claim["a"]
    return attachment_index == claim["i"] and str(attachment.get("name") or "Attachment")[:255] == claim["o"]


def _safe_sender(raw: dict) -> str:
    sender = raw.get("from")
    if not isinstance(sender, dict):
        return "Unknown participant"
    source = sender.get("user") or sender.get("application") or sender.get("device") or {}
    return str(source.get("displayName") or "Unknown participant").strip()[:200]


def _referenced_hosted_image_ids(message: dict) -> set[str]:
    """Return image IDs referenced in a verified message body only.

    Hosted-content metadata does not reliably identify image media type.  This
    parser therefore accepts only IDs used by an HTML image tag (or Teams'
    relative hosted-content image form).  The caller still confirms each ID
    through Graph on this same parent message before it becomes selectable.
    """
    body = message.get("body")
    content = body.get("content") if isinstance(body, dict) else None
    if not isinstance(content, str):
        return set()
    identifiers: set[str] = set()
    for match in _HOSTED_IMAGE_SOURCE.finditer(content):
        value = html.unescape(match.group("url")).strip()
        relative = _HOSTED_IMAGE_RELATIVE.fullmatch(value)
        if relative:
            identifiers.add(relative.group("id"))
            continue
        parsed = urlparse(value)
        if (
            parsed.scheme == "https" and parsed.netloc == "graph.microsoft.com"
            and not parsed.username and not parsed.password and not parsed.query
            and not parsed.fragment
        ):
            hosted = _HOSTED_IMAGE_GRAPH.search(parsed.path)
            if hosted:
                identifiers.add(hosted.group("id"))
    return identifiers


async def _verified_hosted_image_id(
    graph: TeamsGraphClient, raw: dict, message: dict, claim: dict
) -> str:
    path = raw.get("_teams_message_path")
    hosted_content_id = claim.get("h")
    if (
        not isinstance(path, str) or not isinstance(hosted_content_id, str)
        or hosted_content_id not in _referenced_hosted_image_ids(message)
    ):
        raise TeamsError("teams_attachment_not_accessible", 403)
    if hosted_content_id not in await graph.hosted_content_ids(path):
        raise TeamsError("teams_attachment_not_accessible", 403)
    return hosted_content_id


async def list_attachment_candidates(
    graph: TeamsGraphClient, raw_messages: list[dict], payload: TeamsSummaryIn, *, user_id: str,
) -> dict[str, Any]:
    """Return safe metadata and short-lived choices; never download files here."""
    if not attachments_configured():
        raise TeamsError("teams_attachments_disabled", 503)
    candidates: list[dict] = []
    for raw in raw_messages:
        if len(candidates) >= _MAX_ATTACHMENT_CHOICES:
            break
        if not _date_in_range(raw.get("createdDateTime"), payload):
            continue
        message = await _verified_message(graph, raw)
        message_attachments = message.get("attachments")
        for attachment_index, attachment in enumerate(message_attachments if isinstance(message_attachments, list) else []):
            if len(candidates) >= _MAX_ATTACHMENT_CHOICES:
                break
            if not isinstance(attachment, dict) or attachment.get("contentType") != "reference":
                continue
            content_url = attachment.get("contentUrl")
            if not isinstance(content_url, str):
                continue
            try:
                # Resolving through Graph is a current delegated-access check;
                # the source URL itself is never returned to the frontend.
                item = await graph.shared_drive_item(content_url)
            except TeamsError:
                continue
            name = str(item.get("name") or attachment.get("name") or "Attachment")[:255]
            extension = PurePosixPath(name).suffix.lower()
            size = item.get("size")
            if extension not in _SUPPORTED or not isinstance(size, int) or size < 0 or size > settings.TEAMS_ATTACHMENTS_MAX_FILE_BYTES:
                continue
            candidates.append({
                "selection_id": _selection_id(
                    user_id=user_id, payload=payload, message_id=str(message["id"]),
                    attachment=attachment, file_name=name, size=size, attachment_index=attachment_index,
                ),
                "file_name": name,
                "file_type": _SUPPORTED[extension],
                "size_bytes": size,
                "message_date": str(raw.get("createdDateTime") or ""),
                "message_sender": _safe_sender(raw),
                "source_kind": "file_attachment",
            })
        if len(candidates) >= _MAX_ATTACHMENT_CHOICES:
            continue
        path = raw.get("_teams_message_path")
        if not isinstance(path, str):
            continue
        # The body and hosted-content list both come from this re-read message;
        # no browser-provided image URL or ID is accepted.
        referenced = _referenced_hosted_image_ids(message)
        if not referenced:
            continue
        available = await graph.hosted_content_ids(path)
        for hosted_index, hosted_content_id in enumerate(sorted(referenced & available)):
            if len(candidates) >= _MAX_ATTACHMENT_CHOICES:
                break
            name = "Pasted screenshot" if hosted_index == 0 else f"Pasted screenshot {hosted_index + 1}"
            candidates.append({
                "selection_id": _selection_id(
                    user_id=user_id, payload=payload, message_id=str(message["id"]),
                    attachment=None, file_name=name, size=0, attachment_index=hosted_index,
                    source_kind="pasted_teams_image", hosted_content_id=hosted_content_id,
                ),
                "file_name": name,
                "file_type": "image",
                "size_bytes": None,
                "message_date": str(raw.get("createdDateTime") or ""),
                "message_sender": _safe_sender(raw),
                "source_kind": "pasted_teams_image",
            })
    return {"attachments": candidates, "maximum_selectable_files": settings.TEAMS_ATTACHMENTS_MAX_FILES}


async def analyse_attachments(
    graph: TeamsGraphClient, raw_messages: list[dict], payload: TeamsSummaryIn, *, user_id: str,
) -> AttachmentAnalysis:
    if not attachments_configured():
        raise TeamsError("teams_attachments_disabled", 503)
    if not payload.attachment_selection_ids:
        raise TeamsError("teams_attachment_selection_required", 422)
    if len(payload.attachment_selection_ids) > settings.TEAMS_ATTACHMENTS_MAX_FILES:
        raise TeamsError("teams_attachment_limit_exceeded", 422)
    claims = _load_selections(payload.attachment_selection_ids, user_id=user_id, payload=payload)
    claims_by_message: dict[str, list[dict]] = {}
    for claim in claims:
        claims_by_message.setdefault(claim["m"], []).append(claim)

    semaphore = asyncio.Semaphore(2)
    included: list[dict] = []
    skipped: list[dict] = []
    context: list[dict] = []
    attachment_count = 0
    processed = 0

    for raw in raw_messages:
        if not _date_in_range(raw.get("createdDateTime"), payload):
            continue
        attachments = raw.get("attachments")
        attachment_count += len(attachments) if isinstance(attachments, list) else 0
        message_id = raw.get("id")
        selected_claims = claims_by_message.get(message_id) if isinstance(message_id, str) else None
        if not selected_claims:
            continue
        # Re-read the exact parent message before trusting its attachment data.
        try:
            message = await _verified_message(graph, raw)
        except TeamsError:
            raise
        message_attachments = message.get("attachments")
        for attachment_index, attachment in enumerate(message_attachments if isinstance(message_attachments, list) else []):
            if not isinstance(attachment, dict):
                continue
            claim = next((item for item in selected_claims if _claim_matches_attachment(attachment, item, attachment_index=attachment_index)), None)
            if claim is None:
                continue
            proposed_name = str(attachment.get("name") or "Attachment")[:255]
            if attachment.get("contentType") != "reference" or not isinstance(attachment.get("contentUrl"), str):
                raise TeamsError("teams_attachment_not_accessible", 403)
            processed += 1
            try:
                item = await graph.shared_drive_item(attachment["contentUrl"])
                name = str(item.get("name") or proposed_name)[:255]
                extension = PurePosixPath(name).suffix.lower()
                if name != claim["n"] or item.get("size") != claim["z"]:
                    raise TeamsError("teams_attachment_not_accessible", 403)
                if extension not in _SUPPORTED:
                    raise TeamsError("teams_attachment_not_accessible", 403)
                size = item.get("size")
                if not isinstance(size, int) or size < 0 or size > settings.TEAMS_ATTACHMENTS_MAX_FILE_BYTES:
                    skipped.append(_skip(name, "file_too_large"))
                    continue
                parent = item["parentReference"]
                data = await graph.download_drive_item(
                    parent["driveId"], item["id"], settings.TEAMS_ATTACHMENTS_MAX_FILE_BYTES
                )
                async with semaphore:
                    extracted = await asyncio.to_thread(_extract, data, extension)
                source_url = _safe_file_url(item.get("webUrl"))
                included.append({
                    "file_name": name,
                    "message_id": str(message["id"]),
                    "status": "included",
                    "method": extracted.method,
                    "web_url": source_url,
                })
                context.append({
                    "file_name": name,
                    "message_id": str(message["id"]),
                    "method": extracted.method,
                    "text": extracted.text,
                })
            except TeamsError as error:
                safe = {
                    "teams_attachment_too_large": "file_too_large",
                    "teams_attachment_page_limit": "page_limit_exceeded",
                    "teams_attachment_processing_timed_out": "processing_timed_out",
                    "teams_attachment_not_accessible": "access_denied",
                    "teams_attachment_download_failed": "file_could_not_be_read",
                    "teams_attachment_unreadable": "file_could_not_be_read",
                    "teams_attachment_encrypted": "encrypted_file_not_supported",
                    "teams_attachment_ocr_failed": "ocr_failed",
                    "teams_attachment_ocr_unavailable": "ocr_unavailable",
                }.get(error.code)
                if safe:
                    skipped.append(_skip(proposed_name, safe))
                    continue
                raise
        for claim in (item for item in selected_claims if item.get("k") == "pasted_teams_image"):
            processed += 1
            try:
                hosted_content_id = await _verified_hosted_image_id(graph, raw, message, claim)
                content_type, data = await graph.download_hosted_content(
                    raw["_teams_message_path"], hosted_content_id,
                    settings.TEAMS_ATTACHMENTS_MAX_FILE_BYTES,
                )
                extension = _HOSTED_IMAGE_TYPES.get(content_type.split(";", 1)[0].strip())
                if not extension:
                    raise TeamsError("teams_attachment_unreadable", 422)
                async with semaphore:
                    extracted = await asyncio.to_thread(_extract, data, extension)
                included.append({
                    "file_name": claim["n"],
                    "message_id": str(message["id"]),
                    "status": "included",
                    "method": "pasted_image_ocr",
                    "web_url": None,
                })
                context.append({
                    "file_name": claim["n"],
                    "message_id": str(message["id"]),
                    "method": "pasted_image_ocr",
                    "text": extracted.text,
                })
            except TeamsError as error:
                safe = {
                    "teams_attachment_too_large": "file_too_large",
                    "teams_attachment_processing_timed_out": "processing_timed_out",
                    "teams_attachment_not_accessible": "access_denied",
                    "teams_attachment_download_failed": "file_could_not_be_read",
                    "teams_attachment_unreadable": "file_could_not_be_read",
                    "teams_attachment_ocr_failed": "ocr_failed",
                    "teams_attachment_ocr_unavailable": "ocr_unavailable",
                }.get(error.code)
                if safe:
                    skipped.append(_skip(claim["n"], safe))
                    continue
                raise
    if processed != len(claims):
        # The candidate was signed for this source, but no longer appears in
        # the fresh Graph response.  Do not silently substitute another file.
        raise TeamsError("teams_attachment_not_accessible", 403)
    return AttachmentAnalysis(context=context, included=included, skipped=skipped, attachment_count=attachment_count)
