import chess

from chess_assistant.voice_moves import _spoken_phrases, resolve_spoken_move


def test_resolves_spoken_coordinate_and_piece_notation():
    board = chess.Board()
    assert resolve_spoken_move(board, "e two to e four") == chess.Move.from_uci("e2e4")
    assert resolve_spoken_move(board, "knight f three") == chess.Move.from_uci("g1f3")


def test_resolves_capture_and_castling_without_confusing_short_and_long():
    board = chess.Board("r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1")
    assert resolve_spoken_move(board, "short castle") == chess.Move.from_uci("e1g1")
    assert resolve_spoken_move(board, "long castling") == chess.Move.from_uci("e1c1")
    assert resolve_spoken_move(board, "castle kingside") == chess.Move.from_uci("e1g1")
    assert resolve_spoken_move(board, "castle queenside") == chess.Move.from_uci("e1c1")

    capture_board = chess.Board("4k3/8/8/3p4/4P3/8/8/4K3 w - - 0 1")
    assert resolve_spoken_move(capture_board, "e four takes d five") == chess.Move.from_uci("e4d5")


def test_spoken_promotion_defaults_to_queen_and_invalid_inputs_are_safe():
    board = chess.Board("k7/4P3/8/8/8/8/8/4K3 w - - 0 1")
    assert resolve_spoken_move(board, "e seven to e eight") == chess.Move.from_uci("e7e8q")
    assert resolve_spoken_move(board, "e seven to e eight knight") == chess.Move.from_uci("e7e8n")
    assert resolve_spoken_move(board, None) is None
    assert resolve_spoken_move("not a board", "e two to e four") is None


def test_resolves_piece_and_coordinate_phrases_for_knight_moves():
    board = chess.Board()
    assert resolve_spoken_move(board, "knight to f three") == chess.Move.from_uci("g1f3")
    assert resolve_spoken_move(board, "knight from g one to f three") == chess.Move.from_uci("g1f3")
    assert resolve_spoken_move(board, "knight b one to c three") == chess.Move.from_uci("b1c3")

    move = chess.Move.from_uci("g1f3")
    phrases = _spoken_phrases(board, move, list(board.legal_moves))
    assert "knight to f three" in phrases
    assert "knight from g one to f three" in phrases


def test_ambiguous_piece_destination_requires_source_square():
    board = chess.Board("4k3/8/8/8/8/2N1N3/8/4K3 w - - 0 1")
    assert resolve_spoken_move(board, "knight to d five") is None
    assert resolve_spoken_move(board, "knight from c three to d five") == chess.Move.from_uci("c3d5")


def test_resolves_pawn_and_king_piece_phrases():
    board = chess.Board()
    assert resolve_spoken_move(board, "pawn to e four") == chess.Move.from_uci("e2e4")
    king_board = chess.Board("4k3/8/8/8/8/8/5K2/8 w - - 0 1")
    assert resolve_spoken_move(king_board, "king to f three") == chess.Move.from_uci("f2f3")
