import pytest

from chess_assistant.chess_data import (
    ChessDataError,
    describe_position,
    parse_pgn,
    parse_pgns,
    validate_fen,
)


def test_parse_pgn_builds_positions_and_san():
    game = parse_pgn('[Event "Test"]\n[White "Alice"]\n[Black "Bob"]\n[Result "1-0"]\n\n1. e4 e5 2. Nf3 Nc6 1-0')
    assert game.headers["White"] == "Alice"
    assert game.move_count == 4
    assert game.sans == ("e4", "e5", "Nf3", "Nc6")
    assert len(game.positions) == 5
    assert game.final_fen == game.positions[-1]


@pytest.mark.parametrize("fen", ["not a fen", "8/8/8/8/8/8/8/8 w - - 0 1"])
def test_rejects_invalid_fen(fen):
    with pytest.raises(ChessDataError):
        validate_fen(fen)


def test_describes_position_without_board_rendering():
    description = describe_position("rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1")
    assert "White king on e1" in description
    assert "Black queen on d8" in description
    assert "White to move" in description
    assert "Material points:" in description
    assert "Castling rights: White kingside, White queenside, Black kingside, Black queenside" in description


def test_describes_position_in_compact_mode():
    description = describe_position("rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1", style="summary")
    assert description == "White to move. White has 16 pieces. Black has 16 pieces."
    with pytest.raises(ChessDataError, match="style"):
        describe_position("rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1", style="brief")


def test_describes_positions_by_rank_and_file():
    fen = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
    ranks = describe_position(fen, style="ranks")
    files = describe_position(fen, style="files")
    assert ranks.startswith("Rank 8: Black rook, Black knight")
    assert "Rank 4: empty" in ranks
    assert ranks.endswith("White to move.")
    assert files.startswith("File a: White rook, White pawn")
    assert "File e: White king, White pawn, Black pawn, Black king" in files


def test_describes_attacked_pieces_and_king_safety():
    description = describe_position("4k3/4q3/8/8/8/8/4R3/4K3 w - - 0 1", style="threats")
    assert "White attacks Black queen on e7" in description
    assert "Black attacks White rook on e2" in description
    assert ", e3, e4, e5, e6." in description
    assert "White king on e1 is not in check" in description
    assert "Black king on e8 is not in check" in description


def test_rejects_invalid_pgn():
    with pytest.raises(ChessDataError):
        parse_pgn("")
    with pytest.raises(ChessDataError):
        parse_pgn('[Event "Broken"]\n\n1. e5 *')


def test_parses_multiple_games():
    games = parse_pgns('[Event "One"]\n\n1. e4 *\n\n[Event "Two"]\n\n1. d4 d5 *')
    assert len(games) == 2
    assert games[0].headers["Event"] == "One"
    assert games[1].move_count == 2
    with pytest.raises(ChessDataError, match="found 2"):
        parse_pgn('[Event "One"]\n\n1. e4 *\n\n[Event "Two"]\n\n1. d4 d5 *')
