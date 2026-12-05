"""Register the built browser host for one unpacked Chrome/Edge extension ID."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from chess_assistant.browser_bridge import (
    browser_bridge_directory,
    validate_chrome_extension_id,
)

HOST_NAME = "org.nvda.chess_assistant"


def main() -> None:
    if sys.platform != "win32":
        raise SystemExit("Native host registration is currently supported on Windows only.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--extension-id", required=True, help="32-character ID shown on the browser's extension details page")
    parser.add_argument("--host-exe", type=Path, default=Path("dist/NVDAChessBrowserHost.exe"))
    parser.add_argument("--browser", choices=("chrome", "edge", "both"), default="chrome")
    args = parser.parse_args()
    extension_id = validate_chrome_extension_id(args.extension_id)
    host_source = args.host_exe.resolve()
    if not host_source.is_file():
        raise SystemExit(f"Native host executable not found: {host_source}")

    directory = browser_bridge_directory()
    directory.mkdir(parents=True, exist_ok=True)
    host_path = directory / "NVDAChessBrowserHost.exe"
    shutil.copy2(host_source, host_path)
    (directory / "host-config.json").write_text(
        json.dumps({"extension_id": extension_id}, indent=2), encoding="utf-8"
    )
    manifest = {
        "name": HOST_NAME,
        "description": "Read-only selected chess-page handoff to NVDA Chess Assistant",
        "path": str(host_path),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{extension_id}/"],
    }
    manifest_path = directory / "native-host.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    import winreg

    browsers = ("chrome", "edge") if args.browser == "both" else (args.browser,)
    product = {"chrome": "Google\\Chrome", "edge": "Microsoft\\Edge"}
    for browser in browsers:
        key_path = f"Software\\{product[browser]}\\NativeMessagingHosts\\{HOST_NAME}"
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, None, 0, winreg.REG_SZ, str(manifest_path))
    print(f"Registered {HOST_NAME} for {', '.join(browsers)}. Restart the browser to load the host registration.")


if __name__ == "__main__":
    main()
