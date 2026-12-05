"""Install the optional browser bridge for Chrome or Edge on this Windows user."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

from .browser_bridge import browser_bridge_directory, validate_chrome_extension_id

HOST_NAME = "org.nvda.chess_assistant"
BROWSER_EXTENSION_NAME = "NVDA Chess Assistant: Chess Page Import"


def extension_id_from_manifest(extension_directory: str | Path) -> str:
    """Calculate Chrome's stable ID from the extension's public manifest key."""
    manifest_path = Path(extension_directory) / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("name") != BROWSER_EXTENSION_NAME:
            raise ValueError("This is not the NVDA Chess Assistant browser extension.")
        key = base64.b64decode(manifest["key"], validate=True)
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("Select the extension folder containing its valid manifest.json file.") from exc
    digest = hashlib.sha256(key).digest()[:16]
    extension_id = "".join(chr(ord("a") + nibble) for byte in digest for nibble in (byte >> 4, byte & 0x0F))
    return validate_chrome_extension_id(extension_id)


def install_browser_bridge(extension_source: str | Path, host_source: str | Path, browser: str) -> tuple[Path, str]:
    """Copy the extension and host into per-user storage and register the host."""
    if os.name != "nt":
        raise OSError("Browser native-host setup is currently supported on Windows only.")
    if browser not in {"chrome", "edge"}:
        raise ValueError("Choose Chrome or Edge.")
    source = Path(extension_source).resolve()
    host_source_path = Path(host_source).resolve()
    if not source.is_dir() or not (source / "manifest.json").is_file():
        raise ValueError("Select the browser extension folder that contains manifest.json.")
    if not host_source_path.is_file():
        raise FileNotFoundError(f"Bundled browser host is missing: {host_source_path}")
    extension_id = extension_id_from_manifest(source)

    app_data = browser_bridge_directory().parent
    extension_directory = app_data / "BrowserExtension" / "extension"
    extension_directory.parent.mkdir(parents=True, exist_ok=True)
    if source != extension_directory.resolve():
        shutil.copytree(source, extension_directory, dirs_exist_ok=True)

    bridge_directory = browser_bridge_directory()
    bridge_directory.mkdir(parents=True, exist_ok=True)
    host_path = bridge_directory / "NVDAChessBrowserHost.exe"
    shutil.copy2(host_source_path, host_path)
    (bridge_directory / "host-config.json").write_text(
        json.dumps({"extension_id": extension_id}, indent=2), encoding="utf-8"
    )
    manifest_path = bridge_directory / "native-host.json"
    manifest_path.write_text(json.dumps({
        "name": HOST_NAME,
        "description": "Read-only selected chess-page handoff to NVDA Chess Assistant",
        "path": str(host_path),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{extension_id}/"],
    }, indent=2), encoding="utf-8")

    import winreg

    product = {"chrome": "Google\\Chrome", "edge": "Microsoft\\Edge"}[browser]
    key_path = f"Software\\{product}\\NativeMessagingHosts\\{HOST_NAME}"
    views = [getattr(winreg, "KEY_WOW64_64KEY", 0), getattr(winreg, "KEY_WOW64_32KEY", 0)]
    for view in dict.fromkeys(views):
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE | view
        ) as key:
            winreg.SetValueEx(key, None, 0, winreg.REG_SZ, str(manifest_path))
    return extension_directory, extension_id


def launch_browser_extensions_page(browser: str) -> bool:
    """Open the selected browser's extension-management page when its path is known."""
    if os.name != "nt" or browser not in {"chrome", "edge"}:
        return False
    import winreg

    executable_name = "chrome.exe" if browser == "chrome" else "msedge.exe"
    registry_paths = (
        rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{executable_name}",
        rf"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\{executable_name}",
    )
    executable = None
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for registry_path in registry_paths:
            try:
                with winreg.OpenKey(hive, registry_path) as key:
                    executable = winreg.QueryValue(key, None)
                if executable and Path(executable).is_file():
                    break
            except OSError:
                continue
        if executable and Path(executable).is_file():
            break
        executable = None
    if not executable:
        local = Path(os.environ.get("LOCALAPPDATA", Path.home()))
        program_files = [Path(os.environ.get("ProgramFiles", "C:\\Program Files")),
                         Path(os.environ.get("ProgramFiles(x86)", "C:\\Program Files (x86)"))]
        candidates = [local / ("Google/Chrome/Application/chrome.exe" if browser == "chrome" else
                               "Microsoft/Edge/Application/msedge.exe")]
        candidates.extend(root / ("Google/Chrome/Application/chrome.exe" if browser == "chrome" else
                                  "Microsoft/Edge/Application/msedge.exe") for root in program_files)
        for candidate in candidates:
            if candidate.is_file():
                executable = str(candidate)
                break
    if not executable:
        return False
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen([executable, f"{browser}://extensions"], creationflags=flags)
    return True
