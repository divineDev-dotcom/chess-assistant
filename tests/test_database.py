import chess
import pytest

from chess_assistant.chess_data import parse_pgn
from chess_assistant.database import GameDatabase
from chess_assistant.engine import Candidate
from chess_assistant.game_analysis import MoveReview
from chess_assistant.player_style import FEATURES

PGN = '[Event "Test"]\n[White "Alice"]\n[Black "Bob"]\n[Date "2026.01.02"]\n[Result "1-0"]\n\n1. e4 e5 1-0'


def test_import_stores_game_moves_and_positions(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    game_id = db.import_game(parse_pgn(PGN), source="test")
    row = db.connection.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
    assert row["white"] == "Alice"
    assert row["move_count"] == 2
    assert row["initial_fen"].startswith("rnbqkbnr/")
    assert db.connection.execute("SELECT COUNT(*) FROM moves WHERE game_id=?", (game_id,)).fetchone()[0] == 2
    assert db.search_games("Alice")[0]["result"] == "1-0"
    db.close()


def test_player_dossier_combines_explicit_aliases_and_reports_results(tmp_path):
    db = GameDatabase(tmp_path / "player-dossier.sqlite3")
    db.import_game(parse_pgn(
        '[Event "One"]\n[White "Magnus Carlsen"]\n[Black "Alpha"]\n'
        '[WhiteElo "2800"]\n[Date "2025.03.01"]\n[Result "1-0"]\n[Opening "Ruy Lopez"]\n\n1. e4 1-0'
    ))
    db.import_game(parse_pgn(
        '[Event "Two"]\n[White "MC"]\n[Black "Beta"]\n'
        '[WhiteElo "2810"]\n[Date "2026.02.01"]\n[Result "0-1"]\n[Opening "Sicilian Defense"]\n\n1. d4 0-1'
    ))
    db.set_player_aliases("Magnus Carlsen", ["MC"])
    profile = db.get_player_dossier("Magnus Carlsen")
    assert profile["totals"] == {"games": 2, "wins": 1, "losses": 1}
    assert profile["score_percent"] == 50
    assert profile["average_rating"] == 2805
    assert {row["year"] for row in profile["years"]} == {"2025", "2026"}
    assert {row["opponent"] for row in profile["opponents"]} == {"Alpha", "Beta"}
    db.close()


def test_player_aliases_reject_conflicts_and_saved_searches_validate_and_persist(tmp_path):
    db = GameDatabase(tmp_path / "saved-searches.sqlite3")
    db.set_player_aliases("Player A", ["A. Player"])
    with pytest.raises(ValueError, match="already an alias"):
        db.set_player_aliases("Player B", ["A. Player"])
    db.import_game(parse_pgn(PGN))
    search_id = db.save_library_search("Alice wins", {"query": "Alice", "result": "1-0"})
    assert db.get_library_saved_searches() == [{
        "id": search_id, "name": "Alice wins", "query": {"query": "Alice", "result": "1-0"}
    }]
    with pytest.raises(ValueError, match="valid chess game result"):
        db.save_library_search("Bad filter", {"result": "1-0 OR 1=1"})
    db.delete_library_saved_search(search_id)
    assert db.get_library_saved_searches() == []
    db.close()


def test_opening_reference_tree_and_move_motif_search_use_indexed_mainlines(tmp_path):
    db = GameDatabase(tmp_path / "library-research.sqlite3")
    game_id = db.import_game(parse_pgn(
        '[Event "Motif"]\n[White "Alice"]\n[Black "Bob"]\n[Date "2026.05.01"]\n'
        '[Result "1-0"]\n\n1. e4 d5 2. exd5 Qxd5 3. Nc3 Qe5+ 1-0'
    ))
    tree = db.position_move_tree(chess.STARTING_FEN)
    assert tree[0]["san"] == "e4"
    assert tree[0]["games"] == 1
    assert db.search_game_motifs("capture", player="Alice")[0]["san"] == "exd5"
    checks = db.search_game_motifs("check")
    assert [(item["san"], item["id"]) for item in checks] == [("Qe5+", game_id)]
    assert db.search_game_motifs("promotion") == []
    assert db.search_game_motifs("capture", player="Nobody") == []
    db.close()


def test_import_is_idempotent_for_same_game(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    game = parse_pgn(PGN)
    first = db.import_game(game)
    second = db.import_game(game)
    assert first == second
    assert db.connection.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 1
    assert db.connection.execute("SELECT COUNT(*) FROM moves").fetchone()[0] == 2
    db.close()


def test_workspace_metrics_count_games_waiting_for_review(tmp_path):
    db = GameDatabase(tmp_path / "workspace-metrics.sqlite3")
    unreviewed_id = db.import_game(parse_pgn(
        '[Event "Unreviewed"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 *'
    ))
    reviewed_id = db.import_game(parse_pgn(
        '[Event "Reviewed"]\n[White "Carol"]\n[Black "Dave"]\n[Result "*"]\n\n1. d4 *'
    ))
    db.save_game_review(reviewed_id, 12, [MoveReview(
        ply=1, san="d4", mover="white", best_move="d4", score_before="0.10",
        score_after="0.10", loss_cp=0, classification="best", principal_variation="d4",
    )])

    metrics = db.get_workspace_metrics()

    assert metrics["games"] == 2
    assert metrics["reviewed_games"] == 1
    assert metrics["games_needing_review"] == 1
    assert unreviewed_id != reviewed_id
    db.close()


def test_batched_import_and_search_pagination_scale_past_one_thousand_games(tmp_path):
    db = GameDatabase(tmp_path / "large-library.sqlite3")
    games = [parse_pgn(
        f'[Event "Batch {index}"]\n[White "Player {index:04d}"]\n'
        f'[Black "Opponent {index:04d}"]\n[Date "2026.01.02"]\n'
        '[Result "*"]\n\n1. e4 *'
    ) for index in range(1050)]

    imported = sum(db.import_games_batch(games[start:start + 100])
                   for start in range(0, len(games), 100))

    assert imported == 1050
    assert db.connection.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 1050
    first_page = db.search_games(limit=200, offset=0)
    second_page = db.search_games(limit=200, offset=200)
    assert len(first_page) == len(second_page) == 200
    assert {game["id"] for game in first_page}.isdisjoint(game["id"] for game in second_page)
    assert len(db.search_games("Player 0017", limit=20)) == 1
    move_tree = db.position_move_tree(chess.STARTING_FEN)
    assert move_tree[0]["san"] == "e4"
    assert move_tree[0]["games"] == 1050
    db.close()


def test_game_library_filters_and_sorting(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    older = parse_pgn('[Event "Older"]\n[White "divine-9552"]\n[Black "Bob"]\n[WhiteElo "1600"]\n[BlackElo "1800"]\n[Date "2026.01.02"]\n[Result "1-0"]\n[TimeControl "300+0"]\n[Opening "Sicilian Defense"]\n\n1. e4 e5 1-0')
    newer = parse_pgn('[Event "Newer"]\n[White "Carol"]\n[Black "DIVINE-9552"]\n[WhiteElo "2200"]\n[BlackElo "2100"]\n[Date "2026.02.10"]\n[Result "1/2-1/2"]\n[TimeControl "600+5"]\n[Opening "French Defense"]\n\n1. d4 d5 1/2-1/2')
    unknown_date = parse_pgn('[Event "Unknown date"]\n[White "Eve"]\n[Black "Fran"]\n[Date "????.??.??"]\n[Result "*"]\n\n1. c4 *')
    for game in (older, newer, unknown_date):
        db.import_game(game)
    assert [row["white"] for row in db.search_games(result="1-0")] == ["divine-9552"]
    assert [row["white"] for row in db.search_games(date_from="2026.02.01")] == ["Carol"]
    assert [row["white"] for row in db.search_games(min_rating=1750, max_rating=1850)] == ["divine-9552"]
    assert [row["white"] for row in db.search_games(sort_by="white")] == ["Carol", "divine-9552", "Eve"]
    assert [row["white"] for row in db.search_games(sort_by="date_asc")] == ["divine-9552", "Carol", "Eve"]
    assert db.search_games(min_rating=1650, max_rating=1700) == []
    with pytest.raises(ValueError, match="whole number"):
        db.search_games(min_rating=1650.5)
    with pytest.raises(ValueError, match="Minimum rating"):
        db.search_games(min_rating="invalid")
    assert [row["white"] for row in db.search_games(time_control="300+")] == ["divine-9552"]
    assert [row["white"] for row in db.search_games(player_color="white")] == ["divine-9552"]
    assert [row["black"] for row in db.search_games(player_color="black")] == ["DIVINE-9552"]
    db.set_setting("lichess.username", "")
    with pytest.raises(ValueError, match="username"):
        db.search_games(player_color="white")
    with pytest.raises(ValueError, match="Start date"):
        db.search_games(date_from="2026-03-01", date_to="2026-02-01")
    with pytest.raises(ValueError, match="sort order"):
        db.search_games(sort_by="date DESC; DROP TABLE games")
    reviewed_game_id = db.import_game(parse_pgn(
        '[Event "Reviewed"]\n[White "Reviewed Player"]\n[Black "Guest"]\n'
        '[Result "1-0"]\n\n1. e4 1-0'
    ))
    db.save_game_review(reviewed_game_id, 12, [MoveReview(
        ply=1, san="e4", mover="white", best_move="e4", score_before="0.10",
        score_after="0.10", loss_cp=0, classification="best", principal_variation="e4",
    )])
    assert [row["id"] for row in db.search_games(reviewed=True)] == [reviewed_game_id]
    assert reviewed_game_id not in {row["id"] for row in db.search_games(reviewed=False)}
    with pytest.raises(ValueError, match="reviewed"):
        db.search_games(reviewed="yes")
    db.close()


def test_full_text_game_search_tracks_updates_and_deletes(tmp_path):
    db = GameDatabase(tmp_path / "full-text.sqlite3")
    game_id = db.import_game(parse_pgn(
        '[Event "Test"]\n[White "Alice Smith"]\n[Black "Boris"]\n'
        '[Opening "Sicilian Defense"]\n[Result "1-0"]\n\n1. e4 c5 1-0'
    ))
    if db._fts_enabled:
        assert [row["id"] for row in db.search_games("alice sicil")] == [game_id]
        with db.connection:
            db.connection.execute("UPDATE games SET white='Alicia Smith' WHERE id=?", (game_id,))
        assert [row["id"] for row in db.search_games("alicia")] == [game_id]
        db._fts_enabled = False
        assert [row["id"] for row in db.search_games("licia")] == [game_id]
        db._fts_enabled = True
        db.delete_games([game_id])
        assert db.search_games("alicia") == []
    else:
        # SQLite builds without FTS5 use the parameterized LIKE fallback.
        assert [row["id"] for row in db.search_games("Alice")] == [game_id]
    db.close()


def test_position_rating_range_must_match_one_players_rating(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    outside = parse_pgn('[Event "Outside"]\n[White "High"]\n[Black "Low"]\n[WhiteElo "2600"]\n[BlackElo "1000"]\n[Result "*"]\n\n1. e4 *')
    inside = parse_pgn('[Event "Inside"]\n[White "Mid"]\n[Black "Other"]\n[WhiteElo "2000"]\n[BlackElo "1500"]\n[Result "*"]\n\n1. d4 *')
    db.import_game(outside)
    db.import_game(inside)

    result = db.search_position(outside.positions[0], min_rating=1800, max_rating=2400)

    assert result["stats"]["games"] == 1
    assert result["occurrences"][0]["white"] == "Mid"
    with pytest.raises(ValueError, match="whole number"):
        db.search_position(outside.positions[0], max_rating=True)
    db.close()


def test_multi_game_pgn_export_and_delete_selected_ids(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    first = db.import_game(parse_pgn('[Event "First"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 *'))
    second = db.import_game(parse_pgn('[Event "Second"]\n[White "Carol"]\n[Black "Dave"]\n[Result "*"]\n\n1. d4 *'))
    exported = db.get_games_pgn([second, first])
    assert exported.index('[Event "Second"]') < exported.index('[Event "First"]')
    with pytest.raises(ValueError, match="at least one"):
        db.get_games_pgn([])
    assert db.delete_games([first, second, first]) == 2
    assert db.search_games() == []
    db.close()


def test_lichess_urls_share_stable_game_identity(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    game = parse_pgn(PGN)
    first = db.import_game(game, source="lichess", game_url="https://lichess.org/analysis/standard/abcd1234/0")
    second = db.import_game(game, source="lichess", game_url="https://lichess.org/abcd1234/white")
    assert first == second
    assert db.connection.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 1
    db.close()


def test_settings_round_trip(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    db.set_setting("engine.depth", "16")
    assert db.get_setting("engine.depth") == "16"
    assert db.get_setting("missing", "fallback") == "fallback"
    with pytest.raises(ValueError, match="credential store"):
        db.set_setting("lichess.api_token", "secret")


def test_settings_transaction_commits_or_rolls_back_the_entire_group(tmp_path):
    db = GameDatabase(tmp_path / "settings-transaction.sqlite3")
    db.set_setting("engine.depth", "16")
    db.set_setting("engine.game_depth", "14")

    with pytest.raises(RuntimeError, match="validation failed"):
        with db.settings_transaction():
            db.set_setting("engine.depth", "18")
            db.set_setting("engine.game_depth", "20")
            raise RuntimeError("validation failed")

    assert db.get_setting("engine.depth") == "16"
    assert db.get_setting("engine.game_depth") == "14"

    with db.settings_transaction():
        db.set_setting("engine.depth", "18")
        with db.settings_transaction():
            db.set_setting("engine.game_depth", "20")

    assert db.get_setting("engine.depth") == "18"
    assert db.get_setting("engine.game_depth") == "20"
    db.close()


def test_local_position_tree_aggregates_one_game_per_san_and_uses_side_to_move(tmp_path):
    db = GameDatabase(tmp_path / "move-tree.sqlite3")
    games = (
        '[Event "White win"]\n[White "A"]\n[Black "B"]\n[WhiteElo "2000"]\n[BlackElo "1800"]\n[Result "1-0"]\n\n1. Nf3 Nf6 2. Ng1 Ng8 3. Nf3 1-0',
        '[Event "Black win"]\n[White "C"]\n[Black "D"]\n[WhiteElo "1700"]\n[BlackElo "2100"]\n[Result "0-1"]\n\n1. e4 c5 0-1',
        '[Event "Draw"]\n[White "E"]\n[Black "F"]\n[WhiteElo "1900"]\n[BlackElo "1900"]\n[Result "1/2-1/2"]\n\n1. d4 d5 1/2-1/2',
    )
    for pgn in games:
        db.import_game(parse_pgn(pgn))

    root = {row["san"]: row for row in db.position_move_tree(chess.STARTING_FEN)}
    assert root["Nf3"]["games"] == 1  # The first game transposes back to the root before Nf3 again.
    assert root["Nf3"]["wins"] == 1
    assert root["Nf3"]["average_rating"] == 2000
    assert root["e4"]["losses"] == 1  # White to move: a 0-1 result is a loss.
    after_e4 = chess.Board()
    after_e4.push_san("e4")
    black_to_move = {row["san"]: row for row in db.position_move_tree(after_e4.fen())}
    assert black_to_move["c5"]["wins"] == 1  # Side to move is Black here.
    db.close()


def test_position_indexes_match_legal_and_raw_en_passant_fen_forms(tmp_path):
    db = GameDatabase(tmp_path / "en-passant-index.sqlite3")
    db.import_game(parse_pgn(
        '[Event "EP index"]\n[White "Alice"]\n[Black "Bob"]\n[Result "1-0"]\n\n1. e4 e5 1-0'
    ))
    board = chess.Board()
    board.push_san("e4")
    legal_fen = board.fen(en_passant="legal")
    raw_fen = board.fen(en_passant="fen")
    assert raw_fen.split()[3] == "e3" and legal_fen.split()[3] == "-"
    with db.connection:
        db.connection.execute("UPDATE moves SET fen=? WHERE ply=1", (raw_fen,))

    position_report = db.search_position(legal_fen)
    assert position_report["stats"]["occurrences"] == 1
    tree = {row["san"]: row for row in db.position_move_tree(legal_fen)}
    assert tree["e5"]["games"] == 1
    assert db.opponent_style_move("Bob", legal_fen, "black") == {
        "san": "e5", "frequency": 1, "games": 1,
    }
    db.close()


def test_position_index_does_not_merge_a_legal_en_passant_right(tmp_path):
    db = GameDatabase(tmp_path / "legal-en-passant-index.sqlite3")
    db.import_game(parse_pgn(
        '[Event "EP right"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n'
        '1. e4 a6 2. e5 d5 3. Nf3 *'
    ))
    board = chess.Board()
    for san in ("e4", "a6", "e5", "d5"):
        board.push_san(san)
    assert any(board.is_en_passant(move) for move in board.legal_moves)
    without_right = board.fen().split()
    without_right[3] = "-"
    report = db.search_position(" ".join(without_right))
    assert report["stats"]["occurrences"] == 0
    assert db.search_position(board.fen())["stats"]["occurrences"] == 1
    db.close()


def test_player_filtered_exercises_only_use_that_players_reviewed_moves(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    game_id = db.import_game(parse_pgn(PGN))
    db.save_game_review(game_id, 12, [
        MoveReview(1, "e4", "White", "d4", "0.0", "-3.0", 300,
                  "Blunder threshold", "d4 d5"),
        MoveReview(2, "e5", "Black", "c5", "0.0", "-3.0", 300,
                  "Blunder threshold", "c5 Nf3"),
    ])
    assert db.generate_training_exercises_from_reviews(player="Alice") == 1
    row = db.connection.execute(
        "SELECT source_game_id,source_ply FROM training_positions"
    ).fetchone()
    assert (row["source_game_id"], row["source_ply"]) == (game_id, 0)
    db.close()


def test_player_progress_weights_reviewed_moves_and_excludes_mate_rows_from_cp_average(tmp_path):
    db = GameDatabase(tmp_path / "weighted-progress.sqlite3")
    samples = [
        ("2026.04.04", [0, None]),
        ("2026.04.03", [100, 100, 100]),
        ("2026.04.02", [10, 10]),
        ("2026.04.01", [10, 10]),
    ]
    for index, (date, losses) in enumerate(samples):
        game_id = db.import_game(parse_pgn(
            f'[Event "Trend {index}"]\n[White "Alice"]\n[Black "Opponent {index}"]\n'
            f'[Date "{date}"]\n[Result "*"]\n\n1. e4 *'
        ))
        reviews = []
        for ply, loss in enumerate(losses, start=1):
            classification = ("Mate evaluation worsened" if loss is None else
                              "Mistake threshold" if loss >= 100 else "No significant loss")
            reviews.append(MoveReview(
                ply, "e4", "White", "d4", "0.0", "0.0", loss,
                classification, "d4",
            ))
        db.save_game_review(game_id, 12, reviews)

    report = db.player_progress_trend_report("Alice", window_games=2)
    assert "Recent: 75 centipawns average loss across 4 scored moves (5 reviewed positions)" in report
    assert "Earlier baseline: 10 centipawns across 4 scored moves (4 reviewed positions)" in report
    db.close()


def test_player_style_model_validation_and_stale_training_guard(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    game_id = db.import_game(parse_pgn(PGN))
    model = {"version": 1, "features": list(FEATURES), "weights": [0.0] * len(FEATURES),
             "games": 50, "positions": 10, "comparisons": 20}
    signature = db.player_style_signature("Alice")
    db.save_player_style_model("Alice", model, expected_signature=signature)
    assert db.get_player_style_model("Alice") == {**model, "last_game_id": game_id}
    db.connection.execute(
        "UPDATE player_style_models SET model_json=? WHERE player='Alice'",
        ('{"version":1,"features":[],"weights":[NaN]}',),
    )
    assert db.get_player_style_model("Alice") is None
    db.connection.execute("DELETE FROM player_style_models WHERE player='Alice'")
    db.import_game(parse_pgn('[Event "Later"]\n[White "Alice"]\n[Black "Eve"]\n[Result "*"]\n\n1. d4 *'))
    with pytest.raises(RuntimeError, match="changed during training"):
        db.save_player_style_model("Alice", model, expected_signature=signature)
    db.close()


def test_export_delete_and_backup(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    game_id = db.import_game(parse_pgn(PGN))
    assert "1. e4 e5" in db.get_game_pgn(game_id)
    with pytest.raises(ValueError, match="different file"):
        db.backup_to(db.path)
    backup_path = tmp_path / "backup.sqlite3"
    db.backup_to(backup_path)
    backup = GameDatabase(backup_path)
    assert len(backup.search_games()) == 1
    backup.close()
    assert db.delete_game(game_id)
    assert not db.delete_game(game_id)
    assert db.search_games() == []
    db.close()


def test_restore_backup_replaces_library_and_preserves_new_schema(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    first_id = db.import_game(parse_pgn(PGN))
    db.set_setting("ai.model", "model-from-backup")
    db.save_coaching_session(first_id, 0, "Question", "Answer", {"fen": "verified"})
    recording_id = db.create_recording("Alice", "Bob")
    db.append_recording_move(recording_id, "e4")
    backup_path = tmp_path / "backup.sqlite3"
    db.backup_to(backup_path)

    replacement = '[Event "Replacement"]\n[White "A"]\n[Black "B"]\n[Result "*"]\n\n1. d4 *'
    db.import_game(parse_pgn(replacement))
    assert len(db.search_games()) == 2
    db.restore_from(backup_path)

    assert len(db.search_games()) == 1
    assert db.get_setting("ai.model") == "model-from-backup"
    assert db.get_coaching_sessions(first_id)[0]["answer"] == "Answer"
    assert db.get_recording(recording_id)["moves"][0]["san"] == "e4"
    assert db.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    db.close()


def test_restore_rejects_invalid_and_unsupported_files_without_changing_library(tmp_path):
    import sqlite3

    db = GameDatabase(tmp_path / "games.sqlite3")
    db.import_game(parse_pgn(PGN))
    invalid = tmp_path / "invalid.sqlite3"
    invalid.write_text("not a sqlite database", encoding="utf-8")
    with pytest.raises(ValueError, match="readable SQLite"):
        db.restore_from(invalid)

    newer = tmp_path / "newer.sqlite3"
    connection = sqlite3.connect(newer)
    connection.executescript("""
        CREATE TABLE games (id INTEGER PRIMARY KEY);
        CREATE TABLE moves (id INTEGER PRIMARY KEY);
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        PRAGMA user_version=999;
    """)
    connection.close()
    with pytest.raises(ValueError, match="not supported"):
        db.restore_from(newer)
    assert len(db.search_games()) == 1
    db.close()


def test_database_repository_methods_can_run_from_worker_threads(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    db = GameDatabase(tmp_path / "games.sqlite3")
    game_id = db.import_game(parse_pgn(PGN))
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _index: db.historical_summary("Alice"), range(12)))
        saves = list(pool.map(lambda index: db.save_coaching_session(game_id, 0, f"Q{index}", "A", {}), range(12)))
    assert all(result is not None for result in results)
    assert len(set(saves)) == 12
    assert len(db.get_coaching_sessions(game_id)) == 12
    db.close()


def test_existing_schema_v1_migrates(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript("""
        CREATE TABLE games (
            id INTEGER PRIMARY KEY, game_key TEXT NOT NULL UNIQUE, game_id TEXT, game_url TEXT,
            white TEXT, black TEXT, white_elo INTEGER, black_elo INTEGER, date TEXT,
            result TEXT NOT NULL DEFAULT '*', time_control TEXT, opening TEXT, eco TEXT,
            pgn TEXT NOT NULL, final_fen TEXT NOT NULL, move_count INTEGER NOT NULL,
            recording_source TEXT NOT NULL, imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            analysis_status TEXT NOT NULL DEFAULT 'not_analyzed'
        );
        PRAGMA user_version=1;
    """)
    connection.close()
    db = GameDatabase(path)
    assert db.connection.execute("PRAGMA user_version").fetchone()[0] == 14
    columns = {row["name"] for row in db.connection.execute("PRAGMA table_info(games)")}
    assert "initial_fen" in columns
    assert db.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='games_black_players_idx'"
    ).fetchone()
    assert db.connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='coaching_sessions'").fetchone()
    db.close()


def test_schema_v2_migrates_to_coaching_tables(tmp_path):
    import sqlite3

    path = tmp_path / "schema-v2.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript("""
        CREATE TABLE games (id INTEGER PRIMARY KEY, initial_fen TEXT NOT NULL);
        PRAGMA user_version=2;
    """)
    connection.close()
    db = GameDatabase(path)
    assert db.connection.execute("PRAGMA user_version").fetchone()[0] == 14
    assert db.connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='analysis_candidates'").fetchone()
    assert db.connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='move_reviews'").fetchone()
    db.close()


def test_schema_v3_migrates_to_move_reviews(tmp_path):
    path = tmp_path / "schema-v3.sqlite3"
    db = GameDatabase(path)
    db.connection.execute("DROP TABLE repertoire_entries")
    db.connection.execute("DROP TABLE move_reviews")
    db.connection.execute("DROP TABLE recording_moves")
    db.connection.execute("DROP TABLE recording_sessions")
    db.connection.execute("PRAGMA user_version=3")
    db.close()
    upgraded = GameDatabase(path)
    assert upgraded.connection.execute("PRAGMA user_version").fetchone()[0] == 14
    assert upgraded.connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='move_reviews'"
    ).fetchone()
    upgraded.close()


def test_schema_v4_migrates_to_recording_sessions(tmp_path):
    path = tmp_path / "schema-v4.sqlite3"
    db = GameDatabase(path)
    db.connection.execute("DROP TABLE repertoire_entries")
    db.connection.execute("DROP TABLE recording_moves")
    db.connection.execute("DROP TABLE recording_sessions")
    db.connection.execute("PRAGMA user_version=4")
    db.close()
    upgraded = GameDatabase(path)
    assert upgraded.connection.execute("PRAGMA user_version").fetchone()[0] == 14
    assert upgraded.get_open_recordings() == []
    upgraded.close()


def test_schema_v5_migrates_to_repertoire_storage(tmp_path):
    path = tmp_path / "schema-v5.sqlite3"
    db = GameDatabase(path)
    db.connection.execute("DROP TABLE repertoire_entries")
    db.connection.execute("PRAGMA user_version=5")
    db.close()
    upgraded = GameDatabase(path)
    assert upgraded.connection.execute("PRAGMA user_version").fetchone()[0] == 14
    assert upgraded.connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='repertoire_entries'"
    ).fetchone()
    upgraded.close()


def test_schema15_additive_tables_are_preserved_and_marker_downgraded_for_old_clients(tmp_path):
    path = tmp_path / "schema15-additive.sqlite3"
    db = GameDatabase(path)
    game_id = db.import_game(parse_pgn(PGN))
    db.set_player_aliases("Alice", ["A. Alice"])
    db.save_library_search("Alice games", {"query": "Alice"})
    with db.connection:
        db.connection.execute("PRAGMA user_version=15")
    db.close()

    compatible = GameDatabase(path)
    assert compatible.connection.execute("PRAGMA user_version").fetchone()[0] == 14
    assert compatible.get_game(game_id)["white"] == "Alice"
    assert compatible.get_player_aliases("Alice") == ["A. Alice"]
    assert compatible.get_library_saved_searches()[0]["name"] == "Alice games"
    compatible.close()


def test_restore_accepts_known_schema15_backup_and_normalizes_marker(tmp_path):
    source_path = tmp_path / "schema15-backup.sqlite3"
    source = GameDatabase(source_path)
    source.import_game(parse_pgn(PGN))
    source.set_player_aliases("Alice", ["A. Alice"])
    source.save_library_search("Alice games", {"query": "Alice"})
    with source.connection:
        source.connection.execute("PRAGMA user_version=15")
    source.close()

    target = GameDatabase(tmp_path / "target.sqlite3")
    target.restore_from(source_path)
    assert target.connection.execute("PRAGMA user_version").fetchone()[0] == 14
    assert len(target.search_games("Alice")) == 1
    assert target.get_player_aliases("Alice") == ["A. Alice"]
    assert target.get_library_saved_searches()[0]["name"] == "Alice games"
    target.close()


def test_manual_recording_validates_persists_and_finishes_into_library(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    session_id = db.create_recording("Alice", "Bob")
    assert db.get_recording(session_id)["status"] == "recording"
    with pytest.raises(ValueError, match="not a legal move"):
        db.append_recording_move(session_id, "Qh5")
    first = db.append_recording_move(session_id, "e4")
    assert first["san"] == "e4"
    db.set_recording_status(session_id, "paused")
    with pytest.raises(ValueError, match="Resume the paused"):
        db.append_recording_move(session_id, "e5")
    assert db.get_open_recordings()[0]["move_count"] == 1
    db.set_recording_status(session_id, "recording")
    db.append_recording_move(session_id, "e5")
    game_id = db.finish_recording(session_id, "1-0")
    assert db.finish_recording(session_id, "1-0") == game_id
    saved = db.get_game(game_id)
    assert saved["recording_source"] == f"manual-session:{session_id}"
    assert saved["result"] == "1-0"
    assert "1. e4 e5 1-0" in saved["pgn"]
    assert db.get_recording(session_id)["status"] == "completed"
    assert db.get_open_recordings() == []
    db.close()


def test_incomplete_manual_recording_survives_reopen_and_can_resume(tmp_path):
    path = tmp_path / "games.sqlite3"
    db = GameDatabase(path)
    session_id = db.create_recording("Alice", "Bob")
    db.append_recording_move(session_id, "d4")
    db.close()
    reopened = GameDatabase(path)
    session = reopened.get_recording(session_id)
    assert session["status"] == "recording"
    assert session["moves"][0]["san"] == "d4"
    reopened.set_recording_status(session_id, "paused")
    reopened.close()


def test_analysis_and_coaching_sessions_persist(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    game_id = db.import_game(parse_pgn(PGN))
    candidates = [Candidate("e4", "+0.25 pawns", 25, None, "e4 e5")]
    db.save_analysis(game_id, 0, 12, candidates)
    row = db.connection.execute("SELECT * FROM analysis_candidates WHERE game_id=?", (game_id,)).fetchone()
    assert row["san"] == "e4"
    assert row["score_cp"] == 25
    db.save_analysis(game_id, 0, 12, [Candidate("d4", "+0.10 pawns", 10, None, "d4 d5")])
    assert db.connection.execute("SELECT COUNT(*) FROM analysis_candidates").fetchone()[0] == 1
    session_id = db.save_coaching_session(game_id, 0, "What is the plan?", "Develop the pieces.", {"fen": "verified"})
    session = db.connection.execute("SELECT * FROM coaching_sessions WHERE id=?", (session_id,)).fetchone()
    assert session["question"] == "What is the plan?"
    assert '"fen": "verified"' in session["context_json"]
    assert db.get_coaching_sessions(game_id)[0]["answer"] == "Develop the pieces."
    assert db.get_analysis_candidates(game_id, 0)[0]["principal_variation"] == "d4 d5"
    db.save_game_review(game_id, 14, [MoveReview(1, "e4", "White", "d4", "+0.20 pawns", "-0.30 pawns", 50,
                                                  "Inaccuracy threshold", "d4 d5")])
    assert db.get_game_review(game_id)[0]["best_move"] == "d4"
    db.close()


def test_historical_summary_uses_only_matching_player_games(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    white_win = parse_pgn('[Event "A"]\n[White "divine-9552"]\n[Black "Other"]\n[Opening "Sicilian Defense"]\n[Result "1-0"]\n\n1. e4 e5 1-0')
    black_loss = parse_pgn('[Event "B"]\n[White "Other"]\n[Black "DIVINE-9552"]\n[Opening "Sicilian Defense"]\n[Result "1-0"]\n\n1. e4 e5 1-0')
    unrelated = parse_pgn('[Event "C"]\n[White "Someone"]\n[Black "Else"]\n[Result "0-1"]\n\n1. e4 e5 0-1')
    for game in (white_win, black_loss, unrelated):
        db.import_game(game)
    summary = db.historical_summary("divine-9552")
    assert summary is not None
    assert "2 games, 1 wins, 0 draws, 1 losses" in summary
    assert "Sicilian Defense: 2 games, 1 wins" in summary
    assert db.historical_summary("missing-player") is None
    db.close()


def test_historical_summary_reports_only_saved_reviews_for_players_and_repeated_positions(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    for event in ("Reviewed A", "Reviewed B"):
        game = parse_pgn(
            f'[Event "{event}"]\n[White "Alice"]\n[Black "Other"]\n'
            '[Opening "Caro-Kann Defense"]\n[Result "1-0"]\n\n1. e4 c6 1-0'
        )
        game_id = db.import_game(game)
        db.save_game_review(game_id, 12, [
            MoveReview(1, "e4", "White", "d4", "+0.2", "-0.8", 100,
                       "Mistake threshold", "d4 d5"),
            MoveReview(2, "c6", "Black", "c5", "-0.8", "-0.9", 10,
                       "Blunder threshold", "c5 Nf3"),
        ])
    summary = db.historical_summary("Alice")
    assert "2 game(s), 2 of your moves evaluated" in summary
    assert "2 mistakes" in summary
    assert "0 blunders" in summary
    assert "2 times at ply 1, played e4 (Caro-Kann Defense)" in summary
    assert "your moves evaluated" in summary
    db.close()


def test_opening_repertoire_groups_player_results_by_color(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    games = (
        '[Event "A"]\n[White "divine-9552"]\n[Black "A"]\n[Date "2026.01.01"]\n[Opening "Sicilian Defense"]\n[ECO "B20"]\n[Result "1-0"]\n\n1. e4 c5 1-0',
        '[Event "B"]\n[White "B"]\n[Black "DIVINE-9552"]\n[Date "2026.02.01"]\n[Opening "Sicilian Defense"]\n[ECO "B20"]\n[Result "1-0"]\n\n1. e4 c5 1-0',
        '[Event "Undated"]\n[White "divine-9552"]\n[Black "C"]\n[Date "????.??.??"]\n[Opening "Sicilian Defense"]\n[ECO "B20"]\n[Result "*"]\n\n1. e4 c5 *',
        '[Event "C"]\n[White "divine-9552"]\n[Black "C"]\n[Opening "French Defense"]\n[ECO "C00"]\n[Result "1/2-1/2"]\n\n1. e4 e6 1/2-1/2',
        '[Event "D"]\n[White "Other"]\n[Black "Players"]\n[Opening "Unrelated"]\n[Result "*"]\n\n1. d4 *',
    )
    for text in games:
        db.import_game(parse_pgn(text))

    report = db.opening_repertoire("divine-9552")
    sicilian_white = next(item for item in report if item["eco"] == "B20" and item["color"] == "white")
    sicilian_black = next(item for item in report if item["eco"] == "B20" and item["color"] == "black")
    french = next(item for item in report if item["eco"] == "C00")
    assert (sicilian_white["games"], sicilian_white["wins"], sicilian_white["unfinished"], sicilian_white["score_percent"], sicilian_white["last_played"]) == (2, 1, 1, 100.0, "2026-01-01")
    assert (sicilian_black["games"], sicilian_black["losses"], sicilian_black["last_played"]) == (1, 1, "2026-02-01")
    assert (french["draws"], french["score_percent"]) == (1, 50.0)
    assert db.opening_repertoire("") == []
    db.close()


def test_personal_repertoire_saves_only_legal_lines_and_supports_search(tmp_path):
    db = GameDatabase(tmp_path / "games.sqlite3")
    game_id = db.import_game(parse_pgn(PGN))
    entry_id = db.save_repertoire_line(
        "King's Pawn", "white", ["e4", "e5", "Nf3"], eco="C20", source_game_id=game_id
    )
    entry = db.get_repertoire_entries("C20", color="white")[0]
    assert entry["id"] == entry_id
    assert entry["moves_san"] == ["e4", "e5", "Nf3"]
    assert entry["source_game_id"] == game_id
    assert db.get_repertoire_entries("missing") == []
    assert db.delete_games([game_id]) == 1
    retained = db.get_repertoire_entries("King's Pawn")[0]
    assert retained["moves_san"] == ["e4", "e5", "Nf3"]
    assert retained["source_game_id"] is None
    with pytest.raises(ValueError, match="illegal SAN"):
        db.save_repertoire_line("Illegal", "white", ["e4", "Qh4"])
    with pytest.raises(ValueError, match="ECO"):
        db.save_repertoire_line("Invalid ECO", "black", ["d4"], eco="not-eco")
    with pytest.raises(ValueError, match="between 1 and 160"):
        db.save_repertoire_line("Empty", "white", [])
    assert db.delete_repertoire_entry(entry_id)
    assert not db.delete_repertoire_entry(entry_id)
    db.close()


def test_database_maintenance_checks_integrity_and_preserves_games(tmp_path):
    db = GameDatabase(tmp_path / "maintenance.sqlite3")
    game_id = db.import_game(parse_pgn(PGN))

    result = db.maintain()

    assert result == {"integrity": "ok", "game_count": 1}
    assert db.get_game(game_id)["id"] == game_id
    assert db.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    db.close()


def test_tournament_rounds_match_only_unique_player_opponent_date_color_and_result(tmp_path):
    db = GameDatabase(tmp_path / "tournament-matching.sqlite3")
    tournament_id = db.create_tournament(
        "Spring Open", player="Alice", start_date="2026-05-01", end_date="2026-05-31"
    )
    games = [
        ('[Event "Spring Open"]\n[White "Alice"]\n[Black "Bob"]\n[Date "2026.05.06"]\n[Result "1-0"]\n\n1. e4 1-0'),
        ('[Event "Spring Open"]\n[White "Alice"]\n[Black "Bob"]\n[Date "2026.05.20"]\n[Result "1-0"]\n\n1. d4 1-0'),
        ('[Event "Spring Open"]\n[White "Carol"]\n[Black "Alice"]\n[Date "2026.05.12"]\n[Result "1/2-1/2"]\n\n1. d4 1/2-1/2'),
        ('[Event "Earlier event"]\n[White "Alice"]\n[Black "Dan"]\n[Date "2026.04.12"]\n[Result "0-1"]\n\n1. c4 0-1'),
    ]
    for pgn in games:
        db.import_game(parse_pgn(pgn))
    db.save_tournament_rounds(tournament_id, [
        {"round_label": "Round 1", "opponent": "Bob", "color": "white", "result": "1-0", "status": "played"},
        {"round_label": "Round 2", "opponent": "Carol", "color": "black", "result": "1/2-1/2", "status": "reviewed"},
        {"round_label": "Round 3", "opponent": "Dan", "color": "black", "result": "0-1", "status": "played"},
        {"round_label": "Round 4", "opponent": "Eve", "color": "white", "result": "*", "status": "scheduled"},
    ])

    result = db.match_tournament_round_games(tournament_id)

    assert result == {"matched": 1, "ambiguous": 1, "unmatched": 1, "scheduled": 1}
    rounds = {item["round_label"]: item for item in db.get_tournament_rounds(tournament_id)}
    assert rounds["Round 1"]["game_id"] is None
    assert rounds["Round 2"]["game_id"] is not None
    assert rounds["Round 3"]["game_id"] is None
    assert rounds["Round 4"]["game_id"] is None
    linked = db.connection.execute(
        "SELECT round_label,opponent FROM tournament_games WHERE tournament_id=?", (tournament_id,)
    ).fetchall()
    assert [(row["round_label"], row["opponent"]) for row in linked] == [("Round 2", "Carol")]
    db.close()


def test_tournament_matching_requires_configured_event_player(tmp_path):
    db = GameDatabase(tmp_path / "tournament-player-required.sqlite3")
    tournament_id = db.create_tournament("Event without player")
    db.save_tournament_rounds(tournament_id, [
        {"round_label": "Round 1", "opponent": "Opponent", "status": "played", "result": "1-0"},
    ])
    with pytest.raises(ValueError, match="player name"):
        db.match_tournament_round_games(tournament_id)
    db.close()
