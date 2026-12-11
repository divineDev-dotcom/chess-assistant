from threading import Event

import chess
import pytest

from chess_assistant.engine import Candidate
from chess_assistant.game_analysis import (
    AnalysisCancelled,
    analyze_game,
    format_evaluation_timeline,
)


class SequenceAnalyzer:
    def __init__(self, evaluations):
        self.evaluations = iter(evaluations)
        self.calls = []

    def analyse(self, fen, depth=16, multipv=3, perspective=chess.WHITE):
        self.calls.append((fen, depth, multipv, perspective))
        return [next(self.evaluations)]


def candidate(cp, san="Nf3", pv="Nf3 Nc6"):
    return Candidate(san, f"{cp / 100:+.2f} pawns", cp, None, pv)


def positions_from_san(initial_fen, sans):
    board = chess.Board(initial_fen)
    result = []
    for ply, san in enumerate(sans, 1):
        board.push_san(san)
        result.append({"ply": ply, "san": san, "fen": board.fen()})
    return result


def test_analyzes_every_position_and_classifies_loss_for_both_colors():
    moves = positions_from_san(chess.STARTING_FEN, ["e4", "e5"])
    engine = SequenceAnalyzer([candidate(100), candidate(20), candidate(120)])
    progress = []
    review = analyze_game(engine, chess.STARTING_FEN, moves, depth=10, progress=lambda done, total: progress.append((done, total)))
    assert len(engine.calls) == 3
    assert all(call[1:] == (10, 1, chess.WHITE) for call in engine.calls)
    assert [(item.mover, item.loss_cp, item.classification) for item in review] == [
        ("White", 80, "Inaccuracy threshold"),
        ("Black", 100, "Mistake threshold"),
    ]
    assert review[0].best_move == "Nf3"
    assert review[1].san == "e5"
    assert progress[-1] == (3, 3)


def test_black_to_move_initial_position_uses_black_loss_orientation():
    black_to_move = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR b KQkq - 0 1"
    moves = positions_from_san(black_to_move, ["e5"])
    engine = SequenceAnalyzer([candidate(10), candidate(200)])
    review = analyze_game(engine, black_to_move, moves)
    assert review[0].mover == "Black"
    assert review[0].loss_cp == 190


def test_rejects_stale_positions_and_invalid_thresholds():
    moves = positions_from_san(chess.STARTING_FEN, ["e4"])
    engine = SequenceAnalyzer([candidate(0), candidate(0)])
    moves[0]["fen"] = chess.STARTING_FEN
    with pytest.raises(ValueError, match="does not match"):
        analyze_game(engine, chess.STARTING_FEN, moves)
    with pytest.raises(ValueError, match="Thresholds"):
        analyze_game(engine, chess.STARTING_FEN, [], inaccuracy_cp=100, mistake_cp=50)


def test_detects_blunder_threshold_and_cancellation():
    moves = positions_from_san(chess.STARTING_FEN, ["e4"])
    review = analyze_game(SequenceAnalyzer([candidate(500), candidate(100)]), chess.STARTING_FEN, moves)
    assert review[0].classification == "Blunder threshold"
    cancel = Event()
    cancel.set()
    with pytest.raises(AnalysisCancelled):
        analyze_game(SequenceAnalyzer([]), chess.STARTING_FEN, moves, cancel=cancel)


@pytest.mark.parametrize(("after_cp", "classification"), [
    (95, "Excellent move"),
    (80, "Good move"),
])
def test_classifies_low_loss_moves_as_excellent_or_good(after_cp, classification):
    moves = positions_from_san(chess.STARTING_FEN, ["e4"])
    review = analyze_game(SequenceAnalyzer([candidate(100), candidate(after_cp)]), chess.STARTING_FEN, moves)
    assert review[0].classification == classification


def test_labels_lost_forced_mate_as_missed_winning_opportunity():
    moves = positions_from_san(chess.STARTING_FEN, ["e4"])
    before = Candidate("Qh5", "Mate in 3", None, 3, "Qh5 Qxf7#")
    after = candidate(0)
    review = analyze_game(SequenceAnalyzer([before, after]), chess.STARTING_FEN, moves)
    assert review[0].classification == "Missed winning opportunity"
    assert review[0].loss_cp is None


def test_analyzes_checkmate_terminal_position_without_asking_engine_for_a_move():
    moves = positions_from_san(chess.STARTING_FEN, ["f3", "e5", "g4", "Qh4#"])
    engine = SequenceAnalyzer([candidate(0) for _ in range(4)])
    review = analyze_game(engine, chess.STARTING_FEN, moves)
    assert len(engine.calls) == 4
    assert review[-1].san == "Qh4#"
    assert review[-1].score_after == "White is checkmated"
    assert review[-1].classification == "Mate evaluation held or improved"


def test_automatically_drawn_fivefold_repetition_position_skips_engine_search():
    cycle = ["Nf3", "Nf6", "Ng1", "Ng8"]
    moves = positions_from_san(chess.STARTING_FEN, cycle * 4)
    engine = SequenceAnalyzer([candidate(0) for _ in moves])

    review = analyze_game(engine, chess.STARTING_FEN, moves)

    assert len(review) == len(moves)
    assert len(engine.calls) == len(moves)
    assert review[-1].score_after == "Terminal draw"


def test_evaluation_timeline_formats_white_perspective_text_plot_and_mate_labels():
    report = format_evaluation_timeline([
        {"ply": 1, "mover": "White", "san": "e4", "score_before": "+0.00 pawns",
         "score_after": "+1.00 pawns"},
        {"ply": 2, "mover": "Black", "san": "e5", "score_before": "+1.00 pawns",
         "score_after": "Mate in 3"},
    ])
    assert "White's perspective" in report
    assert "Start position" in report and "Ply 1: White played e4" in report
    assert "Ply 2: Black played e5: not plotted (Mate in 3)" in report
    assert "+1.00 pawns" in report
    assert "No saved evaluation timeline." == format_evaluation_timeline([])
