"""Transactional SQLite persistence for games, moves, positions, and settings."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import date
from functools import wraps
from pathlib import Path
from typing import Any, TypeVar

import chess

from .chess_data import ParsedGame
from .player_style import validate_player_style_model
from .proof_games import replay_proof_line, same_proof_position

# Keep the persisted marker compatible with the last shipped schema. Schema 15
# only introduced optional tables that older clients can safely ignore, so do
# not make those clients reject an otherwise compatible library.
SCHEMA_VERSION = 14
ADDITIVE_COMPAT_SCHEMA_VERSION = 15
STANDARD_FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
_T = TypeVar("_T")


def _position_key(fen: str) -> str:
    """Normalize away move counters while retaining all position-defining state."""
    try:
        board = chess.Board(fen)
    except (ValueError, TypeError) as exc:
        raise ValueError("Enter a valid standard-chess FEN.") from exc
    if not board.is_valid():
        raise ValueError("The FEN describes an illegal chess position.")
    return " ".join(board.fen(en_passant="legal").split()[:4])


def _position_key_variants(fen: str) -> tuple[str, ...]:
    """Return equivalent indexed keys across legacy/raw en-passant FEN forms.

    When no legal en-passant capture exists, a FEN's raw target square has no
    effect on the legal position. Older/newer python-chess versions serialize
    that target differently, so include valid, uncapturable target aliases.
    """
    try:
        board = chess.Board(fen)
    except (ValueError, TypeError) as exc:
        raise ValueError("Enter a valid standard-chess FEN.") from exc
    if not board.is_valid():
        raise ValueError("The FEN describes an illegal chess position.")
    legal_ep = any(board.is_en_passant(move) for move in board.legal_moves)
    keys = {" ".join(board.fen(en_passant="legal").split()[:4])}
    if board.ep_square is not None:
        keys.add(" ".join(board.fen(en_passant="fen").split()[:4]))
    if not legal_ep:
        ep_rank = "6" if board.turn == chess.WHITE else "3"
        for file_name in "abcdefgh":
            alias = board.copy(stack=False)
            alias.ep_square = chess.parse_square(file_name + ep_rank)
            if not alias.is_valid():
                continue
            if any(alias.is_en_passant(move) for move in alias.legal_moves):
                continue
            keys.add(" ".join(alias.fen(en_passant="fen").split()[:4]))
    return tuple(sorted(keys))


def _normalize_rating_filter(label: str, value: int | None) -> int | None:
    """Validate a whole-number Elo filter once before comparing or binding it."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{label} rating must be a whole number between 0 and 4000.")
    try:
        normalized = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label} rating must be a whole number between 0 and 4000.") from exc
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"{label} rating must be a whole number between 0 and 4000.")
    if isinstance(value, str) and value.strip() != str(normalized):
        raise ValueError(f"{label} rating must be a whole number between 0 and 4000.")
    if not 0 <= normalized <= 4000:
        raise ValueError(f"{label} rating must be between 0 and 4000.")
    return normalized


def _database_locked(method: Callable[..., _T]) -> Callable[..., _T]:
    @wraps(method)
    def wrapped(self: GameDatabase, *args: Any, **kwargs: Any) -> _T:
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapped


