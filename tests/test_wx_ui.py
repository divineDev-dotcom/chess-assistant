"""Native wxPython construction smoke tests for the standalone application."""

import json
import threading

import chess
import pytest

wx = pytest.importorskip("wx")

import chess_assistant.ui as ui_module
from chess_assistant.chess_data import parse_pgn
from chess_assistant.database import GameDatabase
from chess_assistant.engine import Candidate
from chess_assistant.game_analysis import MoveReview
from chess_assistant.study_resources import BookContent, Puzzle
from chess_assistant.ui import (
    AICoachSettingsDialog,
    BoardShortcutsDialog,
    ChessFrame,
    ChessIntelligenceDialog,
    ChessBoardPanel,
    CommandPaletteEntry,
    CommandPaletteDialog,
    CoachAnswerDialog,
    DashboardDialog,
    GameAnalysisSettingsDialog,
    GameFiltersDialog,
    GameViewerDialog,
    GeneralSettingsDialog,
    LichessAccountSettingsDialog,
    LichessMonitorDialog,
    ManualRecordingDialog,
    NewRecordingDialog,
    OpeningDatabaseDialog,
    OpeningExplorerDialog,
    OpeningRepertoireDialog,
    PGNVariationDialog,
    PositionAnnouncementStyleDialog,
    SaveRepertoireLineDialog,
    SettingsCenterDialog,
    SpeechSettingsDialog,
    StockfishSettingsDialog,
    StudyResourcesDialog,
    TextDisplayDialog,
    TrainingWorkspaceDialog,
    schedule_startup_view,
)
from chess_assistant.variations import PGNVariation


def test_saved_game_review_must_cover_every_move_at_configured_depth():
    complete = [
        {"ply": ply, "depth": 14}
        for ply in range(1, 5)
    ]
    assert ui_module._saved_review_covers_game(complete, 4, 14)
    assert ui_module._saved_review_covers_game(complete, 3, 12)
    assert not ui_module._saved_review_covers_game(complete[:-1], 4, 14)
    assert not ui_module._saved_review_covers_game(complete, 4, 16)
    assert not ui_module._saved_review_covers_game([], 4, 14)
    assert not ui_module._saved_review_covers_game(complete, 0, 14)


def test_replay_board_routes_view_and_pgn_branch_arrow_shortcuts(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "board-arrow-shortcuts.sqlite3")
    pgn = (
        '[Event "Branch keys"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n'
        '1. e4 (1. d4 d5) e5 2. Nf3 *'
    )
    game_id = database.import_game(parse_pgn(pgn))
    game = database.get_game(game_id)
    monkeypatch.setattr(GameViewerDialog, "_auto_analyze_loaded_game", lambda _self: None)
    frame = wx.Frame(None)
    replay = GameViewerDialog(frame, game, database.get_game_moves(game_id), database)
    replay._held_dialog_keys = set()

    class ArrowEvent:
        def __init__(self, key_code, *, control=False, shift=False):
            self.key_code = key_code
            self.control = control
            self.shift = shift

        def GetKeyCode(self):
            return self.key_code

        def ControlDown(self):
            return self.control

        def ShiftDown(self):
            return self.shift

        def AltDown(self):
            return False

    replay._set_game_view("board", announce=False)
    original_cursor = replay.board._cursor_square
    replay.board._on_key_down(ArrowEvent(wx.WXK_DOWN, control=True))
    assert replay._game_view_mode == "actions"
    assert replay.board._cursor_square == original_cursor
    replay.board._on_key_down(ArrowEvent(wx.WXK_UP, control=True))
    assert replay._game_view_mode == "board"

    assert replay._moves[0]["san"] == "e4"
    replay.board._on_key_down(ArrowEvent(wx.WXK_RIGHT, shift=True))
    assert replay._moves[0]["san"] == "d4"
    replay._held_dialog_keys.clear()
    replay.board._on_key_down(ArrowEvent(wx.WXK_LEFT, shift=True))
    assert replay._moves[0]["san"] == "e4"

    replay.Destroy()
    frame.Destroy()
    wx.App.GetInstance().ProcessPendingEvents()
    database.close()


