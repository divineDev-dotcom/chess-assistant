"""Evidence summaries for generated game coaching reports."""

from __future__ import annotations

from collections import Counter
import re

import chess


def _score_for_ai(value: str | None) -> str:
    text = str(value or "").strip().casefold()
    mate = re.search(r"(?:mate|mated)(?: in)?\s+(\d+)", text)
    if mate:
        count = int(mate.group(1))
        return f"White is mated in {count} plies" if "mated" in text else f"forced mate in {count} plies for White"
    match = re.search(r"([+-]?)\s*(\d+(?:\.\d+)?)", text)
    if not match:
        return "unavailable"
    sign, amount = match.groups()
    cp = round(float(amount) * 100) * (-1 if sign == "-" else 1)
    if abs(cp) < 5:
        return "approximately equal, within 0.05 pawns"
    return f"{'White' if cp > 0 else 'Black'} is ahead by {abs(cp) / 100:.2f} pawns"


_ORDER = (
    "Blunder threshold", "Mistake threshold", "Inaccuracy threshold",
    "Missed winning opportunity", "Excellent move", "Good move", "Below threshold",
)


def player_color_for_game(game: dict, username: str) -> str | None:
    """Return a color only when the configured name uniquely matches a PGN header."""
    name = (username or "").strip().casefold()
    if not name:
        return None
    white = (game.get("white") or "").strip().casefold()
    black = (game.get("black") or "").strip().casefold()
    if white == name and black != name:
        return "white"
    if black == name and white != name:
        return "black"
    return None


def _phase_at(fen: str, ply: int) -> str:
    board = chess.Board(fen)
    material = sum(
        len(board.pieces(piece_type, color)) * value
        for color in (chess.WHITE, chess.BLACK)
        for piece_type, value in ((chess.QUEEN, 900), (chess.ROOK, 500),
                                  (chess.BISHOP, 330), (chess.KNIGHT, 320))
    )
    queens_left = bool(board.pieces(chess.QUEEN, chess.WHITE) or board.pieces(chess.QUEEN, chess.BLACK))
    if not queens_left and material <= 2800:
        return "Endgame"
    if ply <= 20:
        return "Opening"
    return "Middlegame"


def _phase_breakdown(game: dict, reviews: list[dict], moves: list[dict] | None) -> list[str]:
    results = {phase: [] for phase in ("Opening", "Middlegame", "Endgame")}
    board = chess.Board(game.get("initial_fen") or chess.STARTING_FEN)
    move_records = {int(item.get("ply", 0)): item for item in moves or []}
    for review in sorted(reviews, key=lambda item: int(item.get("ply", 0))):
        ply = int(review.get("ply", 0))
        phase = _phase_at(board.fen(), ply)
        results[phase].append(review)
        record = move_records.get(ply)
        san = (record or {}).get("san") or review.get("san")
        if san:
            try:
                board.push_san(san)
            except ValueError:
                if record and record.get("fen"):
                    board = chess.Board(record["fen"])
    lines = ["Phase breakdown (opening uses the first 20 plies; later phases use position material):"]
    for phase, items in results.items():
        if not items:
            lines.append(f"  {phase}: no reviewed moves.")
            continue
        warnings = Counter(item.get("classification", "Unclassified") for item in items)
        losses = [int(item["loss_cp"]) for item in items if item.get("loss_cp") is not None]
        detail = ", ".join(f"{name}: {warnings[name]}" for name in
                            ("Inaccuracy threshold", "Mistake threshold", "Blunder threshold", "Missed winning opportunity")
                            if warnings[name]) or "no threshold warnings"
        average = f"; average estimated loss {round(sum(losses) / len(losses))} centipawns" if losses else ""
        lines.append(f"  {phase}: {len(items)} moves; {detail}{average}.")
    return lines


