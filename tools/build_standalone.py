"""Build and archive the portable Windows x64 desktop application."""

from __future__ import annotations

import hashlib
import argparse
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STOCKFISH_SHA256 = "3c8bf1f9ea66a09350a40df4f632288285ac206d99f33ab5842c408fc30b48a7"
NVDA_CONTROLLER_CLIENT_SHA256 = "41160c1a1b2cf753d9fa51075eef9da0ca48415d59b1d0015affe5fcea42285c"
VOICE_ASSET_SHA256 = {
    "en_US-hfc_female-medium.onnx": "914c473788fc1fa8b63ace1cdcdb44588f4ae523d3ab37df1536616835a140b7",
    "en_US-hfc_female-medium.onnx.json": "03f1fa0622b80463283592d97aca9f6e89aec345a5c56b7257723e0093c58b6c",
    "MODEL_CARD": "108e287f2128ef724e67b0e7b5f886c3f9b5ec7eaa0e07554b815d7d683c4fc3",
    "vosk-model-small-en-us-0.15.zip": "30f26242c4eb449f948e42cb302dd7a686cb29a3423a8367f99ff41780942498",
    "VOSK_COPYING.txt": "bb618af833c817ab01c1564bd3ec75ba4b4f9cf30910a4a2168e30a674ee8cc6",
}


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


def _stage_nvda_controller_client(destination: Path) -> None:
    """Bundle NV Access's x64 speech bridge so direct NVDA announcements work."""
    source = ROOT / "vendor" / "nvda-controller-client" / "x64" / "nvdaControllerClient.dll"
    license_file = ROOT / "vendor" / "nvda-controller-client" / "license.txt"
    if not source.is_file() or hashlib.sha256(source.read_bytes()).hexdigest() != NVDA_CONTROLLER_CLIENT_SHA256:
        raise SystemExit("The pinned NVDA Controller Client DLL is missing or failed its SHA-256 check.")
    if not license_file.is_file():
        raise SystemExit("The NVDA Controller Client LGPL license file is missing.")
    destination.mkdir(parents=True)
    shutil.copy2(source, destination / source.name)
    shutil.copy2(license_file, destination / "NVDA_CONTROLLER_CLIENT_LICENSE.txt")
    (destination / "NVDA_CONTROLLER_CLIENT_SOURCE.txt").write_text(
        "NVDA Controller Client API 3.0, x64.\n"
        "Source: https://github.com/nvaccess/nvda/tree/release-2026.3.2/extras/controllerClient\n"
        "Official release asset: https://download.nvaccess.org/releases/2026.3.2/nvda_2026.3.2_controllerClient.zip\n"
        f"SHA-256: {NVDA_CONTROLLER_CLIENT_SHA256}\n", encoding="utf-8")


def _stage_maia3(app_dir: Path) -> None:
    """Include the independently frozen Maia-3 CPU UCI engine and its license."""
    built_engine = ROOT / "build" / "maia3-dist" / "maia3-uci"
    executable = built_engine / "maia3-uci.exe"
    license_file = ROOT / "vendor" / "maia3" / "LICENSE"
    provenance = ROOT / "vendor" / "maia3" / "CHESS_ASSISTANT_UPSTREAM.txt"
    if not executable.is_file():
        raise SystemExit(
            "The bundled Maia-3 engine has not been built. Run "
            "tools/build_maia3_uci.ps1 before packaging Chess Assistant."
        )
    if not license_file.is_file() or not provenance.is_file():
        raise SystemExit("The Maia-3 license or upstream attribution file is missing.")
    destination = app_dir / "_internal" / "Maia3"
    shutil.copytree(built_engine, destination, dirs_exist_ok=True)
    shutil.copy2(license_file, destination / "MAIA3_LICENSE.txt")
    shutil.copy2(provenance, destination / "MAIA3_UPSTREAM.txt")
    (destination / "MAIA3_CHECKPOINTS.txt").write_text(
        "Maia-3 checkpoint files are not bundled. On first use, Maia downloads the selected model from Hugging Face and caches it locally.\n"
        "Model choices: Maia-3 5M (CPU recommended), 23M, or 79M.\n",
        encoding="utf-8",
    )


def _download(url: str, path: Path, expected_sha256: str = "") -> None:
    if path.is_file() and path.stat().st_size:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if not expected_sha256 or digest == expected_sha256:
            return
        path.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(url, headers={"User-Agent": "ChessAssistant-build/0.3"})
    with urllib.request.urlopen(request, timeout=90) as response, path.open("wb") as output:
        shutil.copyfileobj(response, output)
    if expected_sha256 and hashlib.sha256(path.read_bytes()).hexdigest() != expected_sha256:
        path.unlink(missing_ok=True)
        raise SystemExit(f"Voice asset checksum mismatch: {path.name}")