def test_chessboard_scales_squares_to_fit_small_windows():
    _app = wx.App.GetInstance() or wx.App(False)
    frame = wx.Frame(None)
    board = ChessBoardPanel(frame)

    board.SetSize((360, 400))
    board.ProcessEvent(wx.SizeEvent(wx.Size(360, 400), board.GetId()))
    width, height = board.GetClientSize()
    expected = max(30, min(58, (width - 42) // 8, (height - 58) // 8))
    assert board.GetMinSize() == wx.Size(280, 310)
    assert {tuple(square.GetMinSize()) for square in board.squares.values()} == {(expected, expected)}
    assert board.squares[chess.E4].GetFont().GetPointSize() == max(18, min(36, round(expected * 0.62)))
    assert expected < 58

    board.SetSize((800, 800))
    board.ProcessEvent(wx.SizeEvent(wx.Size(800, 800), board.GetId()))
    assert {tuple(square.GetMinSize()) for square in board.squares.values()} == {(58, 58)}

    frame.Destroy()
    wx.App.GetInstance().ProcessPendingEvents()


def test_chessboard_navigation_uses_compact_square_speech_and_avoids_full_redraw(monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    frame = wx.Frame(None)
    announcements = []
    board = ChessBoardPanel(frame, announce=announcements.append)

    monkeypatch.setattr(ui_module, "_SPEAK_LEGAL_MOVES_ON_FOCUS", False)
    assert board._square_accessible_name(chess.E2) == "e2, White pawn"
    assert board._square_accessible_name(chess.D4) == "d4"
    assert board._square_accessible_description(chess.E2) == ""
    monkeypatch.setattr(ui_module, "_SPEAK_LEGAL_MOVES_ON_FOCUS", True)
    assert board._square_accessible_name(chess.E2) == "e2, White pawn, legal moves e3, e4"

    board._focus_square(chess.E2)
    assert board._cursor_square == chess.E2
    assert announcements == []

    def unexpected_full_redraw(*_args, **_kwargs):
        pytest.fail("Selecting a square must not rerender all 64 board controls")

    monkeypatch.setattr(board, "set_position", unexpected_full_redraw)
    board.set_selected_square(chess.E2)
    selected = []
    board._square_selected = lambda square, description: selected.append((square, description))
    board._on_square_button(chess.E2)
    assert selected == [(chess.E2, "e2, White pawn, legal moves e3, e4")]
    assert announcements == []

    frame.Destroy()
    _app.ProcessPendingEvents()


def test_chessboard_accepts_repeated_arrow_keydown_and_space_selects_once(monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    frame = wx.Frame(None)
    announcements = []
    monkeypatch.setattr(ui_module, "_SPEAK_LEGAL_MOVES_ON_FOCUS", False)
    board = ChessBoardPanel(frame, announce=announcements.append)

    class KeyEvent:
        def __init__(self, key):
            self.key = key

        def GetKeyCode(self):
            return self.key

        def AltDown(self):
            return False

        def ControlDown(self):
            return False

        def ShiftDown(self):
            return False

    board._cursor_square = chess.E4
    board._on_key_down(KeyEvent(wx.WXK_DOWN))
    board._on_key_down(KeyEvent(wx.WXK_DOWN))
    assert board._cursor_square == chess.E2

    selected = []
    board._square_selected = lambda square, description: selected.append((square, description))
    board._on_key_down(KeyEvent(wx.WXK_SPACE))
    assert selected == [(chess.E2, "e2, White pawn")]
    assert announcements == []

    frame.Destroy()
    _app.ProcessPendingEvents()


def test_main_library_controls_are_named_and_available_from_command_center(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "main-window-accessibility.sqlite3")
    frame = ChessFrame(database)
    ui_module._ensure_accessible_names(frame)
    scroll_area = frame.main_scroll_area
    scroll_area.FitInside()
    assert isinstance(scroll_area, wx.ScrolledWindow)
    assert scroll_area.GetScrollPixelsPerUnit()[1] > 0
    assert scroll_area.GetVirtualSize()[1] > scroll_area.GetClientSize()[1]
    assert "Ctrl+K" in scroll_area.GetName()
    frame.SetSize((720, 560))
    frame.Layout()
    scroll_area.FitInside()
    frame._update_main_workspace_responsive_layout()
    assert (sum(frame.games.GetColumnWidth(index) for index in range(frame.games.GetColumnCount()))
            <= scroll_area.GetClientSize()[0])
    assert scroll_area.GetSizer().CalcMin()[0] <= scroll_area.GetClientSize()[0]
    frame.SetSize((552, 560))
    frame.Layout()
    scroll_area.FitInside()
    _app.Yield()
    frame._update_main_workspace_responsive_layout()
    assert frame._main_library_action_grid.GetCols() <= 3
    assert frame._main_workspace_grid.GetCols() == 1
    assert (sum(frame.games.GetColumnWidth(index) for index in range(frame.games.GetColumnCount()))
            <= scroll_area.GetClientSize()[0])
    assert scroll_area.GetSizer().CalcMin()[0] <= scroll_area.GetClientSize()[0]
    min_width = scroll_area.GetSizer().CalcMin()[0]
    frame.status.SetLabel("Long status and error message. " * 40)
    scroll_area.FitInside()
    assert len(frame.status.GetValue()) > 500
    assert scroll_area.GetSizer().CalcMin()[0] == min_width
    interactive = (
        wx.TextCtrl, wx.Choice, wx.ComboBox, wx.CheckBox, wx.RadioBox, wx.SpinCtrl,
        wx.Button, wx.ListCtrl, wx.ListBox, wx.TreeCtrl, wx.Notebook,
        wx.FilePickerCtrl, wx.DirPickerCtrl, wx.Gauge,
    )
    unnamed_defaults = {"", "text", "textctrl", "choice", "combobox", "checkbox", "radiobox",
                        "spinctrl", "button", "wxbutton", "listbox", "listctrl", "treectrl",
                        "notebook", "filepickerctrl", "dirpickerctrl", "gauge"}
    buttons = []
    pending = [frame]
    while pending:
        parent = pending.pop()
        children = parent.GetChildren()
        pending.extend(children)
        for control in children:
            if not isinstance(control, interactive):
                continue
            assert control.GetName().strip().casefold() not in unnamed_defaults, (
                f"Main library has an unnamed {type(control).__name__}"
            )
            if isinstance(control, wx.Button):
                if type(control.GetParent()).__name__ != "ChessBoardPanel":
                    buttons.append(control)

    commands = (
        frame._menu_command_catalog()
        + ui_module._main_window_palette_commands(frame)
        + ui_module._unlisted_button_palette_commands(frame, frame._menu_command_catalog())
        + ui_module._workspace_field_palette_commands(frame, frame._menu_command_catalog())
    )
    command_labels = {item.label.casefold() for item in commands
                      if isinstance(item, CommandPaletteEntry)}
    assert "read: status — main window" in command_labels
    command_ids = {item.identifier for item in commands if isinstance(item, CommandPaletteEntry)}
    assert len(command_ids) == len(commands)
    for button in buttons:
        label = button.GetLabel().split("\t", 1)[0].replace("&", "").strip()
        assert (label.casefold() in command_labels
                or any(str(identifier).startswith(f"button:ChessFrame:{button.GetId()}")
                       for identifier in command_ids)), f"Ctrl+K cannot reach the {label!r} button"

    frame.Destroy()
    database.close()
    _app.ProcessPendingEvents()


def test_accessible_dialog_base_caps_fixed_windows_to_available_work_area(monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    frame = wx.Frame(None)
    requested = []

    def compact_size(parent, size):
        requested.append((parent, tuple(size)))
        return (420, 360)

    monkeypatch.setattr(ui_module, "_fit_dialog_to_work_area", compact_size)
    dialog = TextDisplayDialog(frame, "Compact display", "Readable report text.")

    assert requested == [(frame, (700, 500))]
    assert dialog.GetSize() == wx.Size(420, 360)

    dialog.Destroy()
    frame.Destroy()
    wx.App.GetInstance().ProcessPendingEvents()


def test_study_book_move_lines_are_keyboard_reachable_and_named(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "study-tools.sqlite3")
    owner = wx.Frame(None)
    dialog = StudyResourcesDialog(owner, database)
    book = BookContent(
        "Chess openings",
        "1. e4 e5 2. Nf3",
        (("After 1.e4", "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1"),),
        (("Ruy Lopez sample", '[Event "Ruy Lopez sample"]\n[Result "*"]\n\n1. e4 e5 2. Nf3 *'),),
    )

    dialog._show_book(book)

    panel = next(child for child in dialog.GetChildren() if isinstance(child, wx.Panel))
    section_names = {
        child.GetLabel()
        for child in panel.GetChildren()
        if isinstance(child, wx.StaticBox)
    }
    assert {"Lichess puzzles", "Explore a position", "Chess books", "Bookmarks"} <= section_names
    assert dialog.book_line_choice.GetCount() == 1
    assert dialog.book_line_choice.GetStringSelection() == "Ruy Lopez sample"
    assert dialog.position_choice.IsEnabled()
    assert dialog.book_line_choice.IsEnabled()
    assert dialog.book_line_color.IsEnabled()
    assert dialog.practice_book_line_button.GetName() == "Practice the selected book move line on the board"
    assert dialog.review_book_line_button.GetName().startswith("Open the selected book move line")
    dialog.Destroy()
    owner.Destroy()
    database.close()


def test_study_actions_follow_loaded_data_and_failed_lookups(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "study-action-readiness.sqlite3")
    owner = wx.Frame(None)
    dialog = StudyResourcesDialog(owner, database)

    assert not dialog.hint_button.IsEnabled()
    assert not dialog.practice_puzzle_button.IsEnabled()
    assert not dialog.play_master_button.IsEnabled()
    assert not dialog.open_local_move_button.IsEnabled()
    assert not dialog.open_position_button.IsEnabled()
    assert not dialog.review_book_line_button.IsEnabled()
    assert not dialog.practice_book_line_button.IsEnabled()
    assert not dialog.open_bookmark_button.IsEnabled()
    assert not dialog.masters_move_choice.IsEnabled()
    assert not dialog.local_move_choice.IsEnabled()
    assert not dialog.position_choice.IsEnabled()
    assert not dialog.book_line_choice.IsEnabled()
    assert not dialog.book_line_color.IsEnabled()
    assert not dialog.bookmark_choice.IsEnabled()
    commands = {item.label: item for item in ui_module._board_palette_commands(dialog)}
    assert not commands["Give puzzle hint"].enabled
    assert not commands["Open selected Masters game"].enabled
    assert not commands["Open selected book position"].enabled

    result = {
        "fen": chess.STARTING_FEN,
        "opening": {},
        "white": 0,
        "draws": 0,
        "black": 0,
        "moves": [{"san": "e4", "uci": "e2e4", "white": 1, "draws": 0,
                   "black": 0, "average_rating": 1800}],
        "local": {"stats": {"games": 0, "white_wins": 0, "draws": 0, "black_wins": 0}},
        "local_moves": [],
        "recent_games": [],
    }
    dialog._show_masters(result)
    assert dialog.play_master_button.IsEnabled()
    assert not dialog.open_local_move_button.IsEnabled()
    assert dialog.masters_move_choice.IsEnabled()
    assert not dialog.local_move_choice.IsEnabled()
    commands = {item.label: item for item in ui_module._board_palette_commands(dialog)}
    assert commands["Open selected Masters game"].enabled
    assert not commands["Open selected local game"].enabled

    empty_book = BookContent("Text only", "No diagrams or lines", (), ())
    dialog._show_book(empty_book)
    assert not dialog.open_position_button.IsEnabled()
    assert not dialog.review_book_line_button.IsEnabled()
    assert not dialog.practice_book_line_button.IsEnabled()
    assert not dialog.position_choice.IsEnabled()
    assert not dialog.book_line_choice.IsEnabled()
    assert not dialog.book_line_color.IsEnabled()
    commands = {item.label: item for item in ui_module._board_palette_commands(dialog)}
    assert not commands["Open selected book position"].enabled
    assert not commands["Review selected book line"].enabled
    assert not commands["Practice selected book line"].enabled

    populated_book = BookContent(
        "Chess openings", "1. e4", (("Starting position", chess.STARTING_FEN),),
        (("King's Pawn", '[Event "King’s Pawn"]\n[Result "*"]\n\n1. e4 *'),),
    )
    dialog._show_book(populated_book)
    assert dialog.open_position_button.IsEnabled()
    assert dialog.review_book_line_button.IsEnabled()
    assert dialog.practice_book_line_button.IsEnabled()
    assert dialog.position_choice.IsEnabled()
    assert dialog.book_line_choice.IsEnabled()
    assert dialog.book_line_color.IsEnabled()
    commands = {item.label: item for item in ui_module._board_palette_commands(dialog)}
    assert commands["Open selected book position"].enabled
    assert commands["Review selected book line"].enabled
    assert commands["Practice selected book line"].enabled

    puzzle = Puzzle("busy-puzzle", chess.STARTING_FEN, ("e4", "e5"), 1000, (),
                    "https://lichess.org/training/busy-puzzle")
    dialog._show_puzzle(puzzle)
    puzzle_id = dialog._active_training_id
    previous_masters_result = dialog._masters_result
    dialog._busy = True
    dialog._sync_action_states()
    assert not dialog.puzzle_id.IsEnabled()
    assert not dialog.fen.IsEnabled()
    assert not dialog.position_choice.IsEnabled()
    assert not dialog.book_line_choice.IsEnabled()
    assert not dialog.close_button.IsEnabled()
    monkeypatch.setattr(ui_module.wx, "FileDialog", lambda *_args, **_kwargs: pytest.fail(
        "Book picker must not open while another study task is running"
    ))
    dialog._fetch_puzzle(None)
    dialog._lookup_masters(None)
    dialog._open_book(None)
    assert dialog._active_puzzle is puzzle
    assert dialog._active_training_id == puzzle_id
    assert dialog._masters_result is previous_masters_result
    dialog._busy = False
    dialog._sync_action_states()

    dialog._masters_result = None
    dialog._finish_worker(None, "The Masters service is unavailable.", lambda _value: None)
    assert not dialog.play_master_button.IsEnabled()
    assert "service is unavailable" in dialog.output.GetValue()
    # A failed lookup does not disable still-loaded book actions.
    assert dialog.open_position_button.IsEnabled()
    assert dialog.review_book_line_button.IsEnabled()

    dialog.Destroy()
    owner.Destroy()
    database.close()
    _app.ProcessPendingEvents()


def test_book_line_with_custom_fen_practices_from_position_without_repertoire_entry(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "custom-fen-book-practice.sqlite3")
    owner = wx.Frame(None)
    dialog = StudyResourcesDialog(owner, database)
    fen = "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1"
    pgn = (
        '[Event "Custom book position"]\n[SetUp "1"]\n'
        f'[FEN "{fen}"]\n[Result "*"]\n\n1... Nc6 2. Nf3 *'
    )
    dialog._book_lines = [("Custom book position", pgn)]
    dialog.book_line_choice.SetItems(["Custom book position"])
    dialog.book_line_choice.SetSelection(0)
    dialog.book_line_color.SetSelection(1)
    captured = {}
    practice_dialog_class = ui_module.OpeningPracticeDialog

    class CapturedPractice:
        def __init__(self, _parent, item, _database, **kwargs):
            captured["item"] = item
            captured.update(kwargs)

        def ShowModal(self):
            return wx.ID_OK

        def Destroy(self):
            pass

    monkeypatch.setattr(ui_module, "OpeningPracticeDialog", CapturedPractice)
    dialog._practice_book_line(None)
    assert captured["starting_fen"] == chess.Board(fen).fen()
    assert captured["save_progress"] is False
    assert captured["item"]["color"] == "black"
    assert captured["item"]["moves_san"] == ["Nc6", "Nf3"]
    assert database.get_repertoire_entries("Custom book position", "black") == []

    practice = practice_dialog_class(
        owner, {"name": "Custom book position", "color": "black", "moves_san": ["Nc6", "Nf3"]},
        database, starting_fen=fen, save_progress=False, source_label="book line",
    )
    assert practice.position.fen() == chess.Board(fen).fen()
    assert practice.board._flipped
    practice.Destroy()
    dialog.Destroy()
    owner.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_major_workspace_dialogs_fit_available_display_work_area(monkeypatch):
    class FakeDisplay:
        @staticmethod
        def GetFromWindow(_parent):
            return 2

        def __init__(self, index):
            assert index == 2

        def GetClientArea(self):
            return wx.Rect(0, 0, 800, 600)

    monkeypatch.setattr(ui_module.wx, "Display", FakeDisplay)
    assert ui_module._fit_dialog_to_work_area(object(), (900, 760)) == (752, 552)


def test_study_tools_command_center_exposes_resources_and_position_context(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "study-tools-command-center.sqlite3")
    frame = ChessFrame(database)
    dialog = StudyResourcesDialog(frame, database, initial_fen=chess.STARTING_FEN)
    commands = ui_module._board_palette_commands(dialog)
    by_label = {command.label: command for command in commands}
    labels = set(by_label)
    assert {
        "Fetch Lichess puzzle", "Practice current puzzle", "Give puzzle hint",
        "Look up Masters and library games", "Open selected Masters game",
        "Open selected local game", "Open chess book", "Open selected book position",
        "Review selected book line", "Practice selected book line",
        "Bookmark current study position", "Read saved study bookmarks",
        "Open selected study bookmark",
    } <= labels
    assert by_label["Fetch Lichess puzzle"].enabled
    assert not by_label["Practice current puzzle"].enabled
    assert not by_label["Give puzzle hint"].enabled
    assert not by_label["Open selected book position"].enabled
    assert not by_label["Review selected book line"].enabled
    assert not by_label["Open selected study bookmark"].enabled
    context = ui_module._command_palette_context(dialog, frame)
    assert "Position FEN: " + chess.STARTING_FEN in context
    assert "Current workspace details:" in context

    opened = []
    monkeypatch.setattr(ui_module, "_open_command_palette", lambda owner: opened.append(owner))

    class KeyEvent:
        def GetKeyCode(self):
            return ord("K")

        def ControlDown(self):
            return True

        def AltDown(self):
            return False

        def ShiftDown(self):
            return False

        def Skip(self):
            raise AssertionError("Ctrl+K should be consumed by the command center")

    dialog._shortcut(KeyEvent())
    assert opened == [dialog]
    dialog.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_study_bookmarks_skip_invalid_fen_and_handle_stale_selection(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "study-bookmark-validation.sqlite3")
    frame = ChessFrame(database)
    dialog = StudyResourcesDialog(frame, database)
    invalid_fen = "8/8/8/8/8/8/8/8 w - - 0 1"
    bookmarks = [
        {"label": "Opening position", "fen": chess.STARTING_FEN},
        {"label": "Illegal board", "fen": invalid_fen},
        {"label": "Missing FEN"},
    ]
    database.set_setting("study.bookmarks", json.dumps(bookmarks))

    dialog._read_bookmarks(None)

    assert dialog.bookmark_choice.GetCount() == 1
    assert dialog._saved_bookmarks == [{"label": "Opening position", "fen": chess.STARTING_FEN}]
    assert dialog.bookmark_choice.IsEnabled()
    assert dialog.open_bookmark_button.IsEnabled()
    assert "Skipped 2 invalid record(s)" in dialog.status.GetLabel()
    assert json.loads(database.get_setting("study.bookmarks")) == bookmarks

    dialog._saved_bookmarks[0]["fen"] = "not a FEN"
    error = dialog._open_bookmark(None)
    assert "no longer a valid chess position" in error

    database.set_setting("study.bookmarks", json.dumps([{"label": "Broken", "fen": invalid_fen}]))
    dialog._read_bookmarks(None)
    assert not dialog.bookmark_choice.IsEnabled()
    assert not dialog.open_bookmark_button.IsEnabled()
    assert "No valid study bookmarks" in dialog.output.GetValue()
    dialog.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_lichess_puzzle_can_open_directly_in_training_board(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "puzzle-to-training.sqlite3")
    owner = wx.Frame(None)
    dialog = StudyResourcesDialog(owner, database)
    puzzle_fen = "rnbqkbnr/pppp1ppp/8/4p3/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 2"
    puzzle = Puzzle("puzzle123", puzzle_fen, ("Nf3", "Nc6"), 1200, ("opening",),
                    "https://lichess.org/training/puzzle123")
    dialog._show_puzzle(puzzle)
    assert dialog.practice_puzzle_button.IsEnabled()
    dialog._give_hint(None)
    dialog._give_hint(None)
    assert "key knight starts on g1" in dialog.output.GetValue()
    saved_exercise = next(
        item for item in database.get_training_positions()
        if int(item["id"]) == int(dialog._active_training_id)
    )
    assert chess.Board(saved_exercise["fen"]).fen() == chess.Board(puzzle_fen).fen()
    assert saved_exercise["solution_san"] == ["Nf3", "Nc6"]
    captured = {}

    class FakeTrainingBoard:
        def __init__(self, _parent, exercise, _database, *, lichess_puzzle=False):
            captured["exercise_id"] = exercise["id"]
            captured["prompt"] = exercise["prompt"]
            captured["lichess_puzzle"] = lichess_puzzle

        def ShowModal(self):
            return wx.ID_OK

        def Destroy(self):
            captured["closed"] = True

    monkeypatch.setattr(ui_module, "TrainingExerciseDialog", FakeTrainingBoard)
    dialog._practice_puzzle()
    assert captured["exercise_id"] == dialog._active_training_id
    assert "Lichess puzzle puzzle123" in captured["prompt"]
    assert captured["lichess_puzzle"] is True
    assert captured["closed"]
    dialog.Destroy()
    owner.Destroy()
    database.close()


def test_automatic_postgame_review_uses_verified_player_and_saves_full_review(tmp_path, monkeypatch):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "postgame.sqlite3")
    game_id = database.import_game(parse_pgn(
        '[Event "Finished"]\n[White "divine-9552"]\n[Black "Opponent"]\n'
        '[Result "1-0"]\n\n1. e4 e5 2. Nf3 1-0'
    ))
    database.set_setting("lichess.username", "divine-9552")
    database.set_setting("engine.path", "stockfish-test.exe")
    frame = ChessFrame(database)
    delivered = []
    engine_arguments = []
    review_arguments = []

    class FakeStockfish:
        def __init__(self, path, *, threads, hash_mb, options=None):
            engine_arguments.append((path, threads, hash_mb))

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    expected_reviews = [
        MoveReview(1, "e4", "White", "d4", "+0.20 pawns", "-0.30 pawns", 50,
                   "Inaccuracy threshold", "d4 d5"),
        MoveReview(2, "e5", "Black", "c5", "+0.20 pawns", "+0.30 pawns", 10,
                   "Below threshold", "c5 Nf3"),
        MoveReview(3, "Nf3", "White", "Nc3", "+0.30 pawns", "-0.10 pawns", 40,
                   "Below threshold", "Nc3 Nc6"),
    ]

    def fake_analyze(engine, initial_fen, moves, **kwargs):
        review_arguments.append((initial_fen, moves, kwargs))
        return expected_reviews

    class ImmediateThread:
        def __init__(self, *, target, **_kwargs):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(ui_module, "Stockfish", FakeStockfish)
    monkeypatch.setattr(ui_module, "analyze_game", fake_analyze)
    monkeypatch.setattr(ui_module.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(frame, "_finish_postgame_review", delivered.append)

    frame._start_postgame_review(game_id)
    app.Yield()

    assert engine_arguments == [("stockfish-test.exe", 1, 128)]
    initial_fen, moves, options = review_arguments[0]
    assert initial_fen == chess.STARTING_FEN
    assert [move["san"] for move in moves] == ["e4", "e5", "Nf3"]
    assert options["depth"] == 14
    assert delivered[0][1] == "White"
    assert len(database.get_game_review(game_id)) == 3
    frame.Destroy()
    database.close()
    app.Yield()


def test_live_announcement_switch_persists_and_keeps_position_fetching(tmp_path):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "live-announcements.sqlite3")
    frame = ChessFrame(database)
    spoken = []
    frame._accessibility_output.announce = lambda text, **_kwargs: spoken.append(text) or True
    frame._lichess_monitor_stop = threading.Event()
    frame._live_game_snapshot = {"fen": chess.STARTING_FEN, "move_count": 0}

    class CheckEvent:
        def __init__(self, checked):
            self.checked = checked

        def IsChecked(self):
            return self.checked

    frame._toggle_live_announcements(CheckEvent(False))
    assert database.get_setting("live.announcements_enabled") == "false"
    assert frame.announce_to_screen_reader("White played e4.") is False
    assert frame._live_game_snapshot["fen"] == chess.STARTING_FEN
    assert spoken == []

    frame._lichess_monitor_stop = None
    assert frame.announce_to_screen_reader("The live monitor has stopped.") is True
    assert spoken == ["The live monitor has stopped."]
    frame._toggle_live_announcements(CheckEvent(True))
    assert database.get_setting("live.announcements_enabled") == "true"
    assert spoken[-1] == "Live game announcements enabled."
    frame.Destroy()
    database.close()
    app.Yield()


def test_general_settings_persist_and_schedule_startup_dashboard(tmp_path, monkeypatch):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "general-settings.sqlite3")
    frame = ChessFrame(database)
    dialog = GeneralSettingsDialog(frame, database)
    assert dialog.startup_view.GetName() == "View shown when Chess Assistant opens"
    assert dialog.language.GetName() == "Chess Assistant interface language"
    assert dialog.position_style.GetName() == "Default position announcement detail"
    assert not hasattr(dialog, "live_announcements")
    assert dialog.speak_legal_moves.GetName() == (
        "Speak each piece's legal destination squares when its board square receives focus"
    )
    assert dialog.announcement_priority.GetName() == "Screen reader speech priority for Chess Assistant announcements"
    dialog.startup_view.SetSelection(1)
    dialog.position_style.SetSelection(3)
    dialog.speak_legal_moves.SetValue(True)
    dialog.announcement_priority.SetSelection(2)
    dialog.save(database)
    dialog.Destroy()
    assert database.get_setting("general.startup_view") == "dashboard"
    assert database.get_setting("chess.position_announcement_style") == "files"
    assert database.get_setting("chess.speak_legal_moves_on_focus") == "true"
    assert database.get_setting("live.announcements_enabled") is None
    assert database.get_setting("general.language") == "en"
    assert database.get_setting("accessibility.announcement_priority") == "now"
    priority_calls = []
    frame.nvda_announce = lambda text, **kwargs: priority_calls.append((text, kwargs["priority"]))
    assert frame.announce_to_screen_reader("Priority test") is True
    assert priority_calls == [("Priority test", "now")]

    queued = []
    monkeypatch.setattr(ui_module.wx, "CallAfter", lambda callback, *args: queued.append((callback, args)))
    schedule_startup_view(frame)
    assert queued == [(frame._show_dashboard, (None,))]
    database.set_setting("general.startup_view", "library")
    schedule_startup_view(frame)
    assert len(queued) == 1
    frame.Destroy()
    database.close()
    app.Yield()


def test_library_keyboard_entry_points_have_accessible_names(tmp_path):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "accessible-library.sqlite3")
    frame = ChessFrame(database)

    assert frame.search.GetName() == "Search games by player, opening, or ECO code"
    assert frame.search.GetHint() == "Search by player, opening, or ECO code"
    assert frame.import_button.GetLabelText() == "Import PGN…"
    assert frame.games.GetName() == "Saved chess games"
    assert [frame.games.GetColumn(i).GetText() for i in range(frame.games.GetColumnCount())] == [
        "White", "Black", "Date", "Result", "Opening", "Tags",
    ]
    assert frame.status.GetName() == "Status"

    frame.Show()
    app.Yield()
    assert wx.Window.FindFocus() == frame.search

    frame.Destroy()
    database.close()
    app.Yield()


def test_ai_settings_save_endpoint_and_vault_key_without_revealing_saved_key(tmp_path, monkeypatch):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "ai-settings-save.sqlite3")
    frame = ChessFrame(database)
    vault = {}
    deleted = []

    class FakeCredentialStore:
        def set(self, name, value):
            vault[name] = value

        def delete(self, name):
            deleted.append(name)
            vault.pop(name, None)

    monkeypatch.setattr(ui_module, "CredentialStore", FakeCredentialStore)
    settings = AICoachSettingsDialog(frame, database)
    settings.endpoint.SetValue("https://api.example.test/v1")
    settings.model.SetValue("organization/model-name")
    settings.api_key.SetValue("temporary-test-key")
    settings.max_tokens.SetValue("900")
    settings.streaming.SetValue(True)
    settings.instructions.SetValue("Use short, grounded explanations.")
    settings.save()

    assert database.get_setting("ai.endpoint") == "https://api.example.test/v1"
    assert database.get_setting("ai.model") == "organization/model-name"
    assert database.get_setting("ai.max_output_tokens") == "900"
    assert database.get_setting("ai.streaming") == "true"
    assert database.get_setting("ai.instructions") == "Use short, grounded explanations."
    assert vault == {"openai_api_key": "temporary-test-key"}
    assert settings.api_key.GetValue() == ""
    settings.Destroy()

    remove_settings = AICoachSettingsDialog(frame, database)
    remove_settings.remove_key.SetValue(True)
    remove_settings.save()
    assert deleted == ["openai_api_key"]
    assert vault == {}
    assert remove_settings.api_key.GetValue() == ""
    remove_settings.Destroy()
    frame.Destroy()
    database.close()
    app.Yield()


def test_coach_stream_updates_visible_dialog_and_ignores_late_chunks_after_close():
    app = wx.App.GetInstance() or wx.App(False)
    parent = wx.Frame(None, title="Coach stream test")
    parent.Show()
    dialog = CoachAnswerDialog(parent, "")
    dialog.set_generating()
    observed = []

    dialog.Show()
    app.Yield()
    dialog.append_chunk("A clear ")
    dialog.append_chunk("plan.")
    observed.append(dialog.answer.GetValue())
    dialog.finish("A clear plan.")
    assert observed == ["A clear plan."]
    assert dialog.close_button.IsEnabled()

    class WindowDestroyed:
        def GetEventObject(self):
            return dialog

        @staticmethod
        def Skip():
            pass

    dialog._on_destroy(WindowDestroyed())
    assert dialog._destroyed
    dialog.append_chunk("late chunk")
    dialog.finish("late response")
    assert dialog._destroyed
    dialog.Destroy()
    parent.Destroy()
    app.Yield()


def test_accessible_frames_and_dialogs_construct_without_showing(tmp_path, monkeypatch):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "ui.sqlite3")
    recording_id = database.create_recording("White", "Black")
    game_id = database.import_game(parse_pgn('[Event "Smoke"]\n[White "divine-9552"]\n[Black "Opponent"]\n[Result "*"]\n\n1. e4 *'))
    game = dict(database.connection.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone())
    moves = [dict(row) for row in database.connection.execute("SELECT ply,san,fen FROM moves WHERE game_id=?", (game_id,))]

    frame = ChessFrame(database)
    assert ChessFrame._size_for_work_area((1080, 760), wx.Rect(0, 0, 1366, 768)) == (1080, 720)
    assert ChessFrame._size_for_work_area((1080, 760), wx.Rect(0, 0, 800, 600)) == (752, 552)
    work_area = wx.Display(0).GetClientArea()
    assert frame.GetSize().width <= work_area.width
    assert frame.GetSize().height <= work_area.height
    frame.Show()
    app.Yield()
    assert frame.games.GetItemCount() == 1
    assert frame.search.GetName() == "Search games by player, opening, or ECO code"
    assert frame.search.HasFocus()
    assert not frame.open_selected_button.IsEnabled()
    assert not frame._selection_menu_items["report"].IsEnabled()
    assert not frame._selection_menu_items["compare"].IsEnabled()
    assert not frame._selection_menu_items["export"].IsEnabled()
    frame.games.Select(0, True)
    app.Yield()
    assert frame.open_selected_button.IsEnabled()
    assert frame.report_selected_button.IsEnabled()
    assert frame._selection_menu_items["report"].IsEnabled()
    assert frame._selection_menu_items["export"].IsEnabled()
    assert not frame._selection_menu_items["compare"].IsEnabled()
    assert not frame.compare_selected_button.IsEnabled()
    assert "1 game selected" in frame.selection_summary.GetLabel()
    frame.games.Select(0, False)
    app.Yield()
    assert frame.dashboard_button.GetLabel() == "Workspace dashboard"
    assert frame.dashboard_button.GetName().startswith("Open workspace dashboard")
    dashboard = DashboardDialog(frame, "Dashboard", "Database status: integrity ok.")
    assert isinstance(dashboard.content_panel, wx.ScrolledWindow)
    assert DashboardDialog._size_for_work_area((920, 900), wx.Rect(0, 0, 1366, 768)) == (920, 720)
    assert DashboardDialog._page_scroll_delta(700, 14) == 49
    dashboard.content_panel.SetVirtualSize((1000, 4000))
    dashboard.content_panel.Scroll(0, 0)
    dashboard._scroll_dashboard_page(1)
    assert dashboard.content_panel.GetViewStart()[1] > 0
    dashboard._scroll_dashboard_page(-1)
    assert dashboard.content_panel.GetViewStart()[1] == 0
    assert dashboard.report.GetName() == "Chess assistant dashboard status report"
    assert dashboard.command_finder_button.GetLabel() == "Find a command…"
    assert "all available application commands" in dashboard.command_finder_button.GetName()
    assert set(dashboard.workspace_action_buttons) == {
        "Teach me", "Study tools", "Import games", "My study lines", "Opening performance",
        "Training", "Chess intelligence", "Play vs engine", "Monitor Lichess", "Tournament desk",
        "Settings", "Diagnostics", "Reviewed games", "Game library", "Review latest game",
        "Games needing review", "Resume recording", "Historical statistics", "Coach notes and goals", "Board editor",
    }
    assert set(dashboard.workspace_action_groups) == {
        "Learn and study", "Play and analyze", "Review and library", "Prepare and improve", "Settings and app",
    }
    grouped_buttons = [button for buttons in dashboard.workspace_action_groups.values()
                       for button in buttons]
    assert len(grouped_buttons) == len(dashboard.workspace_action_buttons)
    assert {button.GetLabel() for button in dashboard.workspace_action_groups["Learn and study"]} == {
        "Teach me", "Study tools", "My study lines", "Opening performance", "Training",
    }
    assert {button.GetLabel() for button in dashboard.workspace_action_groups["Settings and app"]} == {
        "Settings", "Diagnostics",
    }
    assert "Reviewed games" in {
        button.GetLabel() for button in dashboard.workspace_action_groups["Review and library"]
    }
    assert "Games needing review" in {
        button.GetLabel() for button in dashboard.workspace_action_groups["Review and library"]
    }
    assert "Review latest game" in {
        button.GetLabel() for button in dashboard.workspace_action_groups["Review and library"]
    }
    assert not dashboard.workspace_action_buttons["Review latest game"].IsEnabled()
    assert not dashboard.workspace_action_buttons["Resume recording"].IsEnabled()
    assert "Game library" in {
        button.GetLabel() for button in dashboard.workspace_action_groups["Review and library"]
    }
    assert dashboard.workspace_action_buttons["Reviewed games"].GetName() == (
        "Open games with a saved Stockfish move review"
    )
    assert dashboard.workspace_action_buttons["Games needing review"].GetName() == (
        "Open games without a saved Stockfish move review"
    )
    assert dashboard.workspace_action_buttons["Study tools"].GetName().startswith("Open Lichess puzzles")
    assert dashboard.workspace_action_buttons["Monitor Lichess"].GetName() == "Follow a Lichess game or broadcast"
    dashboard.Destroy()
    assert not (frame.games.GetWindowStyleFlag() & wx.LC_SINGLE_SEL)
    assert frame._lichess_monitor_item.GetItemLabelText() == "Monitor Lichess public game moves…"
    assert frame._postgame_review_stop_item.GetItemLabelText() == "Cancel automatic post-game review"
    assert not frame._postgame_review_stop_item.IsEnabled()
    menu_bar = frame.GetMenuBar()
    menu_names = [menu_bar.GetMenuLabel(index) for index in range(menu_bar.GetMenuCount())]
    assert menu_names == ["&File", "&Library", "&Play and Analyze", "&Study and Train", "&Live Games", "Se&ttings", "&Help"]
    assert menu_bar.GetMenu(1).FindItem("Compare selected games…") != wx.NOT_FOUND
    assert menu_bar.GetMenu(1).FindItem("Player dossier and name aliases…") != wx.NOT_FOUND
    assert menu_bar.GetMenu(1).FindItem("Save current library search…") != wx.NOT_FOUND
    assert menu_bar.GetMenu(1).FindItem("Load saved library search…") != wx.NOT_FOUND
    assert menu_bar.GetMenu(1).FindItem("Search games by move motif…") != wx.NOT_FOUND
    assert menu_bar.GetMenu(1).FindItem("Show games needing Stockfish review") != wx.NOT_FOUND
    assert menu_bar.GetMenu(3).FindItem("Teach me: guided chess lessons…") != wx.NOT_FOUND
    assert menu_bar.GetMenu(4).FindItem("Monitor Lichess public game moves…") != wx.NOT_FOUND
    assert menu_bar.GetMenu(6).FindItem("Find a command…") != wx.NOT_FOUND
    assert frame._play_stockfish_item.GetMenu() is menu_bar.GetMenu(2)
    position_search = ui_module.PositionSearchDialog(frame, frame.database)
    assert position_search.reference_tree_button.GetLabel() == "Local continuation tree"
    assert "next moves and results" in position_search.reference_tree_button.GetName()
    position_search.Destroy()
    command_catalog = frame._menu_command_catalog()
    assert any(command.path == "Study and Train" and command.label == "Teach me: guided chess lessons…"
               for command in command_catalog)
    report_command = next(command for command in command_catalog
                          if command.label == "Create AI + Stockfish report for selected game…")
    assert not report_command.enabled
    assert "Select exactly one saved game first" in report_command.description
    palette = CommandPaletteDialog(frame, command_catalog)
    assert palette.search.GetName().startswith("Search all app, settings, and current-board actions")
    assert palette.context.GetName() == "Read-only current board position, analysis, and application status"
    assert palette.info_tabs.GetName() == "Command center information tabs"
    assert [palette.info_tabs.GetPageText(index) for index in range(palette.info_tabs.GetPageCount())] == [
        "Action details", "Position & status"
    ]
    assert palette.details.GetWindowStyleFlag() & wx.TE_READONLY
    assert palette.context.GetWindowStyleFlag() & wx.TE_READONLY
    assert palette.results.GetCount() > 20
    palette.search.SetValue("training")
    assert palette.results.GetCount() > 0
    assert all("training" in palette.results.GetString(index).casefold()
               for index in range(palette.results.GetCount()))
    assert palette.selected_command_id() is not None
    palette.search.SetValue("Create AI + Stockfish report")
    assert palette.selected_command() is not None
    assert not palette.selected_command().enabled
    assert not palette.run_button.IsEnabled()
    assert "Unavailable now" in palette.details.GetValue()
    palette._run_selected(None)
    palette.Destroy()
    spoken = []
    frame.nvda_announce = lambda text, **_kwargs: spoken.append(text)
    frame._on_lichess_stream_announcement("White played e4. Black to move.")
    assert spoken == ["White played e4. Black to move."]
    speech_settings = SpeechSettingsDialog(frame, database)
    assert speech_settings.output_mode.GetName() == "Chess Assistant speech and accessibility output"
    assert speech_settings.tts_engine.GetName() == (
        "Voice used for Chess Assistant interface, board, and action announcements"
    )
    assert speech_settings.tts_engine.GetSelection() == 0
    speech_settings.tts_engine.SetSelection(1)
    speech_settings.output_mode.SetSelection(2)
    speech_settings.save(database)
    assert database.get_setting("accessibility.tts_engine") == "nvda"
    assert database.get_setting("accessibility.speech_enabled") == "false"
    assert database.get_setting("accessibility.output_mode") == "none"
    assert frame.announce_to_screen_reader("suppressed") is False
    assert spoken == ["White played e4. Black to move."]
    speech_settings.output_mode.SetSelection(1)
    speech_settings.tts_engine.SetSelection(2)
    speech_settings.save(database)
    assert database.get_setting("accessibility.output_mode") == "speech"
    assert database.get_setting("accessibility.tts_engine") == "sapi"
    assert frame.announce_to_screen_reader("speech output") is True
    assert spoken[-1] == "speech output"
    postgame_reviews = []
    monkeypatch.setattr(frame, "_start_postgame_review", postgame_reviews.append)
    frame._finish_lichess_monitor("stream failed", 81, True)
    assert postgame_reviews == []
    frame._finish_lichess_monitor(None, 81, True)
    assert postgame_reviews == [81]
    speech_settings.output_mode.SetSelection(0)
    speech_settings.tts_engine.SetSelection(0)
    speech_settings.save(database)
    speech_settings.Destroy()
    monitor_options = LichessMonitorDialog(frame, "MyAccount", engine_configured=True)
    assert monitor_options.get_values() == ("", False, False)
    assert not hasattr(monitor_options, "spectator_analysis")
    assert not hasattr(monitor_options, "frequency")
    assert monitor_options.auto_save_note.GetName() == "Automatic PGN saving behavior for monitored games"
    assert monitor_options.analyze_after_game.IsEnabled()
    monitor_options.analyze_after_game.SetValue(True)
    assert monitor_options.get_values() == ("", True, False)
    monitor_options.Destroy()
    monitor_options = LichessMonitorDialog(frame, "MyAccount", engine_configured=False)
    assert not monitor_options.analyze_after_game.IsEnabled()
    monitor_options.Destroy()
    filters = GameFiltersDialog(frame, {"reviewed": True})
    assert filters.get_filters()["sort_by"] == "date_desc"
    assert filters.get_filters()["reviewed"] is True
    assert filters.reviewed.GetName() == "Filter games by whether a Stockfish move review is saved"
    filters.Destroy()
    position_style = PositionAnnouncementStyleDialog(frame, "summary")
    assert position_style.style.GetName() == "Position announcement detail"
    assert position_style.get_value() == "summary"
    position_style.Destroy()
    position_style = PositionAnnouncementStyleDialog(frame, "threats")
    assert position_style.get_value() == "threats"
    position_style.Destroy()
    explorer = OpeningExplorerDialog(frame, database.opening_repertoire("divine-9552"), "divine-9552")
    assert explorer.list.GetName() == "Opening repertoire results"
    assert explorer.FindWindowByLabel("Browse theoretical opening database…").GetName() == "Browse bundled theoretical openings"
    explorer.Destroy()
    theory = OpeningDatabaseDialog(frame)
    assert theory.list.GetName() == "Bundled theoretical opening lines"
    assert theory.more_button.GetName() == "Load the next page of theoretical openings"
    assert theory.list.GetItemCount() == 200
    theory._load_next_page()
    assert theory.list.GetItemCount() == 400
    theory.search.SetValue("B12")
    theory._refresh()
    assert theory.list.GetItemCount() > 0
    class OpeningEvent:
        @staticmethod
        def GetIndex():
            return 0
    theory._select(OpeningEvent())
    assert "Theory line: 1. e4 1... c6" in theory.details.GetValue()
    theory.Destroy()
    new_recording = NewRecordingDialog(frame)
    manual_recording = ManualRecordingDialog(frame, database, recording_id)
    assert manual_recording.san.GetName() == "Enter next move in standard algebraic notation"
    assert manual_recording.record_button.GetName() == "Record this legal chess move"
    assert manual_recording.legal_moves_button.GetName() == "Read legal moves for the current recording position"
    manual_commands = {command.label: command
                       for command in ui_module._board_palette_commands(manual_recording)}
    assert {"Record move from SAN field", "List legal recording moves", "Pause or resume recording",
            "Finish and save recorded game", "Save and close recording"} <= manual_commands.keys()
    assert manual_commands["Record move from SAN field"].enabled
    assert not manual_commands["Save and close recording"].keep_open
    board_palette = ui_module._board_palette_commands(manual_recording)
    workflow_palette = ui_module._workflow_palette_commands(manual_recording)
    combined_palette = (frame._menu_command_catalog() + board_palette + workflow_palette
                        + ui_module._window_palette_commands(frame, manual_recording))
    combined_labels = [command.label for command in combined_palette]
    assert len(combined_labels) == len(set(combined_labels))
    manual_recording._toggle_pause(None)
    paused_commands = {command.label: command
                       for command in ui_module._board_palette_commands(manual_recording)}
    assert not paused_commands["Record move from SAN field"].enabled
    manual_recording.Destroy()
    new_recording.Destroy()
    replay = GameViewerDialog(frame, game, moves, database)
    assert replay._game_view_mode == "actions" or replay._game_view_mode == "board"
    replay._set_game_view("actions", announce=False)
    assert replay._game_view_mode == "actions"
    replay._set_game_view("board", announce=False)
    assert replay._game_view_mode == "board"

    class ControlArrow:
        def __init__(self, key_code):
            self.key_code = key_code

        def GetKeyCode(self):
            return self.key_code

        def ControlDown(self):
            return True

    replay._on_board_shortcut(ControlArrow(wx.WXK_DOWN))
    assert replay._game_view_mode == "actions"
    replay._on_board_shortcut(ControlArrow(wx.WXK_UP))
    assert replay._game_view_mode == "board"
    palette = {command.label: command for command in ui_module._board_palette_commands(replay)}
    assert palette["Create combined game report"].enabled is False
    assert palette["Read saved coaching history"].enabled is False
    assert palette["Close current board"].enabled
    database.set_setting("engine.path", "stockfish.exe")
    database.save_coaching_session(game_id, 1, "Why e4?", "It controls the center.", {})
    palette = {command.label: command for command in ui_module._board_palette_commands(replay)}
    assert palette["Create combined game report"].enabled
    assert palette["Read saved coaching history"].enabled
    assert replay.move_list.GetCount() == 2
    assert "White king on e1" in replay.position.GetValue()
    assert replay.live_analysis_button.GetName() == "Start Stockfish live analysis of selected local position"
    assert replay.stop_live_analysis_button.GetName() == "Stop Stockfish live analysis"
    assert replay.live_analysis_output.GetName() == "Read-only Stockfish analysis results and live updates"
    assert replay.live_interval.GetName() == "Live Stockfish update interval"
    board_sections = {
        child.GetLabel() for child in replay.GetChildren()[0].GetChildren()
        if isinstance(child, wx.StaticBox)
    }
    assert board_sections == {
        "Analyze this position", "Review this game", "Study and improve", "Board and navigation",
    }
    replay.live_interval.SetSelection(2)
    replay._save_live_interval(None)
    assert database.get_setting("engine.live_update_interval") == "2.0"

    class FakeAnalysisHandle:
        stopped = False

        def stop(self):
            self.stopped = True

    replay._live_analysis_cancel = threading.Event()
    replay._live_analysis_handle = FakeAnalysisHandle()
    class PositionEvent:
        def GetSelection(self):
            return 1

    replay._select_position(PositionEvent())
    assert replay._live_analysis_cancel.is_set()
    assert replay._live_analysis_handle.stopped
    assert "Black king on e8" in replay.position.GetValue()
    replay._finish_live_analysis(([], None), True)
    assert replay.coach_button.GetName() == "Ask AI coach about selected position"
    assert replay.whole_game_button.GetName() == "Analyze every position in the saved game"
    assert replay.game_review_button.GetName() == "Read the saved whole-game engine review"
    assert replay.variation_browser_button.GetName() == "Browse alternate PGN move variations"
    variation_dialog = PGNVariationDialog(frame, [
        PGNVariation("Alternative 2 to 1. e4", "1. d4 d5"),
    ])
    assert variation_dialog.list.GetName() == "Alternate PGN variations"
    assert "1. d4 d5" in variation_dialog.details.GetValue()
    variation_dialog.Destroy()
    assert replay.repertoire_button.GetName() == "Save moves through selected position to my repertoire"
    assert replay.legal_moves_button.GetName() == "Read legal moves for the selected game position"
    frame._active_game_viewer = replay
    assert frame.dispatch_game_action("_gesture_announce_position")
    assert "White to move" in spoken[-1]
    assert frame.dispatch_game_action("_gesture_announce_opening")
    assert spoken[-1].startswith("No opening matched this position in the bundled database")
    assert frame.dispatch_game_action("_gesture_announce_game_status")
    assert "Your color: White" in spoken[-1]
    frame._active_game_viewer = None
    save_line = SaveRepertoireLineDialog(frame, game, "white")
    assert save_line.get_values()["color"] == "white"
    save_line.Destroy()
    analysis_settings = GameAnalysisSettingsDialog(frame, database)
    assert analysis_settings.inaccuracy.GetValue() == 50
    analysis_settings.Destroy()
    engine_settings = StockfishSettingsDialog(frame, database)
    assert engine_settings.depth.GetValue() == 16
    assert engine_settings.multipv.GetValue() == 3
    engine_settings.mode.SetSelection(1)
    engine_settings.time_limit.SetValue("1.25")
    database.set_setting("engine.identity", json.dumps({"name": "Test UCI"}))
    database.set_setting("engine.uci_options", json.dumps({
        "Skill Level": {"type": "spin", "min": 0, "max": 20, "default": 10},
        "Style": {"type": "combo", "choices": ["Normal", "Aggressive"], "default": "Normal"},
    }))
    engine_settings.custom_options.SetValue('{"Skill Level": 12, "Style": "Aggressive"}')
    engine_settings.save()
    assert database.get_setting("engine.limit_mode") == "time"
    assert database.get_setting("engine.time_limit") == "1.25"
    assert json.loads(database.get_setting("engine.custom_options")) == {
        "Skill Level": 12, "Style": "Aggressive",
    }
    engine_settings.custom_options.SetValue('{"Skill Level": 21}')
    with pytest.raises(ValueError, match="no more than 20"):
        engine_settings.save()
    engine_settings.custom_options.SetValue('{"Not advertised": true}')
    with pytest.raises(ValueError, match="does not advertise"):
        engine_settings.save()
    engine_settings.Destroy()
    lichess_settings = LichessAccountSettingsDialog(frame, database)
    assert lichess_settings.token.GetWindowStyleFlag() & wx.TE_PASSWORD
    lichess_settings.Destroy()
    settings = AICoachSettingsDialog(frame, database)
    assert settings.endpoint.GetName() == "API endpoint (blank uses SDK default)"
    assert settings.model.GetName() == "Model name"
    assert settings.temperature.GetName() == "Temperature (blank uses model default)"
    assert settings.max_tokens.GetName() == "Maximum output tokens"
    assert settings.timeout.GetName() == "Timeout in seconds"
    assert settings.api_key.GetName() == "API key (stored securely)"
    assert settings.api_key.GetWindowStyleFlag() & wx.TE_PASSWORD
    assert settings.instructions.GetName() == "Coaching instructions"
    assert settings.streaming.GetLabel() == "Use streamed API responses"
    assert settings.remove_key.GetLabel() == "Remove the saved API key"
    assert settings.endpoint.GetValue() == ""
    response = CoachAnswerDialog(frame, "AI generated sample response.")
    history = TextDisplayDialog(frame, "History", "No saved games.")
    database.save_repertoire_line("King's Pawn", "white", ["e4"], source_game_id=game_id)
    repertoire = OpeningRepertoireDialog(frame, database)
    assert repertoire.list.GetItemCount() == 1

    dashboard_reports = []

    class CapturedDashboard:
        def __init__(self, _parent, _title, report, **_kwargs):
            dashboard_reports.append(report)

        @staticmethod
        def ShowModal():
            return wx.ID_OK

        @staticmethod
        def Destroy():
            pass

    monkeypatch.setattr("chess_assistant.ui.DashboardDialog", CapturedDashboard)
    frame._lichess_monitor_stop = threading.Event()
    frame._live_game_snapshot = {
        "game_id": "abcd1234", "white": "Alice", "black": "Bob", "player_color": "black",
        "fen": chess.STARTING_FEN, "move_count": 4, "status": "In progress",
    }
    frame._show_dashboard()
    assert "Live monitored game abcd1234: Alice as White versus Bob as Black; your color black" in dashboard_reports[0]
    assert "Current live position from the public feed delayed by three moves" in dashboard_reports[0]
    assert "Player identity is not verified. Engine evaluations and move advice remain disabled." in dashboard_reports[0]
    frame._lichess_monitor_stop = None

    repertoire.Destroy()
    history.Destroy()
    response.Destroy()
    settings.Destroy()
    replay.Destroy()
    frame.Destroy()
    database.close()
    app.ProcessPendingEvents()


