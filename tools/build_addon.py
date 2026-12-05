"""Build a release or clearly labeled runtime-test NVDA add-on archive."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import zipfile
from io import BytesIO
from pathlib import Path, PurePosixPath
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
_project_metadata = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
_version_match = re.search(r'(?m)^version\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+)"\s*$', _project_metadata)
if not _version_match:
    raise SystemExit("pyproject.toml must define one semantic project version.")
VERSION = _version_match.group(1)
STOCKFISH_ARCHIVE_SHA256 = "3c8bf1f9ea66a09350a40df4f632288285ac206d99f33ab5842c408fc30b48a7"
PYTHON_EMBED_SQLITE = {
    ("cp311", "win32"): (
        "3.11.9", "https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-win32.zip",
        "daf24de7fb3b173e94e56a201d3f38dfedebbdc7ed1925f7aeb8ed588e2b4189", "python311.zip",
    ),
    ("cp311", "win_amd64"): (
        "3.11.9", "https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-amd64.zip",
        "009d6bf7e3b2ddca3d784fa09f90fe54336d5b60f0e0f305c37f400bf83cfd3b", "python311.zip",
    ),
    ("cp313", "win_amd64"): (
        "3.13.1", "https://www.python.org/ftp/python/3.13.1/python-3.13.1-embed-amd64.zip",
        "7b7923ff0183a8b8fca90f6047184b419b108cb437f75fc1c002f9d2f8bcec16", "python313.zip",
    ),
}


def _manifest_for_build(manifest_text: str, tested_version: str, *, runtime_test: bool) -> str:
    """Mark test packages untested and record compatibility only after an NVDA test."""
    if runtime_test:
        updated = manifest_text
        for field in ("minimumNVDAVersion", "lastTestedNVDAVersion"):
            updated, count = re.subn(
                rf'(?m)^{field}\s*=\s*"[^"]+"$',
                f'{field} = "0.0.0"',
                updated,
            )
            if count != 1:
                raise SystemExit(f"Manifest must contain exactly one {field} field.")
        return updated
    if not re.fullmatch(r"\d{4}\.\d+(?:\.\d+)?", tested_version):
        raise SystemExit("Set NVDA_CHESS_TESTED_VERSION only after testing this add-on in that NVDA release.")
    updated, count = re.subn(
        r'(?m)^lastTestedNVDAVersion\s*=\s*"[^"]+"$',
        f'lastTestedNVDAVersion = "{tested_version}"',
        manifest_text,
    )
    if count != 1:
        raise SystemExit("Manifest must contain exactly one lastTestedNVDAVersion field.")
    return updated


def _pip_target_args(target_architecture: str, target_python: str) -> list[str]:
    """Return pip selectors for a CPython ABI targeted at the NVDA runtime."""
    if target_architecture not in {"win32", "win_amd64"}:
        raise SystemExit("Choose an explicit NVDA architecture: win32 or win_amd64.")
    if target_python == "cp313" and target_architecture != "win_amd64":
        raise SystemExit("NVDA 2026.1 and newer require 64-bit Python; use --target-architecture win_amd64.")
    if target_python not in {"cp311", "cp313"}:
        raise SystemExit("Choose a supported NVDA Python ABI: cp311 or cp313.")
    version = target_python.removeprefix("cp")
    return [
        "--platform", target_architecture,
        "--python-version", f"{version[0]}.{version[1:]}",
        "--implementation", "cp",
        "--abi", target_python,
    ]


def _archive_suffix(runtime_test: bool, target_python: str, target_architecture: str) -> str:
    """Identify every ABI-specific archive, including the mandatory SQLite extension."""
    channel = "-runtime-test" if runtime_test else ""
    return f"{channel}-{target_python}-{target_architecture}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Build an NVDA add-on release or runtime-test archive.")
    parser.add_argument("--runtime-test", action="store_true",
                        help="build a test-only archive that NVDA identifies as not yet tested")
    parser.add_argument("--include-ai", action="store_true", help="bundle the OpenAI SDK and Windows-compatible dependencies")
    parser.add_argument("--include-uia", action="store_true", help="bundle pywinauto and Windows UI Automation dependencies")
    parser.add_argument("--include-stockfish", action="store_true",
                        help="bundle the official portable Stockfish 19 Windows x86-64 universal engine")
    parser.add_argument("--include-browser-bridge", action="store_true",
                        help="bundle the browser extension and Native Messaging host setup files")
    parser.add_argument("--target-architecture", choices=("win32", "win_amd64"), default="win_amd64",
                        help="NVDA Python architecture for bundled binary dependencies (default: win_amd64)")
    parser.add_argument("--target-python", choices=("cp311", "cp313"), default="cp311",
                        help="NVDA's CPython ABI for optional binary dependencies (2025.x uses cp311; 2026.1+ uses cp313)")
    args = parser.parse_args()
    try:
        import chess
    except ImportError as exc:
        raise SystemExit("python-chess is required. Install the project dependencies first.") from exc

    manifest = ROOT / "addon" / "manifest.ini"
    if not manifest.is_file():
        raise SystemExit("addon/manifest.ini is missing.")
    tested_version = os.environ.get("NVDA_CHESS_TESTED_VERSION", "")
    output_dir = ROOT / "dist"
    output_dir.mkdir(exist_ok=True)
    suffix = _archive_suffix(args.runtime_test, args.target_python, args.target_architecture)
    archive_path = output_dir / f"NVDAChessAssistant-{VERSION}{suffix}.nvda-addon"

    with tempfile.TemporaryDirectory(prefix="nvda-chess-addon-") as temp:
        stage = Path(temp)
        manifest_text = _manifest_for_build(
            manifest.read_text(encoding="utf-8"), tested_version, runtime_test=args.runtime_test
        )
        (stage / "manifest.ini").write_text(manifest_text, encoding="utf-8")
        shutil.copytree(ROOT / "addon" / "globalPlugins", stage / "globalPlugins",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copytree(ROOT / "src" / "chess_assistant", stage / "chess_assistant",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copytree(Path(chess.__file__).parent, stage / "chess",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        license_path = next((Path(importlib.metadata.distribution("chess").locate_file(file))
                             for file in importlib.metadata.files("chess")
                             if str(file).endswith("licenses/LICENSE.txt")), None)
        if license_path is None:
            raise SystemExit("Could not find the python-chess license; refusing to build without it.")
        shutil.copy2(license_path, stage / "PYTHON_CHESS_LICENSE.txt")
        shutil.copy2(ROOT / "LICENSE", stage / "LICENSE")
        shutil.copy2(ROOT / "README.md", stage / "README.md")
        _bundle_sqlite(args.target_python, args.target_architecture, stage)
        if args.include_stockfish:
            _bundle_stockfish(ROOT / "vendor" / "stockfish" / "stockfish-windows-x86-64-universal.zip", stage)
        if args.include_browser_bridge:
            host = output_dir / "NVDAChessBrowserHost.exe"
            extension = ROOT / "browser" / "extension"
            if not host.is_file():
                raise SystemExit("Browser host is missing. Build it first with python tools/build_browser_host.py.")
            if not (extension / "manifest.json").is_file():
                raise SystemExit("Browser extension files are missing from browser/extension.")
            shutil.copytree(extension, stage / "BrowserExtension" / "extension")
            host_target = stage / "BrowserBridge" / "NVDAChessBrowserHost.exe"
            host_target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(host, host_target)
        packages = []
        if args.include_ai:
            # The integration uses the stable 1.x OpenAI-compatible API.
            # Do not let a future major release silently change its runtime deps.
            # NVDA's embedded Python omits zoneinfo and Windows has no system
            # IANA database, so bundle tzdata as well as the SDK.
            packages.extend(("openai>=1,<2", "tzdata>=2024.1"))
        if args.include_uia:
            packages.append("pywinauto>=0.6.9")
        if packages:
            if args.target_architecture is None:
                raise SystemExit("Specify --target-architecture to match the installed NVDA runtime.")
            with tempfile.TemporaryDirectory(prefix="nvda-chess-dependency-wheels-") as wheel_temp:
                wheel_dir = Path(wheel_temp)
                target_args = _pip_target_args(args.target_architecture, args.target_python)
                subprocess.run([
                    sys.executable, "-m", "pip", "download", "--only-binary=:all:",
                    *target_args,
                    "--dest", str(wheel_dir), *packages,
                ], check=True)
                wheel_names = sorted(wheel_dir.glob("*.whl"))
                if not wheel_names:
                    raise SystemExit("pip did not download any requested dependency wheels.")
                for wheel_path in wheel_names:
                    _extract_wheel(wheel_path, stage)
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(stage.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(stage).as_posix())
    print(archive_path)


def _bundle_stockfish(archive_path: Path, destination: Path) -> None:
    """Copy the verified upstream universal engine and GPL/source notices into the add-on."""
    if not archive_path.is_file():
        raise SystemExit(f"Stockfish archive is missing: {archive_path}")
    digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    if digest != STOCKFISH_ARCHIVE_SHA256:
        raise SystemExit(f"Stockfish archive checksum mismatch: {digest}")
    try:
        with zipfile.ZipFile(archive_path) as source:
            if source.testzip() is not None:
                raise SystemExit("The downloaded Stockfish archive failed CRC validation.")
            engine_name = "stockfish/stockfish-windows-x86-64-universal.exe"
            license_name = "stockfish/Copying.txt"
            authors_name = "stockfish/AUTHORS"
            for name in (engine_name, license_name, authors_name):
                if name not in source.namelist():
                    raise SystemExit(f"The Stockfish archive is missing {name}.")
            engine = source.read(engine_name)
            license_text = source.read(license_name)
            authors = source.read(authors_name)
    except (OSError, zipfile.BadZipFile) as exc:
        raise SystemExit(f"Could not read the Stockfish release archive: {exc}") from exc
    if len(engine) < 1_000_000 or b"GNU GENERAL PUBLIC LICENSE" not in license_text:
        raise SystemExit("Stockfish executable or GPL license failed validation.")
    engine_dir = destination / "Stockfish"
    engine_dir.mkdir(parents=True, exist_ok=True)
    (engine_dir / "stockfish.exe").write_bytes(engine)
    (engine_dir / "STOCKFISH_COPYING.txt").write_bytes(license_text)
    (engine_dir / "STOCKFISH_AUTHORS.txt").write_bytes(authors)
    (engine_dir / "STOCKFISH_SOURCE.txt").write_text(
        "Stockfish 19 Windows x86-64 universal release binary, tag sf_19.\n"
        "Exact release source and build files: https://github.com/official-stockfish/Stockfish/tree/sf_19\n"
        "Official release assets: https://github.com/official-stockfish/Stockfish/releases/tag/sf_19\n"
        f"SHA-256 of the upstream archive: {STOCKFISH_ARCHIVE_SHA256}\n",
        encoding="utf-8",
    )


def _bundle_sqlite(target_python: str, target_architecture: str, destination: Path) -> None:
    """Bundle CPython's ABI-matched sqlite3 module for NVDA's stripped runtime."""
    key = (target_python, target_architecture)
    if key not in PYTHON_EMBED_SQLITE:
        raise SystemExit(f"No verified SQLite runtime is available for {target_python}/{target_architecture}.")
    version, url, expected_sha256, stdlib_name = PYTHON_EMBED_SQLITE[key]
    try:
        with urlopen(url, timeout=60) as response:
            payload = response.read()
    except OSError as exc:
        raise SystemExit(f"Could not download the Python {version} SQLite runtime: {exc}") from exc
    digest = hashlib.sha256(payload).hexdigest()
    if digest != expected_sha256:
        raise SystemExit(f"Python {version} embedded archive checksum mismatch: {digest}")
    try:
        with zipfile.ZipFile(BytesIO(payload)) as runtime:
            if runtime.testzip() is not None:
                raise SystemExit("The Python embedded archive failed CRC validation.")
            required = (stdlib_name, "_sqlite3.pyd", "sqlite3.dll", "LICENSE.txt")
            if any(name not in runtime.namelist() for name in required):
                raise SystemExit("The Python embedded archive is missing SQLite runtime files or its license.")
            stdlib_bytes = runtime.read(stdlib_name)
            extension = runtime.read("_sqlite3.pyd")
            sqlite_dll = runtime.read("sqlite3.dll")
            license_text = runtime.read("LICENSE.txt")
        with zipfile.ZipFile(BytesIO(stdlib_bytes)) as standard_library:
            members = [name for name in standard_library.namelist() if name.startswith("sqlite3/")]
            if not any(name in members for name in ("sqlite3/__init__.py", "sqlite3/__init__.pyc")):
                raise SystemExit("The Python embedded standard library is missing sqlite3's package initializer.")
            for name in members:
                relative = PurePosixPath(name)
                if relative.is_absolute() or ".." in relative.parts:
                    raise SystemExit(f"Unsafe path in the Python standard library: {name}")
                if name.endswith("/"):
                    continue
                target = destination.joinpath(*relative.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(standard_library.read(name))
    except (OSError, zipfile.BadZipFile) as exc:
        raise SystemExit(f"Could not read the Python {version} SQLite runtime: {exc}") from exc

    target_minor = int(target_python[3:])
    if sys.version_info.minor != target_minor:
        raise SystemExit(
            f"Build with CPython 3.{target_minor} to bundle the matching pure-Python zoneinfo module; "
            f"the current interpreter is {sys.version_info.major}.{sys.version_info.minor}."
        )
    zoneinfo_source = Path(sysconfig.get_path("stdlib")) / "zoneinfo"
    if not (zoneinfo_source / "__init__.py").is_file():
        raise SystemExit(f"The build Python standard library has no zoneinfo package: {zoneinfo_source}")
    shutil.copytree(zoneinfo_source, destination / "zoneinfo", ignore=shutil.ignore_patterns("__pycache__"))
    secrets_source = Path(sysconfig.get_path("stdlib")) / "secrets.py"
    if not secrets_source.is_file():
        raise SystemExit(f"The build Python standard library has no secrets module: {secrets_source}")
    shutil.copy2(secrets_source, destination / "secrets.py")

    (destination / "_sqlite3.pyd").write_bytes(extension)
    (destination / "sqlite3.dll").write_bytes(sqlite_dll)
    license_dir = destination / "licenses"
    license_dir.mkdir(exist_ok=True)
    (license_dir / f"PYTHON-{version}-LICENSE.txt").write_bytes(license_text)
    (destination / "PYTHON_SQLITE_SOURCE.txt").write_text(
        f"CPython {version} embedded runtime SQLite files for {target_python}/{target_architecture}.\n"
        f"Official archive: {url}\nSHA-256: {expected_sha256}\n"
        "This includes CPython's sqlite3 package and SQLite DLL, plus zoneinfo and secrets for the trimmed NVDA runtime.\n"
        "CPython license: licenses/PYTHON-" + version + "-LICENSE.txt\n"
        "SQLite is public domain; https://www.sqlite.org/copyright.html\n",
        encoding="utf-8",
    )


def _extract_wheel(wheel_path: Path, destination: Path) -> None:
    """Unpack a wheel while rejecting paths that escape the add-on staging tree."""
    with zipfile.ZipFile(wheel_path) as wheel:
        for name in wheel.namelist():
            path = PurePosixPath(name.replace("\\", "/"))
            if path.is_absolute() or ".." in path.parts or (path.parts and ":" in path.parts[0]):
                raise SystemExit(f"Unsafe path in dependency wheel: {name}")
            if name.endswith("/"):
                continue
            target = destination.joinpath(*path.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(wheel.read(name))


if __name__ == "__main__":
    main()
