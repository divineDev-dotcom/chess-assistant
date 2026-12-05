"""NVDA global plugin entry point. The UI opens asynchronously via wx.CallAfter."""

import site
import sys
import os
from pathlib import Path

import globalPluginHandler
import gui
import logHandler
import ui as nvda_ui
import wx
from scriptHandler import script

# Optional dependency wheels are unpacked at the add-on root. Process pywin32's
# .pth file when present so its win32 modules and DLL bootstrap are initialized.
_addon_root = Path(__file__).resolve().parents[1]
# NVDA adds the globalPlugins directory to sys.path, but sibling packages
# (chess_assistant, chess, and bundled SDKs) live at the add-on root. Add that
# root explicitly; addsitedir also processes optional dependency .pth files.
site.addsitedir(str(_addon_root))
# NVDA's embedded Python does not inherit pywin32's DLL search setup from a
# normal site installation. Make the bundled COM extension directory visible
# both to Python's extension loader and Windows' dependent-DLL loader.
_pywin32_system_dir = _addon_root / "pywin32_system32"
if _pywin32_system_dir.is_dir():
    _pywin32_system_entry = str(_pywin32_system_dir)
    if _pywin32_system_entry not in sys.path:
        sys.path.insert(0, _pywin32_system_entry)
    if hasattr(os, "add_dll_directory"):
        try:
            _pywin32_dll_directory_handle = os.add_dll_directory(_pywin32_system_entry)
        except OSError:
            _pywin32_dll_directory_handle = None
# Keep this add-on's SDK dependencies ahead of NVDA and other add-on directories.
# NVDA includes packages with overlapping names, and an import may otherwise
# resolve to an incomplete copy before reaching typing_extensions from this bundle.
_addon_root_entry = str(_addon_root)
sys.path[:] = [_addon_root_entry, *(entry for entry in sys.path if entry != _addon_root_entry)]


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
    def __init__(self):
        super().__init__()
        self._frame = None
        self._last_output_mode = "both"
        self._menu = gui.mainFrame.sysTrayIcon.toolsMenu
        self._menu_item = self._menu.Append(wx.ID_ANY, "Chess Assistant…")
        gui.mainFrame.sysTrayIcon.Bind(wx.EVT_MENU, self._on_open, self._menu_item)

    def _on_open(self, _event):
        wx.CallAfter(self._launch)

    def _dispatch(self, action):
        def invoke():
            frame = self._frame
            if frame is None or frame.IsBeingDeleted():
                self._nvda_announce("Open Chess Assistant first.")
                return
            if not frame.dispatch_game_action(action):
                self._nvda_announce("Open a saved game to use this Chess Assistant command.")

        wx.CallAfter(invoke)

    def _launch(self):
        try:
            if self._frame is not None and not self._frame.IsBeingDeleted():
                self._frame.Raise()
                return
            from chess_assistant.application import default_database_path
            from chess_assistant.database import GameDatabase
            from chess_assistant.ui import ChessFrame, schedule_startup_view
            self._frame = ChessFrame(GameDatabase(default_database_path()))
            self._frame.nvda_announce = self._nvda_announce
            self._frame.Bind(wx.EVT_CLOSE, self._on_frame_close)
            self._frame.Show()
            self._frame.Raise()
            schedule_startup_view(self._frame)
        except Exception as exc:  # noqa: BLE001 - prevent an add-on callback from escaping into NVDA.
            logHandler.log.exception("Unable to open NVDA Chess Assistant")
            self._nvda_announce(f"Could not open Chess Assistant: {exc}")

    def _nvda_announce(self, text, *, priority=None):
        """Route an app message through NVDA's public speech/Braille message API."""
        frame = self._frame
        mode = self._last_output_mode
        priority_name = priority
        if frame is not None:
            mode = frame.database.get_setting("accessibility.output_mode", "both") or "both"
            self._last_output_mode = mode
            if priority_name is None:
                priority_name = frame.database.get_setting("accessibility.announcement_priority", "normal")
        if mode == "none":
            return
        import speech

        speech_priority = getattr(speech.Spri, (priority_name or "normal").upper(), speech.Spri.NORMAL)
        if mode == "speech":
            nvda_ui.message(text, speechPriority=speech_priority, brailleText="")
        elif mode == "braille":
            nvda_ui.message("", speechPriority=speech_priority, brailleText=text)
        else:
            nvda_ui.message(text, speechPriority=speech_priority)

    def _on_frame_close(self, event):
        if self._frame is not None:
            self._last_output_mode = self._frame.database.get_setting("accessibility.output_mode", "both") or "both"
        self._frame = None
        event.Skip()

    @script(
        description="Open NVDA Chess Assistant",
        category="Chess Assistant",
        gesture="kb:NVDA+shift+alt+c",
    )
    def script_openChessAssistant(self, _gesture):
        """Open the keyboard-operable chess library window."""
        wx.CallAfter(self._launch)

    @script(description="Analyze the selected saved-game position with Stockfish",
            category="Chess Assistant", gesture="kb:NVDA+shift+alt+a")
    def script_analyzePosition(self, _gesture):
        self._dispatch("_analyze_position")

    @script(description="Announce the best saved Stockfish candidate",
            category="Chess Assistant", gesture="kb:NVDA+shift+alt+m")
    def script_announceBestMove(self, _gesture):
        self._dispatch("_gesture_announce_best_move")

    @script(description="Announce the selected game position or live game position",
            category="Chess Assistant", gesture="kb:NVDA+shift+alt+p")
    def script_announcePosition(self, _gesture):
        self._dispatch("_gesture_announce_position")

    @script(description="Announce the selected position evaluation",
            category="Chess Assistant", gesture="kb:NVDA+shift+alt+e")
    def script_announceEvaluation(self, _gesture):
        self._dispatch("_gesture_announce_evaluation")

    @script(description="Announce the selected game's opening",
            category="Chess Assistant", gesture="kb:NVDA+shift+alt+o")
    def script_announceOpening(self, _gesture):
        self._dispatch("_gesture_announce_opening")

    @script(description="Announce the selected game's result and player color",
            category="Chess Assistant", gesture="kb:NVDA+shift+alt+g")
    def script_announceGameStatus(self, _gesture):
        self._dispatch("_gesture_announce_game_status")

    @script(description="Ask the AI coach about the selected position",
            category="Chess Assistant", gesture="kb:NVDA+shift+alt+q")
    def script_askCoach(self, _gesture):
        self._dispatch("_ask_coach")

    @script(description="Open historical game statistics",
            category="Chess Assistant", gesture="kb:NVDA+shift+alt+h")
    def script_openHistory(self, _gesture):
        wx.CallAfter(self._run_frame_action, "_show_historical_stats")

    def _run_frame_action(self, action):
        frame = self._frame
        if frame is None or frame.IsBeingDeleted():
            self._nvda_announce("Open Chess Assistant first.")
            return
        getattr(frame, action)(None)

    def terminate(self):
        if getattr(self, "_menu_item", None):
            self._menu.Remove(self._menu_item)
        frame, self._frame = self._frame, None
        if frame is not None and not frame.IsBeingDeleted():
            frame.Close()
        super().terminate()
