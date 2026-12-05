import hashlib
import zipfile
from io import BytesIO
from pathlib import Path

import pytest

from tools import build_addon
from tools.build_addon import (
    _archive_suffix,
    _bundle_stockfish,
    _extract_wheel,
    _manifest_for_build,
    _pip_target_args,
)


@pytest.mark.parametrize(("target_python", "expected"), [
    ("cp311", ["--python-version", "3.11", "--implementation", "cp", "--abi", "cp311"]),
    ("cp313", ["--python-version", "3.13", "--implementation", "cp", "--abi", "cp313"]),
])
def test_addon_builder_targets_optional_wheels_to_nvda_python(target_python, expected):
    actual = _pip_target_args("win_amd64", target_python)
    assert actual == ["--platform", "win_amd64", *expected]


def test_nvda_python_313_requires_the_supported_64_bit_target():
    with pytest.raises(SystemExit, match="require 64-bit Python"):
        _pip_target_args("win32", "cp313")


def test_runtime_test_archive_name_identifies_the_embedded_nvda_abi():
    assert _archive_suffix(True, "cp313", "win_amd64") == "-runtime-test-cp313-win_amd64"
    assert _archive_suffix(True, "cp311", "win32") == "-runtime-test-cp311-win32"
    assert _archive_suffix(False, "cp313", "win_amd64") == "-cp313-win_amd64"


def test_optional_binary_dependencies_require_an_explicit_target_architecture():
    with pytest.raises(SystemExit, match="explicit NVDA architecture"):
        _pip_target_args(None, "cp311")


def test_addon_builder_extracts_wheel_contents(tmp_path):
    wheel = tmp_path / "example-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("example/__init__.py", "VALUE = 1\n")
        archive.writestr("example-1.0.dist-info/METADATA", "Name: example\nVersion: 1.0\n")

    destination = tmp_path / "stage"
    _extract_wheel(wheel, destination)

    assert (destination / "example" / "__init__.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert (destination / "example-1.0.dist-info" / "METADATA").is_file()


def test_addon_builder_rejects_wheel_path_traversal(tmp_path):
    wheel = tmp_path / "malicious-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("../outside.py", "unsafe")

    with pytest.raises(SystemExit, match="Unsafe path"):
        _extract_wheel(wheel, tmp_path / "stage")
    assert not (tmp_path / "outside.py").exists()


def test_addon_builder_bundles_only_the_pinned_stockfish_binary_with_gpl_notices(tmp_path, monkeypatch):
    source = tmp_path / "stockfish.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("stockfish/stockfish-windows-x86-64-universal.exe", b"MZ" + b"x" * 1_000_000)
        archive.writestr("stockfish/Copying.txt", "GNU GENERAL PUBLIC LICENSE Version 3")
        archive.writestr("stockfish/AUTHORS", "Stockfish contributors")
        archive.writestr("stockfish/src/main.cpp", "source not copied into runtime package")
    monkeypatch.setattr(build_addon, "STOCKFISH_ARCHIVE_SHA256", hashlib.sha256(source.read_bytes()).hexdigest())
    destination = tmp_path / "addon"
    _bundle_stockfish(source, destination)

    engine = destination / "Stockfish" / "stockfish.exe"
    assert engine.read_bytes().startswith(b"MZ")
    assert (destination / "Stockfish" / "STOCKFISH_COPYING.txt").is_file()
    assert (destination / "Stockfish" / "STOCKFISH_AUTHORS.txt").is_file()
    notice = (destination / "Stockfish" / "STOCKFISH_SOURCE.txt").read_text(encoding="utf-8")
    assert "tree/sf_19" in notice
    assert not (destination / "Stockfish" / "src").exists()


def test_addon_builder_bundles_python_abi_matched_sqlite_runtime(tmp_path, monkeypatch):
    standard_library = BytesIO()
    with zipfile.ZipFile(standard_library, "w") as archive:
        archive.writestr("sqlite3/__init__.pyc", b"compiled sqlite package")
        archive.writestr("sqlite3/dbapi2.pyc", b"compiled sqlite dbapi")
    runtime = BytesIO()
    with zipfile.ZipFile(runtime, "w") as archive:
        archive.writestr("python311.zip", standard_library.getvalue())
        archive.writestr("_sqlite3.pyd", b"MZ extension")
        archive.writestr("sqlite3.dll", b"MZ sqlite")
        archive.writestr("LICENSE.txt", "Python Software Foundation License")
    payload = runtime.getvalue()
    monkeypatch.setattr(build_addon, "PYTHON_EMBED_SQLITE", {
        ("cp311", "win32"): ("3.11.9", "https://python.invalid/runtime.zip",
                               hashlib.sha256(payload).hexdigest(), "python311.zip"),
    })
    monkeypatch.setattr(build_addon, "urlopen", lambda *_args, **_kwargs: BytesIO(payload))

    destination = tmp_path / "addon"
    build_addon._bundle_sqlite("cp311", "win32", destination)

    assert (destination / "sqlite3" / "__init__.pyc").read_bytes() == b"compiled sqlite package"
    assert (destination / "sqlite3" / "dbapi2.pyc").read_bytes() == b"compiled sqlite dbapi"
    assert (destination / "_sqlite3.pyd").read_bytes() == b"MZ extension"
    assert (destination / "sqlite3.dll").read_bytes() == b"MZ sqlite"
    assert (destination / "licenses" / "PYTHON-3.11.9-LICENSE.txt").is_file()


def test_runtime_test_manifest_asks_nvda_to_warn_that_addon_is_untested():
    source = Path(__file__).parents[1] / "addon" / "manifest.ini"
    manifest = source.read_text(encoding="utf-8")
    test_manifest = _manifest_for_build(manifest, "", runtime_test=True)
    assert 'minimumNVDAVersion = "0.0.0"' in test_manifest
    assert 'lastTestedNVDAVersion = "0.0.0"' in test_manifest
    assert 'lastTestedNVDAVersion = "2024.1"' in manifest


def test_release_manifest_requires_actual_tested_version():
    manifest = ('name = "example"\nminimumNVDAVersion = "2024.1"\n'
                'lastTestedNVDAVersion = "2024.1"\n')
    with pytest.raises(SystemExit, match="only after testing"):
        _manifest_for_build(manifest, "", runtime_test=False)
    assert _manifest_for_build(manifest, "2025.3.2", runtime_test=False).endswith(
        'lastTestedNVDAVersion = "2025.3.2"\n'
    )
