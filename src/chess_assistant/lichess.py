"""Read-only access to public Lichess game exports and official APIs."""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from io import StringIO
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

import chess
import chess.pgn

from .chess_data import ParsedGame


class LichessError(RuntimeError):
    pass


# Lichess IDs are opaque alphanumeric identifiers. Public links have commonly
# used 8 characters, while shared/private game links can be longer. Broadcast
# round links use the same opaque ID format.
_GAME_ID = re.compile(r"^[A-Za-z0-9]{8}(?:[A-Za-z0-9]{2}|[A-Za-z0-9]{4})?$")
_BROADCAST_ID = _GAME_ID
_STUDY_PATH = re.compile(r"^/study/([A-Za-z0-9]{8})(?:/([A-Za-z0-9]{8}))?/?$")
_PGN_RESULT = re.compile(r"(?:1-0|0-1|1/2-1/2|\*)\s*$")
_REQUEST_LOCK = Lock()


def _public_game_id(game_id: str) -> str:
    if not isinstance(game_id, str) or not _GAME_ID.fullmatch(game_id):
        raise LichessError("Invalid Lichess game ID.")
    return game_id[:8]


def filter_games_for_user(games: tuple[ParsedGame, ...], username: str) -> tuple[tuple[ParsedGame, ...], int]:
    """Keep only PGNs whose White or Black tag exactly matches the target account."""
    identity = username.strip().casefold()
    if not identity:
        raise LichessError("A Lichess username is required to verify imported history games.")
    own_games = tuple(
        game for game in games
        if any((game.headers.get(color) or "").casefold() == identity for color in ("White", "Black"))
    )
    return own_games, len(games) - len(own_games)


def game_id_from_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in {"lichess.org", "www.lichess.org"}:
        raise LichessError("Enter an HTTPS URL from lichess.org.")
    parts = [part for part in parsed.path.split("/") if part]
    # The supported analysis-board route has literal eight-character segments
    # (`analysis` and `standard`) before the actual game ID.
    if len(parts) >= 3 and parts[:2] == ["analysis", "standard"]:
        candidate = parts[2]
    elif len(parts) == 2 and parts[0] == "game":
        candidate = parts[1]
    elif parts and parts[0] == "analysis":
        candidate = ""
    else:
        candidate = parts[0] if parts else ""
    if not _GAME_ID.fullmatch(candidate):
        raise LichessError("This URL does not identify a single exported Lichess game.")
    return candidate


def broadcast_reference_from_url(url: str) -> tuple[str, str | None]:
    """Extract a broadcast/round ID and optional game ID from a Lichess URL.

    Tournament overview links have ``/broadcast/<slug>/<broadcastId>``, round
    links add ``/<roundSlug>/<roundId>``, and game links add ``/<gameId>``.
    The API method selects the correct PGN endpoint from the URL's path shape.
    """
    parsed = urlparse(url)
    if (parsed.scheme != "https" or parsed.hostname not in {"lichess.org", "www.lichess.org"}
            or parsed.username or parsed.password or parsed.port):
        raise LichessError("Enter an HTTPS Lichess broadcast game URL.")
    parts = [part for part in parsed.path.split("/") if part]
    if parts and parts[0] == "broadcast" and len(parts) == 3:
        resource_id, game_id = parts[2], None
    elif parts and parts[0] == "broadcast" and len(parts) in {4, 5}:
        resource_id, game_id = parts[3], parts[4] if len(parts) == 5 else None
    else:
        raise LichessError(
            "Paste a Lichess tournament broadcast URL, a round URL, or a game URL ending in its round and game IDs."
        )
    if not _BROADCAST_ID.fullmatch(resource_id):
        raise LichessError(
            f"Invalid Lichess broadcast or round ID {resource_id!r}: expected an 8-, 10-, or 12-character ID. "
            "Copy the broadcast or round URL from Lichess."
        )
    if game_id is not None and not _BROADCAST_ID.fullmatch(game_id):
        raise LichessError(
            f"Invalid Lichess broadcast game ID {game_id!r}: expected an 8-, 10-, or 12-character ID. "
            "Use the link for a single game, not just its round."
        )
    return resource_id, game_id


def study_reference_from_url(url: str) -> tuple[str, str | None]:
    """Extract a study ID and optional chapter ID from a Lichess study URL."""
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in {"lichess.org", "www.lichess.org"}:
        raise LichessError("Enter an HTTPS Lichess study URL.")
    if parsed.username or parsed.password or parsed.port:
        raise LichessError("Enter a clean HTTPS Lichess study URL.")
    match = _STUDY_PATH.fullmatch(parsed.path)
    if not match:
        raise LichessError("Paste a Lichess study URL, optionally ending in a chapter ID.")
    return match.group(1), match.group(2)


