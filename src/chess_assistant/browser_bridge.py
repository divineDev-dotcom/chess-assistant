"""Validated queue for explicit browser chess-page imports."""

from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

_CHROME_EXTENSION_ID = re.compile(r"^[a-p]{32}$")
_GAME_ID = re.compile(r"^[A-Za-z0-9]{8}$")
_ANALYSIS_PATH = re.compile(r"^/analysis/standard/([A-Za-z0-9]{8})/?$")
_STUDY_PATH = re.compile(r"^/study/([A-Za-z0-9]{8})(?:/([A-Za-z0-9]{8}))?/?$")
_MAX_PENDING = 50
_MAX_PAGE_TEXT = 150_000


class BrowserBridgeError(ValueError):
    """Raised when browser handoff data is invalid or cannot be queued."""


@dataclass(frozen=True)
class BrowserImportReference:
    reference_id: str
    title: str
    url: str
    kind: str
    queued_at: str
    page_text: str | None = None


def browser_bridge_directory() -> Path:
    """Return the per-user app data directory shared by host and desktop UI."""
    root = Path(os.environ.get("APPDATA", Path.home()))
    return root / "NVDAChessAssistant" / "BrowserBridge"


def inbox_directory() -> Path:
    return browser_bridge_directory() / "inbox"


def validate_chrome_extension_id(extension_id: str) -> str:
    value = extension_id.strip()
    if not _CHROME_EXTENSION_ID.fullmatch(value):
        raise BrowserBridgeError("Chrome extension ID must contain 32 characters from a through p.")
    return value


def validate_analysis_board_url(url: str) -> tuple[str, str]:
    """Accept only Lichess's structured standard-game analysis-board route."""
    kind, canonical_url = validate_browser_chess_url(url)
    if kind != "analysis":
        raise BrowserBridgeError("Open a Lichess standard-game analysis board before sending it to Chess Assistant.")
    game_id = _ANALYSIS_PATH.fullmatch(urlparse(canonical_url).path).group(1)
    return game_id, canonical_url


def validate_browser_chess_url(url: str) -> tuple[str, str]:
    """Accept a standard Lichess game analysis board or a study/chapter page."""
    if not isinstance(url, str) or len(url) > 2048:
        raise BrowserBridgeError("The browser supplied an invalid or oversized URL.")
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError as exc:
        raise BrowserBridgeError("The browser supplied a malformed Lichess URL.") from exc
    if parsed.scheme != "https" or parsed.hostname not in {"lichess.org", "www.lichess.org"}:
        raise BrowserBridgeError("The browser handoff accepts HTTPS Lichess pages only.")
    if parsed.username or parsed.password or port:
        raise BrowserBridgeError("The browser handoff accepts clean HTTPS Lichess page URLs only.")
    analysis = _ANALYSIS_PATH.fullmatch(parsed.path)
    if analysis and _GAME_ID.fullmatch(analysis.group(1)):
        game_id = analysis.group(1)
        return "analysis", f"https://lichess.org/analysis/standard/{game_id}"
    study = _STUDY_PATH.fullmatch(parsed.path)
    if study and all(_GAME_ID.fullmatch(value) for value in study.groups() if value):
        study_id, chapter_id = study.groups()
        kind = "study_chapter" if chapter_id else "study"
        suffix = f"/{chapter_id}" if chapter_id else ""
        return kind, f"https://lichess.org/study/{study_id}{suffix}"
    raise BrowserBridgeError("Open a Lichess standard-game analysis board or study page before sending it to Chess Assistant.")


def validate_page_url(url: str) -> str:
    """Accept a clean HTTP(S) page URL for user-requested local text import."""
    if not isinstance(url, str) or len(url) > 2048:
        raise BrowserBridgeError("The browser supplied an invalid or oversized page URL.")
    try:
        parsed = urlparse(url)
        _port = parsed.port
    except ValueError as exc:
        raise BrowserBridgeError("The browser supplied a malformed page URL.") from exc
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password:
        raise BrowserBridgeError("Page-content import accepts a clean HTTP or HTTPS page URL.")
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"[:2048]


