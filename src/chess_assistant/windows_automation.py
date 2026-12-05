"""Read-only snapshots of the foreground window through Microsoft UI Automation.

The optional pywinauto UIA backend supplies the Windows COM client. Snapshotting
is bounded; exposed document and edit text is read only when explicitly requested.
The output is context only; it must not be treated as a verified chess position
or proof that a game belongs to the configured player.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

import chess
import chess.pgn

from .chess_data import ChessDataError, ParsedGame, parse_pgns


class UIAutomationError(RuntimeError):
    """Raised when a foreground UI Automation snapshot cannot be obtained."""


def _uia_import_error(exc: ImportError) -> UIAutomationError:
    missing = getattr(exc, "name", None) or str(exc)
    return UIAutomationError(
        f"UI Automation could not load dependency '{missing}'. Reinstall the matching NVDA add-on "
        "built with --include-uia, or install the project's 'uia' extra for the standalone desktop app."
    )


@dataclass(frozen=True)
class AccessibleNode:
    name: str
    control_type: str
    automation_id: str
    depth: int
    exposed_text: str = ""


@dataclass(frozen=True)
class WindowSnapshot:
    title: str
    process_id: int | None
    controls: tuple[AccessibleNode, ...]
    truncated: bool

    @property
    def text(self) -> str:
        """A selectable report suitable for a screen-reader accessible dialog."""
        lines = [f"Foreground window: {self.title or 'Untitled'}"]
        if self.process_id is not None:
            lines.append(f"Process ID: {self.process_id}")
        lines.append("Accessible controls:")
        for node in self.controls:
            indent = "  " * min(node.depth, 12)
            description = node.name or "(unnamed)"
            suffix = f"; {node.automation_id}" if node.automation_id else ""
            lines.append(f"{indent}{node.control_type}: {description}{suffix}")
            if node.exposed_text:
                lines.append(f"{indent}  Exposed text: {node.exposed_text}")
        if self.truncated:
            lines.append("Snapshot limited to the configured control count.")
        lines.append("Chess recognition is unverified. Player identity is never inferred from accessible labels.")
        return "\n".join(lines)

    @property
    def chess_hints(self) -> tuple[str, ...]:
        """Return matching accessible strings as hints, never as a board parse."""
        terms = re.compile(r"lichess|chess|\b(?:[KQRBN]?[a-h][1-8])\b|\b(?:white|black)\b", re.IGNORECASE)
        values = [self.title, *(value for node in self.controls for value in (node.name, node.exposed_text))]
        return tuple(dict.fromkeys(value for value in values if value and terms.search(value)))


@dataclass(frozen=True)
class WindowChoice:
    title: str
    process_id: int | None
    handle: int

    @property
    def label(self) -> str:
        return f"{self.title or 'Untitled'} (process {self.process_id or 'unknown'})"


@dataclass(frozen=True)
class AccessibleBoardOccupancy:
    """Complete square occupancy and turn, without inventing hidden FEN state."""

    pieces: tuple[tuple[str, str], ...]
    side_to_move: str | None
    complete: bool
    warning: str | None = None

    @property
    def report(self) -> str:
        if not self.complete:
            return "Accessible board occupancy: unavailable. " + (self.warning or "The accessible labels were incomplete or ambiguous.")
        occupied = [f"{piece} on {square}" for square, piece in self.pieces if piece != "empty square"]
        piece_text = "; ".join(occupied) if occupied else "no pieces"
        return (
            f"Accessible board occupancy: {piece_text}. {self.side_to_move} to move. "
            "This is not a complete FEN: castling rights, en-passant state, and move counters were not established, "
            "so do not use it for engine analysis or legal-move claims."
        )


@dataclass(frozen=True)
class AccessiblePositionUpdate:
    fen: str | None
    ply: int | None
    move_san: str | None = None
    initialized: bool = False
    warning: str | None = None


@dataclass(frozen=True)
class LichessWindowContext:
    """Structured signals from a Lichess UIA snapshot; player color needs PGN proof."""

    game_id: str | None
    game: Any | None
    player_color: str | None
    account_name_hint: bool
    signals: tuple[str, ...]
    warnings: tuple[str, ...]
    board_occupancy: AccessibleBoardOccupancy
    matched_position_fen: str | None = None
    matched_position_ply: int | None = None

    @property
    def report(self) -> str:
        lines = ["Lichess context adapter:"]
        lines.append(f"Game URL identifier: {self.game_id or 'not found'}")
        if self.game is None:
            lines.append("Structured PGN: not available or not valid in exposed text")
        else:
            headers = self.game.headers
            lines.append(f"Structured PGN: {headers.get('White', 'Unknown')} versus {headers.get('Black', 'Unknown')}")
            lines.append(f"Opening header: {headers.get('Opening') or 'not provided'}; ECO: {headers.get('ECO') or 'not provided'}")
        lines.append(f"Configured account appears in accessible text: {'yes (hint only)' if self.account_name_hint else 'no'}")
        lines.append(f"Player color verified from exact PGN header match: {self.player_color or 'no'}")
        lines.append(self.board_occupancy.report)
        if self.matched_position_fen:
            ply = f" at ply {self.matched_position_ply}" if self.matched_position_ply is not None else ""
            lines.append(f"Accessible board matched a legal position in the exposed PGN{ply}.")
            lines.append(f"Validated FEN from PGN: {self.matched_position_fen}")
        elif self.board_occupancy.complete and self.game is not None:
            lines.append("Accessible board did not uniquely match a legal position in the exposed PGN.")
        lines.extend(f"Signal: {signal}" for signal in self.signals)
        lines.extend(f"Warning: {warning}" for warning in self.warnings)
        lines.append("Accessible text and window titles alone never establish game ownership or player color.")
        return "\n".join(lines)


def inspect_lichess_context(snapshot: WindowSnapshot, username: str) -> LichessWindowContext:
    """Reconcile URL, PGN, title, and UIA text without trusting title for identity."""
    from .chess_data import ChessDataError, parse_pgns
    values = [snapshot.title]
    values.extend(value for node in snapshot.controls for value in (node.name, node.exposed_text))
    joined = "\n".join(value for value in values if value)
    payload = accessible_game_payload(snapshot)
    is_lichess = bool(re.search(r"lichess\.org|\blichess\b", joined, re.IGNORECASE))
    signals = []
    warnings = []
    if is_lichess:
        signals.append("Lichess identified from accessible URL or text")
    if payload["game_id"]:
        signals.append("game identifier parsed from an HTTPS Lichess URL")
    if payload["pgn"]:
        signals.append("PGN text exposed by an accessible control")

    identity = username.strip()
    account_hint = bool(identity and re.search(
        rf"(?<![A-Za-z0-9_-]){re.escape(identity)}(?![A-Za-z0-9_-])", joined, re.IGNORECASE
    ))
    if account_hint:
        signals.append("configured account name appears in accessible text (hint only)")

    board_occupancy = parse_accessible_board_occupancy(snapshot)
    if board_occupancy.complete:
        signals.append("complete square occupancy and side-to-move labels were exposed by UI Automation")
    elif board_occupancy.warning:
        warnings.append(board_occupancy.warning)

    games = ()
    if payload["pgn"]:
        try:
            games = parse_pgns(payload["pgn"])
        except ChessDataError as exc:
            warnings.append(f"Exposed PGN was rejected: {exc}")

    identity_matches = []
    if identity:
        for game in games:
            white = (game.headers.get("White") or "").strip().casefold() == identity.casefold()
            black = (game.headers.get("Black") or "").strip().casefold() == identity.casefold()
            if white != black:
                identity_matches.append((game, "white" if white else "black"))

    if len(identity_matches) == 1:
        selected_game, player_color = identity_matches[0]
        signals.append(f"exact PGN header match verifies configured account as {player_color}")
    else:
        player_color = None
        selected_game = games[0] if len(games) == 1 else None
        if len(identity_matches) > 1:
            warnings.append("More than one exposed PGN matches the configured account; no game color was selected.")
        elif account_hint:
            warnings.append("Account name appears in UI text, but no exact PGN header match verifies player color.")
        if len(games) > 1 and selected_game is None:
            warnings.append("Multiple PGN games were exposed; select or import a specific game to establish context.")

    matched_position_fen = None
    matched_position_ply = None
    if selected_game is not None:
        matched_position_fen, matched_position_ply = match_accessible_occupancy_to_game(
            board_occupancy, selected_game
        )
        if matched_position_fen:
            signals.append("complete accessible board exactly matched a legal PGN position; full FEN was taken from that PGN")
    return LichessWindowContext(payload["game_id"], selected_game, player_color, account_hint,
                                tuple(signals), tuple(warnings), board_occupancy,
                                matched_position_fen, matched_position_ply)


def match_accessible_occupancy_to_game(
    occupancy: AccessibleBoardOccupancy, game: Any
) -> tuple[str | None, int | None]:
    """Recover a full FEN only from an exact full-board match to a parsed legal PGN."""
    if not occupancy.complete:
        return None, None
    piece_types = {
        "pawn": chess.PAWN,
        "knight": chess.KNIGHT,
        "bishop": chess.BISHOP,
        "rook": chess.ROOK,
        "queen": chess.QUEEN,
        "king": chess.KING,
    }
    expected = {}
    for square, description in occupancy.pieces:
        if description == "empty square":
            continue
        color_name, piece_name = description.split(" ", 1)
        expected[chess.parse_square(square)] = chess.Piece(
            piece_types[piece_name], color_name == "white"
        )

    matches = []
    for ply, fen in enumerate(game.positions):
        try:
            board = chess.Board(fen)
        except ValueError:
            continue
        expected_turn = chess.WHITE if occupancy.side_to_move == "White" else chess.BLACK
        if board.is_valid() and board.turn == expected_turn and board.piece_map() == expected:
            matches.append((fen, ply))
    distinct_fens = {fen for fen, _ply in matches}
    if len(distinct_fens) != 1:
        return None, None
    fen = next(iter(distinct_fens))
    matching_plies = [ply for candidate_fen, ply in matches if candidate_fen == fen]
    return fen, matching_plies[0] if len(matching_plies) == 1 else None


def parse_accessible_board_occupancy(snapshot: WindowSnapshot) -> AccessibleBoardOccupancy:
    """Parse a board only when all 64 square labels and one side-to-move label exist.

    This intentionally does not create a FEN: UI Automation labels do not normally
    expose castling rights, en-passant state, or move counters.
    """
    piece_pattern = re.compile(
        r"\b(?P<color>white|black)\s+(?P<piece>king|queen|rook|bishop|knight|pawn)\s+(?:on|at)\s+(?P<square>[a-h][1-8])\b",
        re.IGNORECASE,
    )
    piece_reverse_pattern = re.compile(
        r"\b(?P<square>[a-h][1-8])\s*[:,]\s*(?P<color>white|black)\s+(?P<piece>king|queen|rook|bishop|knight|pawn)\b",
        re.IGNORECASE,
    )
    empty_patterns = (
        re.compile(r"\bempty\s+(?:square\s+(?:at\s+)?)?(?P<square>[a-h][1-8])\b", re.IGNORECASE),
        re.compile(r"\b(?:square\s+)?(?P<square>[a-h][1-8])\s+(?:is\s+)?empty\b", re.IGNORECASE),
    )
    turn_pattern = re.compile(r"\b(?P<color>white|black)\s+to\s+move\b", re.IGNORECASE)
    if snapshot.truncated:
        return AccessibleBoardOccupancy(
            (), None, False,
            "The accessibility tree was truncated, so duplicate or conflicting board labels may be missing.",
        )
    nodes_by_square: dict[str, str] = {}
    duplicate_squares: set[str] = set()
    turns: set[str] = set()
    for node in snapshot.controls:
        labels = {value.strip() for value in (node.name, node.exposed_text) if value and value.strip()}
        for label in labels:
            for match in turn_pattern.finditer(label):
                turns.add(match.group("color").capitalize())
            for pattern in empty_patterns:
                for match in pattern.finditer(label):
                    _record_square(nodes_by_square, duplicate_squares, match.group("square"), "empty square")
            for pattern in (piece_pattern, piece_reverse_pattern):
                for match in pattern.finditer(label):
                    description = f"{match.group('color').lower()} {match.group('piece').lower()}"
                    _record_square(nodes_by_square, duplicate_squares, match.group("square"), description)

    if duplicate_squares:
        return AccessibleBoardOccupancy((), None, False, "Square labels were repeated, so the current board could not be distinguished from other page text.")
    missing = [f"{file}{rank}" for rank in range(8, 0, -1) for file in "abcdefgh"
               if f"{file}{rank}" not in nodes_by_square]
    if missing:
        return AccessibleBoardOccupancy((), next(iter(turns)) if len(turns) == 1 else None, False,
                                        f"Only {len(nodes_by_square)} of 64 unique square labels were exposed.")
    if len(turns) != 1:
        return AccessibleBoardOccupancy((), None, False, "A unique White-to-move or Black-to-move label was not exposed.")
    pieces = tuple(sorted(nodes_by_square.items(), key=lambda item: (-int(item[0][1]), item[0][0])))
    if not _plausible_accessible_occupancy(pieces):
        return AccessibleBoardOccupancy((), None, False, "The square labels do not describe a structurally plausible chess position.")
    return AccessibleBoardOccupancy(pieces, next(iter(turns)), True)


def _record_square(nodes_by_square: dict[str, str], duplicates: set[str], square: str, description: str) -> None:
    if square in nodes_by_square:
        duplicates.add(square)
    else:
        nodes_by_square[square] = description


def _plausible_accessible_occupancy(pieces: tuple[tuple[str, str], ...]) -> bool:
    counts = {"white": {}, "black": {}}
    for square, description in pieces:
        if description == "empty square":
            continue
        color, piece = description.split(" ", 1)
        side = counts[color]
        side[piece] = side.get(piece, 0) + 1
        if piece == "pawn" and square[1] in {"1", "8"}:
            return False
        if sum(side.values()) > 16:
            return False
    return all(side.get("king", 0) == 1 and side.get("pawn", 0) <= 8 for side in counts.values())


def _occupancy_piece_map(occupancy: AccessibleBoardOccupancy) -> dict[int, chess.Piece]:
    piece_types = {
        "pawn": chess.PAWN,
        "knight": chess.KNIGHT,
        "bishop": chess.BISHOP,
        "rook": chess.ROOK,
        "queen": chess.QUEEN,
        "king": chess.KING,
    }
    result = {}
    for square, description in occupancy.pieces:
        if description == "empty square":
            continue
        color_name, piece_name = description.split(" ", 1)
        result[chess.parse_square(square)] = chess.Piece(piece_types[piece_name], color_name == "white")
    return result


def _occupancy_matches_board(occupancy: AccessibleBoardOccupancy, board: chess.Board) -> bool:
    expected_turn = chess.WHITE if occupancy.side_to_move == "White" else chess.BLACK
    return occupancy.complete and board.turn == expected_turn and board.piece_map() == _occupancy_piece_map(occupancy)


class AccessibleBoardTracker:
    """Track legal one-move transitions after matching a verified initial FEN."""

    def __init__(self, initial_fen: str = chess.STARTING_FEN):
        try:
            initial = chess.Board(initial_fen)
        except (ValueError, TypeError) as exc:
            raise ValueError("Accessible board tracking requires a valid initial FEN.") from exc
        if not initial.is_valid() or initial.fullmove_number < 1:
            raise ValueError("Accessible board tracking requires a legal initial FEN.")
        self._initial_board = initial
        self._board: chess.Board | None = None
        self._active = True

    @property
    def active(self) -> bool:
        return self._active

    def update(self, snapshot: WindowSnapshot) -> AccessiblePositionUpdate | None:
        if not self._active:
            return None
        occupancy = parse_accessible_board_occupancy(snapshot)
        if not occupancy.complete:
            return None
        if self._board is None:
            if not _occupancy_matches_board(occupancy, self._initial_board):
                return None
            self._board = self._initial_board.copy(stack=False)
            return AccessiblePositionUpdate(self._board.fen(en_passant="fen"), 0, initialized=True)
        if _occupancy_matches_board(occupancy, self._board):
            return None

        matches = []
        for move in list(self._board.legal_moves):
            san = self._board.san(move)
            self._board.push(move)
            if _occupancy_matches_board(occupancy, self._board):
                matches.append((move, san))
            self._board.pop()
        if len(matches) != 1:
            self._active = False
            return AccessiblePositionUpdate(
                None,
                None,
                warning=("Accessible board no longer matches exactly one legal move from the tracked position. "
                         "Position tracking stopped; start a new monitor with an exposed FEN or at the standard starting position."),
            )
        move, san = matches[0]
        self._board.push(move)
        return AccessiblePositionUpdate(self._board.fen(en_passant="fen"), len(self._board.move_stack), san)


def accessible_game_payload(snapshot: WindowSnapshot) -> dict[str, str | None]:
    """Find a Lichess game URL or PGN in a user-requested accessibility snapshot.

    The caller must still validate any PGN and treat player identity as unverified
    until it matches structured game headers.
    """
    from .lichess import LichessError, game_id_from_url

    values = [snapshot.title]
    values.extend(value for node in snapshot.controls for value in (node.name, node.exposed_text))
    game_id = None
    for value in values:
        for candidate in re.findall(r"https?://[^\s<>\"']+", value or ""):
            try:
                game_id = game_id or game_id_from_url(candidate.rstrip(".,;:)]}"))
            except LichessError:
                continue
    joined = "\n".join(value for value in values if value)
    marker = re.search(r'(?m)^\[(?:Event|Site|Date|Round|White|Black|Result)\s+"', joined)
    pgn = joined[marker.start():].strip() if marker and not snapshot.truncated else None
    return {"game_id": game_id, "pgn": pgn}


def accessible_fen(snapshot: WindowSnapshot) -> str | None:
    """Return one valid, unambiguous full FEN exposed in the selected snapshot."""
    if snapshot.truncated:
        return None
    pattern = re.compile(
        r"(?<![A-Za-z0-9])(?P<fen>(?:[pnbrqkPNBRQK1-8]+/){7}[pnbrqkPNBRQK1-8]+ "
        r"[wb] (?:[KQkq]{1,4}|-) (?:-|[a-h][36]) \d+ \d+)(?![A-Za-z0-9])"
    )
    values = [snapshot.title]
    values.extend(value for node in snapshot.controls for value in (node.name, node.exposed_text))
    candidates = set()
    for value in values:
        for match in pattern.finditer(value or ""):
            fen = match.group("fen")
            try:
                board = chess.Board(fen)
            except ValueError:
                continue
            if board.is_valid() and board.fullmove_number >= 1:
                candidates.add(fen)
    return next(iter(candidates)) if len(candidates) == 1 else None


def accessible_move_list_pgn(snapshot: WindowSnapshot, *, include_result: bool = False) -> str | None:
    """Build a PGN only from one contiguous, numbered, legal accessible move line."""
    if snapshot.truncated:
        return None
    move_pattern = re.compile(
        r"(?<![A-Za-z0-9])(?P<number>[1-9]\d*)\.(?P<black>\.\.)?\s*"
        r"(?P<san>O-O(?:-O)?|0-0(?:-0)?|[KQRBN]?[a-h]?[1-8]?x?[a-h][1-8](?:=[QRBN])?[+#]?)"
        r"(?![A-Za-z0-9])"
    )
    moves: dict[tuple[int, bool], str] = {}
    for node in snapshot.controls:
        for value in (node.name, node.exposed_text):
            found = False
            for match in move_pattern.finditer(value or ""):
                found = True
                key = (int(match.group("number")), bool(match.group("black")))
                san = match.group("san")
                existing = moves.get(key)
                if existing is not None and existing != san:
                    return None
                moves[key] = san
            if found:
                break
    if not moves:
        return None

    ordered = sorted(moves.items(), key=lambda item: (item[0][0], item[0][1]))
    game = chess.pgn.Game()
    board = game.board()
    node = game
    for (move_number, black_move), san in ordered:
        if move_number != board.fullmove_number or black_move != (board.turn == chess.BLACK):
            return None
        try:
            move = board.parse_san(san)
        except ValueError:
            return None
        node = node.add_variation(move)
        board.push(move)
    game.headers["Event"] = "Accessible move list"
    result = "*"
    if include_result:
        result_markers = {
            marker for node in snapshot.controls for value in (node.name, node.exposed_text)
            for marker in re.findall(r"(?<![A-Za-z0-9])(?:1-0|0-1|1/2-1/2)(?![A-Za-z0-9])", value)
        }
        if len(result_markers) == 1:
            result = next(iter(result_markers))
    game.headers["Result"] = result
    return game.accept(chess.pgn.StringExporter(headers=True, variations=False, comments=False))


def list_top_level_windows(*, desktop: Any = None) -> tuple[WindowChoice, ...]:
    """List visible top-level windows, for explicit user selection before reading."""
    if desktop is None:
        try:
            from pywinauto import Desktop
        except ImportError as exc:
            raise _uia_import_error(exc) from exc
        desktop = Desktop(backend="uia")
    try:
        result = []
        for window in desktop.windows(visible_only=True):
            info = window.element_info
            result.append(WindowChoice(
                title=_safe_text(window.window_text()),
                process_id=_safe_int(getattr(info, "process_id", None)),
                handle=int(window.handle),
            ))
        return tuple(sorted(result, key=lambda item: item.title.casefold()))
    except Exception as exc:
        raise UIAutomationError(f"Could not list accessible Windows applications ({type(exc).__name__}).") from exc


def snapshot_window(
    handle: int,
    *,
    max_controls: int = 250,
    max_depth: int = 8,
    include_text: bool = False,
    include_edit_text: bool = True,
) -> WindowSnapshot:
    """Inspect a user-selected top-level window by its current HWND."""
    try:
        from pywinauto import Desktop
    except ImportError as exc:
        raise _uia_import_error(exc) from exc
    try:
        window = Desktop(backend="uia").window(handle=handle)
    except Exception as exc:
        raise UIAutomationError(f"Could not access the selected window ({type(exc).__name__}).") from exc
    try:
        return _snapshot_window(window, max_controls=max_controls, max_depth=max_depth,
                               include_text=include_text, include_edit_text=include_edit_text)
    except Exception as exc:
        raise UIAutomationError(f"Could not read the selected accessibility tree ({type(exc).__name__}).") from exc


def describe_snapshot_change(previous: WindowSnapshot, current: WindowSnapshot, *, limit: int = 8) -> str:
    """Describe changed accessible names between bounded snapshots; omit document values."""
    if limit < 1:
        raise ValueError("Change report limit must be positive.")
    old = {(index, node.control_type, node.automation_id, node.depth, node.name)
           for index, node in enumerate(previous.controls)}
    new = {(index, node.control_type, node.automation_id, node.depth, node.name)
           for index, node in enumerate(current.controls)}
    removed = sorted(old - new)
    added = sorted(new - old)
    changes = [f"{kind} {name or '(unnamed)'}" for _index, kind, _automation_id, _depth, name in added]
    changes.extend(f"no longer present: {kind} {name or '(unnamed)'}"
                   for _index, kind, _automation_id, _depth, name in removed)
    if previous.title != current.title:
        changes.insert(0, f"window title is now {current.title or 'untitled'}")
    if not changes:
        return "Accessible window changed, but no named controls changed."
    summary = "; ".join(changes[:limit])
    if len(changes) > limit:
        summary += f"; and {len(changes) - limit} more accessible changes"
    return f"Accessible window changed: {summary}."


def monitor_window_changes(
    handle: int,
    stop_event: Any,
    on_change: Callable[[str], None],
    *,
    interval: float = 2.0,
    snapshotter: Callable[..., WindowSnapshot] = snapshot_window,
    known_game: Any | None = None,
    initial_fen: str | None = None,
    on_position: Callable[[int, str, str | None], None] | None = None,
    record_complete_games: bool = False,
    on_completed_game: Callable[[ParsedGame, str | None], None] | None = None,
) -> str | None:
    """Poll a selected window's accessible names until stopped or it disappears."""
    if interval < 0.5 or interval > 60:
        raise ValueError("Accessible window polling interval must be between 0.5 and 60 seconds.")
    previous = None
    previous_ply = None
    recorded_game_digests: set[str] = set()
    board_tracker = AccessibleBoardTracker(initial_fen or chess.STARTING_FEN) if known_game is None else None
    while not stop_event.is_set():
        try:
            current = snapshotter(
                handle, max_controls=250, max_depth=8,
                include_text=record_complete_games, include_edit_text=False,
            )
        except UIAutomationError as exc:
            return str(exc)
        matched_ply = None
        tracker_reported = False
        if record_complete_games and on_completed_game is not None:
            payload = accessible_game_payload(current)
            if payload["pgn"]:
                try:
                    games = parse_pgns(payload["pgn"])
                except ChessDataError:
                    games = ()
            else:
                move_list_pgn = accessible_move_list_pgn(current, include_result=True)
                try:
                    games = parse_pgns(move_list_pgn) if move_list_pgn else ()
                except ChessDataError:
                    games = ()
                payload["game_id"] = None
            for game in games:
                if game.headers.get("Result") not in {"1-0", "0-1", "1/2-1/2"}:
                    continue
                digest = sha256(game.pgn.encode("utf-8")).hexdigest()
                if digest in recorded_game_digests:
                    continue
                recorded_game_digests.add(digest)
                game_url = f"https://lichess.org/{payload['game_id']}" if payload["game_id"] else None
                on_completed_game(game, game_url)
        if known_game is not None:
            occupancy = parse_accessible_board_occupancy(current)
            _fen, matched_ply = match_accessible_occupancy_to_game(occupancy, known_game)
        elif board_tracker is not None and board_tracker.active:
            tracked = board_tracker.update(current)
            if tracked is not None:
                tracker_reported = True
                if tracked.warning:
                    on_change(tracked.warning)
                elif tracked.fen is not None and tracked.ply is not None:
                    matched_ply, _fen = tracked.ply, tracked.fen
                    if tracked.initialized:
                        if initial_fen:
                            on_change("Accessible board matches the exposed FEN. Legal move tracking is ready; no PGN was needed.")
                        else:
                            on_change("Standard starting position verified. Legal move tracking is ready; no PGN was needed.")
                    else:
                        position = chess.Board(tracked.fen)
                        side = "White" if position.turn == chess.WHITE else "Black"
                        last_mover = not position.turn
                        move_number = position.fullmove_number if last_mover == chess.WHITE else position.fullmove_number - 1
                        notation = (f"{move_number}. {tracked.move_san}" if last_mover == chess.WHITE
                                    else f"{move_number}... {tracked.move_san}")
                        source = "the exposed FEN" if initial_fen else "the standard start"
                        on_change(
                            f"Accessible move verified from {source}: {notation}; "
                            f"{side} to move on move {position.fullmove_number}."
                        )
                    if on_position is not None:
                        on_position(matched_ply, _fen, tracked.move_san)
        if matched_ply is not None:
            if known_game is not None and matched_ply != previous_ply:
                matched_board = chess.Board(_fen)
                side = "White" if matched_board.turn == chess.WHITE else "Black"
                on_change(
                    f"Accessible board matches the selected PGN after {matched_ply} plies; "
                    f"{side} to move on move {matched_board.fullmove_number}."
                )
                if on_position is not None:
                    move_san = known_game.sans[matched_ply - 1] if matched_ply else None
                    on_position(matched_ply, _fen, move_san)
            previous_ply = matched_ply
        else:
            previous_ply = None
            if previous is not None and not tracker_reported:
                message = describe_snapshot_change(previous, current)
                if message.startswith("Accessible window changed:"):
                    on_change(message)
        previous = current
        if stop_event.wait(interval):
            break
    return None


