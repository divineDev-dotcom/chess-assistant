"""Validated Lichess study resources and accessible local chess-book extraction."""

from __future__ import annotations

import html
import json
import posixpath
import re
import time
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener
from xml.etree import ElementTree

import chess
import chess.pgn

from .lichess import _REQUEST_LOCK


class StudyResourceError(RuntimeError):
    """A remote study resource or local book could not be read safely."""


_RATE_LIMITED_UNTIL = 0.0


@dataclass(frozen=True)
class Puzzle:
    puzzle_id: str
    fen: str
    solution_san: tuple[str, ...]
    rating: int | None
    themes: tuple[str, ...]
    source_url: str


def _request_json(url: str, timeout: float = 12.0, token: str | None = None) -> dict:
    global _RATE_LIMITED_UNTIL
    with _REQUEST_LOCK:
        wait = _RATE_LIMITED_UNTIL - time.monotonic()
        if wait > 0:
            raise StudyResourceError(f"Lichess rate limit cooldown is active for about {int(wait) + 1} seconds.")
    headers = {"Accept": "application/json", "User-Agent": "Chess-Assistant/0.4"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, headers=headers)
    try:
        with _REQUEST_LOCK:
            wait = _RATE_LIMITED_UNTIL - time.monotonic()
            if wait > 0:
                raise StudyResourceError(f"Lichess rate limit cooldown is active for about {int(wait) + 1} seconds.")
            with build_opener().open(request, timeout=timeout) as response:
                if response.status != 200:
                    raise StudyResourceError(f"The study service returned HTTP {response.status}.")
                if response.headers.get_content_type() != "application/json":
                    raise StudyResourceError("The study service returned an unexpected response type.")
                raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise StudyResourceError("The study response exceeded the 2 MB safety limit.")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise StudyResourceError("The study service returned invalid data.")
        return data
    except HTTPError as exc:
        if exc.code == 429:
            with _REQUEST_LOCK:
                _RATE_LIMITED_UNTIL = time.monotonic() + 60
            raise StudyResourceError("Lichess rate limit reached. Wait one minute before retrying.") from exc
        if exc.code in {401, 403} and "explorer.lichess.org" in url:
            raise StudyResourceError(
                "Lichess requires an authorized API token for this Masters Explorer request. Configure your Lichess account token and retry."
            ) from exc
        raise StudyResourceError(f"Lichess returned HTTP {exc.code}.") from exc
    except (URLError, TimeoutError, OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise StudyResourceError(f"Could not fetch the study resource: {exc}") from exc


def fetch_puzzle(puzzle_id: str = "daily") -> Puzzle:
    """Fetch a daily or identified puzzle and verify every solution ply."""
    ident = puzzle_id.strip()
    if ident != "daily" and not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", ident):
        raise StudyResourceError("Enter 'daily' or a valid Lichess puzzle ID.")
    endpoint = "https://lichess.org/api/puzzle/daily" if ident == "daily" else f"https://lichess.org/api/puzzle/{ident}"
    data = _request_json(endpoint)
    puzzle = data.get("puzzle") or {}
    game = data.get("game") or {}
    fen = puzzle.get("fen")
    moves = puzzle.get("solution")
    if not isinstance(fen, str) or not isinstance(moves, list) or len(moves) < 2:
        raise StudyResourceError("Lichess did not provide a complete puzzle position and solution.")
    try:
        board = chess.Board(fen)
        if not board.is_valid():
            raise ValueError("invalid position")
        # Lichess supplies the FEN before the opponent's setup move. The first
        # UCI move applies that move; the position shown to the learner and the
        # answer line begin after it.
        setup_move = chess.Move.from_uci(moves[0])
        if setup_move not in board.legal_moves:
            raise ValueError("illegal puzzle setup move")
        board.push(setup_move)
        if not board.is_valid():
            raise ValueError("invalid puzzle position after setup move")
        puzzle_fen = board.fen()
        san = []
        for uci in moves[1:]:
            move = chess.Move.from_uci(uci)
            if move not in board.legal_moves:
                raise ValueError("illegal solution move")
            san.append(board.san(move))
            board.push(move)
    except (ValueError, TypeError) as exc:
        raise StudyResourceError("The puzzle has an invalid FEN or illegal solution line.") from exc
    source_id = puzzle.get("id") or (ident if ident != "daily" else "daily")
    rating = puzzle.get("rating")
    if rating is not None:
        try:
            rating = int(rating)
            if not 0 <= rating <= 5000:
                rating = None
        except (TypeError, ValueError):
            rating = None
    return Puzzle(str(source_id), puzzle_fen, tuple(san), rating,
                  tuple(str(x) for x in puzzle.get("themes", ())),
                  str(game.get("url") or f"https://lichess.org/training/{source_id}"))


def fetch_masters_position(fen: str, *, limit: int = 12, timeout: float = 12.0,
                           token: str | None = None) -> dict:
    """Query the official Masters Opening Explorer for one legal position."""
    try:
        board = chess.Board(fen)
        if not board.is_valid():
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise StudyResourceError("Enter a legal standard-chess FEN.") from exc
    if not 1 <= limit <= 20:
        raise StudyResourceError("The move list limit must be between 1 and 20.")
    query = urlencode({"fen": board.fen(en_passant="legal"), "moves": limit, "topGames": 5, "recentGames": 0})
    data = _request_json(f"https://explorer.lichess.org/masters?{query}", timeout, token)
    rows = data.get("moves", [])
    if not isinstance(rows, list):
        raise StudyResourceError("The Masters Explorer returned an invalid move list.")
    legal = []
    for row in rows[:limit]:
        try:
            move = chess.Move.from_uci(row["uci"])
            if move not in board.legal_moves:
                continue
            legal.append({"san": board.san(move), "uci": move.uci(), "white": int(row.get("white", 0)),
                          "draws": int(row.get("draws", 0)), "black": int(row.get("black", 0)),
                          "average_rating": row.get("averageRating")})
        except (KeyError, TypeError, ValueError):
            continue
    return {"fen": board.fen(), "opening": data.get("opening") or {}, "moves": legal,
            "white": int(data.get("white", 0)), "draws": int(data.get("draws", 0)),
            "black": int(data.get("black", 0)), "recent_games": data.get("topGames", [])}


@dataclass(frozen=True)
class BookContent:
    title: str
    text: str
    positions: tuple[tuple[str, str], ...]
    lines: tuple[tuple[str, str], ...] = ()


class _AccessibleBookHTMLParser(HTMLParser):
    """Extract HTML reading text, block boundaries, and image descriptions."""

    _BLOCKS = {"address", "article", "blockquote", "br", "dd", "div", "dt", "h1", "h2",
               "h3", "h4", "h5", "h6", "li", "p", "pre", "section", "tr"}
    _IGNORED = {"head", "script", "style", "svg"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._ignored_stack: list[str] = []

    def handle_starttag(self, tag, attrs):
        tag = tag.casefold()
        if tag in self._IGNORED:
            self._ignored_stack.append(tag)
            return
        if self._ignored_stack:
            return
        attributes = {key.casefold(): value for key, value in attrs if key}
        if tag == "img":
            alt = attributes.get("alt") or attributes.get("aria-label")
            if alt:
                self.parts.append(f" Diagram: {alt} ")
        if tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.casefold()
        if self._ignored_stack:
            if tag == self._ignored_stack[-1]:
                self._ignored_stack.pop()
            return
        if tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._ignored_stack:
            self.parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self.parts)
        blocks = [re.sub(r"\s+", " ", part).strip() for part in re.split(r"\n+", raw)]
        return "\n\n".join(part for part in blocks if part)


_FIGURINE_PIECES = str.maketrans({
    "♔": "K", "♚": "K", "♕": "Q", "♛": "Q", "♖": "R", "♜": "R",
    "♗": "B", "♝": "B", "♘": "N", "♞": "N", "♙": "", "♟": "",
    "×": "x", "–": "-", "—": "-", "½": "1/2",
})


def _line_game_from_notation(paragraph: str, label: str):
    """Parse a legal mainline from a move-numbered book paragraph, including figurines."""
    paragraph = paragraph.translate(_FIGURINE_PIECES)
    paragraph = re.sub(r"\{[^}]*\}|\([^)]*\)", " ", paragraph)
    fen_match = re.search(r'\[FEN\s+"([^"]+)"\]', paragraph, re.IGNORECASE)
    initial_board = chess.Board()
    move_search_start = 0
    minimum_plies = 2
    if fen_match:
        try:
            initial_board = chess.Board(fen_match.group(1))
            if not initial_board.is_valid():
                return None
        except (ValueError, TypeError):
            return None
        move_search_start = fen_match.end()
        minimum_plies = 1
    start_pattern = r"(?<![\w])\d+\.(?:\.\.)?" if fen_match else r"(?<![\w])1\.(?:\.\.)?"
    start = re.search(start_pattern, paragraph[move_search_start:])
    if not start:
        return None
    line_start = move_search_start + start.start()
    game = chess.pgn.Game()
    game.headers["Event"] = f"Book line: {label[:180]}"
    board = initial_board.copy(stack=False)
    if fen_match:
        game.setup(board)
    node = game
    parsed_plies = 0
    for token in paragraph[line_start:].split():
        if token.startswith("$") or token in {"...", "e.p.", "ep"}:
            continue
        if token in {"1-0", "0-1", "1/2-1/2", "½-½", "*"}:
            break
        # SAN often follows a move number without whitespace: 1.e4 or 14...Nf6.
        numbered = re.match(r"^\d+\.(?:\.\.)?(.*)$", token)
        if numbered:
            token = numbered.group(1)
            if not token:
                continue
        token = token.strip(" \t,;:").rstrip(".,;:")
        token = re.sub(r"[!?]+$", "", token)
        token = token.rstrip("+#†‡")
        token = token.replace("0-0-0", "O-O-O").replace("0-0", "O-O")
        if not token or token in {"...", "e.p."}:
            continue
        try:
            move = board.parse_san(token)
        except ValueError:
            break
        node = node.add_variation(move)
        board.push(move)
        parsed_plies += 1
        if parsed_plies >= 160:
            break
    if parsed_plies < minimum_plies:
        return None
    game.headers["Result"] = "*"
    pgn = game.accept(chess.pgn.StringExporter(headers=True, variations=True, comments=True))
    return game, pgn


def _book_line_positions(game, label: str, positions: list[tuple[str, str]], *, maximum: int = 500):
    board = game.board()
    for node in game.mainline():
        move_number, moving_color = board.fullmove_number, board.turn
        san = board.san(node.move)
        board.push(node.move)
        if len(positions) >= maximum:
            return
        notation = f"{move_number}{'.' if moving_color else '...'}{san}"
        positions.append((f"{label} — after {notation}", board.fen()))


def read_chess_book(path: str | Path, *, max_bytes: int = 30 * 1024 * 1024) -> BookContent:
    """Extract accessible text, diagram descriptions, and playable PGN/FEN from EPUB/TXT/HTML/PGN."""
    source = Path(path)
    if source.stat().st_size > max_bytes:
        raise StudyResourceError("The selected book exceeds the 30 MB import limit.")
    suffix = source.suffix.casefold()
    positions: list[tuple[str, str]] = []
    chunks: list[str] = []
    game_lines: list[tuple[str, str]] = []
    if suffix == ".epub":
        try:
            with zipfile.ZipFile(source) as book:
                info = book.infolist()
                if sum(item.file_size for item in info) > 150_000_000:
                    raise StudyResourceError("The EPUB expands beyond the 150 MB safety limit.")
                names = [n for n in book.namelist() if n.casefold().endswith((".xhtml", ".html", ".htm"))
                         and book.getinfo(n).file_size <= 5_000_000]
                if len(names) > 2000:
                    raise StudyResourceError("The EPUB contains too many document sections.")
                # Follow the EPUB reading order when its package metadata is valid.
                try:
                    container = ElementTree.fromstring(book.read("META-INF/container.xml"))
                    opf_path = next(item.attrib["full-path"] for item in container.iter()
                                    if item.tag.rsplit("}", 1)[-1] == "rootfile")
                    opf = ElementTree.fromstring(book.read(opf_path))
                    manifest = {item.attrib["id"]: posixpath.normpath(
                        posixpath.join(posixpath.dirname(opf_path), item.attrib["href"]))
                                for item in opf.iter() if item.tag.rsplit("}", 1)[-1] == "item"}
                    ordered = [manifest[item.attrib["idref"]] for item in opf.iter()
                               if item.tag.rsplit("}", 1)[-1] == "itemref"
                               and item.attrib.get("idref") in manifest]
                    if ordered:
                        names = [name for name in ordered if name in names]
                except (KeyError, StopIteration, ElementTree.ParseError):
                    pass

                block_elements = {"address", "article", "blockquote", "br", "dd", "div", "dt", "h1", "h2",
                                  "h3", "h4", "h5", "h6", "li", "p", "pre", "section", "tr"}

                def append_markup(node):
                    local = node.tag.rsplit("}", 1)[-1].casefold()
                    if local in {"script", "style", "svg", "head"}:
                        return
                    if node.text:
                        chunks.append(node.text)
                    for child in node:
                        child_local = child.tag.rsplit("}", 1)[-1].casefold()
                        if child_local == "img":
                            alt = child.attrib.get("alt") or child.attrib.get("aria-label")
                            if alt:
                                chunks.append(f" Diagram: {html.unescape(alt)} ")
                        else:
                            append_markup(child)
                        if child.tail:
                            chunks.append(child.tail)
                    if local in block_elements:
                        chunks.append("\n")

                for name in names:
                    raw = book.read(name)
                    root = ElementTree.fromstring(raw)
                    append_markup(root)
        except (OSError, zipfile.BadZipFile, ElementTree.ParseError) as exc:
            raise StudyResourceError(f"Could not parse the EPUB book: {exc}") from exc
        body = "\n".join(chunks)
    else:
        try:
            body = source.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise StudyResourceError(f"Could not read this book as UTF-8 text: {exc}") from exc
        if suffix == ".pgn":
            from io import StringIO
            stream = StringIO(body)
            games = []
            game_count = 0
            while game := chess.pgn.read_game(stream):
                game_count += 1
                if game_count > 10_000:
                    raise StudyResourceError("The chess book contains more than 10,000 PGN games.")
                if game.errors:
                    raise StudyResourceError(f"Invalid PGN in book game {game_count}: {game.errors[0]}")
                exporter = chess.pgn.StringExporter(headers=True, variations=True, comments=True)
                exported = game.accept(exporter)
                games.append(exported)
                event = game.headers.get("Event", f"Game {game_count}")
                game_lines.append((str(event), exported))
                board = game.board()
                for ply, node in enumerate(game.mainline(), 1):
                    board.push(node.move)
                    if node.comment:
                        chunks.append(node.comment)
                    if len(positions) < 500:
                        positions.append((f"{game.headers.get('Event', 'Untitled')} — after move {ply}", board.fen()))
            body = "\n\n".join(games)
    if suffix in {".html", ".htm"}:
        parser = _AccessibleBookHTMLParser()
        try:
            parser.feed(body)
            parser.close()
        except (ValueError, AssertionError) as exc:
            raise StudyResourceError(f"Could not parse the HTML book: {exc}") from exc
        body = parser.get_text()
    if suffix != ".pgn":
        seen_lines = set()
        for paragraph_number, paragraph in enumerate(re.split(r"(?:\r?\n\s*){2,}", body), 1):
            parsed_line = _line_game_from_notation(paragraph, f"{source.stem}, line {paragraph_number}")
            if parsed_line is None:
                continue
            game, pgn = parsed_line
            sans = tuple(node.san() for node in game.mainline())
            if sans in seen_lines:
                continue
            seen_lines.add(sans)
            label = game.headers["Event"]
            game_lines.append((label, pgn))
            _book_line_positions(game, label, positions)
    for match in re.finditer(r"(?<!\S)(?:[rnbqkpRNBQKP1-8/]{40,80})\s+[wb]\s+[-KQkq]{1,4}\s+(?:-|[a-h][36])\s+\d+\s+\d+", body):
        fen = match.group(0)
        try:
            board = chess.Board(fen)
            if board.is_valid():
                positions.append((f"Position {len(positions) + 1}", board.fen()))
        except ValueError:
            pass
    return BookContent(source.stem, body[:2_000_000], tuple(positions[:500]), tuple(game_lines[:500]))