def _stage_voice_models(destination: Path) -> None:
    """Fetch pinned offline English female TTS and speech recognition assets."""
    cache = ROOT / "build" / "voice-cache"
    piper_dir = cache / "hfc_female"
    piper_url = "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/en/en_US/hfc_female/medium/"
    for filename in ("en_US-hfc_female-medium.onnx", "en_US-hfc_female-medium.onnx.json", "MODEL_CARD"):
        _download(piper_url + filename, piper_dir / filename, VOICE_ASSET_SHA256[filename])
    vosk_zip = cache / "vosk-model-small-en-us-0.15.zip"
    _download("https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip", vosk_zip,
              VOICE_ASSET_SHA256[vosk_zip.name])
    vosk_license = cache / "VOSK_COPYING.txt"
    _download("https://raw.githubusercontent.com/alphacep/vosk-api/3be6700ffe40f9af15c988f1dea247ad4d16ec76/COPYING", vosk_license,
              VOICE_ASSET_SHA256[vosk_license.name])
    with zipfile.ZipFile(vosk_zip) as archive:
        if archive.testzip() is not None or not any(name.endswith("/am/final.mdl") for name in archive.namelist()):
            raise SystemExit("The downloaded Vosk speech recognition model is corrupt or incomplete.")
        archive.extractall(destination)
    shutil.copy2(piper_dir / "en_US-hfc_female-medium.onnx", destination / "en_US-hfc_female-medium.onnx")
    shutil.copy2(piper_dir / "en_US-hfc_female-medium.onnx.json", destination / "en_US-hfc_female-medium.onnx.json")
    shutil.copy2(piper_dir / "MODEL_CARD", destination / "PIPER_HFC_FEMALE_MODEL_CARD.txt")
    (destination / "PIPER_HFC_FEMALE_ATTRIBUTION.txt").write_text(
        "Piper en_US-hfc_female-medium, English (United States), single-speaker medium-quality voice.\n"
        "Piper voice release: v1.0.0. The bundled model is unchanged.\n"
        "Model card dataset: Hi-Fi Captain (HFC); the model card records fine-tuning from the U.S. English Lessac medium voice.\n"
        "Dataset/model license: Creative Commons Attribution-NonCommercial-ShareAlike 4.0 International (CC BY-NC-SA 4.0).\n"
        "License: https://creativecommons.org/licenses/by-nc-sa/4.0/\n"
        "Model card: https://huggingface.co/rhasspy/piper-voices/tree/v1.0.0/en/en_US/hfc_female/medium\n"
        "The voice asset is for non-commercial use under its stated license; the app's source-code license does not replace it.\n",
        encoding="utf-8",
    )
    shutil.copy2(vosk_license, destination / "VOSK_COPYING.txt")


def _stage_documentation(app_dir: Path) -> None:
    """Include user-facing setup, help, and bundled-asset notices with the ZIP."""
    documentation = app_dir / "Documentation"
    documentation.mkdir(parents=True, exist_ok=True)
    files = {
        ROOT / "README.md": documentation / "README.md",
        ROOT / "CHANGELOG.md": documentation / "CHANGELOG.md",
        ROOT / "LICENSE": documentation / "LICENSE.txt",
        ROOT / "CONTRIBUTING.md": documentation / "CONTRIBUTING.md",
        ROOT / "SECURITY.md": documentation / "SECURITY.md",
        ROOT / "docs" / "installation.md": documentation / "Installation.md",
        ROOT / "docs" / "user_manual.md": documentation / "User_Manual.md",
        ROOT / "docs" / "on_device_ml.md": documentation / "On_Device_ML.md",
        ROOT / "docs" / "professional_workflows.md": documentation / "Professional_Workflows.md",
        ROOT / "docs" / "keyboard_shortcuts.md": documentation / "Keyboard_Shortcuts.md",
        ROOT / "docs" / "troubleshooting.md": documentation / "Troubleshooting.md",
        ROOT / "docs" / "architecture.md": documentation / "Architecture.md",
        ROOT / "docs" / "roadmap.md": documentation / "Project_Status.md",
        app_dir / "_internal" / "Accessibility" / "NVDA_CONTROLLER_CLIENT_LICENSE.txt": documentation / "NVDA_CONTROLLER_CLIENT_LICENSE.txt",
        app_dir / "_internal" / "VoiceModels" / "VOSK_COPYING.txt": documentation / "VOSK_COPYING.txt",
        app_dir / "_internal" / "VoiceModels" / "PIPER_HFC_FEMALE_MODEL_CARD.txt": documentation / "PIPER_HFC_FEMALE_MODEL_CARD.txt",
    }
    stockfish_license = app_dir / "_internal" / "Stockfish" / "STOCKFISH_COPYING.txt"
    stockfish_authors = app_dir / "_internal" / "Stockfish" / "STOCKFISH_AUTHORS.txt"
    if stockfish_license.is_file() and stockfish_authors.is_file():
        files[stockfish_license] = documentation / "STOCKFISH_COPYING.txt"
        files[stockfish_authors] = documentation / "STOCKFISH_AUTHORS.txt"
    maia_license = app_dir / "_internal" / "Maia3" / "MAIA3_LICENSE.txt"
    maia_upstream = app_dir / "_internal" / "Maia3" / "MAIA3_UPSTREAM.txt"
    if maia_license.is_file() and maia_upstream.is_file():
        files[maia_license] = documentation / "MAIA3_LICENSE.txt"
        files[maia_upstream] = documentation / "MAIA3_UPSTREAM.txt"
    attribution = app_dir / "_internal" / "VoiceModels" / "PIPER_HFC_FEMALE_ATTRIBUTION.txt"
    files[attribution] = documentation / "PIPER_HFC_FEMALE_ATTRIBUTION.txt"
    missing = [str(source) for source in files if not source.is_file()]
    if missing:
        raise SystemExit("Required release documentation or attribution is missing: " + ", ".join(missing))
    for source, destination in files.items():
        shutil.copy2(source, destination)