def snapshot_foreground_window(
    *,
    max_controls: int = 250,
    max_depth: int = 8,
    include_text: bool = False,
    include_edit_text: bool = True,
    desktop: Any = None,
) -> WindowSnapshot:
    """Read the active window and a bounded subtree using pywinauto's UIA backend.

    `desktop` is injectable for deterministic tests. UIA providers can fail or
    disappear during traversal, so provider failures are converted to a clear
    integration error rather than escaping into NVDA or the wx event loop.
    """
    if max_controls < 1 or max_depth < 0:
        raise ValueError("Snapshot limits must be positive (depth may be zero).")
    if desktop is None:
        try:
            import win32gui
            from pywinauto import Desktop
        except ImportError as exc:
            raise _uia_import_error(exc) from exc
        try:
            handle = win32gui.GetForegroundWindow()
            if not handle:
                raise UIAutomationError("Windows did not report a foreground window.")
            window = Desktop(backend="uia").window(handle=handle)
        except UIAutomationError:
            raise
        except Exception as exc:
            raise UIAutomationError(f"Could not locate the foreground window ({type(exc).__name__}).") from exc
    else:
        try:
            window = desktop.get_active()
        except Exception as exc:
            raise UIAutomationError(f"Could not locate the foreground window ({type(exc).__name__}).") from exc
    try:
        if window is None:
            raise UIAutomationError("Windows did not report a foreground window.")
        return _snapshot_window(window, max_controls=max_controls, max_depth=max_depth,
                               include_text=include_text, include_edit_text=include_edit_text)
    except UIAutomationError:
        raise
    except Exception as exc:
        raise UIAutomationError(f"Could not read the foreground accessibility tree ({type(exc).__name__}).") from exc


