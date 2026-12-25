"""Helpers for accessible, game-derived proof-game exercises."""

from __future__ import annotations

import chess


def proof_position_key(board: chess.Board) -> tuple[str, ...]:
    """Return position state relevant to reaching a proof-game target."""
    return tuple(board.fen(en_passant="fen").split()[:4])


def replay_proof_line(san_line: list[str] | tuple[str, ...], *,
                      initial_fen: str = chess.STARTING_FEN) -> chess.Board:
    """Replay a bounded, legal standard-chess line and return its final board."""
    if initial_fen != chess.STARTING_FEN:
        raise ValueError("Proof-game exercises must begin from the standard position.")
    if not 1 <= len(san_line) <= 40:
        raise ValueError("A proof-game exercise must contain between 1 and 40 individual moves.")
    board = chess.Board()
    for san in san_line:
        try:
            board.push_san(san)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"The proof-game line contains an illegal move: {san}") from exc
    return board


def same_proof_position(board: chess.Board, target: chess.Board) -> bool:
    """Compare pieces, turn, castling and en-passant rights, ignoring move clocks."""
    return proof_position_key(board) == proof_position_key(target)


def moves_remaining_text(remaining: int, side_to_move: chess.Color) -> str:
    """Describe remaining half-moves without requiring chess notation knowledge."""
    remaining = max(0, int(remaining))
    side = "White" if side_to_move == chess.WHITE else "Black"
    if remaining == 0:
        return "No individual moves remain."
    if remaining == 1:
        return f"1 individual move remains. {side} moves next."
    complete, extra = divmod(remaining, 2)
    if extra:
        return (f"{remaining} individual moves remain: {complete} moves for each side, "
                f"then {side} moves.")
    return f"{remaining} individual moves remain: {complete} moves for each side."