def queue_analysis_reference(
    payload: object,
    *,
    caller_origin: str,
    extension_id: str,
    inbox: Path | None = None,
) -> BrowserImportReference:
    """Validate one extension request and persist a bounded user-confirmed handoff."""
    extension_id = validate_chrome_extension_id(extension_id)
    if caller_origin != f"chrome-extension://{extension_id}/":
        raise BrowserBridgeError("The browser extension origin is not registered for this host.")
    if not isinstance(payload, dict) or payload.get("protocol") != 1 or payload.get("action") != "queue_chess_reference":
        raise BrowserBridgeError("The browser sent an unsupported Chess Assistant message.")
    requested_kind = payload.get("kind")
    page_text = None
    if requested_kind == "page_content":
        kind = requested_kind
        canonical_url = validate_page_url(payload.get("url"))
        page_text = payload.get("content")
        if not isinstance(page_text, str) or not page_text.strip():
            raise BrowserBridgeError("The browser page did not expose readable text.")
        try:
            encoded_page_text = page_text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise BrowserBridgeError("The browser page text contained unsupported characters.") from exc
        if len(page_text) > _MAX_PAGE_TEXT or len(encoded_page_text) > 600_000:
            raise BrowserBridgeError("The browser page text exceeded the import size limit.")
    else:
        kind, canonical_url = validate_browser_chess_url(payload.get("url"))
        if requested_kind is not None and requested_kind != kind:
            raise BrowserBridgeError("The browser page type did not match its URL.")
    title = payload.get("title", "")
    if not isinstance(title, str):
        raise BrowserBridgeError("The browser page title must be text.")
    title = " ".join(title.split())[:240] or ("Selected browser page" if page_text is not None else "Lichess chess page")

    directory = inbox or inbox_directory()
    directory.mkdir(parents=True, exist_ok=True)
    pending = list(directory.glob("*.json"))
    if len(pending) >= _MAX_PENDING:
        raise BrowserBridgeError("The browser import inbox is full. Import or clear pending entries first.")

    reference_id = uuid.uuid4().hex
    queued_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    reference = BrowserImportReference(reference_id, title, canonical_url, kind, queued_at, page_text)
    target = directory / f"{reference_id}.json"
    temporary = directory / f".{reference_id}.tmp"
    content = json.dumps(
        {"protocol": 1, "id": reference_id, "title": title, "url": canonical_url,
         "kind": kind, "queued_at": queued_at, **({"content": page_text} if page_text is not None else {})},
        ensure_ascii=False,
    )
    if len(content.encode("utf-8")) > 650_000:
        raise BrowserBridgeError("The queued browser page exceeded the inbox size limit.")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return reference


def list_pending_references(inbox: Path | None = None) -> list[BrowserImportReference]:
    """Read only well-formed inbox records, newest first; never follow stored paths."""
    directory = inbox or inbox_directory()
    if not directory.exists():
        return []
    entries = []
    for path in directory.glob("*.json"):
        try:
            if path.stat().st_size > 650_000:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("protocol") != 1:
                continue
            reference_id = data.get("id")
            if not isinstance(reference_id, str) or not re.fullmatch(r"[0-9a-f]{32}", reference_id):
                continue
            if path.name != f"{reference_id}.json":
                continue
            title = data.get("title")
            queued_at = data.get("queued_at")
            if not isinstance(title, str) or not isinstance(queued_at, str):
                continue
            page_text = None
            if data.get("kind") == "page_content":
                kind = "page_content"
                canonical_url = validate_page_url(data.get("url"))
                page_text = data.get("content")
                if (not isinstance(page_text, str) or not page_text.strip()
                        or len(page_text) > _MAX_PAGE_TEXT or len(page_text.encode("utf-8")) > 600_000):
                    continue
            else:
                kind, canonical_url = validate_browser_chess_url(data.get("url"))
                if data.get("kind") != kind:
                    continue
            entries.append(BrowserImportReference(reference_id, title[:240], canonical_url, kind, queued_at, page_text))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue
    return sorted(entries, key=lambda entry: entry.queued_at, reverse=True)


def remove_pending_reference(reference_id: str, inbox: Path | None = None) -> bool:
    """Remove one safe generated inbox item after successful PGN import."""
    if not isinstance(reference_id, str) or not re.fullmatch(r"[0-9a-f]{32}", reference_id):
        raise BrowserBridgeError("Invalid browser import reference ID.")
    target = (inbox or inbox_directory()) / f"{reference_id}.json"
    try:
        target.unlink()
    except FileNotFoundError:
        return False
    return True


def validate_native_message_origin(origin: str, extension_id: str) -> None:
    """Reject native host calls that do not come from the configured extension."""
    extension_id = validate_chrome_extension_id(extension_id)
    if origin not in {f"chrome-extension://{extension_id}", f"chrome-extension://{extension_id}/"}:
        raise BrowserBridgeError("The caller does not match the registered browser extension.")