def _snapshot_window(
    window: Any,
    *,
    max_controls: int,
    max_depth: int,
    include_text: bool = False,
    include_edit_text: bool = True,
) -> WindowSnapshot:
    if max_controls < 1 or max_depth < 0:
        raise ValueError("Snapshot limits must be positive (depth may be zero).")
    info = window.element_info
    title = _safe_text(window.window_text())
    process_id = _safe_int(getattr(info, "process_id", None))
    controls: list[AccessibleNode] = []
    truncated = False
    remaining_text = 20_000

    def visit(parent: Any, depth: int) -> None:
        nonlocal truncated, remaining_text
        for child in parent.children():
            if len(controls) >= max_controls:
                truncated = True
                return
            child_info = child.element_info
            control_type = _safe_text(getattr(child_info, "control_type", "Control"))
            exposed_text = ""
            readable_type = control_type == "Document" or (include_edit_text and control_type == "Edit")
            if include_text and remaining_text > 0 and readable_type:
                exposed_text = _read_exposed_text(child, control_type, max_chars=min(20_000, remaining_text))
                remaining_text -= len(exposed_text)
            controls.append(AccessibleNode(
                name=_safe_text(getattr(child_info, "name", "")),
                control_type=control_type,
                automation_id=_safe_text(getattr(child_info, "automation_id", "")),
                depth=depth,
                exposed_text=exposed_text,
            ))
            if depth < max_depth:
                visit(child, depth + 1)

    visit(window, 0)
    return WindowSnapshot(title, process_id, tuple(controls), truncated)


def _read_exposed_text(control: Any, control_type: str, *, max_chars: int) -> str:
    """Read a bounded UIA Value/Text pattern without invoking or changing a control."""
    try:
        info = control.element_info
        element = getattr(info, "element", None)
        if element is None:
            return ""
        try:
            is_password = element.CurrentIsPassword
        except Exception:  # noqa: BLE001 - fail closed when password state is unavailable.
            return ""
        if is_password:
            return ""
        value = ""
        if control_type == "Edit":
            getter = getattr(control, "get_value", None)
            if callable(getter):
                value = getter()
        else:
            text_pattern = getattr(control, "iface_text", None)
            document_range = getattr(text_pattern, "DocumentRange", None)
            getter = getattr(document_range, "GetText", None)
            if callable(getter):
                value = getter(max_chars)
        return str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()[:max_chars]
    except Exception:  # noqa: BLE001 - UIA providers may fail or disappear during inspection.
        return ""


def _safe_text(value: Any) -> str:
    try:
        return str(value or "").replace("\r", " ").replace("\n", " ").strip()[:500]
    except Exception:  # noqa: BLE001 - a broken UIA property must not abort the snapshot.
        return ""


def _safe_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None
