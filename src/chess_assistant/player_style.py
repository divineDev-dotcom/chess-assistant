"""Small, deterministic per-player move-preference models.

Training uses only the player's imported games and this module's pure-Python
pairwise logistic learner. It does not call a hosted service or require an ML
framework. Stockfish remains responsible for legal candidate generation and
the caller can keep candidates within a centipawn safety window.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from threading import Event
from typing import Any

import chess

FEATURES = (
    "capture", "capture_value", "check", "promotion", "castling", "pawn_move",
    "knight_move", "bishop_move", "rook_move", "queen_move", "king_move",
    "center_gain", "forward_progress", "destination_attacked", "king_approach",
)
MODEL_VERSION = 1
MIN_GAMES_FOR_STYLE_MODEL = 50


def validate_player_style_model(model: Any) -> bool:
    """Return whether persisted/trained data matches this model's exact schema."""
    if not isinstance(model, dict) or model.get("version") != MODEL_VERSION:
        return False
    if model.get("features") != list(FEATURES):
        return False
    weights = model.get("weights")
    if not isinstance(weights, list) or len(weights) != len(FEATURES):
        return False
    try:
        if any(isinstance(value, bool) or not math.isfinite(float(value)) or abs(float(value)) > 100
               for value in weights):
            return False
        for key in ("games", "positions", "comparisons"):
            value = model.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return False
        last_game_id = model.get("last_game_id", 0)
        if isinstance(last_game_id, bool) or not isinstance(last_game_id, int) or last_game_id < 0:
            return False
    except (TypeError, ValueError, OverflowError):
        return False
    return True


class StyleTrainingCancelled(RuntimeError):
    """Raised when the user cancels local model fitting."""


def move_features(board: chess.Board, move: chess.Move) -> list[float]:
    """Return a compact position-independent style vector for a legal move."""
    if move not in board.legal_moves:
        raise ValueError("Player style features require a legal move.")
    piece = board.piece_at(move.from_square)
    if piece is None:
        raise ValueError("The move's origin square is empty.")
    captured = board.piece_at(move.to_square)
    if board.is_en_passant(move):
        captured = chess.Piece(chess.PAWN, not piece.color)
    value = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3,
             chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}
    capture_value = value[captured.piece_type] / 9 if captured else 0.0
    file_delta = abs(chess.square_file(move.to_square) - 3.5) - abs(chess.square_file(move.from_square) - 3.5)
    rank_delta = abs(chess.square_rank(move.to_square) - 3.5) - abs(chess.square_rank(move.from_square) - 3.5)
    center_gain = max(-1.0, min(1.0, -(file_delta + rank_delta) / 7))
    direction = 1 if piece.color == chess.WHITE else -1
    forward = direction * (chess.square_rank(move.to_square) - chess.square_rank(move.from_square)) / 7
    king = board.king(not piece.color)
    if king is None:
        king_approach = 0.0
    else:
        before_distance = chess.square_distance(move.from_square, king)
        after_distance = chess.square_distance(move.to_square, king)
        king_approach = max(-1.0, min(1.0, (before_distance - after_distance) / 7))
    return [
        float(captured is not None), capture_value, float(board.gives_check(move)),
        float(move.promotion is not None), float(board.is_castling(move)),
        float(piece.piece_type == chess.PAWN), float(piece.piece_type == chess.KNIGHT),
        float(piece.piece_type == chess.BISHOP), float(piece.piece_type == chess.ROOK),
        float(piece.piece_type == chess.QUEEN), float(piece.piece_type == chess.KING),
        center_gain, max(-1.0, min(1.0, forward)),
        float(board.is_attacked_by(not piece.color, move.to_square)), king_approach,
    ]


