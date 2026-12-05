from pathlib import Path

from chess_assistant.application import default_database_path, save_database_path


def test_database_path_setting_persists_per_user_and_supports_environment_override(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.delenv("NVDA_CHESS_DB_PATH", raising=False)
    default = tmp_path / "appdata" / "NVDAChessAssistant" / "games.sqlite3"
    assert default_database_path() == default

    selected = tmp_path / "library" / "personal-games.sqlite3"
    assert save_database_path(selected) == selected.resolve()
    assert default_database_path() == selected.resolve()

    override = tmp_path / "override.sqlite3"
    monkeypatch.setenv("NVDA_CHESS_DB_PATH", str(override))
    assert default_database_path() == override.resolve()
    assert Path(tmp_path / "appdata" / "NVDAChessAssistant" / "application.json").is_file()
