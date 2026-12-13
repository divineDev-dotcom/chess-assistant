import os
from pathlib import Path

from chess_assistant.application import (
    application_data_directory,
    configure_model_cache_environment,
    default_database_path,
    save_database_path,
)


def test_database_path_uses_new_profile_and_supports_environment_override(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.delenv("CHESS_ASSISTANT_DB_PATH", raising=False)
    monkeypatch.delenv("NVDA_CHESS_DB_PATH", raising=False)
    default = tmp_path / "appdata" / "ChessAssistant" / "games.sqlite3"
    assert default_database_path() == default

    selected = tmp_path / "library" / "personal-games.sqlite3"
    assert save_database_path(selected) == selected.resolve()
    assert default_database_path() == selected.resolve()

    override = tmp_path / "override.sqlite3"
    monkeypatch.setenv("NVDA_CHESS_DB_PATH", str(override))
    assert default_database_path() == override.resolve()
    assert Path(tmp_path / "appdata" / "ChessAssistant" / "application.json").is_file()


def test_existing_nvda_profile_is_used_without_moving_its_data(tmp_path, monkeypatch):
    appdata = tmp_path / "appdata"
    legacy = appdata / "NVDAChessAssistant"
    legacy.mkdir(parents=True)
    (legacy / "games.sqlite3").write_bytes(b"existing profile marker")
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.delenv("CHESS_ASSISTANT_DB_PATH", raising=False)
    monkeypatch.delenv("NVDA_CHESS_DB_PATH", raising=False)
    monkeypatch.delenv("HF_HOME", raising=False)

    assert application_data_directory() == legacy
    assert default_database_path() == legacy / "games.sqlite3"
    assert configure_model_cache_environment() == legacy / "model-cache"
    assert (legacy / "games.sqlite3").read_bytes() == b"existing profile marker"


def test_new_profile_is_used_when_no_legacy_nvda_data_exists(tmp_path, monkeypatch):
    appdata = tmp_path / "appdata"
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.delenv("CHESS_ASSISTANT_DB_PATH", raising=False)
    monkeypatch.delenv("NVDA_CHESS_DB_PATH", raising=False)

    assert application_data_directory() == appdata / "ChessAssistant"
    assert not (appdata / "NVDAChessAssistant").exists()


def test_model_cache_uses_the_selected_profile_and_respects_hf_override(tmp_path, monkeypatch):
    appdata = tmp_path / "appdata"
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.delenv("HF_HOME", raising=False)
    assert configure_model_cache_environment() == appdata / "ChessAssistant" / "model-cache"
    assert Path(os.environ["HF_HOME"]) == appdata / "ChessAssistant" / "model-cache"

    monkeypatch.setenv("HF_HOME", "   ")
    assert configure_model_cache_environment() == appdata / "ChessAssistant" / "model-cache"

    selected = tmp_path / "shared-huggingface-cache"
    monkeypatch.setenv("HF_HOME", str(selected))
    assert configure_model_cache_environment() == selected