def test_command_center_groups_actions_by_workflow_and_sorts_within_each_group():
    _app = wx.App.GetInstance() or wx.App(False)
    parent = wx.Dialog(None, title="Command ordering")
    commands = [
        CommandPaletteEntry("Settings", "Open settings", "settings", "Settings"),
        CommandPaletteEntry("Current board", "Speak evaluation", "eval", "Current board"),
        CommandPaletteEntry("Current board", "Analyze position", "analyze", "Current board"),
        CommandPaletteEntry("Workspace", "Open dashboard", "dashboard", "Workspace"),
    ]
    palette = CommandPaletteDialog(parent, commands)

    assert [palette.category.GetString(index) for index in range(palette.category.GetCount())] == [
        "All commands", "Current board", "Workspace", "Settings",
    ]
    assert [palette.results.GetString(index).split(" · ", 1)[1].split("   [", 1)[0]
            for index in range(palette.results.GetCount())] == [
        "Analyze position", "Speak evaluation", "Open dashboard", "Open settings",
    ]

    palette.Destroy()
    parent.Destroy()


def test_board_command_center_marks_ai_coach_unavailable_until_model_and_key_exist(monkeypatch, tmp_path):
    database = GameDatabase(tmp_path / "ai-command-readiness.sqlite3")
    stored_key = {"value": None}

    class CredentialStore:
        def get(self, _name):
            return stored_key["value"]

    class Button:
        enabled = True

        def IsEnabled(self):
            return self.enabled

    class BoardOwner:
        def __init__(self):
            self.database = database
            self.coach_button = Button()

        def _ask_coach(self, _event):
            pass

    monkeypatch.setattr(ui_module, "CredentialStore", CredentialStore)
    board = BoardOwner()

    command = next(item for item in ui_module._board_palette_commands(board)
                   if item.label == "Ask AI coach")
    assert not command.enabled
    assert "Set the AI model" in command.description

    database.set_setting("ai.model", "test-model")
    command = next(item for item in ui_module._board_palette_commands(board)
                   if item.label == "Ask AI coach")
    assert not command.enabled
    assert "Save an API key" in command.description

    stored_key["value"] = "secret-value"
    board.coach_button.enabled = False
    command = next(item for item in ui_module._board_palette_commands(board)
                   if item.label == "Ask AI coach")
    assert not command.enabled

    board.coach_button.enabled = True
    command = next(item for item in ui_module._board_palette_commands(board)
                   if item.label == "Ask AI coach")
    assert command.enabled
    assert "secret-value" not in command.description

    database.close()


def test_board_command_center_lists_intelligence_actions_with_readiness_and_shortcuts(tmp_path):
    database = GameDatabase(tmp_path / "board-intelligence-commands.sqlite3")
    database.set_setting("lichess.username", "Alice")
    database.set_setting("keyboard.board.player_train", "ctrl+alt+t")
    database.set_setting("ml.maia3.executable", str(tmp_path / "not-installed.exe"))

    class BoardOwner:
        def __init__(self):
            self.database = database
            self.board_state = chess.Board()
            self.human_color = chess.WHITE
            self.opponent_name = "Bob"

    board = BoardOwner()
    commands = {item.identifier: item for item in ui_module._board_palette_commands(board)}

    assert "board:ml:player_predict" in commands
    assert not commands["board:ml:player_predict"].enabled
    assert "Train a model for Alice" in commands["board:ml:player_predict"].description
    assert not commands["board:ml:player_train"].enabled
    assert "Import at least 50 more game(s)" in commands["board:ml:player_train"].description
    assert commands["board:ml:player_train"].shortcut == "ctrl+alt+t"
    assert not commands["board:ml:maia_predict"].enabled
    assert "Configure an existing Maia-3" in commands["board:ml:maia_predict"].description
    assert "board:ml:training_plan" in commands
    assert commands["board:ml:training_plan"].enabled

    for index in range(50):
        database.import_game(parse_pgn(
            f'[Event "Style sample {index}"]\n[White "Alice"]\n[Black "Bob"]\n'
            f'[Date "2026.12.{(index % 28) + 1:02d}"]\n[Result "*"]\n\n1. e4 e5 *'
        ))
    commands = {item.identifier: item for item in ui_module._board_palette_commands(board)}
    assert commands["board:ml:player_train"].enabled
    assert "50 games with moves are available" in commands["board:ml:player_train"].description

    executable = tmp_path / "maia3.exe"
    executable.write_bytes(b"placeholder")
    database.set_setting("ml.maia3.executable", str(executable))
    commands = {item.identifier: item for item in ui_module._board_palette_commands(board)}
    assert commands["board:ml:maia_predict"].enabled
    assert commands["board:ml:maia_auto"].label == "Turn automatic Maia-3 predictions on"
    assert commands["board:ml:auto_learn"].label == "Turn automatic player learning off"

    database.close()


def test_library_context_actions_follow_multi_selection(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "library-selection-actions.sqlite3")
    database.import_game(parse_pgn('[Event "One"]\n[White "A"]\n[Black "B"]\n[Result "*"]\n\n1. e4 *'))
    database.import_game(parse_pgn('[Event "Two"]\n[White "C"]\n[Black "D"]\n[Result "*"]\n\n1. d4 *'))
    frame = ChessFrame(database)
    frame.Show()
    wx.App.GetInstance().Yield()

    frame.games.Select(0, True)
    frame.games.Select(1, True)
    wx.App.GetInstance().Yield()

    assert frame.compare_selected_button.IsEnabled()
    assert frame.organize_selected_button.IsEnabled()
    assert frame.export_selected_button.IsEnabled()
    assert not frame.open_selected_button.IsEnabled()
    assert not frame.report_selected_button.IsEnabled()
    assert "2 games selected" in frame.selection_summary.GetLabel()
    assert "Ctrl+Shift+C compares" in frame.library_action_shortcut_help.GetLabel()
    palette_commands = {command.label: command for command in frame._menu_command_catalog()}
    assert "Select exactly one saved game" in palette_commands[
        "Create AI + Stockfish report for selected game…"
    ].description
    assert "Select exactly one saved game" in palette_commands["Delete selected game…"].description

    class ShortcutEvent:
        def __init__(self, letter):
            self.letter = letter

        def GetKeyCode(self): return ord(self.letter)
        def ControlDown(self): return True
        def ShiftDown(self): return True
        def AltDown(self): return False

    invoked = []
    frame._compare_selected_games = lambda _event: invoked.append("compare")
    frame._on_game_library_shortcut(ShortcutEvent("C"))
    assert invoked == ["compare"]
    frame.games.Select(1, False)
    wx.App.GetInstance().Yield()
    frame._create_selected_game_report = lambda _event: invoked.append("report")
    frame._on_game_library_shortcut(ShortcutEvent("R"))
    assert invoked == ["compare", "report"]

    frame.Destroy()
    database.close()


def test_dashboard_shows_only_current_spectator_analysis():
    snapshot = {
        "fen": chess.STARTING_FEN,
        "spectator_analysis": {
            "fen": chess.STARTING_FEN,
            "white_eval": "+0.31",
            "black_eval": "-0.31",
            "best_move": "e4",
            "candidate_lines": "e4: e4 e5; d4: d4 d5",
        },
    }
    report = ui_module._dashboard_spectator_analysis(snapshot, "Live game")
    assert report == [
        "Live game Stockfish evaluation: White +0.31; Black -0.31; best move for White e4.",
        "Live game Stockfish candidate lines: e4: e4 e5; d4: d4 d5.",
    ]
    changed_position = chess.Board()
    changed_position.push_san("e4")
    snapshot["fen"] = changed_position.fen()
    assert ui_module._dashboard_spectator_analysis(snapshot, "Live game") == [
        "Live game Stockfish evaluation and candidates: pending for the current position."
    ]


def test_live_dashboard_long_analysis_wraps_to_available_width(tmp_path):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "live-dashboard-wrap.sqlite3")
    frame = ChessFrame(database)
    frame._lichess_monitor_stop = threading.Event()
    fen = chess.STARTING_FEN
    frame._live_game_snapshot = {
        "fen": fen,
        "white": "White player",
        "black": "Black player",
        "status": "In progress",
        "move_count": 24,
        "spectator_analysis": {
            "fen": fen,
            "white_eval": "+0.25",
            "black_eval": "-0.25",
            "best_move": "Nf3",
            "candidate_lines": "; ".join(
                f"line {index}: Nf3 d5 g3 Nf6 Bg2 e6 O-O Be7 c4 O-O"
                for index in range(24)
            ),
        },
    }
    dashboard = DashboardDialog(
        frame, "Live dashboard", "Ready", fen=fen, live_frame=frame,
    )
    dashboard.Show()
    dashboard.SetSize((920, 650))
    app.Yield()
    dashboard._refresh_live_position(None)
    dashboard.content_panel.Layout()
    dashboard.content_panel.FitInside()
    assert dashboard._live_status.GetBestSize().width <= dashboard.content_panel.GetClientSize().width
    assert dashboard.content_panel.GetVirtualSize().width <= dashboard.content_panel.GetClientSize().width

    dashboard.Destroy()
    frame._lichess_monitor_stop = None
    frame.Destroy()
    database.close()
    app.ProcessPendingEvents()


def test_late_board_intelligence_result_ignores_destroyed_game_window(tmp_path):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "late-board-result.sqlite3")
    frame = ChessFrame(database)
    game = {
        "id": 1,
        "white": "Alice",
        "black": "Bob",
        "pgn": '[Event "Late callback"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n*',
    }
    dialog = GameViewerDialog(frame, game, [], database)
    dialog.Destroy()
    app.ProcessPendingEvents()

    ui_module._board_ml_report(dialog, "Late player report")

    frame.Destroy()
    database.close()
    app.ProcessPendingEvents()


def test_board_shortcuts_are_persisted_and_must_be_unique(tmp_path):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "board-shortcuts.sqlite3")
    dialog = BoardShortcutsDialog(None, database)
    assert ui_module._normalize_shortcut("Shift+A") == "shift+a"
    dialog.save(database)
    assert database.get_setting("keyboard.board.previous") == "shift+a"
    dialog.controls["next"].SetValue("Shift+A")
    with pytest.raises(ValueError, match="different shortcut"):
        dialog.save(database)
    dialog.Destroy()
    database.close()
    app.ProcessPendingEvents()


def test_local_move_tree_shortcut_is_configurable_and_opens_accessible_report(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "move-tree-shortcut.sqlite3")
    database.import_game(parse_pgn(
        '[Event "Library"]\n[White "Alice"]\n[Black "Bob"]\n[Result "1-0"]\n\n1. e4 e5 1-0'
    ))
    database.import_game(parse_pgn(
        '[Event "Library"]\n[White "Carol"]\n[Black "Dan"]\n[Result "1/2-1/2"]\n\n1. e4 c5 1/2-1/2'
    ))
    dialog = BoardShortcutsDialog(None, database)
    assert dialog.controls["tree"].GetValue() == "t"
    assert dialog.controls["command_palette"].GetValue() == "ctrl+k"
    dialog.Destroy()

    class Owner:
        def __init__(self):
            self.messages = []

        def _announce(self, text):
            self.messages.append(text)

    captured = {}

    class FakeTextDialog:
        def __init__(self, _owner, title, text):
            captured["title"] = title
            captured["text"] = text

        def ShowModal(self):
            return wx.ID_OK

        def Destroy(self):
            pass

    monkeypatch.setattr(ui_module, "TextDisplayDialog", FakeTextDialog)
    owner = Owner()
    ui_module._show_local_move_tree(owner, database, chess.STARTING_FEN)
    assert captured["title"] == "Local library move tree"
    assert "White to move" in captured["text"]
    assert "e4: 2 games" in captured["text"]
    assert "1 wins, 1 draws" in captured["text"]
    assert owner.messages and "candidate moves" in owner.messages[0]
    database.close()


