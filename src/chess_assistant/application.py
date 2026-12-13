"""Standalone Windows desktop application entry point."""

from __future__ import annotations

import json
import os
from pathlib import Path


APP_DATA_DIRECTORY = "ChessAssistant"
LEGACY_DATA_DIRECTORY = "NVDAChessAssistant"


def application_data_directory() -> Path:
    """Use migrated NVDA-era data when present; otherwise use the app's new profile."""
    base = Path(os.environ.get("APPDATA", Path.home())).expanduser()
    legacy = base / LEGACY_DATA_DIRECTORY
    if _has_existing_profile_data(legacy):
        return legacy
    return base / APP_DATA_DIRECTORY


def configure_model_cache_environment() -> Path:
    """Keep Hugging Face model downloads with the selected Chess Assistant profile.

    An explicit HF_HOME remains authoritative for users who manage model caches
    themselves. The cache directory is created lazily by the model downloader.
    """
    configured = os.environ.get("HF_HOME", "").strip()
    target = Path(configured).expanduser() if configured else application_data_directory() / "model-cache"
    os.environ["HF_HOME"] = str(target)
    return target


def _has_existing_profile_data(directory: Path) -> bool:
    """Recognize known profile files without creating or modifying either location."""
    if not directory.is_dir():
        return False
    if (directory / "application.json").is_file() or (directory / "games.sqlite3").is_file():
        return True
    return any(path.is_file() for pattern in ("*.sqlite3", "*.sqlite", "*.db") for path in directory.glob(pattern))


def default_database_path() -> Path:
    root = application_data_directory()
    override = os.environ.get("CHESS_ASSISTANT_DB_PATH", os.environ.get("NVDA_CHESS_DB_PATH", "")).strip()
    if override:
        return Path(override).expanduser().resolve()
    try:
        config = json.loads((root / "application.json").read_text(encoding="utf-8"))
        configured = config.get("databasePath") if isinstance(config, dict) else None
        if isinstance(configured, str) and configured.strip():
            return Path(configured).expanduser().resolve()
    except (OSError, ValueError, TypeError):
        pass
    return root / "games.sqlite3"


def save_database_path(path: str | Path) -> Path:
    """Persist the local SQLite path in non-secret per-user app configuration."""
    root = application_data_directory()
    config_path = root / "application.json"
    target = Path(path).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data["databasePath"] = str(target)
    temporary = config_path.with_suffix(".json.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, config_path)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def main() -> None:
    from .startup_errors import install_global_exception_handlers, report_exception

    install_global_exception_handlers()
    configure_model_cache_environment()
    try:
        import wx
    except ImportError as exc:
        raise SystemExit("wxPython is needed for the desktop interface. Install the 'standalone' extra.") from exc
    from .database import GameDatabase
    from .ui import ChessFrame, schedule_startup_view

    class ChessApp(wx.App):
        def OnInit(self):
            try:
                db = GameDatabase(default_database_path())
                self.frame = ChessFrame(db)
                self.frame.Show()
                schedule_startup_view(self.frame)
                return True
            except Exception as exc:
                report_exception(type(exc), exc, exc.__traceback__, context="Chess Assistant failed to start")
                return False

        def OnExceptionInMainLoop(self):
            import sys

            exc_type, exc, tb = sys.exc_info()
            if exc_type is not None:
                report_exception(exc_type, exc, tb, context="Chess Assistant UI error")
            return False

    try:
        ChessApp(False).MainLoop()
    except Exception as exc:
        report_exception(type(exc), exc, exc.__traceback__, context="Chess Assistant main loop failed")
        raise
