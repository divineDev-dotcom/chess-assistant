import chess

from chess_assistant.player_style import (
    FEATURES,
    classify_player_style,
    rank_human_moves,
    train_player_style,
    validate_player_style_model,
)


def valid_model():
    return {"version": 1, "features": list(FEATURES), "weights": [0.0] * len(FEATURES),
            "games": 50, "positions": 100, "comparisons": 800}


def test_model_schema_rejects_bad_dimensions_nonfinite_and_unknown_features():
    model = valid_model()
    assert validate_player_style_model(model)
    for bad in (
        {**model, "weights": [0.0]},
        {**model, "weights": [float("nan")] * len(FEATURES)},
        {**model, "features": ["unexpected"] * len(FEATURES)},
        {**model, "games": -1},
    ):
        assert not validate_player_style_model(bad)
        assert rank_human_moves(bad, chess.STARTING_FEN) == []
        assert classify_player_style(bad)["title"] == "Unclassified"


def test_style_model_training_uses_legal_player_moves():
    games = [(chess.STARTING_FEN, ["e4", "e5"], chess.WHITE) for _ in range(50)]
    model = train_player_style(games)
    assert validate_player_style_model(model)
    assert model["games"] == 50
    assert model["positions"] == 50
    predictions = rank_human_moves(model, chess.STARTING_FEN)
    assert predictions and all(chess.Board().parse_san(row["san"]) for row in predictions)
