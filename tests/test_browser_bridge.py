from __future__ import annotations

import io
import json
import struct

import pytest

from chess_assistant.browser_bridge import (
    BrowserBridgeError,
    list_pending_references,
    queue_analysis_reference,
    remove_pending_reference,
    validate_analysis_board_url,
    validate_browser_chess_url,
    validate_chrome_extension_id,
)
from tools.browser_native_host import _read_message, _write_message, handle_message

EXTENSION_ID = "a" * 32
ORIGIN = f"chrome-extension://{EXTENSION_ID}/"


def test_analysis_board_url_accepts_only_canonical_standard_game_analysis_pages():
    game_id, canonical = validate_analysis_board_url(
        "https://www.lichess.org/analysis/standard/Ab12Cd34?color=white#20"
    )
    assert game_id == "Ab12Cd34"
    assert canonical == "https://lichess.org/analysis/standard/Ab12Cd34"
    for url in (
        "http://lichess.org/analysis/standard/Ab12Cd34",
        "https://lichess.org/game/Ab12Cd34/white",
        "https://lichess.org/Ab12Cd34",
        "https://lichess.org/analysis/standard/Ab12Cd34/extra",
        "https://lichess.org.evil.example/analysis/standard/Ab12Cd34",
        "https://user@lichess.org/analysis/standard/Ab12Cd34",
        "https://lichess.org:443/analysis/standard/Ab12Cd34",
    ):
        with pytest.raises(BrowserBridgeError):
            validate_analysis_board_url(url)


def test_browser_url_validation_accepts_single_study_or_chapter_routes():
    assert validate_browser_chess_url("https://lichess.org/study/Ab12Cd34?foo=bar") == (
        "study", "https://lichess.org/study/Ab12Cd34"
    )
    assert validate_browser_chess_url("https://lichess.org/study/Ab12Cd34/Zy98Xw76") == (
        "study_chapter", "https://lichess.org/study/Ab12Cd34/Zy98Xw76"
    )
    for url in (
        "https://lichess.org/study/Ab12Cd34/invalid/extra",
        "https://lichess.org/game/Ab12Cd34/white",
        "http://lichess.org/study/Ab12Cd34",
    ):
        with pytest.raises(BrowserBridgeError):
            validate_browser_chess_url(url)


def test_browser_handoff_requires_registered_origin_and_queues_sanitized_reference(tmp_path):
    payload = {
        "protocol": 1,
        "action": "queue_chess_reference",
        "url": "https://lichess.org/study/Ab12Cd34/Zy98Xw76",
        "title": "  Lichess\n  Study — malicious label  ",
    }
    with pytest.raises(BrowserBridgeError, match="origin"):
        queue_analysis_reference(payload, caller_origin="chrome-extension://b/", extension_id=EXTENSION_ID, inbox=tmp_path)

    queued = queue_analysis_reference(payload, caller_origin=ORIGIN, extension_id=EXTENSION_ID, inbox=tmp_path)
    assert "\n" not in queued.title
    pending = list_pending_references(tmp_path)
    assert pending == [queued]
    assert queued.kind == "study_chapter"
    assert remove_pending_reference(queued.reference_id, tmp_path)
    assert list_pending_references(tmp_path) == []
    assert not remove_pending_reference(queued.reference_id, tmp_path)


def test_browser_handoff_accepts_bounded_user_selected_chess_page_text(tmp_path):
    payload = {
        "protocol": 1,
        "action": "queue_chess_reference",
        "url": "https://example.org/games/42?session=secret#move-8",
        "kind": "page_content",
        "title": "Example Chess",
        "content": '[Event "Study"]\n[Result "*"]\n\n1. e4 e5 *',
    }
    queued = queue_analysis_reference(payload, caller_origin=ORIGIN, extension_id=EXTENSION_ID, inbox=tmp_path)
    assert queued.kind == "page_content"
    assert queued.url == "https://example.org/games/42"
    assert "secret" not in queued.url
    assert queued.page_text == payload["content"]
    assert list_pending_references(tmp_path) == [queued]

    invalid = {**payload, "url": "file:///C:/private/game.html"}
    with pytest.raises(BrowserBridgeError, match="HTTP or HTTPS"):
        queue_analysis_reference(invalid, caller_origin=ORIGIN, extension_id=EXTENSION_ID, inbox=tmp_path / "invalid")
    oversized = {**payload, "content": "x" * 150_001}
    with pytest.raises(BrowserBridgeError, match="size limit"):
        queue_analysis_reference(oversized, caller_origin=ORIGIN, extension_id=EXTENSION_ID, inbox=tmp_path / "large")

    config = tmp_path / "host-config.json"
    config.write_text(json.dumps({"extension_id": EXTENSION_ID}), encoding="utf-8")
    response = handle_message(
        {**payload, "content": payload["content"] + "x" * 10_000},
        origin=ORIGIN, config_path=config, inbox=tmp_path / "host-inbox",
    )
    assert response["ok"] is True
    assert len(list_pending_references(tmp_path / "host-inbox")[0].page_text) > 10_000


def test_inbox_ignores_malformed_or_path_mismatched_files(tmp_path):
    (tmp_path / "not-a-reference.json").write_text("{}", encoding="utf-8")
    (tmp_path / ("b" * 32 + ".json")).write_text(json.dumps({
        "protocol": 1,
        "id": "c" * 32,
        "title": "Mismatch",
        "url": "https://lichess.org/analysis/standard/Ab12Cd34",
        "kind": "analysis",
        "queued_at": "2026-12-02T00:00:00+00:00",
    }), encoding="utf-8")
    assert list_pending_references(tmp_path) == []


def test_native_host_enforces_origin_and_uses_chrome_length_prefixed_json(tmp_path):
    config = tmp_path / "host-config.json"
    config.write_text(json.dumps({"extension_id": EXTENSION_ID}), encoding="utf-8")
    request = {"protocol": 1, "action": "queue_chess_reference",
               "url": "https://lichess.org/analysis/standard/Ab12Cd34", "title": "Analysis"}
    response = handle_message(request, origin=ORIGIN, config_path=config, inbox=tmp_path / "inbox")
    assert response["ok"] is True
    assert len(list_pending_references(tmp_path / "inbox")) == 1
    accepted_without_trailing_slash = handle_message(
        request,
        origin=f"chrome-extension://{EXTENSION_ID}",
        config_path=config,
        inbox=tmp_path / "inbox-no-slash",
    )
    assert accepted_without_trailing_slash["ok"] is True
    rejected = handle_message(request, origin="chrome-extension://" + "b" * 32 + "/",
                              config_path=config, inbox=tmp_path / "other")
    assert rejected["ok"] is False

    body = json.dumps(request).encode("utf-8")
    stream = io.BytesIO(struct.pack("<I", len(body)) + body)
    assert _read_message(stream) == request
    output = io.BytesIO()
    _write_message(output, response)
    raw = output.getvalue()
    length = struct.unpack("<I", raw[:4])[0]
    assert json.loads(raw[4:4 + length]) == response


def test_extension_id_shape_is_checked():
    assert validate_chrome_extension_id(EXTENSION_ID) == EXTENSION_ID
    with pytest.raises(BrowserBridgeError):
        validate_chrome_extension_id("not-an-extension-id")