def test_training_exercise_opens_its_source_game_at_the_saved_position(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "training-source.sqlite3")
    game_id = database.import_game(parse_pgn(
        '[Event "Source"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 e5 *'
    ))
    database.save_training_position(
        chess.STARTING_FEN, "Find White's best move", ["e4"],
        source_game_id=game_id, source_ply=2, theme="Tactics",
    )
    monkeypatch.setattr(database, "generate_training_exercises_from_reviews", lambda limit=250: 0)
    captured = {}

    class FakeViewer:
        def __init__(self, _parent, game, moves, _database):
            captured["game_id"] = game["id"]
            captured["move_count"] = len(moves)

        def _go(self, ply):
            captured["source_ply"] = ply

        def ShowModal(self):
            return wx.ID_OK

        def Destroy(self):
            captured["closed"] = True

    monkeypatch.setattr(ui_module, "GameViewerDialog", FakeViewer)
    dialog = TrainingWorkspaceDialog(None, database)
    dialog.list.SetItemState(0, wx.LIST_STATE_SELECTED, wx.LIST_STATE_SELECTED)
    dialog._select(type("Selection", (), {"GetIndex": lambda _self: 0})())
    assert dialog.open_source_button.IsEnabled()
    dialog._open_source_game(None)
    assert captured == {"game_id": game_id, "move_count": 2, "source_ply": 2, "closed": True}
    dialog.Destroy()
    database.close()


def test_command_palette_dispatches_a_real_menu_command(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "command-palette.sqlite3")
    frame = ChessFrame(database)
    frame._game_filters = {"result": "1-0"}
    clear_id = next(command.identifier for command in frame._menu_command_catalog()
                    if command.label == "Clear game filters")
    training_command = next(command for command in frame._menu_command_catalog()
                            if command.label == "Training workspace…")
    assert training_command.shortcut == "Ctrl+T"

    class FakePalette:
        def __init__(self, _parent, _commands, **_kwargs):
            pass

        def ShowModal(self):
            return wx.ID_OK

        def selected_command_id(self):
            return clear_id

        def Destroy(self):
            pass

    monkeypatch.setattr(ui_module, "CommandPaletteDialog", FakePalette)
    frame._show_command_palette()
    assert frame._game_filters == {}
    frame.Destroy()
    database.close()


def test_main_command_center_includes_button_only_library_actions(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "main-window-commands.sqlite3")
    frame = ChessFrame(database)

    commands = ui_module._main_window_palette_commands(frame)
    by_label = {command.label: command for command in commands}

    assert not by_label["Open selected game for review"].enabled
    assert by_label["Compare two players across the library"].enabled
    assert by_label["Focus game search"].enabled
    assert not by_label["Previous game results page"].enabled
    assert not by_label["Next game results page"].enabled
    frame._selected_game_ids = lambda: [11]
    assert ui_module._main_window_palette_commands(frame)[0].enabled
    frame.Destroy()
    database.close()


