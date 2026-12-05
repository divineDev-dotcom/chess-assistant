import pytest

from chess_assistant.chess_data import ChessDataError, parse_pgn
from chess_assistant.variations import read_pgn_variations

PGN_WITH_VARIATIONS = (
    '[Event "Variations"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n'
    '1. e4 (1. d4 d5 2. c4 e6) e5 (1... c5 2. Nf3 d6) 2. Nf3 *'
)


def test_reads_alternate_white_and_black_branches_with_san_continuations():
    saved_pgn = parse_pgn(PGN_WITH_VARIATIONS).pgn
    variations, truncated = read_pgn_variations(saved_pgn)
    assert not truncated
    assert len(variations) == 2
    assert variations[0].label == "Alternative 2 to 1. e4"
    assert variations[0].san_line == "1. d4 d5 2. c4 e6"
    assert variations[1].label == "Alternative 2 to 1... e5"
    assert variations[1].san_line == "1... c5 2. Nf3 d6"


def test_limits_variations_and_validates_pgn():
    saved_pgn = parse_pgn(PGN_WITH_VARIATIONS).pgn
    variations, truncated = read_pgn_variations(saved_pgn, max_variations=1)
    assert len(variations) == 1
    assert truncated
    with pytest.raises(ChessDataError):
        read_pgn_variations('[Event "Broken"]\n\n1. e5 *')
    with pytest.raises(ValueError, match="limits"):
        read_pgn_variations(saved_pgn, max_nodes=0)