def validate_game_stream_event(event: dict, previous_fen: str | None = None) -> dict:
    """Validate a standard-chess FEN and, when present, its UCI move transition."""
    if not isinstance(event, dict):
        raise LichessError("Lichess sent an invalid game-stream event.")
    variant = event.get("variant")
    if isinstance(variant, dict) and variant.get("key") not in {None, "standard"}:
        raise LichessError("Move announcements currently support standard chess only.")
    result = {"fen": None, "san": None, "mover": None, "status": event.get("status"), "metadata": event}
    fen = event.get("fen")
    if fen is None:
        return result
    if not isinstance(fen, str) or len(fen) > 200:
        raise LichessError("Lichess sent an invalid chess position in the game stream.")
    try:
        current = chess.Board(fen)
    except (ValueError, TypeError) as exc:
        raise LichessError("Lichess sent an invalid chess position in the game stream.") from exc
    if not current.is_valid():
        raise LichessError("Lichess sent an illegal chess position in the game stream.")
    result["fen"] = current.fen()
    last_move = event.get("lm")
    if last_move is None:
        return result
    if not isinstance(last_move, str) or len(last_move) > 10 or not previous_fen:
        raise LichessError("The streamed move cannot be verified against a previous position.")
    try:
        previous = chess.Board(previous_fen)
        move = chess.Move.from_uci(last_move)
    except (ValueError, TypeError) as exc:
        raise LichessError("Lichess sent an invalid UCI move in the game stream.") from exc
    if not previous.is_valid() or move not in previous.legal_moves:
        raise LichessError("Lichess sent a move that is illegal in the previous position.")
    mover = "White" if previous.turn == chess.WHITE else "Black"
    san = previous.san(move)
    previous.push(move)
    if previous.fen().split()[:4] != current.fen().split()[:4]:
        raise LichessError("The streamed move does not produce the reported chess position.")
    result.update(san=san, mover=mover)
    return result


class BoardStreamNormalizer:
    """Convert cumulative authenticated Board API events into verified move events."""

    def __init__(self):
        self._board: chess.Board | None = None
        self._initial_fen: str | None = None
        self._metadata: dict = {}
        self._moves: tuple[str, ...] = ()
        self._status: str | None = None

    def consume(self, event: dict) -> tuple[dict, ...]:
        if not isinstance(event, dict):
            raise LichessError("Lichess sent an invalid Board API event.")
        event_type = event.get("type")
        if event_type == "gameFull":
            if self._board is not None:
                raise LichessError("Lichess restarted the Board API game stream unexpectedly.")
            variant = event.get("variant")
            if not isinstance(variant, dict) or variant.get("key") != "standard":
                raise LichessError("Real-time position announcements currently support standard chess only.")
            initial_fen = event.get("initialFen", "startpos")
            if initial_fen == "startpos":
                initial_fen = chess.STARTING_FEN
            try:
                board = chess.Board(initial_fen)
            except (TypeError, ValueError) as exc:
                raise LichessError("Lichess sent an invalid initial position in its Board API stream.") from exc
            if not board.is_valid():
                raise LichessError("Lichess sent an illegal initial position in its Board API stream.")
            players = {}
            for color in ("white", "black"):
                player = event.get(color)
                player = player if isinstance(player, dict) else {}
                players[color] = {
                    "user": {"id": player.get("id"), "name": player.get("name")},
                    "rating": player.get("rating"),
                    "ratingDiff": player.get("ratingDiff"),
                    "aiLevel": player.get("aiLevel"),
                }
            self._metadata = {
                "game_id": event.get("id"),
                "variant": variant,
                "initialFen": initial_fen,
                "createdAt": event.get("createdAt"),
                "players": players,
                "rated": event.get("rated"),
                "speed": event.get("speed"),
                "clock": event.get("clock"),
            }
            self._board = board
            self._initial_fen = initial_fen
            state = event.get("state")
            if not isinstance(state, dict) or state.get("type") != "gameState":
                raise LichessError("Lichess sent an invalid initial Board API game state.")
            moves = self._read_moves(state)
            status = state.get("status", "started")
            if not isinstance(status, str):
                raise LichessError("Lichess sent an invalid game status in its Board API stream.")
            output = [self._position_event(board, state, turns=0, status="started")]
            for index, uci in enumerate(moves):
                self._push_uci(uci)
                final_history_move = index == len(moves) - 1
                output.append(self._position_event(
                    self._board,
                    state,
                    turns=index + 1,
                    last_move=uci,
                    status=status if final_history_move else "started",
                    suppress_announcement=True,
                ))
            self._moves = moves
            self._status = status
            if not moves and status not in {"started", "created"}:
                output[0]["status"] = status
                output[0]["winner"] = state.get("winner")
            return tuple(output)

        if event_type != "gameState":
            return ()
        if self._board is None:
            raise LichessError("Lichess sent a game-state update before the full Board API game event.")
        moves = self._read_moves(event)
        if len(moves) < len(self._moves) or moves[:len(self._moves)] != self._moves:
            raise LichessError("Lichess changed the cumulative move history in its Board API stream.")
        status = event.get("status", self._status or "started")
        if not isinstance(status, str):
            raise LichessError("Lichess sent an invalid game status in its Board API stream.")
        output = []
        new_moves = moves[len(self._moves):]
        for index, uci in enumerate(new_moves):
            self._push_uci(uci)
            output.append(self._position_event(
                self._board,
                event,
                turns=len(self._moves) + index + 1,
                last_move=uci,
                status=status if index == len(new_moves) - 1 else "started",
            ))
        if not new_moves and status != self._status:
            output.append(self._position_event(
                self._board, event, turns=len(moves), status=status,
            ))
        self._moves = moves
        self._status = status
        if output and status not in {"started", "created"}:
            output[-1]["winner"] = event.get("winner")
        return tuple(output)

    @staticmethod
    def _read_moves(state: dict) -> tuple[str, ...]:
        value = state.get("moves")
        if not isinstance(value, str) or len(value) > 100_000:
            raise LichessError("Lichess sent invalid cumulative moves in its Board API stream.")
        moves = tuple(value.split())
        if any(not re.fullmatch(r"[a-h][1-8][a-h][1-8][qrbn]?", move) for move in moves):
            raise LichessError("Lichess sent invalid standard-chess UCI moves in its Board API stream.")
        return moves

    def _push_uci(self, uci: str) -> None:
        try:
            move = chess.Move.from_uci(uci)
        except ValueError as exc:
            raise LichessError("Lichess sent an invalid UCI move in its Board API stream.") from exc
        if self._board is None or move not in self._board.legal_moves:
            raise LichessError("Lichess sent an illegal move in its Board API stream.")
        self._board.push(move)

    def _position_event(
        self,
        board: chess.Board,
        state: dict,
        *,
        turns: int,
        status: str,
        last_move: str | None = None,
        suppress_announcement: bool = False,
    ) -> dict:
        event = {
            **self._metadata,
            "fen": board.fen(),
            "turns": turns,
            "status": status,
            "white_clock_ms": state.get("wtime"),
            "black_clock_ms": state.get("btime"),
        }
        if last_move:
            event["lm"] = last_move
        if suppress_announcement:
            event["_suppress_announcement"] = True
        return event


