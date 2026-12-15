from queue import Queue
from threading import Event
from types import SimpleNamespace

import chess
import pytest

wx = pytest.importorskip("wx")

from chess_assistant.chess_data import parse_pgn
from chess_assistant.database import GameDatabase
from chess_assistant.ui import ChessFrame, GameViewerDialog, PlayStockfishFrame


def test_editor_controls_both_colors_without_engine_replies(tmp_path, monkeypatch):
    app = wx.App.GetInstance() or wx.App(False)
    parent = wx.Frame(None)
    parent._live_commentary_item = SimpleNamespace(IsChecked=lambda: False)
    database = GameDatabase(tmp_path / "editor-ui.sqlite3")
    monkeypatch.setattr(PlayStockfishFrame, "_schedule_editor_analysis", lambda self: None)
    monkeypatch.setattr(PlayStockfishFrame, "_request_engine_move",
                        lambda self: pytest.fail("Editor must not play engine replies"))
    editor = PlayStockfishFrame(parent, database, "", position_editor=True)
    try:
        for source, target in ((chess.E2, chess.E4), (chess.E7, chess.E5)):
            editor._select_square(source, "")
            editor._select_square(target, "")
        assert [move.uci() for move in editor.moves] == ["e2e4", "e7e5"]
        editor._editor_node.comment = "Open center [%cal Ge7e5]"
        editor._save_game(None)
        saved = database.search_games(limit=1)[0]
        assert "Open center" in database.get_game(saved["id"])["pgn"]
        editor._undo(None)
        assert len(editor.moves) == 1
        editor._save_game(None)
        assert len(database.search_games(limit=10)) == 1
        assert database.get_game_moves(saved["id"])[-1]["san"] == "e4"
    finally:
        editor.Destroy()
        parent.Destroy()
        database.close()
        app.ProcessPendingEvents()


def test_review_defers_background_work_until_navigation_pauses(tmp_path, monkeypatch):
    app = wx.App.GetInstance() or wx.App(False)
    parent = wx.Frame(None)
    database = GameDatabase(tmp_path / "review-ui.sqlite3")
    game_id = database.import_game(parse_pgn('[Event "Review"]\n\n1. e4 e5 2. Nf3 Nc6 *'))
    timers, work = [], []

    class Timer:
        def __init__(self, delay, callback, *args):
            self.callback, self.args, self.stopped = callback, args, False
            timers.append(self)

        def Stop(self):
            self.stopped = True

    monkeypatch.setattr("chess_assistant.ui.wx.CallLater", Timer)
    monkeypatch.setattr(GameViewerDialog, "_auto_analyze_loaded_game", lambda self: None)
    monkeypatch.setattr(GameViewerDialog, "_ensure_auto_stockfish_analysis", lambda self, ply: work.append(ply))
    monkeypatch.setattr(GameViewerDialog, "_queue_review_commentary", lambda self, ply: None)
    monkeypatch.setattr("chess_assistant.ui._maybe_auto_board_maia", lambda self: None)
    viewer = GameViewerDialog(parent, database.get_game(game_id), database.get_game_moves(game_id), database)
    try:
        viewer._go(1)
        viewer._go(2)
        viewer._go(3)
        assert not work
        assert all(timer.stopped for timer in timers[:-1])
        timers[-1].callback(*timers[-1].args)
        assert work == [3]
    finally:
        viewer._closing = True
        viewer.Destroy()
        parent.Destroy()
        database.close()
        app.ProcessPendingEvents()


def test_review_commentary_queue_keeps_only_latest_request_for_same_window():
    owner = SimpleNamespace(_live_commentary_stop=Event(), _live_commentary_queue=Queue())
    first, second = object(), object()
    assert ChessFrame._queue_ai_commentary(owner, {"review_frame": first, "review_request_id": 1})
    assert ChessFrame._queue_ai_commentary(owner, {"review_frame": second, "review_request_id": 2})
    assert ChessFrame._queue_ai_commentary(owner, {"review_frame": first, "review_request_id": 3})
    assert owner._live_commentary_queue.get_nowait()["review_frame"] is second
    assert owner._live_commentary_queue.get_nowait()["review_request_id"] == 3
    assert owner._live_commentary_queue.empty()


def test_editor_shift_navigation_replays_and_branches(tmp_path, monkeypatch):
    app = wx.App.GetInstance() or wx.App(False)
    parent = wx.Frame(None)
    parent._live_commentary_item = SimpleNamespace(IsChecked=lambda: False)
    database = GameDatabase(tmp_path / "navigation.sqlite3")
    monkeypatch.setattr(PlayStockfishFrame, "_schedule_editor_analysis", lambda self: None)
    editor = PlayStockfishFrame(parent, database, "", position_editor=True,
                                initial_moves_san=("e4", "e5", "Nf3"))
    editor._held_dialog_keys = set()

    class ShiftKey:
        def __init__(self, key):
            self.key = ord(key)

        def GetKeyCode(self):
            return self.key

        def ControlDown(self):
            return False

        def AltDown(self):
            return False

        def ShiftDown(self):
            return True

    def press(key):
        event = ShiftKey(key)
        editor.board._on_key_down(event)
        editor._held_dialog_keys.discard(event.key)

    try:
        press("A")
        assert len(editor.moves) == 2
        press("A")
        assert len(editor.moves) == 1
        press("D")
        assert len(editor.moves) == 2
        press("D")
        assert len(editor.moves) == 3
        press("A")
        press("A")
        editor._select_square(chess.C7, "")
        editor._select_square(chess.C5, "")
        press("D")
        assert [move.uci() for move in editor.moves] == ["e2e4", "c7c5"]
        database.set_setting("keyboard.board.previous", "shift+z")
        press("Z")
        assert len(editor.moves) == 1
    finally:
        editor._closing = True
        editor.Destroy()
        parent.Destroy()
        database.close()
        app.ProcessPendingEvents()