def test_dashboard_command_center_includes_all_workspace_quick_actions(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "dashboard-command-center.sqlite3")
    frame = ChessFrame(database)
    dashboard = DashboardDialog(
        frame, "Dashboard", "Ready", live_frame=frame,
        recent_game={"id": 7, "white": "Alice", "black": "Bob"},
        has_open_recordings=True,
    )
    commands = ui_module._window_palette_commands(frame, dashboard)
    quick_actions = {command.label: command for command in commands
                     if command.path in {"Dashboard quick actions", "Dashboard recommended next steps"}}
    expected_labels = {label.removeprefix("Recommended: ")
                       for label in dashboard.workspace_action_buttons}
    expected_labels.update(dashboard.recommended_action_buttons)
    assert expected_labels == set(quick_actions)
    assert all(command.enabled for command in quick_actions.values())
    assert all(command.category == "Workspace" for command in quick_actions.values())
    assert "Reviewed games" in quick_actions
    assert "Game library" in quick_actions
    assert "Resume recording" in quick_actions
    dashboard.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_puzzle_practice_board_hints_solution_and_palette_stay_on_board(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "puzzle-hints.sqlite3")
    parent = wx.Frame(None)
    fen = "rnbqkbnr/pppp1ppp/8/4p3/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 2"
    item = {"id": 1, "fen": fen, "prompt": "Find the tactic", "solution_san": ["Nf3", "Nc6"]}
    dialog = ui_module.TrainingExerciseDialog(parent, item, database)
    initial_fen = dialog.position.fen()
    dialog._give_puzzle_hint()
    assert "forcing move" in dialog.status.GetValue()
    dialog._give_puzzle_hint()
    assert "starts on g1" in dialog.status.GetValue()
    dialog._reveal_puzzle_solution()
    assert "Solution: Nf3, then Nc6" in dialog.status.GetValue()
    assert "first move is marked" in dialog.status.GetValue()
    assert dialog.position.fen() == initial_fen
    commands = {entry.label: entry for entry in ui_module._board_palette_commands(dialog)}
    assert commands["Hint on practice board"].shortcut == "h"
    assert commands["Show puzzle solution"].shortcut == "shift+h"
    dialog.Destroy()
    parent.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_imported_pgn_comments_and_board_marks_are_spoken_on_review(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "annotated-review.sqlite3")
    game_id = database.import_game(parse_pgn(
        '[Event "Annotated"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n'
        '1. e4 {Central control. [%cal Ge2e4] [%csl Rd5]} e5 *'
    ))
    frame = ChessFrame(database)
    announcements = []
    monkeypatch.setattr(frame, "announce_to_screen_reader", lambda text, **_kwargs: announcements.append(text))
    replay = GameViewerDialog(frame, database.get_game(game_id), database.get_game_moves(game_id), database)
    replay._announce_position(1)
    assert any("Move comment: Central control." in text for text in announcements)
    assert replay.board._annotation_arrows == [(chess.E2, chess.E4, "green")]
    assert replay.board._annotation_squares == [(chess.D5, "red")]
    replay.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_opening_performance_saves_selected_theory_line_to_repertoire(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "performance-study-line.sqlite3")
    frame = ChessFrame(database)
    record = {
        "opening": "Sicilian Defense", "eco": "B20", "color": "white",
        "games": 4, "wins": 2, "draws": 1, "losses": 1, "unfinished": 0,
        "score_percent": 62.5, "last_played": "2026-12-12", "average_opponent_rating": 1800,
        "theory_line": ["e4", "c5", "Nf3", "d6"],
    }
    dialog = OpeningExplorerDialog(frame, [record], "Alice")
    class Selection:
        @staticmethod
        def GetIndex():
            return 0
    dialog._select(Selection())
    assert dialog.save_study_line_button.IsEnabled()
    dialog.list.SetItemState(0, wx.LIST_STATE_SELECTED, wx.LIST_STATE_SELECTED)
    dialog._save_selected_study_line()
    saved = database.get_repertoire_entries("Sicilian", "white")
    assert len(saved) == 1
    assert saved[0]["moves_san"] == record["theory_line"]
    dialog._save_selected_study_line()
    assert len(database.get_repertoire_entries("Sicilian", "white")) == 1
    assert "already in My study lines" in dialog.details.GetValue()
    dialog.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_position_board_editor_loads_fen_and_saves_position_annotations_in_pgn(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "position-board-editor.sqlite3")
    frame = ChessFrame(database)
    setup = ui_module.PositionBoardSetupDialog(frame, database)
    setup.fen.SetValue("not a FEN")
    with pytest.raises(ValueError, match="legal standard-chess FEN or one PGN game"):
        setup.get_fen()
    initial_fen = "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2"
    setup.fen.SetValue(initial_fen)
    assert chess.Board(setup.get_fen()).is_valid()
    assert setup.get_position() == (chess.Board(initial_fen).fen(), ())
    pgn = '''[Event "Paste test"]
[Result "*"]

1. e4 e5 2. Nf3 Nc6 *'''
    setup.fen.SetValue(pgn)
    root_fen, mainline = setup.get_position()
    assert root_fen == chess.STARTING_FEN
    assert mainline == ("e4", "e5", "Nf3", "Nc6")
    setup.fen.SetValue(pgn + '\n\n[Event "Second game"]\n\n1. d4 *')
    with pytest.raises(ValueError, match="one PGN game at a time"):
        setup.get_position()
    setup.Destroy()
    monkeypatch.setattr(ui_module.PlayStockfishFrame, "_start_local_position_analysis", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(ui_module, "_queue_auto_learning_from_owner", lambda *_args, **_kwargs: None)
    editor = ui_module.PlayStockfishFrame(
        frame, database, "unused-stockfish.exe", human_color=chess.WHITE,
        initial_fen=initial_fen, position_editor=True,
    )
    assert "Position board editor" in editor.GetTitle()
    assert editor.board_state.fen() == chess.Board(initial_fen).fen()
    assert editor.load_position_button.GetName().startswith("Replace this board editor position")
    commands = {entry.label for entry in ui_module._board_palette_commands(editor)}
    assert {"Analyze this position", "Ask AI coach", "Annotate position", "Speak candidate moves",
            "Load FEN or PGN into Board Editor"} <= commands
    move = editor.board_state.parse_san("Nf3")
    editor.board_state.push(move)
    editor.moves.append(move)
    _write = ui_module._write_board_annotation
    _write(database, ui_module._local_annotation_key(editor.board_state.fen()), {
        "comment": "Develop with tempo", "arrow_from": "g1", "arrow_to": "f3",
        "mark_square": "d5", "color": "green",
    })
    editor._refresh("Knight developed.")
    assert editor.annotation_output.GetValue().startswith("Develop with tempo")
    assert editor.board._annotation_arrows == [(chess.G1, chess.F3, "green")]
    editor._save_game(None)
    saved_game = database.get_game(database.search_games(limit=1)[0]["id"])
    assert saved_game["initial_fen"] == chess.Board(initial_fen).fen()
    assert "Develop with tempo" in saved_game["pgn"]
    assert "[%cal Gg1f3]" in saved_game["pgn"]
    editor.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_analysis_engine_source_switches_between_cloud_and_local_without_losing_local_path(tmp_path, monkeypatch):
    database = GameDatabase(tmp_path / "engine-source-switch.sqlite3")
    database.set_setting("engine.path", "C:/Engines/stockfish.exe")
    database.set_setting("engine.analysis_backend", "lichess_external")
    database.set_setting("engine.cloud.id", "eei_remote")
    database.set_setting("engine.cloud.name", "Remote Stockfish")

    class FakeCredentials:
        @staticmethod
        def get(_name):
            return "client-secret"

    monkeypatch.setattr(ui_module, "CredentialStore", FakeCredentials)
    assert ui_module._analysis_engine_configured(database)
    cloud = ui_module._configured_analysis_engine(database, "C:/Engines/stockfish.exe")
    assert isinstance(cloud, ui_module.LichessExternalEngine)
    assert cloud.engine_id == "eei_remote"
    assert database.get_setting("engine.path") == "C:/Engines/stockfish.exe"

    database.set_setting("engine.analysis_backend", "local")
    local = ui_module._configured_analysis_engine(database, "C:/Engines/stockfish.exe")
    assert isinstance(local, ui_module.Stockfish)
    assert local.executable.as_posix() == "C:/Engines/stockfish.exe"
    database.close()


def test_sound_theme_setting_persists_and_all_event_assets_exist(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "sound-theme.sqlite3")
    parent = wx.Frame(None)
    dialog = GeneralSettingsDialog(parent, database)
    labels = [label for label, _value in ui_module.SOUND_THEME_CHOICES]
    assert labels == ["Lichess Classic", "Soft Wood", "Bright Clicks", "Retro Arcade"]
    dialog.sound_theme.SetSelection(3)
    dialog.save(database)
    assert database.get_setting("sound.theme") == "retro_arcade"
    ui_module._ACTIVE_SOUND_THEME = "retro_arcade"
    for event in ("Move", "Capture", "Check", "Victory", "Error", "GenericNotify"):
        assert ui_module._sound_file(event).is_file()
    dialog.Destroy()
    parent.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_main_library_workspaces_are_grouped_and_all_stay_discoverable(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "grouped-workspaces.sqlite3")
    frame = ChessFrame(database)
    assert set(frame.workspace_action_groups) == {
        "Learn and study", "Play and analyze", "Review and library", "Prepare and improve",
    }
    assert {button.GetLabel() for button in frame.workspace_action_groups["Learn and study"]} == {
        "Teach me", "Study tools", "My study lines", "Opening performance", "Training workspace",
    }
    assert {button.GetLabel() for button in frame.workspace_action_groups["Play and analyze"]} == {
        "Play vs engine", "Board editor", "Monitor Lichess",
    }
    assert {button.GetLabel() for button in frame.workspace_action_groups["Review and library"]} == {
        "Reviewed games", "Games needing review",
    }
    assert {button.GetLabel() for button in frame.workspace_action_groups["Prepare and improve"]} == {
        "Chess intelligence", "Tournament desk", "Historical statistics", "Coach notes and goals",
    }
    all_buttons = [button for group in frame.workspace_action_groups.values() for button in group]
    assert len(all_buttons) == len(frame.main_workspace_action_buttons) == 14
    assert all(button.GetName().strip() for button in all_buttons)
    commands = ui_module._collect_command_palette_entries(frame, frame)
    monitor_command = next(item for item in commands if item.label == "Monitor Lichess — Main window")
    assert monitor_command.path == "Main window / Buttons"
    assert monitor_command.identifier.startswith("button:ChessFrame:")
    assert any(item.label == "Training workspace — Main window" for item in commands)
    assert any(item.label == "Games needing review — Main window" for item in commands)
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_games_needing_review_shortcut_route_filters_library_to_unreviewed_games(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "unreviewed-games-route.sqlite3")
    game_id = database.import_game(parse_pgn(
        '[Event "Review workflow"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 *'
    ))
    frame = ChessFrame(database)
    frame._show_unreviewed_games()
    assert frame._game_filters == {"reviewed": False}
    assert frame.games.GetItemCount() == 1
    assert frame.games.GetItemData(0) == game_id
    assert frame.status.GetLabel().startswith("Showing games without a saved Stockfish review")
    commands = ui_module._collect_command_palette_entries(frame, frame)
    assert next(command for command in commands
                if command.label == "Games needing review — Main window").enabled
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_main_library_recommended_action_updates_and_runs_from_current_state(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "main-next-step.sqlite3")
    frame = ChessFrame(database)
    frame._finish_library_metrics(
        {"games": 0, "players": 0, "reviewed_games": 0, "opening_lines": 0,
         "training_positions": 0, "tournaments": 0, "lessons_completed": 0},
        None,
    )
    assert frame.main_recommendation_button.IsEnabled()
    assert frame.main_recommendation_button.GetLabel() == "Import games to start your library"
    assert "review reports, training, opening preparation" in frame.main_recommendation_button.GetName()
    commands = ui_module._collect_command_palette_entries(frame, frame)
    command = next(item for item in commands if item.label == "Import games to start your library — Main window")
    assert command.enabled
    assert command.path == "Main window / Buttons"
    calls = []
    monkeypatch.setattr(frame, "_import_pgn", lambda event: calls.append(("import", event)))
    frame._run_main_recommendation()
    assert calls == [("import", None)]

    frame._finish_library_metrics(
        {"games": 20, "players": 8, "reviewed_games": 3, "opening_lines": 2,
         "training_positions": 0, "tournaments": 0, "lessons_completed": 1},
        None,
        {"id": 41, "white": "Alice", "black": "Bob"},
    )
    assert frame.main_recommendation_button.GetLabel() == "Review games without analysis"
    assert frame._main_recommendation_method == "_show_unreviewed_games"
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_dashboard_recommendations_connect_import_review_training_and_repertoire():
    empty = ui_module._dashboard_recommendations(
        {"games": 0, "reviewed_games": 0, "training_positions": 0,
         "opening_lines": 0, "lessons_completed": 0}, None,
    )
    assert [item[2] for item in empty] == ["_import_pgn", "_show_teach_me"]

    library = ui_module._dashboard_recommendations(
        {"games": 34, "reviewed_games": 4, "training_positions": 0,
         "opening_lines": 0, "lessons_completed": 0},
        {"id": 9, "white": "Alice", "black": "Bob"},
    )
    assert [item[2] for item in library] == [
        "_show_unreviewed_games", "_show_training_from_reviews", "_open_latest_game",
    ]
    assert "without a Stockfish review" in library[0][1]

    course_progress = ui_module._dashboard_recommendations(
        {"games": 34, "reviewed_games": 34, "training_positions": 12,
         "opening_lines": 4, "lessons_completed": 2},
        None,
    )
    assert course_progress[0][0] == "Continue chess lessons"
    assert f"2 of {len(ui_module.LESSONS)} lessons are complete" in course_progress[0][1]


def test_dashboard_recommendations_are_available_in_command_center(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "dashboard-recommendations.sqlite3")
    frame = ChessFrame(database)
    dashboard = DashboardDialog(
        frame, "Dashboard", "Ready", live_frame=frame,
        metrics={"games": 0, "players": 0, "reviewed_games": 0, "opening_lines": 0,
                 "training_positions": 0, "tournaments": 0, "lessons_completed": 0},
    )
    commands = ui_module._window_palette_commands(frame, dashboard)
    suggestions = {item.label: item for item in commands
                   if item.path == "Dashboard recommended next steps"}
    assert set(suggestions) == {"Import games to start your library", "Start with a chess lesson"}
    assert all(item.enabled for item in suggestions.values())
    assert suggestions["Import games to start your library"].category == "Workspace"
    dashboard.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_dashboard_metric_cards_open_related_workspaces_and_gate_empty_results(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "dashboard-metric-actions.sqlite3")
    frame = ChessFrame(database)
    metrics = {
        "games": 0, "players": 0, "reviewed_games": 0, "opening_lines": 0,
        "training_positions": 0, "tournaments": 0, "lessons_completed": 0,
    }
    dashboard = DashboardDialog(frame, "Dashboard", "Ready", live_frame=frame, metrics=metrics)
    assert set(dashboard.metric_action_buttons) == {
        "games", "players", "reviewed_games", "games_needing_review", "opening_lines",
        "training_positions", "tournaments", "lessons_completed",
    }
    assert dashboard.metric_action_buttons["games"].IsEnabled()
    assert not dashboard.metric_action_buttons["players"].IsEnabled()
    assert not dashboard.metric_action_buttons["reviewed_games"].IsEnabled()
    assert not dashboard.metric_action_buttons["games_needing_review"].IsEnabled()
    assert dashboard.metric_action_buttons["opening_lines"].IsEnabled()
    assert dashboard.metric_action_buttons["training_positions"].IsEnabled()
    assert dashboard.metric_action_buttons["tournaments"].IsEnabled()
    assert dashboard.metric_action_buttons["lessons_completed"].IsEnabled()
    assert dashboard.metric_count_labels["lessons_completed"].GetLabel() == f"0 / {len(ui_module.LESSONS)}"
    commands = ui_module._collect_command_palette_entries(dashboard, frame)
    for label in ("Browse games", "Compare players", "See reviewed games", "Find games", "Open repertoire",
                  "Practice", "Events", "Lessons"):
        command = next(item for item in commands if item.label == f"{label} — Dashboard")
        assert command.path == "Dashboard / Buttons"
        assert command.category == "Workspace actions"
    assert not next(item for item in commands if item.label == "See reviewed games — Dashboard").enabled
    assert not next(item for item in commands if item.label == "Find games — Dashboard").enabled
    dashboard.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_dashboard_metric_cards_reflow_to_compact_display_width(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "dashboard-compact-layout.sqlite3")
    frame = ChessFrame(database)
    metrics = {
        "games": 0, "players": 0, "reviewed_games": 0, "opening_lines": 0,
        "training_positions": 0, "tournaments": 0, "lessons_completed": 0,
    }
    dashboard = DashboardDialog(frame, "Dashboard", "Ready", metrics=metrics)
    dashboard.SetSize((552, 650))
    dashboard.Layout()
    _app.Yield()
    dashboard.content_panel.Layout()
    dashboard.content_panel.FitInside()
    assert dashboard._metric_grid.GetCols() == 2, (
        dashboard._metric_card_min_width, dashboard.content_panel.GetClientSize().width
    )
    assert all(
        grid.CalcMin()[0] <= dashboard.content_panel.GetClientSize()[0]
        for grid, _cell_width, _max_columns in dashboard._workspace_action_grids
    ), [(grid.CalcMin()[0], cell_width, grid.GetCols())
        for grid, cell_width, _max_columns in dashboard._workspace_action_grids]
    assert dashboard.content_panel.GetSizer().CalcMin()[0] <= dashboard.content_panel.GetClientSize()[0]

    dashboard.SetSize((920, 650))
    _app.Yield()
    assert dashboard._metric_grid.GetCols() == 3
    assert dashboard.content_panel.GetSizer().CalcMin()[0] <= dashboard.content_panel.GetClientSize()[0]

    dashboard.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_dashboard_training_recommendation_starts_review_generation(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "dashboard-training-recommendation.sqlite3")
    frame = ChessFrame(database)
    calls = []
    scheduled = []

    class FakeTrainingDialog:
        def __init__(self, parent, selected_database):
            assert parent is frame
            assert selected_database is database

        def _generate_from_reviews(self, event):
            calls.append(("generate", event))

        def ShowModal(self):
            for callback, args in scheduled:
                callback(*args)

        def Destroy(self):
            calls.append(("destroy",))

    monkeypatch.setattr(ui_module, "TrainingWorkspaceDialog", FakeTrainingDialog)
    monkeypatch.setattr(ui_module.wx, "CallAfter",
                        lambda callback, *args: scheduled.append((callback, args)))
    monkeypatch.setattr(frame, "_update_library_metrics", lambda: calls.append(("refresh",)))
    frame._show_training_from_reviews(None)
    assert calls == [("generate", None), ("destroy",), ("refresh",)]
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_dashboard_resume_action_opens_most_recent_game_by_identity(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "resume-latest-game.sqlite3")
    older_id = database.import_game(parse_pgn(
        '[Event "Older game"]\n[White "Alice"]\n[Black "Bob"]\n'
        '[Date "2024.01.01"]\n[Result "*"]\n\n1. e4 *'
    ))
    latest_id = database.import_game(parse_pgn(
        '[Event "Latest game"]\n[White "Carol"]\n[Black "Dan"]\n'
        '[Date "2026.12.12"]\n[Result "*"]\n\n1. d4 *'
    ))
    database.create_recording("Eve", "Frank")
    frame = ChessFrame(database)
    opened = []
    monkeypatch.setattr(frame, "_open_game_by_id", opened.append)
    frame._open_latest_game()
    assert database.get_game(older_id) is not None
    assert opened == [latest_id]
    dashboard = DashboardDialog(
        frame, "Dashboard", "Ready", live_frame=frame,
        recent_game=database.search_games(limit=1, sort_by="date_desc")[0],
        has_open_recordings=bool(database.get_open_recordings()),
    )
    review_latest = dashboard.workspace_action_buttons["Review latest game"]
    assert review_latest.IsEnabled()
    assert "Carol versus Dan" in review_latest.GetName()
    resume = dashboard.workspace_action_buttons["Resume recording"]
    assert resume.IsEnabled()
    assert "unfinished manual game recording" in resume.GetName()
    palette_action = next(
        command for command in ui_module._window_palette_commands(frame, dashboard)
        if command.label == "Review latest game"
    )
    assert palette_action.enabled
    assert palette_action.category == "Workspace"
    resume_palette_action = next(
        command for command in ui_module._window_palette_commands(frame, dashboard)
        if command.label == "Resume recording"
    )
    assert resume_palette_action.enabled
    dashboard.Destroy()
    frame.Destroy()
    database.close()


def test_reviewed_games_shortcut_filters_library_and_dashboard_route_is_named(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "reviewed-games-entry.sqlite3")
    reviewed_id = database.import_game(parse_pgn(
        '[Event "Reviewed"]\n[White "Alice"]\n[Black "Bob"]\n[Result "1-0"]\n\n1. e4 1-0'
    ))
    database.import_game(parse_pgn(
        '[Event "Unreviewed"]\n[White "Carol"]\n[Black "Dave"]\n[Result "*"]\n\n1. d4 *'
    ))
    database.save_game_review(reviewed_id, 12, [MoveReview(
        ply=1, san="e4", mover="white", best_move="e4", score_before="0.10",
        score_after="0.10", loss_cp=0, classification="best", principal_variation="e4",
    )])
    frame = ChessFrame(database)
    announced = []
    monkeypatch.setattr(frame, "announce_to_screen_reader", announced.append)

    frame._show_reviewed_games()

    assert frame._game_filters == {"reviewed": True}
    assert frame.games.GetItemCount() == 1
    assert frame.games.GetItemData(0) == reviewed_id
    assert "saved Stockfish reviews" in frame.status.GetLabel()
    assert announced == [frame.status.GetLabel()]
    assert frame.reviewed_games_button.GetName() == "Show games with a saved Stockfish move review"
    dashboard = DashboardDialog(frame, "Dashboard", "Ready", live_frame=frame)
    command = next(item for item in ui_module._window_palette_commands(frame, dashboard)
                   if item.label == "Reviewed games")
    assert command.enabled
    dashboard.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_library_shows_active_filters_and_clear_keeps_text_search(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "library-filter-summary.sqlite3")
    frame = ChessFrame(database)
    frame._game_filters = {"reviewed": True, "result": "1-0"}

    frame._update_filter_summary()

    summary = frame.filter_summary.GetLabel()
    assert "Engine review: Has saved engine review" in summary
    assert "Result: White won" in summary
    assert frame.clear_filters_button.IsEnabled()
    assert frame._clear_filter_item.IsEnabled()
    assert "Library search and filters: " + summary in ui_module._command_palette_context(frame, frame)
    frame.search.ChangeValue("Alice")

    frame._clear_game_filters(None)

    assert frame._game_filters == {}
    assert frame.search.GetValue() == "Alice"
    assert frame.filter_summary.GetLabel() == "Active filters: Search: Alice."
    assert not frame.clear_filters_button.IsEnabled()
    assert not frame._clear_filter_item.IsEnabled()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_empty_library_and_no_match_status_give_actionable_guidance(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    monkeypatch.setattr(ChessFrame, "_register_windows_hotkeys", lambda _self: None)
    database = GameDatabase(tmp_path / "empty-library-guidance.sqlite3")
    frame = ChessFrame(database)

    assert "Your game library is empty" in frame.status.GetLabel()
    assert "File → Import PGN" in frame.status.GetLabel()
    assert "Lichess game, study, or broadcast" in frame.status.GetLabel()

    frame.search.ChangeValue("Alice")
    frame._search_games()
    assert frame.status.GetLabel() == (
        "No games match the current search and filters. Edit the search, clear filters, or import more games."
    )
    frame._clear_game_filters(None)
    assert frame.search.GetValue() == "Alice"
    assert "No games match the current search" in frame.status.GetLabel()

    frame.search.ChangeValue("")
    frame._clear_game_filters(None)
    assert "Your game library is empty" in frame.status.GetLabel()
    frame.Destroy()
    database.close()
    wx.GetApp().ProcessPendingEvents()


def test_accessible_dialogs_share_ctrl_k_command_center_route(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "global-dialog-command-center.sqlite3")
    frame = ChessFrame(database)
    dialog = DashboardDialog(frame, "Dashboard", "Ready", live_frame=frame)
    opened = []
    skipped = []
    monkeypatch.setattr(ui_module, "_open_command_palette", lambda owner: opened.append(owner))

    class KeyEvent:
        def __init__(self, *, key, control=False, shift=False):
            self.key = key
            self.control = control
            self.shift = shift

        def GetKeyCode(self):
            return ord(self.key)

        def ControlDown(self):
            return self.control

        def AltDown(self):
            return False

        def ShiftDown(self):
            return self.shift

        def Skip(self):
            skipped.append(True)

    dialog._handle_command_center_shortcut(KeyEvent(key="k", control=True))
    dialog._handle_command_center_shortcut(KeyEvent(key="k"))
    assert opened == [dialog]
    assert skipped == [True]

    palette = CommandPaletteDialog(dialog, [])
    palette._handle_command_center_shortcut(KeyEvent(key="k", control=True))
    assert opened == [dialog]
    assert skipped == [True, True]
    palette.Destroy()
    dialog.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_workflow_command_center_exposes_training_repertoire_and_tournament_actions(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "workflow-command-center.sqlite3")
    frame = ChessFrame(database)
    monkeypatch.setattr(ui_module.TrainingWorkspaceDialog, "_generate_from_reviews", lambda *_args: None)
    training = TrainingWorkspaceDialog(frame, database)
    training_commands = {command.label: command
                         for command in ui_module._workflow_palette_commands(training)}
    assert {"Generate exercises from reviews", "Practice selected exercise",
            "Open source game review", "Delete selected exercise"} <= training_commands.keys()
    assert training_commands["Generate exercises from reviews"].enabled
    assert not training_commands["Practice selected exercise"].enabled

    repertoire = OpeningRepertoireDialog(frame, database)
    repertoire_commands = {command.label: command
                           for command in ui_module._workflow_palette_commands(repertoire)}
    assert {"Add opening line", "Practice selected opening line",
            "Analyze selected line on board",
            "Edit selected opening notes", "Delete selected opening line"} <= repertoire_commands.keys()
    assert repertoire_commands["Add opening line"].enabled
    assert not repertoire_commands["Practice selected opening line"].enabled
    assert not repertoire_commands["Analyze selected line on board"].enabled

    lessons = ui_module.ChessLessonsDialog(frame, database)
    lesson_commands = {command.label: command
                       for command in ui_module._workflow_palette_commands(lessons)}
    assert "Practice selected lesson" in lesson_commands
    assert lesson_commands["Practice selected lesson"].enabled

    tournament = ui_module.TournamentWorkspaceDialog(frame, database)
    tournament_commands = {command.label: command
                           for command in ui_module._workflow_palette_commands(tournament)}
    assert {"Create event", "Add / update round",
            "Open selected tournament page",
            "Import Chess-Results round sheet…", "Match saved games",
            "Open linked game review", "Mark round reviewed",
            "Prepare for opponent", "Delete event"} <= tournament_commands.keys()
    assert tournament_commands["Create event"].enabled
    assert not tournament_commands["Add / update round"].enabled
    assert not tournament_commands["Open selected tournament page"].enabled
    assert not tournament_commands["Match saved games"].enabled
    assert not tournament_commands["Open linked game review"].enabled

    tournament.Destroy()
    lessons.Destroy()
    repertoire.Destroy()
    training.Destroy()
    frame.Destroy()
    database.close()


def test_opening_repertoire_actions_follow_selection_and_filter_state(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "repertoire-action-state.sqlite3")
    database.save_repertoire_line("King's Pawn", "white", ["e4"])
    dialog = OpeningRepertoireDialog(None, database)

    assert not dialog.practice_button.IsEnabled()
    assert not dialog.analyze_button.IsEnabled()
    assert not dialog.notes_button.IsEnabled()
    assert not dialog.delete_button.IsEnabled()

    dialog.list.SetItemState(0, wx.LIST_STATE_SELECTED, wx.LIST_STATE_SELECTED)
    dialog._select(type("Selection", (), {"GetIndex": lambda _self: 0})())
    assert dialog.practice_button.IsEnabled()
    assert not dialog.analyze_button.IsEnabled()  # requires the shared UCI engine
    assert dialog.notes_button.IsEnabled()
    assert dialog.delete_button.IsEnabled()

    dialog.color_filter.SetSelection(2)
    dialog._refresh()
    assert dialog.list.GetItemCount() == 0
    assert not dialog.practice_button.IsEnabled()
    assert not dialog.analyze_button.IsEnabled()
    assert not dialog.notes_button.IsEnabled()
    assert not dialog.delete_button.IsEnabled()

    dialog.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_analyze_saved_opening_line_opens_shared_board_at_final_position(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "repertoire-analysis-board.sqlite3")
    database.set_setting("engine.path", "configured-stockfish.exe")
    database.save_repertoire_line("Sicilian Defense", "white", ["e4", "c5", "Nf3"])
    frame = ChessFrame(database)
    performance = OpeningExplorerDialog(frame, [], "Alice")
    dialog = OpeningRepertoireDialog(performance, database)
    dialog.list.SetItemState(0, wx.LIST_STATE_SELECTED, wx.LIST_STATE_SELECTED)
    dialog._select(type("Selection", (), {"GetIndex": lambda _self: 0})())
    assert dialog.analyze_button.IsEnabled()

    opened = []
    monkeypatch.setattr(frame, "_open_board_editor", lambda _event=None, **kwargs: opened.append(kwargs))
    monkeypatch.setattr(ui_module.wx, "CallAfter", lambda callback, *args, **kwargs: callback(*args, **kwargs))
    monkeypatch.setattr(OpeningRepertoireDialog, "EndModal", lambda _self, _code: None)
    dialog._analyze_selected_line()

    assert opened == [{"initial_fen": chess.STARTING_FEN,
                       "initial_moves_san": ["e4", "c5", "Nf3"]}]
    dialog.Destroy()
    performance.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_shared_board_editor_preserves_opening_line_as_pgn_context(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "opening-line-board-context.sqlite3")
    frame = ChessFrame(database)
    monkeypatch.setattr(ui_module.PlayStockfishFrame, "_start_local_position_analysis",
                        lambda *_args, **_kwargs: None)
    monkeypatch.setattr(ui_module, "_queue_auto_learning_from_owner", lambda *_args, **_kwargs: None)
    editor = ui_module.PlayStockfishFrame(
        frame, database, "unused-stockfish.exe", human_color=chess.BLACK,
        initial_fen=chess.STARTING_FEN, initial_moves_san=["e4", "c5", "Nf3"],
        position_editor=True,
    )
    expected = chess.Board()
    for san in ("e4", "c5", "Nf3"):
        expected.push_san(san)
    assert editor.board_state.fen() == expected.fen()
    replay = editor._starting_board.copy(stack=False)
    replay_san = []
    for move in editor.moves:
        replay_san.append(replay.san(move))
        replay.push(move)
    assert replay_san == ["e4", "c5", "Nf3"]
    editor._new_game(None)
    assert editor.board_state.fen() == expected.fen()
    assert len(editor.moves) == 3

    payloads = []
    monkeypatch.setattr(frame, "_ask_ai_about_live_position",
                        lambda payload, _board: payloads.append(payload))
    editor._ask_coach_about_position()
    assert "1. e4 c5 2. Nf3" in payloads[0]["pgn"]
    editor._save_game(None)
    saved = database.search_games(limit=1)[0]
    assert [move["san"] for move in database.get_game_moves(saved["id"])] == ["e4", "c5", "Nf3"]
    editor.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_shared_board_editor_connects_position_to_repertoire_training_and_notes(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "board-workflow-links.sqlite3")
    frame = ChessFrame(database)
    monkeypatch.setattr(ui_module.PlayStockfishFrame, "_start_local_position_analysis",
                        lambda *_args, **_kwargs: None)
    monkeypatch.setattr(ui_module, "_queue_auto_learning_from_owner", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(ui_module, "_play_ui_sound", lambda *_args, **_kwargs: None)
    editor = ui_module.PlayStockfishFrame(
        frame, database, "unused-stockfish.exe", human_color=chess.WHITE,
        position_editor=True,
    )
    for san in ("e4", "c5"):
        move = editor.board_state.parse_san(san)
        editor.board_state.push(move)
        editor.moves.append(move)

    class FakeRepertoireDialog:
        def __init__(self, *_args):
            pass

        @staticmethod
        def ShowModal():
            return wx.ID_OK

        @staticmethod
        def get_values():
            return {"name": "Local Sicilian", "color": "white", "eco": "B20"}

        @staticmethod
        def Destroy():
            pass

    class FakeTrainingDialog:
        def __init__(self, *_args):
            pass

        @staticmethod
        def ShowModal():
            return wx.ID_OK

        @staticmethod
        def get_values():
            return "Find a developing move.", ["Nf3"], "Strategy"

        @staticmethod
        def Destroy():
            pass

    class FakeJournalDialog:
        def __init__(self, _parent, *, fen=None):
            self.fen = fen

        @staticmethod
        def ShowModal():
            return wx.ID_OK

        def save(self, target_database):
            target_database.save_journal_entry("note", "Board idea", "Develop with tempo.", fen=self.fen)

        @staticmethod
        def Destroy():
            pass

    monkeypatch.setattr(ui_module, "SaveRepertoireLineDialog", FakeRepertoireDialog)
    monkeypatch.setattr(ui_module, "TrainingPositionSetupDialog", FakeTrainingDialog)
    monkeypatch.setattr(ui_module, "CoachJournalEntryDialog", FakeJournalDialog)
    editor._save_repertoire_line()
    editor._save_training_position()
    editor._add_position_journal_entry()

    repertoire = database.get_repertoire_entries("Local Sicilian", "white")
    exercises = database.get_training_positions()
    notes = database.get_journal_entries()
    assert len(repertoire) == 1 and repertoire[0]["moves_san"] == ["e4", "c5"]
    assert len(exercises) == 1 and exercises[0]["fen"] == editor.board_state.fen()
    assert exercises[0]["solution_san"] == ["Nf3"]
    assert len(notes) == 1 and notes[0]["fen"] == editor.board_state.fen()

    commands = {entry.label for entry in ui_module._board_palette_commands(editor)}
    assert {
        "Open Chess intelligence here", "Save position as training exercise", "Save opening line",
        "Annotate position", "Open study tools at this position", "Save coach note or goal",
    } <= commands
    editor.Destroy()
    frame.Destroy()
    database.close()
    wx.GetApp().ProcessPendingEvents()


def test_tournament_workspace_opens_selected_event_page_and_palette_availability(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "tournament-event-page.sqlite3")
    event_id = database.create_tournament(
        "Open Championship", site="chess-results.com/Tnr123?lan=1", player="Alice",
    )
    frame = ChessFrame(database)
    workspace = ui_module.TournamentWorkspaceDialog(frame, database)
    workspace._refresh_events(event_id)
    opened_urls = []
    monkeypatch.setattr(ui_module.wx, "LaunchDefaultBrowser", lambda url: opened_urls.append(url) or True)

    assert workspace.open_event_page_button.IsEnabled()
    workflow_commands = ui_module._workflow_palette_commands(workspace)
    commands = {command.label: command for command in workflow_commands}
    assert commands["Open selected tournament page"].enabled
    combined_commands = workflow_commands + ui_module._unlisted_button_palette_commands(
        workspace, workflow_commands,
    )
    assert sum(command.label == "Open selected tournament page" for command in combined_commands) == 1
    assert not any(command.label.endswith(" — TournamentWorkspace") for command in combined_commands)
    result = commands["Open selected tournament page"].callback()

    assert opened_urls == ["https://chess-results.com/Tnr123?lan=1"]
    assert result.startswith("Opening event page:")
    assert ui_module._validated_http_url("JavaScript:alert(1)") == ""
    assert ui_module._validated_http_url("Tournament Hall") == ""
    assert ui_module._validated_http_url("https://user:password@example.org") == ""

    workspace.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_command_center_exposes_journal_library_organization_and_report_actions(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "command-center-workflow-actions.sqlite3")
    game_id = database.import_game(parse_pgn(
        '[Event "Palette actions"]\n[White "Alice"]\n[Black "Bob"]\n'
        '[Date "2026.12.13"]\n[Result "*"]\n\n1. e4 *'
    ))
    frame = ChessFrame(database)

    journal = ui_module.CoachJournalDialog(frame, database)
    journal_commands = {command.label: command
                        for command in ui_module._workflow_palette_commands(journal)}
    assert {"Add a coach note or goal", "Mark selected note done or reopen it",
            "Delete selected coach note", "Compare progress across games"} <= journal_commands.keys()
    assert journal_commands["Add a coach note or goal"].enabled
    assert not journal_commands["Delete selected coach note"].enabled

    organization = ui_module.GameOrganizationDialog(frame, database, [game_id])
    organization_commands = {command.label: command
                             for command in ui_module._workflow_palette_commands(organization)}
    assert {"Apply tags to selected games", "Add selected games to collection",
            "Remove selected games from collection", "Create collection and add selected games"} <= organization_commands.keys()
    assert organization_commands["Apply tags to selected games"].enabled
    assert not organization_commands["Add selected games to collection"].enabled

    filters = GameFiltersDialog(frame, {}, database)
    filter_commands = {command.label: command
                       for command in ui_module._workflow_palette_commands(filters)}
    assert filter_commands["Apply game filters"].enabled

    report = ui_module.GameReportDialog(frame, "A sample report.")
    report_commands = {command.label: command
                       for command in ui_module._workflow_palette_commands(report)}
    assert report_commands["Export game report as PDF"].enabled

    report.Destroy()
    filters.Destroy()
    organization.Destroy()
    journal.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_command_palette_finds_library_selection_shortcuts(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "palette-library-shortcuts.sqlite3")
    frame = ChessFrame(database)
    commands = frame._menu_command_catalog()
    by_label = {command.label: command for command in commands}
    expected = {
        "Create AI + Stockfish report for selected game…": "Ctrl+Shift+R",
        "Compare selected games…": "Ctrl+Shift+C",
        "Tag and organize selected games…": "Ctrl+Shift+G",
        "Export selected game(s) as PGN…": "Ctrl+Shift+E",
    }
    assert {label: by_label[label].shortcut for label in expected} == expected

    dialog = CommandPaletteDialog(frame, commands)
    dialog.search.SetValue("Ctrl+Shift+G")
    dialog._filter(None)
    assert dialog.results.GetCount() == 1
    assert "Tag and organize selected games…" in dialog.results.GetString(0)

    dialog.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_empty_pgn_variation_dialog_explains_that_no_alternates_exist():
    _app = wx.App.GetInstance() or wx.App(False)
    dialog = PGNVariationDialog(None, [])

    assert dialog.details.GetValue() == (
        "This game has no alternate PGN branches at the selected position."
    )

    dialog.Destroy()


def test_live_dashboard_command_center_keeps_live_board_actions_in_context(monkeypatch, tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "live-dashboard-command-center.sqlite3")
    database.set_setting("engine.spectator_analysis", "true")
    monkeypatch.setattr(ui_module, "_analysis_engine_configured", lambda _database: True)
    frame = ChessFrame(database)
    frame._lichess_monitor_stop = threading.Event()
    frame._live_game_snapshot = {
        "fen": chess.STARTING_FEN, "white": "Alice", "black": "Bob",
        "status": "started", "last_move_san": "e4", "feed_mode": "public_delayed",
        "is_account_player": False,
    }
    dispatched = []
    frame.dispatch_game_action = lambda action: dispatched.append(action) or True
    dashboard = DashboardDialog(
        frame, "Live dashboard", "Live game active.",
        fen=chess.STARTING_FEN, live_frame=frame,
    )
    assert dashboard.live_command_finder_button.GetLabel() == "Find actions (Ctrl+K)"
    assert "command palette" in dashboard.live_command_finder_button.GetName().casefold()
    captured = {}

    class FakePalette:
        def __init__(self, parent, commands, **_kwargs):
            captured["parent"] = parent
            captured["commands"] = commands

        def ShowModal(self):
            return wx.ID_CANCEL

        def Destroy(self):
            pass

    monkeypatch.setattr(ui_module, "CommandPaletteDialog", FakePalette)
    ui_module._open_command_palette(dashboard)

    commands = captured["commands"]
    by_label = {command.label: command for command in commands if isinstance(command, CommandPaletteEntry)}
    assert by_label["Analyze live position"].enabled
    assert by_label["Speak live candidate moves"].shortcut == "c"
    assert "Read last live move" in by_label
    assert "Browse local move tree here" in by_label
    assert "Compare two players across the library" in by_label
    by_label["Analyze live position"].callback()
    assert dispatched == ["_analyze_position"]
    dashboard._open_command_finder()
    assert captured["parent"] is dashboard
    assert not dashboard.IsBeingDeleted()

    frame._lichess_monitor_stop = None
    dashboard.Destroy()
    frame.Destroy()
    database.close()


def test_main_command_center_exposes_monitored_game_actions_even_from_library(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "library-live-commands.sqlite3")
    database.set_setting("engine.spectator_analysis", "true")
    monkeypatch.setattr(ui_module, "_analysis_engine_configured", lambda _database: True)
    frame = ChessFrame(database)

    commands = ui_module._window_palette_commands(frame, frame)
    by_label = {command.label: command for command in commands}
    assert not by_label["Analyze monitored live position"].enabled
    assert by_label["Analyze monitored live position"].shortcut == "a"
    assert "Turn monitored live AI commentary on" not in by_label

    frame._lichess_monitor_stop = threading.Event()
    frame._live_game_snapshot = {"is_account_player": False, "feed_mode": "public_delayed"}
    active_commands = {command.label: command for command in ui_module._window_palette_commands(frame, frame)}
    assert active_commands["Analyze monitored live position"].enabled
    assert active_commands["Browse local move tree for monitor"].enabled
    assert "Turn monitored live AI commentary on" in active_commands

    frame._lichess_monitor_stop = None
    frame.Destroy()
    database.close()


def test_all_legacy_settings_menu_entries_open_the_unified_settings_tab(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "unified-settings-entrypoints.sqlite3")
    frame = ChessFrame(database)
    selected_tabs = []

    class FakeSettingsCenter:
        def __init__(self, _parent, _frame, initial_tab=None):
            selected_tabs.append(initial_tab)

        def ShowModal(self):
            return wx.ID_CANCEL

        def Destroy(self):
            pass

    monkeypatch.setattr(ui_module, "SettingsCenterDialog", FakeSettingsCenter)
    menu_bar = frame.GetMenuBar()
    routes = (
        (2, "Select analysis UCI engine…", "Engine & analysis"),
        (2, "Analysis engine settings…", "Engine & analysis"),
        (2, "Game analysis thresholds…", "Engine & analysis"),
        (2, "Configure AI coach…", "AI coach"),
        (2, "On-device intelligence settings…", "On-device intelligence"),
        (3, "Position announcement style…", "General & access"),
        (3, "Move announcement style…", "General & access"),
        (4, "Configure Lichess account…", "Lichess & live"),
        (5, "Speech and accessibility settings…", "General & access"),
        (5, "General settings…", "General & access"),
        (5, "Board keyboard shortcuts…", "General & access"),
        (5, "Windows global shortcuts…", "General & access"),
    )
    for menu_index, label, tab in routes:
        item = menu_bar.GetMenu(menu_index).FindItem(label)
        assert item != wx.NOT_FOUND, label
        event = wx.CommandEvent(wx.wxEVT_MENU, item)
        assert frame.GetEventHandler().ProcessEvent(event), label
        assert selected_tabs[-1] == tab, label
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_board_shortcuts_buttons_route_to_unified_settings_tab(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "board-shortcuts-route.sqlite3")
    frame = ChessFrame(database)
    selected_tabs = []
    frame._show_settings_center = lambda _event=None, initial_tab=None: selected_tabs.append(initial_tab)
    board_dialog = wx.Dialog(frame)

    ui_module._show_board_shortcuts(board_dialog, database)

    assert selected_tabs == ["General & access"]
    board_dialog.Destroy()
    frame.Destroy()
    database.close()


def test_settings_center_command_center_exposes_save_test_and_active_tab(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "settings-command-center.sqlite3")
    frame = ChessFrame(database)
    settings = SettingsCenterDialog(frame, frame, initial_tab="Engine & analysis")
    commands = {command.label: command
                for command in ui_module._workflow_palette_commands(settings)}
    assert {"Save current settings tab", "Test and apply selected engine", "Test configured engine",
            "Open workspace dashboard", "Open application diagnostics"} <= commands.keys()
    assert commands["Save current settings tab"].enabled
    assert not commands["Test and apply selected engine"].enabled
    assert not commands["Test configured engine"].enabled
    assert commands["Open workspace dashboard"].enabled
    assert commands["Open application diagnostics"].enabled
    window_commands = {command.label: command
                       for command in ui_module._window_palette_commands(frame, settings)}
    assert window_commands["Close current workspace"].enabled
    settings.engine_path_picker.SetPath(r"C:\engines\stockfish.exe")
    secret = wx.TextCtrl(
        settings._pages["Engine & analysis"], value="must-not-appear", style=wx.TE_PASSWORD,
    )
    secret.SetName("Engine password")
    settings.notebook.SetSelection(settings.notebook.FindPage(settings._pages["General & access"]))
    window_commands = {command.label: command
                       for command in ui_module._window_palette_commands(frame, settings)}
    settings.engine_path_picker.Disable()
    window_commands = {command.label: command
                       for command in ui_module._window_palette_commands(frame, settings)}
    assert not window_commands[
        "UCI analysis engine executable path — Engine & analysis"
    ].enabled
    settings.engine_path_picker.Enable()
    window_commands = {command.label: command
                       for command in ui_module._window_palette_commands(frame, settings)}
    engine_path_command = window_commands[
        "UCI analysis engine executable path — Engine & analysis"
    ]
    assert not any("Engine password" in command.label for command in window_commands.values())
    assert "Engine analysis" not in engine_path_command.path
    result = engine_path_command.callback()
    assert "Unsaved edits are preserved" in result
    assert settings.notebook.GetPageText(settings.notebook.GetSelection()) == "Engine & analysis"
    assert settings.engine_path_picker.GetPath() == r"C:\engines\stockfish.exe"
    assert "Engine & analysis" in settings._dirty_settings_tabs()
    context = ui_module._command_palette_context(settings, frame)
    assert "Settings category: Engine & analysis" in context
    assert "UCI analysis engine executable path: C:\\engines\\stockfish.exe" in context
    assert "must-not-appear" not in context
    assert "Engine password" not in context

    shortcuts = BoardShortcutsDialog(settings, database)
    shortcut_commands = {command.label: command
                         for command in ui_module._workflow_palette_commands(shortcuts)}
    assert shortcut_commands["Restore default board shortcuts"].enabled
    shortcuts.Destroy()
    settings.Destroy()
    wx.App.GetInstance().ProcessPendingEvents()


def test_command_center_indexes_main_window_search_and_filters(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "main-window-command-fields.sqlite3")
    frame = ChessFrame(database)

    commands = ui_module._collect_command_palette_entries(frame, frame)
    labels = {command.label for command in commands}

    assert "Search games by player, opening, or ECO code — Main window" in labels
    assert any(command.path == "Main window / Fields" for command in commands)
    search_command = next(command for command in commands
                          if command.label == "Search games by player, opening, or ECO code — Main window")
    assert search_command.enabled
    assert "editable field" in search_command.description
    assert "Focused Search games by player, opening, or ECO code." == search_command.callback()
    labels_in_order = [command.label for command in commands]
    identifiers = [command.identifier for command in commands]
    assert len(labels_in_order) == len(set(labels_in_order))
    assert len(identifiers) == len(set(identifiers))

    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()
    frame.Destroy()
    database.close()


def test_local_game_setup_command_center_exposes_start_and_bot_setup(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "local-game-setup-command-center.sqlite3")
    frame = ChessFrame(database)
    setup = ui_module.StockfishGameConfigurationDialog(frame, database)
    commands = {command.label: command
                for command in ui_module._workflow_palette_commands(setup)}
    assert {"Start game with these settings", "Train or configure selected bot"} <= commands.keys()
    assert commands["Start game with these settings"].enabled
    assert not commands["Train or configure selected bot"].enabled
    context = ui_module._command_palette_context(setup, frame)
    assert "Current workspace details:" in context
    assert "Stockfish uses its strongest engine move" in context
    setup.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_command_center_runs_board_action_and_keeps_context_visible():
    _app = wx.App.GetInstance() or wx.App(False)
    actions = []
    entry = CommandPaletteEntry(
        "Current board", "Speak evaluation", "board:evaluation", "Board and analysis",
        "Announce the current numeric evaluation.", lambda: actions.append("evaluation"), True,
    )
    dialog = CommandPaletteDialog(None, [entry], context_provider=lambda: "Side to move: White\nFEN: sample")
    assert dialog.results.GetCount() == 1
    assert dialog.context.GetValue() == "Side to move: White\nFEN: sample"

    dialog._run_selected()

    assert actions == ["evaluation"]
    assert "remains open" in dialog.action_status.GetLabel()
    assert dialog.context.GetValue().startswith("Side to move: White")
    dialog.Destroy()


def test_board_close_actions_dismiss_command_center_before_closing_owner():
    class BoardOwner:
        def _close_dialog(self, _event):
            pass

        def _close(self, _event):
            pass

        def _request_close(self, _event):
            pass

    commands = ui_module._board_palette_commands(BoardOwner())
    close_commands = {
        item.label: item for item in commands
        if item.label in {"Close current board", "Close local engine game", "Close Study tools"}
    }

    assert set(close_commands) == {"Close current board", "Close local engine game", "Close Study tools"}
    assert all(not item.keep_open for item in close_commands.values())


def test_command_center_refreshes_stateful_actions_after_running_one():
    _app = wx.App.GetInstance() or wx.App(False)
    state = {"commentary": False}

    def toggle_commentary():
        state["commentary"] = not state["commentary"]
        return "AI commentary enabled." if state["commentary"] else "AI commentary disabled."

    def commands():
        enabled = not state["commentary"]
        return [CommandPaletteEntry(
            "Current board",
            "Turn AI commentary on" if enabled else "Turn AI commentary off",
            "board:commentary",
            "Board and analysis",
            "Toggle live AI commentary for this board.",
            toggle_commentary,
            True,
            enabled=enabled,
        )]

    dialog = CommandPaletteDialog(None, commands(), command_provider=commands)
    assert dialog.selected_command().label == "Turn AI commentary on"
    assert dialog.selected_command().enabled

    dialog._run_selected()

    assert state["commentary"]
    assert dialog.selected_command().label == "Turn AI commentary off"
    assert not dialog.selected_command().enabled
    assert not dialog.run_button.IsEnabled()
    assert dialog.action_status.GetLabel() == "AI commentary enabled."
    dialog.Destroy()


def test_command_center_refreshes_live_availability_with_context_without_unchanged_redraws():
    _app = wx.App.GetInstance() or wx.App(False)
    state = {"ready": False}

    def commands():
        return [CommandPaletteEntry(
            "Current board", "Analyze this position", "board:analyze", "Board and analysis",
            "Analyze the latest board position.", lambda: None, enabled=state["ready"],
        )]

    dialog = CommandPaletteDialog(
        None, commands(), command_provider=commands,
        context_provider=lambda: "Analysis: " + ("ready" if state["ready"] else "waiting"),
    )
    filter_calls = []
    original_filter = dialog._filter
    dialog._filter = lambda event: filter_calls.append(event) or original_filter(event)

    dialog._refresh_context()

    assert filter_calls == []
    assert not dialog.selected_command().enabled
    assert dialog.context.GetValue() == "Analysis: waiting"

    state["ready"] = True
    dialog._refresh_context()

    assert len(filter_calls) == 1
    assert dialog.selected_command().enabled
    assert dialog.run_button.IsEnabled()
    assert dialog.context.GetValue() == "Analysis: ready"
    dialog.Destroy()


def test_command_center_exposes_unlisted_workspace_buttons():
    _app = wx.App.GetInstance() or wx.App(False)
    dialog = wx.Dialog(None, title="Unlisted button audit")
    panel = wx.Panel(dialog)
    button = wx.Button(panel, label="Refresh repertoire index")
    button.SetName("Rebuild the local opening repertoire index")
    observed = []
    button.Bind(wx.EVT_BUTTON, lambda _event: observed.append("refreshed"))
    commands = ui_module._unlisted_button_palette_commands(dialog, [])
    command = next(item for item in commands if item.label.startswith("Refresh repertoire index"))
    assert command.enabled
    assert "Rebuild the local opening repertoire index" in command.description
    assert command.callback() == "Ran Refresh repertoire index."
    assert observed == ["refreshed"]
    button.Disable()
    disabled_commands = ui_module._unlisted_button_palette_commands(dialog, [])
    disabled_command = next(item for item in disabled_commands if item.label.startswith("Refresh repertoire index"))
    assert not disabled_command.enabled
    dialog.Destroy()


def test_command_center_finds_editable_workspace_fields_without_credentials(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "workspace-field-palette.sqlite3")
    frame = ChessFrame(database)
    dialog = ui_module.LichessMonitorDialog(frame, "sample-account", engine_configured=True)
    commands = ui_module._workspace_field_palette_commands(dialog, [])
    game_field = next(
        command for command in commands
        if command.label == "Lichess game URL, broadcast game URL, or ID; blank detects one active game — LichessMonitor"
    )
    assert game_field.enabled
    assert game_field.category == "Form fields"
    assert game_field.callback() == (
        "Focused Lichess game URL, broadcast game URL, or ID; blank detects one active game."
    )
    assert not any("token" in command.label.casefold() for command in commands)
    dialog.Destroy()
    frame.Destroy()
    database.close()


def test_command_center_reads_named_readonly_outputs_and_settings_storage(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    dialog = wx.Dialog(None, title="Read-only output audit")
    panel = wx.Panel(dialog)
    output = wx.TextCtrl(panel, value="Stockfish evaluation: +0.42", style=wx.TE_READONLY)
    output.SetName("Current Stockfish evaluation")
    commands = ui_module._workspace_field_palette_commands(dialog, [])
    read_command = next(command for command in commands if command.label.startswith("Read: Current Stockfish evaluation"))
    result = read_command.callback()
    assert isinstance(result, ui_module.CommandPaletteOutput)
    assert result.text == "Stockfish evaluation: +0.42"
    assert read_command.category == "Read-only information"

    palette = CommandPaletteDialog(dialog, [read_command])
    assert palette.details.GetName() == "Command description or selected read-only workspace output"
    palette._run_selected()
    assert palette.info_tabs.GetPageText(palette.info_tabs.GetSelection()) == "Action details"
    assert "Stockfish evaluation: +0.42" in palette.details.GetValue()
    assert "Showing Current Stockfish evaluation" in palette.action_status.GetLabel()
    palette.Destroy()
    dialog.Destroy()

    database = GameDatabase(tmp_path / "readonly-settings-output.sqlite3")
    frame = ChessFrame(database)
    settings = SettingsCenterDialog(frame, frame)
    settings_commands = ui_module._window_palette_commands(frame, settings)
    assert not any(str(command.identifier).startswith("field:SettingsCenterDialog:")
                   for command in settings_commands)
    path_command = next(
        command for command in settings_commands
        if command.label.startswith("Read: Read-only active game library database file path")
    )
    path_result = path_command.callback()
    assert path_result.title == "Read-only active game library database file path"
    assert str(database.path) in path_result.text
    settings.Destroy()
    frame.Destroy()
    database.close()


def test_board_commentary_command_names_the_toggle_destination():
    class Database:
        @staticmethod
        def get_setting(_key, default=""):
            return default

    class CheckBox:
        def __init__(self, value):
            self.value = value

        def GetValue(self):
            return self.value

    class BoardOwner:
        database = Database()

        def __init__(self, enabled):
            self.review_commentary = CheckBox(enabled)

        @staticmethod
        def IsBeingDeleted():
            return False

        def _toggle_review_commentary(self, _event):
            pass

    for enabled, expected in ((False, "Turn AI commentary on"), (True, "Turn AI commentary off")):
        commands = ui_module._board_palette_commands(BoardOwner(enabled))
        commentary = next(item for item in commands if item.identifier == "board:_toggle_review_commentary")
        assert commentary.label == expected


def test_command_center_finds_and_displays_configured_shortcut():
    _app = wx.App.GetInstance() or wx.App(False)
    entry = CommandPaletteEntry(
        "Current board", "Play best move", "board:best", "Board and analysis",
        "Play the engine's best move.", lambda: None, True, shortcut="shift+b",
    )
    position_entry = CommandPaletteEntry(
        "Current board", "Describe position", "board:position", "Board and analysis",
        "Read the current board.", lambda: None, True, keywords="fen board pieces squares",
    )
    dialog = CommandPaletteDialog(None, [entry, position_entry])

    dialog.search.SetValue("shift+b")
    dialog._filter(None)

    assert dialog.results.GetCount() == 1
    assert "[shift+b]" in dialog.results.GetString(0)
    assert "Keyboard shortcut: shift+b" in dialog.details.GetValue()
    dialog.search.SetValue("FEN")
    dialog._filter(None)
    assert dialog.results.GetCount() == 1
    assert "Describe position" in dialog.results.GetString(0)
    dialog.Destroy()


def test_command_center_catches_and_announces_non_board_action_errors(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "command-error-routing.sqlite3")
    frame = ChessFrame(database)
    spoken = []
    frame.announce_to_screen_reader = spoken.append

    def fail_action():
        raise RuntimeError("provider rejected request nvapi-1234567890abcdef")

    command = CommandPaletteEntry(
        "Workspace", "Open failing workspace", "test:failing", "Workspace",
        "Exercise a failed command callback.", fail_action,
    )
    frame._menu_command_catalog = lambda: [command]
    monkeypatch.setattr(ui_module, "_board_palette_commands", lambda _owner, **_kwargs: [])
    monkeypatch.setattr(ui_module, "_workflow_palette_commands", lambda _owner: [])
    monkeypatch.setattr(ui_module, "_main_window_palette_commands", lambda _owner: [])
    monkeypatch.setattr(ui_module, "_window_palette_commands", lambda _frame, _owner: [])

    class SelectedPalette:
        def __init__(self, _parent, _commands, **_kwargs):
            pass

        def ShowModal(self):
            return wx.ID_OK

        @staticmethod
        def selected_command():
            return command

        @staticmethod
        def Destroy():
            pass

    monkeypatch.setattr(ui_module, "CommandPaletteDialog", SelectedPalette)
    ui_module._open_command_palette(frame)

    assert "Could not run Open failing workspace" in frame.status.GetLabel()
    assert "[redacted]" in frame.status.GetLabel()
    assert spoken == [frame.status.GetLabel()]
    assert "nvapi-1234567890abcdef" not in frame.status.GetLabel()
    frame.Destroy()
    database.close()


def test_board_command_center_routes_local_engine_analysis_actions():
    class Database:
        def get_setting(self, key, default=""):
            return {"keyboard.board.analyze": "ctrl+a", "keyboard.board.play_best": "shift+p"}.get(key, default)

    class BoardOwner:
        database = Database()

        def __init__(self):
            self.actions = []

        def IsBeingDeleted(self):
            return False

        def _request_play_analysis(self, action):
            self.actions.append(action)

    board = BoardOwner()
    commands = ui_module._board_palette_commands(board)
    by_label = {command.label: command for command in commands}
    expected = {
        "Analyze this position": "analysis",
        "Speak best move": "best",
        "Speak candidate moves": "candidates",
        "Speak evaluation": "evaluation",
        "Play best move": "best_play",
    }
    assert expected.keys() <= by_label.keys()
    assert by_label["Analyze this position"].shortcut == "ctrl+a"
    assert by_label["Play best move"].shortcut == "shift+p"
    for label in expected:
        by_label[label].callback()
    assert board.actions == list(expected.values())


def test_local_game_command_center_exposes_clock_and_commentary_toggles():
    class Control:
        def __init__(self, value=False):
            self.value = value

        def GetValue(self):
            return self.value

        def SetValue(self, value):
            self.value = value

    class BoardOwner:
        database = None

        def __init__(self):
            self.clock_toggle = Control(False)
            self.commentary_toggle = Control(True)
            self.actions = []

        def IsBeingDeleted(self):
            return False

        def _toggle_game_clock(self, _event):
            self.actions.append(("clock", self.clock_toggle.GetValue()))

        def _toggle_commentary(self, _event):
            self.actions.append(("commentary", self.commentary_toggle.GetValue()))

    board = BoardOwner()
    commands = ui_module._board_palette_commands(board)
    by_label = {command.label: command for command in commands}
    assert "Turn game clock on" in by_label
    assert "Turn AI commentary off" in by_label
    by_label["Turn game clock on"].callback()
    by_label["Turn AI commentary off"].callback()
    assert board.actions == [("clock", True), ("commentary", False)]


def test_review_board_command_center_exposes_live_analysis_and_review_actions():
    class Choice:
        selection = -1

        def SetSelection(self, selection):
            self.selection = selection

    class BoardOwner:
        live_interval = Choice()

        def __init__(self):
            self.actions = []

        def IsBeingDeleted(self):
            return False

        def _show_game_review(self, event):
            self.actions.append("review")

        def _start_live_analysis(self, event):
            self.actions.append("start")

        def _stop_live_analysis(self, event=None):
            self.actions.append("stop")

        def _save_live_interval(self, event):
            self.actions.append(self.live_interval.selection)

    board = BoardOwner()
    commands = ui_module._board_palette_commands(board)
    by_label = {command.label: command for command in commands}
    assert {"Read saved full-game review", "Start live analysis", "Stop live analysis",
            "Set live analysis interval to 0.5 seconds", "Set live analysis interval to 1 second",
            "Set live analysis interval to 2 seconds"} <= by_label.keys()
    by_label["Read saved full-game review"].callback()
    by_label["Start live analysis"].callback()
    by_label["Stop live analysis"].callback()
    by_label["Set live analysis interval to 2 seconds"].callback()
    assert board.actions == ["review", "start", "stop", 2]


def test_command_center_context_includes_selected_game_metadata(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "command-context.sqlite3")
    game_id = database.import_game(parse_pgn(
        '[Event "Context Open"]\n[Date "2026.12.13"]\n[White "Alice"]\n'
        '[Black "Bob"]\n[Result "1-0"]\n[Opening "Kings Pawn Game"]\n\n1. e4 1-0'
    ))
    frame = ChessFrame(database)
    frame._selected_game_id = lambda: game_id

    context = ui_module._command_palette_context(frame, frame)

    assert "Selected game: Alice versus Bob" in context
    assert "Event: Context Open" in context
    assert "Date: 2026.12.13" in context
    assert "Result: 1-0" in context
    assert "Opening: Kings Pawn Game" in context
    assert "Live AI commentary: off" in context
    assert "Live move announcements: on" in context
    assert "Spectator Stockfish analysis: off" in context
    frame._live_game_snapshot = {
        "white": "Alice", "black": "Bob", "status": "started", "player_color": "black",
        "is_account_player": True, "feed_mode": "realtime", "move_count": 42,
        "white_clock_ms": 60_000, "black_clock_ms": 55_000,
        "fen": chess.STARTING_FEN,
        "spectator_analysis": {
            "white_eval": "+0.20", "black_eval": "-0.20", "best_move": "e4",
            "candidate_lines": ["e4 e5 Nf3"],
        },
        "last_ai_commentary": "The central move opens a bishop.",
    }
    context = ui_module._command_palette_context(frame, frame)
    assert "Your side: Black (your game)" in context
    assert "Live assistance: Stockfish, AI coaching, and commentary are disabled for your own active online game." in context
    assert "Live feed: authenticated real-time; verified move updates: 42" in context
    assert "Live clocks: White 1:00; Black 0:55" in context
    assert "Candidate lines: ['e4 e5 Nf3']" in context
    assert "Latest commentary: The central move opens a bishop." in context
    frame.Destroy()
    database.close()


def test_command_center_context_includes_all_populated_analysis_and_commentary_boxes():
    class ReadOnlyOutput:
        def __init__(self, name, value):
            self.name = name
            self.value = value

        def GetName(self):
            return self.name

        def GetValue(self):
            return self.value

        def GetLabel(self):
            return self.value

    class BoardWorkspace:
        current_engine_output = ReadOnlyOutput("Automatic Stockfish evaluation", "White: 0.42; best move Nf3")
        ai_commentary_output = ReadOnlyOutput("AI move commentary", "Develop the knight and prepare castling.")
        status = ReadOnlyOutput("Board status", "White to move")

    board = BoardWorkspace()
    context = ui_module._command_palette_context(board, board)

    assert "Analysis and board status: Automatic Stockfish evaluation" in context
    assert "White: 0.42; best move Nf3" in context
    assert "Analysis and board status: AI move commentary" in context
    assert "Develop the knight and prepare castling." in context
    assert "Analysis and board status: Board status" in context
    assert context.count("Analysis and board status:") == 3


def test_local_game_command_center_context_includes_game_clock_eval_and_candidate_lines():
    class ReadOnlyOutput:
        def __init__(self, name, value):
            self.name = name
            self.value = value

        def GetName(self):
            return self.name

        def GetValue(self):
            return self.value

        def GetLabel(self):
            return self.value

    class LocalGameWorkspace:
        board_state = chess.Board()
        human_color = chess.BLACK
        opponent_name = "Alice model"
        engine_name = "Stockfish"
        _thinking = True
        _local_position_candidates = [Candidate(
            "Nf3", "+0.28 pawns", 28, None, "Nf3 d5 d4 Nf6", depth=14,
        )]
        config_summary = ReadOnlyOutput("Current game configuration", "You play Black. Five minutes each.")
        clock_status = ReadOnlyOutput("Remaining clock", "White 04:58   Black 05:00")
        evaluation_label = ReadOnlyOutput("Live evaluation", "Stockfish evaluation: +0.28")

        def __init__(self):
            self.board_state = self.board_state.copy()
            self.board_state.push_uci("e2e4")

    workspace = LocalGameWorkspace()
    context = ui_module._command_palette_context(workspace, workspace)

    assert "Local game: you play Black against Alice model." in context
    assert "Local game progress: 1 ply; move 1." in context
    assert "Engine turn: thinking" in context
    assert "Last move: e4." in context
    assert "Current workspace details: Current game configuration" in context
    assert "You play Black. Five minutes each." in context
    assert "Analysis and board status: Remaining clock" in context
    assert "White 04:58   Black 05:00" in context
    assert "Analysis and board status: Live evaluation" in context
    assert "Current analysis candidates (scores use the active engine perspective):" in context
    assert "Nf3: +0.28; depth 14; line Nf3 d5 d4 Nf6" in context


def test_command_center_context_discovers_new_read_only_text_boxes_automatically():
    _app = wx.App.GetInstance() or wx.App(False)
    workspace = wx.Frame(None, title="Example workspace")
    extra_report = wx.TextCtrl(
        workspace,
        value="This report was added after the command center's named-field list.",
        style=wx.TE_MULTILINE | wx.TE_READONLY,
    )
    extra_report.SetName("New accessible workspace report")
    masked_secret = wx.TextCtrl(
        workspace,
        value="masked-value-must-stay-out-of-context",
        style=wx.TE_READONLY | wx.TE_PASSWORD,
    )
    masked_secret.SetName("Masked password diagnostic")

    context = ui_module._command_palette_context(workspace, workspace)

    assert "Current workspace details: New accessible workspace report" in context
    assert "This report was added after the command center's named-field list." in context
    assert "masked-value-must-stay-out-of-context" not in context
    workspace.Destroy()


def test_board_command_center_preselects_current_game_in_tournament_desk(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "board-tournament-command.sqlite3")
    frame = ChessFrame(database)

    class BoardOwner:
        _game = {"id": 47}

    board = BoardOwner()
    captured = {}

    class TournamentDialog:
        def __init__(self, parent, selected_database, game_id):
            captured.update(parent=parent, database=selected_database, game_id=game_id)

        def ShowModal(self):
            return wx.ID_CANCEL

        def Destroy(self):
            captured["closed"] = True

    monkeypatch.setattr(ui_module, "TournamentWorkspaceDialog", TournamentDialog)
    command = next(item for item in ui_module._window_palette_commands(frame, board)
                   if item.identifier == "window:tournament")
    command.callback()

    assert captured == {"parent": board, "database": database, "game_id": 47, "closed": True}
    frame.Destroy()
    database.close()


def test_command_center_exposes_manual_recording_board_actions_and_position(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "recording-command-center.sqlite3")
    session_id = database.create_recording("White", "Black")
    frame = ChessFrame(database)
    board = ManualRecordingDialog(frame, database, session_id)
    commands = ui_module._board_palette_commands(board)
    labels = {item.label for item in commands}
    assert {"Record move from SAN field", "Pause or resume recording",
            "Finish and save recorded game", "Save and close recording",
            "First recorded position", "Last recorded position"} <= labels
    snapshot = ui_module._command_palette_context(board, frame)
    assert "Position FEN: " + chess.STARTING_FEN in snapshot
    assert "Recording: recording; position 0 of 0 recorded moves." in snapshot
    board.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_settings_center_groups_all_major_categories_in_tabs(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "settings-center.sqlite3")
    database.set_setting("engine.depth", "16")
    database.set_setting("engine.game_depth", "14")
    database.set_setting("live.announcements_enabled", "true")
    database.set_setting("lichess.live_announcement_mode", "every_move")
    frame = ChessFrame(database)
    dialog = SettingsCenterDialog(frame, frame)
    settings_commands = {command.label: command
                         for command in ui_module._workflow_palette_commands(dialog)}
    assert not settings_commands["Open workspace dashboard"].keep_open
    assert not settings_commands["Open application diagnostics"].keep_open
    tabs = [dialog.notebook.GetPageText(index) for index in range(dialog.notebook.GetPageCount())]
    assert tabs == ["General & access", "Lichess & live", "Engine & analysis", "AI coach",
                    "On-device intelligence", "Storage & library", "Workspace"]
    assert len(dialog._forms_by_page["General & access"]) == 6
    assert len(dialog._forms_by_page["Engine & analysis"]) == 2
    assert len(dialog._forms_by_page["AI coach"]) == 1
    assert not settings_commands["Change library location…"].keep_open
    assert not settings_commands["Create library backup…"].keep_open
    assert not settings_commands["Restore library backup…"].keep_open
    assert not settings_commands["Check and optimize library"].keep_open
    assert dialog.database_path.GetName() == "Read-only active game library database file path"
    assert dialog.database_path.GetValue() == str(database.path)
    assert "has not been checked" in dialog.database_summary.GetValue()
    assert settings_commands["Refresh library status"].keep_open
    assert "background" in settings_commands["Refresh library status"].callback()
    dialog._storage_status_thread.join(timeout=10)
    assert not dialog._storage_status_thread.is_alive()
    _app.ProcessPendingEvents()
    library_summary = dialog.database_summary.GetValue()
    assert "Integrity: ok" in library_summary
    assert "Saved games: 0" in library_summary
    assert "Training exercises: 0" in library_summary
    assert dialog.notebook.GetPageText(dialog.notebook.GetSelection()) == "General & access"
    general_form = dialog._forms_by_page["General & access"][0][0]
    general_form.startup_view.SetSelection(1)
    assert dialog._dirty_settings_tabs() == ["General & access"]
    settings_open_attempts = []
    frame._show_settings_center = lambda *args, **kwargs: settings_open_attempts.append((args, kwargs))
    settings_navigation = {command.label: command
                           for command in ui_module._window_palette_commands(frame, dialog)}
    assert "AI coach" in settings_navigation["Open AI coach settings"].callback()
    assert dialog.notebook.GetPageText(dialog.notebook.GetSelection()) == "AI coach"
    assert dialog._dirty_settings_tabs() == ["General & access"]
    assert "Storage & library" in settings_navigation["Open Storage & library settings"].callback()
    assert dialog.notebook.GetPageText(dialog.notebook.GetSelection()) == "Storage & library"
    assert dialog._dirty_settings_tabs() == ["General & access"]
    assert "already open" in settings_navigation["Open settings center"].callback()
    assert settings_open_attempts == []
    dialog.notebook.SetSelection(tabs.index("General & access"))
    assert not hasattr(dialog, "own_game_analysis")
    assert dialog.live_commentary.GetName().startswith("Enable or disable AI commentary")
    assert dialog.live_announcements.GetName().startswith("Enable or disable spoken live moves")
    assert dialog.live_frequency.GetName() == "Lichess move announcement frequency"
    assert dialog.engine_path_picker.GetName() == "UCI analysis engine executable path"
    assert dialog.maia_path_picker.GetName() == "Path to the optional Maia-3 UCI engine executable"
    assert dialog.player_auto_learning.GetName().startswith("Enable or disable background updates")
    dialog.notebook.SetSelection(tabs.index("Engine & analysis"))
    engine_form, analysis_form = (item[0] for item in dialog._forms_by_page["Engine & analysis"])
    engine_form.depth.SetValue(17)
    analysis_form.depth.SetValue(13)
    analysis_form.inaccuracy.SetValue(150)
    analysis_form.mistake.SetValue(100)
    save_errors = []
    monkeypatch.setattr(wx, "MessageBox", lambda message, *_args, **_kwargs: save_errors.append(message))
    dialog._save_current_tab()
    assert database.get_setting("engine.depth") == "16"
    assert database.get_setting("engine.game_depth") == "14"
    assert "Thresholds must satisfy" in save_errors[-1]
    analysis_form.inaccuracy.SetValue(50)
    dialog._save_current_tab()
    assert database.get_setting("engine.depth") == "17"
    assert database.get_setting("engine.game_depth") == "13"
    assert "Engine & analysis" not in dialog._dirty_settings_tabs()
    dialog.notebook.SetSelection(tabs.index("Lichess & live"))
    dialog.live_announcements.SetValue(False)
    dialog.live_frequency.SetSelection(1)

    account_form, save_account = dialog._forms_by_page["Lichess & live"][0]

    def fail_after_partial_live_write(_form):
        database.set_setting("lichess.username", "partial-write-must-roll-back")
        raise ValueError("exercise live-tab rollback")

    dialog._forms_by_page["Lichess & live"][0] = (account_form, fail_after_partial_live_write)
    dialog._save_current_tab()
    assert database.get_setting("live.announcements_enabled") == "true"
    assert database.get_setting("lichess.live_announcement_mode") == "every_move"
    assert database.get_setting("lichess.username") != "partial-write-must-roll-back"
    assert set(dialog._dirty_settings_tabs()) == {"General & access", "Lichess & live"}

    dialog._forms_by_page["Lichess & live"][0] = (account_form, save_account)
    dialog._save_current_tab()
    assert database.get_setting("live.announcements_enabled") == "false"
    assert database.get_setting("lichess.live_announcement_mode") == "every_second_move"
    runtime_switch_updates = []
    for handler_name in ("_toggle_spectator_analysis", "_toggle_live_commentary", "_toggle_live_announcements"):
        monkeypatch.setattr(frame, handler_name,
                            lambda *_args, _name=handler_name, **_kwargs: runtime_switch_updates.append(_name))
    dialog.live_frequency.SetSelection(2)
    dialog._save_current_tab()
    assert database.get_setting("lichess.live_announcement_mode") == "status_only"
    assert runtime_switch_updates == []
    dialog.notebook.SetSelection(tabs.index("On-device intelligence"))
    dialog.maia_model_choice.SetSelection(1)
    dialog.maia_elo_spin.SetValue(1850)
    dialog.player_auto_learning.SetValue(False)
    dialog._save_current_tab()
    assert database.get_setting("ml.maia3.model") == "maia3-23m"
    assert database.get_setting("ml.maia3.elo") == "1850"
    assert database.get_setting("ml.player.auto_learn") == "false"
    dialog.Destroy()
    wx.App.GetInstance().ProcessPendingEvents()
    frame.Destroy()
    database.close()


def test_settings_center_prompts_before_discarding_unsaved_tab_changes(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "settings-discard-warning.sqlite3")
    frame = ChessFrame(database)
    dialog = SettingsCenterDialog(frame, frame)
    ai_form = dialog._forms_by_page["AI coach"][0][0]
    ai_form.api_key.SetValue("temporary-secret-value")
    credential_snapshot = dialog._capture_tab_state("AI coach")
    assert ("TextCtrl credential", True) in credential_snapshot.values()
    assert "temporary-secret-value" not in repr(credential_snapshot)
    assert dialog._dirty_settings_tabs() == ["AI coach"]
    ai_form.api_key.SetValue("")
    assert dialog._dirty_settings_tabs() == []

    general_form = dialog._forms_by_page["General & access"][0][0]
    general_form.startup_view.SetSelection(1)
    assert dialog._dirty_settings_tabs() == ["General & access"]

    answers = iter((wx.NO, wx.NO, wx.YES))
    monkeypatch.setattr(wx, "MessageBox", lambda *_args, **_kwargs: next(answers))
    closed = []
    dialog.EndModal = closed.append
    dialog._open_setting("_show_dashboard")
    assert closed == []
    dialog._request_close()
    assert closed == []
    assert dialog._dirty_settings_tabs() == ["General & access"]
    dialog._request_close()
    assert closed == [wx.ID_CANCEL]

    dialog.Destroy()
    frame.Destroy()
    database.close()


def test_all_user_dialogs_have_accessible_names_and_command_center_actions(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "accessible-workspaces.sqlite3")
    game_id = database.import_game(parse_pgn(
        '[Event "Accessibility audit"]\n[White "Alice"]\n[Black "Bob"]\n'
        '[Date "2026.12.13"]\n[Result "*"]\n\n1. e4 *'
    ))
    game = database.get_game(game_id)
    recording_id = database.create_recording("Alice", "Bob")
    frame = ChessFrame(database)
    # Keep this naming audit focused on controls rather than starting an async
    # database job whose completion is intentionally outside this test.
    monkeypatch.setattr(ui_module.TrainingWorkspaceDialog, "_generate_from_reviews", lambda *_args: None)
    monkeypatch.setattr(ui_module.DuplicateGamesDialog, "_scan_worker", lambda _self: None)
    monkeypatch.setattr(ui_module.PlayStockfishFrame, "_new_game", lambda _self, _event=None: None)
    monkeypatch.setattr(ui_module.GameViewerDialog, "_auto_analyze_loaded_game", lambda _self: None)
    dialogs = [
        DashboardDialog(frame, "Dashboard", "Ready", live_frame=frame),
        GameViewerDialog(frame, game, database.get_game_moves(game_id), database),
        OpeningExplorerDialog(frame, [], "Alice"),
        TextDisplayDialog(frame, "Accessibility audit report", "Selectable read-only audit text."),
        StudyResourcesDialog(frame, database),
        OpeningRepertoireDialog(frame, database),
        GameFiltersDialog(frame, {}),
        ChessIntelligenceDialog(frame, database),
        ui_module.ChessLessonsDialog(frame, database),
        TrainingWorkspaceDialog(frame, database),
        ui_module.TournamentWorkspaceDialog(frame, database),
        SettingsCenterDialog(frame, frame),
        LichessMonitorDialog(frame, "sample-account", engine_configured=True),
        CommandPaletteDialog(frame, [CommandPaletteEntry(
            "Workspace", "Open dashboard", "dashboard", "Workspace", "Show workspace status.")]),
        ui_module.StockfishGameConfigurationDialog(frame, database),
        ui_module.PositionBoardSetupDialog(frame, database),
        ui_module.SaveRepertoireLineDialog(frame, game, "white"),
        ui_module.ManualOpeningLineDialog(frame),
        ui_module.OpeningDatabaseDialog(frame),
        ui_module.OpponentStyleTrainingDialog(frame, database),
        ui_module.LibraryMotifSearchDialog(frame, database),
        ui_module.PositionSearchDialog(frame, database),
        ui_module.NewRecordingDialog(frame),
        ManualRecordingDialog(frame, database, recording_id),
        ui_module.MoveAnnouncementStyleDialog(frame, "spoken"),
        PositionAnnouncementStyleDialog(frame, "full"),
        ui_module.WindowsShortcutsDialog(frame, database),
        BoardShortcutsDialog(frame, database),
        GeneralSettingsDialog(frame, database),
        SpeechSettingsDialog(frame, database),
        LichessAccountSettingsDialog(frame, database),
        StockfishSettingsDialog(frame, database),
        GameAnalysisSettingsDialog(frame, database),
        ui_module.AICoachPromptDialog(frame, "", "coach"),
        AICoachSettingsDialog(frame, database),
        CoachAnswerDialog(frame, "A short sample coach response."),
        ui_module.PlayerComparisonInputDialog(frame, "Alice"),
        ui_module.GameReportDialog(frame, "A sample game report."),
        ui_module.MoveAnnotationDialog(frame),
        ui_module.PuzzleCompletionDialog(frame),
        PGNVariationDialog(frame, []),
        ui_module.TrainingPositionSetupDialog(frame, "e4 e5"),
        ui_module.LessonPracticeDialog(frame, ui_module.LESSONS[0], database, None),
        ui_module.TrainingExerciseDialog(frame, {
            "id": 1, "fen": chess.STARTING_FEN, "solution_san": ["e4"],
            "prompt": "Find a legal opening move.",
        }, database),
        ui_module.CoachJournalEntryDialog(frame),
        ui_module.CoachJournalDialog(frame, database),
        ui_module.GameOrganizationDialog(frame, database, [game_id]),
        ui_module.DuplicateGamesDialog(frame, database),
        ui_module.PlayStockfishFrame(frame, database, "test-stockfish.exe"),
        ui_module.TournamentSetupDialog(frame),
        ui_module.TournamentRoundDialog(frame),
        ui_module.OpeningNotesDialog(frame, "Sample opening", ""),
        ui_module.OpeningPracticeDialog(frame, {
            "id": 1, "name": "Sample line", "color": "white", "moves_san": ["e4"],
        }, database),
    ]
    dialog_types = {
        dialog_type for dialog_type in vars(ui_module).values()
        if isinstance(dialog_type, type)
        and dialog_type is not ui_module.AccessibleDialog
        and issubclass(dialog_type, ui_module.AccessibleDialog)
    }
    covered_dialog_types = {type(dialog) for dialog in dialogs}
    assert dialog_types <= covered_dialog_types, (
        "Accessibility control audit does not instantiate dialogs: "
        + ", ".join(sorted(dialog_type.__name__ for dialog_type in dialog_types - covered_dialog_types))
    )
    interactive = (
        wx.TextCtrl, wx.Choice, wx.ComboBox, wx.CheckBox, wx.RadioBox, wx.SpinCtrl,
        wx.Button, wx.ListCtrl, wx.ListBox, wx.TreeCtrl, wx.Notebook,
        wx.FilePickerCtrl, wx.DirPickerCtrl, wx.Gauge,
    )
    unnamed_defaults = {
        "", "text", "textctrl", "choice", "combobox", "checkbox", "radiobox", "spinctrl",
        "button", "wxbutton", "listbox", "listctrl", "treectrl", "notebook", "filepickerctrl",
        "dirpickerctrl", "gauge",
    }
    editable_types = (wx.CheckBox, wx.Choice, wx.ComboBox, wx.RadioBox, wx.SpinCtrl,
                      wx.FilePickerCtrl, wx.DirPickerCtrl, wx.TextCtrl)
    secret_terms = ("password", "token", "api key", "secret", "credential")

    def expected_field_commands(roots, identifier_prefix):
        expected = set()
        for root, tab_name in roots:
            pending_fields = [root]
            while pending_fields:
                parent = pending_fields.pop()
                pending_fields.extend(parent.GetChildren())
                for control in parent.GetChildren():
                    if not isinstance(control, editable_types):
                        continue
                    name = control.GetName().strip()
                    if not name or any(term in name.casefold() for term in secret_terms):
                        continue
                    if isinstance(control, wx.TextCtrl):
                        if control.GetWindowStyleFlag() & (wx.TE_READONLY | wx.TE_PASSWORD):
                            continue
                    if tab_name is None:
                        expected.add(f"{identifier_prefix}:{control.GetId()}")
                    else:
                        expected.add(f"{identifier_prefix}:{tab_name}:{control.GetId()}")
        return expected

    board_dialog_types = (
        GameViewerDialog, ui_module.PlayStockfishFrame, ui_module.OpeningDatabaseDialog,
        ManualRecordingDialog, ui_module.LessonPracticeDialog, ui_module.TrainingExerciseDialog,
        ui_module.OpeningPracticeDialog,
    )
    for dialog in dialogs:
        ui_module._ensure_accessible_names(dialog)
        pending = [dialog]
        while pending:
            parent = pending.pop()
            children = parent.GetChildren()
            pending.extend(children)
            for control in children:
                if not isinstance(control, interactive):
                    continue
                name = control.GetName().strip()
                assert name.casefold() not in unnamed_defaults, (
                    f"{type(dialog).__name__} has an unnamed {type(control).__name__}"
                )
                assert name.casefold() != f"{dialog.GetTitle()} control".casefold(), (
                    f"{type(dialog).__name__} has a generic accessible name on {type(control).__name__}"
                )
        palette_commands = (
            frame._menu_command_catalog()
            + ui_module._board_palette_commands(dialog)
            + ui_module._workflow_palette_commands(dialog)
            + ui_module._window_palette_commands(frame, dialog)
        )
        if getattr(dialog, "_live_frame", None) is frame:
            palette_commands += ui_module._main_window_palette_commands(frame)
        palette_commands += ui_module._unlisted_button_palette_commands(dialog, palette_commands)
        palette_commands += ui_module._workspace_field_palette_commands(dialog, palette_commands)
        palette_labels = {command.label.casefold().strip() for command in palette_commands
                          if isinstance(command, CommandPaletteEntry)}
        palette_ids = {command.identifier for command in palette_commands
                       if isinstance(command, CommandPaletteEntry)}
        standard_button_ids = {wx.ID_OK, wx.ID_CANCEL, wx.ID_CLOSE, wx.ID_HELP}
        pending_buttons = [dialog]
        while pending_buttons:
            parent = pending_buttons.pop()
            children = parent.GetChildren()
            pending_buttons.extend(children)
            for button in children:
                if not isinstance(button, wx.Button) or button.GetId() in standard_button_ids:
                    continue
                if type(button.GetParent()).__name__ in {"ChessBoardPanel", "FilePickerCtrl", "DirPickerCtrl"}:
                    continue
                label = button.GetLabel().split("\t", 1)[0].replace("&", "").strip()
                if not label or label.casefold() in {"ok", "cancel", "close", "help", "browse..."}:
                    continue
                routed = (label.casefold() in palette_labels
                          or f"button:{type(dialog).__name__}:{button.GetId()}" in palette_ids)
                assert routed, (
                    f"{type(dialog).__name__} button {label!r} has no Ctrl+K command route"
                )
        if isinstance(dialog, board_dialog_types):
            finder = getattr(dialog, "command_finder_button", None)
            assert finder is not None, f"{type(dialog).__name__} has no visible command finder button"
            assert finder.GetLabel() == "Find actions (Ctrl+K)"
            assert "command palette" in finder.GetName().casefold()
        if isinstance(dialog, SettingsCenterDialog):
            expected_fields = expected_field_commands(
                ((page, tab_name) for tab_name, page in dialog._pages.items()), "settings:field"
            )
            actual_fields = {command.identifier for command in palette_commands
                             if isinstance(command, CommandPaletteEntry)
                             and str(command.identifier).startswith("settings:field:")}
            assert actual_fields == expected_fields, (
                f"Settings Center Ctrl+K field coverage differs; missing={expected_fields - actual_fields}, "
                f"unexpected={actual_fields - expected_fields}"
            )
        elif type(dialog).__name__ not in {"CommandPaletteDialog"}:
            expected_fields = expected_field_commands(((dialog, None),), f"field:{type(dialog).__name__}")
            actual_fields = {command.identifier for command in palette_commands
                             if isinstance(command, CommandPaletteEntry)
                             and str(command.identifier).startswith(f"field:{type(dialog).__name__}:")}
            assert actual_fields == expected_fields, (
                f"{type(dialog).__name__} Ctrl+K field coverage differs; "
                f"missing={expected_fields - actual_fields}, unexpected={actual_fields - expected_fields}"
            )
        labels = [command.label for command in palette_commands
                  if isinstance(command, CommandPaletteEntry)]
        seen_labels = set()
        repeated = set()
        for label in labels:
            if label in seen_labels:
                repeated.add(label)
            seen_labels.add(label)
        assert not repeated, (
            f"{type(dialog).__name__} command center repeats action labels: {sorted(repeated)}"
        )
        identifiers = [command.identifier for command in palette_commands
                       if isinstance(command, CommandPaletteEntry)]
        assert len(identifiers) == len(set(identifiers)), (
            f"{type(dialog).__name__} command center reuses command identifiers"
        )
    duplicate_dialog = next(dialog for dialog in dialogs if isinstance(dialog, ui_module.DuplicateGamesDialog))
    assert duplicate_dialog.list.GetName() == "Likely duplicate games with identical mainlines"
    play_board = next(dialog for dialog in dialogs if isinstance(dialog, ui_module.PlayStockfishFrame))
    assert play_board.board.GetName().startswith("Board for local Stockfish game")
    assert play_board.clock_toggle.GetName().startswith("Turn the Stockfish game clock")
    assert play_board.engine_output.GetName().startswith("Automatic Stockfish evaluation")
    commentary_commands = [command for command in ui_module._board_palette_commands(play_board)
                           if command.label.startswith("Turn AI commentary")]
    assert len(commentary_commands) == 1
    assert commentary_commands[0].shortcut == "shift+c"
    lessons = next(dialog for dialog in dialogs if isinstance(dialog, ui_module.ChessLessonsDialog))
    first_lesson_item = next(iter(lessons._lesson_items.values()))
    assert isinstance(lessons.tree.GetItemData(first_lesson_item), str)
    assert lessons._lesson_for_item(first_lesson_item)["id"] == lessons.tree.GetItemData(first_lesson_item)
    opening_practice = next(dialog for dialog in dialogs if isinstance(dialog, ui_module.OpeningPracticeDialog))
    practice_commands = {command.label: command
                         for command in ui_module._workflow_palette_commands(opening_practice)}
    assert not practice_commands["Finish opening practice"].keep_open
    tournament = next(dialog for dialog in dialogs if isinstance(dialog, ui_module.TournamentWorkspaceDialog))
    assert tournament.match_games_button.GetName().startswith("Link uniquely matching imported games")
    assert not tournament.match_games_button.IsEnabled()
    event_id = database.create_tournament("Accessible event", player="Alice")
    tournament._refresh_events(event_id)
    assert not tournament.match_games_button.IsEnabled()
    for dialog in dialogs:
        dialog.Destroy()
    frame.Destroy()
    database.close()
    wx.App.GetInstance().ProcessPendingEvents()


def test_tournament_workspace_matches_imported_game_and_refreshes_round_link(tmp_path, monkeypatch):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "tournament-workspace.sqlite3")
    game_id = database.import_game(parse_pgn(
        '[Event "Spring Open"]\n[White "Alice"]\n[Black "Bob"]\n'
        '[Date "2026.05.06"]\n[Result "1-0"]\n\n1. e4 1-0'
    ))
    event_id = database.create_tournament(
        "Spring Open", player="Alice", start_date="2026-05-01", end_date="2026-05-31"
    )
    database.save_tournament_rounds(event_id, [
        {"round_label": "Round 0", "opponent": "Carol", "result": "*", "status": "scheduled"},
    ])
    class ImmediateThread:
        def __init__(self, *, target, **_kwargs):
            self.target = target

        def start(self):
            self.target()

    frame = ChessFrame(database)
    monkeypatch.setattr(ui_module.threading, "Thread", ImmediateThread)
    dialog = ui_module.TournamentWorkspaceDialog(frame, database)
    dialog._refresh_events(event_id)
    assert not dialog.match_games_button.IsEnabled()
    database.save_tournament_rounds(event_id, [
        {"round_label": "Round 1", "opponent": "Bob", "color": "white", "result": "1-0", "status": "played"},
    ])
    dialog._refresh_events(event_id)
    assert dialog.match_games_button.IsEnabled()
    dialog._match_saved_games()
    assert not dialog.match_games_button.IsEnabled()
    app.Yield()

    assert not dialog._matching_games
    round_item = next(item for item in database.get_tournament_rounds(event_id)
                      if item["round_label"] == "Round 1")
    assert round_item["game_id"] == game_id
    assert "Linked 1 unambiguous game" in dialog.details.GetValue()
    assert not dialog.match_games_button.IsEnabled()
    dialog.Destroy()
    frame.Destroy()
    database.close()
    app.Yield()


def test_practice_board_opens_command_finder_with_shared_shortcut(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "practice-command-palette.sqlite3")
    frame = ChessFrame(database)
    captured = {}

    class PracticeBoard:
        def __init__(self):
            self.database = database

        def GetParent(self):
            return frame

    class ControlK:
        def GetKeyCode(self): return ord("K")
        def ControlDown(self): return True
        def AltDown(self): return False
        def ShiftDown(self): return False

    class FakePalette:
        def __init__(self, parent, commands, **_kwargs):
            captured["parent"] = parent
            captured["command_count"] = len(commands)

        def ShowModal(self): return wx.ID_CANCEL
        def Destroy(self): pass

    monkeypatch.setattr(ui_module, "CommandPaletteDialog", FakePalette)
    practice = PracticeBoard()
    assert ui_module._practice_board_shortcut(practice, ControlK())
    assert captured["parent"] is practice
    assert captured["command_count"] > len(frame._menu_command_catalog())
    frame.Destroy()
    database.close()


def test_chess_intelligence_actions_are_grouped_by_workflow(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "intelligence-workflows.sqlite3")
    dialog = ChessIntelligenceDialog(None, database)
    group_labels = {
        child.GetLabel() for child in dialog.GetChildren()[0].GetChildren()
        if isinstance(child, wx.StaticBox)
    }
    assert group_labels == {"Predict moves", "Train and practice", "Player preparation and reports"}
    assert dialog.maia_button.GetName().startswith("Ask the optional Maia-3")
    assert dialog.maia_settings_button.GetName().startswith("Open unified settings")
    assert not hasattr(dialog, "maia_path")
    commands = {command.label: command
                for command in ui_module._workflow_palette_commands(dialog)}
    expected = {
        "Configure Maia-3 and automatic learning", "Predict with Maia-3",
        "Predict from player model", "Create or update player model",
        "Show personal training plan", "Create targeted exercises", "Practice player's exercises",
        "Prepare against selected player", "Show mistake pattern profile",
        "Show player progress trend",
    }
    assert expected <= commands.keys()
    assert commands["Configure Maia-3 and automatic learning"].enabled
    assert not commands["Predict with Maia-3"].enabled
    assert not commands["Create or update player model"].enabled
    for method_name, (button, _accessible) in dialog._profile_action_buttons.items():
        assert not button.IsEnabled(), method_name
        assert "unavailable until a player" in button.GetName()
    for label in ("Predict from player model", "Create or update player model",
                  "Show personal training plan", "Create targeted exercises",
                  "Practice player's exercises", "Prepare against selected player",
                  "Show mistake pattern profile", "Show player progress trend"):
        assert not commands[label].enabled
    dialog.Destroy()
    database.close()


def test_chess_intelligence_buttons_and_command_center_share_profile_readiness(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "intelligence-profile-readiness.sqlite3")
    database.import_game(parse_pgn(
        '[Event "Readiness sample"]\n[White "Alice"]\n[Black "Bob"]\n'
        '[Date "2026.12.10"]\n[Result "*"]\n\n1. e4 e5 *'
    ))
    dialog = ChessIntelligenceDialog(None, database)
    assert dialog._selected_profile() is not None
    commands = {command.label: command
                for command in ui_module._workflow_palette_commands(dialog)}
    for method_name, (button, _accessible) in dialog._profile_action_buttons.items():
        command_label = {
            "_predict_player": "Predict from player model",
            "_train_player": "Create or update player model",
            "_show_training_plan": "Show personal training plan",
            "_create_targeted_exercises": "Create targeted exercises",
            "_practice_player_exercises": "Practice player's exercises",
            "_prepare_opponent": "Prepare against selected player",
            "_show_mistake_profile": "Show mistake pattern profile",
            "_show_player_progress": "Show player progress trend",
        }[method_name]
        assert button.IsEnabled() == commands[command_label].enabled, method_name
    assert not dialog._profile_action_buttons["_train_player"][0].IsEnabled()
    assert "49 more games" in dialog._profile_action_buttons["_train_player"][0].GetName()
    assert not dialog._profile_action_buttons["_predict_player"][0].IsEnabled()
    assert "current player-style model" in dialog._profile_action_buttons["_predict_player"][0].GetName()
    dialog.Destroy()
    database.close()


def test_targeted_exercise_generation_runs_in_background_and_syncs_controls(tmp_path, monkeypatch):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "targeted-exercise-background.sqlite3")
    database.import_game(parse_pgn(
        '[Event "Exercise generation"]\n[White "Alice"]\n[Black "Bob"]\n'
        '[Date "2026.12.11"]\n[Result "*"]\n\n1. d4 d5 *'
    ))
    dialog = ChessIntelligenceDialog(None, database)
    captured = {}

    class DeferredThread:
        def __init__(self, *, target, **kwargs):
            captured["target"] = target
            captured["name"] = kwargs.get("name")

        def start(self):
            captured["started"] = True

    monkeypatch.setattr(ui_module.threading, "Thread", DeferredThread)
    generated = []
    monkeypatch.setattr(database, "generate_training_exercises_from_reviews",
                        lambda **kwargs: generated.append(kwargs) or 2)
    button = dialog._profile_action_buttons["_create_targeted_exercises"][0]
    assert button.IsEnabled()
    dialog._create_targeted_exercises(None)
    assert captured["started"]
    assert captured["name"] == "targeted-exercise-generation"
    assert dialog._targeted_exercise_generation_active
    assert not button.IsEnabled()
    command = next(item for item in ui_module._workflow_palette_commands(dialog)
                   if item.label == "Create targeted exercises")
    assert not command.enabled
    captured["target"]()
    app.Yield()
    assert generated == [{"player": "Alice", "limit": 100}]
    assert not dialog._targeted_exercise_generation_active
    assert button.IsEnabled()
    assert "Created 2 new exercises" in dialog.report.GetValue()
    dialog.Destroy()
    database.close()


def test_player_reports_run_in_background_and_sync_command_center(tmp_path, monkeypatch):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "player-report-background.sqlite3")
    database.import_game(parse_pgn(
        '[Event "Report background"]\n[White "Alice"]\n[Black "Bob"]\n'
        '[Date "2026.12.11"]\n[Result "1-0"]\n\n1. e4 e5 2. Nf3 Nc6 1-0'
    ))
    dialog = ChessIntelligenceDialog(None, database)
    captured = {}

    class DeferredThread:
        def __init__(self, *, target, **kwargs):
            captured["target"] = target
            captured["name"] = kwargs.get("name")

        def start(self):
            captured["started"] = True

    monkeypatch.setattr(ui_module.threading, "Thread", DeferredThread)
    reports = []
    monkeypatch.setattr(database, "player_progress_trend_report",
                        lambda player: reports.append(player) or f"Progress report for {player}.")
    button = dialog._profile_action_buttons["_show_player_progress"][0]
    assert button.IsEnabled()

    dialog._show_player_progress(None)

    assert captured["started"]
    assert captured["name"] == "chess-intelligence-player-report"
    assert reports == []
    assert dialog._profile_report_busy
    assert not dialog.profile_choice.IsEnabled()
    assert not button.IsEnabled()
    command = next(item for item in ui_module._workflow_palette_commands(dialog)
                   if item.label == "Show player progress trend")
    assert not command.enabled

    captured["target"]()
    app.Yield()
    assert reports == ["Alice"]
    assert not dialog._profile_report_busy
    assert dialog.profile_choice.IsEnabled()
    assert button.IsEnabled()
    assert dialog.report.GetValue() == "Progress report for Alice."

    dialog.Destroy()
    database.close()


def test_training_workspace_filters_by_side_to_move_and_generates_for_player(tmp_path, monkeypatch):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "training-player-filter.sqlite3")
    game_id = database.import_game(parse_pgn(
        '[Event "Player filter"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 e5 *'
    ))
    after_e4 = chess.Board()
    after_e4.push_san("e4")
    alice_id = database.save_training_position(
        chess.STARTING_FEN, "Alice to move", ["e4"],
        source_game_id=game_id, source_ply=0, theme="Tactics",
    )
    bob_id = database.save_training_position(
        after_e4.fen(), "Bob to move", ["e5"],
        source_game_id=game_id, source_ply=1, theme="Calculation",
    )
    monkeypatch.setattr(TrainingWorkspaceDialog, "_generate_from_reviews", lambda *_args: None)
    dialog = TrainingWorkspaceDialog(None, database, player="Alice")

    assert dialog._selected_player_filter() == "Alice"
    assert [item["id"] for item in dialog.items] == [alice_id]
    assert "Alice to move" in dialog.details.GetValue()
    assert not dialog.practice_button.IsEnabled()
    assert not dialog.delete_button.IsEnabled()
    assert not dialog.open_source_button.IsEnabled()

    dialog.list.SetItemState(0, wx.LIST_STATE_SELECTED, wx.LIST_STATE_SELECTED)
    dialog._select(type("Selection", (), {"GetIndex": lambda _self: 0})())
    assert dialog.practice_button.IsEnabled()
    assert dialog.delete_button.IsEnabled()
    assert dialog.open_source_button.IsEnabled()

    dialog.player_filter.SetSelection(dialog.player_filter.FindString("Bob"))
    dialog._refresh()
    assert [item["id"] for item in dialog.items] == [bob_id]
    assert not dialog.practice_button.IsEnabled()
    assert not dialog.delete_button.IsEnabled()
    assert not dialog.open_source_button.IsEnabled()

    dialog.player_filter.SetSelection(dialog.player_filter.FindString("All players"))
    dialog._refresh()
    assert {item["id"] for item in dialog.items} == {alice_id, bob_id}
    dialog.Destroy()
    database.close()


