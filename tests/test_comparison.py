import pytest

from chess_assistant.chess_data import parse_pgn
from chess_assistant.comparison import (
    build_game_comparison_report,
    build_postgame_history_comparison,
)
from chess_assistant.database import GameDatabase
from chess_assistant.game_analysis import MoveReview


def test_comparison_reports_account_outcomes_common_prefix_and_own_review_counts(tmp_path):
    database = GameDatabase(tmp_path / "compare.sqlite3")
    first = database.import_game(parse_pgn(
        '[Event "First"]\n[White "divine-9552"]\n[Black "Opponent"]\n[Date "2026.01.02"]\n'
        '[WhiteElo "1600"]\n[BlackElo "1700"]\n[Opening "Sicilian Defense"]\n[ECO "B20"]\n'
        '[Result "1-0"]\n\n1. e4 c5 2. Nf3 d6 3. d4 cxd4 1-0'
    ))
    second = database.import_game(parse_pgn(
        '[Event "Second"]\n[White "Other"]\n[Black "DIVINE-9552"]\n[Date "2026.02.02"]\n'
        '[Opening "Sicilian Defense"]\n[ECO "B20"]\n[Result "0-1"]\n\n1. e4 c5 2. Nf3 d6 3. Bc4 0-1'
    ))
    database.save_game_review(first, 14, [
        MoveReview(1, "e4", "White", "d4", "+0.30 pawns", "+0.10 pawns", 20,
                   "Inaccuracy threshold", "d4 d5"),
        MoveReview(2, "c5", "Black", "e5", "+0.10 pawns", "+0.60 pawns", 50,
                   "Blunder threshold", "e5 Nf3"),
    ])

    report = build_game_comparison_report(database, [first, second, first], "divine-9552")
    assert "Comparison of 2 selected saved games" in report
    assert "your result win; your color white" in report
    assert "your result win; your color black" in report
    assert "Shared opening move prefix: 1. e4 1... c5 2. Nf3 2... d6." in report
    assert "2 wins, 0 draws, 0 losses" in report
    assert "1 of your moves reviewed; Inaccuracy threshold: 1" in report
    assert "1 of your moves reviewed; Inaccuracy threshold: 1" not in report.split("Game 2:")[1]
    database.close()


def test_comparison_requires_two_existing_games_and_caps_selection(tmp_path):
    database = GameDatabase(tmp_path / "compare.sqlite3")
    game_id = database.import_game(parse_pgn('[Event "Game"]\n[White "A"]\n[Black "B"]\n[Result "*"]\n\n1. e4 *'))
    with pytest.raises(ValueError, match="between 2 and 20"):
        build_game_comparison_report(database, [game_id], "A")
    with pytest.raises(ValueError, match="between 2 and 20"):
        build_game_comparison_report(database, list(range(1, 22)), "A")
    with pytest.raises(KeyError, match="no longer exists"):
        build_game_comparison_report(database, [game_id, game_id + 100], "A")
    database.close()


def test_postgame_history_comparison_uses_only_earlier_same_opening_and_color(tmp_path):
    database = GameDatabase(tmp_path / "postgame-history.sqlite3")
    database.set_setting("lichess.username", "divine-9552")
    previous = database.import_game(parse_pgn(
        '[Event "Earlier"]\n[White "divine-9552"]\n[Black "A"]\n[Date "2026.01.01"]\n'
        '[Opening "Sicilian Defense"]\n[ECO "B20"]\n[Result "1-0"]\n\n1. e4 c5 1-0'
    ))
    database.import_game(parse_pgn(
        '[Event "Other color"]\n[White "B"]\n[Black "divine-9552"]\n[Date "2026.01.02"]\n'
        '[Opening "Sicilian Defense"]\n[ECO "B20"]\n[Result "1-0"]\n\n1. d4 d5 1-0'
    ))
    database.import_game(parse_pgn(
        '[Event "Other opening"]\n[White "divine-9552"]\n[Black "C"]\n[Date "2026.01.03"]\n'
        '[Opening "Queen\'s Gambit"]\n[ECO "D06"]\n[Result "0-1"]\n\n1. d4 d5 0-1'
    ))
    current = database.import_game(parse_pgn(
        '[Event "Current"]\n[White "divine-9552"]\n[Black "D"]\n[Date "2026.02.01"]\n'
        '[Opening "Sicilian Defense"]\n[ECO "B20"]\n[Result "0-1"]\n\n1. e4 c5 0-1'
    ))
    # A later dated game is excluded even if it is already in the library.
    database.import_game(parse_pgn(
        '[Event "Later"]\n[White "divine-9552"]\n[Black "E"]\n[Date "2026.03.01"]\n'
        '[Opening "Sicilian Defense"]\n[ECO "B20"]\n[Result "0-1"]\n\n1. e4 c5 0-1'
    ))
    report = build_postgame_history_comparison(database, current, "divine-9552")
    assert "1 earlier saved game(s): 1 wins, 0 draws, 0 losses" in report
    assert "This game's result for you: loss" in report
    assert "Historical comparison unavailable" not in report
    assert build_postgame_history_comparison(database, previous, "wrong-user").startswith(
        "Historical comparison unavailable"
    )
    database.close()