def train_player_style(
    games: Iterable[tuple[str, list[str], chess.Color]],
    *, progress: Callable[[int, int], None] | None = None,
    max_alternatives: int = 8,
    cancel: Event | None = None,
    initial_model: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Learn move preferences by ranking each played move above legal alternatives.

    The training loop is a streamed pairwise logistic ranker. It stores only 15
    weights and keeps at most *max_alternatives* comparisons per position.
    Input records are (initial FEN, SAN list, player's color in that game).
    """
    if not 1 <= max_alternatives <= 32:
        raise ValueError("Alternative sample size must be from 1 through 32.")
    if initial_model is not None and not validate_player_style_model(initial_model):
        raise ValueError("The existing player model cannot be used as a learning starting point.")
    weights = ([float(value) for value in initial_model["weights"]]
               if initial_model is not None else [0.0] * len(FEATURES))
    prior_games = int(initial_model.get("games", 0)) if initial_model else 0
    prior_positions = int(initial_model.get("positions", 0)) if initial_model else 0
    prior_comparisons = int(initial_model.get("comparisons", 0)) if initial_model else 0
    games_seen = positions_seen = comparisons = 0
    learning_rate, regularization = 0.035, 0.0008
    for initial_fen, sans, player_color in games:
        if cancel is not None and cancel.is_set():
            raise StyleTrainingCancelled("Local opponent model training was cancelled.")
        board = chess.Board(initial_fen)
        if not board.is_valid():
            continue
        game_had_moves = False
        for san in sans:
            if cancel is not None and cancel.is_set():
                raise StyleTrainingCancelled("Local opponent model training was cancelled.")
            try:
                played = board.parse_san(san)
            except ValueError:
                break
            if board.turn == player_color:
                legal = list(board.legal_moves)
                if len(legal) > 1:
                    played_features = move_features(board, played)
                    alternatives = [candidate for candidate in legal if candidate != played]
                    stride = max(1, math.ceil(len(alternatives) / max_alternatives))
                    for alternative in alternatives[::stride][:max_alternatives]:
                        other = move_features(board, alternative)
                        difference = [a - b for a, b in zip(played_features, other)]
                        margin = sum(weight * value for weight, value in zip(weights, difference))
                        probability = (1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, margin)))))
                        gradient = (1.0 - probability)
                        for index, value in enumerate(difference):
                            weights[index] += learning_rate * (gradient * value - regularization * weights[index])
                        comparisons += 1
                    positions_seen += 1
                    game_had_moves = True
            board.push(played)
        if game_had_moves:
            games_seen += 1
            if progress and games_seen % 25 == 0:
                progress(games_seen, positions_seen)
    if progress:
        progress(games_seen, positions_seen)
    if prior_games + games_seen < MIN_GAMES_FOR_STYLE_MODEL:
        raise ValueError(
            f"A player-style model needs at least {MIN_GAMES_FOR_STYLE_MODEL} usable imported games; "
            f"only {prior_games + games_seen} contained legal moves for that player."
        )
    return {
        "version": MODEL_VERSION, "features": list(FEATURES), "weights": weights,
        "games": prior_games + games_seen,
        "positions": prior_positions + positions_seen,
        "comparisons": prior_comparisons + comparisons,
        "last_game_id": int(initial_model.get("last_game_id", 0)) if initial_model else 0,
    }


def classify_player_style(model: dict[str, Any]) -> dict[str, Any]:
    """Summarize learned feature preferences as readable, data-grounded tendencies."""
    weights = model.get("weights", ())
    if not validate_player_style_model(model):
        return {"title": "Unclassified", "summary": "Train or update this player's model.", "tendencies": []}
    values = {name: float(value) for name, value in zip(FEATURES, weights)}
    groups = {
        "Tactical and forcing": ("capture", "capture_value", "check", "promotion"),
        "Checks and king hunting": ("check", "king_approach", "queen_move"),
        "Positional and central play": ("center_gain", "castling", "pawn_move", "forward_progress"),
        "Piece activity": ("knight_move", "bishop_move", "rook_move", "queen_move"),
    }
    strengths = [(sum(values[key] for key in keys) / len(keys), label) for label, keys in groups.items()]
    strengths.sort(reverse=True)
    tendencies = []
    for score, label in strengths:
        if score >= 0.035:
            tendencies.append(f"more {label.lower()}")
        elif score <= -0.035:
            tendencies.append(f"less {label.lower()}")
    liked = sorted(((value, name) for name, value in values.items()), reverse=True)
    avoided = sorted((value, name) for name, value in values.items())
    feature_names = {
        "capture": "captures", "capture_value": "valuable captures", "check": "checks",
        "promotion": "promotions", "castling": "castling", "pawn_move": "pawn moves",
        "knight_move": "knight moves", "bishop_move": "bishop moves", "rook_move": "rook moves",
        "queen_move": "queen moves", "king_move": "king moves", "center_gain": "centralizing moves",
        "forward_progress": "forward pawn progress", "destination_attacked": "attacked destinations",
        "king_approach": "king approaches",
    }
    if liked[0][0] >= 0.035:
        tendencies.append(f"often favors {feature_names[liked[0][1]]}")
    if avoided[0][0] <= -0.035:
        tendencies.append(f"tends to avoid {feature_names[avoided[0][1]]}")
    if tendencies:
        title = strengths[0][1] if strengths[0][0] >= 0.035 else "Distinctive move preferences"
        summary = "; ".join(tendencies[:4]).capitalize() + "."
    else:
        title = "Balanced, flexible style"
        summary = "No single move preference stands out strongly in the imported sample."
    return {"title": title, "summary": summary, "tendencies": tendencies}


def choose_style_candidate(
    model: dict[str, Any], fen: str, candidate_sans: list[str], *,
    mover_color: chess.Color, engine_scores: dict[str, int], safety_cp: int = 200,
) -> str | None:
    """Rank Stockfish candidates by learned style inside an engine safety window."""
    if (not validate_player_style_model(model)
            or not candidate_sans):
        return None
    if not 0 <= safety_cp <= 2000:
        raise ValueError("Style bot safety window must be between 0 and 2,000 centipawns.")
    board = chess.Board(fen)
    weights = [float(value) for value in model["weights"]]
    candidates = []
    for san in candidate_sans:
        try:
            move = board.parse_san(san)
        except ValueError:
            continue
        score = int(engine_scores.get(san, -100_000))
        candidates.append((san, move, score))
    if not candidates:
        return None
    best_score = max(score for _, _, score in candidates)
    safe = [(san, move, score) for san, move, score in candidates
            if best_score - score <= safety_cp]
    if not safe:
        return max(candidates, key=lambda item: item[2])[0]
    return max(safe, key=lambda item: (
        sum(weight * value for weight, value in zip(weights, move_features(board, item[1]))),
        item[2],
    ))[0]


def rank_human_moves(model: dict[str, Any], fen: str, limit: int = 5) -> list[dict[str, Any]]:
    """Rank every legal move by this local model's relative preference score.

    Percentages are a softmax distribution over legal moves for this position,
    not calibrated probabilities that a real person will choose the move.
    """
    if not 1 <= limit <= 20:
        raise ValueError("Move prediction count must be from 1 through 20.")
    if not validate_player_style_model(model):
        return []
    board = chess.Board(fen)
    if not board.is_valid():
        raise ValueError("The selected position is invalid.")
    weights = [float(value) for value in model["weights"]]
    rows = []
    for move in board.legal_moves:
        features = move_features(board, move)
        score = sum(weight * value for weight, value in zip(weights, features))
        rows.append((score, board.san(move), move))
    rows.sort(key=lambda item: (item[0], item[1]), reverse=True)
    if not rows:
        return []
    maximum = max(score for score, _, _ in rows)
    scaled = [math.exp(max(-30.0, (score - maximum) * 6.0)) for score, _, _ in rows]
    total = sum(scaled) or 1.0
    return [{"san": san, "preference_percent": round(100 * scaled[index] / total, 1),
             "rank": index + 1}
            for index, (_, san, _) in enumerate(rows[:limit])]
