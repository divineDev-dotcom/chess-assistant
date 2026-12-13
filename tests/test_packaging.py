from pathlib import Path

import pytest

from tools.build_standalone import _verify_standalone_bundle


def _create_shared_package_files(app_dir: Path):
    files = (
        "ChessAssistant.exe",
        "_internal/chess_assistant/openings_data/a.tsv",
        "_internal/chess_assistant/openings_data/b.tsv",
        "_internal/chess_assistant/openings_data/c.tsv",
        "_internal/chess_assistant/openings_data/d.tsv",
        "_internal/chess_assistant/openings_data/e.tsv",
        "_internal/VoiceModels/en_US-hfc_female-medium.onnx",
        "_internal/VoiceModels/en_US-hfc_female-medium.onnx.json",
        "_internal/VoiceModels/vosk-model-small-en-us-0.15/am/final.mdl",
        "_internal/chess_assistant/assets/sounds/KENNEY_ATTRIBUTION.txt",
        "_internal/chess_assistant/assets/sounds/soft_wood_Move.wav",
        "_internal/chess_assistant/assets/sounds/bright_clicks_Move.wav",
        "_internal/chess_assistant/assets/sounds/retro_arcade_Move.wav",
        "_internal/pydantic_core/_pydantic_core.cp311-win_amd64.pyd",
    )
    for relative in files:
        target = app_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"present")


@pytest.mark.parametrize("include_stockfish,include_maia", [(False, False), (True, False), (True, True)])
def test_standalone_verifier_accepts_selected_engine_variants(
    tmp_path, include_stockfish, include_maia,
):
    app_dir = tmp_path / "ChessAssistant"
    _create_shared_package_files(app_dir)
    if include_stockfish:
        engine = app_dir / "_internal/Stockfish/stockfish.exe"
        engine.parent.mkdir(parents=True)
        engine.write_bytes(b"stockfish")
    if include_maia:
        engine = app_dir / "_internal/Maia3/maia3-uci.exe"
        engine.parent.mkdir(parents=True)
        engine.write_bytes(b"maia")

    _verify_standalone_bundle(
        app_dir, include_stockfish=include_stockfish, include_maia=include_maia,
    )


def test_standalone_verifier_rejects_missing_engine_for_selected_variant(tmp_path):
    app_dir = tmp_path / "ChessAssistant"
    _create_shared_package_files(app_dir)
    with pytest.raises(SystemExit, match="Stockfish.*stockfish.exe"):
        _verify_standalone_bundle(app_dir, include_stockfish=True, include_maia=False)