def _write_release_archive(app_dir: Path, archive: Path) -> None:
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.unlink(missing_ok=True)
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as package:
        for path in sorted(app_dir.rglob("*")):
            if path.is_file():
                package.write(path, (Path("ChessAssistant") / path.relative_to(app_dir)).as_posix())


def _verify_standalone_bundle(app_dir: Path, *, include_stockfish: bool, include_maia: bool) -> None:
    """Fail packaging early if required runtime files were not collected."""
    required = [
        app_dir / "ChessAssistant.exe",
        app_dir / "_internal" / "chess_assistant" / "openings_data" / "a.tsv",
        app_dir / "_internal" / "chess_assistant" / "openings_data" / "b.tsv",
        app_dir / "_internal" / "chess_assistant" / "openings_data" / "c.tsv",
        app_dir / "_internal" / "chess_assistant" / "openings_data" / "d.tsv",
        app_dir / "_internal" / "chess_assistant" / "openings_data" / "e.tsv",
        app_dir / "_internal" / "VoiceModels" / "en_US-hfc_female-medium.onnx",
        app_dir / "_internal" / "VoiceModels" / "en_US-hfc_female-medium.onnx.json",
        app_dir / "_internal" / "VoiceModels" / "vosk-model-small-en-us-0.15" / "am" / "final.mdl",
        app_dir / "_internal" / "chess_assistant" / "assets" / "sounds" / "KENNEY_ATTRIBUTION.txt",
        app_dir / "_internal" / "chess_assistant" / "assets" / "sounds" / "soft_wood_Move.wav",
        app_dir / "_internal" / "chess_assistant" / "assets" / "sounds" / "bright_clicks_Move.wav",
        app_dir / "_internal" / "chess_assistant" / "assets" / "sounds" / "retro_arcade_Move.wav",
    ]
    if include_stockfish:
        required.append(app_dir / "_internal" / "Stockfish" / "stockfish.exe")
    if include_maia:
        required.append(app_dir / "_internal" / "Maia3" / "maia3-uci.exe")
    missing = [str(path.relative_to(app_dir)) for path in required if not path.is_file()]
    pydantic_extensions = list((app_dir / "_internal" / "pydantic_core").glob("_pydantic_core*.pyd"))
    if not pydantic_extensions:
        missing.append("_internal/pydantic_core/_pydantic_core*.pyd")
    if missing:
        raise SystemExit("Standalone bundle is incomplete; missing: " + ", ".join(missing))


