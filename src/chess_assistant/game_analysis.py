"""Whole-game engine review with explicitly thresholded evaluation swings."""

from __future__ import annotations

import re
import math
from collections.abc import Callable
from dataclasses import dataclass
from threading import Event
from typing import Protocol

import chess

from .engine import Candidate


class Analyzer(Protocol):
    def analyse(self, fen: str, depth: int = 16, multipv: int = 3,
                perspective: chess.Color = chess.WHITE) -> list[Candidate]: ...


class AnalysisCancelled(RuntimeError):
    """Raised when cancellation is requested between position evaluations."""


@dataclass(frozen=True)
class MoveReview:
    ply: int
    san: str
    mover: str
    best_move: str
    score_before: str
    score_after: str
    loss_cp: int | None
    classification: str
    principal_variation: str


def analyze_game(
    engine: Analyzer,
    initial_fen: str,
    moves: list[dict],
    *,
    depth: int = 14,
    inaccuracy_cp: int = 50,
    mistake_cp: int = 100,
    blunder_cp: int = 300,
    progress: Callable[[int, int], None] | None = None,
    cancel: Event | None = None,
) -> list[MoveReview]:
    """Analyze every ply; loss compares the same player's best and played positions.

    One fixed White-perspective evaluation is used for each position. For a White
    move, a drop is before minus after; for Black it is after minus before. This
    is a practical fixed-depth centipawn-loss estimate, not a proof of a mistake.
    """
    if not 1 <= depth <= 99:
        raise ValueError("Analysis depth must be between 1 and 99.")
    if not 0 <= inaccuracy_cp < mistake_cp < blunder_cp:
        raise ValueError("Thresholds must satisfy 0 <= inaccuracy < mistake < blunder.")
    board = chess.Board(initial_fen)
    if not board.is_valid():
        raise ValueError("The game's initial position is invalid.")
    initial_turn = board.turn
    sans: list[str] = []
    positions = [board.fen()]
    position_boards = [board.copy(stack=True)]
    for expected_ply, item in enumerate(moves, 1):
        stored_ply = item.get("ply")
        if stored_ply is not None and int(stored_ply) != expected_ply:
            raise ValueError("The stored move list has a missing or out-of-order ply.")
        san = str(item["san"])
        try:
            move = board.parse_san(san)
        except ValueError as exc:
            raise ValueError(f"Stored move {expected_ply} ({san}) is not legal in the reconstructed game.") from exc
        board.push(move)
        stored_fen = item.get("fen")
        if stored_fen and chess.Board(stored_fen).fen() != board.fen():
            raise ValueError(f"Stored position after ply {expected_ply} does not match the PGN move list.")
        sans.append(san)
        positions.append(board.fen())
        position_boards.append(board.copy(stack=True))

    evaluations: list[Candidate] = []
    total = len(positions)
    for index, fen in enumerate(positions):
        if cancel is not None and cancel.is_set():
            raise AnalysisCancelled("Whole-game analysis was cancelled.")
        position = position_boards[index]
        if position.is_checkmate():
            side_mated = "White" if position.turn == chess.WHITE else "Black"
            terminal = Candidate("", f"{side_mated} is checkmated", None,
                                 -1 if position.turn == chess.WHITE else 1, "")
        elif position.is_game_over(claim_draw=False):
            terminal = Candidate("", "Terminal draw", 0, None, "")
        else:
            candidates = engine.analyse(fen, depth=depth, multipv=1, perspective=chess.WHITE)
            if not candidates:
                raise RuntimeError(f"Stockfish returned no evaluation for position {index + 1} of {total}.")
            terminal = candidates[0]
        evaluations.append(terminal)
        if progress:
            progress(index + 1, total)

    reviews = []
    for index, san in enumerate(sans):
        before, after = evaluations[index], evaluations[index + 1]
        mover_white = (index % 2 == 0) == (initial_turn == chess.WHITE)
        before_value = _score_value(before)
        after_value = _score_value(after)
        loss = max(0, before_value - after_value) if mover_white else max(0, after_value - before_value)
        mate_changed = before.mate is not None or after.mate is not None
        loss_cp = None if mate_changed else loss
        mover_has_forced_mate = before.mate is not None and (
            before.mate > 0 if mover_white else before.mate < 0
        )
        mover_keeps_forced_mate = after.mate is not None and (
            after.mate > 0 if mover_white else after.mate < 0
        )
        if mover_has_forced_mate and not mover_keeps_forced_mate:
            classification = "Missed winning opportunity"
        elif mate_changed:
            classification = "Mate evaluation worsened" if loss > 0 else "Mate evaluation held or improved"
        else:
            classification = _classify(loss, inaccuracy_cp, mistake_cp, blunder_cp)
        reviews.append(MoveReview(
            ply=index + 1,
            san=san,
            mover="White" if mover_white else "Black",
            best_move=before.san,
            score_before=before.score,
            score_after=after.score,
            loss_cp=loss_cp,
            classification=classification,
            principal_variation=before.pv,
        ))
    return reviews


