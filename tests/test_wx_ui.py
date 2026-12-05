"""Native wxPython construction smoke test; NVDA-specific speech still needs NVDA itself."""

import threading

import chess
import pytest

wx = pytest.importorskip("wx")

import chess_assistant.ui as ui_module
from chess_assistant.chess_data import parse_pgn
from chess_assistant.database import GameDatabase
from chess_assistant.game_analysis import MoveReview
from chess_assistant.ui import (
    AICoachSettingsDialog,
    BoardShortcutsDialog,
    ChessFrame,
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
    SpeechSettingsDialog,
    StockfishSettingsDialog,
    TextDisplayDialog,
    schedule_startup_view,
)
from chess_assistant.variations import PGNVariation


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
        def __init__(self, path, *, threads, hash_mb):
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


def test_browser_import_saves_only_finished_pgn_and_consumes_queue_after_success(tmp_path, monkeypatch):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "browser-import.sqlite3")
    frame = ChessFrame(database)
    frame.Show()
    messages = []
    removed = []
    monkeypatch.setattr(ui_module.wx, "MessageBox", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(ui_module, "remove_pending_reference", removed.append)
    url = "https://lichess.org/analysis/standard/Ab12Cd34"
    unfinished = ('[Event "Unfinished"]\n[White "Alice"]\n[Black "Bob"]\n'
                  '[Result "*"]\n\n1. e4 *')
    frame._browser_import_in_progress = True
    frame._finish_lichess_import(url, (unfinished, None), "a" * 32)
    assert database.search_games() == []
    assert removed == []
    assert messages

    complete = ('[Event "Completed"]\n[White "Alice"]\n[Black "Bob"]\n'
                '[Result "1-0"]\n\n1. e4 1-0')
    frame._browser_import_in_progress = True
    frame._finish_lichess_import(url, (complete, None), "b" * 32)
    rows = database.search_games()
    assert len(rows) == 1
    stored = database.connection.execute("SELECT recording_source FROM games").fetchone()
    assert stored[0] == "browser_extension_analysis"
    assert removed == ["b" * 32]

    study_pgn = ('[Event "Study chapter"]\n[White "Alice"]\n[Black "Bob"]\n'
                 '[Result "*"]\n\n1. d4 d5 *')
    study_url = "https://lichess.org/study/Ab12Cd34/Zy98Xw76"
    frame._browser_import_in_progress = True
    frame._finish_lichess_import(study_url, (study_pgn, None), "c" * 32, "study_chapter")
    assert len(database.search_games()) == 2
    stored_sources = [row[0] for row in database.connection.execute(
        "SELECT recording_source FROM games ORDER BY id"
    )]
    assert stored_sources == ["browser_extension_analysis", "browser_extension_study_chapter"]
    assert removed == ["b" * 32, "c" * 32]
    frame.Destroy()
    database.close()
    app.Yield()


def test_live_announcement_switch_persists_and_keeps_position_fetching(tmp_path):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "live-announcements.sqlite3")
    frame = ChessFrame(database)
    spoken = []
    frame.nvda_announce = lambda text, **_kwargs: spoken.append(text)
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
    assert dialog.live_announcements.GetName() == "Announce live moves, status, and spectator analysis"
    assert dialog.announcement_priority.GetName() == "NVDA speech priority for Chess Assistant announcements"
    dialog.startup_view.SetSelection(1)
    dialog.position_style.SetSelection(3)
    dialog.live_announcements.SetValue(False)
    dialog.announcement_priority.SetSelection(2)
    dialog.save(database)
    dialog.Destroy()
    assert database.get_setting("general.startup_view") == "dashboard"
    assert database.get_setting("chess.position_announcement_style") == "files"
    assert database.get_setting("live.announcements_enabled") == "false"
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

    assert frame.search.GetName() == "Search games by player or opening"
    assert frame.search.GetHint() == "Search games by player or opening"
    assert frame.import_button.GetLabelText() == "Import PGN…"
    assert frame.games.GetName() == "Saved chess games"
    assert [frame.games.GetColumn(i).GetText() for i in range(frame.games.GetColumnCount())] == [
        "White", "Black", "Date", "Result", "Opening",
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
    settings._use_nvidia_endpoint(None)
    settings.model.SetValue("organization/model-name")
    settings.api_key.SetValue("temporary-test-key")
    settings.max_tokens.SetValue("900")
    settings.streaming.SetValue(True)
    settings.instructions.SetValue("Use short, grounded explanations.")
    settings.save()

    assert database.get_setting("ai.endpoint") == "https://integrate.api.nvidia.com/v1"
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
    frame.Show()
    app.Yield()
    assert frame.games.GetItemCount() == 1
    assert frame.search.GetName() == "Search games by player or opening"
    assert frame.search.HasFocus()
    dashboard = DashboardDialog(frame, "Dashboard", "Database status: integrity ok.")
    assert dashboard.report.GetName() == "Chess assistant dashboard status report"
    dashboard.Destroy()
    assert not (frame.games.GetWindowStyleFlag() & wx.LC_SINGLE_SEL)
    assert frame._lichess_monitor_item.GetItemLabelText() == "Monitor Lichess public game moves…"
    assert frame._postgame_review_stop_item.GetItemLabelText() == "Cancel automatic post-game review"
    assert not frame._postgame_review_stop_item.IsEnabled()
    assert frame._accessible_import_item.GetItemLabelText() == "Import game from accessible window…"
    assert frame.GetMenuBar().GetMenu(0).FindItem("Compare selected games…") != wx.NOT_FOUND
    spoken = []
    frame.nvda_announce = lambda text, **_kwargs: spoken.append(text)
    frame._on_lichess_stream_announcement("White played e4. Black to move.")
    assert spoken == ["White played e4. Black to move."]
    speech_settings = SpeechSettingsDialog(frame, database)
    assert speech_settings.output_mode.GetName() == "Chess Assistant speech and Braille output"
    speech_settings.output_mode.SetSelection(3)
    speech_settings.save(database)
    assert database.get_setting("accessibility.speech_enabled") == "false"
    assert database.get_setting("accessibility.output_mode") == "none"
    assert frame.announce_to_screen_reader("suppressed") is False
    assert spoken == ["White played e4. Black to move."]
    speech_settings.output_mode.SetSelection(2)
    speech_settings.save(database)
    assert database.get_setting("accessibility.output_mode") == "braille"
    assert frame.announce_to_screen_reader("braille output bridge") is True
    assert spoken[-1] == "braille output bridge"
    postgame_reviews = []
    monkeypatch.setattr(frame, "_start_postgame_review", postgame_reviews.append)
    frame._finish_lichess_monitor("stream failed", 81, True)
    assert postgame_reviews == []
    frame._finish_lichess_monitor(None, 81, True)
    assert postgame_reviews == [81]
    speech_settings.output_mode.SetSelection(0)
    speech_settings.save(database)
    speech_settings.Destroy()
    monitor_options = LichessMonitorDialog(frame, "every_second_move", "MyAccount", engine_configured=True)
    assert monitor_options.get_values() == ("", "every_second_move", False, False, False, False, False)
    assert monitor_options.record_game.GetName() == "Record my complete game after it finishes"
    assert monitor_options.record_broadcast_game.GetName() == "Record selected broadcast game after its PGN is complete"
    assert not monitor_options.analyze_after_game.IsEnabled()
    monitor_options.record_broadcast_game.SetValue(True)
    assert monitor_options.get_values()[-1] is True
    monitor_options.record_broadcast_game.SetValue(False)
    monitor_options.record_game.SetValue(True)
    monitor_options._update_review_availability(None)
    assert monitor_options.analyze_after_game.IsEnabled()
    monitor_options.analyze_after_game.SetValue(True)
    assert monitor_options.get_values() == ("", "every_second_move", True, True, False, False, False)
    monitor_options.Destroy()
    monitor_options = LichessMonitorDialog(frame, "every_move", "MyAccount", engine_configured=False)
    monitor_options.record_game.SetValue(True)
    monitor_options._update_review_availability(None)
    assert not monitor_options.analyze_after_game.IsEnabled()
    monitor_options.Destroy()
    filters = GameFiltersDialog(frame, {})
    assert filters.get_filters()["sort_by"] == "date_desc"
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
    manual_recording.Destroy()
    new_recording.Destroy()
    replay = GameViewerDialog(frame, game, moves, database)
    assert replay.move_list.GetCount() == 2
    assert "White king on e1" in replay.position.GetValue()
    assert replay.live_analysis_button.GetName() == "Start Stockfish live analysis of selected local position"
    assert replay.stop_live_analysis_button.GetName() == "Stop Stockfish live analysis"
    assert replay.live_analysis_output.GetName() == "Live Stockfish analysis updates"
    assert replay.live_interval.GetName() == "Live Stockfish update interval"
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
    engine_settings.save()
    assert database.get_setting("engine.limit_mode") == "time"
    assert database.get_setting("engine.time_limit") == "1.25"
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
    assert settings.nvidia_preset.GetName().startswith("Use NVIDIA hosted API endpoint")
    assert settings.streaming.GetLabel() == "Use streamed API responses"
    assert settings.remove_key.GetLabel() == "Remove the saved API key"
    settings._use_nvidia_endpoint(None)
    assert settings.endpoint.GetValue() == "https://integrate.api.nvidia.com/v1"
    response = CoachAnswerDialog(frame, "AI generated sample response.")
    history = TextDisplayDialog(frame, "History", "No saved games.")
    database.save_repertoire_line("King's Pawn", "white", ["e4"], source_game_id=game_id)
    repertoire = OpeningRepertoireDialog(frame, database)
    assert repertoire.list.GetItemCount() == 1

    dashboard_reports = []

    class CapturedDashboard:
        def __init__(self, _parent, _title, report):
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
    frame._uia_monitor_stop = threading.Event()
    frame._uia_monitor_window_title = "Lichess analysis"
    frame._uia_live_snapshot = {
        "white": "Alice", "black": "Bob", "player_color": "black",
        "result": "*", "ply": 4, "fen": chess.STARTING_FEN, "source": "pgn_match",
    }
    frame._show_dashboard()
    assert "Live monitored game abcd1234: Alice as White versus Bob as Black; your color black" in dashboard_reports[0]
    assert "Current live position from the public feed delayed by three moves" in dashboard_reports[0]
    assert "Player identity is not verified. Engine evaluations and move advice remain disabled." in dashboard_reports[0]
    assert "UI Automation window monitor (Lichess analysis)" in dashboard_reports[0]
    assert "Accessible board matched the selected PGN: Alice as White versus Bob as Black" in dashboard_reports[0]
    assert "This window is not confirmed as a spectator view; live engine advice is disabled." in dashboard_reports[0]
    frame._lichess_monitor_stop = None
    frame._uia_monitor_stop = None

    repertoire.Destroy()
    history.Destroy()
    response.Destroy()
    settings.Destroy()
    replay.Destroy()
    frame.Destroy()
    database.close()
    app.ProcessPendingEvents()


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


def test_browser_page_content_imports_pgn_move_list_and_unique_fen():
    pgn = '[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 e5 *'
    assert ui_module.parse_browser_page_chess_content("Study page", pgn)[0].sans == ("e4", "e5")

    move_list = ui_module.parse_browser_page_chess_content(
        "Analysis page", "1. e4 1... e5 2. Nf3"
    )
    assert move_list[0].sans == ("e4", "e5", "Nf3")

    position = chess.Board()
    position.push_san("e4")
    from_fen = ui_module.parse_browser_page_chess_content("Position page", f"FEN: {position.fen()}")
    assert from_fen[0].final_fen == position.fen()
    assert not from_fen[0].sans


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


def test_addon_selects_bundled_stockfish_when_no_user_path_is_configured(tmp_path, monkeypatch):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "bundled-engine.sqlite3")
    engine = tmp_path / "Stockfish" / "stockfish.exe"
    engine.parent.mkdir()
    engine.write_bytes(b"portable engine")
    monkeypatch.setattr(ui_module, "bundled_stockfish_path", lambda: engine)
    frame = ChessFrame(database)
    assert database.get_setting("engine.path") == str(engine)
    assert frame._spectator_analysis_item.IsEnabled()
    frame.Destroy()
    database.close()
    app.Yield()


