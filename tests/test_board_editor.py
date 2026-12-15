from io import StringIO

import chess
import chess.pgn

from chess_assistant.board_editor import (
    editor_child,
    editor_comment,
    editor_draft,
    editor_export,
    editor_marks,
)
from chess_assistant.chess_data import parse_pgn
from chess_assistant.database import GameDatabase


def test_editor_preserves_imported_comments_and_branches_when_selecting_line():
    pgn = '[Event "Study"]\n\n1. e4 {Center [%cal Ge2e4,Rd2d4] [%csl Ye4]} e5 (1... c5) *'
    moves = [chess.Move.from_uci("e2e4"), chess.Move.from_uci("e7e5")]
    game, node = editor_draft(chess.Board(), moves, pgn)
    comment, arrows, squares = editor_marks(node.parent.comment)
    assert comment == "Center"
    assert len(arrows) == 2 and squares == [(chess.E4, "yellow")]
    branch = editor_child(node.parent, chess.Move.from_uci("c7c5"))
    branch.comment = "Sicilian"
    exported = chess.pgn.read_game(StringIO(editor_export(game, [moves[0], branch.move])))
    assert [move.uci() for move in exported.mainline_moves()] == ["e2e4", "c7c5"]
    assert exported.variations[0].variations[1].move.uci() == "e7e5"
    assert exported.variations[0].comment.startswith("Center")
    assert exported.variations[0].variations[0].comment == "Sicilian"


def test_editor_comment_keeps_additional_imported_marks():
    values = {"comment": "New note", "arrow_from": "e2", "arrow_to": "e4",
              "mark_square": "e4", "color": "green"}
    text = editor_comment(values, [(chess.D2, chess.D4, "red")], [(chess.A1, "blue")])
    comment, arrows, squares = editor_marks(text)
    assert comment == "New note"
    assert arrows == [(chess.E2, chess.E4, "green"), (chess.D2, chess.D4, "red")]
    assert squares == [(chess.E4, "green"), (chess.A1, "blue")]


def test_export_ends_at_selected_position_without_mutating_draft():
    moves = [chess.Move.from_uci("e2e4"), chess.Move.from_uci("e7e5")]
    game, _ = editor_draft(chess.Board(), moves)
    exported = parse_pgn(editor_export(game, moves[:1]))
    assert exported.sans == ("e4",)
    assert [move.uci() for move in game.mainline_moves()] == ["e2e4", "e7e5"]


def test_editor_saves_updates_without_overwriting_imported_game(tmp_path):
    db = GameDatabase(tmp_path / "study.sqlite3")
    pgn = '[Event "Game"]\n[Site "https://lichess.org/abcdefgh"]\n\n1. e4 e5 *'
    original = db.import_game(parse_pgn(pgn))
    study = db.save_editor_study(parse_pgn(pgn), "editor:one")
    assert study != original
    updated = db.save_editor_study(parse_pgn(pgn.replace("e5", "c5 { Sicilian }")), "editor:one")
    assert updated == study
    assert db.get_game(original)["pgn"] != db.get_game(study)["pgn"]
    assert db.get_game_moves(study)[1]["san"] == "c5"
    db.close()