def _score_value(candidate: Candidate) -> int:
    if candidate.score_cp is not None:
        return candidate.score_cp
    if candidate.mate is None:
        raise ValueError("Stockfish returned an evaluation without a centipawn or mate score.")
    sign = 1 if candidate.mate >= 0 else -1
    return sign * (100_000 - min(abs(candidate.mate), 99_999))


def _classify(loss_cp: int, inaccuracy_cp: int, mistake_cp: int, blunder_cp: int) -> str:
    if loss_cp >= blunder_cp:
        return "Blunder threshold"
    if loss_cp >= mistake_cp:
        return "Mistake threshold"
    if loss_cp >= inaccuracy_cp:
        return "Inaccuracy threshold"
    if loss_cp <= 10:
        return "Excellent move"
    return "Good move"


def phase_accuracy_summary(initial_fen: str, reviews: list[dict | MoveReview]) -> dict[str, dict[str, float | int]]:
    """Summarize opening/middlegame/endgame review quality by played position.

    Phase estimates use remaining non-pawn material: 15 points or fewer is
    endgame; otherwise moves through fullmove 12 are opening and later moves
    are middlegame. Accuracy is an explicitly local loss-based index
    (100*exp(-centipawn_loss/300)), not an official rating or win probability.
    Mate-score changes are excluded from the numeric average.
    """
    board = chess.Board(initial_fen)
    if not board.is_valid():
        raise ValueError("The game's initial position is invalid.")
    values: dict[str, list[int]] = {phase: [] for phase in ("Opening", "Middlegame", "Endgame")}
    for item in reviews:
        is_review = isinstance(item, MoveReview)
        phase_material = sum(
            len(board.pieces(piece_type, color)) * value
            for piece_type, value in ((chess.QUEEN, 9), (chess.ROOK, 5),
                                      (chess.BISHOP, 3), (chess.KNIGHT, 3))
            for color in (chess.WHITE, chess.BLACK)
        )
        phase = "Endgame" if phase_material <= 15 else "Opening" if board.fullmove_number <= 12 else "Middlegame"
        loss = item.loss_cp if is_review else item.get("loss_cp")
        if loss is not None:
            values[phase].append(max(0, int(loss)))
        san = str(item.san if is_review else item.get("san"))
        try:
            board.push_san(san)
        except ValueError as exc:
            raise ValueError(f"Review contains an illegal move {san!r}.") from exc
    return {
        phase: {
            "moves": len(losses),
            "mean_loss_cp": round(sum(losses) / len(losses), 1) if losses else 0,
            "accuracy": round(sum(100 * math.exp(-loss / 300) for loss in losses) / len(losses), 1)
            if losses else 0,
        }
        for phase, losses in values.items()
    }


def format_evaluation_timeline(reviews: list[dict]) -> str:
    """Render saved White-perspective evaluations as a screen-reader-readable text chart."""
    if not reviews:
        return "No saved evaluation timeline."

    points = [("Start position", reviews[0]["score_before"])]
    points.extend((f"Ply {item['ply']}: {item['mover']} played {item['san']}", item["score_after"])
                  for item in reviews)
    lines = [
        "Evaluation timeline from the fixed-depth Stockfish review (White's perspective).",
        "Each dash is 0.5 pawns; the center bar is equal. Values beyond plus or minus 5 pawns are clipped.",
        "Mate and terminal evaluations are listed as text and are not plotted on this centipawn scale.",
        "                 -5 pawns          0          +5 pawns",
        "                 |---------|---------|",
    ]
    for label, score in points:
        match = re.fullmatch(r"([+-]?\d+\.\d+) pawns", str(score).strip())
        if match:
            pawns = float(match.group(1))
            slot = max(0, min(20, round(pawns * 2) + 10))
            chart_cells = [" "] * 21
            chart_cells[10] = "|"
            chart_cells[slot] = "0" if slot == 10 else "*"
            chart = "".join(chart_cells)
            lines.append(f"{label}: {chart} {score}")
        else:
            lines.append(f"{label}: not plotted ({score})")
    return "\n".join(lines)


