"""Read-only extraction of alternate move lines preserved in saved PGNs."""

from __future__ import annotations

from dataclasses import dataclass
from io import StringIO

import chess
import chess.pgn

from .chess_data import ChessDataError


@dataclass(frozen=True)
class PGNVariation:
    label: str
    san_line: str


def read_pgn_variations(pgn: str, *, max_variations: int = 200, max_nodes: int = 20_000,
                        max_line_plies: int = 200) -> tuple[list[PGNVariation], bool]:
    """Return branch labels and SAN continuations without changing the main line.

    The returned boolean indicates that a safety bound truncated variation output.
    Each alternate is followed along that branch's first child (the stored main
    continuation), while nested alternatives are discovered independently.
    """
    if max_variations < 1 or max_nodes < 1 or max_line_plies < 1:
        raise ValueError("Variation browsing limits must be positive.")
    try:
        game = chess.pgn.read_game(StringIO(pgn))
    except (ValueError, UnicodeError) as exc:
        raise ChessDataError(f"Saved PGN could not be read: {exc}") from exc
    if game is None:
        raise ChessDataError("Saved PGN does not contain a game.")
    if game.errors:
        raise ChessDataError("Saved PGN has invalid variation data: " + "; ".join(str(error) for error in game.errors))

    output: list[PGNVariation] = []
    truncated = False
    pending = [(game, game.board())]
    visited = 0
    while pending:
        node, board = pending.pop()
        visited += 1
        if visited > max_nodes:
            truncated = True
            break
        if len(node.variations) > 1:
            main_move = board.san(node.variations[0].move)
            location = f"{board.fullmove_number}{'.' if board.turn else '...'} {main_move}"
            for branch_number, branch in enumerate(node.variations[1:], start=2):
                if len(output) >= max_variations:
                    truncated = True
                    break
                branch_board = board.copy()
                current = branch
                move_tokens: list[str] = []
                previous_color = None
                previous_number = None
                for _ in range(max_line_plies):
                    san = branch_board.san(current.move)
                    move_number = branch_board.fullmove_number
                    color = branch_board.turn
                    if color == chess.WHITE:
                        move_tokens.append(f"{move_number}. {san}")
                    elif previous_color == chess.WHITE and previous_number == move_number:
                        move_tokens[-1] += f" {san}"
                    else:
                        move_tokens.append(f"{move_number}... {san}")
                    branch_board.push(current.move)
                    previous_color, previous_number = color, move_number
                    if not current.variations:
                        break
                    current = current.variations[0]
                else:
                    truncated = True
                output.append(PGNVariation(
                    f"Alternative {branch_number} to {location}", " ".join(move_tokens)
                ))
            if truncated:
                break

        for child in reversed(node.variations):
            child_board = board.copy()
            child_board.push(child.move)
            pending.append((child, child_board))
    return output, truncated
