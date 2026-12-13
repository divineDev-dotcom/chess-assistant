import chess

from chess_assistant.voice_moves import resolve_spoken_move


def test_resolves_spoken_coordinate_and_piece_notation():
    board = chess.Board()
    assert resolve_spoken_move(board, "e two to e four") == chess.Move.from_uci("e2e4")
    assert resolve_spoken_move(board, "knight f three") == chess.Move.from_uci("g1f3")


def test_resolves_capture_and_castling_without_confusing_short_and_long():
    board = chess.Board("r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1")
    assert resolve_spoken_move(board, "short castle") == chess.Move.from_uci("e1g1")
    assert resolve_spoken_move(board, "long castling") == chess.Move.from_uci("e1c1")

    capture_board = chess.Board("4k3/8/8/3p4/4P3/8/8/4K3 w - - 0 1")
    assert resolve_spoken_move(capture_board, "e four takes d five") == chess.Move.from_uci("e4d5")


def test_spoken_promotion_defaults_to_queen_and_invalid_inputs_are_safe():
    board = chess.Board("k7/4P3/8/8/8/8/8/4K3 w - - 0 1")
    assert resolve_spoken_move(board, "e seven to e eight") == chess.Move.from_uci("e7e8q")
    assert resolve_spoken_move(board, "e seven to e eight knight") == chess.Move.from_uci("e7e8n")
    assert resolve_spoken_move(board, None) is None
    assert resolve_spoken_move("not a board", "e two to e four") is None
