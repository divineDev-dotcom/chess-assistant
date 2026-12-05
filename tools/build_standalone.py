"""Build and archive the portable Windows x64 desktop application."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STOCKFISH_SHA256 = "3c8bf1f9ea66a09350a40df4f632288285ac206d99f33ab5842c408fc30b48a7"


def _version() -> str:
    metadata = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'(?m)^version\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+)"\s*$', metadata)
    if not match:
        raise SystemExit("pyproject.toml must define a semantic version.")
    return match.group(1)


def _stage_stockfish(destination: Path) -> None:
    archive = ROOT / "vendor" / "stockfish" / "stockfish-windows-x86-64-universal.zip"
    if not archive.is_file():
        raise SystemExit(f"The pinned Stockfish release archive is missing: {archive}")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if digest != STOCKFISH_SHA256:
        raise SystemExit(f"Stockfish archive checksum mismatch: {digest}")
    required = {
        "stockfish/stockfish-windows-x86-64-universal.exe",
        "stockfish/Copying.txt",
        "stockfish/AUTHORS",
    }
    with zipfile.ZipFile(archive) as package:
        if package.testzip() is not None or not required.issubset(package.namelist()):
            raise SystemExit("The pinned Stockfish ZIP is corrupt or incomplete.")
        engine = package.read("stockfish/stockfish-windows-x86-64-universal.exe")
        license_text = package.read("stockfish/Copying.txt")
        authors = package.read("stockfish/AUTHORS")
    if len(engine) < 1_000_000 or b"GNU GENERAL PUBLIC LICENSE" not in license_text:
        raise SystemExit("Stockfish binary/license validation failed.")
    destination.mkdir(parents=True)
    (destination / "stockfish.exe").write_bytes(engine)
    (destination / "STOCKFISH_COPYING.txt").write_bytes(license_text)
    (destination / "STOCKFISH_AUTHORS.txt").write_bytes(authors)
    (destination / "STOCKFISH_SOURCE.txt").write_text(
        "Stockfish 19, official Windows x86-64 universal binary, tag sf_19.\n"
        "Source: https://github.com/official-stockfish/Stockfish/tree/sf_19\n"
        "Release: https://github.com/official-stockfish/Stockfish/releases/tag/sf_19\n"
        f"SHA-256 of upstream archive: {STOCKFISH_SHA256}\n", encoding="utf-8")


def main() -> None:
    if sys.platform != "win32":
        raise SystemExit("Build the portable desktop package on Windows; wxPython binaries are platform-specific.")
    try:
        import PyInstaller  # noqa: F401
    except ImportError as exc:
        raise SystemExit("Install the standalone extra first: python -m pip install -e '.[standalone]'") from exc
    version = _version()
    release_tag = os.environ.get("GITHUB_REF_NAME", "")
    if release_tag and release_tag.removeprefix("v") != version:
        raise SystemExit(f"Release tag {release_tag!r} does not match project version {version!r}.")
    output_dir = ROOT / "dist"
    app_dir = output_dir / "ChessAssistant"
    output_dir.mkdir(exist_ok=True)
    shutil.rmtree(app_dir, ignore_errors=True)
    with tempfile.TemporaryDirectory(prefix="chess-assistant-build-") as temporary:
        temp = Path(temporary)
        _stage_stockfish(temp / "Stockfish")
        command = [
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--windowed",
            "--name", "ChessAssistant", "--distpath", str(output_dir),
            "--workpath", str(temp / "work"), "--specpath", str(temp),
            "--paths", str(ROOT / "src"), "--collect-data", "chess_assistant",
            "--collect-submodules", "openai", "--collect-all", "tzdata",
            "--hidden-import", "pythoncom", "--hidden-import", "pywintypes",
            "--hidden-import", "win32com.client", "--add-data",
            f"{temp / 'Stockfish'};Stockfish", "--add-data", f"{ROOT / 'LICENSE'};.",
            str(ROOT / "tools" / "standalone_entry.py"),
        ]
        subprocess.run(command, cwd=ROOT, check=True)
    if not (app_dir / "ChessAssistant.exe").is_file():
        raise SystemExit("PyInstaller completed without creating ChessAssistant.exe.")
    archive = output_dir / f"ChessAssistant-{version}-windows-x64.zip"
    archive.unlink(missing_ok=True)
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as package:
        for path in sorted(app_dir.rglob("*")):
            if path.is_file():
                package.write(path, (Path("ChessAssistant") / path.relative_to(app_dir)).as_posix())
    print(archive)


if __name__ == "__main__":
    main()
