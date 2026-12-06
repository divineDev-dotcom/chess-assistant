"""Position based recognition from the bundled, CC0 Lichess opening tables."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from io import StringIO

import chess


@dataclass(frozen=True)
class OpeningMatch:
    eco: str
    name: str
    line: tuple[str, ...]
    matched_ply: int


@dataclass(frozen=True)
class OpeningLine:
    eco: str
    name: str
    moves_san: tuple[str, ...]


def _position_key(fen: str) -> str:
    board = chess.Board(fen)
    # Clocks do not identify a chess position. Keep side, castling, and legal EP.
    return " ".join(board.fen(en_passant="legal").split()[:4])


@lru_cache(maxsize=1)
def _position_index() -> dict[str, OpeningMatch]:
    index: dict[str, OpeningMatch] = {}
    data_dir = files("chess_assistant").joinpath("openings_data")
    for letter in "abcde":
        text = data_dir.joinpath(f"{letter}.tsv").read_text(encoding="utf-8")
        for row in csv.DictReader(StringIO(text), delimiter="\t"):
            board = chess.Board()
            sans: list[str] = []
            try:
                for token in row["pgn"].split():
                    if token.endswith(".") or token in {"1-0", "0-1", "1/2-1/2", "*"}:
                        continue
                    move = board.parse_san(token)
                    sans.append(board.san(move))
                    board.push(move)
                    key = _position_key(board.fen())
                    candidate = OpeningMatch(row["eco"], row["name"], tuple(sans), len(sans))
                    prior = index.get(key)
                    if prior is None or candidate.matched_ply > prior.matched_ply:
                        index[key] = candidate
            except (ValueError, TypeError, KeyError):
                # Ignore malformed third-party rows; never call them verified theory.
                continue
    return index


def recognize_position(fen: str) -> OpeningMatch | None:
    """Return a database-backed opening match for a legal chess position."""
    return _position_index().get(_position_key(fen))


def recognize_game_opening(initial_fen: str, moves_san: list[str], max_plies: int = 32) -> OpeningMatch | None:
    """Infer the deepest bundled opening match from a game's actual moves.

    PGN Opening/ECO tags are often absent. Matching each resulting position also
    recognizes transpositions and returns the database's validated SAN line.
    """
    board = chess.Board(initial_fen)
    if not board.is_valid() or board.fen().split()[:4] != chess.STARTING_FEN.split()[:4]:
        return None
    index = _position_index()
    best = None
    for san in moves_san[:max_plies]:
        try:
            move = board.parse_san(san)
        except (ValueError, TypeError):
            break
        board.push(move)
        match = index.get(_position_key(board.fen()))
        if match is not None and (best is None or match.matched_ply > best.matched_ply):
            best = match
    return best


@lru_cache(maxsize=1)
def _opening_lines() -> tuple[OpeningLine, ...]:
    lines = []
    data_dir = files("chess_assistant").joinpath("openings_data")
    for letter in "abcde":
        text = data_dir.joinpath(f"{letter}.tsv").read_text(encoding="utf-8")
        for row in csv.DictReader(StringIO(text), delimiter="\t"):
            board = chess.Board()
            sans = []
            try:
                for token in row["pgn"].split():
                    if token.endswith(".") or token in {"1-0", "0-1", "1/2-1/2", "*"}:
                        continue
                    move = board.parse_san(token)
                    sans.append(board.san(move))
                    board.push(move)
                lines.append(OpeningLine(row["eco"], row["name"], tuple(sans)))
            except (ValueError, TypeError, KeyError):
                continue
    return tuple(lines)


def search_openings(query: str = "", limit: int = 200, offset: int = 0) -> list[OpeningLine]:
    """Search the bundled theory table by opening name or ECO code."""
    if not 1 <= limit <= 500:
        raise ValueError("Opening search limit must be between 1 and 500.")
    if offset < 0:
        raise ValueError("Opening search offset cannot be negative.")
    term = query.strip().casefold()
    matches = [line for line in _opening_lines()
               if not term or term in line.name.casefold() or term in line.eco.casefold()]
    return matches[offset:offset + limit]


def recognize_pgn_positions(positions: tuple[str, ...] | list[str]) -> list[OpeningMatch | None]:
    """Recognize each position in a parsed game, including opening transpositions."""
    index = _position_index()
    return [index.get(_position_key(fen)) for fen in positions]