class BroadcastStreamNormalizer:
    """Convert successive whole-PGN broadcast snapshots into verified move events."""

    def __init__(self, game_id: str):
        self.game_id = game_id
        self._board: chess.Board | None = None
        self._moves: tuple[str, ...] = ()
        self._metadata: dict = {}
        self._status: str | None = None

    def consume(self, game: chess.pgn.Game) -> tuple[dict, ...]:
        if not isinstance(game, chess.pgn.Game):
            raise LichessError("Lichess sent an invalid broadcast PGN update.")
        page = game.headers.get("GameURL", "")
        page_parts = [part for part in urlparse(page).path.split("/") if part] if page else []
        if not page_parts:
            raise LichessError("The broadcast PGN did not identify its game URL; refusing to guess the selected game.")
        # Some share links expose an extended ID while the PGN GameURL uses
        # its public 8-character ID. Compare both forms without matching on a
        # partial, shorter-than-public identifier.
        if page_parts[-1] != self.game_id and not (
            len(page_parts[-1]) >= 8 and len(self.game_id) >= 8
            and page_parts[-1][:8] == self.game_id[:8]
        ):
            return ()
        variant = (game.headers.get("Variant") or "standard").casefold()
        if variant not in {"standard", "chess"}:
            raise LichessError("Broadcast position announcements currently support standard chess only.")
        initial_fen = game.headers.get("FEN", chess.STARTING_FEN)
        try:
            board = chess.Board(initial_fen)
        except ValueError as exc:
            raise LichessError("The broadcast PGN contains an invalid starting position.") from exc
        if not board.is_valid():
            raise LichessError("The broadcast PGN contains an illegal starting position.")
        moves = tuple(move.uci() for move in game.mainline_moves())
        if self._board is not None and (len(moves) < len(self._moves) or moves[:len(self._moves)] != self._moves):
            raise LichessError("The broadcast changed its previously reported move history.")
        self._metadata = {
            "game_id": self.game_id,
            "variant": {"key": "standard"},
            "initialFen": initial_fen,
            "players": {
                color: {"user": {"id": None, "name": game.headers.get(color.title())}}
                for color in ("white", "black")
            },
            "rated": False,
            "speed": "broadcast",
        }
        was_initialized = self._board is not None
        self._board = board
        output = []
        old_count = len(self._moves)
        for index, uci in enumerate(moves):
            if index < old_count:
                move = chess.Move.from_uci(uci)
                if move not in board.legal_moves:
                    raise LichessError("The broadcast PGN contains an illegal move.")
                board.push(move)
                continue
            move = chess.Move.from_uci(uci)
            if move not in board.legal_moves:
                raise LichessError("The broadcast PGN contains an illegal move.")
            board.push(move)
            output.append({
                **self._metadata,
                "fen": board.fen(),
                "turns": index + 1,
                "status": "started",
                "lm": uci,
                "_suppress_announcement": not was_initialized,
            })
        result = game.headers.get("Result", "*")
        status = "finished" if result in {"1-0", "0-1", "1/2-1/2"} else "started"
        if not output and (not self._moves or status != self._status):
            output.append({**self._metadata, "fen": board.fen(), "turns": len(moves), "status": status})
        if output and status == "finished":
            output[-1]["status"] = "finished"
            output[-1]["winner"] = "white" if result == "1-0" else "black" if result == "0-1" else None
        self._moves = moves
        self._status = status
        return tuple(output)