class GameDatabase:
    def __init__(self, path: str | Path):
        self._lock = threading.RLock()
        self.settings_revision = 0
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Background engine, AI, Lichess, and UIA workers share this repository.
        self.connection = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA journal_mode = WAL")
        self._migrate()
        self._fts_enabled = bool(self.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='games_fts'"
        ).fetchone())

    @_database_locked
    def _migrate(self) -> None:
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if version == ADDITIVE_COMPAT_SCHEMA_VERSION:
            # Released development builds wrote version 15 after adding only
            # player_aliases and library_saved_searches. Verify that exact
            # additive shape before lowering the marker for schema-14 clients.
            compatible_tables = {
                "player_aliases": {"alias", "canonical"},
                "library_saved_searches": {"id", "name", "query_json", "created_at", "updated_at"},
            }
            for table, required_columns in compatible_tables.items():
                actual = {row["name"] for row in self.connection.execute(f"PRAGMA table_info({table})")}
                if not required_columns.issubset(actual):
                    raise RuntimeError(
                        f"Database schema {version} does not match the known backward-compatible schema."
                    )
            with self.connection:
                self.connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            version = SCHEMA_VERSION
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
            columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(analysis_candidates)")}
            with self.connection:
                if "perspective" not in columns:
                    self.connection.execute("""ALTER TABLE analysis_candidates ADD COLUMN perspective TEXT NOT NULL DEFAULT 'unknown'
                        CHECK(perspective IN ('white', 'black', 'unknown'))""")
                self.connection.execute("""CREATE INDEX IF NOT EXISTS analysis_candidates_position_idx
                    ON analysis_candidates(game_id, ply, perspective, depth DESC, rank ASC)""")
                self.connection.execute("PRAGMA user_version = 7")
            version = 7
        if version == 7:
            self.connection.executescript("""BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS game_tags (
                    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                    tag TEXT NOT NULL COLLATE NOCASE,
                    PRIMARY KEY(game_id, tag)
                );
                CREATE INDEX IF NOT EXISTS game_tags_lookup_idx ON game_tags(tag COLLATE NOCASE, game_id);
                CREATE TABLE IF NOT EXISTS game_collections (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    description TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS collection_games (
                    collection_id INTEGER NOT NULL REFERENCES game_collections(id) ON DELETE CASCADE,
                    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                    added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(collection_id, game_id)
                );
                CREATE TABLE IF NOT EXISTS tournaments (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    site TEXT NOT NULL DEFAULT '',
                    start_date TEXT,
                    end_date TEXT,
                    player TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS tournament_games (
                    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
                    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                    round_label TEXT NOT NULL DEFAULT '',
                    opponent TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'scheduled' CHECK(status IN ('scheduled','played','reviewed')),
                    PRIMARY KEY(tournament_id, game_id)
                );
                CREATE INDEX IF NOT EXISTS tournament_games_round_idx ON tournament_games(tournament_id, round_label);
                CREATE TABLE IF NOT EXISTS tournament_rounds (
                    id INTEGER PRIMARY KEY,
                    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
                    round_label TEXT NOT NULL,
                    opponent TEXT NOT NULL DEFAULT '',
                    color TEXT CHECK(color IN ('white','black') OR color IS NULL),
                    result TEXT NOT NULL DEFAULT '*',
                    status TEXT NOT NULL DEFAULT 'scheduled' CHECK(status IN ('scheduled','played','reviewed')),
                    game_id INTEGER REFERENCES games(id) ON DELETE SET NULL,
                    notes TEXT NOT NULL DEFAULT '',
                    UNIQUE(tournament_id, round_label)
                );
                CREATE INDEX IF NOT EXISTS tournament_rounds_opponent_idx ON tournament_rounds(opponent COLLATE NOCASE);
                CREATE TABLE IF NOT EXISTS training_positions (
                    id INTEGER PRIMARY KEY,
                    fen TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    solution_san TEXT NOT NULL,
                    source_game_id INTEGER REFERENCES games(id) ON DELETE SET NULL,
                    source_ply INTEGER,
                    theme TEXT NOT NULL DEFAULT 'Tactics',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS training_attempts (
                    id INTEGER PRIMARY KEY,
                    position_id INTEGER NOT NULL REFERENCES training_positions(id) ON DELETE CASCADE,
                    attempted_san TEXT NOT NULL,
                    solved INTEGER NOT NULL CHECK(solved IN (0,1)),
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    attempted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS training_attempts_position_idx ON training_attempts(position_id, attempted_at);
                CREATE TABLE IF NOT EXISTS coach_journal (
                    id INTEGER PRIMARY KEY,
                    kind TEXT NOT NULL CHECK(kind IN ('note','goal')),
                    title TEXT NOT NULL,
                    body TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','done')),
                    due_date TEXT,
                    game_id INTEGER REFERENCES games(id) ON DELETE SET NULL,
                    fen TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS repertoire_practice_sessions (
                    id INTEGER PRIMARY KEY,
                    repertoire_id INTEGER NOT NULL REFERENCES repertoire_entries(id) ON DELETE CASCADE,
                    attempted_moves INTEGER NOT NULL,
                    errors INTEGER NOT NULL,
                    elapsed_ms INTEGER NOT NULL,
                    completed INTEGER NOT NULL DEFAULT 0 CHECK(completed IN (0,1)),
                    practiced_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS repertoire_practice_line_idx ON repertoire_practice_sessions(repertoire_id,practiced_at);
                PRAGMA user_version = 8;
                COMMIT;
            """)
            repertoire_columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(repertoire_entries)")}
            with self.connection:
                if "notes" not in repertoire_columns:
                    self.connection.execute("ALTER TABLE repertoire_entries ADD COLUMN notes TEXT NOT NULL DEFAULT ''")
                if "practice_count" not in repertoire_columns:
                    self.connection.execute("ALTER TABLE repertoire_entries ADD COLUMN practice_count INTEGER NOT NULL DEFAULT 0")
                if "last_practiced" not in repertoire_columns:
                    self.connection.execute("ALTER TABLE repertoire_entries ADD COLUMN last_practiced TEXT")
            version = 8
        if version == 8:
            game_columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(games)")}
            with self.connection:
                for column in ("white", "black"):
                    if column not in game_columns:
                        self.connection.execute(f"ALTER TABLE games ADD COLUMN {column} TEXT")
                self.connection.execute("CREATE INDEX IF NOT EXISTS games_white_nocase_idx ON games(white COLLATE NOCASE)")
                self.connection.execute("CREATE INDEX IF NOT EXISTS games_black_nocase_idx ON games(black COLLATE NOCASE)")
                self.connection.execute("PRAGMA user_version = 9")
            version = 9
        if version == 9:
            self.connection.executescript("""BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS lesson_progress (
                    lesson_id TEXT PRIMARY KEY,
                    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
                    correct_answers INTEGER NOT NULL DEFAULT 0 CHECK(correct_answers >= 0),
                    completed INTEGER NOT NULL DEFAULT 0 CHECK(completed IN (0,1)),
                    completed_at TEXT,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                PRAGMA user_version = 10;
                COMMIT;
            """)
            version = 10
        if version == 10:
            game_columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(games)")}
            with self.connection:
                if "rated" not in game_columns:
                    self.connection.execute(
                        "ALTER TABLE games ADD COLUMN rated INTEGER CHECK(rated IS NULL OR rated IN (0,1))"
                    )
                self.connection.execute("CREATE INDEX IF NOT EXISTS games_initial_fen_idx ON games(initial_fen)")
                self.connection.execute("""CREATE TABLE IF NOT EXISTS moves (
                    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                    ply INTEGER NOT NULL,
                    san TEXT NOT NULL,
                    fen TEXT NOT NULL,
                    PRIMARY KEY(game_id, ply)
                )""")
                self.connection.execute("CREATE INDEX IF NOT EXISTS moves_fen_idx ON moves(fen)")
                self.connection.execute("CREATE INDEX IF NOT EXISTS games_rated_idx ON games(rated)")
                self.connection.execute("PRAGMA user_version = 11")
            version = 11
        if version == 11:
            self.connection.executescript("""BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS player_style_models (
                    player TEXT PRIMARY KEY COLLATE NOCASE,
                    source_signature TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    games_trained INTEGER NOT NULL DEFAULT 0,
                    positions_trained INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                PRAGMA user_version = 12;
                COMMIT;
            """)
            version = 12
        if version == 12:
            # Cover the library's most common filter/sort paths, including its
            # normalized PGN date expression. These remain useful without FTS5.
            game_columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(games)")}
            with self.connection:
                if "date" in game_columns:
                    self.connection.execute(
                        "CREATE INDEX IF NOT EXISTS games_date_normalized_idx "
                        "ON games(date(replace(date, '.', '-')))"
                    )
                if {"result", "date"} <= game_columns:
                    self.connection.execute(
                        "CREATE INDEX IF NOT EXISTS games_result_date_idx ON games(result, date DESC, id DESC)"
                    )
                for color in ("white", "black"):
                    rating_column = f"{color}_elo"
                    if {rating_column, "date"} <= game_columns:
                        self.connection.execute(
                            f"CREATE INDEX IF NOT EXISTS games_{color}_elo_date_idx "
                            f"ON games({rating_column}, date DESC, id DESC)"
                        )
            try:
                if {"white", "black", "opening", "eco"} <= game_columns:
                    with self.connection:
                        existing_fts = self.connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='games_fts'"
                        ).fetchone() is not None
                        if not existing_fts:
                            self.connection.execute(
                            "CREATE VIRTUAL TABLE games_fts USING fts5(white,black,opening,eco, "
                            "content='games',content_rowid='id',tokenize='unicode61 remove_diacritics 2')"
                            )
                        self.connection.execute("""
                        CREATE TRIGGER IF NOT EXISTS games_fts_insert AFTER INSERT ON games BEGIN
                            INSERT INTO games_fts(rowid,white,black,opening,eco)
                            VALUES (new.id,new.white,new.black,new.opening,new.eco);
                        END
                    """)
                        self.connection.execute("""
                        CREATE TRIGGER IF NOT EXISTS games_fts_delete AFTER DELETE ON games BEGIN
                            INSERT INTO games_fts(games_fts,rowid,white,black,opening,eco)
                            VALUES ('delete',old.id,old.white,old.black,old.opening,old.eco);
                        END
                    """)
                        self.connection.execute("""
                        CREATE TRIGGER IF NOT EXISTS games_fts_update AFTER UPDATE OF white,black,opening,eco ON games BEGIN
                            INSERT INTO games_fts(games_fts,rowid,white,black,opening,eco)
                            VALUES ('delete',old.id,old.white,old.black,old.opening,old.eco);
                            INSERT INTO games_fts(rowid,white,black,opening,eco)
                            VALUES (new.id,new.white,new.black,new.opening,new.eco);
                        END
                    """)
                        if not existing_fts:
                            self.connection.execute("INSERT INTO games_fts(games_fts) VALUES ('rebuild')")
            except sqlite3.OperationalError as exc:
                # Some embedders compile SQLite without FTS5; regular searches
                # remain available using the parameterized LIKE fallback.
                if "no such module: fts5" not in str(exc).casefold():
                    raise
            with self.connection:
                self.connection.execute("PRAGMA user_version = 13")
            version = 13
        if version == 13:
            # Tournament matching starts with the player's Black games too;
            # keep that lookup indexed for large local libraries.
            with self.connection:
                self.connection.execute(
                    "CREATE INDEX IF NOT EXISTS games_black_players_idx ON games(black,white)"
                )
                self.connection.execute("PRAGMA user_version = 14")
            version = 14
        if version == 14:
            self.connection.executescript("""BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS player_aliases (
                    alias TEXT PRIMARY KEY COLLATE NOCASE,
                    canonical TEXT NOT NULL COLLATE NOCASE,
                    CHECK(length(trim(alias)) BETWEEN 1 AND 100),
                    CHECK(length(trim(canonical)) BETWEEN 1 AND 100)
                );
                CREATE INDEX IF NOT EXISTS player_alias_canonical_idx
                    ON player_aliases(canonical COLLATE NOCASE);
                CREATE TABLE IF NOT EXISTS library_saved_searches (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    query_json TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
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

    def _import_game_in_transaction(self, game: ParsedGame, source: str, game_url: str | None,
                                    identity_override: str | None = None) -> int:
        h = game.headers
        rated_header = (h.get("Rated") or h.get("EventType") or h.get("Event") or "").strip().casefold()
        rated = 0 if "unrated" in rated_header else 1 if "rated" in rated_header else None
        remote_id = h.get("GameId", "") or h.get("LichessURL", "")
        if not remote_id and h.get("Site", "").startswith("https://lichess.org/"):
            remote_id = h["Site"].split("lichess.org/", 1)[1].split("/", 1)[0]
        if not remote_id and game_url and "lichess.org/" in game_url:
            candidates = re.findall(r"(?<![A-Za-z0-9])[A-Za-z0-9]{8}(?:[A-Za-z0-9]{4})?(?![A-Za-z0-9])", game_url)
            if candidates:
                remote_id = candidates[-1][:8]
        if identity_override:
            remote_id = ""
        identity = identity_override or (f"remote:{remote_id}" if remote_id else
                                        f"sha256:{hashlib.sha256(game.pgn.encode('utf-8')).hexdigest()}")
        cur = self.connection.execute("""
                INSERT INTO games(game_key, game_id, game_url, white, black, white_elo, black_elo,
                    date, result, time_control, opening, eco, pgn, initial_fen, final_fen, move_count, recording_source, rated)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(game_key) DO UPDATE SET
                    game_url=COALESCE(excluded.game_url, games.game_url),
                    pgn=excluded.pgn, initial_fen=excluded.initial_fen, final_fen=excluded.final_fen, move_count=excluded.move_count,
                    result=CASE WHEN excluded.result='*' THEN games.result ELSE excluded.result END,
                    rated=COALESCE(excluded.rated, games.rated)
                RETURNING id
            """, (identity, remote_id or None, game_url, h.get("White"), h.get("Black"),
                  self._int_or_none(h.get("WhiteElo")), self._int_or_none(h.get("BlackElo")),
                  h.get("Date"), h.get("Result", "*"), h.get("TimeControl"), h.get("Opening"),
                  h.get("ECO"), game.pgn, game.positions[0], game.final_fen, game.move_count, source, rated))
        game_id = int(cur.fetchone()[0])
        self.connection.execute("DELETE FROM moves WHERE game_id=?", (game_id,))
        self.connection.executemany("INSERT INTO moves(game_id, ply, san, fen) VALUES (?, ?, ?, ?)",
            ((game_id, ply, game.sans[ply - 1], fen) for ply, fen in enumerate(game.positions[1:], 1)))
        return game_id

    @_database_locked
    def save_editor_study(self, game: ParsedGame, study_key: str) -> int:
        """Save a private editor draft without overwriting an imported remote game."""
        if not study_key.startswith("editor:"):
            raise ValueError("Invalid editor study key.")
        with self.connection:
            existing = self.connection.execute("SELECT id, initial_fen FROM games WHERE game_key=?",
                                               (study_key,)).fetchone()
            if existing:
                positions = [row[0] for row in self.connection.execute(
                    "SELECT fen FROM moves WHERE game_id=? ORDER BY ply", (existing["id"],)
                )]
                if existing["initial_fen"] != game.positions[0] or positions != list(game.positions[1:]):
                    for table in ("analysis", "analysis_candidates", "move_reviews"):
                        self.connection.execute(f"DELETE FROM {table} WHERE game_id=?", (existing["id"],))
                    self.connection.execute("UPDATE games SET analysis_status='not_analyzed' WHERE id=?", (existing["id"],))
            game_id = self._import_game_in_transaction(game, "board_editor", None, study_key)
            self.connection.execute("UPDATE games SET result=? WHERE id=?", (game.headers.get("Result", "*"), game_id))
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
        tag: str | None = None,
        collection_id: int | None = None,
        tournament_id: int | None = None,
        rated: bool | str | None = None,
        reviewed: bool | None = None,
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
        if rated not in {None, True, False, "unknown"}:
            raise ValueError("Choose rated, unrated, unknown, or all game statuses.")
        if reviewed is not None and not isinstance(reviewed, bool):
            raise ValueError("Choose reviewed, not reviewed, or all games.")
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
        min_rating = _normalize_rating_filter("Minimum", min_rating)
        max_rating = _normalize_rating_filter("Maximum", max_rating)
        if min_rating is not None and max_rating is not None and min_rating > max_rating:
            raise ValueError("Minimum rating must not exceed maximum rating.")

        clauses = []
        parameters: list[Any] = []
        if tag and tag.strip():
            clauses.append("EXISTS (SELECT 1 FROM game_tags gt WHERE gt.game_id=games.id AND gt.tag=? COLLATE NOCASE)")
            parameters.append(tag.strip())
        if collection_id is not None:
            clauses.append("EXISTS (SELECT 1 FROM collection_games cg WHERE cg.game_id=games.id AND cg.collection_id=?)")
            parameters.append(int(collection_id))
        if tournament_id is not None:
            clauses.append("EXISTS (SELECT 1 FROM tournament_games tg WHERE tg.game_id=games.id AND tg.tournament_id=?)")
            parameters.append(int(tournament_id))
        term = query.strip()
        if term:
            fts_terms = re.findall(r"[\w]+", term, flags=re.UNICODE)
            if self._fts_enabled and fts_terms:
                # Quoting each token prevents FTS operators or punctuation from
                # being interpreted as user-supplied query syntax. Prefix
                # matching keeps player/opening lookup quick as the library grows.
                fts_query = " AND ".join(f'"{token.replace(chr(34), chr(34) * 2)}"*' for token in fts_terms)
                clauses.append("games.id IN (SELECT rowid FROM games_fts WHERE games_fts MATCH ?)")
                parameters.append(fts_query)
            else:
                clauses.append("(white LIKE ? OR black LIKE ? OR opening LIKE ? OR eco LIKE ?)")
                parameters.extend([f"%{term}%"] * 4)
        if result is not None:
            clauses.append("result=?")
            parameters.append(result)
        if rated == "unknown":
            clauses.append("rated IS NULL")
        elif rated is not None:
            clauses.append("rated=?")
            parameters.append(int(rated))
        if reviewed is True:
            clauses.append("EXISTS (SELECT 1 FROM move_reviews mr WHERE mr.game_id=games.id)")
        elif reviewed is False:
            clauses.append("NOT EXISTS (SELECT 1 FROM move_reviews mr WHERE mr.game_id=games.id)")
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
            SELECT id, white, black, white_elo, black_elo, date, result, opening, eco, move_count, recording_source,
                (SELECT group_concat(tag, ', ') FROM game_tags gt WHERE gt.game_id=games.id) AS tags
            FROM games WHERE {where}
            ORDER BY {sort_sql[sort_by]} LIMIT ? OFFSET ?
        """, parameters).fetchall()
        return [dict(row) for row in rows]

    @_database_locked
    def search_position(
        self, fen: str, *, limit: int = 100, offset: int = 0,
        min_rating: int | None = None, max_rating: int | None = None,
        rated: bool | str | None = None, result: str | None = None,
        time_control: str | None = None, player: str | None = None,
    ) -> dict[str, Any]:
        """Find indexed occurrences of a chess position and summarize game results.

        Halfmove/fullmove counters are ignored, but side-to-move, castling rights,
        and a legally capturable en-passant square remain part of the position key.
        """
        if not 1 <= limit <= 1000 or not isinstance(offset, int) or offset < 0:
            raise ValueError("Position search page size must be 1–1,000 with a non-negative offset.")
        keys = _position_key_variants(fen)
        key = _position_key(fen)
        if result not in {None, "1-0", "0-1", "1/2-1/2", "*"}:
            raise ValueError("Choose a valid game result filter.")
        if rated not in {None, True, False, "unknown"}:
            raise ValueError("Choose rated, unrated, unknown, or all game statuses.")
        min_rating = _normalize_rating_filter("Minimum", min_rating)
        max_rating = _normalize_rating_filter("Maximum", max_rating)
        if min_rating is not None and max_rating is not None and min_rating > max_rating:
            raise ValueError("Minimum rating must not exceed maximum rating.")
        clauses = []
        patterns = [f"{item} *" for item in keys]
        params: list[Any] = [*patterns, *patterns]
        if result is not None:
            clauses.append("g.result=?")
            params.append(result)
        if rated == "unknown":
            clauses.append("g.rated IS NULL")
        elif rated is not None:
            clauses.append("g.rated=?")
            params.append(int(rated))
        if player and player.strip():
            clauses.append("(g.white LIKE ? OR g.black LIKE ?)")
            params.extend((f"%{player.strip()}%", f"%{player.strip()}%"))
        if time_control and time_control.strip():
            clauses.append("g.time_control LIKE ? ESCAPE '\\'")
            term = time_control.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params.append(f"%{term}%")
        if min_rating is not None and max_rating is not None:
            clauses.append("((g.white_elo BETWEEN ? AND ?) OR (g.black_elo BETWEEN ? AND ?))")
            params.extend((min_rating, max_rating, min_rating, max_rating))
        elif min_rating is not None:
            clauses.append("(g.white_elo>=? OR g.black_elo>=?)")
            params.extend((min_rating, min_rating))
        elif max_rating is not None:
            clauses.append("((g.white_elo BETWEEN 0 AND ?) OR (g.black_elo BETWEEN 0 AND ?))")
            params.extend((max_rating, max_rating))
        where = " AND ".join(clauses) or "1=1"
        game_position_match = " OR ".join("initial_fen GLOB ?" for _ in patterns)
        move_position_match = " OR ".join("fen GLOB ?" for _ in patterns)
        cte = f"""
            WITH positions AS (
                SELECT id AS game_id, 0 AS ply, initial_fen AS fen FROM games
                WHERE ({game_position_match})
                UNION ALL
                SELECT game_id, ply, fen FROM moves WHERE ({move_position_match})
            ), matched AS (
                SELECT p.game_id,p.ply,p.fen,g.white,g.black,g.white_elo,g.black_elo,g.date,
                       g.result,g.opening,g.eco,g.time_control,g.rated
                FROM positions p JOIN games g ON g.id=p.game_id
                WHERE """ + where + """
            )
        """
        stats_row = self.connection.execute(cte + """
            SELECT (SELECT COUNT(*) FROM matched) AS occurrences,
                   (SELECT COUNT(DISTINCT game_id) FROM matched) AS games,
                   (SELECT COUNT(DISTINCT game_id) FROM matched WHERE result='1-0') AS white_wins,
                   (SELECT COUNT(DISTINCT game_id) FROM matched WHERE result='1/2-1/2') AS draws,
                   (SELECT COUNT(DISTINCT game_id) FROM matched WHERE result='0-1') AS black_wins,
                   (SELECT COUNT(DISTINCT game_id) FROM matched WHERE result='*') AS unfinished,
                   (SELECT COUNT(DISTINCT game_id) FROM matched WHERE rated=1) AS rated_games,
                   (SELECT COUNT(DISTINCT game_id) FROM matched WHERE rated=0) AS unrated_games,
                   (SELECT COUNT(DISTINCT game_id) FROM matched WHERE rated IS NULL) AS status_unknown_games,
                   (SELECT AVG(white_elo) FROM (SELECT game_id,white_elo FROM matched GROUP BY game_id)) AS average_white_rating,
                   (SELECT AVG(black_elo) FROM (SELECT game_id,black_elo FROM matched GROUP BY game_id)) AS average_black_rating,
                   (SELECT MIN(white_elo) FROM (SELECT game_id,white_elo FROM matched GROUP BY game_id)) AS minimum_white_rating,
                   (SELECT MAX(white_elo) FROM (SELECT game_id,white_elo FROM matched GROUP BY game_id)) AS maximum_white_rating,
                   (SELECT MIN(black_elo) FROM (SELECT game_id,black_elo FROM matched GROUP BY game_id)) AS minimum_black_rating,
                   (SELECT MAX(black_elo) FROM (SELECT game_id,black_elo FROM matched GROUP BY game_id)) AS maximum_black_rating
        """, params).fetchone()
        time_controls = self.connection.execute(cte + """
            SELECT COALESCE(time_control,'Unknown') AS label,COUNT(DISTINCT game_id) AS games
            FROM matched GROUP BY time_control ORDER BY games DESC,label LIMIT 8
        """, params).fetchall()
        openings = self.connection.execute(cte + """
            SELECT COALESCE(NULLIF(opening,''),NULLIF(eco,''),'Unknown') AS label,
                   COUNT(DISTINCT game_id) AS games
            FROM matched GROUP BY label ORDER BY games DESC,label LIMIT 8
        """, params).fetchall()
        page_params = [*params, limit, offset]
        page = self.connection.execute(cte + """
            SELECT * FROM matched ORDER BY date DESC,game_id DESC,ply DESC LIMIT ? OFFSET ?
        """, page_params).fetchall()
        stats = dict(stats_row)
        for key_name in ("occurrences", "games", "white_wins", "draws", "black_wins", "unfinished",
                         "rated_games", "unrated_games", "status_unknown_games"):
            stats[key_name] = int(stats[key_name] or 0)
        for key_name in ("average_white_rating", "average_black_rating", "minimum_white_rating",
                         "maximum_white_rating", "minimum_black_rating", "maximum_black_rating"):
            stats[key_name] = round(stats[key_name]) if stats[key_name] is not None else None
        return {"position_key": key, "stats": stats, "occurrences": [dict(row) for row in page],
                "time_controls": [dict(row) for row in time_controls],
                "openings": [dict(row) for row in openings], "limit": limit, "offset": offset}

    @_database_locked
    def position_move_tree(self, fen: str, *, limit: int = 30) -> list[dict[str, Any]]:
        """Aggregate next moves and side-to-move outcomes across indexed local games."""
        if not 1 <= limit <= 100:
            raise ValueError("Choose between 1 and 100 local moves for the position tree.")
        keys = _position_key_variants(fen)
        board = chess.Board(fen)
        white_to_move = board.turn == chess.WHITE
        patterns = [f"{item} *" for item in keys]
        position_match = " OR ".join("fen GLOB ?" for _ in patterns)
        rows = self.connection.execute(f"""
            WITH positions AS (
                SELECT id AS game_id,0 AS ply,initial_fen AS fen FROM games
                UNION ALL SELECT game_id,ply,fen FROM moves
            ), matches AS (
                SELECT DISTINCT game_id,ply FROM positions WHERE ({position_match})
            ), matched_moves AS (
                SELECT DISTINCT p.game_id,m.san,g.result,
                       CASE WHEN ?=1 THEN g.white_elo ELSE g.black_elo END AS player_rating
                FROM matches p JOIN moves m ON m.game_id=p.game_id AND m.ply=p.ply+1
                JOIN games g ON g.id=p.game_id
            )
            SELECT san,COUNT(*) AS games,
                   SUM(CASE WHEN result='1/2-1/2' THEN 1 ELSE 0 END) AS draws,
                   SUM(CASE WHEN result IN ('1-0','0-1') AND ((result='1-0')=?) THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN result IN ('1-0','0-1') AND ((result='1-0')!=?) THEN 1 ELSE 0 END) AS losses,
                   SUM(CASE WHEN result='*' THEN 1 ELSE 0 END) AS unknown,
                   ROUND(AVG(player_rating)) AS average_rating
            FROM matched_moves GROUP BY san ORDER BY games DESC,san LIMIT ?
        """, (*patterns, int(white_to_move),
               int(white_to_move), int(white_to_move), limit)).fetchall()
        return [{key_name: (int(row[key_name] or 0) if key_name != "san" and key_name != "average_rating"
                            else row[key_name])
                 for key_name in ("san", "games", "wins", "draws", "losses", "unknown", "average_rating")}
                for row in rows]

    def search_game_motifs(self, motif: str, *, player: str = "", limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        """Find main-line checks, captures, promotions, castling, forks, pins, or discovered checks."""
        allowed = {"check", "capture", "promotion", "castling", "fork", "pin", "discovered check"}
        motif = motif.strip().casefold()
        if motif not in allowed or not 1 <= limit <= 500 or offset < 0:
            raise ValueError("Choose a supported motif and a page size from 1 to 500.")
        where = []
        params: tuple[Any, ...] = ()
        if player.strip():
            where.append("(g.white LIKE ? ESCAPE '\\' OR g.black LIKE ? ESCAPE '\\')")
            term = player.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params = (f"%{term}%", f"%{term}%")
        sql = "SELECT g.id,g.white,g.black,g.date,g.result,g.opening,g.initial_fen,m.ply,m.san " \
              "FROM games g JOIN moves m ON m.game_id=g.id"
        found: list[dict[str, Any]] = []
        matched_count = 0
        current_id = None
        board = None
        last_game_id, last_ply = 0, 0
        while True:
            clauses = [*where, "(g.id>? OR (g.id=? AND m.ply>?))"]
            with self._lock:
                batch = self.connection.execute(
                    sql + " WHERE " + " AND ".join(clauses) + " ORDER BY g.id,m.ply LIMIT 2000",
                    (*params, last_game_id, last_game_id, last_ply),
                ).fetchall()
            if not batch:
                break
            for row in batch:
                last_game_id, last_ply = row["id"], row["ply"]
                if row["id"] != current_id:
                    current_id = row["id"]
                    try:
                        board = chess.Board(row["initial_fen"])
                    except (ValueError, TypeError):
                        board = None
                if board is None:
                    continue
                try:
                    enemy_before = not board.turn if motif == "pin" else None
                    pinned_before = ({square for square in chess.SQUARES
                                      if (piece := board.piece_at(square)) is not None
                                      and piece.color == enemy_before and piece.piece_type != chess.KING
                                      and board.is_pinned(enemy_before, square)}
                                     if enemy_before is not None else set())
                    move = board.parse_san(row["san"])
                    moving_piece = board.piece_at(move.from_square)
                    was_capture = board.is_capture(move)
                    was_castling = board.is_castling(move)
                    board.push(move)
                except (ValueError, TypeError):
                    board = None
                    continue
                is_check = board.is_check() if motif in {"check", "discovered check"} else False
                matches = {"check": is_check, "capture": was_capture, "promotion": move.promotion is not None,
                           "castling": was_castling, "fork": False, "pin": False, "discovered check": False}
                if moving_piece is not None and move.promotion is None and motif == "fork":
                    enemy = not moving_piece.color
                    attacked = [square for square in board.attacks(move.to_square)
                                if (piece := board.piece_at(square)) is not None
                                and piece.color == enemy and piece.piece_type != chess.KING
                                and piece.piece_type > moving_piece.piece_type]
                    matches["fork"] = len(attacked) >= 2
                elif motif == "pin":
                    enemy = board.turn
                    matches["pin"] = any(
                        board.is_pinned(enemy, square) and square not in pinned_before
                        for square in chess.SQUARES
                        if (piece := board.piece_at(square)) is not None
                        and piece.color == enemy and piece.piece_type != chess.KING
                    )
                if motif == "discovered check" and is_check and moving_piece is not None:
                    enemy = not moving_piece.color
                    king = board.king(enemy)
                    matches["discovered check"] = king is not None and any(
                        square != move.to_square and board.piece_at(square) is not None
                        and board.piece_at(square).color == moving_piece.color
                        and king in board.attacks(square) for square in chess.SQUARES
                    )
                if matches[motif]:
                    if matched_count >= offset:
                        found.append({"id": row["id"], "white": row["white"], "black": row["black"],
                                      "date": row["date"], "result": row["result"], "opening": row["opening"],
                                      "ply": row["ply"], "san": row["san"], "fen": board.fen()})
                    matched_count += 1
                    if len(found) >= limit:
                        return found
        return found

    @_database_locked
    def get_player_aliases(self, canonical: str) -> list[str]:
        name = canonical.strip()
        if not name:
            return []
        return [row[0] for row in self.connection.execute(
            "SELECT alias FROM player_aliases WHERE canonical=? COLLATE NOCASE ORDER BY alias COLLATE NOCASE", (name,)
        )]

    @_database_locked
    def set_player_aliases(self, canonical: str, aliases: list[str]) -> list[str]:
        canonical = canonical.strip()
        clean = list(dict.fromkeys(alias.strip() for alias in aliases if alias.strip()))
        if not canonical or len(canonical) > 100 or len(clean) > 50 or any(len(alias) > 100 for alias in clean):
            raise ValueError("Enter a canonical player name and up to 50 aliases, each no longer than 100 characters.")
        if any(alias.casefold() == canonical.casefold() for alias in clean):
            raise ValueError("Do not repeat the canonical player name as an alias.")
        with self.connection:
            for alias in clean:
                owner = self.connection.execute(
                    "SELECT canonical FROM player_aliases WHERE alias=? COLLATE NOCASE", (alias,)
                ).fetchone()
                if owner and owner["canonical"].casefold() != canonical.casefold():
                    raise ValueError(f"'{alias}' is already an alias for {owner['canonical']}.")
            self.connection.execute("DELETE FROM player_aliases WHERE canonical=? COLLATE NOCASE", (canonical,))
            self.connection.executemany("INSERT INTO player_aliases(alias,canonical) VALUES (?,?)",
                                        ((alias, canonical) for alias in clean))
        return clean

    @_database_locked
    def get_player_dossier(self, player: str) -> dict[str, Any]:
        """Summarize a player's imported games, including explicitly mapped name aliases."""
        canonical = player.strip()
        if not canonical:
            raise ValueError("Enter a player name for the dossier.")
        names = [canonical, *self.get_player_aliases(canonical)]
        marks = ",".join("?" for _ in names)
        rows = self.connection.execute(
            f"SELECT id,white,black,white_elo,black_elo,date,result,opening,eco FROM games "
            f"WHERE white COLLATE NOCASE IN ({marks}) OR black COLLATE NOCASE IN ({marks})",
            (*names, *names),
        ).fetchall()
        totals = Counter()
        years: dict[str, Counter] = {}
        openings: Counter = Counter()
        opponents: dict[str, Counter] = {}
        recent = []
        ratings = []
        name_set = {item.casefold() for item in names}
        for row in rows:
            color = "white" if (row["white"] or "").casefold() in name_set else "black"
            opponent = row["black"] if color == "white" else row["white"]
            result = row["result"] or "*"
            outcome = ("wins" if (result == "1-0" and color == "white") or (result == "0-1" and color == "black")
                       else "losses" if (result == "0-1" and color == "white") or (result == "1-0" and color == "black")
                       else "draws" if result == "1/2-1/2" else "unfinished")
            totals["games"] += 1
            totals[outcome] += 1
            raw_date = (row["date"] or "").replace(".", "-")
            year = raw_date[:4] if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_date) else "Unknown year"
            years.setdefault(year, Counter())[outcome] += 1
            years[year]["games"] += 1
            openings[(row["opening"] or row["eco"] or "Unknown opening").strip()] += 1
            if opponent:
                opponents.setdefault(opponent, Counter())[outcome] += 1
                opponents[opponent]["games"] += 1
            own_rating = row["white_elo"] if color == "white" else row["black_elo"]
            if own_rating:
                ratings.append(int(own_rating))
            recent.append({key: row[key] for key in ("id", "white", "black", "date", "result", "opening", "eco")})
        decided = totals["wins"] + totals["draws"] + totals["losses"]
        return {
            "player": canonical, "aliases": names[1:], "totals": dict(totals),
            "score_percent": round((totals["wins"] + totals["draws"] / 2) * 100 / decided, 1) if decided else None,
            "average_rating": round(sum(ratings) / len(ratings)) if ratings else None,
            "years": [{"year": key, **dict(value)} for key, value in sorted(years.items(), reverse=True)],
            "openings": [{"opening": key, "games": count} for key, count in openings.most_common(20)],
            "opponents": [{"opponent": key, **dict(value)} for key, value in sorted(opponents.items(), key=lambda item: (-item[1]["games"], item[0].casefold()))[:20]],
            "recent_games": sorted(recent, key=lambda item: (item["date"] or "", item["id"]), reverse=True)[:20],
        }

    @_database_locked
    def save_library_search(self, name: str, query: dict[str, Any]) -> int:
        name = name.strip()
        allowed = {"query", "result", "date_from", "date_to", "min_rating", "max_rating", "time_control",
                   "player_color", "tag", "collection_id", "tournament_id", "rated", "reviewed", "sort_by"}
        if not name or len(name) > 100 or not isinstance(query, dict) or set(query) - allowed:
            raise ValueError("Enter a name up to 100 characters and a valid saved library filter.")
        args = {key: value for key, value in query.items() if key in allowed - {"query"}}
        self.search_games(str(query.get("query", "")), limit=1, **args)
        try:
            with self.connection:
                cursor = self.connection.execute("INSERT INTO library_saved_searches(name,query_json) VALUES (?,?)",
                                                 (name, json.dumps(query, ensure_ascii=False, sort_keys=True)))
        except sqlite3.IntegrityError as exc:
            raise ValueError("A saved search with that name already exists.") from exc
        return int(cursor.lastrowid)

    @_database_locked
    def get_library_saved_searches(self) -> list[dict[str, Any]]:
        result = []
        for row in self.connection.execute("SELECT id,name,query_json FROM library_saved_searches ORDER BY name COLLATE NOCASE"):
            try:
                query = json.loads(row["query_json"])
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(query, dict):
                result.append({"id": row["id"], "name": row["name"], "query": query})
        return result

    @_database_locked
    def delete_library_saved_search(self, search_id: int) -> None:
        with self.connection:
            cursor = self.connection.execute("DELETE FROM library_saved_searches WHERE id=?", (int(search_id),))
        if cursor.rowcount != 1:
            raise KeyError(f"No saved search has ID {search_id}.")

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
                    if version < 1 or version > ADDITIVE_COMPAT_SCHEMA_VERSION:
                        raise ValueError(
                            f"Backup schema {version} is not supported (expected 1 through "
                            f"{ADDITIVE_COMPAT_SCHEMA_VERSION})."
                        )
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
            "repertoire_entries": {"id", "name", "eco", "color", "moves_san", "notes", "practice_count"},
            "repertoire_practice_sessions": {"id", "repertoire_id", "attempted_moves", "errors", "elapsed_ms", "completed"},
            "game_tags": {"game_id", "tag"},
            "game_collections": {"id", "name", "description"},
            "collection_games": {"collection_id", "game_id"},
            "tournaments": {"id", "name", "player", "start_date", "end_date"},
            "tournament_games": {"tournament_id", "game_id", "round_label", "status"},
            "tournament_rounds": {"tournament_id", "round_label", "opponent", "color", "result", "status", "game_id"},
            "training_positions": {"id", "fen", "prompt", "solution_san", "source_game_id", "source_ply", "theme"},
            "training_attempts": {"id", "position_id", "attempted_san", "solved", "duration_ms"},
            "coach_journal": {"id", "kind", "title", "body", "status", "game_id", "fen"},
            "lesson_progress": {"lesson_id", "attempts", "correct_answers", "completed", "completed_at"},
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
                opening = opening or match.name
                eco = eco or match.eco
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
            f"""SELECT e.*,COUNT(ps.id) AS practice_sessions,
                    SUM(CASE WHEN ps.completed=1 THEN 1 ELSE 0 END) AS completed_practices,
                    COALESCE(SUM(ps.attempted_moves),0) AS practiced_moves,
                    COALESCE(SUM(ps.errors),0) AS practice_errors
                FROM repertoire_entries e LEFT JOIN repertoire_practice_sessions ps ON ps.repertoire_id=e.id
                WHERE {where} GROUP BY e.id ORDER BY e.name COLLATE NOCASE, e.color, e.id""",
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
    def update_repertoire_notes(self, entry_id: int, notes: str) -> None:
        if len(notes) > 12000:
            raise ValueError("Opening preparation notes may contain at most 12,000 characters.")
        with self.connection:
            cursor = self.connection.execute("UPDATE repertoire_entries SET notes=? WHERE id=?", (notes.strip(), entry_id))
        if not cursor.rowcount:
            raise KeyError(f"No repertoire line has ID {entry_id}.")

    @_database_locked
    def record_repertoire_practice(self, entry_id: int, attempted_moves: int, errors: int, elapsed_ms: int,
                                   *, completed: bool) -> None:
        if attempted_moves < 0 or errors < 0 or errors > attempted_moves or elapsed_ms < 0:
            raise ValueError("Practice totals must be non-negative and errors cannot exceed attempted moves.")
        with self.connection:
            cursor = self.connection.execute(
                "UPDATE repertoire_entries SET practice_count=practice_count+1, last_practiced=CURRENT_TIMESTAMP WHERE id=?",
                (entry_id,),
            )
            if cursor.rowcount:
                self.connection.execute("""
                    INSERT INTO repertoire_practice_sessions(repertoire_id,attempted_moves,errors,elapsed_ms,completed)
                    VALUES (?,?,?,?,?)
                """, (entry_id,attempted_moves,errors,elapsed_ms,int(completed)))
        if not cursor.rowcount:
            raise KeyError(f"No repertoire line has ID {entry_id}.")

    @_database_locked
    def get_game_tags(self, game_id: int) -> list[str]:
        return [row[0] for row in self.connection.execute(
            "SELECT tag FROM game_tags WHERE game_id=? ORDER BY tag COLLATE NOCASE", (game_id,)
        )]

    @_database_locked
    def tag_games(self, game_ids: list[int], tags: list[str]) -> None:
        ids = list(dict.fromkeys(int(item) for item in game_ids))
        clean = list(dict.fromkeys(item.strip() for item in tags if item.strip()))
        if not ids:
            raise ValueError("Select at least one saved game to tag.")
        if any(len(tag) > 40 for tag in clean) or len(clean) > 20:
            raise ValueError("Use up to 20 tags, each no longer than 40 characters.")
        with self.connection:
            for game_id in ids:
                self.connection.execute("DELETE FROM game_tags WHERE game_id=?", (game_id,))
                self.connection.executemany("INSERT OR IGNORE INTO game_tags(game_id,tag) VALUES (?,?)",
                                            ((game_id, tag) for tag in clean))

    @_database_locked
    def list_game_tags(self) -> list[str]:
        return [row[0] for row in self.connection.execute(
            "SELECT DISTINCT tag FROM game_tags ORDER BY tag COLLATE NOCASE"
        )]

    @_database_locked
    def create_collection(self, name: str, description: str = "") -> int:
        name = name.strip()
        if not name or len(name) > 100 or len(description) > 2000:
            raise ValueError("Enter a collection name up to 100 characters and a description up to 2,000 characters.")
        try:
            with self.connection:
                cursor = self.connection.execute(
                    "INSERT INTO game_collections(name,description) VALUES (?,?)", (name, description.strip())
                )
        except sqlite3.IntegrityError as exc:
            raise ValueError("A collection with that name already exists.") from exc
        return int(cursor.lastrowid)

    @_database_locked
    def get_collections(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.connection.execute("""
            SELECT c.id,c.name,c.description,COUNT(cg.game_id) AS game_count
            FROM game_collections c LEFT JOIN collection_games cg ON cg.collection_id=c.id
            GROUP BY c.id ORDER BY c.name COLLATE NOCASE
        """)]

    @_database_locked
    def assign_games_to_collection(self, collection_id: int, game_ids: list[int], *, add: bool = True) -> None:
        ids = list(dict.fromkeys(int(item) for item in game_ids))
        if not ids:
            raise ValueError("Select at least one saved game.")
        with self.connection:
            for game_id in ids:
                if add:
                    self.connection.execute("INSERT OR IGNORE INTO collection_games(collection_id,game_id) VALUES (?,?)",
                                            (collection_id, game_id))
                else:
                    self.connection.execute("DELETE FROM collection_games WHERE collection_id=? AND game_id=?",
                                            (collection_id, game_id))

    @_database_locked
    def delete_collection(self, collection_id: int) -> None:
        with self.connection:
            self.connection.execute("DELETE FROM game_collections WHERE id=?", (collection_id,))

    @_database_locked
    def find_duplicate_games(self) -> list[list[dict[str, Any]]]:
        """Find likely duplicate records by exact starting position and full mainline."""
        rows = self.connection.execute("""
            SELECT g.id,g.white,g.black,g.date,g.initial_fen,g.result,m.san
            FROM games g LEFT JOIN moves m ON m.game_id=g.id ORDER BY g.id,m.ply
        """)
        fingerprints: dict[str, list[dict[str, Any]]] = {}
        current_id = None
        current = None
        digest = None

        def finish_game():
            if current is not None and digest is not None:
                fingerprints.setdefault(digest.hexdigest(), []).append(current)

        for row in rows:
            if row["id"] != current_id:
                finish_game()
                current_id = row["id"]
                current = {key: row[key] for key in ("id","white","black","date","initial_fen","result")}
                digest = hashlib.sha256()
                header = "\0".join(((row["white"] or "").casefold(), (row["black"] or "").casefold(),
                                     row["date"] or "", row["result"] or "*", row["initial_fen"], "\0"))
                digest.update(header.encode("utf-8"))
            if row["san"]:
                digest.update(row["san"].encode("utf-8"))
                digest.update(b"\0")
        finish_game()
        return [items for items in fingerprints.values() if len(items) > 1]

    @_database_locked
    def merge_duplicate_games(self, keep_id: int, duplicate_ids: list[int]) -> int:
        ids = [item for item in dict.fromkeys(map(int, duplicate_ids)) if item != keep_id]
        with self.connection:
            for duplicate_id in ids:
                for table, key in (("game_tags", "game_id"), ("collection_games", "game_id")):
                    rows = self.connection.execute(f"SELECT * FROM {table} WHERE {key}=?", (duplicate_id,)).fetchall()
                    if table == "game_tags":
                        self.connection.executemany("INSERT OR IGNORE INTO game_tags(game_id,tag) VALUES (?,?)",
                                                    ((keep_id, row["tag"]) for row in rows))
                    else:
                        self.connection.executemany("INSERT OR IGNORE INTO collection_games(collection_id,game_id) VALUES (?,?)",
                                                    ((row["collection_id"], keep_id) for row in rows))
                tournament_links = self.connection.execute(
                    "SELECT tournament_id,round_label,opponent,status FROM tournament_games WHERE game_id=?", (duplicate_id,)
                ).fetchall()
                self.connection.executemany("""
                    INSERT INTO tournament_games(tournament_id,game_id,round_label,opponent,status)
                    VALUES (?,?,?,?,?) ON CONFLICT(tournament_id,game_id) DO NOTHING
                """, ((row["tournament_id"],keep_id,row["round_label"],row["opponent"],row["status"])
                      for row in tournament_links))
                self.connection.execute("""
                    INSERT OR IGNORE INTO analysis(game_id,ply,depth,score_cp,mate_plies,best_move,principal_variation)
                    SELECT ?,ply,depth,score_cp,mate_plies,best_move,principal_variation FROM analysis WHERE game_id=?
                """, (keep_id,duplicate_id))
                self.connection.execute("""
                    INSERT OR IGNORE INTO analysis_candidates(game_id,ply,depth,rank,score_cp,mate_plies,san,principal_variation,perspective,created_at)
                    SELECT ?,ply,depth,rank,score_cp,mate_plies,san,principal_variation,perspective,created_at
                    FROM analysis_candidates WHERE game_id=?
                """, (keep_id,duplicate_id))
                self.connection.execute("""
                    INSERT OR IGNORE INTO move_reviews(game_id,ply,depth,san,mover,best_move,score_before,score_after,
                        loss_cp,classification,principal_variation,created_at)
                    SELECT ?,ply,depth,san,mover,best_move,score_before,score_after,loss_cp,classification,
                        principal_variation,created_at FROM move_reviews WHERE game_id=?
                """, (keep_id,duplicate_id))
                self.connection.execute("""
                    INSERT INTO annotations(game_id,ply,author,body,created_at)
                    SELECT ?,a.ply,a.author,a.body,a.created_at FROM annotations a WHERE a.game_id=?
                      AND NOT EXISTS (SELECT 1 FROM annotations k WHERE k.game_id=? AND k.ply=a.ply
                                      AND k.author=a.author AND k.body=a.body)
                """, (keep_id,duplicate_id,keep_id))
                self.connection.execute("UPDATE coaching_sessions SET game_id=? WHERE game_id=?", (keep_id, duplicate_id))
                self.connection.execute("UPDATE tournament_rounds SET game_id=? WHERE game_id=?", (keep_id, duplicate_id))
                self.connection.execute("UPDATE repertoire_entries SET source_game_id=? WHERE source_game_id=?", (keep_id, duplicate_id))
                self.connection.execute("UPDATE coach_journal SET game_id=? WHERE game_id=?", (keep_id, duplicate_id))
                self.connection.execute("UPDATE training_positions SET source_game_id=? WHERE source_game_id=?", (keep_id, duplicate_id))
                self.connection.execute("DELETE FROM games WHERE id=?", (duplicate_id,))
        return len(ids)

    @_database_locked
    def save_training_position(self, fen: str, prompt: str, solution_san: list[str], *,
                                source_game_id: int | None = None, source_ply: int | None = None,
                                theme: str = "Tactics") -> int:
        board = chess.Board(fen)
        if not board.is_valid():
            raise ValueError("Training position is not a valid standard chess position.")
        prompt = prompt.strip()
        if not prompt or len(prompt) > 500:
            raise ValueError("Exercise prompt must contain 1 to 500 characters.")
        if theme not in {"Tactics", "Endgame", "Strategy", "Defense", "Calculation", "Proof Game", "Other"}:
            raise ValueError("Choose a supported training theme.")
        if not solution_san or len(solution_san) > 40:
            raise ValueError("Provide a solution line of 1 to 40 legal moves.")
        canonical = []
        try:
            for san in solution_san:
                move = board.parse_san(san)
                canonical.append(board.san(move))
                board.push(move)
        except ValueError as exc:
            raise ValueError(f"Solution contains an illegal move: {san}") from exc
        with self.connection:
            cursor = self.connection.execute("""
                INSERT INTO training_positions(fen,prompt,solution_san,source_game_id,source_ply,theme)
                VALUES (?,?,?,?,?,?)
            """, (chess.Board(fen).fen(), prompt, json.dumps(canonical), source_game_id, source_ply, theme))
        return int(cursor.lastrowid)

    @_database_locked
    def get_training_positions(self) -> list[dict[str, Any]]:
        rows = self.connection.execute("""
            SELECT p.*,g.white,g.black,g.date,
                   COUNT(a.id) AS attempts,SUM(CASE WHEN a.solved=1 THEN 1 ELSE 0 END) AS successes
            FROM training_positions p LEFT JOIN games g ON g.id=p.source_game_id
            LEFT JOIN training_attempts a ON a.position_id=p.id
            GROUP BY p.id ORDER BY p.created_at DESC,p.id DESC
        """).fetchall()
        entries = [dict(row) for row in rows]
        for item in entries:
            item["solution_san"] = json.loads(item["solution_san"])
            item["successes"] = item["successes"] or 0
        return entries

    @_database_locked
    def record_training_attempt(self, position_id: int, attempted_san: str, solved: bool, duration_ms: int) -> None:
        if duration_ms < 0:
            raise ValueError("Attempt duration cannot be negative.")
        position = self.connection.execute(
            "SELECT fen,solution_san FROM training_positions WHERE id=?", (position_id,)
        ).fetchone()
        if position is None:
            raise KeyError(f"No training exercise has ID {position_id}.")
        board = chess.Board(position["fen"])
        try:
            move = board.parse_san(attempted_san)
        except ValueError as exc:
            raise ValueError("Training attempts must be legal SAN moves in the saved position.") from exc
        canonical = board.san(move)
        expected = json.loads(position["solution_san"])[0]
        if bool(solved) != (canonical == expected):
            raise ValueError("The attempt result does not match the saved exercise solution.")
        with self.connection:
            self.connection.execute("""
                INSERT INTO training_attempts(position_id,attempted_san,solved,duration_ms) VALUES (?,?,?,?)
            """, (position_id, canonical, int(bool(solved)), duration_ms))

    @_database_locked
    def record_proof_game_attempt(self, position_id: int, attempted_line: list[str],
                                  solved: bool, duration_ms: int) -> None:
        """Save a completed proof-game attempt after validating both legal lines."""
        if duration_ms < 0:
            raise ValueError("Attempt duration cannot be negative.")
        position = self.connection.execute(
            "SELECT fen,solution_san,theme FROM training_positions WHERE id=?", (position_id,)
        ).fetchone()
        if position is None:
            raise KeyError(f"No training exercise has ID {position_id}.")
        if position["theme"] != "Proof Game":
            raise ValueError("This exercise is not a proof-game reconstruction.")
        if position["fen"] != chess.STARTING_FEN:
            raise ValueError("Proof-game exercises must begin from the standard position.")
        expected_line = json.loads(position["solution_san"])
        expected = replay_proof_line(expected_line)
        actual = replay_proof_line(attempted_line)
        if len(attempted_line) != len(expected_line):
            raise ValueError("A proof-game attempt must use the exercise's exact number of individual moves.")
        matches = same_proof_position(actual, expected)
        if bool(solved) != matches:
            raise ValueError("The proof-game result does not match the final board position.")
        canonical_line = []
        board = chess.Board()
        for san in attempted_line:
            move = board.parse_san(san)
            canonical_line.append(board.san(move))
            board.push(move)
        with self.connection:
            self.connection.execute("""
                INSERT INTO training_attempts(position_id,attempted_san,solved,duration_ms)
                VALUES (?,?,?,?)
            """, (position_id, " ".join(canonical_line), int(matches), duration_ms))

    @_database_locked
    def get_training_attempt_history(self, position_id: int, limit: int = 20) -> list[dict[str, Any]]:
        if not 1 <= limit <= 100:
            raise ValueError("Choose between 1 and 100 recent practice attempts.")
        return [dict(row) for row in self.connection.execute("""
            SELECT attempted_san,solved,duration_ms,attempted_at FROM training_attempts
            WHERE position_id=? ORDER BY id DESC LIMIT ?
        """, (position_id,limit))]

    @_database_locked
    def delete_training_position(self, position_id: int) -> None:
        with self.connection:
            self.connection.execute("DELETE FROM training_positions WHERE id=?", (position_id,))

    @_database_locked
    def generate_training_exercises_from_reviews(self, *, game_id: int | None = None,
                                                  player: str | None = None, limit: int = 100) -> int:
        """Create board-ready exercises from distinct, engine-reviewed critical moves."""
        if not 1 <= limit <= 1000:
            raise ValueError("Generate between 1 and 1,000 exercises at a time.")
        params: list[Any] = []
        game_filter = ""
        player_filter = ""
        if game_id is not None:
            game_filter = "AND g.id=?"
            params.append(int(game_id))
        if player and player.strip():
            player_filter = "AND ((g.white=? COLLATE NOCASE AND r.mover='White') OR " \
                            "(g.black=? COLLATE NOCASE AND r.mover='Black'))"
            params.extend((player.strip(), player.strip()))
        params.append(limit)
        rows = self.connection.execute(f"""
            SELECT g.id AS game_id,g.initial_fen,g.white,g.black,r.ply,r.mover,r.san,
                   r.best_move,r.principal_variation,r.classification,r.loss_cp,
                   CASE WHEN r.ply<=1 THEN g.initial_fen ELSE
                       (SELECT m.fen FROM moves m WHERE m.game_id=g.id AND m.ply=r.ply-1)
                   END AS before_fen
            FROM move_reviews r JOIN games g ON g.id=r.game_id
            WHERE r.depth=(SELECT MAX(r2.depth) FROM move_reviews r2
                           WHERE r2.game_id=r.game_id AND r2.ply=r.ply)
              AND r.classification IN ('Inaccuracy threshold','Mistake threshold',
                                       'Blunder threshold','Missed winning opportunity',
                                       'Mate evaluation worsened')
              AND NOT EXISTS (SELECT 1 FROM training_positions p
                              WHERE p.source_game_id=g.id AND p.source_ply=r.ply-1)
              {game_filter}
              {player_filter}
            ORDER BY CASE r.classification WHEN 'Blunder threshold' THEN 0
                 WHEN 'Missed winning opportunity' THEN 1 WHEN 'Mate evaluation worsened' THEN 2
                 WHEN 'Mistake threshold' THEN 3 ELSE 4 END,
                 COALESCE(r.loss_cp,0) DESC,r.game_id DESC,r.ply
            LIMIT ?
        """, params).fetchall()
        created = 0
        with self.connection:
            for row in rows:
                if not row["before_fen"] or not row["best_move"]:
                    continue
                variation = (row["principal_variation"] or "").split()[:30]
                line = [row["best_move"]]
                if variation and variation[0] == row["best_move"]:
                    line = variation
                board = chess.Board(row["before_fen"])
                if not board.is_valid():
                    continue
                no_queens = not board.pieces(chess.QUEEN, chess.WHITE) and not board.pieces(chess.QUEEN, chess.BLACK)
                non_pawn_material = sum(
                    len(board.pieces(piece_type, color)) * value
                    for piece_type, value in ((chess.ROOK,5),(chess.BISHOP,3),(chess.KNIGHT,3))
                    for color in (chess.WHITE,chess.BLACK)
                )
                theme = ("Endgame" if no_queens and non_pawn_material <= 13 else
                         "Tactics" if row["classification"] in {"Blunder threshold","Missed winning opportunity","Mate evaluation worsened"}
                         else "Calculation")
                mover = row["mover"] or ("White" if board.turn else "Black")
                prompt = f"Find the best move for {mover} in this position."
                try:
                    self.save_training_position(
                        row["before_fen"],prompt,line,source_game_id=int(row["game_id"]),
                        source_ply=max(0,int(row["ply"])-1),theme=theme,
                    )
                except (ValueError,sqlite3.Error):
                    # A malformed imported review must not prevent exercises from
                    # being made from other valid, saved review positions.
                    continue
                created += 1
        return created

    @_database_locked
    def generate_proof_game_exercises_from_reviews(self, *, game_id: int | None = None,
                                                    player: str | None = None, limit: int = 100) -> int:
        """Create one standard-start reconstruction exercise per reviewed game."""
        if not 1 <= limit <= 1000:
            raise ValueError("Generate between 1 and 1,000 proof-game exercises at a time.")
        params: list[Any] = []
        game_filter = ""
        player_filter = ""
        if game_id is not None:
            game_filter = "AND g.id=?"
            params.append(int(game_id))
        if player and player.strip():
            player_filter = "AND ((g.white=? COLLATE NOCASE AND r.mover='White') OR " \
                            "(g.black=? COLLATE NOCASE AND r.mover='Black'))"
            params.extend((player.strip(), player.strip()))
        params.append(limit)
        rows = self.connection.execute(f"""
            WITH critical_reviews AS (
                SELECT g.id AS game_id,r.ply,
                       ROW_NUMBER() OVER (
                           PARTITION BY g.id
                           ORDER BY CASE r.classification
                               WHEN 'Blunder threshold' THEN 0
                               WHEN 'Missed winning opportunity' THEN 1
                               WHEN 'Mate evaluation worsened' THEN 2
                               WHEN 'Mistake threshold' THEN 3 ELSE 4 END,
                               COALESCE(r.loss_cp,0) DESC,r.ply
                       ) AS priority
                FROM games g JOIN move_reviews r ON r.game_id=g.id
                WHERE g.initial_fen=? AND r.ply BETWEEN 4 AND 40
                  AND r.depth=(SELECT MAX(r2.depth) FROM move_reviews r2
                               WHERE r2.game_id=r.game_id AND r2.ply=r.ply)
                  AND r.classification IN ('Inaccuracy threshold','Mistake threshold',
                                           'Blunder threshold','Missed winning opportunity',
                                           'Mate evaluation worsened')
                  AND NOT EXISTS (SELECT 1 FROM training_positions p
                                  WHERE p.source_game_id=g.id AND p.theme='Proof Game')
                  {game_filter}
                  {player_filter}
            )
            SELECT game_id,ply FROM critical_reviews WHERE priority=1
            ORDER BY game_id DESC LIMIT ?
        """, [chess.STARTING_FEN, *params]).fetchall()
        created = 0
        for row in rows:
            game_id_value = int(row["game_id"])
            target_ply = int(row["ply"])
            moves = self.get_game_moves(game_id_value)
            if target_ply > len(moves):
                continue
            line = [move["san"] for move in moves[:target_ply]]
            try:
                replay_proof_line(line)
                # The accessible two-square practice board promotes to a queen.
                # Do not create source targets that require an underpromotion.
                if any(re.search(r"=[RBN](?:[+#]?)$", san) for san in line):
                    continue
                turns, extra = divmod(target_ply, 2)
                count = (f"after {turns} full moves" if not extra else
                         f"after {turns} full moves and White's next move")
                prompt = f"Reconstruct this recorded position from the starting board {count}."
                self.save_training_position(
                    chess.STARTING_FEN, prompt, line,
                    source_game_id=game_id_value, source_ply=target_ply, theme="Proof Game",
                )
            except (ValueError, sqlite3.Error):
                # A malformed game or review must not prevent other exercises.
                continue
            created += 1
        return created

    @_database_locked
    def get_player_review_profile(self, player: str, *, limit: int = 5000) -> dict[str, Any]:
        """Summarize saved Stockfish review evidence for one imported player."""
        name = player.strip()
        if not name:
            raise ValueError("Choose a player name.")
        if not 1 <= limit <= 20000:
            raise ValueError("Review profile limit must be from 1 through 20,000 positions.")
        rows = self.connection.execute("""
            SELECT g.id AS game_id,g.white,g.black,g.opening,g.eco,r.ply,r.mover,r.san,r.best_move,
                   r.loss_cp,r.classification,r.depth
            FROM move_reviews r JOIN games g ON g.id=r.game_id
            WHERE ((g.white=? COLLATE NOCASE AND r.mover='White')
                OR (g.black=? COLLATE NOCASE AND r.mover='Black'))
              AND r.depth=(SELECT MAX(r2.depth) FROM move_reviews r2
                           WHERE r2.game_id=r.game_id AND r2.ply=r.ply)
            ORDER BY r.game_id DESC,r.ply LIMIT ?
        """, (name, name, limit)).fetchall()
        counts: Counter[str] = Counter()
        losses: dict[str, list[int]] = {}
        openings: Counter[str] = Counter()
        blunders = []
        for row in rows:
            classification = str(row["classification"] or "Unclassified")
            counts[classification] += 1
            if row["loss_cp"] is not None:
                losses.setdefault(classification, []).append(max(0, int(row["loss_cp"])))
            if row["opening"] or row["eco"]:
                openings[str(row["opening"] or row["eco"])] += 1
            if classification in {"Inaccuracy threshold", "Mistake threshold", "Blunder threshold",
                                  "Missed winning opportunity", "Mate evaluation worsened"}:
                blunders.append(dict(row))
        return {
            "player": name, "positions_reviewed": len(rows), "classifications": dict(counts),
            "average_loss_cp": {key: round(sum(values) / len(values)) for key, values in losses.items() if values},
            "reviewed_openings": openings.most_common(8), "critical_moves": blunders[:100],
        }

    @_database_locked
    def save_journal_entry(self, kind: str, title: str, body: str = "", *, due_date: str | None = None,
                           game_id: int | None = None, fen: str | None = None) -> int:
        if kind not in {"note", "goal"}:
            raise ValueError("Journal entry kind must be a note or goal.")
        title, body = title.strip(), body.strip()
        if not title or len(title) > 160 or len(body) > 12000:
            raise ValueError("Enter a title up to 160 characters and text up to 12,000 characters.")
        if due_date:
            try:
                due_date = date.fromisoformat(due_date).isoformat()
            except ValueError as exc:
                raise ValueError("Goal dates must use YYYY-MM-DD.") from exc
        if fen:
            board = chess.Board(fen)
            if not board.is_valid():
                raise ValueError("Journal position is not a valid standard chess position.")
            fen = board.fen()
        with self.connection:
            cursor = self.connection.execute("""
                INSERT INTO coach_journal(kind,title,body,due_date,game_id,fen)
                VALUES (?,?,?,?,?,?)
            """, (kind,title,body,due_date,game_id,fen))
        return int(cursor.lastrowid)

    @_database_locked
    def get_journal_entries(self, kind: str | None = None) -> list[dict[str, Any]]:
        if kind not in {None,"note","goal"}:
            raise ValueError("Choose notes or goals.")
        if kind:
            rows = self.connection.execute("SELECT * FROM coach_journal WHERE kind=? ORDER BY status,due_date,id DESC", (kind,))
        else:
            rows = self.connection.execute("SELECT * FROM coach_journal ORDER BY status,kind,due_date,id DESC")
        return [dict(row) for row in rows]

    @_database_locked
    def set_journal_status(self, entry_id: int, status: str) -> None:
        if status not in {"open","done"}:
            raise ValueError("Journal status must be open or done.")
        with self.connection:
            self.connection.execute("UPDATE coach_journal SET status=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                                    (status, entry_id))

    @_database_locked
    def delete_journal_entry(self, entry_id: int) -> None:
        with self.connection:
            self.connection.execute("DELETE FROM coach_journal WHERE id=?", (entry_id,))

    @_database_locked
    def create_tournament(self, name: str, *, site: str = "", start_date: str | None = None,
                          end_date: str | None = None, player: str = "", notes: str = "") -> int:
        name = name.strip()
        if not name or len(name) > 160 or len(site) > 160 or len(player) > 100 or len(notes) > 12000:
            raise ValueError("Enter a tournament name up to 160 characters; field lengths are limited.")
        normalized_dates = []
        for value in (start_date, end_date):
            try:
                normalized_dates.append(date.fromisoformat(value).isoformat() if value else None)
            except ValueError as exc:
                raise ValueError("Tournament dates must use YYYY-MM-DD.") from exc
        if normalized_dates[0] and normalized_dates[1] and normalized_dates[1] < normalized_dates[0]:
            raise ValueError("Tournament end date must not be before its start date.")
        with self.connection:
            cursor = self.connection.execute("""
                INSERT INTO tournaments(name,site,start_date,end_date,player,notes) VALUES (?,?,?,?,?,?)
            """, (name,site.strip(),*normalized_dates,player.strip(),notes.strip()))
        return int(cursor.lastrowid)

    @_database_locked
    def get_tournaments(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.connection.execute("""
            SELECT t.*,COUNT(r.id) AS rounds,
                   SUM(CASE WHEN r.status IN ('played','reviewed') THEN 1 ELSE 0 END) AS played_rounds
            FROM tournaments t LEFT JOIN tournament_rounds r ON r.tournament_id=t.id
            GROUP BY t.id ORDER BY COALESCE(t.start_date,'9999-12-31') DESC,t.id DESC
        """)]

    @_database_locked
    def get_tournament_rounds(self, tournament_id: int) -> list[dict[str, Any]]:
        return [dict(row) for row in self.connection.execute("""
            SELECT r.*,g.white,g.black,g.result AS game_result FROM tournament_rounds r
            LEFT JOIN games g ON g.id=r.game_id WHERE r.tournament_id=?
            ORDER BY r.id
        """, (tournament_id,))]

    @_database_locked
    def save_tournament_round(self, tournament_id: int, round_label: str, opponent: str, *,
                              color: str | None = None, result: str = '*', status: str = 'scheduled',
                              game_id: int | None = None, notes: str = '') -> None:
        round_label, opponent = round_label.strip(), opponent.strip()
        if not round_label or len(round_label) > 40 or len(opponent) > 100:
            raise ValueError("Enter a round label up to 40 characters and opponent up to 100 characters.")
        if color not in {None,"white","black"} or result not in {"1-0","0-1","1/2-1/2","*"}:
            raise ValueError("Choose a valid player color and game result.")
        if status not in {"scheduled","played","reviewed"}:
            raise ValueError("Choose scheduled, played, or reviewed status.")
        with self.connection:
            old = self.connection.execute(
                "SELECT game_id FROM tournament_rounds WHERE tournament_id=? AND round_label=?",
                (tournament_id,round_label),
            ).fetchone()
            self.connection.execute("""
                INSERT INTO tournament_rounds(tournament_id,round_label,opponent,color,result,status,game_id,notes)
                VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(tournament_id,round_label) DO UPDATE SET opponent=excluded.opponent,
                    color=excluded.color,result=excluded.result,status=excluded.status,game_id=excluded.game_id,
                    notes=excluded.notes
            """, (tournament_id,round_label,opponent,color,result,status,game_id,notes[:12000]))
            if old and old["game_id"] is not None and old["game_id"] != game_id:
                self.connection.execute("DELETE FROM tournament_games WHERE tournament_id=? AND game_id=?",
                                        (tournament_id,old["game_id"]))
            if game_id is not None:
                self.connection.execute("""
                    INSERT INTO tournament_games(tournament_id,game_id,round_label,opponent,status)
                    VALUES (?,?,?,?,?) ON CONFLICT(tournament_id,game_id) DO UPDATE SET
                    round_label=excluded.round_label,opponent=excluded.opponent,status=excluded.status
                """, (tournament_id,game_id,round_label,opponent,status))

    @_database_locked
    def save_tournament_rounds(self, tournament_id: int, rounds: list[dict[str, Any]]) -> int:
        """Validate and import a bounded round sheet in one SQLite transaction."""
        if not 1 <= len(rounds) <= 5000:
            raise ValueError("Import between 1 and 5,000 tournament round records.")
        normalized = []
        seen = set()
        for item in rounds:
            label = str(item.get("round_label", "")).strip()
            opponent = str(item.get("opponent", "")).strip()
            color = item.get("color")
            result = item.get("result", "*")
            status = item.get("status", "scheduled")
            notes = str(item.get("notes", ""))
            if not label or len(label) > 40 or not opponent or len(opponent) > 100:
                raise ValueError("Round labels must be 1–40 characters and opponent names 1–100 characters.")
            folded = label.casefold()
            if folded in seen:
                raise ValueError(f"Round sheet repeats round label {label!r}.")
            seen.add(folded)
            if color not in {None, "white", "black"} or result not in {"1-0", "0-1", "1/2-1/2", "*"}:
                raise ValueError(f"Round {label} has an invalid color or result.")
            if status not in {"scheduled", "played", "reviewed"} or len(notes) > 12000:
                raise ValueError(f"Round {label} has invalid status or oversized notes.")
            normalized.append((int(tournament_id), label, opponent, color, result, status, notes))
        with self.connection:
            for tournament_id, label, opponent, color, result, status, notes in normalized:
                existing = self.connection.execute(
                    "SELECT round_label FROM tournament_rounds WHERE tournament_id=? AND round_label=? COLLATE NOCASE",
                    (tournament_id, label),
                ).fetchone()
                stored_label = existing["round_label"] if existing else label
                self.connection.execute("""
                    INSERT INTO tournament_rounds(tournament_id,round_label,opponent,color,result,status,game_id,notes)
                    VALUES (?,?,?,?,?,?,NULL,?)
                    ON CONFLICT(tournament_id,round_label) DO UPDATE SET opponent=excluded.opponent,
                        color=excluded.color,result=excluded.result,status=excluded.status,notes=excluded.notes
                """, (tournament_id, stored_label, opponent, color, result, status, notes))
        return len(normalized)

    @_database_locked
    def match_tournament_round_games(self, tournament_id: int) -> dict[str, int]:
        """Link only unambiguous imported games to completed tournament rounds.

        A match requires the event player, exact opponent names, compatible
        color/result, and a game date within the event's known date bounds.
        Ambiguous and incomplete records stay unlinked for manual review.
        """
        event = self.connection.execute(
            "SELECT player,start_date,end_date FROM tournaments WHERE id=?", (int(tournament_id),)
        ).fetchone()
        if event is None:
            raise ValueError("Select a saved tournament before matching games.")
        player = str(event["player"] or "").strip()
        if not player:
            raise ValueError("Set the event's player name before matching saved games to rounds.")
        pending = [dict(row) for row in self.connection.execute("""
            SELECT id,round_label,opponent,color,result,status FROM tournament_rounds
            WHERE tournament_id=? AND game_id IS NULL ORDER BY id
        """, (int(tournament_id),))]
        completed = [item for item in pending if item["status"] in {"played", "reviewed"}]
        scheduled = len(pending) - len(completed)
        if not completed:
            return {"matched": 0, "ambiguous": 0, "unmatched": 0, "scheduled": scheduled}

        def norm(value):
            return str(value or "").strip().casefold()

        opponents = {norm(item["opponent"]) for item in completed}
        if not opponents:
            return {"matched": 0, "ambiguous": 0, "unmatched": len(completed), "scheduled": scheduled}
        start = date.fromisoformat(event["start_date"]) if event["start_date"] else None
        end = date.fromisoformat(event["end_date"]) if event["end_date"] else None
        linked_game_ids = {int(row[0]) for row in self.connection.execute(
            "SELECT game_id FROM tournament_games WHERE tournament_id=?", (int(tournament_id),)
        )}
        candidates: dict[int, list[int]] = {int(item["id"]): [] for item in completed}
        round_by_opponent: dict[str, list[dict[str, Any]]] = {}
        for item in completed:
            round_by_opponent.setdefault(norm(item["opponent"]), []).append(item)
        rows = self.connection.execute("""
            SELECT id,white,black,result,date FROM games
            WHERE white=? COLLATE NOCASE OR black=? COLLATE NOCASE
        """, (player, player))
        for game in rows:
            game_id = int(game["id"])
            if game_id in linked_game_ids:
                continue
            white = norm(game["white"])
            black = norm(game["black"])
            if white == norm(player):
                game_color, opponent = "white", black
            elif black == norm(player):
                game_color, opponent = "black", white
            else:
                continue
            if opponent not in opponents:
                continue
            if start or end:
                raw_date = str(game["date"] or "").replace(".", "-")
                try:
                    game_date = date.fromisoformat(raw_date)
                except ValueError:
                    continue
                if start and game_date < start or end and game_date > end:
                    continue
            for item in round_by_opponent[opponent]:
                if item["color"] and item["color"] != game_color:
                    continue
                if item["result"] != "*" and item["result"] != game["result"]:
                    continue
                matches = candidates[int(item["id"])]
                if len(matches) < 2:
                    matches.append(game_id)

        reverse: dict[int, list[int]] = {}
        for round_id, game_ids in candidates.items():
            for game_id in game_ids:
                reverse.setdefault(game_id, []).append(round_id)
        unique = {round_id: game_ids[0] for round_id, game_ids in candidates.items()
                  if len(game_ids) == 1 and len(reverse.get(game_ids[0], ())) == 1}
        with self.connection:
            for item in completed:
                round_id = int(item["id"])
                game_id = unique.get(round_id)
                if game_id is None:
                    continue
                self.connection.execute(
                    "UPDATE tournament_rounds SET game_id=? WHERE id=? AND game_id IS NULL",
                    (game_id, round_id),
                )
                self.connection.execute("""
                    INSERT INTO tournament_games(tournament_id,game_id,round_label,opponent,status)
                    VALUES (?,?,?,?,?)
                """, (int(tournament_id), game_id, item["round_label"], item["opponent"], item["status"]))
        ambiguous = sum(
            1 for round_id, game_ids in candidates.items()
            if len(game_ids) > 1 or (len(game_ids) == 1 and len(reverse.get(game_ids[0], ())) > 1)
        )
        return {"matched": len(unique), "ambiguous": ambiguous,
                "unmatched": len(completed) - len(unique) - ambiguous, "scheduled": scheduled}

    @_database_locked
    def delete_tournament(self, tournament_id: int) -> None:
        with self.connection:
            self.connection.execute("DELETE FROM tournaments WHERE id=?", (tournament_id,))

    @_database_locked
    def opponent_preparation_summary(self, opponent: str, *, limit: int = 1000) -> str:
        name = opponent.strip()
        if not name:
            raise ValueError("Enter an opponent name.")
        if not 1 <= limit <= 5000:
            raise ValueError("Opponent preparation is limited to 1 through 5,000 imported games.")
        rows = self.connection.execute("""
            SELECT id,white,black,white_elo,black_elo,date,result,opening,eco
            FROM games WHERE white=? COLLATE NOCASE OR black=? COLLATE NOCASE
            ORDER BY date DESC,id DESC LIMIT ?
        """, (name,name,limit)).fetchall()
        if not rows:
            return f"No saved games were found for {name}. Import a PGN database or player history first."
        colors = {"white":0,"black":0}
        outcomes = {"win":0,"draw":0,"loss":0,"unfinished":0}
        openings: dict[str,dict[str,int]] = {}
        ratings=[]
        for row in rows:
            color = "white" if (row["white"] or "").casefold()==name.casefold() else "black"
            colors[color]+=1
            result=row["result"]
            own_win = result == ("1-0" if color=="white" else "0-1")
            outcome="win" if own_win else "draw" if result=="1/2-1/2" else "loss" if result in {"1-0","0-1"} else "unfinished"
            outcomes[outcome]+=1
            opening=row["opening"] or row["eco"] or "Unknown opening"
            group=openings.setdefault(opening,{"games":0,"wins":0,"draws":0,"losses":0})
            group["games"]+=1
            if outcome == "win":
                group["wins"] += 1
            elif outcome == "draw":
                group["draws"] += 1
            elif outcome == "loss":
                group["losses"] += 1
            rating=row["white_elo"] if color=="white" else row["black_elo"]
            if rating:
                ratings.append(int(rating))
        top=sorted(openings.items(),key=lambda pair:(-pair[1]["games"],pair[0].casefold()))[:10]
        lines=[f"Opponent preparation: {name}.",f"Based on {len(rows)} imported games; {colors['white']} as White and {colors['black']} as Black.",
               f"Recorded outcomes: {outcomes['win']} wins, {outcomes['draw']} draws, {outcomes['loss']} losses, {outcomes['unfinished']} unfinished."]
        if ratings:
            lines.append(f"Average recorded rating: {round(sum(ratings)/len(ratings))} across {len(ratings)} games with ratings.")
        lines.append("Most common recorded openings:")
        lines.extend(f"{title}: {stats['games']} games, {stats['wins']} wins, {stats['draws']} draws, {stats['losses']} losses." for title,stats in top)
        ids = [int(row["id"]) for row in rows]
        placeholders = ",".join("?" for _ in ids)
        move_rows = self.connection.execute(
            f"SELECT game_id,ply,san FROM moves WHERE game_id IN ({placeholders}) AND ply<=12 ORDER BY game_id,ply", ids
        ).fetchall()
        by_game: dict[int,dict[int,str]] = {}
        for move in move_rows:
            by_game.setdefault(int(move["game_id"]),{})[int(move["ply"])]=move["san"]
        choices: dict[str,Counter] = {}
        for row in rows:
            game_moves=by_game.get(int(row["id"]),{})
            color="white" if (row["white"] or "").casefold()==name.casefold() else "black"
            if color=="white" and 1 in game_moves:
                key="as White: first move"
                choices.setdefault(key,Counter())[game_moves[1]]+=1
            elif color=="black" and 1 in game_moves and 2 in game_moves:
                key=f"as Black after 1. {game_moves[1]}"
                choices.setdefault(key,Counter())[game_moves[2]]+=1
        if choices:
            lines.append("Most frequent early move choices in the imported sample:")
            for key,counter in sorted(choices.items(),key=lambda pair:(-sum(pair[1].values()),pair[0]))[:8]:
                total=sum(counter.values())
                top_moves=", ".join(f"{san} ({count}/{total})" for san,count in counter.most_common(4))
                lines.append(f"{key}: {top_moves}.")
        lines.append("Use these as historical tendencies, not predictions of the opponent's next move.")
        return "\n".join(lines)

    @_database_locked
    def list_opponent_profiles(self, limit: int = 100) -> list[dict[str, Any]]:
        """List locally imported players that can supply a lightweight style profile."""
        if not 1 <= limit <= 1000:
            raise ValueError("Opponent profile list limit must be between 1 and 1,000.")
        rows = self.connection.execute("""
            SELECT player, SUM(games) AS games FROM (
                SELECT white AS player, COUNT(*) AS games FROM games
                WHERE white IS NOT NULL AND trim(white)!='' GROUP BY white COLLATE NOCASE
                UNION ALL
                SELECT black AS player, COUNT(*) AS games FROM games
                WHERE black IS NOT NULL AND trim(black)!='' GROUP BY black COLLATE NOCASE
            ) GROUP BY player COLLATE NOCASE ORDER BY games DESC, player COLLATE NOCASE LIMIT ?
        """, (limit,)).fetchall()
        profiles = []
        for row in rows:
            name = row["player"]
            model = self.connection.execute(
                "SELECT source_signature FROM player_style_models WHERE player=? COLLATE NOCASE",
                (name,),
            ).fetchone()
            exists = model is not None
            current = self._player_style_signature(name)
            profiles.append({"name": name, "games": int(row["games"]),
                             "model_trained": bool(exists and model["source_signature"] == current),
                             "model_stale": bool(exists and model["source_signature"] != current)})
        return profiles

    def iter_player_style_games(self, player: str) -> Iterator[tuple[str, list[str], chess.Color]]:
        """Stream all saved main lines for one player without buffering a large PGN library."""
        for _game_id, initial_fen, sans, player_color in self.iter_player_style_games_with_ids(player):
            yield initial_fen, sans, player_color

    def iter_player_style_games_with_ids(
        self, player: str, *, after_game_id: int = 0,
    ) -> Iterator[tuple[int, str, list[str], chess.Color]]:
        """Stream one player's games, optionally starting after a known game ID."""
        name = player.strip()
        if not name or after_game_id < 0:
            raise ValueError("Choose a player to train.")
        with self._lock:
            rows = self.connection.execute("""
                SELECT g.id,g.initial_fen,g.white,g.black,m.san
                FROM games g LEFT JOIN moves m ON m.game_id=g.id
                WHERE (g.white=? COLLATE NOCASE OR g.black=? COLLATE NOCASE)
                  AND g.id>?
                ORDER BY g.id,m.ply
            """, (name, name, after_game_id))
            game_id = None
            initial_fen = chess.STARTING_FEN
            player_color = chess.WHITE
            sans: list[str] = []
        while True:
            with self._lock:
                row = rows.fetchone()
            if row is None:
                break
            if game_id is not None and row["id"] != game_id:
                if sans:
                    yield int(game_id), initial_fen, sans, player_color
                sans = []
            if row["id"] != game_id:
                game_id = row["id"]
                initial_fen = row["initial_fen"]
                player_color = chess.WHITE if (row["white"] or "").casefold() == name.casefold() else chess.BLACK
            if row["san"]:
                sans.append(row["san"])
        if sans:
            yield int(game_id), initial_fen, sans, player_color

    @_database_locked
    def get_player_style_model(self, player: str, *, include_stale: bool = False) -> dict[str, Any] | None:
        name = player.strip()
        if not name:
            return None
        row = self.connection.execute(
            "SELECT source_signature,model_json FROM player_style_models WHERE player=? COLLATE NOCASE",
            (name,),
        ).fetchone()
        if row is None or (not include_stale
                           and row["source_signature"] != self._player_style_signature(name)):
            return None
        try:
            model = json.loads(row["model_json"])
            return model if validate_player_style_model(model) else None
        except (TypeError, json.JSONDecodeError):
            return None

    @_database_locked
    def player_style_training_game_count(self, player: str) -> int:
        """Count imported games with moves available for local style training.

        The learner validates each stored SAN sequence and only counts games
        that contain a legal player decision, so this is a readiness estimate;
        the worker remains authoritative about the number of usable games.
        """
        name = player.strip()
        if not name:
            return 0
        row = self.connection.execute("""
            SELECT COUNT(*) FROM games
            WHERE move_count >= 2 AND (white=? COLLATE NOCASE OR black=? COLLATE NOCASE)
        """, (name, name)).fetchone()
        return int(row[0])

    @_database_locked
    def player_style_signature(self, player: str) -> str:
        """Snapshot the imported-game set so background training cannot bless stale data."""
        name = player.strip()
        if not name:
            raise ValueError("Choose a player to train.")
        return self._player_style_signature(name)

    @_database_locked
    def incremental_player_learning_is_safe(self, player: str, previous_signature: str) -> bool:
        """Allow online updates only when the signature change is explained by appended games."""
        name = player.strip()
        try:
            parts = previous_signature.split(":")
            old_count, old_plies, old_max_id = int(parts[0]), int(parts[1]), int(parts[-1])
        except (AttributeError, TypeError, ValueError):
            return False
        current = self.connection.execute("""
            SELECT COUNT(*) AS games,COALESCE(SUM(move_count),0) AS plies,
                   COALESCE(MAX(id),0) AS max_id
            FROM games WHERE white=? COLLATE NOCASE OR black=? COLLATE NOCASE
        """, (name, name)).fetchone()
        added = int(current["games"]) - old_count
        if added <= 0 or int(current["plies"]) < old_plies or int(current["max_id"]) <= old_max_id:
            return False
        rows = self.connection.execute("""
            SELECT COUNT(*) FROM games WHERE id>? AND (white=? COLLATE NOCASE OR black=? COLLATE NOCASE)
        """, (old_max_id, name, name)).fetchone()
        return int(rows[0]) == added

    @_database_locked
    def player_style_source_signature(self, player: str) -> str | None:
        name = player.strip()
        if not name:
            raise ValueError("Choose a player to train.")
        row = self.connection.execute(
            "SELECT source_signature FROM player_style_models WHERE player=? COLLATE NOCASE", (name,)
        ).fetchone()
        return str(row["source_signature"]) if row else None

    @_database_locked
    def has_player_style_games_after(self, player: str, game_id: int) -> bool:
        name = player.strip()
        if not name or game_id < 0:
            return False
        row = self.connection.execute("""
            SELECT 1 FROM games WHERE id>? AND (white=? COLLATE NOCASE OR black=? COLLATE NOCASE) LIMIT 1
        """, (game_id, name, name)).fetchone()
        return row is not None

    @_database_locked
    def stale_player_style_models(self, limit: int = 2) -> list[str]:
        """Return a small, oldest-updated-first batch of trained models due for refresh."""
        if not 1 <= limit <= 10:
            raise ValueError("Automatic player learning is limited to 1 through 10 models per batch.")
        rows = self.connection.execute(
            "SELECT player,source_signature FROM player_style_models ORDER BY updated_at,player COLLATE NOCASE"
        ).fetchall()
        stale = []
        for row in rows:
            player = str(row["player"])
            if row["source_signature"] != self._player_style_signature(player):
                stale.append(player)
                if len(stale) >= limit:
                    break
        return stale

    @_database_locked
    def player_progress_trend_report(self, player: str, *, window_games: int = 10) -> str:
        """Compare recent per-game review loss with the preceding sample, using SQL aggregates."""
        name = player.strip()
        if not name:
            raise ValueError("Choose a player name.")
        if not 2 <= window_games <= 50:
            raise ValueError("The progress window must contain 2 through 50 games.")
        rows = self.connection.execute("""
            SELECT g.id AS game_id,COALESCE(g.date,'') AS game_date,
                   SUM(r.loss_cp) AS total_loss,
                   COUNT(r.loss_cp) AS scored_positions,
                   SUM(CASE WHEN r.classification IN (
                       'Inaccuracy threshold','Mistake threshold','Blunder threshold',
                       'Missed winning opportunity','Mate evaluation worsened') THEN 1 ELSE 0 END) AS errors,
                   COUNT(*) AS positions
            FROM move_reviews r JOIN games g ON g.id=r.game_id
            WHERE ((g.white=? COLLATE NOCASE AND r.mover='White')
                OR (g.black=? COLLATE NOCASE AND r.mover='Black'))
              AND r.depth=(SELECT MAX(r2.depth) FROM move_reviews r2
                           WHERE r2.game_id=r.game_id AND r2.ply=r.ply)
            GROUP BY g.id
            ORDER BY game_date DESC,g.id DESC LIMIT ?
        """, (name, name, window_games * 2)).fetchall()
        if len(rows) < 4:
            return (f"Progress trend for {name}: review at least four of their games to compare "
                    "recent performance with the earlier baseline.")
        recent = rows[:window_games]
        earlier = rows[window_games:window_games * 2]
        if len(earlier) < 2:
            return (f"Progress trend for {name}: there are {len(rows)} reviewed games. "
                    f"Review more games to fill both {window_games}-game comparison windows.")

        def summarize(sample):
            positions = sum(int(row["positions"]) for row in sample)
            scored_positions = sum(int(row["scored_positions"]) for row in sample)
            total_loss = sum(float(row["total_loss"] or 0) for row in sample)
            error_count = sum(int(row["errors"]) for row in sample)
            error_rate = (100.0 * error_count / positions) if positions else 0.0
            mean_loss = total_loss / scored_positions if scored_positions else 0.0
            return mean_loss, error_rate, positions, scored_positions

        recent_loss, recent_errors, recent_positions, recent_scored = summarize(recent)
        earlier_loss, earlier_errors, earlier_positions, earlier_scored = summarize(earlier)
        change = recent_loss - earlier_loss
        if change <= -5:
            status = "Improving in the recent reviewed sample"
        elif change >= 5:
            status = "Recent reviewed games show more average evaluation loss"
        else:
            status = "Average evaluation loss is broadly steady across these samples"
        return (f"Review progress trend for {name}. {status}. "
                f"Recent: {recent_loss:.0f} centipawns average loss across {recent_scored} scored moves "
                f"({recent_positions} reviewed positions); "
                f"critical-move rate {recent_errors:.1f} percent. Earlier baseline: {earlier_loss:.0f} centipawns "
                f"across {earlier_scored} scored moves ({earlier_positions} reviewed positions); "
                f"critical-move rate {earlier_errors:.1f} percent. "
                "This is a descriptive trend from saved engine reviews, not a rating prediction; different opponents, "
                "time controls, and review depth can affect the comparison.")

    def _player_style_signature(self, player: str) -> str:
        row = self.connection.execute("""
            SELECT COUNT(*) AS games,COALESCE(SUM(move_count),0) AS plies,
                   COALESCE(MAX(imported_at),'') AS newest,COALESCE(MAX(id),0) AS max_id
            FROM games WHERE white=? COLLATE NOCASE OR black=? COLLATE NOCASE
        """, (player, player)).fetchone()
        return f"{row['games']}:{row['plies']}:{row['newest']}:{row['max_id']}"

    @_database_locked
    def save_player_style_model(self, player: str, model: dict[str, Any], *,
                                expected_signature: str | None = None,
                                source_signature_override: str | None = None) -> None:
        name = player.strip()
        if not name or not validate_player_style_model(model):
            raise ValueError("The trained player model is invalid.")
        signature = self._player_style_signature(name)
        if expected_signature is not None and signature != expected_signature:
            raise RuntimeError("The player's imported games changed during training. Retry the model update.")
        stored_signature = source_signature_override or signature
        latest = self.connection.execute(
            "SELECT COALESCE(MAX(id),0) FROM games WHERE white=? COLLATE NOCASE OR black=? COLLATE NOCASE",
            (name, name),
        ).fetchone()[0]
        model = dict(model)
        model["last_game_id"] = int(model.get("last_game_id") or latest)
        if model["last_game_id"] > int(latest):
            raise ValueError("The player model resume point is beyond the latest imported game.")
        with self.connection:
            self.connection.execute("""
                INSERT INTO player_style_models(player,source_signature,model_json,games_trained,positions_trained)
                VALUES (?,?,?,?,?) ON CONFLICT(player) DO UPDATE SET
                    source_signature=excluded.source_signature,model_json=excluded.model_json,
                    games_trained=excluded.games_trained,positions_trained=excluded.positions_trained,
                    updated_at=CURRENT_TIMESTAMP
            """, (name, stored_signature, json.dumps(model, separators=(",", ":")),
                  int(model.get("games", 0)), int(model.get("positions", 0))))

    @_database_locked
    def opponent_style_move(self, opponent: str, fen: str, mover_color: str) -> dict[str, Any] | None:
        """Return the most frequent legal historical move for this exact position.

        This is a transparent local frequency model, not machine learning. It
        uses the opponent's imported games and returns None when the position
        has not occurred, allowing the caller to fall back to Stockfish.
        """
        name = opponent.strip()
        if not name or mover_color not in {"white", "black"}:
            raise ValueError("Choose a player and a valid bot color for style preparation.")
        patterns = [f"{item} *" for item in _position_key_variants(fen)]
        initial_match = " OR ".join("g.initial_fen GLOB ?" for _ in patterns)
        prior_match = " OR ".join("prior.fen GLOB ?" for _ in patterns)
        rows = self.connection.execute(f"""
            SELECT m.san,COUNT(*) AS frequency,COUNT(DISTINCT m.game_id) AS games
            FROM games g JOIN moves m ON m.game_id=g.id
            WHERE ((?='white' AND g.white=? COLLATE NOCASE AND (
                       (g.initial_fen LIKE '% w %' AND m.ply%2=1) OR
                       (g.initial_fen LIKE '% b %' AND m.ply%2=0))) OR
                   (?='black' AND g.black=? COLLATE NOCASE AND (
                       (g.initial_fen LIKE '% w %' AND m.ply%2=0) OR
                       (g.initial_fen LIKE '% b %' AND m.ply%2=1)))) AND (
                (m.ply=1 AND ({initial_match})) OR
                EXISTS (SELECT 1 FROM moves prior WHERE prior.game_id=m.game_id
                        AND prior.ply=m.ply-1 AND ({prior_match}))
            )
            GROUP BY m.san ORDER BY frequency DESC,m.san LIMIT 1
        """, (mover_color, name, mover_color, name, *patterns, *patterns)).fetchone()
        if not rows:
            return None
        return {"san": rows["san"], "frequency": int(rows["frequency"]),
                "games": int(rows["games"])}

    @_database_locked
    def delete_duplicate_games(self, groups: list[list[int]]) -> int:
        deleted=0
        for group in groups:
            if len(group) < 2:
                continue
            deleted += self.merge_duplicate_games(group[0],group[1:])
        return deleted

    @_database_locked
    def get_settings_with_prefix(self, prefix: str) -> dict[str, str]:
        """Read related settings in one query."""
        return dict(self.connection.execute(
            "SELECT key, value FROM settings WHERE substr(key, 1, ?) = ?", (len(prefix), prefix)
        ).fetchall())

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
    def get_workspace_metrics(self) -> dict[str, int]:
        """Return compact counts used by the dashboard and game-library header."""
        players = int(self.connection.execute("""
            SELECT COUNT(*) FROM (
                SELECT white COLLATE NOCASE AS name FROM games WHERE trim(COALESCE(white,''))<>''
                UNION SELECT black COLLATE NOCASE AS name FROM games WHERE trim(COALESCE(black,''))<>''
            )
        """).fetchone()[0])
        reviewed = int(self.connection.execute("SELECT COUNT(DISTINCT game_id) FROM move_reviews").fetchone()[0])
        lessons_completed = int(self.connection.execute(
            "SELECT COUNT(*) FROM lesson_progress WHERE completed=1"
        ).fetchone()[0])
        games = int(self.connection.execute("SELECT COUNT(*) FROM games").fetchone()[0])
        return {
            "games": games,
            "players": players,
            "reviewed_games": reviewed,
            "games_needing_review": max(0, games - reviewed),
            "opening_lines": int(self.connection.execute("SELECT COUNT(*) FROM repertoire_entries").fetchone()[0]),
            "training_positions": int(self.connection.execute("SELECT COUNT(*) FROM training_positions").fetchone()[0]),
            "tournaments": int(self.connection.execute("SELECT COUNT(*) FROM tournaments").fetchone()[0]),
            "lessons_completed": lessons_completed,
        }

    @_database_locked
    def get_chess_lesson_progress(self, lesson_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Return saved lesson status, filling in untouched lessons as locked defaults."""
        if not lesson_ids or any(not item or len(item) > 80 for item in lesson_ids):
            raise ValueError("A valid chess lesson list is required.")
        rows = self.connection.execute(
            "SELECT lesson_id,attempts,correct_answers,completed,completed_at FROM lesson_progress"
        ).fetchall()
        saved = {row["lesson_id"]: dict(row) for row in rows}
        return {lesson_id: saved.get(lesson_id, {
            "lesson_id": lesson_id, "attempts": 0, "correct_answers": 0,
            "completed": 0, "completed_at": None,
        }) for lesson_id in lesson_ids}

    @_database_locked
    def record_chess_lesson_answer(self, lesson_id: str, *, previous_lesson_id: str | None,
                                   correct: bool, complete: bool = False) -> dict[str, Any]:
        """Persist each answer and unlock completion only after the previous lesson."""
        lesson_id = lesson_id.strip()
        if not lesson_id or len(lesson_id) > 80:
            raise ValueError("Lesson identifier is invalid.")
        if complete and not correct:
            raise ValueError("A lesson can only be completed by a correct answer.")
        with self.connection:
            if previous_lesson_id:
                previous = self.connection.execute(
                    "SELECT completed FROM lesson_progress WHERE lesson_id=?", (previous_lesson_id,)
                ).fetchone()
                if not previous or not previous["completed"]:
                    raise ValueError("Complete the previous lesson before saving progress here.")
            self.connection.execute("""
                INSERT INTO lesson_progress(lesson_id,attempts,correct_answers,completed,completed_at)
                VALUES (?,1,?,?,CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE NULL END)
                ON CONFLICT(lesson_id) DO UPDATE SET
                    attempts=lesson_progress.attempts+1,
                    correct_answers=lesson_progress.correct_answers+excluded.correct_answers,
                    completed=MAX(lesson_progress.completed,excluded.completed),
                    completed_at=CASE WHEN excluded.completed=1 THEN COALESCE(lesson_progress.completed_at,CURRENT_TIMESTAMP)
                                      ELSE lesson_progress.completed_at END,
                    updated_at=CURRENT_TIMESTAMP
            """, (lesson_id, int(bool(correct)), int(bool(complete)), int(bool(complete))))
        return dict(self.connection.execute(
            "SELECT lesson_id,attempts,correct_answers,completed,completed_at FROM lesson_progress WHERE lesson_id=?",
            (lesson_id,),
        ).fetchone())

    @_database_locked
    def compare_player_records(self, first_name: str, second_name: str) -> dict[str, Any]:
        """Compare two players' imported records and head-to-head games."""
        first_name, second_name = first_name.strip(), second_name.strip()
        if not first_name or not second_name:
            raise ValueError("Enter both player names.")
        if first_name.casefold() == second_name.casefold():
            raise ValueError("Choose two different player names.")

        def summary(name: str) -> dict[str, Any]:
            row = self.connection.execute("""
                SELECT COUNT(*) AS games,
                    SUM(CASE WHEN (white=? COLLATE NOCASE AND result='1-0') OR
                                  (black=? COLLATE NOCASE AND result='0-1') THEN 1 ELSE 0 END) AS wins,
                    SUM(CASE WHEN result='1/2-1/2' THEN 1 ELSE 0 END) AS draws,
                    SUM(CASE WHEN (white=? COLLATE NOCASE AND result='0-1') OR
                                  (black=? COLLATE NOCASE AND result='1-0') THEN 1 ELSE 0 END) AS losses,
                    SUM(CASE WHEN (white=? COLLATE NOCASE AND white_elo IS NOT NULL) OR
                                  (black=? COLLATE NOCASE AND black_elo IS NOT NULL) THEN 1 ELSE 0 END) AS rated_games,
                    AVG(CASE WHEN white=? COLLATE NOCASE THEN white_elo ELSE black_elo END) AS average_rating
                FROM games WHERE white=? COLLATE NOCASE OR black=? COLLATE NOCASE
            """, (name,name,name,name,name,name,name,name,name)).fetchone()
            openings = self.connection.execute("""
                SELECT COALESCE(NULLIF(trim(opening),''),NULLIF(trim(eco),''),'Unknown opening') AS title,
                       COUNT(*) AS games
                FROM games WHERE white=? COLLATE NOCASE OR black=? COLLATE NOCASE
                GROUP BY title ORDER BY games DESC,title COLLATE NOCASE LIMIT 8
            """, (name,name)).fetchall()
            games, wins, draws, losses = (int(row[key] or 0) for key in ("games","wins","draws","losses"))
            rated_games = int(row["rated_games"] or 0)
            return {"games":games,"wins":wins,"draws":draws,"losses":losses,
                    "unfinished":max(0,games-wins-draws-losses),
                    "average_rating":round(row["average_rating"]) if row["average_rating"] is not None else None,
                    "rated_games":rated_games,"openings":[(item["title"],int(item["games"])) for item in openings]}

        h2h_row = self.connection.execute("""
            SELECT COUNT(*) AS games,
                SUM(CASE WHEN result='1/2-1/2' THEN 1 ELSE 0 END) AS draws,
                SUM(CASE WHEN ((white=? COLLATE NOCASE AND result='1-0') OR
                                (black=? COLLATE NOCASE AND result='0-1')) THEN 1 ELSE 0 END) AS wins,
                SUM(CASE WHEN ((white=? COLLATE NOCASE AND result='0-1') OR
                                (black=? COLLATE NOCASE AND result='1-0')) THEN 1 ELSE 0 END) AS losses
            FROM games WHERE (white=? COLLATE NOCASE AND black=? COLLATE NOCASE)
                OR (white=? COLLATE NOCASE AND black=? COLLATE NOCASE)
        """, (first_name,first_name,first_name,first_name,first_name,second_name,second_name,first_name)).fetchone()
        first_h2h = {"wins":int(h2h_row["wins"] or 0),"draws":int(h2h_row["draws"] or 0),
                     "losses":int(h2h_row["losses"] or 0),
                     "unfinished":max(0,int(h2h_row["games"] or 0)-int(h2h_row["wins"] or 0)-
                                      int(h2h_row["draws"] or 0)-int(h2h_row["losses"] or 0))}
        return {"first": {"name":first_name,**summary(first_name)},
                "second": {"name":second_name,**summary(second_name)},
                "head_to_head": first_h2h, "head_to_head_games":int(h2h_row["games"] or 0)}

    @_database_locked
    def maintain(self) -> dict[str, Any]:
        """Check library integrity and let SQLite refresh its index statistics."""
        integrity = self.connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise sqlite3.DatabaseError(f"Game library integrity check failed: {integrity}")
        with self.connection:
            self.connection.execute("REINDEX")
            if self._fts_enabled:
                self.connection.execute("INSERT INTO games_fts(games_fts) VALUES ('optimize')")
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
        statement = (
            "INSERT INTO settings(key,value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )
        if self.connection.in_transaction:
            self.connection.execute(statement, (key, value))
        else:
            with self.connection:
                self.connection.execute(statement, (key, value))
        self.settings_revision += 1

    @contextmanager
    def settings_transaction(self) -> Iterator[None]:
        """Atomically apply a group of setting writes, including nested callers."""
        with self._lock:
            counter = getattr(self, "_settings_transaction_counter", 0) + 1
            self._settings_transaction_counter = counter
            savepoint = f"chess_settings_{threading.get_ident()}_{counter}"
            self.connection.execute(f"SAVEPOINT {savepoint}")
            try:
                yield
            except BaseException:
                self.connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                self.connection.execute(f"RELEASE SAVEPOINT {savepoint}")
                self.settings_revision += 1
                raise
            else:
                self.connection.execute(f"RELEASE SAVEPOINT {savepoint}")

    @_database_locked
    def close(self) -> None:
        self.connection.close()
