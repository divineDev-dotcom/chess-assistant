import chess
import pytest

from chess_assistant.chess_data import parse_pgn
from chess_assistant.database import GameDatabase
from chess_assistant.game_analysis import MoveReview
from chess_assistant.proof_games import replay_proof_line, same_proof_position


def _review(ply, san, *, classification="Mistake threshold", loss_cp=250):
    return MoveReview(
        ply=ply,
        san=san,
        mover="White" if ply % 2 else "Black",
        best_move=san,
        score_before="0.00",
        score_after="-2.50",
        loss_cp=loss_cp,
        classification=classification,
        principal_variation=san,
    )


def test_proof_line_requires_standard_start_and_legal_bounded_line():
    target = replay_proof_line(["e4", "e5", "Nf3", "Nc6"])

    assert target.piece_at(chess.F3) == chess.Piece(chess.KNIGHT, chess.WHITE)
    assert same_proof_position(target, chess.Board("r1bqkbnr/pppp1ppp/2n5/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R w KQkq - 2 3"))
    with pytest.raises(ValueError, match="standard position"):
        replay_proof_line(["e4"], initial_fen=chess.Board().fen().replace(" w ", " b "))
    with pytest.raises(ValueError, match="illegal move"):
        replay_proof_line(["e4", "Qh5"])
    with pytest.raises(ValueError, match="between 1 and 40"):
        replay_proof_line([])


def test_review_generation_builds_one_standard_start_proof_and_persists_attempts(tmp_path):
    db = GameDatabase(tmp_path / "proof.sqlite3")
    game = parse_pgn(
        '[Event "Proof source"]\n[White "Alice"]\n[Black "Bob"]\n'
        '[Result "*"]\n\n1. e4 e5 2. Nf3 Nc6 3. Bb5 a6 4. Ba4 Nf6 *'
    )
    game_id = db.import_game(game)
    db.save_game_review(game_id, 16, [
        _review(4, "Nc6", classification="Inaccuracy threshold", loss_cp=90),
        _review(6, "a6", classification="Blunder threshold", loss_cp=450),
    ])

    assert db.generate_proof_game_exercises_from_reviews(game_id=game_id) == 1
    assert db.generate_proof_game_exercises_from_reviews(game_id=game_id) == 0
    item = next(row for row in db.get_training_positions() if row["theme"] == "Proof Game")
    assert item["fen"] == chess.STARTING_FEN
    assert item["source_game_id"] == game_id
    assert item["source_ply"] == 6
    assert item["solution_san"] == ["e4", "e5", "Nf3", "Nc6", "Bb5", "a6"]

    db.record_proof_game_attempt(item["id"], item["solution_san"], True, 12000)
    assert db.get_training_attempt_history(item["id"])[0]["solved"] == 1
    with pytest.raises(ValueError, match="exact number"):
        db.record_proof_game_attempt(item["id"], ["e4", "e5"], False, 1000)
    with pytest.raises(ValueError, match="does not match"):
        db.record_proof_game_attempt(item["id"], ["d4", "d5", "c4", "e6", "Nc3", "Nf6"], True, 5000)
    db.close()


def test_proof_generation_ignores_nonstandard_games_and_can_filter_player(tmp_path):
    db = GameDatabase(tmp_path / "proof-filters.sqlite3")
    standard_id = db.import_game(parse_pgn(
        '[Event "Standard"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n'
        '\n1. e4 e5 2. Nf3 Nc6 3. Bb5 a6 *'
    ))
    custom_id = db.import_game(parse_pgn(
        '[Event "Custom"]\n[White "Alice"]\n[Black "Carol"]\n'
        '[SetUp "1"]\n[FEN "4k3/8/8/8/8/8/8/4K3 w - - 0 1"]\n[Result "*"]\n\n1. Kf2 *'
    ))
    db.save_game_review(standard_id, 12, [_review(6, "a6")])
    db.save_game_review(custom_id, 12, [_review(1, "Kf2")])

    assert db.generate_proof_game_exercises_from_reviews(player="Bob") == 1
    items = [row for row in db.get_training_positions() if row["theme"] == "Proof Game"]
    assert len(items) == 1
    assert items[0]["source_game_id"] == standard_id
    db.close()