class BroadcastGameRecorder:
    """Retain a selected broadcast's latest complete PGN only after its result is final."""

    def __init__(self, game_id: str):
        if not _GAME_ID.fullmatch(game_id):
            raise LichessError("Invalid selected broadcast game ID.")
        self.game_id = game_id
        self._pgn: str | None = None

    def consume(self, game: chess.pgn.Game) -> bool:
        if not isinstance(game, chess.pgn.Game) or game.errors:
            raise LichessError("The broadcast supplied an invalid PGN; refusing to record it.")
        page = game.headers.get("GameURL", "")
        page_parts = [part for part in urlparse(page).path.split("/") if part] if page else []
        if not page_parts:
            raise LichessError("The broadcast PGN did not identify its game; refusing to record it.")
        if page_parts[-1] != self.game_id:
            return False
        if (game.headers.get("Variant") or "standard").casefold() not in {"standard", "chess"}:
            raise LichessError("Only standard chess broadcast games can be recorded.")
        if game.headers.get("Result") not in {"1-0", "0-1", "1/2-1/2"}:
            return True
        # Replay every move from the declared initial position before retaining a
        # terminal PGN. python-chess rejects illegal SAN while traversing it.
        try:
            board = game.board()
            if not board.is_valid():
                raise ValueError("invalid initial position")
            for move in game.mainline_moves():
                if move not in board.legal_moves:
                    raise ValueError("illegal move")
                board.push(move)
        except (ValueError, AssertionError) as exc:
            raise LichessError("The completed broadcast PGN contains an illegal position.") from exc
        exporter = chess.pgn.StringExporter(headers=True, variations=True, comments=True)
        self._pgn = game.accept(exporter)
        return True

    def pgn(self) -> str | None:
        return self._pgn


def game_status_announcement(status: object) -> str | None:
    """Format terminal Lichess status objects while suppressing start states."""
    if isinstance(status, dict):
        status_id = status.get("id")
        label = status.get("name") or status_id
    elif isinstance(status, str):
        status_id = label = status
    else:
        return None
    if not isinstance(status_id, str) or status_id.casefold() in {"created", "started", "playing"}:
        return None
    if not isinstance(label, str) or not label.strip():
        label = status_id
    return f"Lichess game status: {label.strip()}."


def stream_player_context(event: dict, username: str, token_username: str | None = None) -> dict[str, str | None | bool]:
    """Return player labels and detect the configured or authenticated account by user ID."""
    players = event.get("players") if isinstance(event, dict) else None
    result: dict[str, str | None | bool] = {
        "white": None, "black": None, "player_color": None, "is_account_player": None,
    }
    identities = {value.strip().casefold() for value in (username, token_username or "") if value.strip()}
    matches = []
    if not isinstance(players, dict):
        return result
    for color in ("white", "black"):
        player = players.get(color)
        user = player.get("user") if isinstance(player, dict) else None
        if not isinstance(user, dict):
            continue
        user_id = str(user.get("id") or "").strip()
        label = str(user.get("name") or user_id or "").strip()[:50]
        result[color] = label or None
        if user_id and user_id.casefold() in identities:
            matches.append(color)
    if len(matches) == 1:
        result["player_color"] = matches[0]
        result["is_account_player"] = True
    elif identities and all(
        isinstance((players.get(color) or {}).get("user"), dict)
        and (players[color]["user"].get("id") or "").strip()
        for color in ("white", "black")
    ):
        result["is_account_player"] = False
    return result