def test_board_command_center_opens_player_filtered_training_workspace(monkeypatch, tmp_path):
    database = GameDatabase(tmp_path / "board-player-training-route.sqlite3")
    database.set_setting("lichess.username", "Alice")
    captured = {}

    class TrainingWorkspace:
        def __init__(self, parent, _database, *, player=None):
            captured["parent"] = parent
            captured["player"] = player

        def ShowModal(self):
            return wx.ID_OK

        def Destroy(self):
            captured["destroyed"] = True

    class BoardOwner:
        def __init__(self):
            self.database = database
            self.board_state = chess.Board()
            self.human_color = chess.WHITE
            self.opponent_name = "Bob"

    monkeypatch.setattr(ui_module, "TrainingWorkspaceDialog", TrainingWorkspace)
    board = BoardOwner()
    command = next(item for item in ui_module._board_palette_commands(board)
                   if item.label == "Practice this player's saved exercises")

    assert command.enabled
    assert command.shortcut == "alt+shift+x"
    assert command.keep_open
    command.callback()
    assert captured == {"parent": board, "player": "Alice", "destroyed": True}
    database.close()


def test_chess_intelligence_hub_gates_style_training_at_50_games(tmp_path):
    _app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "intelligence-training-readiness.sqlite3")

    def import_sample(index):
        database.import_game(parse_pgn(
            f'[Event "Readiness sample {index}"]\n[White "Alice"]\n[Black "Bob"]\n'
            f'[Date "2026.11.{(index % 28) + 1:02d}"]\n[Result "*"]\n\n1. d4 d5 *'
        ))

    import_sample(0)
    dialog = ChessIntelligenceDialog(None, database)
    train_command = lambda: next(
        command for command in ui_module._workflow_palette_commands(dialog)
        if command.identifier.endswith("create-or-update-player-model")
    )

    assert not dialog.player_train_button.IsEnabled()
    assert "import 49 more" in dialog.model_status.GetLabel()
    assert not train_command().enabled
    assert "import 49 more" in train_command().description

    for index in range(1, 50):
        import_sample(index)
    dialog._update_model_status(None)
    assert dialog.player_train_button.IsEnabled()
    assert "50 games with moves" in dialog.model_status.GetLabel()
    assert train_command().enabled

    dialog.Destroy()
    database.close()


