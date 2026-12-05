import chess
import pytest

from chess_assistant.openings import (
    recognize_pgn_positions,
    recognize_position,
    search_openings,
)


def test_known_position_matches_reference_opening():
    board = chess.Board()
    for san in ("e4", "c6", "d4", "d5"):
        board.push_san(san)
    match = recognize_position(board.fen())
    assert match is not None
    assert match.eco == "B12"
    assert "Caro-Kann" in match.name
    assert match.matched_ply >= 4


def test_unknown_position_does_not_claim_database_theory():
    board = chess.Board()
    for san in ("a3", "h6", "a4", "h5", "Ra3"):
        board.push_san(san)
    assert recognize_position(board.fen()) is None


def test_position_sequence_supports_transpositions():
    board = chess.Board()
    positions = [board.fen()]
    for san in ("e4", "c6", "d4", "d5"):
        board.push_san(san)
        positions.append(board.fen())
    matches = recognize_pgn_positions(positions)
    assert matches[-1] is not None
    assert matches[-1].eco == "B12"


def test_theory_browser_searches_name_and_eco_with_legal_san_lines():
    by_name = search_openings("Caro-Kann")
    assert by_name
    assert any(line.moves_san[:2] == ("e4", "c6") for line in by_name)
    by_eco = search_openings("B12")
    assert by_eco
    assert all("B12" in line.eco for line in by_eco)
    assert search_openings("no matching opening") == []
    with pytest.raises(ValueError, match="limit"):
        search_openings("", limit=501)
