"""Validated chess position, PGN import, and screen-reader descriptions."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from io import StringIO
import re

import chess
import chess.pgn


class ChessDataError(ValueError):
    """Raised when imported chess data is invalid or incomplete."""


_PIECE_NAMES = {"K": "king", "Q": "queen", "R": "rook", "B": "bishop", "N": "knight"}


def format_move_announcement(san: str, style: str = "spoken") -> str:
    """Format a SAN move for speech while retaining the original notation option."""
    notation = str(san).strip()
    if style == "san":
        return notation

    core = notation.rstrip("!?")
    suffix = ""
    if core.endswith("#"):
        core = core[:-1]
        suffix = "checkmate"
    elif core.endswith("+"):
        core = core[:-1]
        suffix = "check"

    castle = core.replace("0", "O")
    if castle in {"O-O", "O-O-O"}:
        spoken = "short castling" if castle == "O-O" else "long castling"
    else:
        target_match = re.search(r"([a-h][1-8])(?:=([QRBN]))?$", core)
        if not target_match:
            return notation
        target, promotion = target_match.groups()
        prefix = core[:target_match.start()]
        capture = "x" in prefix
        prefix = prefix.replace("x", "")
        if prefix[:1] in _PIECE_NAMES:
            piece = _PIECE_NAMES[prefix[0]]
            disambiguation = prefix[1:]
            source = ""
            if len(disambiguation) == 1:
                source = (f" from file {disambiguation}" if disambiguation in "abcdefgh"
                          else f" from rank {disambiguation}")
            elif len(disambiguation) >= 2:
                source = f" from {disambiguation[:2]}"
            verb = "captures" if capture else "to"
            spoken = f"{piece}{source} {verb} {target}"
        else:
            piece = "pawn"
            source = f" from file {prefix[0]}" if capture and prefix else ""
            verb = "captures" if capture else "to"
            spoken = f"{piece}{source} {verb} {target}"
        if promotion:
            spoken += f", promotes to {_PIECE_NAMES[promotion]}"

    if suffix:
        spoken += f", {suffix}"
    if style == "both":
        return f"{notation}, {spoken}"
    return spoken


@dataclass(frozen=True)
class ParsedGame:
    headers: dict[str, str]
    pgn: str
    final_fen: str
    move_count: int
    positions: tuple[str, ...]
    sans: tuple[str, ...]


def _convert_game(game: chess.pgn.Game) -> ParsedGame:
    if game.errors:
        raise ChessDataError("Invalid PGN: " + "; ".join(str(e) for e in game.errors))
    board = game.board()
    positions = [board.fen()]
    sans: list[str] = []
    try:
        for move in game.mainline_moves():
            sans.append(board.san(move))
            board.push(move)
            positions.append(board.fen())
    except (ValueError, AssertionError) as exc:
        raise ChessDataError(f"Illegal move in PGN: {exc}") from exc
    exporter = chess.pgn.StringExporter(headers=True, variations=True, comments=True)
    pgn_out = game.accept(exporter)
    return ParsedGame(dict(game.headers), pgn_out, board.fen(), len(sans), tuple(positions), tuple(sans))


def parse_pgns(pgn_text: str) -> tuple[ParsedGame, ...]:
    if not pgn_text or not pgn_text.strip():
        raise ChessDataError("PGN is empty.")
    games = list(iter_pgn_games(StringIO(pgn_text)))
    if not games:
        raise ChessDataError("No game was found in the PGN.")
    return tuple(games)


def iter_pgn_games(stream) -> Iterator[ParsedGame]:
    """Parse PGNs incrementally so large game collections do not load into memory."""
    found = False
    while True:
        try:
            game = chess.pgn.read_game(stream)
        except (ValueError, UnicodeError) as exc:
            raise ChessDataError(f"PGN could not be parsed: {exc}") from exc
        if game is None:
            break
        found = True
        yield _convert_game(game)
    if not found:
        raise ChessDataError("No game was found in the PGN.")


def parse_pgn(pgn_text: str) -> ParsedGame:
    games = parse_pgns(pgn_text)
    if len(games) != 1:
        raise ChessDataError(f"Expected one PGN game, found {len(games)}.")
    return games[0]


def validate_fen(fen: str) -> chess.Board:
    try:
        board = chess.Board(fen)
    except (ValueError, TypeError) as exc:
        raise ChessDataError(f"Invalid FEN: {exc}") from exc
    if not board.is_valid():
        raise ChessDataError("FEN describes an invalid chess position.")
    return board


def describe_position(board_or_fen: chess.Board | str, style: str = "full") -> str:
    board = validate_fen(board_or_fen) if isinstance(board_or_fen, str) else board_or_fen
    pieces = []
    names = {chess.PAWN: "pawn", chess.KNIGHT: "knight", chess.BISHOP: "bishop",
             chess.ROOK: "rook", chess.QUEEN: "queen", chess.KING: "king"}
    for square, piece in sorted(board.piece_map().items(), key=lambda item: (-chess.square_rank(item[0]), chess.square_file(item[0]))):
        color = "White" if piece.color == chess.WHITE else "Black"
        pieces.append(f"{color} {names[piece.piece_type]} on {chess.square_name(square)}")
    side = "White" if board.turn == chess.WHITE else "Black"
    if style in {"ranks", "files"}:
        groups = range(7, -1, -1) if style == "ranks" else range(8)
        descriptions = []
        for group in groups:
            squares = range(8)
            entries = []
            for square_index in squares:
                square = chess.square(square_index, group) if style == "ranks" else chess.square(group, square_index)
                piece = board.piece_at(square)
                if piece:
                    color = "White" if piece.color == chess.WHITE else "Black"
                    entries.append(f"{color} {names[piece.piece_type]}")
            label = f"Rank {group + 1}" if style == "ranks" else f"File {chess.FILE_NAMES[group]}"
            descriptions.append(f"{label}: " + (", ".join(entries) if entries else "empty"))
        return ". ".join(descriptions + [f"{side} to move"]) + "."
    if style == "threats":
        threatened = {chess.WHITE: [], chess.BLACK: []}
        for square, piece in board.piece_map().items():
            if board.attackers(not piece.color, square):
                color = "White" if piece.color == chess.WHITE else "Black"
                threatened[not piece.color].append(
                    f"{color} {names[piece.piece_type]} on {chess.square_name(square)}"
                )
        threat_details = []
        for color in (chess.WHITE, chess.BLACK):
            name = "White" if color == chess.WHITE else "Black"
            threat_details.append(
                f"{name} attacks " + (", ".join(threatened[color]) if threatened[color] else "no opposing pieces")
            )
            occupied = set(board.piece_map())
            attacked_empty = set().union(*(board.attacks(square) for square, piece in board.piece_map().items()
                                           if piece.color == color)) - occupied
            empty_names = ", ".join(chess.square_name(square) for square in sorted(attacked_empty))
            threat_details.append(f"{name} attacks empty squares " + (empty_names or "none"))
        king_safety = []
        for color in (chess.WHITE, chess.BLACK):
            name = "White" if color == chess.WHITE else "Black"
            king = board.king(color)
            if king is None:
                king_safety.append(f"{name} king is missing")
                continue
            attackers = board.attackers(not color, king)
            if attackers:
                squares = ", ".join(chess.square_name(sq) for sq in sorted(attackers))
                king_safety.append(f"{name} king on {chess.square_name(king)} is in check from {squares}")
            else:
                king_safety.append(f"{name} king on {chess.square_name(king)} is not in check")
        return ". ".join([*threat_details, *king_safety, f"{side} to move"]) + "."
    if style == "summary":
        white_count = sum(piece.color == chess.WHITE for piece in board.piece_map().values())
        black_count = sum(piece.color == chess.BLACK for piece in board.piece_map().values())
        details = [f"{side} to move", f"White has {white_count} pieces", f"Black has {black_count} pieces"]
        if board.is_check():
            details.append("King in check")
        if board.is_checkmate():
            details.append("Checkmate")
        elif board.is_stalemate():
            details.append("Stalemate")
        return ". ".join(details) + "."
    if style != "full":
        raise ChessDataError("Position announcement style must be full, summary, ranks, files, or threats.")
    values = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9}
    material = {
        color: sum(values.get(piece.piece_type, 0) for piece in board.piece_map().values() if piece.color == color)
        for color in (chess.WHITE, chess.BLACK)
    }
    castling = board.castling_xfen()
    rights = []
    if "K" in castling:
        rights.append("White kingside")
    if "Q" in castling:
        rights.append("White queenside")
    if "k" in castling:
        rights.append("Black kingside")
    if "q" in castling:
        rights.append("Black queenside")
    details = [". ".join(pieces), f"{side} to move",
               f"Material points: White {material[chess.WHITE]}, Black {material[chess.BLACK]}",
               "Castling rights: " + (", ".join(rights) if rights else "none")]
    if board.ep_square is not None:
        details.append(f"En passant target: {chess.square_name(board.ep_square)}")
    if board.is_check():
        details.append("King in check")
    if board.is_checkmate():
        details.append("Checkmate")
    elif board.is_stalemate():
        details.append("Stalemate")
    return ". ".join(part for part in details if part) + "."


def legal_moves_san(board_or_fen: chess.Board | str) -> Iterator[str]:
    board = validate_fen(board_or_fen) if isinstance(board_or_fen, str) else board_or_fen
    return iter(board.san(move) for move in board.legal_moves)