def test_pgn_import_runs_in_background_and_refreshes_after_completion(tmp_path, monkeypatch):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "async-pgn.sqlite3")
    frame = ChessFrame(database)
    captured = {}

    class DeferredThread:
        def __init__(self, *, target, **kwargs):
            captured["target"] = target
            captured["kwargs"] = kwargs

        def start(self):
            captured["started"] = True

    monkeypatch.setattr(ui_module.threading, "Thread", DeferredThread)
    pgn = '[Event "Imported"]\n[White "A"]\n[Black "B"]\n[Result "*"]\n\n1. e4 *'
    frame._start_pgn_import("clipboard", text=pgn)
    assert frame._pgn_import_in_progress
    assert not frame.import_button.IsEnabled()
    assert captured["kwargs"]["name"] == "pgn-import"
    assert captured["kwargs"]["daemon"] is True
    assert captured["started"]
    captured["target"]()
    app.Yield()
    assert not frame._pgn_import_in_progress
    assert frame.games.GetItemCount() == 1
    assert "Imported 1 game" in frame.status.GetLabel()
    frame.Destroy()
    database.close()
    app.Yield()


def test_changing_library_location_copies_and_persists_current_library(tmp_path, monkeypatch):
    app = wx.App.GetInstance() or wx.App(False)
    appdata = tmp_path / "appdata"
    monkeypatch.setenv("APPDATA", str(appdata))
    source = GameDatabase(tmp_path / "source" / "games.sqlite3")
    source.import_game(parse_pgn('[Event "Saved"]\n[White "A"]\n[Black "B"]\n[Result "*"]\n\n1. e4 *'))
    frame = ChessFrame(source)
    target = tmp_path / "portable" / "library.sqlite3"

    class Dialog:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        @staticmethod
        def ShowModal():
            return wx.ID_OK

        @staticmethod
        def GetPath():
            return str(target)

    monkeypatch.setattr(ui_module.wx, "FileDialog", Dialog)
    monkeypatch.setattr(ui_module.wx, "MessageBox", lambda *_args, **_kwargs: wx.YES)
    frame._change_database_location(None)

    assert frame.database.path == target.resolve()
    assert len(frame.database.search_games()) == 1
    assert frame.games.GetItemCount() == 1
    from chess_assistant.application import default_database_path

    assert default_database_path() == target.resolve()
    frame.Destroy()
    app.Yield()