def build_engine_evidence(game: dict, reviews: list[dict], username: str, depth: int,
                          moves: list[dict] | None = None) -> str:
    """Format fixed-depth review facts and strongest moments for the AI context."""
    color = player_color_for_game(game, username)
    counts = Counter(item.get("classification", "Unclassified") for item in reviews)
    lines = [
        f"Stockfish reviewed {len(reviews)} moves at depth {depth}.",
        f"Game result: {game.get('result') or '*'}; opening: {game.get('opening') or game.get('eco') or 'not tagged'}. ",
        (f"Configured player {username!r} uniquely matches the {color} PGN header."
         if color else f"Configured player {username!r} has no unique exact PGN-header match; assess both players without assigning a personal side."),
        "Evaluation strings use White's perspective. Threshold labels are fixed-depth estimates, not proof of errors.",
        "Move classifications:",
    ]
    for label in _ORDER:
        if counts[label]:
            lines.append(f"  {label}: {counts[label]}")
    lines.extend(_phase_breakdown(game, reviews, moves))
    candidates = [item for item in reviews if item.get("classification") in {
        "Blunder threshold", "Mistake threshold", "Inaccuracy threshold",
        "Missed winning opportunity", "Mate evaluation worsened",
    }]
    candidates.sort(key=lambda item: (
        item.get("loss_cp") is not None,
        item.get("loss_cp") or -1,
    ), reverse=True)
    if not candidates:
        candidates = [item for item in reviews if item.get("classification") in {"Excellent move", "Good move"}]
        candidates.sort(key=lambda item: (item.get("loss_cp") or 0, -int(item.get("ply", 0))))
    lines.append("Key engine moments (up to 12):")
    if not candidates:
        lines.append("  No standout threshold event was recorded.")
    for item in candidates[:12]:
        loss = f"; estimated loss {item['loss_cp']} centipawns" if item.get("loss_cp") is not None else ""
        pv = item.get("principal_variation") or item.get("best_move") or "not recorded"
        lines.append(
            f"  Ply {item.get('ply')}: {item.get('mover')} played {item.get('san')}; "
            f"{item.get('classification')}{loss}; evaluation changed from "
            f"{_score_for_ai(item.get('score_before'))} to {_score_for_ai(item.get('score_after'))}; "
            f"engine line starts {pv}."
        )
    return "\n".join(lines)


def build_game_report(game: dict, reviews: list[dict], username: str, depth: int,
                      ai_analysis: str | None, ai_error: str | None = None,
                      moves: list[dict] | None = None) -> str:
    """Build a readable report that clearly separates AI from engine evidence."""
    white = game.get("white") or "Unknown"
    black = game.get("black") or "Unknown"
    own_color = player_color_for_game(game, username)
    focus = f"Report focus: {username}, playing {own_color}." if own_color else (
        "Report focus: both players; the configured username did not uniquely match a PGN player."
    )
    result = game.get("result") or "*"
    metadata = [
        f"{white} versus {black}; result {result}; date {game.get('date') or 'unknown'}; "
        f"opening {game.get('opening') or game.get('eco') or 'not tagged'}.",
        f"Player account: {username or 'not configured'}. {focus}",
        f"Stockfish fixed-depth review: depth {depth}, {len(reviews)} moves. "
        "Evaluations use White's perspective. Classifications are estimates and depend on depth and thresholds.",
    ]
    sections = ["GAME REPORT", "=" * 72, *metadata, "", "STOCKFISH EVIDENCE",
                build_engine_evidence(game, reviews, username, depth, moves), "", "AI COACHING ANALYSIS"]
    if ai_analysis:
        sections.append(ai_analysis.strip())
    elif ai_error:
        sections.append(f"AI analysis could not be generated: {ai_error}")
    else:
        sections.append("AI analysis was not requested.")
    sections.extend([
        "",
        "Reading this report: Stockfish lines and scores are engine outputs at the stated depth. "
        "The AI section interprets the game for coaching and may contain judgment; verify critical lines on the board.",
    ])
    return "\n".join(sections)
