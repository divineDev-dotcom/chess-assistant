"""Chrome Native Messaging entry point for the explicit chess-page browser bridge."""

from __future__ import annotations

import json
import struct
import sys
from pathlib import Path

from chess_assistant.browser_bridge import (
    BrowserBridgeError,
    browser_bridge_directory,
    queue_analysis_reference,
    validate_native_message_origin,
)

MAX_MESSAGE_BYTES = 900_000


def _read_message(stream) -> dict:
    header = stream.read(4)
    if len(header) != 4:
        raise BrowserBridgeError("Native messaging request header was incomplete.")
    length = struct.unpack("<I", header)[0]
    if length > MAX_MESSAGE_BYTES:
        raise BrowserBridgeError("Native messaging request exceeded the size limit.")
    body = stream.read(length)
    if len(body) != length:
        raise BrowserBridgeError("Native messaging request body was incomplete.")
    message = json.loads(body.decode("utf-8"))
    if not isinstance(message, dict):
        raise BrowserBridgeError("Native messaging request must be a JSON object.")
    return message


def _write_message(stream, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    stream.write(struct.pack("<I", len(body)))
    stream.write(body)
    stream.flush()


def handle_message(message: dict, *, origin: str, config_path: Path, inbox: Path | None = None) -> dict:
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        extension_id = config.get("extension_id") if isinstance(config, dict) else None
        if not isinstance(extension_id, str):
            raise BrowserBridgeError("The browser host registration is incomplete.")
        validate_native_message_origin(origin, extension_id)
        reference = queue_analysis_reference(
            message,
            caller_origin=f"chrome-extension://{extension_id}/",
            extension_id=extension_id,
            inbox=inbox,
        )
        message = ("Chess page text queued. In Chess Assistant, choose File → Import browser chess page."
                   if reference.kind == "page_content" else
                   "Lichess page queued. In Chess Assistant, choose File → Import browser chess page.")
        return {"ok": True, "message": message,
                "reference_id": reference.reference_id}
    except (BrowserBridgeError, OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return {"ok": False, "message": str(exc)}


def main() -> int:
    origin = sys.argv[1] if len(sys.argv) > 1 else ""
    config_path = browser_bridge_directory() / "host-config.json"
    try:
        request = _read_message(sys.stdin.buffer)
        response = handle_message(request, origin=origin, config_path=config_path)
    except (BrowserBridgeError, OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        response = {"ok": False, "message": str(exc)}
    _write_message(sys.stdout.buffer, response)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
