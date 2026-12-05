"""Collect a support report without reading or exposing credential values."""

from __future__ import annotations

import importlib.metadata
import importlib.util
import platform
import sqlite3
import sys
from pathlib import Path
from typing import Any


def collect_diagnostics(database: Any) -> str:
    """Return environment and local-library health checks, excluding secrets."""
    lines = [
        "NVDA Chess Assistant diagnostics",
        f"Operating system: {platform.platform()}",
        f"Python: {platform.python_version()} ({platform.architecture()[0]})",
        f"NVDA runtime: {'detected' if 'globalPluginHandler' in sys.modules else 'not detected'}",
    ]
    for distribution in ("nvda-chess-assistant", "chess", "wxPython", "openai", "pywinauto", "keyring"):
        try:
            version = importlib.metadata.version(distribution)
        except importlib.metadata.PackageNotFoundError:
            version = "not installed"
        lines.append(f"{distribution}: {version}")
    lines.append(f"python-chess importable: {_module_available('chess')}")
    lines.append(f"wxPython importable: {_module_available('wx')}")
    db_path: Path = database.path
    lines.append(f"Database file exists: {db_path.is_file()}")
    try:
        health = database.get_health_summary()
        lines.append(f"Database schema version: {health['schema_version']}")
        lines.append(f"Database quick check: {health['integrity']}")
        lines.append(f"Saved games: {health['game_count']}")
    except (sqlite3.Error, RuntimeError) as exc:
        lines.append(f"Database schema version: unavailable ({type(exc).__name__})")
        lines.append(f"Database quick check: failed ({type(exc).__name__})")
        lines.append(f"Saved games: unavailable ({type(exc).__name__})")
    engine_path = database.get_setting("engine.path")
    lines.append(f"Stockfish executable configured: {bool(engine_path)}")
    lines.append(f"Configured Stockfish executable exists: {bool(engine_path and Path(engine_path).is_file())}")
    lines.append("Credential values: not included")
    return "\n".join(lines)


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return name in sys.modules