class OwnGameRecorder:
    """Build a PGN only for a configured user's fully verified standard game."""

    def __init__(self, username: str, game_id: str):
        self.username = username.strip().casefold()
        self.game_id = game_id
        self.game = None
        self.node = None
        self.board = None
        self.identity_seen = False
        self.rejected_start = False
        self.start_notice_sent = False
        self.terminal_seen = False
        self.finished = False

    def consume(self, event: dict, update: dict, previous_fen: str | None) -> None:
        players = event.get("players")
        if isinstance(players, dict) and self.username:
            names = []
            for color in ("white", "black"):
                player = players.get(color, {})
                user = player.get("user", {}) if isinstance(player, dict) else {}
                if isinstance(user, dict):
                    # The immutable account ID verifies ownership. Display names
                    # are not identity evidence and may collide with the username.
                    names.append(str(user.get("id") or "").casefold())
            self.identity_seen = self.identity_seen or self.username in names

        if update["fen"] and self.game is None and self.identity_seen and not self.rejected_start:
            initial_fen = event.get("initialFen") or chess.STARTING_FEN
            if (initial_fen == chess.STARTING_FEN and event.get("turns", 0) == 0
                    and update["fen"].split()[:4] == chess.STARTING_FEN.split()[:4]
                    and not update["san"]):
                self.game = chess.pgn.Game()
                self.game.headers["Event"] = "Lichess game"
                self.game.headers["Site"] = f"https://lichess.org/{self.game_id}"
                self.game.headers["GameId"] = self.game_id
                for color in ("white", "black"):
                    player = players.get(color, {}) if isinstance(players, dict) else {}
                    user = player.get("user", {}) if isinstance(player, dict) else {}
                    user_id = str(user.get("id") or "") if isinstance(user, dict) else ""
                    if self.username and user_id.casefold() == self.username:
                        label = user_id
                    else:
                        label = str((user.get("name") or user_id) if isinstance(user, dict) else "Unknown")
                    self.game.headers[color.title()] = label[:100]
                    rating = player.get("rating") if isinstance(player, dict) else None
                    if isinstance(rating, int) and not isinstance(rating, bool) and 0 < rating <= 4000:
                        self.game.headers[f"{color.title()}Elo"] = str(rating)
                clock = event.get("clock")
                if isinstance(clock, dict):
                    initial_ms, increment_ms = clock.get("initial"), clock.get("increment")
                    if (isinstance(initial_ms, int) and not isinstance(initial_ms, bool) and initial_ms >= 0
                            and isinstance(increment_ms, int) and not isinstance(increment_ms, bool) and increment_ms >= 0):
                        self.game.headers["TimeControl"] = f"{initial_ms // 1000}+{increment_ms // 1000}"
                speed = event.get("speed")
                if isinstance(speed, str) and speed.strip():
                    self.game.headers["LichessSpeed"] = speed[:40]
                if event.get("rated") is True:
                    self.game.headers["LichessRated"] = "true"
                elif event.get("rated") is False:
                    self.game.headers["LichessRated"] = "false"
                created = event.get("createdAt")
                if isinstance(created, (int, float)) and created > 0:
                    self.game.headers["Date"] = datetime.fromtimestamp(created / 1000, tz=timezone.utc).strftime("%Y.%m.%d")
                self.node = self.game
                self.board = chess.Board()
            else:
                self.rejected_start = True

        if self.game is not None and update["san"]:
            try:
                if self.board.fen().split()[:4] != previous_fen.split()[:4]:
                    raise ValueError("position mismatch")
                move = self.board.parse_uci(event["lm"])
                self.node = self.node.add_variation(move)
                self.board.push(move)
                if self.board.fen().split()[:4] != update["fen"].split()[:4]:
                    raise ValueError("result mismatch")
            except (ValueError, KeyError):
                self.game = self.node = self.board = None

        status = event.get("status")
        if game_status_announcement(status):
            self.terminal_seen = True
            self.finished = self.game is not None
            status_id = status.get("id") if isinstance(status, dict) else status
            winner = event.get("winner")
            result = "1-0" if winner == "white" else "0-1" if winner == "black" else "1/2-1/2" if status_id in {"draw", "stalemate"} else "*"
            if self.game is not None:
                self.game.headers["Result"] = result

    def pgn(self) -> str | None:
        if not self.game or not self.finished:
            return None
        exporter = chess.pgn.StringExporter(headers=True, variations=False, comments=False)
        return self.game.accept(exporter)


