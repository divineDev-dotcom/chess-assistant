"""Transactional SQLite persistence for games, moves, positions, and settings."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import tempfile
import threading
from collections.abc import Callable
from datetime import date
from functools import wraps
from pathlib import Path
from typing import Any, TypeVar

import chess

from .chess_data import ParsedGame

SCHEMA_VERSION = 7
STANDARD_FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
_T = TypeVar("_T")


def _database_locked(method: Callable[..., _T]) -> Callable[..., _T]:
    @wraps(method)
    def wrapped(self: GameDatabase, *args: Any, **kwargs: Any) -> _T:
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapped


class GameDatabase:
    def __init__(self, path: str | Path):
        self._lock = threading.RLock()
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Background engine, AI, Lichess, and UIA workers share this repository.
        self.connection = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA journal_mode = WAL")
        self._migrate()

    @_database_locked
    def _migrate(self) -> None:
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(f"Database schema {version} is newer than supported schema {SCHEMA_VERSION}.")
        if version == 0:
            self.connection.executescript("""BEGIN IMMEDIATE;
                    CREATE TABLE games (
                        id INTEGER PRIMARY KEY,
                        game_key TEXT NOT NULL UNIQUE,
                        game_id TEXT,
                        game_url TEXT,
                        white TEXT,
                        black TEXT,
                        white_elo INTEGER,
                        black_elo INTEGER,
                        date TEXT,
                        result TEXT NOT NULL DEFAULT '*',
                        time_control TEXT,
                        opening TEXT,
                        eco TEXT,
                        pgn TEXT NOT NULL,
                        initial_fen TEXT NOT NULL,
                        final_fen TEXT NOT NULL,
                        move_count INTEGER NOT NULL,
                        recording_source TEXT NOT NULL,
                        imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        analysis_status TEXT NOT NULL DEFAULT 'not_analyzed'
                    );
                    CREATE INDEX games_players_idx ON games(white, black);
                    CREATE INDEX games_date_idx ON games(date);
                    CREATE INDEX games_opening_idx ON games(eco, opening);
                    CREATE TABLE moves (
                        game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                        ply INTEGER NOT NULL,
                        san TEXT NOT NULL,
                        fen TEXT NOT NULL,
                        PRIMARY KEY(game_id, ply)
                    );
                    CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE analysis (
                        id INTEGER PRIMARY KEY,
                        game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                        ply INTEGER NOT NULL,
                        depth INTEGER,
                        score_cp INTEGER,
                        mate_plies INTEGER,
                        best_move TEXT,
                        principal_variation TEXT,
                        UNIQUE(game_id, ply, depth)
                    );
                    CREATE TABLE annotations (
                        id INTEGER PRIMARY KEY,
                        game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                        ply INTEGER NOT NULL,
                        author TEXT NOT NULL,
                        body TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                    PRAGMA user_version = 2;
                    COMMIT;
                """)
            version = 2
        elif version == 1:
            with self.connection:
                self.connection.execute(f"ALTER TABLE games ADD COLUMN initial_fen TEXT NOT NULL DEFAULT '{STANDARD_FEN}'")
                self.connection.execute("PRAGMA user_version = 2")
            version = 2
        if version == 2:
            self.connection.executescript("""BEGIN IMMEDIATE;
                CREATE TABLE analysis_candidates (
                    id INTEGER PRIMARY KEY,
                    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                    ply INTEGER NOT NULL,
                    depth INTEGER NOT NULL,
                    rank INTEGER NOT NULL,
                    score_cp INTEGER,
                    mate_plies INTEGER,
                    san TEXT NOT NULL,
                    principal_variation TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(game_id, ply, depth, rank)
                );
                CREATE TABLE coaching_sessions (
                    id INTEGER PRIMARY KEY,
                    game_id INTEGER REFERENCES games(id) ON DELETE SET NULL,
                    ply INTEGER,
                    question TEXT NOT NULL,
                    answer TEXT NOT NULL,
                    context_json TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX coaching_sessions_game_idx ON coaching_sessions(game_id, created_at);
                PRAGMA user_version = 3;
                COMMIT;
            """)
            version = 3
        if version == 3:
            self.connection.executescript("""BEGIN IMMEDIATE;
                CREATE TABLE move_reviews (
                    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                    ply INTEGER NOT NULL,
                    depth INTEGER NOT NULL,
                    san TEXT NOT NULL,
                    mover TEXT NOT NULL,
                    best_move TEXT NOT NULL,
                    score_before TEXT NOT NULL,
                    score_after TEXT NOT NULL,
                    loss_cp INTEGER,
                    classification TEXT NOT NULL,
                    principal_variation TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(game_id, ply, depth)
                );
                PRAGMA user_version = 4;
                COMMIT;
            """)
            version = 4
        if version == 4:
            self.connection.executescript("""BEGIN IMMEDIATE;
                CREATE TABLE recording_sessions (
                    id INTEGER PRIMARY KEY,
                    white TEXT NOT NULL,
                    black TEXT NOT NULL,
                    game_date TEXT NOT NULL,
                    initial_fen TEXT NOT NULL,
                    current_fen TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('recording', 'paused', 'completed')),
                    result TEXT NOT NULL DEFAULT '*',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE recording_moves (
                    session_id INTEGER NOT NULL REFERENCES recording_sessions(id) ON DELETE CASCADE,
                    ply INTEGER NOT NULL,
                    san TEXT NOT NULL,
                    fen TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(session_id, ply)
                );
                PRAGMA user_version = 5;
                COMMIT;
            """)
            version = 5
        if version == 5:
            self.connection.executescript("""BEGIN IMMEDIATE;
                CREATE TABLE repertoire_entries (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    eco TEXT,
                    color TEXT NOT NULL CHECK(color IN ('white', 'black')),
                    moves_san TEXT NOT NULL,
                    source_game_id INTEGER REFERENCES games(id) ON DELETE SET NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX repertoire_name_idx ON repertoire_entries(name COLLATE NOCASE, color);
                PRAGMA user_version = 6;
                COMMIT;
            """)
            version = 6
        if version == 6:
            self.connection.executescript("""BEGIN IMMEDIATE;
                ALTER TABLE analysis_candidates ADD COLUMN perspective TEXT NOT NULL DEFAULT 'unknown'
                    CHECK(perspective IN ('white', 'black', 'unknown'));
                CREATE INDEX analysis_candidates_position_idx
                    ON analysis_candidates(game_id, ply, perspective, depth DESC, rank ASC);
                PRAGMA user_version = 7;
                COMMIT;
            """)

    @staticmethod
    def _int_or_none(value: str | None) -> int | None:
        try:
            return int(value) if value else None
        except ValueError:
            return None

    @_database_locked
    def import_game(self, game: ParsedGame, source: str = "pgn", game_url: str | None = None) -> int:
        with self.connection:
            return self._import_game_in_transaction(game, source, game_url)

    @_database_locked
    def import_games_batch(self, games: list[ParsedGame], source: str = "pgn") -> int:
        """Persist one bounded PGN batch in a single SQLite transaction."""
        if not games:
            return 0
        with self.connection:
            for game in games:
                self._import_game_in_transaction(game, source, None)
        return len(games)

    def _import_game_in_transaction(self, game: ParsedGame, source: str, game_url: str | None) -> int:
        h = game.headers
        remote_id = h.get("GameId", "") or h.get("LichessURL", "")
        if not remote_id and h.get("Site", "").startswith("https://lichess.org/"):
            remote_id = h["Site"].split("lichess.org/", 1)[1].split("/", 1)[0]
        if not remote_id and game_url and "lichess.org/" in game_url:
            candidates = re.findall(r"(?<![A-Za-z0-9])[A-Za-z0-9]{8}(?:[A-Za-z0-9]{4})?(?![A-Za-z0-9])", game_url)
            if candidates:
                remote_id = candidates[-1][:8]
        identity = f"remote:{remote_id}" if remote_id else f"sha256:{hashlib.sha256(game.pgn.encode('utf-8')).hexdigest()}"
        cur = self.connection.execute("""
                INSERT INTO games(game_key, game_id, game_url, white, black, white_elo, black_elo,
                    date, result, time_control, opening, eco, pgn, initial_fen, final_fen, move_count, recording_source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(game_key) DO UPDATE SET
                    game_url=COALESCE(excluded.game_url, games.game_url),
                    pgn=excluded.pgn, initial_fen=excluded.initial_fen, final_fen=excluded.final_fen, move_count=excluded.move_count,
                    result=CASE WHEN excluded.result='*' THEN games.result ELSE excluded.result END
                RETURNING id
            """, (identity, remote_id or None, game_url, h.get("White"), h.get("Black"),
                  self._int_or_none(h.get("WhiteElo")), self._int_or_none(h.get("BlackElo")),
                  h.get("Date"), h.get("Result", "*"), h.get("TimeControl"), h.get("Opening"),
                  h.get("ECO"), game.pgn, game.positions[0], game.final_fen, game.move_count, source))
        game_id = int(cur.fetchone()[0])
        self.connection.execute("DELETE FROM moves WHERE game_id=?", (game_id,))
        self.connection.executemany("INSERT INTO moves(game_id, ply, san, fen) VALUES (?, ?, ?, ?)",
            ((game_id, ply, game.sans[ply - 1], fen) for ply, fen in enumerate(game.positions[1:], 1)))
        return game_id

    @_database_locked
    def search_games(
        self,
        query: str = "",
        limit: int = 200,
        *,
        offset: int = 0,
        result: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        min_rating: int | None = None,
        max_rating: int | None = None,
        time_control: str | None = None,
        player_color: str | None = None,
        sort_by: str = "date_desc",
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 2000:
            raise ValueError("Search result limit must be between 1 and 2000.")
        if not isinstance(offset, int) or offset < 0:
            raise ValueError("Search offset must be a non-negative integer.")
        if result not in {None, "1-0", "0-1", "1/2-1/2", "*"}:
            raise ValueError("Choose a valid chess game result filter.")
        if player_color not in {None, "white", "black"}:
            raise ValueError("Choose white or black for the player-color filter.")
        sort_sql = {
            "date_desc": "date DESC, id DESC",
            "date_asc": "date ASC, id ASC",
            "white": "white COLLATE NOCASE ASC, date DESC, id DESC",
            "black": "black COLLATE NOCASE ASC, date DESC, id DESC",
            "rating_desc": "MAX(COALESCE(white_elo, 0), COALESCE(black_elo, 0)) DESC, date DESC, id DESC",
            "result": "result ASC, date DESC, id DESC",
            "opening": "opening COLLATE NOCASE ASC, date DESC, id DESC",
        }
        if sort_by not in sort_sql:
            raise ValueError("Choose a supported game-library sort order.")

        def normalize_date(value: str | None) -> str | None:
            if value is None or not value.strip():
                return None
            try:
                return date.fromisoformat(value.strip().replace(".", "-")).isoformat()
            except ValueError as exc:
                raise ValueError("Enter dates as YYYY-MM-DD or YYYY.MM.DD.") from exc

        date_from, date_to = normalize_date(date_from), normalize_date(date_to)
        if date_from and date_to and date_from > date_to:
            raise ValueError("Start date must be on or before end date.")
        for name, rating in (("Minimum", min_rating), ("Maximum", max_rating)):
            if rating is not None and not 0 <= int(rating) <= 4000:
                raise ValueError(f"{name} rating must be between 0 and 4000.")
        if min_rating is not None and max_rating is not None and min_rating > max_rating:
            raise ValueError("Minimum rating must not exceed maximum rating.")

        clauses = []
        parameters: list[Any] = []
        term = query.strip()
        if term:
            clauses.append("(white LIKE ? OR black LIKE ? OR opening LIKE ? OR eco LIKE ?)")
            parameters.extend([f"%{term}%"] * 4)
        if result is not None:
            clauses.append("result=?")
            parameters.append(result)
        if time_control and time_control.strip():
            clauses.append("time_control LIKE ? ESCAPE '\\'")
            escaped_time_control = time_control.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            parameters.append(f"%{escaped_time_control}%")
        if player_color is not None:
            username = (self.get_setting("lichess.username", "divine-9552") or "").strip()
            if not username:
                raise ValueError("Set a Lichess username to filter games by your color.")
            column = "white" if player_color == "white" else "black"
            clauses.append(f"lower({column})=lower(?)")
            parameters.append(username)
        if date_from:
            clauses.append("date(replace(date, '.', '-'))>=?")
            parameters.append(date_from)
        if date_to:
            clauses.append("date(replace(date, '.', '-'))<=?")
            parameters.append(date_to)
        if min_rating is not None and max_rating is not None:
            clauses.append("((white_elo BETWEEN ? AND ?) OR (black_elo BETWEEN ? AND ?))")
            parameters.extend([min_rating, max_rating, min_rating, max_rating])
        elif min_rating is not None:
            clauses.append("(white_elo>=? OR black_elo>=?)")
            parameters.extend([min_rating, min_rating])
        elif max_rating is not None:
            clauses.append("((white_elo BETWEEN 0 AND ?) OR (black_elo BETWEEN 0 AND ?))")
            parameters.extend([max_rating, max_rating])
        where = " AND ".join(clauses) if clauses else "1=1"
        parameters.extend((limit, offset))
        rows = self.connection.execute(f"""
            SELECT id, white, black, white_elo, black_elo, date, result, opening, eco, move_count, recording_source
            FROM games WHERE {where}
            ORDER BY {sort_sql[sort_by]} LIMIT ? OFFSET ?
        """, parameters).fetchall()
        return [dict(row) for row in rows]

    @_database_locked
    def get_game_pgn(self, game_id: int) -> str:
        row = self.connection.execute("SELECT pgn FROM games WHERE id=?", (game_id,)).fetchone()
        if row is None:
            raise KeyError(f"No saved game has ID {game_id}.")
        return row["pgn"]

    @_database_locked
    def update_game_pgn(self, game_id: int, pgn: str) -> None:
        """Update a game's PGN tree without changing its imported main-line index."""
        if not pgn.strip():
            raise ValueError("PGN cannot be empty.")
        with self.connection:
            cursor = self.connection.execute("UPDATE games SET pgn=? WHERE id=?", (pgn, game_id))
        if cursor.rowcount != 1:
            raise KeyError(f"No saved game has ID {game_id}.")

    @_database_locked
    def get_games_pgn(self, game_ids: list[int]) -> str:
        unique_ids = list(dict.fromkeys(int(game_id) for game_id in game_ids))
        if not unique_ids:
            raise ValueError("Select at least one game to export.")
        placeholders = ",".join("?" for _ in unique_ids)
        rows = self.connection.execute(
            f"SELECT id, pgn FROM games WHERE id IN ({placeholders})", unique_ids
        ).fetchall()
        by_id = {row["id"]: row["pgn"] for row in rows}
        missing = [game_id for game_id in unique_ids if game_id not in by_id]
        if missing:
            raise KeyError(f"No saved game has ID {missing[0]}.")
        return "\n\n".join(by_id[game_id].rstrip() for game_id in unique_ids) + "\n"

    @_database_locked
    def get_game(self, game_id: int) -> dict[str, Any] | None:
        row = self.connection.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
        return dict(row) if row else None

    @_database_locked
    def get_game_moves(self, game_id: int) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT ply, san, fen FROM moves WHERE game_id=? ORDER BY ply", (game_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    @_database_locked
    def get_delete_details(self, game_id: int) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT white, black, date FROM games WHERE id=?", (game_id,)
        ).fetchone()
        return dict(row) if row else None

    @_database_locked
    def delete_game(self, game_id: int) -> bool:
        with self.connection:
            cursor = self.connection.execute("DELETE FROM games WHERE id=?", (game_id,))
        return cursor.rowcount == 1

    @_database_locked
    def delete_games(self, game_ids: list[int]) -> int:
        unique_ids = list(dict.fromkeys(int(game_id) for game_id in game_ids))
        if not unique_ids:
            return 0
        placeholders = ",".join("?" for _ in unique_ids)
        with self.connection:
            cursor = self.connection.execute(f"DELETE FROM games WHERE id IN ({placeholders})", unique_ids)
        return cursor.rowcount

    @_database_locked
    def backup_to(self, destination: str | Path) -> None:
        target = Path(destination)
        if target.resolve() == self.path.resolve():
            raise ValueError("Choose a different file for the backup.")
        target.parent.mkdir(parents=True, exist_ok=True)
        backup = sqlite3.connect(target)
        try:
            self.connection.backup(backup)
        finally:
            backup.close()

    @_database_locked
    def restore_from(self, source_path: str | Path) -> None:
        """Validate, migrate, then restore a SQLite backup into the open library."""
        source = Path(source_path).resolve()
        if source == self.path.resolve():
            raise ValueError("Choose a backup file different from the open game library.")
        if not source.is_file():
            raise FileNotFoundError(source)
        source_uri = f"{source.as_uri()}?mode=ro"
        with tempfile.TemporaryDirectory(prefix="chess-assistant-restore-", dir=self.path.parent) as staging_dir:
            staging_path = Path(staging_dir) / "validated.sqlite3"
            try:
                incoming = sqlite3.connect(source_uri, uri=True, timeout=15)
                try:
                    integrity = incoming.execute("PRAGMA integrity_check").fetchone()[0]
                    if integrity != "ok":
                        raise ValueError(f"The selected backup failed SQLite integrity validation: {integrity}")
                    version = int(incoming.execute("PRAGMA user_version").fetchone()[0])
                    if version < 1 or version > SCHEMA_VERSION:
                        raise ValueError(f"Backup schema {version} is not supported (expected 1 through {SCHEMA_VERSION}).")
                    tables = {row[0] for row in incoming.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if not {"games", "moves", "settings"}.issubset(tables):
                        raise ValueError("The selected file is not a recognized chess library backup.")
                    staging = sqlite3.connect(staging_path, timeout=15)
                    try:
                        incoming.backup(staging)
                    finally:
                        staging.close()
                finally:
                    incoming.close()
            except sqlite3.DatabaseError as exc:
                raise ValueError("The selected file is not a readable SQLite game library backup.") from exc

            try:
                staged_database = GameDatabase(staging_path)
            except sqlite3.DatabaseError as exc:
                raise ValueError("The selected backup could not be migrated safely.") from exc
            try:
                staged_database._validate_restorable_schema()
                rollback_path = Path(staging_dir) / "previous-library.sqlite3"
                rollback = sqlite3.connect(rollback_path, timeout=15)
                try:
                    self.connection.backup(rollback)
                finally:
                    rollback.close()
                try:
                    staged_database.connection.backup(self.connection)
                except sqlite3.DatabaseError as exc:
                    previous = sqlite3.connect(rollback_path, timeout=15)
                    try:
                        previous.backup(self.connection)
                    finally:
                        previous.close()
                    raise ValueError("Restore failed while replacing the library; the previous library was recovered.") from exc
            finally:
                staged_database.close()

    @_database_locked
    def _validate_restorable_schema(self) -> None:
        integrity = self.connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise ValueError(f"The selected backup failed validation after migration: {integrity}")
        foreign_key_errors = self.connection.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_key_errors:
            raise ValueError("The selected backup contains broken game-library references.")
        required = {
            "games": {"id", "game_key", "white", "black", "date", "result", "opening", "eco", "pgn", "initial_fen", "final_fen", "move_count", "recording_source"},
            "moves": {"game_id", "ply", "san", "fen"},
            "settings": {"key", "value"},
            "analysis": {"game_id", "ply", "depth", "score_cp", "mate_plies", "best_move", "principal_variation"},
            "annotations": {"game_id", "ply", "author", "body"},
            "analysis_candidates": {"game_id", "ply", "depth", "rank", "score_cp", "mate_plies", "san", "principal_variation", "perspective"},
            "coaching_sessions": {"game_id", "ply", "question", "answer", "context_json"},
            "move_reviews": {"game_id", "ply", "depth", "san", "mover", "best_move", "score_before", "score_after", "loss_cp", "classification", "principal_variation"},
            "recording_sessions": {"id", "white", "black", "game_date", "initial_fen", "current_fen", "status", "result"},
            "recording_moves": {"session_id", "ply", "san", "fen"},
        }
        for table, columns in required.items():
            actual = {row["name"] for row in self.connection.execute(f"PRAGMA table_info({table})")}
            if not columns.issubset(actual):
                raise ValueError(f"The selected backup is missing expected {table} data.")

    @_database_locked
    def save_analysis(self, game_id: int, ply: int, depth: int, candidates: list[Any], perspective: str = "white") -> None:
        if ply < 0 or depth < 1:
            raise ValueError("Ply and depth must be non-negative and positive, respectively.")
        if perspective not in {"white", "black", "unknown"}:
            raise ValueError("Analysis perspective must be white, black, or unknown.")
        with self.connection:
            self.connection.execute("DELETE FROM analysis_candidates WHERE game_id=? AND ply=? AND depth=?", (game_id, ply, depth))
            self.connection.executemany("""
                INSERT INTO analysis_candidates(game_id, ply, depth, rank, score_cp, mate_plies, san, principal_variation, perspective)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, ((game_id, ply, depth, rank, candidate.score_cp, candidate.mate, candidate.san, candidate.pv, perspective)
                  for rank, candidate in enumerate(candidates, 1)))

    @_database_locked
    def save_coaching_session(self, game_id: int | None, ply: int, question: str, answer: str, context: dict[str, Any]) -> int:
        with self.connection:
            cursor = self.connection.execute("""
                INSERT INTO coaching_sessions(game_id, ply, question, answer, context_json)
                VALUES (?, ?, ?, ?, ?)
            """, (game_id, ply, question, answer, json.dumps(context, ensure_ascii=False)))
        return int(cursor.lastrowid)

    @_database_locked
    def get_recent_coaching_sessions(self, limit: int = 200) -> list[dict[str, Any]]:
        """Return recent coaching answers, including sessions made during live games."""
        if not 1 <= limit <= 5000:
            raise ValueError("Choose between 1 and 5000 coaching sessions.")
        rows = self.connection.execute("""
            SELECT id, game_id, ply, question, answer, created_at FROM coaching_sessions
            ORDER BY id DESC LIMIT ?
        """, (limit,)).fetchall()
        return [dict(row) for row in rows]

    @_database_locked
    def get_coaching_sessions(self, game_id: int) -> list[dict[str, Any]]:
        rows = self.connection.execute("""
            SELECT id, ply, question, answer, created_at FROM coaching_sessions
            WHERE game_id=? ORDER BY id DESC
        """, (game_id,)).fetchall()
        return [dict(row) for row in rows]

    @_database_locked
    def get_analysis_candidates(self, game_id: int, ply: int) -> list[dict[str, Any]]:
        rows = self.connection.execute("""
            SELECT depth, rank, score_cp, mate_plies, san, principal_variation, perspective, created_at
            FROM analysis_candidates WHERE game_id=? AND ply=?
            ORDER BY CASE WHEN perspective='unknown' THEN 1 ELSE 0 END, depth DESC, rank ASC
        """, (game_id, ply)).fetchall()
        return [dict(row) for row in rows]

    @_database_locked
    def save_game_review(self, game_id: int, depth: int, reviews: list[Any]) -> None:
        if depth < 1:
            raise ValueError("Review depth must be positive.")
        with self.connection:
            self.connection.execute("DELETE FROM move_reviews WHERE game_id=? AND depth=?", (game_id, depth))
            self.connection.executemany("""
                INSERT INTO move_reviews(game_id, ply, depth, san, mover, best_move, score_before,
                    score_after, loss_cp, classification, principal_variation)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, ((game_id, review.ply, depth, review.san, review.mover, review.best_move,
                   review.score_before, review.score_after, review.loss_cp, review.classification,
                   review.principal_variation) for review in reviews))

    @_database_locked
    def get_game_review(self, game_id: int, depth: int | None = None) -> list[dict[str, Any]]:
        if depth is None:
            row = self.connection.execute("SELECT MAX(depth) FROM move_reviews WHERE game_id=?", (game_id,)).fetchone()
            depth = row[0]
        if depth is None:
            return []
        rows = self.connection.execute("""
            SELECT ply, depth, san, mover, best_move, score_before, score_after,
                loss_cp, classification, principal_variation, created_at
            FROM move_reviews WHERE game_id=? AND depth=? ORDER BY ply
        """, (game_id, depth)).fetchall()
        return [dict(row) for row in rows]

    @_database_locked
    def create_recording(self, white: str, black: str) -> int:
        white_name, black_name = white.strip(), black.strip()
        if not white_name or not black_name:
            raise ValueError("Enter both player names before starting a recording.")
        with self.connection:
            cursor = self.connection.execute(
                "INSERT INTO recording_sessions(white, black, game_date, initial_fen, current_fen, status) VALUES (?, ?, ?, ?, ?, 'recording')",
                (white_name, black_name, date.today().isoformat(), STANDARD_FEN, STANDARD_FEN),
            )
        return int(cursor.lastrowid)

    @_database_locked
    def get_recording(self, session_id: int) -> dict[str, Any] | None:
        row = self.connection.execute("SELECT * FROM recording_sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            return None
        session = dict(row)
        session["moves"] = [dict(move) for move in self.connection.execute(
            "SELECT ply, san, fen FROM recording_moves WHERE session_id=? ORDER BY ply", (session_id,)
        ).fetchall()]
        return session

    @_database_locked
    def get_open_recordings(self) -> list[dict[str, Any]]:
        rows = self.connection.execute("""
            SELECT s.id, s.white, s.black, s.status, s.current_fen, COUNT(m.ply) AS move_count, s.updated_at
            FROM recording_sessions AS s LEFT JOIN recording_moves AS m ON m.session_id=s.id
            WHERE s.status IN ('recording', 'paused') GROUP BY s.id ORDER BY s.updated_at DESC
        """).fetchall()
        return [dict(row) for row in rows]

    @_database_locked
    def append_recording_move(self, session_id: int, san: str) -> dict[str, Any]:
        import chess

        from .chess_data import ChessDataError

        session = self.connection.execute(
            "SELECT current_fen, status FROM recording_sessions WHERE id=?", (session_id,)
        ).fetchone()
        if session is None:
            raise KeyError(f"No recording session has ID {session_id}.")
        if session["status"] != "recording":
            raise ValueError("Resume the paused recording before entering another move.")
        board = chess.Board(session["current_fen"])
        try:
            move = board.parse_san(san.strip())
        except ValueError as exc:
            raise ChessDataError(f"'{san}' is not a legal move in the current position.") from exc
        canonical_san = board.san(move)
        board.push(move)
        with self.connection:
            ply = int(self.connection.execute(
                "SELECT COUNT(*) FROM recording_moves WHERE session_id=?", (session_id,)
            ).fetchone()[0]) + 1
            self.connection.execute(
                "INSERT INTO recording_moves(session_id, ply, san, fen) VALUES (?, ?, ?, ?)",
                (session_id, ply, canonical_san, board.fen()),
            )
            self.connection.execute(
                "UPDATE recording_sessions SET current_fen=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (board.fen(), session_id),
            )
        return {"ply": ply, "san": canonical_san, "fen": board.fen()}

    @_database_locked
    def set_recording_status(self, session_id: int, status: str) -> None:
        if status not in {"recording", "paused"}:
            raise ValueError("Recording status must be recording or paused.")
        with self.connection:
            cursor = self.connection.execute(
                "UPDATE recording_sessions SET status=?, updated_at=CURRENT_TIMESTAMP WHERE id=? AND status!='completed'",
                (status, session_id),
            )
        if cursor.rowcount != 1:
            raise ValueError("The recording session is missing or already completed.")

    @_database_locked
    def finish_recording(self, session_id: int, result: str = "*") -> int:
        from io import StringIO

        import chess
        import chess.pgn

        from .chess_data import parse_pgn

        if result not in {"1-0", "0-1", "1/2-1/2", "*"}:
            raise ValueError("Choose a valid PGN game result.")
        session = self.get_recording(session_id)
        if session is None:
            raise KeyError(f"No recording session has ID {session_id}.")
        if session["status"] == "completed":
            row = self.connection.execute(
                "SELECT id FROM games WHERE recording_source=? ORDER BY id DESC LIMIT 1",
                (f"manual-session:{session_id}",),
            ).fetchone()
            if row:
                return int(row[0])
            raise ValueError("This recording was marked complete but its saved game is missing.")
        game = chess.pgn.Game()
        game.headers["Event"] = "Manually recorded game"
        game.headers["GameId"] = f"manual-session-{session_id}"
        game.headers["White"] = session["white"]
        game.headers["Black"] = session["black"]
        game.headers["Result"] = result
        board = game.board()
        for item in session["moves"]:
            try:
                board.push_san(item["san"])
            except ValueError as exc:
                raise ValueError(f"Saved recording move {item['ply']} is no longer legal.") from exc
            if board.fen() != item["fen"]:
                raise ValueError(f"Saved recording position after ply {item['ply']} does not match its move.")
        game.headers["Date"] = date.fromisoformat(session["game_date"]).strftime("%Y.%m.%d")
        output = StringIO()
        exporter = chess.pgn.StringExporter(headers=True, variations=False, comments=False)
        node = game
        pgn_board = game.board()
        for item in session["moves"]:
            move = pgn_board.parse_san(item["san"])
            node = node.add_variation(move)
            pgn_board.push(move)
        output.write(game.accept(exporter))
        parsed = parse_pgn(output.getvalue())
        game_id = self.import_game(parsed, source=f"manual-session:{session_id}")
        with self.connection:
            self.connection.execute(
                "UPDATE recording_sessions SET status='completed', result=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (result, session_id),
            )
        return game_id

    @_database_locked
    def historical_summary(self, username: str) -> str | None:
        if not username.strip():
            return None
        rows = self.connection.execute("""
            SELECT white, black, result, opening, eco FROM games
            WHERE white=? COLLATE NOCASE OR black=? COLLATE NOCASE
        """, (username.strip(), username.strip())).fetchall()
        if not rows:
            return None
        totals = {"wins": 0, "draws": 0, "losses": 0, "unknown": 0}
        openings: dict[str, dict[str, int]] = {}
        for row in rows:
            is_white = (row["white"] or "").casefold() == username.casefold()
            result = row["result"]
            if result == "1/2-1/2":
                outcome = "draws"
            elif result in {"1-0", "0-1"}:
                user_won = (result == "1-0") == is_white
                outcome = "wins" if user_won else "losses"
            else:
                outcome = "unknown"
            totals[outcome] += 1
            opening = row["opening"] or row["eco"] or "Opening not recorded"
            opening_stats = openings.setdefault(opening, {"games": 0, "wins": 0, "draws": 0, "losses": 0, "unknown": 0})
            opening_stats["games"] += 1
            opening_stats[outcome] += 1
        opening_text = "; ".join(
            f"{name}: {values['games']} games, {values['wins']} wins, {values['draws']} draws, {values['losses']} losses"
            for name, values in sorted(openings.items(), key=lambda item: (-item[1]["games"], item[0]))[:8]
        )
        report = (f"Stored history for {username}: {len(rows)} games, {totals['wins']} wins, "
                  f"{totals['draws']} draws, {totals['losses']} losses, {totals['unknown']} unfinished or unknown results. "
                  f"Opening records: {opening_text}.")
        reviews = self.connection.execute("""
            WITH owned AS (
                SELECT id, white, black, opening, eco, initial_fen
                FROM games WHERE white=? COLLATE NOCASE OR black=? COLLATE NOCASE
            ), latest AS (
                SELECT r.game_id, MAX(r.depth) AS depth
                FROM move_reviews r JOIN owned g ON g.id=r.game_id GROUP BY r.game_id
            )
            SELECT g.id AS game_id, g.opening, g.eco, r.ply, r.san, r.mover,
                   r.classification, COALESCE(previous.fen, g.initial_fen) AS before_fen
            FROM owned g JOIN latest l ON l.game_id=g.id
            JOIN move_reviews r ON r.game_id=l.game_id AND r.depth=l.depth
            LEFT JOIN moves previous ON previous.game_id=g.id AND previous.ply=r.ply-1
            WHERE (g.white=? COLLATE NOCASE AND r.mover='White')
               OR (g.black=? COLLATE NOCASE AND r.mover='Black')
            ORDER BY g.id, r.ply
        """, (username.strip(), username.strip(), username.strip(), username.strip())).fetchall()
        if not reviews:
            return report + " Engine review insights: no saved reviews of this player's moves yet."
        classifications = {label: 0 for label in (
            "Inaccuracy threshold", "Mistake threshold", "Blunder threshold",
            "Missed winning opportunity", "Mate evaluation worsened",
        )}
        repeated: dict[tuple[str, str], dict[str, Any]] = {}
        by_opening: dict[str, int] = {}
        for item in reviews:
            classification = item["classification"]
            if classification in classifications:
                classifications[classification] += 1
                label = (item["opening"] or "").strip() or (
                    f"ECO {item['eco']}" if item["eco"] else "Opening not recorded"
                )
                by_opening[label] = by_opening.get(label, 0) + 1
                try:
                    position = " ".join(chess.Board(item["before_fen"]).fen(en_passant="legal").split()[:4])
                except (ValueError, TypeError):
                    continue
                key = (position, item["san"])
                entry = repeated.setdefault(key, {"count": 0, "ply": item["ply"], "san": item["san"], "opening": set()})
                entry["count"] += 1
                entry["opening"].add(label)
        reviewed_games = len({item["game_id"] for item in reviews})
        report += (f" Engine review insights use the latest saved fixed-depth review for each game: "
                   f"{reviewed_games} game(s), {len(reviews)} of your moves evaluated. "
                   f"Your move markers: {classifications['Missed winning opportunity']} missed winning opportunities, "
                   f"{classifications['Inaccuracy threshold']} inaccuracies, "
                   f"{classifications['Mistake threshold']} mistakes, {classifications['Blunder threshold']} blunders, "
                   f"{classifications['Mate evaluation worsened']} mate evaluations worsened.")
        if by_opening:
            top_openings = sorted(by_opening.items(), key=lambda item: (-item[1], item[0].casefold()) )[:5]
            report += " Reviewed warning markers by opening: " + "; ".join(
                f"{name}: {count}" for name, count in top_openings
            ) + "."
        repeated_items = sorted((entry for entry in repeated.values() if entry["count"] >= 2),
                                key=lambda entry: (-entry["count"], entry["ply"], entry["san"]))[:5]
        if repeated_items:
            report += " Repeated warning markers from the same position and move: " + "; ".join(
                f"{entry['count']} times at ply {entry['ply']}, played {entry['san']} "
                f"({', '.join(sorted(entry['opening']))})" for entry in repeated_items
            ) + "."
        return report

    @_database_locked
    def get_player_game_pgns(self, username: str, *, max_games: int = 2000,
                             max_bytes: int = 50_000_000) -> tuple[list[str], bool]:
        """Copy a bounded set of a player's PGNs for offline report analysis."""
        player = username.strip()
        if not player:
            return [], False
        if max_games < 1 or max_bytes < 1:
            raise ValueError("PGN history scan limits must be positive.")
        cursor = self.connection.execute(
            "SELECT pgn FROM games WHERE white=? COLLATE NOCASE OR black=? COLLATE NOCASE ORDER BY id DESC",
            (player, player),
        )
        pgns: list[str] = []
        total_bytes = 0
        truncated = False
        for row in cursor:
            if len(pgns) >= max_games:
                truncated = True
                break
            pgn = row["pgn"] or ""
            size = len(pgn.encode("utf-8"))
            if total_bytes + size > max_bytes:
                truncated = True
                break
            pgns.append(pgn)
            total_bytes += size
        return pgns, truncated

    @_database_locked
    def opening_repertoire(self, username: str) -> list[dict[str, Any]]:
        """Summarize the player's opening results, inferring absent PGN tags from moves."""
        player = username.strip()
        if not player:
            return []
        from .openings import recognize_game_opening

        rows = self.connection.execute("""
            SELECT g.id, g.white, g.black, g.result, g.opening, g.eco, g.date,
                   g.white_elo, g.black_elo, g.initial_fen, m.ply, m.san
            FROM games AS g LEFT JOIN moves AS m ON m.game_id=g.id
            WHERE g.white=? COLLATE NOCASE OR g.black=? COLLATE NOCASE
            ORDER BY g.id, m.ply
        """, (player, player))
        groups: dict[tuple[str, str | None, str], dict[str, Any]] = {}
        current = None
        moves: list[str] = []

        def add_game(row, game_moves):
            color = "white" if (row["white"] or "").casefold() == player.casefold() else "black"
            match = recognize_game_opening(row["initial_fen"], game_moves)
            opening = (row["opening"] or "").strip()
            eco_value = (row["eco"] or "").strip()
            eco = eco_value if eco_value not in {"-", "?"} else None
            if match is not None:
                opening, eco = match.name, match.eco
                theory_line = list(match.line)
            else:
                if opening in {"-", "?"}:
                    opening = ""
                theory_line = []
            label = opening or (f"ECO {eco}" if eco else "Unclassified opening")
            key = (label, eco, color)
            item = groups.setdefault(key, {
                "opening": label, "eco": eco, "color": color, "games": 0,
                "wins": 0, "draws": 0, "losses": 0, "unfinished": 0,
                "last_played": None, "theory_line": theory_line,
                "opponent_rating_total": 0, "opponent_rating_games": 0,
            })
            item["games"] += 1
            result = row["result"]
            if result == "1/2-1/2":
                item["draws"] += 1
            elif result in {"1-0", "0-1"}:
                won = (result == "1-0") == (color == "white")
                item["wins" if won else "losses"] += 1
            else:
                item["unfinished"] += 1
            opponent_rating = row["black_elo"] if color == "white" else row["white_elo"]
            if opponent_rating:
                item["opponent_rating_total"] += int(opponent_rating)
                item["opponent_rating_games"] += 1
            raw_date = (row["date"] or "").replace(".", "-")
            try:
                played = date.fromisoformat(raw_date).isoformat()
            except ValueError:
                played = None
            if played and (item["last_played"] is None or played > item["last_played"]):
                item["last_played"] = played

        for row in rows:
            if current is None or row["id"] != current["id"]:
                if current is not None:
                    add_game(current, moves)
                current = row
                moves = []
            if row["san"]:
                moves.append(row["san"])
        if current is not None:
            add_game(current, moves)
        summaries = list(groups.values())
        for item in summaries:
            decided = item["wins"] + item["draws"] + item["losses"]
            item["score_percent"] = round((item["wins"] + 0.5 * item["draws"]) * 100 / decided, 1) if decided else None
            item["average_opponent_rating"] = (
                round(item["opponent_rating_total"] / item["opponent_rating_games"])
                if item["opponent_rating_games"] else None
            )
        return sorted(summaries, key=lambda item: (-item["games"], item["opening"].casefold(), item["color"]))

    @_database_locked
    def save_repertoire_line(
        self,
        name: str,
        color: str,
        moves_san: list[str],
        *,
        eco: str | None = None,
        source_game_id: int | None = None,
    ) -> int:
        """Validate and persist a standard-chess opening line in canonical SAN."""
        label = name.strip()
        if not label or len(label) > 120:
            raise ValueError("Opening name must contain 1 to 120 characters.")
        if color not in {"white", "black"}:
            raise ValueError("Choose White or Black for this repertoire line.")
        if not moves_san or len(moves_san) > 160:
            raise ValueError("A repertoire line must contain between 1 and 160 plies.")
        eco_code = (eco or "").strip().upper() or None
        if eco_code and (len(eco_code) > 8 or not re.fullmatch(r"[A-E][0-9]{2}[A-Z0-9]*", eco_code)):
            raise ValueError("Enter a valid ECO code, such as B20.")
        board = chess.Board()
        canonical_moves = []
        try:
            for san in moves_san:
                move = board.parse_san(san)
                canonical_moves.append(board.san(move))
                board.push(move)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"Opening line contains an illegal SAN move: {san}") from exc
        with self.connection:
            cursor = self.connection.execute(
                "INSERT INTO repertoire_entries(name, eco, color, moves_san, source_game_id) VALUES (?, ?, ?, ?, ?)",
                (label, eco_code, color, json.dumps(canonical_moves), source_game_id),
            )
        return int(cursor.lastrowid)

    @_database_locked
    def get_repertoire_entries(self, query: str = "", color: str | None = None) -> list[dict[str, Any]]:
        if color not in {None, "white", "black"}:
            raise ValueError("Choose White or Black to filter repertoire lines.")
        clauses = []
        parameters: list[Any] = []
        term = query.strip()
        if term:
            clauses.append("(name LIKE ? OR eco LIKE ?)")
            parameters.extend([f"%{term}%"] * 2)
        if color:
            clauses.append("color=?")
            parameters.append(color)
        where = " AND ".join(clauses) if clauses else "1=1"
        rows = self.connection.execute(
            f"SELECT * FROM repertoire_entries WHERE {where} ORDER BY name COLLATE NOCASE, color, id",
            parameters,
        ).fetchall()
        entries = [dict(row) for row in rows]
        for item in entries:
            item["moves_san"] = json.loads(item["moves_san"])
        return entries

    @_database_locked
    def delete_repertoire_entry(self, entry_id: int) -> bool:
        with self.connection:
            cursor = self.connection.execute("DELETE FROM repertoire_entries WHERE id=?", (entry_id,))
        return cursor.rowcount > 0

    @_database_locked
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self.connection.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    @_database_locked
    def get_health_summary(self) -> dict[str, Any]:
        """Return a small, secret-free, transaction-safe local library check."""
        return {
            "schema_version": int(self.connection.execute("PRAGMA user_version").fetchone()[0]),
            "integrity": str(self.connection.execute("PRAGMA quick_check").fetchone()[0]),
            "game_count": int(self.connection.execute("SELECT COUNT(*) FROM games").fetchone()[0]),
        }

    @_database_locked
    def maintain(self) -> dict[str, Any]:
        """Check library integrity and let SQLite refresh its index statistics."""
        integrity = self.connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise sqlite3.DatabaseError(f"Game library integrity check failed: {integrity}")
        with self.connection:
            self.connection.execute("REINDEX")
        self.connection.execute("PRAGMA optimize")
        game_count = int(self.connection.execute("SELECT COUNT(*) FROM games").fetchone()[0])
        return {"integrity": integrity, "game_count": game_count}

    @_database_locked
    def set_setting(self, key: str, value: str) -> None:
        sensitive_names = {"api_key", "api_token", "access_token", "token", "secret", "password"}
        normalized = key.casefold().replace("-", "_")
        names = set(normalized.replace("_", ".").split("."))
        if set(normalized.split(".")) & sensitive_names or names & {"secret", "password", "token"} or ("api" in names and "key" in names):
            raise ValueError("Credentials must be stored in the Windows credential store, not SQLite.")
        with self.connection:
            self.connection.execute("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    @_database_locked
    def close(self) -> None:
        self.connection.close()