def test_own_game_live_analysis_and_commentary_are_unavailable(tmp_path):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "own-live-analysis.sqlite3")
    database.set_setting("engine.path", "stockfish.exe")
    frame = ChessFrame(database)
    frame._spectator_analysis_worker_started = True
    frame._lichess_monitor_stop = threading.Event()
    snapshot = {
        "fen": chess.STARTING_FEN, "move_count": 0, "is_account_player": True,
        "game_id": "game1234", "feed_mode": "realtime",
    }
    frame._live_game_snapshot = snapshot
    frame._queue_spectator_analysis(snapshot)
    assert frame._spectator_analysis_queue.empty()
    ai_calls = []
    frame._ask_ai_about_live_position = lambda *_args: ai_calls.append("called")
    assert frame.dispatch_game_action("_ask_coach")
    assert ai_calls == []
    assert not hasattr(frame, "_own_game_analysis_item")
    assert database.get_setting("engine.own_game_analysis", "") == ""
    frame._lichess_monitor_stop = None
    frame.Destroy()
    database.close()
    app.ProcessPendingEvents()


def test_spectator_analysis_uses_configured_depth_or_time_and_multipv(tmp_path):
    database = GameDatabase(tmp_path / "spectator-search-settings.sqlite3")
    database.set_setting("engine.limit_mode", "depth")
    database.set_setting("engine.depth", "24")
    database.set_setting("engine.multipv", "2")
    assert ui_module._spectator_search_settings(database) == (24, None, 2)

    database.set_setting("engine.limit_mode", "time")
    database.set_setting("engine.time_limit", "3.5")
    assert ui_module._spectator_search_settings(database) == (None, 3.5, 2)

    database.set_setting("engine.time_limit", "invalid")
    with pytest.raises(ValueError, match="position-analysis settings are invalid"):
        ui_module._spectator_search_settings(database)
    database.close()


def test_spectator_worker_passes_configured_time_limit_to_stockfish(tmp_path, monkeypatch):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "spectator-worker.sqlite3")
    database.set_setting("engine.path", "stockfish.exe")
    database.set_setting("engine.spectator_analysis", "true")
    database.set_setting("engine.limit_mode", "time")
    database.set_setting("engine.time_limit", "4.2")
    database.set_setting("engine.multipv", "2")
    database.set_setting("engine.threads", "2")
    database.set_setting("engine.hash_mb", "256")
    frame = ChessFrame(database)
    frame._spectator_analysis_stop.clear()
    frame._live_game_snapshot = {"is_account_player": False, "feed_mode": "public_delayed"}
    frame._spectator_analysis_queue.put_nowait(("lichess", chess.STARTING_FEN, "game1234"))
    observed = {}

    class FakeStockfish:
        def __init__(self, path, *, threads, hash_mb, options=None):
            observed["engine_config"] = (path, threads, hash_mb)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def analyse(self, fen, **kwargs):
            observed["analysis"] = (fen, kwargs)
            frame._spectator_analysis_stop.set()
            return []

    callbacks = []
    monkeypatch.setattr(ui_module, "Stockfish", FakeStockfish)
    monkeypatch.setattr(ui_module.wx, "CallAfter", lambda callback, *args: callbacks.append((callback, args)))

    frame._spectator_analysis_worker()

    assert observed["engine_config"] == ("stockfish.exe", 2, 256)
    assert observed["analysis"][0] == chess.STARTING_FEN
    assert observed["analysis"][1]["depth"] is None
    assert observed["analysis"][1]["time_limit"] == 4.2
    assert observed["analysis"][1]["multipv"] == 2
    assert isinstance(observed["analysis"][1]["cancel"], threading.Event)
    assert len(callbacks) == 1
    assert callbacks[0][1] == ("lichess", chess.STARTING_FEN, "game1234", [])
    frame.Destroy()
    database.close()
    app.ProcessPendingEvents()