def main() -> None:
    if sys.platform != "win32":
        raise SystemExit("Build the portable desktop package on Windows; wxPython binaries are platform-specific.")
    try:
        import PyInstaller  # noqa: F401
    except ImportError as exc:
        raise SystemExit("Install the standalone extra first: python -m pip install -e '.[standalone]'") from exc
    try:
        import wx  # noqa: F401
    except ImportError as exc:
        raise SystemExit(
            "wxPython is required in the build environment; install the standalone extra before packaging. "
            "The build is stopped to prevent publishing an app that cannot open its interface."
        ) from exc
    required_modules = ("openai", "vosk", "sounddevice")
    missing_modules = [name for name in required_modules if importlib.util.find_spec(name) is None]
    piper_package = "piper_tts" if importlib.util.find_spec("piper_tts") else "piper"
    piper_voice_module = f"{piper_package}.voice"
    if importlib.util.find_spec(piper_voice_module) is None:
        missing_modules.append("piper-tts voice module")
    if missing_modules:
        raise SystemExit(
            "The standalone build environment is missing required feature dependencies: "
            + ", ".join(missing_modules)
            + ". Install them with `python -m pip install -e '.[standalone]'` before packaging."
        )
    version = _version()
    parser = argparse.ArgumentParser(description="Build the portable Chess Assistant package.")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist",
                        help="Output folder (defaults to the repository dist folder).")
    parser.add_argument(
        "--variant", choices=("full", "without-maia", "without-maia-stockfish"), default="full",
        help="Optional engine assets included in this portable installation.",
    )
    args = parser.parse_args()
    include_maia = args.variant == "full"
    include_stockfish = args.variant != "without-maia-stockfish"
    release_tag = os.environ.get("GITHUB_REF_NAME", "")
    is_tag_build = os.environ.get("GITHUB_REF_TYPE") == "tag"
    if is_tag_build and release_tag.removeprefix("v") != version:
        raise SystemExit(f"Release tag {release_tag!r} does not match project version {version!r}.")
    output_dir = args.output_dir.resolve()
    app_dir = output_dir / "ChessAssistant"
    archive = output_dir / f"ChessAssistant-{version}-windows-x64-{args.variant}.zip"
    output_dir.mkdir(parents=True, exist_ok=True)
    if app_dir.exists() or archive.exists():
        raise SystemExit(
            f"Refusing to overwrite an existing app or archive in {output_dir}. Choose a fresh --output-dir; "
            "the existing files may belong to a running application or an earlier build."
        )
    with tempfile.TemporaryDirectory(prefix="chess-assistant-build-") as temporary:
        temp = Path(temporary)
        staging_dist = temp / "dist"
        staging_dist.mkdir()
        if include_stockfish:
            _stage_stockfish(temp / "Stockfish")
        _stage_voice_models(temp / "VoiceModels")
        _stage_nvda_controller_client(temp / "Accessibility")
        command = [
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--windowed",
            "--name", "ChessAssistant", "--distpath", str(staging_dist),
            "--workpath", str(temp / "work"), "--specpath", str(temp),
            "--paths", str(ROOT / "src"), "--collect-data", "chess_assistant",
            "--collect-submodules", "openai", "--collect-all", "pydantic", "--collect-all", "pydantic_core",
            "--collect-submodules", "win32com", "--hidden-import", "pythoncom", "--hidden-import", "pywintypes",
            "--hidden-import", "pydantic_core._pydantic_core", "--collect-all", "tzdata",
            "--hidden-import", piper_voice_module, "--collect-data", piper_package,
            "--collect-all", "vosk", "--collect-all", "sounddevice",
            "--collect-all", "_sounddevice_data", "--add-data", f"{temp / 'VoiceModels'};VoiceModels",
            "--add-binary", f"{temp / 'Accessibility' / 'nvdaControllerClient.dll'};Accessibility",
            "--add-data", f"{temp / 'Accessibility' / 'NVDA_CONTROLLER_CLIENT_LICENSE.txt'};Accessibility",
            "--add-data", f"{temp / 'Accessibility' / 'NVDA_CONTROLLER_CLIENT_SOURCE.txt'};Accessibility",
            "--add-data", f"{ROOT / 'LICENSE'};.",
            str(ROOT / "tools" / "standalone_entry.py"),
        ]
        if include_stockfish:
            command.extend(("--add-data", f"{temp / 'Stockfish'};Stockfish"))
        subprocess.run(command, cwd=ROOT, check=True)
        staged_app = staging_dist / "ChessAssistant"
        if not (staged_app / "ChessAssistant.exe").is_file():
            raise SystemExit("PyInstaller completed without creating ChessAssistant.exe.")
        if include_maia:
            _stage_maia3(staged_app)
        (staged_app / "PACKAGE_VARIANT.txt").write_text(
            f"Chess Assistant {version} Windows x64 package: {args.variant}.\n"
            f"Bundled local Stockfish: {'yes' if include_stockfish else 'no'}.\n"
            f"Bundled Maia-3 engine: {'yes' if include_maia else 'no'}.\n",
            encoding="utf-8",
        )
        _stage_documentation(staged_app)
        _verify_standalone_bundle(
            staged_app, include_stockfish=include_stockfish, include_maia=include_maia,
        )
        staged_archive = temp / archive.name
        _write_release_archive(staged_app, staged_archive)
        # Publish only after the executable, required runtime assets, and ZIP validate.
        shutil.move(str(staged_app), str(app_dir))
        shutil.move(str(staged_archive), str(archive))
    print(archive)


if __name__ == "__main__":
    main()
