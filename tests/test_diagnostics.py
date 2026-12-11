from chess_assistant.database import SCHEMA_VERSION, GameDatabase
from chess_assistant.diagnostics import collect_diagnostics
from chess_assistant import diagnostics


def test_diagnostics_reports_library_health_without_secrets_or_paths(tmp_path):
    db = GameDatabase(tmp_path / "private-library.sqlite3")
    db.set_setting("engine.path", str(tmp_path / "missing-stockfish.exe"))
    db.set_setting("lichess.username", "private-player")

    report = collect_diagnostics(db)

    assert "Database quick check: ok" in report
    assert f"Database schema version: {SCHEMA_VERSION}" in report
    assert "Saved games: 0" in report
    assert "Configured Stockfish executable exists: False" in report
    assert "Credential values: not included" in report
    assert "private-player" not in report
    assert "private-library.sqlite3" not in report
    assert "missing-stockfish.exe" not in report
    db.close()


def test_module_probe_falls_back_to_loaded_modules_when_spec_lookup_fails(monkeypatch):
    import sys

    monkeypatch.setattr(diagnostics.importlib.util, "find_spec", lambda _name: (_ for _ in ()).throw(ValueError()))
    sys.modules["chess_assistant_probe_loaded"] = object()
    try:
        assert diagnostics._module_available("chess_assistant_probe_loaded")
        assert not diagnostics._module_available("chess_assistant_probe_missing")
    finally:
        sys.modules.pop("chess_assistant_probe_loaded", None)