def test_uia_spectator_engine_requires_explicit_confirm_and_blocks_known_own_game(tmp_path):
    app = wx.App.GetInstance() or wx.App(False)
    database = GameDatabase(tmp_path / "uia-spectator.sqlite3")
    database.set_setting("engine.path", "stockfish.exe")
    database.set_setting("engine.spectator_analysis", "true")
    frame = ChessFrame(database)
    frame._spectator_analysis_worker_started = True
    frame._spectator_analysis_item.Check(False)
    frame._toggle_spectator_analysis(None)
    assert database.get_setting("engine.spectator_analysis") == "false"
    frame._spectator_analysis_item.Check(True)
    frame._toggle_spectator_analysis(None)
    assert database.get_setting("engine.spectator_analysis") == "true"
    frame._uia_monitor_stop = threading.Event()
    frame._uia_spectator_mode = False
    snapshot = {
        "fen": chess.STARTING_FEN, "ply": 12, "is_account_player": False,
        "game_id": None, "feed_mode": "uia_spectator",
    }
    frame._queue_spectator_analysis(snapshot, source="uia")
    assert frame._spectator_analysis_queue.empty()

    frame._uia_spectator_mode = True
    snapshot["is_account_player"] = True
    frame._queue_spectator_analysis(snapshot, source="uia")
    assert frame._spectator_analysis_queue.empty()

    snapshot["is_account_player"] = False
    frame._queue_spectator_analysis(snapshot, source="uia")
    assert frame._spectator_analysis_queue.get_nowait() == ("uia", chess.STARTING_FEN, None)

    spoken = []
    frame.announce_to_screen_reader = spoken.append
    snapshot["spectator_analysis"] = {
        "fen": chess.STARTING_FEN, "best_move": "e4", "best_score": "+0.30 pawns",
        "white_eval": "+0.30", "black_eval": "-0.30",
    }
    frame._uia_live_snapshot = snapshot
    assert frame.dispatch_game_action("_gesture_announce_best_move")
    assert "e4" in spoken[-1]

    coaching_calls = []
    frame._ask_ai_about_live_position = lambda current, board: coaching_calls.append((current, board.fen()))
    assert frame.dispatch_game_action("_ask_coach")
    assert coaching_calls and coaching_calls[-1][1] == chess.STARTING_FEN

    snapshot["is_account_player"] = True
    assert frame.dispatch_game_action("_gesture_announce_best_move")
    assert "unavailable" in spoken[-1]

    frame._uia_monitor_stop = None
    frame.Destroy()
    database.close()
    app.ProcessPendingEvents()


def test_own_game_live_analysis_requires_separate_opt_in(tmp_path):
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

    frame._own_game_analysis_item.Check(True)
    frame._toggle_own_game_analysis(None)
    assert database.get_setting("engine.own_game_analysis") == "true"
    assert frame._spectator_analysis_queue.get_nowait() == ("lichess", chess.STARTING_FEN, "game1234")

    snapshot["spectator_analysis"] = {
        "fen": chess.STARTING_FEN, "best_move": "e4", "best_score": "+0.30 pawns",
        "white_eval": "+0.30", "black_eval": "-0.30",
    }
    spoken = []
    frame.announce_to_screen_reader = spoken.append
    assert frame.dispatch_game_action("_gesture_announce_best_move")
    assert "e4" in spoken[-1]

    frame._own_game_analysis_item.Check(False)
    frame._toggle_own_game_analysis(None)
    assert database.get_setting("engine.own_game_analysis") == "false"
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
    frame._spectator_analysis_queue.put_nowait(("lichess", chess.STARTING_FEN, "game1234"))
    observed = {}

    class FakeStockfish:
        def __init__(self, path, *, threads, hash_mb):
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