class LichessClient:
    MAX_HISTORY_GAMES = 5000
    MAX_EXPORT_BYTES = 50 * 1024 * 1024

    def __init__(self, token: str | None = None, timeout: float = 15.0):
        self.timeout = timeout
        self._opener = build_opener(_NoRedirect())
        self._stream_guard = threading.RLock()
        self._stream_response = None
        from . import __version__

        self._headers = {"User-Agent": f"Chess-Assistant/{__version__} (read-only game import)"}
        if token:
            self._headers["Authorization"] = f"Bearer {token}"

    def export_game(self, game_id_or_url: str) -> str:
        if "://" in game_id_or_url:
            parsed = urlparse(game_id_or_url)
            if "/broadcast/" in parsed.path:
                resolved_url = game_id_or_url
                try:
                    resource_id, game_id = broadcast_reference_from_url(game_id_or_url)
                except LichessError as direct_link_error:
                    # Lichess's share link can be a short tournament URL that
                    # redirects to its current round. Resolve that public page
                    # without forwarding the user's API token, then use the
                    # documented round PGN endpoint as usual.
                    resolved_url = self._resolve_broadcast_share_url(game_id_or_url)
                    if resolved_url == game_id_or_url:
                        raise direct_link_error
                    resource_id, game_id = broadcast_reference_from_url(resolved_url)
                path_parts = [part for part in urlparse(resolved_url).path.split("/") if part]
                if len(path_parts) == 3:
                    pgn = self.export_broadcast(resource_id)
                else:
                    pgn = self.export_broadcast_round(resource_id)
                return self._select_broadcast_game(pgn, game_id, round_id=resource_id if len(path_parts) == 5 else None) if game_id else pgn
            if parsed.path.startswith("/study/"):
                return self.export_study(game_id_or_url)
        game_id = _public_game_id(game_id_from_url(game_id_or_url)) if "://" in game_id_or_url else _public_game_id(game_id_or_url)
        return self._export_pgn(f"https://lichess.org/game/export/{game_id}", "game")

    def _resolve_broadcast_share_url(self, url: str) -> str:
        """Follow only HTTPS redirects that remain on Lichess, without auth headers."""
        parsed = urlparse(url)
        if (parsed.scheme != "https" or parsed.hostname not in {"lichess.org", "www.lichess.org"}
                or parsed.username or parsed.password or parsed.port):
            raise LichessError("Paste an HTTPS broadcast link copied from lichess.org.")
        request = Request(url, headers={"User-Agent": self._headers["User-Agent"], "Accept": "text/html"})
        try:
            opener = build_opener(_LichessOnlyRedirect())
            with _REQUEST_LOCK, opener.open(request, timeout=self.timeout) as response:
                resolved = response.geturl()
        except HTTPError as exc:
            if exc.code in {301, 302, 303, 307, 308}:
                raise LichessError(
                    "Lichess redirected this broadcast outside its HTTPS site; the redirect was refused."
                ) from exc
            raise LichessError(f"Lichess returned HTTP {exc.code} while resolving the broadcast link.") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise LichessError(f"The Lichess broadcast link could not be opened: {exc}") from exc
        resolved_parts = urlparse(resolved)
        if resolved_parts.scheme != "https" or resolved_parts.hostname not in {"lichess.org", "www.lichess.org"}:
            raise LichessError("Lichess resolved this broadcast to an unsupported destination.")
        return resolved

    def export_broadcast_round(self, round_id: str) -> str:
        """Export every game in a public Lichess broadcast round as PGN."""
        if not _GAME_ID.fullmatch(round_id):
            raise LichessError("Invalid Lichess broadcast round ID.")
        return self._export_pgn(f"https://lichess.org/api/broadcast/round/{round_id}.pgn", "broadcast round")

    def export_broadcast(self, broadcast_id: str) -> str:
        """Export every game from every round of a public Lichess broadcast."""
        if not _BROADCAST_ID.fullmatch(broadcast_id):
            raise LichessError("Invalid Lichess broadcast ID.")
        return self._export_pgn(f"https://lichess.org/api/broadcast/{broadcast_id}.pgn", "broadcast")

    @staticmethod
    def _select_broadcast_game(pgn: str, game_id: str, *, round_id: str | None = None) -> str:
        """Return only the uniquely matching game from broadcast PGN metadata."""
        stream = StringIO(pgn)
        matches = []
        while game := chess.pgn.read_game(stream):
            page = game.headers.get("GameURL", "")
            parts = [part for part in urlparse(page).path.split("/") if part]
            if not parts:
                continue
            page_game_id = parts[-1]
            page_round_id = parts[-2] if len(parts) >= 5 else None
            same_game = page_game_id == game_id or (
                len(page_game_id) >= 8 and len(game_id) >= 8
                and page_game_id[:8] == game_id[:8]
            )
            same_round = round_id is None or page_round_id == round_id
            if same_game and same_round:
                exporter = chess.pgn.StringExporter(headers=True, variations=True, comments=True)
                matches.append(game.accept(exporter))
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise LichessError("More than one broadcast game matched this ID. Paste the full game-specific URL.")
        raise LichessError("The broadcast PGN did not contain this game ID and round ID.")

    def export_study(self, study_url: str) -> str:
        """Export one Lichess study chapter or every chapter from a study URL."""
        study_id, chapter_id = study_reference_from_url(study_url)
        path = f"/api/study/{study_id}.pgn"
        if chapter_id:
            path = f"/api/study/{study_id}/{chapter_id}.pgn"
        return self._export_pgn(f"https://lichess.org{path}", "study")

    def _export_pgn(self, url: str, label: str) -> str:
        try:
            request = Request(url, headers={**self._headers, "Accept": "application/x-chess-pgn"})
            with _REQUEST_LOCK, self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read(self.MAX_EXPORT_BYTES + 1)
            if len(raw) > self.MAX_EXPORT_BYTES:
                raise LichessError(f"The exported {label} PGN exceeds the 50 MB import limit.")
            pgn = raw.decode("utf-8-sig")
        except HTTPError as exc:
            if exc.code == 429:
                raise LichessError("Lichess rate limit reached. Wait at least one minute before trying again.") from exc
            raise LichessError(f"Lichess returned HTTP {exc.code} while exporting the {label}.") from exc
        except (URLError, TimeoutError, OSError, UnicodeError) as exc:
            raise LichessError(f"Lichess {label} export could not be fetched: {exc}") from exc
        if "[Event" not in pgn:
            raise LichessError(f"Lichess returned content that does not look like a {label} PGN.")
        return pgn

    def export_user_games(self, username: str, max_games: int = 100) -> str:
        """Download a bounded PGN history via Lichess's documented user-games API."""
        name = username.strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{2,30}", name):
            raise LichessError("Enter a valid Lichess username before importing history.")
        if not 1 <= max_games <= self.MAX_HISTORY_GAMES:
            raise LichessError(f"Choose between 1 and {self.MAX_HISTORY_GAMES} games per history import.")
        query = urlencode({"max": max_games, "finished": "true", "moves": "true", "opening": "true"})
        url = f"https://lichess.org/api/games/user/{quote(name, safe='')}?{query}"
        try:
            request = Request(
                url,
                headers={**self._headers, "Accept": "application/x-chess-pgn"},
            )
            with _REQUEST_LOCK, self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read(self.MAX_EXPORT_BYTES + 1)
            if len(raw) > self.MAX_EXPORT_BYTES:
                raise LichessError("The game history exceeds the 50 MB import limit. Choose a smaller game limit.")
            pgn = raw.decode("utf-8-sig")
        except HTTPError as exc:
            if exc.code == 429:
                raise LichessError("Lichess rate limit reached. Wait at least one minute before trying again.") from exc
            raise LichessError(f"Lichess returned HTTP {exc.code} while exporting game history.") from exc
        except (URLError, TimeoutError, OSError, UnicodeError) as exc:
            raise LichessError(f"Lichess history could not be fetched: {exc}") from exc
        return pgn

    def get_ongoing_games(self, max_games: int = 10) -> tuple[dict, ...]:
        """Return validated active-game metadata for the authenticated account."""
        if not self._headers.get("Authorization"):
            raise LichessError("Detecting your active Lichess game requires a saved API token.")
        if not 1 <= max_games <= 50:
            raise LichessError("Choose between 1 and 50 active games to check.")
        url = f"https://lichess.org/api/account/playing?{urlencode({'nb': max_games})}"
        try:
            request = Request(url, headers={**self._headers, "Accept": "application/json"})
            with _REQUEST_LOCK, self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read(1_048_577)
            if len(raw) > 1_048_576:
                raise LichessError("Lichess returned an active-game list larger than the 1 MB limit.")
            payload = json.loads(raw.decode("utf-8"))
        except HTTPError as exc:
            if exc.code == 429:
                raise LichessError("Lichess rate limit reached. Wait at least one minute before trying again.") from exc
            if exc.code in {401, 403}:
                raise LichessError("Lichess rejected the saved API token while checking active games.") from exc
            raise LichessError(f"Lichess returned HTTP {exc.code} while checking active games.") from exc
        except (URLError, TimeoutError, OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise LichessError(f"Lichess active games could not be fetched: {exc}") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("nowPlaying"), list):
            raise LichessError("Lichess returned an invalid active-game response.")
        games = payload["nowPlaying"]
        if len(games) > max_games:
            raise LichessError("Lichess returned more active games than requested.")
        validated = []
        for game in games:
            if not isinstance(game, dict) or not isinstance(game.get("gameId"), str) or not _GAME_ID.fullmatch(game["gameId"]):
                raise LichessError("Lichess returned an active game with an invalid game ID.")
            if game.get("color") not in {"white", "black"} or not isinstance(game.get("fen"), str):
                raise LichessError("Lichess returned incomplete active-game position metadata.")
            try:
                board = chess.Board(game["fen"])
            except ValueError as exc:
                raise LichessError("Lichess returned an invalid position for an active game.") from exc
            if not board.is_valid():
                raise LichessError("Lichess returned an illegal position for an active game.")
            validated.append(dict(game))
        return tuple(validated)

    def get_account_username(self) -> str | None:
        """Return the authenticated token owner's canonical Lichess username."""
        if not self._headers.get("Authorization"):
            return None
        url = "https://lichess.org/api/account"
        try:
            request = Request(url, headers={**self._headers, "Accept": "application/json"})
            with _REQUEST_LOCK, self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read(1_048_577)
            if len(raw) > 1_048_576:
                raise LichessError("Lichess returned account data larger than the 1 MB limit.")
            payload = json.loads(raw.decode("utf-8"))
        except HTTPError as exc:
            if exc.code in {401, 403}:
                raise LichessError("Lichess rejected the saved API token while checking its account.") from exc
            raise LichessError(f"Lichess returned HTTP {exc.code} while checking the token account.") from exc
        except (URLError, TimeoutError, OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise LichessError(f"Lichess token account could not be checked: {exc}") from exc
        user = payload.get("username") if isinstance(payload, dict) else None
        if not isinstance(user, str) or not re.fullmatch(r"[A-Za-z0-9_-]{2,30}", user):
            raise LichessError("Lichess returned an invalid username for the saved API token.")
        return user

    def stream_game_events(self, game_id_or_url: str, stop_event: threading.Event):
        """Yield public Lichess NDJSON move events until stopped or the game ends.

        Lichess delays this public ongoing-game feed by three moves. The stream is
        read-only and this client never submits moves or requests engine analysis.
        """
        game_id = _public_game_id(game_id_from_url(game_id_or_url)) if "://" in game_id_or_url else _public_game_id(game_id_or_url)
        yield from self._stream_ndjson(
            f"https://lichess.org/api/stream/game/{game_id}", stop_event, "public game stream"
        )

    def stream_board_game_states(self, game_id_or_url: str, stop_event: threading.Event):
        """Yield authenticated real-time Board API events without submitting actions.

        Lichess requires the ``board:play`` scope for this stream. This client
        exposes only the GET stream endpoint; it has no move/chat/action methods.
        """
        game_id = _public_game_id(game_id_from_url(game_id_or_url)) if "://" in game_id_or_url else _public_game_id(game_id_or_url)
        if not self._headers.get("Authorization"):
            raise LichessError("Real-time Lichess position access requires a saved API token with the board:play scope.")
        yield from self._stream_ndjson(
            f"https://lichess.org/api/board/game/stream/{game_id}", stop_event, "real-time Board API stream",
            board_scope=True,
        )

    def stream_broadcast_games(self, round_id: str, stop_event: threading.Event):
        """Yield successive PGN snapshots from an authenticated live broadcast round."""
        if not _GAME_ID.fullmatch(round_id):
            raise LichessError("Invalid Lichess broadcast round ID.")
        if not self._headers.get("Authorization"):
            raise LichessError("Live broadcast access requires a Lichess token with the study:read scope.")
        url = f"https://lichess.org/api/stream/broadcast/round/{round_id}.pgn"
        request = Request(url, headers={**self._headers, "Accept": "application/x-chess-pgn"})
        lines: list[str] = []
        byte_count = 0

        def parse_buffer():
            text = "".join(lines)
            if not text.strip():
                return None
            game = chess.pgn.read_game(StringIO(text))
            if game is None or game.errors:
                raise LichessError("Lichess sent an invalid PGN update in its broadcast stream.")
            return game

        try:
            # Serialize only connection setup. Never keep the process-wide
            # request lock while waiting for a live stream's next event.
            with _REQUEST_LOCK:
                response = self._opener.open(request, timeout=self.timeout)
            with self._stream_guard:
                self._stream_response = response
            try:
                while not stop_event.is_set():
                    raw = response.readline(1_048_577)
                    if not raw:
                        if lines:
                            game = parse_buffer()
                            if game is not None:
                                yield game
                        return
                    if len(raw) > 1_048_576:
                        raise LichessError("Lichess sent an oversized line in the broadcast stream.")
                    try:
                        line = raw.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise LichessError("Lichess sent invalid UTF-8 in its broadcast stream.") from exc
                    starts_game = line.startswith("[Event ") and lines and any(
                        _PGN_RESULT.search(item.rstrip()) for item in reversed(lines) if item.strip()
                    )
                    if starts_game:
                        game = parse_buffer()
                        if game is not None:
                            yield game
                        lines = []
                        byte_count = 0
                    if not line.strip() and lines and any(
                        _PGN_RESULT.search(item.rstrip()) for item in reversed(lines) if item.strip()
                    ):
                        game = parse_buffer()
                        if game is not None:
                            yield game
                        lines = []
                        byte_count = 0
                        continue
                    lines.append(line)
                    byte_count += len(raw)
                    if byte_count > 5 * 1024 * 1024:
                        raise LichessError("Lichess sent a broadcast PGN update larger than 5 MB.")
            finally:
                response.close()
                with self._stream_guard:
                    if self._stream_response is response:
                        self._stream_response = None
        except HTTPError as exc:
            if exc.code in {401, 403}:
                raise LichessError(
                    "Lichess rejected the broadcast stream. Check that the saved API token has the study:read scope."
                ) from exc
            if exc.code == 429:
                raise LichessError("Lichess has too many game streams open from this network. Try again later.") from exc
            raise LichessError(f"Lichess returned HTTP {exc.code} while opening the live broadcast.") from exc
        except (URLError, TimeoutError, OSError) as exc:
            if not stop_event.is_set():
                raise LichessError(f"The Lichess broadcast stream ended with a network error: {exc}") from exc

    def _stream_ndjson(self, url: str, stop_event: threading.Event, label: str, *, board_scope: bool = False):
        request = Request(url, headers={**self._headers, "Accept": "application/x-ndjson"})
        try:
            with _REQUEST_LOCK:
                response = self._opener.open(request, timeout=self.timeout)
            with self._stream_guard:
                self._stream_response = response
            try:
                while not stop_event.is_set():
                    raw = response.readline(1_048_577)
                    if not raw:
                        return
                    if len(raw) > 1_048_576:
                        raise LichessError("Lichess sent a game-stream event larger than 1 MB.")
                    if not raw.strip():
                        continue
                    try:
                        event = json.loads(raw)
                    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                        raise LichessError("Lichess sent invalid JSON in the game stream.") from exc
                    if not isinstance(event, dict):
                        raise LichessError("Lichess sent an invalid game-stream event.")
                    yield event
            finally:
                response.close()
                with self._stream_guard:
                    if self._stream_response is response:
                        self._stream_response = None
        except HTTPError as exc:
            if board_scope and exc.code in {401, 403}:
                raise LichessError(
                    "Lichess rejected the real-time stream. Check that the saved API token has the board:play scope."
                ) from exc
            if exc.code == 429:
                raise LichessError("Lichess has too many game streams open from this network. Try again later.") from exc
            raise LichessError(f"Lichess returned HTTP {exc.code} while opening the {label}.") from exc
        except (URLError, TimeoutError, OSError) as exc:
            if not stop_event.is_set():
                raise LichessError(f"The Lichess {label} ended with a network error: {exc}") from exc

    def close_stream(self) -> None:
        """Close the current streamed response to interrupt a blocked read."""
        with self._stream_guard:
            response = self._stream_response
            self._stream_response = None
        if response is not None:
            response.close()

    def close(self) -> None:
        self.close_stream()

    def __enter__(self) -> LichessClient:  # noqa: PYI034 - Self is unavailable on Python 3.10.
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class _LichessOnlyRedirect(HTTPRedirectHandler):
    """Follow public Lichess page redirects without ever forwarding credentials."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urlparse(req.full_url)
        new = urlparse(newurl)
        if (old.scheme != "https" or old.hostname not in {"lichess.org", "www.lichess.org"}
                or new.scheme != "https" or new.hostname not in {"lichess.org", "www.lichess.org"}
                or req.get_method() != "GET"):
            return None
        return Request(newurl, headers={
            "User-Agent": req.get_header("User-agent") or "Chess-Assistant",
            "Accept": "text/html",
        })


class _NoRedirect(HTTPRedirectHandler):
    """Reject redirects so the bearer token can never be forwarded elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
