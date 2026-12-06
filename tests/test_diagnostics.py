from chess_assistant.database import GameDatabase
from chess_assistant.diagnostics import collect_diagnostics


def test_diagnostics_reports_library_health_without_secrets_or_paths(tmp_path):
    db = GameDatabase(tmp_path / "private-library.sqlite3")
    db.set_setting("engine.path", str(tmp_path / "missing-stockfish.exe"))
    db.set_setting("lichess.username", "private-player")

    report = collect_diagnostics(db)

    assert "Database quick check: ok" in report
    assert "Database schema version: 10" in report
    assert "Saved games: 0" in report
    assert "Configured Stockfish executable exists: False" in report
    assert "Credential values: not included" in report
    assert "private-player" not in report
    assert "private-library.sqlite3" not in report
    assert "missing-stockfish.exe" not in report
    db.close()
