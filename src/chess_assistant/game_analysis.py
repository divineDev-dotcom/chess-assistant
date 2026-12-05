"""Whole-game engine review with explicitly thresholded evaluation swings."""

from __future__ import annotations

import re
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

    evaluations: list[Candidate] = []
    total = len(positions)
    for index, fen in enumerate(positions, 1):
        if cancel is not None and cancel.is_set():
            raise AnalysisCancelled("Whole-game analysis was cancelled.")
        position = chess.Board(fen)
        if position.is_checkmate():
            side_mated = "White" if position.turn == chess.WHITE else "Black"
            terminal = Candidate("", f"{side_mated} is checkmated", None,
                                 -1 if position.turn == chess.WHITE else 1, "")
        elif position.is_stalemate() or position.is_insufficient_material() or position.is_seventyfive_moves():
            terminal = Candidate("", "Terminal draw", 0, None, "")
        else:
            candidates = engine.analyse(fen, depth=depth, multipv=1, perspective=chess.WHITE)
            if not candidates:
                raise RuntimeError(f"Stockfish returned no evaluation for position {index} of {total}.")
            terminal = candidates[0]
        evaluations.append(terminal)
        if progress:
            progress(index, total)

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


