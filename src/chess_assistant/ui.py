"""Keyboard-first wxPython shell backed by the chess and database services."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass
from io import StringIO
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlsplit

import chess
import chess.pgn
import wx

from .accessibility import WindowsAccessibilityOutput
from .ai_coach import score_for_coach
from .application import save_database_path
from .chess_data import (
    ChessDataError,
    describe_position,
    format_move_announcement,
    iter_pgn_games,
    legal_moves_san,
    parse_pgn,
    parse_pgns,
)
from .chess_lessons import (
    INDEPENDENT_REVIEW,
    LESSONS,
    TEACHER_CHECKS,
    next_lesson_id,
    previous_lesson_id,
)
from .comparison import build_game_comparison_report, build_postgame_history_comparison
from .credentials import CredentialStore
from .database import GameDatabase
from .diagnostics import collect_diagnostics
from .engine import (
    LichessExternalEngine,
    Maia3Predictor,
    Stockfish,
    bundled_maia3_path,
    bundled_stockfish_path,
    list_lichess_external_engines,
    probe_uci_engine,
)
from .game_analysis import (
    AnalysisCancelled,
    analyze_game,
    format_evaluation_timeline,
    phase_accuracy_summary,
)
from .lichess import (
    BoardStreamNormalizer,
    BroadcastGameRecorder,
    BroadcastStreamNormalizer,
    LichessClient,
    LichessError,
    OwnGameRecorder,
    broadcast_reference_from_url,
    filter_games_for_user,
    game_id_from_url,
    game_status_announcement,
    stream_player_context,
    validate_game_stream_event,
)
from .openings import recognize_game_opening, recognize_position, search_openings
from .pdf_export import write_text_pdf
from .player_style import (
    MIN_GAMES_FOR_STYLE_MODEL,
    StyleTrainingCancelled,
    choose_style_candidate,
    classify_player_style,
    rank_human_moves,
    train_player_style,
)
from .postgame_report import (
    build_engine_evidence,
    build_game_report,
    player_color_for_game,
)
from .study_resources import fetch_masters_position, fetch_puzzle, read_chess_book
from .time_management import summarize_clock_usage
from .tournament_data import TournamentImportError, read_round_sheet
from .variations import PGNVariation, read_pgn_variations
from .voice_moves import preload_model

log = logging.getLogger(__name__)


def _configured_engine_options(database) -> dict:
    """Load validated, user-selected options for the currently configured UCI engine."""
    try:
        value = json.loads(database.get_setting("engine.custom_options", "{}") or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _cloud_engine_credential_name(engine_id: str) -> str:
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "", (engine_id or ""))
    if not safe_id or safe_id != engine_id or len(safe_id) > 160:
        raise ValueError("The selected Lichess cloud engine ID is invalid.")
    return f"lichess_external_engine_{safe_id}"


def _analysis_engine_configured(database) -> bool:
    """Whether the selected analysis backend has enough saved configuration to run."""
    if database.get_setting("engine.analysis_backend", "local") == "lichess_external":
        engine_id = (database.get_setting("engine.cloud.id", "") or "").strip()
        if not engine_id:
            return False
        try:
            return bool(CredentialStore().get(_cloud_engine_credential_name(engine_id)))
        except (RuntimeError, ValueError, OSError):
            return False
    return bool((database.get_setting("engine.path", "") or "").strip())


def _saved_review_covers_game(reviews, move_count: int, minimum_depth: int) -> bool:
    """Return whether a saved review includes every ply at the requested depth."""
    if move_count < 1 or not reviews:
        return False
    try:
        return (
            min(int(row["depth"]) for row in reviews) >= minimum_depth
            and {int(row["ply"]) for row in reviews} >= set(range(1, move_count + 1))
        )
    except (KeyError, TypeError, ValueError):
        return False


def _configured_analysis_engine(database, executable, *, threads=1, hash_mb=128, options=None):
    """Build the configured local or remote analysis provider; local UCI remains separately saved."""
    if database.get_setting("engine.analysis_backend", "local") == "lichess_external":
        engine_id = (database.get_setting("engine.cloud.id", "") or "").strip()
        if not engine_id:
            raise RuntimeError("Choose a registered cloud engine in Settings → Engine & analysis first.")
        secret = CredentialStore().get(_cloud_engine_credential_name(engine_id))
        if not secret:
            raise RuntimeError("Reconnect the selected cloud engine in Settings → Engine & analysis.")
        return LichessExternalEngine(engine_id, secret, threads=threads, hash_mb=hash_mb)
    if not executable:
        raise RuntimeError("Select a local UCI engine or connect a Lichess cloud engine in Settings → Engine & analysis.")
    return Stockfish(executable, threads=threads, hash_mb=hash_mb, options=options)


def _configured_engine_name(database, default: str = "Stockfish") -> str:
    if database.get_setting("engine.analysis_backend", "local") == "lichess_external":
        cloud_name = (database.get_setting("engine.cloud.name", "") or "").strip()
        if cloud_name:
            return cloud_name[:128]
        return "Lichess cloud engine"
    try:
        identity = json.loads(database.get_setting("engine.identity", "{}") or "{}")
    except (TypeError, ValueError):
        identity = {}
    if isinstance(identity, dict):
        name = identity.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()[:128]
    path = (database.get_setting("engine.path", "") or "").strip()
    stem = Path(path).stem if path else ""
    if stem.casefold() == "stockfish":
        return default
    return stem[:128] if stem else default


def _iter_pgn_batches(games, *, max_games=100, max_bytes=8 * 1024 * 1024):
    """Bound bulk-import transaction memory by both game count and PGN size."""
    batch = []
    byte_count = 0
    for game in games:
        # Parsed positions and SAN entries stay resident alongside the PGN text.
        game_bytes = (len(game.pgn.encode("utf-8", errors="replace"))
                      + len(game.positions) * 96 + len(game.sans) * 64)
        if batch and (len(batch) >= max_games or byte_count + game_bytes > max_bytes):
            yield batch
            batch = []
            byte_count = 0
        batch.append(game)
        byte_count += game_bytes
        if len(batch) >= max_games or byte_count >= max_bytes:
            yield batch
            batch = []
            byte_count = 0
    if batch:
        yield batch


def _spoken_move(database, san):
    style = database.get_setting("chess.move_announcement_style", "spoken")
    return format_move_announcement(san, style)


def _spoken_line(database, line):
    if not line:
        return line
    return " ".join(_spoken_move(database, token) for token in line.split())


def _spoken_evaluation(value):
    """Return only the signed numeric score for concise screen-reader output."""
    text = "unavailable" if value is None else str(value).strip()
    match = re.fullmatch(r"([+-]?)\s*(\d+(?:\.\d+)?)\s*(?:pawns?)?", text, flags=re.IGNORECASE)
    if not match:
        return text
    sign, amount = match.groups()
    return f"{'-' if sign == '-' else '+'}{amount}"


def _evaluation_for_ai(value, perspective="White"):
    """Make stored numeric score strings explicit before sending them to AI."""
    text = str(value or "").strip().casefold()
    mate = re.search(r"(?:mate|mated)(?: in)?\s+(\d+)", text)
    if mate:
        plies = int(mate.group(1))
        if "mated" in text:
            plies = -plies
        return score_for_coach(None, plies, perspective)
    match = re.search(r"([+-]?)\s*(\d+(?:\.\d+)?)", text)
    if not match:
        return "evaluation unavailable"
    sign, amount = match.groups()
    cp = round(float(amount) * 100) * (-1 if sign == "-" else 1)
    return score_for_coach(cp, None, perspective)


def _stockfish_context(candidates, fen, *, depth=None, perspective="White"):
    """Serialize only the matching position's verified engine output for AI context."""
    lines = [f"Stockfish analysis for this exact FEN ({perspective}'s perspective): {fen}"]
    for rank, candidate in enumerate(candidates or [], 1):
        if isinstance(candidate, dict):
            san = candidate.get("san", "")
            score_cp = candidate.get("score_cp")
            mate = candidate.get("mate_plies")
            score = candidate.get("score")
            line = candidate.get("principal_variation", "")
            item_depth = candidate.get("depth", depth)
            wdl = (candidate.get("win_percent"), candidate.get("draw_percent"),
                   candidate.get("loss_percent"))
        else:
            san = getattr(candidate, "san", "")
            score_cp = getattr(candidate, "score_cp", None)
            mate = getattr(candidate, "mate", None)
            score = getattr(candidate, "score", None)
            line = getattr(candidate, "pv", "")
            item_depth = getattr(candidate, "depth", depth)
            wdl = (getattr(candidate, "win_percent", None), getattr(candidate, "draw_percent", None),
                   getattr(candidate, "loss_percent", None))
        wdl_text = (f"; Stockfish win/draw/loss estimate {wdl[0]}/{wdl[1]}/{wdl[2]} percent"
                    if wdl[0] is not None else "")
        score = score_for_coach(score_cp, mate, perspective)
        lines.append(
            f"Candidate {rank}: {san or 'no legal move'}; evaluation: {score}{wdl_text}; "
            f"depth {item_depth or depth or 'unknown'}; principal variation {line or 'unavailable'}."
        )
    return "\n".join(lines)


def _markdown_to_plain_text(markdown):
    """Render common Markdown as clean, screen-reader-friendly plain text."""
    text = str(markdown or "")
    text = re.sub(r"```[^\n]*\n?(.*?)```", lambda match: match.group(1).strip(), text, flags=re.DOTALL)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"!?\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", text)
    text = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", text)
    text = re.sub(r"(?m)^\s{0,3}>\s?", "", text)
    text = re.sub(r"(?m)^\s*[-*+]\s+", "• ", text)
    text = re.sub(r"(?m)^\s*[-*_]{3,}\s*$", "", text)
    text = re.sub(r"(?<!\\)(\*\*|__)(.+?)\1", r"\2", text, flags=re.DOTALL)
    text = re.sub(r"(?<!\\)(\*|_)([^*_\n]+?)\1", r"\2", text)
    text = text.replace("\\*", "*").replace("\\_", "_")
    return text.strip()


class _NamedFieldAccessible(wx.Accessible):
    """Expose a form field's explicit accessible name through MSAA/UIA."""

    def __init__(self, window):
        super().__init__(window)
        self.window = window

    def GetName(self, child_id):
        return wx.ACC_OK, self.window.GetName() or "Input field"

    def GetDescription(self, child_id):
        return wx.ACC_OK, self.window.GetHelpText() or ""

    def GetRole(self, child_id):
        if isinstance(self.window, wx.Choice):
            role = wx.ROLE_SYSTEM_COMBOBOX
        elif isinstance(self.window, wx.SpinCtrl):
            role = wx.ROLE_SYSTEM_SPINBUTTON
        else:
            role = wx.ROLE_SYSTEM_TEXT
        return wx.ACC_OK, role

    def GetValue(self, child_id):
        getter = getattr(self.window, "GetValue", None)
        if callable(getter):
            return wx.ACC_OK, str(getter())
        if isinstance(self.window, wx.Choice):
            return wx.ACC_OK, self.window.GetStringSelection()
        return wx.ACC_NOT_SUPPORTED, ""

    def GetDefaultAction(self, child_id):
        return wx.ACC_OK, "Edit" if isinstance(self.window, wx.TextCtrl) else "Select"


def _ensure_accessible_names(window):
    """Expose stable MSAA/UIA names and descriptions for every form field."""
    pending = [window]
    while pending:
        parent = pending.pop()
        children = parent.GetChildren()
        pending.extend(children)
        previous_label = ""
        for child in children:
            if isinstance(child, wx.StaticText):
                previous_label = child.GetLabel().replace("&", "").strip()
            elif isinstance(child, wx.Button):
                if not child.GetName() or child.GetName().lower() in {"button", "wxbutton"}:
                    label = child.GetLabel().replace("&", "").strip() or "Action"
                    child.SetName(label)
            elif isinstance(child, (wx.TextCtrl, wx.Choice, wx.CheckBox, wx.RadioBox, wx.SpinCtrl)):
                adjacent_label = (
                    previous_label if len(previous_label) <= 100
                    and "\n" not in previous_label
                    and not previous_label.endswith((".", "?", "!")) else ""
                )
                if not child.GetName() or child.GetName().lower() in {
                    "text", "textctrl", "choice", "checkbox", "radiobox", "spinctrl"
                }:
                    label = child.GetLabel().replace("&", "").strip() if isinstance(child, wx.CheckBox) else ""
                    if isinstance(child, wx.TextCtrl):
                        label = label or child.GetHint().strip()
                    child.SetName(label or adjacent_label or f"{window.GetTitle()} control")
                if isinstance(child, (wx.TextCtrl, wx.Choice, wx.SpinCtrl)):
                    if adjacent_label and not child.GetHelpText():
                        child.SetHelpText(adjacent_label)
                    if not getattr(child, "_chess_named_accessible", None):
                        accessible = _NamedFieldAccessible(child)
                        child.SetAccessible(accessible)
                        child._chess_named_accessible = accessible
                previous_label = ""


def _high_contrast_enabled() -> bool:
    """Avoid overriding Windows High Contrast colors with the app theme."""
    if os.name != "nt":
        return False
    try:
        class HighContrast(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwFlags", ctypes.c_uint),
                        ("lpszDefaultScheme", ctypes.c_wchar_p)]

        value = HighContrast(ctypes.sizeof(HighContrast), 0, None)
        return bool(ctypes.windll.user32.SystemParametersInfoW(0x0042, value.cbSize,
                                                               ctypes.byref(value), 0)
                    and value.dwFlags & 0x00000001)
    except (AttributeError, OSError, TypeError):
        return False


def _apply_app_theme(window):
    """Apply Chess Assistant's shared visual system without overriding user contrast."""
    if _high_contrast_enabled():
        return
    try:
        system_window = wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOW)
        # Keep the user's dark system theme intact; apply the light product palette otherwise.
        luminance = (0.2126 * system_window.Red() + 0.7152 * system_window.Green()
                     + 0.0722 * system_window.Blue()) / 255
        if luminance < 0.30:
            return
        canvas = wx.Colour(243, 246, 250)
        surface = wx.Colour(255, 255, 255)
        ink = wx.Colour(28, 42, 58)
        muted = wx.Colour(76, 91, 108)
        accent = wx.Colour(36, 83, 137)
        accent_surface = wx.Colour(231, 239, 249)
        window.SetBackgroundColour(canvas)
        pending = [window]
        while pending:
            parent = pending.pop()
            children = parent.GetChildren()
            pending.extend(children)
            for child in children:
                if isinstance(child, wx.Panel):
                    child.SetBackgroundColour(canvas)
                elif isinstance(child, wx.StaticText):
                    label = child.GetLabel().strip()
                    child.SetForegroundColour(ink if label else muted)
                    if label and label.isupper():
                        label_font = child.GetFont()
                        label_font.SetWeight(wx.FONTWEIGHT_BOLD)
                        child.SetFont(label_font)
                elif isinstance(child, (wx.TextCtrl, wx.ListCtrl, wx.TreeCtrl,
                                        wx.Choice, wx.ComboBox, wx.SpinCtrl)):
                    child.SetBackgroundColour(surface)
                    child.SetForegroundColour(ink)
                elif isinstance(child, wx.StaticBox):
                    child.SetForegroundColour(muted)
                    child.SetBackgroundColour(surface)
                elif isinstance(child, wx.Button) and parent.GetName() != "Chessboard":
                    child.SetBackgroundColour(accent_surface)
                    child.SetForegroundColour(accent)
                    if getattr(child, "IsDefault", lambda: False)():
                        child.SetBackgroundColour(accent)
                        child.SetForegroundColour(surface)
        window.Refresh()
    except (AttributeError, RuntimeError, TypeError):
        log.debug("Could not apply Chess Assistant visual theme", exc_info=True)


def _bind_key_releases(window):
    """Track key-up events across a dialog's controls to ignore held-key repeats."""
    held = getattr(window, "_held_dialog_keys", None)
    if held is None:
        held = set()
        window._held_dialog_keys = held

    def released(event):
        held.discard(event.GetKeyCode())
        event.Skip()

    pending = [window]
    while pending:
        parent = pending.pop()
        children = parent.GetChildren()
        pending.extend(children)
        parent.Bind(wx.EVT_KEY_UP, released)
    return held


def _fit_dialog_to_work_area(parent, requested_size, *, margin=48):
    """Keep a dialog's full client area reachable on the active display."""
    width, height = requested_size
    try:
        display_index = wx.Display.GetFromWindow(parent) if parent is not None else wx.NOT_FOUND
        display = wx.Display(display_index if display_index != wx.NOT_FOUND else 0)
        area = display.GetClientArea()
        return (max(1, min(int(width), int(area.width) - margin)),
                max(1, min(int(height), int(area.height) - margin)))
    except (AttributeError, RuntimeError, TypeError, wx.wxAssertionError):
        log.debug("Could not determine work area for dialog sizing", exc_info=True)
        return requested_size


class AccessibleDialog(wx.Dialog):
    """Dialog base that exposes descriptive names to Windows screen readers."""

    def __init__(self, parent, *args, **kwargs):
        requested_size = kwargs.get("size")
        try:
            width, height = requested_size
            if width > 0 and height > 0:
                kwargs["size"] = _fit_dialog_to_work_area(parent, requested_size)
        except (TypeError, ValueError):
            # Leave toolkit defaults and non-finite sizes to wx unchanged.
            pass
        super().__init__(parent, *args, **kwargs)

    def ShowModal(self):
        _ensure_accessible_names(self)
        _apply_app_theme(self)
        _bind_key_releases(self)
        _bind_ui_feedback(self)
        self.Bind(wx.EVT_CHAR_HOOK, self._handle_command_center_shortcut)
        return super().ShowModal()

    def _handle_command_center_shortcut(self, event):
        # The command center itself must not recursively open another copy.
        if type(self).__name__ == "CommandPaletteDialog":
            event.Skip()
            return
        shortcut = _event_shortcut(event)
        if not shortcut:
            event.Skip()
            return
        database = getattr(self, "database", None)
        parent = self.GetParent()
        while database is None and parent is not None:
            database = getattr(parent, "database", None)
            parent = parent.GetParent()
        if database is not None:
            matches = _board_shortcut_matches(database, "command_palette", shortcut)
        else:
            matches = shortcut == BOARD_SHORTCUT_DEFAULTS["command_palette"]
        if matches:
            _open_command_palette(self)
            return
        event.Skip()


class AccessibleFrame(wx.Frame):
    """Frame base that names controls and tracks key releases when shown."""

    def Show(self, show=True):
        if show:
            _ensure_accessible_names(self)
            _apply_app_theme(self)
            _bind_key_releases(self)
            _bind_ui_feedback(self)
        return super().Show(show)


def _safe_error_message(error: Exception) -> str:
    """Keep useful provider diagnostics without writing API credentials to logs."""
    message = str(error)
    message = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+", r"\1[redacted]", message)
    return re.sub(r"(?i)\b(?:nvapi-|sk-)[A-Za-z0-9_-]{10,}\b", "[redacted]", message)


def _maia3_executable(database):
    configured = (database.get_setting("ml.maia3.executable", "") or "").strip()
    return configured or (str(bundled_maia3_path()) if bundled_maia3_path() else "")

BOARD_SHORTCUT_DEFAULTS = {
    "previous": "shift+a", "next": "shift+d", "first": "ctrl+home", "last": "ctrl+end",
    "command_palette": "ctrl+k",
    "analyze": "a", "best": "b", "evaluation": "e", "candidates": "c", "legal": "l",
    "position": "p", "opening": "o", "status": "g", "coach": "q", "flip": "r",
    "variations": "v", "previous_branch": "shift+left", "next_branch": "shift+right",
    "play_best": "shift+b", "last_move": "shift+l", "undo": "u", "new_game": "n", "save_game": "s",
    "review_commentary": "shift+c", "voice_move": "shift+v",
    "annotate": "ctrl+shift+n", "study_tools": "ctrl+shift+l",
    "tree": "t",
    "intelligence": "alt+i", "maia_predict": "alt+m", "maia_auto": "ctrl+alt+m",
    "player_predict": "ctrl+shift+p", "player_train": "ctrl+alt+p",
    "auto_learn": "ctrl+alt+l", "player_progress": "alt+u",
    "training_plan": "alt+t", "targeted_exercises": "alt+x",
    "player_exercises": "alt+shift+x",
    "opponent_prep": "alt+o", "mistake_profile": "alt+e",
}

BOARD_ML_SHORTCUTS = (
    "intelligence", "maia_predict", "maia_auto", "player_predict", "player_train",
    "auto_learn", "player_progress", "training_plan", "targeted_exercises",
    "player_exercises", "opponent_prep", "mistake_profile",
)


def _board_ml_context(owner):
    """Resolve the current board, player-to-move, database, and reporter for ML shortcuts."""
    database = getattr(owner, "database", None)
    live_frame = getattr(owner, "_live_frame", None)
    if database is None and live_frame is not None:
        database = getattr(live_frame, "database", None)
    if database is None:
        return None
    board = None
    game = getattr(owner, "_game", None)
    player = None
    if hasattr(owner, "_current_node"):
        board = owner._current_node.board()
        if game:
            player = game.get("white") if board.turn else game.get("black")
    elif hasattr(owner, "board_state"):
        board = owner.board_state.copy(stack=True)
        if board.turn != getattr(owner, "human_color", board.turn):
            player = getattr(owner, "opponent_name", None)
        else:
            player = database.get_setting("lichess.username", "") or None
    elif live_frame is not None:
        snapshot = getattr(live_frame, "_live_game_snapshot", None) or {}
        game = game or snapshot or None
        fen = snapshot.get("fen")
        if fen:
            try:
                board = chess.Board(fen)
                player = snapshot.get("white") if board.turn else snapshot.get("black")
                pgn_game = chess.pgn.read_game(StringIO(snapshot.get("pgn") or ""))
                if pgn_game is not None:
                    historical_board = pgn_game.end().board()
                    if historical_board.fen() == fen:
                        board = historical_board
            except ValueError:
                board = None
    elif hasattr(owner, "position") and isinstance(owner.position, chess.Board):
        board = owner.position.copy(stack=True)
    if board is None:
        return None
    reporter = getattr(owner, "_speak_gesture_text", None) or getattr(owner, "_announce", None)
    if not callable(reporter) and live_frame is not None:
        reporter = getattr(live_frame, "announce_to_screen_reader", None)
    return database, board, game, player, reporter


def _board_ml_report(owner, text, *, fen=None):
    """Put board intelligence results beside the board and announce them without stealing focus."""
    if owner is None:
        return
    try:
        if hasattr(owner, "IsBeingDeleted") and owner.IsBeingDeleted():
            return
    except RuntimeError:
        # wx.CallAfter may run after a game window's native wrapper was destroyed.
        return
    context = _board_ml_context(owner)
    if fen is not None and context is not None and context[1].fen() != fen:
        return
    for name in ("current_engine_output", "engine_output", "live_analysis_output"):
        output = getattr(owner, name, None)
        if output is not None and hasattr(output, "ChangeValue"):
            output.ChangeValue(str(text))
            if name == "current_engine_output" and hasattr(owner, "analysis_tabs"):
                owner.analysis_tabs.SetSelection(1)
            break
    else:
        live_status = getattr(owner, "_live_status", None)
        if live_status is not None:
            if hasattr(live_status, "ChangeValue"):
                live_status.ChangeValue(str(text))
            else:
                live_status.SetLabel(str(text))
    reporter = context[4] if context else None
    if reporter:
        reporter(str(text))


def _request_board_maia(owner, *, board=None):
    context = _board_ml_context(owner)
    if context is None:
        return
    database, current_board, _game, _player, _reporter = context
    board = board or current_board
    lock = getattr(owner, "_board_maia_lock", None)
    if lock is None:
        lock = owner._board_maia_lock = threading.Lock()
    with lock:
        if getattr(owner, "_board_maia_busy", False):
            owner._board_maia_pending = board.copy(stack=True)
            return
    path = _maia3_executable(database)
    model = database.get_setting("ml.maia3.model", "maia3-5m") or "maia3-5m"
    try:
        elo = int(database.get_setting("ml.maia3.elo", "1500"))
    except ValueError:
        elo = 1500
    if not path:
        _board_ml_report(owner, "Maia-3 is not configured. Use Alt+I to set its UCI executable and model, then press Alt+M.")
        return
    with lock:
        owner._board_maia_busy = True
        owner._board_maia_pending = None
        owner._board_maia_close_requested = False

    def work(initial_board):
        current = initial_board
        while current is not None:
            current_fen = current.fen()
            try:
                config_key = (path, model, elo)
                predictor = getattr(owner, "_board_ml_predictor", None)
                if getattr(owner, "_board_ml_predictor_key", None) != config_key:
                    if predictor is not None:
                        predictor.close()
                    predictor = Maia3Predictor(path, model=model, elo=elo)
                    owner._board_ml_predictor = predictor
                    owner._board_ml_predictor_key = config_key
                predictions = predictor.predict(current, count=5)
                lines = [f"Maia-3 human-move predictions for {'White' if current.turn else 'Black'} to move:"]
                lines.extend(f"{int(item['rank'])}. {_spoken_move(database, item['san'])}" for item in predictions)
                if not predictions:
                    lines.append("Maia-3 returned no legal move predictions.")
                result = ("\n".join(lines), None)
            except Exception as exc:  # noqa: BLE001 - UCI engine and model-loader exceptions vary.
                log.warning("Board Maia prediction failed (%s)", type(exc).__name__)
                result = (f"Maia-3 prediction failed: {exc}", str(exc))
                predictor = getattr(owner, "_board_ml_predictor", None)
                if predictor is not None:
                    predictor.close()
                    owner._board_ml_predictor = None
                    owner._board_ml_predictor_key = None
            wx.CallAfter(_board_ml_report, owner, result[0], fen=current_fen)
            with lock:
                current = getattr(owner, "_board_maia_pending", None)
                owner._board_maia_pending = None
                closing = (getattr(owner, "_board_maia_close_requested", False)
                           or getattr(owner, "_closing", False))
                if closing:
                    owner._board_maia_busy = False
                    predictor = getattr(owner, "_board_ml_predictor", None)
                    owner._board_ml_predictor = None
                    owner._board_ml_predictor_key = None
                    if predictor is not None:
                        predictor.close()
                    return
                if current is None:
                    owner._board_maia_busy = False
                    return

    threading.Thread(target=work, args=(board.copy(stack=True),),
                     name="board-maia-prediction", daemon=True).start()


def _close_board_ml_predictor(owner):
    """Stop the persistent board predictor away from the GUI thread."""
    lock = getattr(owner, "_board_maia_lock", None)
    if lock is None:
        predictor = getattr(owner, "_board_ml_predictor", None)
        owner._board_ml_predictor = None
        if predictor is not None:
            threading.Thread(target=predictor.close, name="board-maia-shutdown", daemon=True).start()
        return
    with lock:
        owner._board_maia_close_requested = True
        if getattr(owner, "_board_maia_busy", False):
            return
        predictor = getattr(owner, "_board_ml_predictor", None)
        owner._board_ml_predictor = None
        owner._board_ml_predictor_key = None
    if predictor is not None:
        threading.Thread(target=predictor.close, name="board-maia-shutdown", daemon=True).start()


def _board_ml_action(owner, action):
    context = _board_ml_context(owner)
    if context is None:
        return False
    database, board, game, player, _reporter = context
    fen = board.fen()
    if action == "intelligence":
        dialog = ChessIntelligenceDialog(owner, database, game=game, fen=fen,
                                         position_board=board,
                                         position_ply=(max(0, owner.move_list.GetSelection())
                                                       if game and hasattr(owner, "move_list") else None))
        dialog.ShowModal()
        dialog.Destroy()
    elif action == "maia_predict":
        _request_board_maia(owner, board=board)
    elif action == "maia_auto":
        enabled = database.get_setting("ml.maia3.auto_prediction_enabled", "false").casefold() != "true"
        if enabled and not _maia3_executable(database):
            _board_ml_report(owner, "Configure the Maia-3 UCI executable first with Alt+I, then toggle automatic predictions on.")
            return True
        database.set_setting("ml.maia3.auto_prediction_enabled", str(enabled).lower())
        _board_ml_report(owner, "Automatic Maia-3 move predictions " + ("enabled." if enabled else "disabled."))
        if enabled:
            _request_board_maia(owner, board=board)
    elif action == "player_predict":
        if not player:
            _board_ml_report(owner, "No imported player matches the side to move. Open Chess intelligence with Alt+I to select a player.")
            return True
        model = database.get_player_style_model(player)
        if model is None:
            _board_ml_report(owner, f"No current player model for {player}. Train it with Ctrl+Alt+P after importing at least 50 usable games.")
            return True
        predictions = rank_human_moves(model, fen, limit=5)
        text = (f"{player}'s learned move preferences at this position (relative scores, not calibrated odds). "
                f"Model sample: {model['games']} games and {model['positions']} move decisions.\n")
        text += "\n".join(f"{item['rank']}. {item['san']} · {item['preference_percent']}%" for item in predictions)
        _board_ml_report(owner, text, fen=fen)
    elif action == "player_train":
        if not player:
            _board_ml_report(owner, "No imported player matches the side to move; a player model cannot be trained from this board.")
            return True
        if getattr(owner, "_board_style_training", False):
            _board_ml_report(owner, f"Training for {player} is already running.")
            return True
        owner._board_style_training = True
        _board_ml_report(owner, f"Training {player}'s local move-preference model in the background…")

        def train():
            try:
                signature = database.player_style_signature(player)
                model = train_player_style(database.iter_player_style_games(player))
                database.save_player_style_model(player, model, expected_signature=signature)
                result = ((f"Player model ready for {player}: {model['games']} games, "
                           f"{model['positions']} move positions."), None)
            except Exception as exc:
                result = (f"Player model training failed: {exc}", str(exc))
                log.exception("Board shortcut player model training failed for %s", player)
            wx.CallAfter(_finish_board_style_training, owner, result)

        threading.Thread(target=train, name="board-player-style-training", daemon=True).start()
    elif action == "player_exercises":
        if not player:
            _board_ml_report(owner, "No imported player matches the side to move. Open Chess intelligence with Alt+I to choose a player.")
            return True
        dialog = TrainingWorkspaceDialog(owner, database, player=player)
        dialog.ShowModal()
        dialog.Destroy()
    elif action == "auto_learn":
        enabled = database.get_setting("ml.player.auto_learn", "true").casefold() != "true"
        database.set_setting("ml.player.auto_learn", str(enabled).lower())
        _board_ml_report(owner, "Automatic player-model updates " + ("enabled." if enabled else "disabled."))
        if enabled:
            _queue_auto_learning_from_owner(owner)
    elif action in {"training_plan", "targeted_exercises", "opponent_prep", "mistake_profile", "player_progress"}:
        if not player:
            _board_ml_report(owner, "No imported player matches the side to move. Open Chess intelligence with Alt+I for player selection.")
            return True
        if action == "player_progress":
            report = database.player_progress_trend_report(player)
        elif action == "opponent_prep":
            report = database.opponent_preparation_summary(player, limit=5000)
        elif action == "targeted_exercises":
            count = database.generate_training_exercises_from_reviews(player=player, limit=100)
            report = (f"Created {count} targeted exercise(s) from {player}'s reviewed critical moves. "
                      f"Press Alt+Shift+X to practice exercises where {player} is to move."
                      if count else
                      f"No new targeted exercises created for {player}. Review some of this player's games first; "
                      "existing exercise positions are preserved. Press Alt+Shift+X to practice saved exercises.")
        else:
            profile = database.get_player_review_profile(player)
            if action == "mistake_profile":
                counts = profile["classifications"]
                report = (f"{player}: {profile['positions_reviewed']} reviewed positions. " + "; ".join(
                    f"{label}: {count}" for label, count in counts.items())
                    if profile["positions_reviewed"] else
                    f"No saved Stockfish reviews for {player}. Analyze imported games to create this report.")
            else:
                report = (f"Training plan for {player}: {profile['positions_reviewed']} reviewed positions. "
                          + "; ".join(f"{label}: {count}" for label, count in profile["classifications"].items())
                          if profile["positions_reviewed"] else
                          f"No saved Stockfish reviews for {player}. Analyze imported games to build a training plan.")
        _board_ml_report(owner, report, fen=fen)
    return True


def _board_ml_palette_commands(owner, *, require_monitor=False, monitor_active=True):
    """Expose the board's local-intelligence actions with their real readiness state."""
    context = _board_ml_context(owner)
    database = context[0] if context else None
    _board, _game, player = context[1:4] if context else (None, None, None)
    has_board = context is not None
    player_ready = bool(player)
    try:
        model_ready = bool(player_ready and database.get_player_style_model(player))
    except (AttributeError, RuntimeError, sqlite3.Error):
        model_ready = False
    try:
        training_game_count = (database.player_style_training_game_count(player)
                               if player_ready else 0)
    except (AttributeError, RuntimeError, sqlite3.Error):
        training_game_count = 0
    try:
        maia_path = _maia3_executable(database) if database is not None else ""
        maia_ready = bool(maia_path and Path(maia_path).is_file())
    except (AttributeError, OSError, TypeError, ValueError):
        maia_ready = False
    maia_auto = bool(database and database.get_setting(
        "ml.maia3.auto_prediction_enabled", "false").casefold() == "true")
    auto_learn = bool(database and database.get_setting(
        "ml.player.auto_learn", "true").casefold() == "true")
    training = bool(getattr(owner, "_board_style_training", False))

    specs = {
        "maia_predict": ("Predict human-like moves with Maia-3", maia_ready,
                         "Run Maia-3's local human-move predictor.",
                         "Configure an existing Maia-3 UCI executable in Settings → On-device intelligence."),
        "maia_auto": (("Turn automatic Maia-3 predictions off" if maia_auto
                       else "Turn automatic Maia-3 predictions on"), maia_ready or maia_auto,
                      "Automatically refresh Maia-3 human-move predictions after board changes.",
                      "Configure an existing Maia-3 UCI executable in Settings → On-device intelligence."),
        "player_predict": ("Predict this player's move", model_ready,
                           "Rank legal moves using the trained local model for the player to move.",
                           (f"Train a model for {player} first with Ctrl+Alt+P." if player_ready
                            else "No player is identified for the side to move in this game.")),
        "player_train": ("Train or update this player's model",
                         player_ready and training_game_count >= MIN_GAMES_FOR_STYLE_MODEL and not training,
                         (f"Build the local style model for {player} from imported games in the background. "
                          f"{training_game_count} games with moves are available; the learner needs "
                          f"at least {MIN_GAMES_FOR_STYLE_MODEL} usable games."),
                         (f"Model training for {player} is already running." if training
                          else ("No player is identified for the side to move in this game." if not player_ready
                                else f"Import at least {MIN_GAMES_FOR_STYLE_MODEL - training_game_count} more "
                                     f"game(s) with moves for {player}. The learner needs "
                                     f"{MIN_GAMES_FOR_STYLE_MODEL} usable games."))),
        "auto_learn": (("Turn automatic player learning off" if auto_learn
                        else "Turn automatic player learning on"), has_board,
                       "Update trained player models when matching games are imported.",
                       "A current board and database are required."),
        "player_progress": ("Read this player's progress trend", player_ready,
                            "Compare this player's recent reviewed games with their earlier baseline.",
                            "No player is identified for the side to move in this game."),
        "training_plan": ("Read this player's training plan", player_ready,
                          "Summarize themes from this player's saved Stockfish reviews.",
                          "No player is identified for the side to move in this game."),
        "targeted_exercises": ("Create this player's review exercises", player_ready,
                               "Create non-duplicate exercises from this player's reviewed critical positions.",
                               "No player is identified for the side to move in this game."),
        "player_exercises": ("Practice this player's saved exercises", player_ready,
                             "Open Training workspace filtered to exercises where this player is to move.",
                             "No player is identified for the side to move in this game."),
        "opponent_prep": ("Read preparation against this player", player_ready,
                          "Summarize this player's imported openings and game tendencies.",
                          "No player is identified for the side to move in this game."),
        "mistake_profile": ("Read this player's mistake profile", player_ready,
                            "Summarize this player's saved review classifications.",
                            "No player is identified for the side to move in this game."),
    }
    entries = []
    for action in BOARD_ML_SHORTCUTS:
        if action == "intelligence":
            continue  # The board already exposes its full intelligence workspace action.
        label, ready, description, unavailable_reason = specs[action]
        if require_monitor and not monitor_active:
            ready = False
            unavailable_reason = "Start the Lichess live monitor before using live-board intelligence actions."
        try:
            shortcut = _normalize_shortcut(database.get_setting(
                f"keyboard.board.{action}", BOARD_SHORTCUT_DEFAULTS[action]
            )) if database is not None else BOARD_SHORTCUT_DEFAULTS[action]
        except (AttributeError, TypeError, ValueError):
            shortcut = BOARD_SHORTCUT_DEFAULTS[action]
        if not has_board:
            description = f"{description} A verified board position and database are required."
        elif not ready:
            description = f"{description} {unavailable_reason}"
        entries.append(CommandPaletteEntry(
            "Live board" if require_monitor else "Current board", label,
            f"board:ml:{action}", "Chess intelligence",
            description, lambda action=action: _board_ml_action(owner, action), True,
            enabled=bool(ready), shortcut=shortcut,
            keywords=f"maia player style learning opponent training review progress {action.replace('_', ' ')}",
        ))
    return entries


def _finish_board_style_training(owner, result):
    owner._board_style_training = False
    _board_ml_report(owner, result[0])


def _queue_auto_learning_from_owner(owner):
    """Find the main frame so a board shortcut can start the shared model worker."""
    current = owner
    visited = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        callback = getattr(current, "_queue_auto_player_learning", None)
        if callable(callback):
            callback()
            return
        try:
            current = current.GetParent()
        except (AttributeError, RuntimeError):
            current = None


def _maybe_auto_board_maia(owner):
    context = _board_ml_context(owner)
    if context and context[0].get_setting("ml.maia3.auto_prediction_enabled", "false").casefold() == "true":
        _request_board_maia(owner, board=context[1])

WINDOWS_SHORTCUT_DEFAULTS = {
    "open": "ctrl+alt+shift+c", "analyze": "ctrl+alt+shift+a",
    "best": "ctrl+alt+shift+m", "position": "ctrl+alt+shift+p",
    "evaluation": "ctrl+alt+shift+e", "opening": "ctrl+alt+shift+o",
    "status": "ctrl+alt+shift+g", "coach": "ctrl+alt+shift+q",
    "history": "ctrl+alt+shift+h", "voice_move": "ctrl+alt+shift+v",
    "commentary_toggle": "ctrl+alt+shift+j",
}
WINDOWS_SHORTCUT_LABELS = {
    "open": "Show Chess Assistant", "analyze": "Analyze selected position",
    "best": "Announce best move", "position": "Describe position",
    "evaluation": "Read evaluation", "opening": "Announce opening",
    "status": "Announce game status", "coach": "Ask AI coach",
    "history": "Open historical statistics", "voice_move": "Push to talk for a local move",
    "commentary_toggle": "Toggle live AI commentary",
}

SOUND_THEME_CHOICES = (
    ("Lichess Classic", "lichess"),
    ("Soft Wood", "soft_wood"),
    ("Bright Clicks", "bright_clicks"),
    ("Retro Arcade", "retro_arcade"),
)
_ACTIVE_SOUND_THEME = "lichess"
_SPEAK_LEGAL_MOVES_ON_FOCUS = False
_SOUND_THEME_FILES = {
    "lichess": {"Move": "Move.wav", "Capture": "Capture.wav", "Check": "Check.wav",
                "Victory": "Victory.wav", "Error": "Error.wav", "GenericNotify": "GenericNotify.wav"},
    "soft_wood": {"Move": "soft_wood_Move.wav", "Capture": "soft_wood_Capture.wav", "Check": "soft_wood_Check.wav",
                  "Victory": "soft_wood_Victory.wav", "Error": "soft_wood_Error.wav", "GenericNotify": "soft_wood_GenericNotify.wav"},
    "bright_clicks": {"Move": "bright_clicks_Move.wav", "Capture": "bright_clicks_Capture.wav", "Check": "bright_clicks_Check.wav",
                      "Victory": "bright_clicks_Victory.wav", "Error": "bright_clicks_Error.wav", "GenericNotify": "bright_clicks_GenericNotify.wav"},
    "retro_arcade": {"Move": "retro_arcade_Move.wav", "Capture": "retro_arcade_Capture.wav", "Check": "retro_arcade_Check.wav",
                     "Victory": "retro_arcade_Victory.wav", "Error": "retro_arcade_Error.wav", "GenericNotify": "retro_arcade_GenericNotify.wav"},
}


def _sound_file(name: str) -> Path:
    theme = _SOUND_THEME_FILES.get(_ACTIVE_SOUND_THEME, _SOUND_THEME_FILES["lichess"])
    return Path(__file__).parent / "assets" / "sounds" / theme.get(name, "GenericNotify.wav")


def _play_chess_move_sound(board: chess.Board, move: chess.Move, was_capture: bool) -> None:
    """Play an asynchronously loaded Lichess SFX on Windows."""
    if board.is_checkmate():
        name = "Victory"
    elif board.is_check():
        name = "Check"
    elif was_capture:
        name = "Capture"
    else:
        name = "Move"
    path = _sound_file(name)
    try:
        import winsound

        winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
    except (ImportError, OSError, RuntimeError):
        log.debug("Could not play chess move sound %s", path, exc_info=True)


def _play_ui_sound(name: str) -> None:
    """Play short packaged UI feedback asynchronously."""
    path = _sound_file(name)
    try:
        import winsound
        winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
    except (ImportError, OSError, RuntimeError):
        log.debug("Could not play UI sound %s", path, exc_info=True)


def _bind_ui_feedback(window):
    def on_button(event):
        parent = event.GetEventObject()
        while parent is not None:
            if parent.__class__.__name__ == "ChessBoardPanel":
                break
            parent = parent.GetParent() if hasattr(parent, "GetParent") else None
        else:
            _play_ui_sound("GenericNotify")
        event.Skip()

    window.Bind(wx.EVT_BUTTON, on_button)


def _show_board_shortcuts(parent, database, announce=None):
    target = parent
    while target is not None and not callable(getattr(target, "_show_settings_center", None)):
        target = target.GetParent() if callable(getattr(target, "GetParent", None)) else None
    if target is not None:
        target._show_settings_center(None, "General & access")
        return
    # Keep this helper usable for detached boards in focused component tests;
    # every user-facing app board has a main window and takes the unified route.
    dialog = BoardShortcutsDialog(parent, database)
    try:
        if dialog.ShowModal() == wx.ID_OK:
            dialog.save(database)
            if announce:
                announce("Shared board keyboard shortcuts saved.")
    except ValueError as exc:
        wx.MessageBox(str(exc), "Invalid board shortcuts", wx.OK | wx.ICON_ERROR, parent)
    finally:
        dialog.Destroy()


def _normalize_shortcut(value: str) -> str:
    """Validate and normalize one keyboard shortcut for the replay board."""
    parts = [part.strip().casefold() for part in value.split("+") if part.strip()]
    modifiers = [part for part in parts if part in {"ctrl", "shift", "alt"}]
    keys = [part for part in parts if part not in {"ctrl", "shift", "alt"}]
    if len(keys) != 1 or len(modifiers) != len(set(modifiers)):
        raise ValueError("Use one key with optional Ctrl, Shift, and Alt modifiers.")
    key = keys[0]
    if not (len(key) == 1 and key.isalpha()) and key not in {
        "home", "end", "pageup", "pagedown", "left", "right", "up", "down",
        *(f"f{number}" for number in range(1, 13)),
    }:
        raise ValueError(f"Unsupported shortcut key: {key}.")
    if len(key) == 1:
        key = key.lower()
    return "+".join(sorted(modifiers, key=("ctrl", "alt", "shift").index) + [key])


def _event_shortcut(event) -> str:
    key_code = event.GetKeyCode()
    special = {
        wx.WXK_HOME: "home", wx.WXK_END: "end", wx.WXK_PAGEUP: "pageup",
        wx.WXK_PAGEDOWN: "pagedown", wx.WXK_LEFT: "left", wx.WXK_RIGHT: "right",
        wx.WXK_UP: "up", wx.WXK_DOWN: "down",
    }
    key = special.get(key_code)
    if key is None:
        if wx.WXK_F1 <= key_code <= wx.WXK_F12:
            key = f"f{key_code - wx.WXK_F1 + 1}"
        elif 0 <= key_code < 128 and chr(key_code).isalpha():
            key = chr(key_code).lower()
        elif ord("0") <= key_code <= ord("9"):
            key = chr(key_code)
        else:
            return ""
    modifiers = []
    if event.ControlDown():
        modifiers.append("ctrl")
    if event.AltDown():
        modifiers.append("alt")
    if event.ShiftDown():
        modifiers.append("shift")
    return "+".join(modifiers + [key])


def _practice_board_shortcut(dialog, event) -> bool:
    """Handle non-engine board commands in lessons and saved-puzzle practice."""
    shortcut = _event_shortcut(event)
    if hasattr(dialog, "lesson"):
        if shortcut == "shift+t":
            dialog._announce_lesson_task()
            return True
        if shortcut in {"h", "shift+h"}:
            dialog._announce_lesson_hint()
            return True
    elif hasattr(dialog, "solution_san") and shortcut in {"h", "shift+h"}:
        if shortcut == "h":
            dialog._give_puzzle_hint()
        else:
            dialog._reveal_puzzle_solution()
        return True
    if _board_shortcut_matches(dialog.database, "command_palette", shortcut):
        _open_command_palette(dialog)
        return True
    actions = ("legal", "position", "opening", "status", "coach", "flip", "last_move", "tree")
    for action in actions:
        binding = dialog.database.get_setting(
            f"keyboard.board.{action}", BOARD_SHORTCUT_DEFAULTS[action]
        )
        try:
            binding = _normalize_shortcut(binding)
        except (TypeError, ValueError):
            binding = BOARD_SHORTCUT_DEFAULTS[action]
        if shortcut != binding:
            continue

        board = dialog.position
        if action == "flip":
            dialog.board.flip()
            dialog._announce("Board orientation flipped." if dialog.board._flipped else "Board orientation reset.")
        elif action == "position":
            style = dialog.database.get_setting("chess.position_announcement_style", "full")
            dialog._announce(describe_position(board, style=style))
        elif action == "legal":
            moves = list(board.legal_moves)
            san = [board.san(move) for move in moves]
            dialog._announce("Legal moves: " + (", ".join(san) if san else "none; this position is terminal."))
        elif action == "opening":
            match = recognize_position(board.fen())
            dialog._announce(
                f"Opening: {match.name}, ECO {match.eco}." if match
                else "No opening match is available for this position."
            )
        elif action == "status":
            side = "White" if board.turn == chess.WHITE else "Black"
            if hasattr(dialog, "lesson"):
                detail = (f"Lesson {dialog.lesson['title']}. Move {min(dialog.line_index + 1, len(dialog.solution))} "
                          f"of {len(dialog.solution)}. " + ("Complete." if dialog.completed else "In progress."))
            elif hasattr(dialog, "finished"):
                detail = "Training exercise. " + ("Complete." if dialog.finished else "In progress.")
            else:
                detail = "Opening repertoire practice. " + ("Complete." if dialog.completed else "In progress.")
            dialog._announce(f"{detail} {side} to move.")
        elif action == "last_move":
            last_move = getattr(dialog, "_last_move_san", None)
            dialog._announce(f"Last move: {last_move}." if last_move else "Starting position; there is no last move.")
        elif action == "tree":
            _show_local_move_tree(dialog, dialog.database, board.fen())
        elif action == "coach":
            owner = dialog.GetParent()
            while owner and not callable(getattr(owner, "_ask_ai_about_live_position", None)):
                owner = owner.GetParent()
            if owner:
                owner._ask_ai_about_live_position(
                    {"fen": board.fen(), "player_color": board.turn, "status": "training position"}, board
                )
            else:
                dialog._announce("AI coach is not available from this practice board.")
        return True
    return False


def _board_shortcut_matches(database, action, shortcut):
    binding = database.get_setting(f"keyboard.board.{action}", BOARD_SHORTCUT_DEFAULTS[action])
    try:
        binding = _normalize_shortcut(binding)
    except (TypeError, ValueError):
        binding = BOARD_SHORTCUT_DEFAULTS[action]
    return shortcut == binding


def _report_command_center_error(owner, command, error):
    """Report palette failures accessibly without opening a nested error dialog."""
    message = f"Could not run {command.label}: {_safe_error_message(error)}"
    log.error("Command center action failed (%s): %s", command.label, _safe_error_message(error))
    frame = owner
    while frame is not None and not callable(getattr(frame, "_menu_command_catalog", None)):
        try:
            frame = frame.GetParent()
        except (AttributeError, RuntimeError):
            frame = None
    if frame is not None:
        try:
            status = getattr(frame, "status", None)
            if status is not None:
                status.SetLabel(message)
            announce = getattr(frame, "announce_to_screen_reader", None)
            if callable(announce):
                announce(message)
        except (AttributeError, RuntimeError):
            log.debug("Could not update command center error status", exc_info=True)
    return message


def _ai_coach_setup_state(database):
    """Return whether AI coach requests can run without exposing a saved secret."""
    if database is None:
        return False, "Open AI coach settings to configure a model and API key."
    if not (database.get_setting("ai.model", "") or "").strip():
        return False, "Set the AI model in Settings → AI coach."
    try:
        configured = bool(CredentialStore().get("openai_api_key"))
    except Exception:  # noqa: BLE001 - platform credential vaults can fail independently.
        log.debug("Could not read AI credential readiness", exc_info=True)
        configured = False
    if not configured:
        return False, "Save an API key in Settings → AI coach."
    return True, ""


def _collect_command_palette_entries(owner, command_target, coach_setup=None):
    """Build the complete app and current-workspace command center catalog."""
    commands = command_target._menu_command_catalog()
    commands.extend(_board_palette_commands(owner, coach_setup=coach_setup))
    commands.extend(_workflow_palette_commands(owner))
    if owner is command_target or getattr(owner, "_live_frame", None) is command_target:
        commands.extend(_main_window_palette_commands(command_target))
    commands.extend(_window_palette_commands(command_target, owner))
    commands.extend(_unlisted_button_palette_commands(owner, commands))
    commands.extend(_workspace_field_palette_commands(owner, commands))
    return commands


def _open_command_palette(owner):
    """Open the app command finder above the focused board and route results to the main frame."""
    command_target = owner
    while command_target and not callable(getattr(command_target, "_menu_command_catalog", None)):
        command_target = command_target.GetParent()
    if command_target is None:
        reporter = getattr(owner, "_announce", None) or getattr(owner, "_speak_gesture_text", None)
        if callable(reporter):
            reporter("The application command finder is not available from this board.")
        return

    coach_setup = None

    def collect_commands():
        nonlocal coach_setup
        if coach_setup is None:
            database = (getattr(owner, "database", None)
                        or getattr(getattr(owner, "_live_frame", None), "database", None)
                        or getattr(command_target, "database", None))
            coach_setup = _ai_coach_setup_state(database)
        return _collect_command_palette_entries(owner, command_target, coach_setup)

    commands = collect_commands()
    context_provider = lambda: _command_palette_context(owner, command_target)
    dialog = CommandPaletteDialog(owner, commands, context_provider=context_provider,
                                  command_provider=collect_commands)
    command = None
    if dialog.ShowModal() == wx.ID_OK:
        selected_command = getattr(dialog, "selected_command", None)
        if callable(selected_command):
            command = selected_command()
        else:
            selected_id = dialog.selected_command_id()
            for item in commands:
                if isinstance(item, CommandPaletteEntry):
                    if item.identifier == selected_id:
                        command = item
                        break
                elif item[2] == selected_id:
                    command = CommandPaletteEntry(
                        item[0], item[1], item[2], item[0].split(" / ", 1)[0],
                        f"Open {item[1]} from {item[0]}.",
                    )
                    break
    dialog.Destroy()
    if command is not None:
        try:
            if command.callback is not None:
                command.callback()
            elif isinstance(command.identifier, int):
                command_event = wx.CommandEvent(wx.wxEVT_MENU, command.identifier)
                if not command_target.GetEventHandler().ProcessEvent(command_event):
                    raise RuntimeError("The menu action is no longer available.")
        except Exception as exc:  # noqa: BLE001 - palette actions cross many UI workflows.
            _report_command_center_error(command_target, command, exc)


def _add_board_command_finder(parent, owner, sizer, *, border=4):
    """Put the all-actions command finder beside a board's other visible controls."""
    button = wx.Button(parent, label="Find actions (Ctrl+K)")
    button.SetName(
        "Open the command palette for application and current-board actions; keyboard shortcut Ctrl+K"
    )
    button.SetToolTip("Search application and current-board commands. Keyboard shortcut: Ctrl+K.")
    button.Bind(wx.EVT_BUTTON, lambda _event: _open_command_palette(owner))
    sizer.Add(button, 0, wx.ALL, border)
    return button


@dataclass(frozen=True)
class CommandPaletteEntry:
    path: str
    label: str
    identifier: object
    category: str
    description: str = ""
    callback: object = None
    keep_open: bool = False
    enabled: bool = True
    shortcut: str = ""
    keywords: str = ""


@dataclass(frozen=True)
class CommandPaletteOutput:
    """A read-only workspace value presented inside the command center."""

    title: str
    text: str


class StatusOutput(wx.TextCtrl):
    """A compact, wrapping, read-only status area that tolerates long errors."""

    def __init__(self, parent, label=""):
        super().__init__(parent, value=str(label), style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.SetName("Status")
        self.SetMinSize((-1, 54))

    def SetLabel(self, label):
        self.ChangeValue(str(label or ""))
        self.SetInsertionPoint(0)

    def GetLabel(self):
        return self.GetValue()


def _board_palette_commands(owner, *, coach_setup=None):
    """Expose actions implemented by the currently open board in Ctrl+K."""
    entries = []
    action_specs = (
        ("Analyze this position", "_analyze_position", (None,), "Start or refresh Stockfish analysis for the board position."),
        ("Speak best move", "_gesture_announce_best_move", (None,), "Announce the best known legal move and evaluation."),
        ("Speak candidate moves", "_gesture_announce_candidates", (None,), "Announce up to three candidate moves and numeric scores."),
        ("Speak evaluation", "_gesture_announce_evaluation", (None,), "Announce the current numeric evaluation."),
        ("Describe position", "_gesture_announce_position", (None,), "Read piece placement and side to move."),
        ("Read last move", "_announce_last_move", (), "Announce the most recent move on this board."),
        ("Speak opening", "_gesture_announce_opening", (None,), "Identify the current opening when it matches the local opening table."),
        ("Ask AI coach", "_ask_coach", (None,), "Ask the configured AI coach about the current position."),
        ("Play best move", "_play_best_move", (None,), "Play Stockfish's best move on editable local boards."),
        ("Flip board", "_flip_board", (), "Reverse the board orientation."),
        ("Toggle AI commentary", "_toggle_review_commentary", (None,), "Enable or disable commentary for this board."),
        ("Open Chess intelligence here", "_show_chess_intelligence", (None,), "Open player-style and Maia tools for this position."),
        ("Save position as training exercise", "_save_training_position", (None,), "Create a reusable training exercise from this position."),
        ("Save opening line", "_save_repertoire_line", (None,), "Save the current game line to your opening repertoire."),
        ("Annotate position", "_annotate_position", (None,), "Add a PGN comment, arrow, or square annotation."),
        ("Open study tools at this position", "_open_study_tools", (None,), "Open puzzles, Masters Explorer, and books with this FEN."),
        ("Save coach note or goal", "_add_position_journal_entry", (None,), "Attach a personal study note or goal to this position."),
        ("Search library for this position", "_search_current_position", (None,), "Find imported games that reached this position."),
        ("Browse game variations", "_browse_pgn_variations", (None,), "Choose an alternate PGN branch for review."),
        ("Read saved engine analysis", "_show_saved_analysis", (None,), "Read stored Stockfish evaluations for this game."),
        ("List legal moves", "_show_legal_moves", (None,), "List all legal moves from the current position."),
        ("Return to original game line", "_show_original_mainline", (None,), "Return from a variation to the PGN main line."),
        ("Analyze the full game", "_analyze_whole_game", (None,), "Start or refresh the full-game Stockfish review."),
        ("Create combined game report", "_create_game_report", (None,), "Build a detailed post-game report grounded in Stockfish review and AI coaching."),
        ("Read saved coaching history", "_show_coaching_history", (None,), "Read AI coaching sessions saved for this game."),
        ("Close current board", "_close_dialog", (None,), "Close the current saved-game board."),
        ("Read saved full-game review", "_show_game_review", (None,), "Read the saved move-by-move game review in the board output."),
        ("Start live analysis", "_start_live_analysis", (None,), "Continuously analyze the selected review position."),
        ("Stop live analysis", "_stop_live_analysis", (None,), "Stop continuous analysis of the selected position."),
        ("Cancel full-game analysis", "_cancel_whole_game_analysis", (None,), "Stop the running whole-game analysis."),
        ("Undo local move", "_undo", (None,), "Undo the last move in an editable local game."),
        ("Start a new local game", "_new_game", (None,), "Start another game against the configured engine."),
        ("Load FEN or PGN into Board Editor", "_load_position_into_editor", (None,),
         "Replace the current editor position with a pasted FEN or one PGN game."),
        ("Save local game", "_save_game", (None,), "Save the current local game to the game library."),
        ("Start or stop voice move", "_toggle_voice_move_listening", (None,), "Use push-to-talk to enter a legal move by voice."),
        ("Close local engine game", "_close", (None,), "Close the local game board."),
        ("Fetch Lichess puzzle", "_fetch_puzzle", (None,), "Fetch the entered puzzle, daily puzzle, or a fresh next puzzle and save it to training."),
        ("Practice current puzzle", "_practice_puzzle", (None,), "Open the loaded puzzle on the accessible practice board."),
        ("Give puzzle hint", "_give_hint", (None,), "Read a progressive hint for the loaded puzzle."),
        ("Hint on practice board", "_give_puzzle_hint", (), "Read a progressive hint without leaving the puzzle board. Shortcut: H."),
        ("Show puzzle solution", "_reveal_puzzle_solution", (), "Show the complete solution line and mark its first move on this board. Shortcut: Shift+H."),
        ("Look up Masters and library games", "_lookup_masters", (None,), "Compare the entered position with Masters and your imported games."),
        ("Open selected Masters game", "_open_masters_move", (None,), "Open the selected Masters database game for review."),
        ("Open selected local game", "_open_local_move", (None,), "Open the selected imported game for review."),
        ("Open chess book", "_open_book", (None,), "Choose a local EPUB, text, HTML, or PGN chess book."),
        ("Open selected book position", "_open_book_position", (None,), "Open the selected parsed book position on a chessboard."),
        ("Review selected book line", "_review_book_line", (None,), "Review the selected book line and its variations."),
        ("Practice selected book line", "_practice_book_line", (None,), "Practice the selected line on the accessible board."),
        ("Bookmark current study position", "_bookmark_fen", (None,), "Save the current FEN as a study bookmark."),
        ("Read saved study bookmarks", "_read_bookmarks", (None,), "Load and read saved FEN bookmarks."),
        ("Open selected study bookmark", "_open_bookmark", (None,), "Open the selected saved position on a chessboard."),
        ("Close Study tools", "_request_close", (None,), "Close the Study tools workspace."),
    )
    shortcut_database = getattr(owner, "database", None)
    if shortcut_database is None:
        shortcut_database = getattr(getattr(owner, "_live_frame", None), "database", None)
    # The local engine board has a different analysis pipeline from saved-game
    # review boards. Route palette commands through that pipeline explicitly.
    request_play_analysis = getattr(owner, "_request_play_analysis", None)
    if callable(request_play_analysis):
        for label, action, description in (
            ("Analyze this position", "analysis", "Run Stockfish analysis for the current local-game position."),
            ("Speak best move", "best", "Calculate and announce the best move for this position."),
            ("Speak candidate moves", "candidates", "Calculate and announce candidate moves and scores."),
            ("Speak evaluation", "evaluation", "Calculate and announce the current numeric evaluation."),
            ("Play best move", "best_play", "Play Stockfish's best move when it is your turn."),
        ):
            shortcut_action = {"analysis": "analyze", "best_play": "play_best"}.get(action, action)
            try:
                shortcut = _normalize_shortcut(shortcut_database.get_setting(
                    f"keyboard.board.{shortcut_action}", BOARD_SHORTCUT_DEFAULTS[shortcut_action]
                )) if shortcut_database is not None else ""
            except (TypeError, ValueError, KeyError):
                shortcut = BOARD_SHORTCUT_DEFAULTS.get(shortcut_action, "")
            entries.append(CommandPaletteEntry(
                "Current board", label, f"board:play-analysis:{action}", "Board and analysis",
                description, lambda action=action: request_play_analysis(action), True,
                shortcut=shortcut,
            ))
    added = set()
    board_shortcut_actions = {
        "_analyze_position": "analyze", "_gesture_announce_best_move": "best",
        "_gesture_announce_candidates": "candidates", "_gesture_announce_evaluation": "evaluation",
        "_gesture_announce_position": "position", "_announce_last_move": "last_move",
        "_gesture_announce_opening": "opening", "_ask_coach": "coach",
        "_play_best_move": "play_best", "_flip_board": "flip",
        "_toggle_review_commentary": "review_commentary",
        "_show_chess_intelligence": "intelligence", "_annotate_position": "annotate",
        "_open_study_tools": "study_tools", "_browse_pgn_variations": "variations",
        "_undo": "undo", "_new_game": "new_game", "_save_game": "save_game",
    }
    board_search_keywords = {
        "_analyze_position": "stockfish engine start refresh current fen",
        "_gesture_announce_best_move": "bestmove top engine line choice",
        "_gesture_announce_candidates": "multipv lines alternatives",
        "_gesture_announce_evaluation": "eval score centipawns numeric value",
        "_gesture_announce_position": "fen board pieces squares placement",
        "_announce_last_move": "previous move san notation",
        "_gesture_announce_opening": "eco opening name",
        "_ask_coach": "ai explain coach commentary",
        "_play_best_move": "bestmove engine autoplay make move",
        "_flip_board": "orient rotate reverse",
        "_toggle_review_commentary": "ai narration speech",
        "_annotate_position": "arrows colored squares pgn comment mark",
        "_open_study_tools": "puzzles lichess masters book",
        "_browse_pgn_variations": "branches lines alternatives",
    }
    action_buttons = {
        "_analyze_position": "analyze_button",
        "_ask_coach": "coach_button",
        "_analyze_whole_game": "whole_game_button",
        "_show_game_review": "game_review_button",
        "_browse_pgn_variations": "variation_browser_button",
        "_practice_puzzle": "practice_puzzle_button",
        "_review_book_line": "review_book_line_button",
        "_practice_book_line": "practice_book_line_button",
        "_open_bookmark": "open_bookmark_button",
    }
    for label, method_name, args, description in action_specs:
        method = getattr(owner, method_name, None)
        if method_name in added or not callable(method):
            continue
        added.add(method_name)
        if method_name in {"_toggle_review_commentary", "_toggle_commentary_shortcut"}:
            control = getattr(owner, "review_commentary", None) or getattr(owner, "commentary_toggle", None)
            if callable(getattr(control, "GetValue", None)):
                label = "Turn AI commentary off" if control.GetValue() else "Turn AI commentary on"

        enabled = True
        if method_name == "_analyze_position":
            enabled = bool(shortcut_database and _analysis_engine_configured(shortcut_database))
            if hasattr(owner, "_live_analysis_cancel"):
                enabled = enabled and owner._live_analysis_cancel is None and owner.analyze_button.IsEnabled()
        elif method_name == "_analyze_whole_game":
            enabled = bool(shortcut_database and _analysis_engine_configured(shortcut_database))
            if hasattr(owner, "_game_analysis_cancel"):
                enabled = enabled and owner._game_analysis_cancel is None and owner.whole_game_button.IsEnabled()
        elif method_name == "_show_game_review" and shortcut_database is not None:
            game = getattr(owner, "_game", None)
            if isinstance(game, dict) and game.get("id"):
                try:
                    enabled = bool(shortcut_database.get_game_review(game["id"]))
                except (AttributeError, KeyError, RuntimeError, sqlite3.Error):
                    enabled = False
        elif method_name == "_create_game_report":
            enabled = bool(shortcut_database and _analysis_engine_configured(shortcut_database))
            if hasattr(owner, "_game_analysis_cancel"):
                enabled = enabled and owner._game_analysis_cancel is None
        elif method_name == "_ask_coach":
            configured, setup_message = coach_setup or _ai_coach_setup_state(shortcut_database)
            enabled = configured
            if not configured:
                description = f"{description} {setup_message}"
        elif method_name == "_show_coaching_history" and shortcut_database is not None:
            game = getattr(owner, "_game", None)
            if isinstance(game, dict) and game.get("id"):
                try:
                    enabled = bool(shortcut_database.get_coaching_sessions(game["id"]))
                except (AttributeError, KeyError, RuntimeError, sqlite3.Error):
                    enabled = False
        elif method_name == "_load_position_into_editor":
            enabled = bool(getattr(owner, "_position_editor_mode", False))
        elif method_name == "_request_close":
            enabled = not bool(getattr(owner, "_busy", False))
        elif method_name == "_cancel_whole_game_analysis":
            enabled = getattr(owner, "_game_analysis_cancel", None) is not None
        elif method_name == "_practice_puzzle":
            enabled = bool(getattr(owner, "_active_training_id", None))
        elif method_name == "_give_hint":
            enabled = getattr(owner, "_active_puzzle", None) is not None
        elif method_name == "_open_masters_move":
            result = getattr(owner, "_masters_result", None) or {}
            enabled = bool(result.get("moves"))
        elif method_name == "_open_local_move":
            result = getattr(owner, "_masters_result", None) or {}
            enabled = bool(result.get("local_moves"))
        elif method_name == "_open_book_position":
            enabled = bool(getattr(owner, "_position_fens", None))
        elif method_name in {"_review_book_line", "_practice_book_line"}:
            button_name = "review_book_line_button" if method_name == "_review_book_line" else "practice_book_line_button"
            button = getattr(owner, button_name, None)
            enabled = bool(button and button.IsEnabled())
        elif method_name == "_open_bookmark":
            enabled = bool(getattr(owner, "_saved_bookmarks", None))
        elif method_name == "_bookmark_fen":
            fen_control = getattr(owner, "fen", None)
            if callable(getattr(fen_control, "GetValue", None)):
                try:
                    candidate = chess.Board(fen_control.GetValue().strip())
                    enabled = candidate.is_valid()
                except (AttributeError, RuntimeError, ValueError, TypeError):
                    enabled = False
        elif method_name in {"_start_live_analysis", "_stop_live_analysis"}:
            running = getattr(owner, "_live_analysis_cancel", None) is not None
            enabled = running if method_name == "_stop_live_analysis" else not running
            if method_name == "_start_live_analysis" and hasattr(owner, "live_analysis_button"):
                enabled = (enabled and bool(shortcut_database and _analysis_engine_configured(shortcut_database))
                           and owner.live_analysis_button.IsEnabled()
                           and owner.whole_game_button.IsEnabled())
        action_button = getattr(owner, action_buttons.get(method_name, ""), None)
        if action_button is not None:
            try:
                enabled = enabled and action_button.IsEnabled()
            except (AttributeError, RuntimeError, wx.wxAssertionError):
                enabled = False

        def run(action=method, action_args=args):
            if not owner.IsBeingDeleted():
                return action(*action_args)
            return None

        shortcut = ""
        if method_name == "_give_puzzle_hint":
            shortcut = "h"
        elif method_name == "_reveal_puzzle_solution":
            shortcut = "shift+h"
        shortcut_action = board_shortcut_actions.get(method_name)
        if shortcut_action and shortcut_database is not None:
            configured = shortcut_database.get_setting(
                f"keyboard.board.{shortcut_action}", BOARD_SHORTCUT_DEFAULTS[shortcut_action]
            )
            try:
                shortcut = _normalize_shortcut(configured)
            except (TypeError, ValueError):
                shortcut = BOARD_SHORTCUT_DEFAULTS[shortcut_action]
        closes_current_workspace = method_name in {
            "_close_dialog", "_close", "_request_close",
        }
        entries.append(CommandPaletteEntry(
            "Current board", label, f"board:{method_name}", "Board and analysis",
            description, run, not closes_current_workspace, enabled=enabled, shortcut=shortcut,
            keywords=board_search_keywords.get(method_name, ""),
        ))
    go_method = getattr(owner, "_go", None)
    move_list = getattr(owner, "move_list", None)
    positions = getattr(owner, "_positions", None)
    if callable(go_method) and move_list is not None and positions:
        try:
            current = max(0, move_list.GetSelection())
        except (AttributeError, RuntimeError):
            current = 0
        for label, target in (("First position", 0), ("Previous position", max(0, current - 1)),
                              ("Next position", min(len(positions) - 1, current + 1)),
                              ("Last position", len(positions) - 1)):
            entries.append(CommandPaletteEntry(
                "Current board", label, f"board:navigate:{label.casefold()}", "Board and navigation",
                f"Move the review board to the {label.casefold()} in this game.",
                lambda target=target: go_method(target), True,
            ))
    live_interval = getattr(owner, "live_interval", None)
    save_interval = getattr(owner, "_save_live_interval", None)
    if live_interval is not None and callable(save_interval):
        for index, seconds in enumerate((0.5, 1.0, 2.0)):
            def select_interval(index=index):
                live_interval.SetSelection(index)
                save_interval(None)
            interval_label = f"{seconds:g} second" + ("" if seconds == 1 else "s")
            entries.append(CommandPaletteEntry(
                "Current board", f"Set live analysis interval to {interval_label}",
                f"board:live-interval:{seconds:g}", "Board and analysis",
                "Change how often live Stockfish results refresh.", select_interval, True,
            ))
    practice_position = getattr(owner, "position", None)
    reporter = getattr(owner, "_announce", None)
    database = getattr(owner, "database", None)
    if isinstance(practice_position, chess.Board) and callable(reporter) and database is not None:
        def announce_practice_position():
            position = owner.position
            style = database.get_setting("chess.position_announcement_style", "full")
            reporter(describe_position(position, style=style))

        def announce_legal_moves():
            position = owner.position
            san = [position.san(move) for move in position.legal_moves]
            reporter("Legal moves: " + (", ".join(san) if san else "none; this position is terminal."))

        def announce_practice_status():
            position = owner.position
            turn = "White" if position.turn == chess.WHITE else "Black"
            if hasattr(owner, "lesson"):
                detail = f"Lesson {owner.lesson['title']}. "
                detail += f"Move {min(owner.line_index + 1, len(owner.solution))} of {len(owner.solution)}. "
                detail += "Complete." if owner.completed else "In progress."
            else:
                detail = "Training exercise. " + ("Complete." if getattr(owner, "finished", False) else "In progress.")
            reporter(f"{detail} {turn} to move.")

        for label, action, description in (
            ("Describe position", announce_practice_position, "Read the pieces, side to move, and board placement."),
            ("List legal moves", announce_legal_moves, "List the current position's legal moves."),
            ("Read board status", announce_practice_status, "Read lesson or exercise progress and side to move."),
            ("Read local move tree", lambda: _show_local_move_tree(owner, database, owner.position.fen()),
             "Read matching next moves from your imported game library."),
        ):
            entries.append(CommandPaletteEntry(
                "Current board", label, f"board:practice:{label.casefold()}", "Board and analysis",
                description, action, True,
            ))
        if hasattr(owner, "lesson"):
            for label, method_name in (("Repeat lesson task", "_announce_lesson_task"),
                                       ("Give a lesson hint", "_announce_lesson_hint")):
                method = getattr(owner, method_name, None)
                if callable(method):
                    entries.append(CommandPaletteEntry(
                        "Current lesson", label, f"board:lesson:{method_name}", "Board and navigation",
                        "Read the current exercise prompt or a progressive hint.", method, True,
                    ))
        flip = getattr(owner, "board", None)
        if callable(getattr(flip, "flip", None)):
            def flip_practice_board():
                flip.flip()
                reporter("Board orientation flipped." if flip._flipped else "Board orientation reset.")
            entries.append(CommandPaletteEntry(
                "Current board", "Flip board", "board:practice:flip", "Board and navigation",
                "Reverse the board orientation.", flip_practice_board, True,
            ))
        if callable(getattr(owner, "_ask_ai_about_live_position", None)):
            pass
        else:
            parent = owner.GetParent() if callable(getattr(owner, "GetParent", None)) else None
            while parent and not callable(getattr(parent, "_ask_ai_about_live_position", None)):
                parent = parent.GetParent()
            if parent:
                def ask_practice_coach():
                    position = owner.position
                    return parent._ask_ai_about_live_position(
                        {"fen": position.fen(), "player_color": position.turn, "status": "training position"}, position
                    )
                entries.append(CommandPaletteEntry(
                    "Current board", "Ask AI coach about this exercise", "board:practice:coach", "Board and analysis",
                    "Ask the configured coach using this position.", ask_practice_coach, True,
                ))
    # Manual recording uses a rendered board panel rather than a chess.Board
    # ``position`` field, so expose its recording controls explicitly.
    recording_board = getattr(getattr(owner, "board", None), "_board", None)
    if isinstance(recording_board, chess.Board) and callable(getattr(owner, "_go_to_ply", None)):
        moves = getattr(owner, "_session", {}).get("moves", [])
        for label, target in (("First recorded position", 0),
                              ("Previous recorded move", max(0, owner._view_ply - 1)),
                              ("Next recorded move", min(len(moves), owner._view_ply + 1)),
                              ("Last recorded position", len(moves))):
            entries.append(CommandPaletteEntry(
                "Current board", label, f"recording:navigate:{label.casefold()}",
                "Board and navigation", f"Navigate to the {label.casefold()}.",
                lambda target=target: owner._go_to_ply(target), True,
            ))
        for label, method_name, description, keep_open in (
            ("Record move from SAN field", "_record_move", "Validate and record the SAN move in the input field.", False),
            ("List legal recording moves", "_show_legal_moves", "Show legal moves for the selected recording position.", False),
            ("Pause or resume recording", "_toggle_pause", "Pause move entry or resume a paused recording.", True),
            ("Finish and save recorded game", "_finish", "Save the recorded PGN to your game library.", False),
            ("Save and close recording", "_leave", "Pause the recording and close this board.", False),
        ):
            method = getattr(owner, method_name, None)
            if callable(method):
                enabled = True
                if method_name == "_record_move":
                    enabled = bool(getattr(owner, "record_button", None)
                                   and owner.record_button.IsEnabled())
                elif method_name == "_show_legal_moves":
                    enabled = bool(getattr(owner, "legal_moves_button", None)
                                   and owner.legal_moves_button.IsEnabled())
                entries.append(CommandPaletteEntry(
                    "Current board", label, f"recording:{method_name}", "Board and analysis",
                    description, lambda action=method: action(None), keep_open, enabled=enabled,
                ))
    clock_toggle = getattr(owner, "clock_toggle", None)
    toggle_clock = getattr(owner, "_toggle_game_clock", None)
    if clock_toggle is not None and callable(toggle_clock):
        clock_label = "Turn game clock off" if clock_toggle.GetValue() else "Turn game clock on"
        def toggle_clock_action():
            clock_toggle.SetValue(not clock_toggle.GetValue())
            return toggle_clock(None)
        entries.append(CommandPaletteEntry(
            "Current board", clock_label, "board:clock", "Board and analysis",
            "Turn the local game clock on or off.", toggle_clock_action, True,
        ))
    commentary_toggle = getattr(owner, "commentary_toggle", None)
    if commentary_toggle is not None and callable(getattr(owner, "_toggle_commentary", None)):
        commentary_label = "Turn AI commentary off" if commentary_toggle.GetValue() else "Turn AI commentary on"
        try:
            commentary_shortcut = _normalize_shortcut(shortcut_database.get_setting(
                "keyboard.board.review_commentary", BOARD_SHORTCUT_DEFAULTS["review_commentary"]
            )) if shortcut_database is not None else ""
        except (TypeError, ValueError):
            commentary_shortcut = BOARD_SHORTCUT_DEFAULTS["review_commentary"]
        def toggle_commentary_action():
            commentary_toggle.SetValue(not commentary_toggle.GetValue())
            return owner._toggle_commentary(None)
        entries.append(CommandPaletteEntry(
            "Current board", commentary_label, "board:commentary", "Board and analysis",
            "Turn live move commentary on or off for this local game.", toggle_commentary_action, True,
            shortcut=commentary_shortcut,
        ))
    # Keep the complete local-intelligence workflow on replay and local-game
    # boards. Lesson and generated-exercise boards intentionally omit engine/ML
    # actions so those workspaces remain focused on their tasks.
    if hasattr(owner, "_current_node") or hasattr(owner, "board_state"):
        entries.extend(_board_ml_palette_commands(owner))
    # The dashboard's monitored-game board routes shared shortcuts through the
    # main frame rather than implementing saved-review methods itself. Keep the
    # command center in parity with that keyboard route so it remains a real
    # live-game workspace instead of a board with shortcuts hidden from Ctrl+K.
    live_frame = getattr(owner, "_live_frame", None)
    if (live_frame is not None and getattr(owner, "_watch_live", False)
            and getattr(owner, "_board", None) is not None
            and callable(getattr(live_frame, "dispatch_game_action", None))):
        live_database = live_frame.database
        live_snapshot = live_frame._live_game_snapshot or {}
        live_assistance = (
            live_frame._lichess_monitor_stop is not None
            and live_snapshot.get("is_account_player") is False
            and live_snapshot.get("feed_mode") in {"public_delayed", "broadcast"}
        )
        live_engine_actions = (live_assistance
                               and _spectator_analysis_enabled(live_database)
                               and _analysis_engine_configured(live_database))
        live_specs = (
            ("Analyze live position", "_analyze_position", "Queue Stockfish analysis for the verified live position.", "analyze"),
            ("Speak live best move", "_gesture_announce_best_move", "Read the current live Stockfish best move and evaluation.", "best"),
            ("Speak live candidate moves", "_gesture_announce_candidates", "Read candidate lines for the current live position.", "candidates"),
            ("Speak live evaluation", "_gesture_announce_evaluation", "Read both sides' live Stockfish evaluation.", "evaluation"),
            ("Describe live position", "_gesture_announce_position", "Read the verified live board position.", "position"),
            ("Read live game status", "_gesture_announce_game_status", "Read players, color, move number, and game status.", "status"),
            ("Speak live opening", "_gesture_announce_opening", "Identify the opening at the verified live position.", "opening"),
            ("Ask AI about live position", "_ask_coach", "Ask the configured AI coach about the current live position.", "coach"),
        )
        for label, action, description, shortcut_action in live_specs:
            configured = live_database.get_setting(
                f"keyboard.board.{shortcut_action}", BOARD_SHORTCUT_DEFAULTS[shortcut_action]
            )
            try:
                shortcut = _normalize_shortcut(configured)
            except (TypeError, ValueError):
                shortcut = BOARD_SHORTCUT_DEFAULTS[shortcut_action]
            entries.append(CommandPaletteEntry(
                "Live board", label, f"dashboard:live:{shortcut_action}", "Live games",
                description, lambda action=action: live_frame.dispatch_game_action(action), True,
                shortcut=shortcut,
                enabled=(live_frame._lichess_monitor_stop is not None and (
                    live_engine_actions if shortcut_action in {"analyze", "best", "candidates", "evaluation"}
                    else live_assistance if shortcut_action == "coach"
                    else shortcut_action in {"position", "status", "opening"}
                )),
            ))
        for label, action, description, shortcut_action in (
            ("Read last live move", None, "Announce the most recently verified live move.", "last_move"),
            ("Browse local move tree here", "tree", "Read moves and results from your imported games at this live position.", "tree"),
            (("Turn live AI commentary off" if live_frame._live_commentary_item.IsChecked()
              else "Turn live AI commentary on"), "commentary", "Turn commentary for verified spectator games and broadcasts on or off.", "review_commentary"),
            ("Flip live board", "flip", "Reverse the dashboard live-board orientation.", "flip"),
        ):
            if action == "commentary" and not live_assistance:
                continue
            configured = live_database.get_setting(
                f"keyboard.board.{shortcut_action}", BOARD_SHORTCUT_DEFAULTS[shortcut_action]
            )
            try:
                shortcut = _normalize_shortcut(configured)
            except (TypeError, ValueError):
                shortcut = BOARD_SHORTCUT_DEFAULTS[shortcut_action]

            def run_live_board_action(action=action):
                if live_frame._lichess_monitor_stop is None:
                    return "Start a Lichess monitor before using live-board commands."
                snapshot = live_frame._live_game_snapshot or {}
                if action is None:
                    san = snapshot.get("last_move_san")
                    message = "Last move: " + (_spoken_move(live_database, san) if san else "none yet") + "."
                    live_frame.announce_to_screen_reader(message)
                    return message
                if action == "tree":
                    fen = snapshot.get("fen")
                    if fen:
                        _show_local_move_tree(owner, live_database, fen)
                        return "Opened the local move tree for the live position."
                    return "The live position is not verified yet."
                if action == "commentary":
                    if (snapshot.get("is_account_player") is not False
                            or snapshot.get("feed_mode") not in {"public_delayed", "broadcast"}):
                        return "AI commentary is available only for verified spectator games and broadcasts."
                    live_frame._live_commentary_item.Check(not live_frame._live_commentary_item.IsChecked())
                    live_frame._toggle_live_commentary(None)
                    return "Toggled live AI commentary."
                owner._board.flip()
                return "Board orientation flipped." if owner._board._flipped else "Board orientation reset."

            entries.append(CommandPaletteEntry(
                "Live board", label, f"dashboard:live:{shortcut_action}", "Live games",
                description, run_live_board_action, True, shortcut=shortcut,
                enabled=live_frame._lichess_monitor_stop is not None,
            ))
        entries.extend(_board_ml_palette_commands(
            owner, require_monitor=True,
            monitor_active=live_frame._lichess_monitor_stop is not None,
        ))
    return entries


def _workflow_palette_commands(owner):
    """Expose button-only actions in modal workspaces through the shared command center."""
    workspace = type(owner).__name__
    specs_by_workspace = {
        "ChessLessonsDialog": (
            ("Practice selected lesson", "_start_selected", (None,), "Start the selected unlocked lesson on its board."),
        ),
        "TrainingWorkspaceDialog": (
            ("Generate exercises from reviews", "_generate_from_reviews", (None,), "Create validated exercises from saved Stockfish reviews."),
            ("Practice selected exercise", "_practice", (None,), "Open the selected legal training position on its practice board."),
            ("Open source game review", "_open_source_game", (None,), "Review the source game at the selected exercise position."),
            ("Delete selected exercise", "_delete", (None,), "Delete the selected saved training exercise."),
        ),
        "OpeningRepertoireDialog": (
            ("Add opening line", "_add_line", (None,), "Create a repertoire line by entering legal SAN moves."),
            ("Practice selected opening line", "_practice_selected", (None,), "Practice the selected repertoire line on the board."),
            ("Analyze selected line on board", "_analyze_selected_line", (None,), "Open the saved line's final position on the full analysis board."),
            ("Edit selected opening notes", "_edit_notes", (None,), "Edit preparation notes for the selected line."),
            ("Delete selected opening line", "_delete_selected", (None,), "Delete the selected repertoire line."),
        ),
        "OpeningExplorerDialog": (
            ("Browse theoretical openings", "_browse_theory", (None,), "Open the searchable opening theory database."),
            ("Browse saved repertoire lines", "_browse_saved_lines", (None,), "Open your saved opening repertoire."),
            ("Save selected theory line", "_save_selected_study_line", (None,), "Save the selected opening's validated theory line into your personal repertoire."),
        ),
        "OpeningDatabaseDialog": (
            ("Load next opening results page", "_load_next_page", (None,), "Read more opening theory results."),
            ("First theory position", "_first", (None,), "Return the theoretical opening board to its starting position."),
            ("Previous theory move", "_previous", (None,), "Step one move backward in the selected theory line."),
            ("Next theory move", "_next", (None,), "Step one move forward in the selected theory line."),
            ("Last theory position", "_last", (None,), "Jump to the end of the selected theory line."),
        ),
        "ChessIntelligenceDialog": (
            ("Configure Maia-3 and automatic learning", "_open_model_settings", (None,), "Configure the local Maia-3 model, rating, automatic predictions, and player-model updates."),
            ("Predict with Maia-3", "_predict_maia", (None,), "Rank legal moves using the selected Maia-3 human-move model."),
            ("Predict from player model", "_predict_player", (None,), "Rank legal moves using the selected player's learned local style model."),
            ("Create or update player model", "_train_player", (None,), "Train or refresh a local move-preference model from the selected player's imported games."),
            ("Show personal training plan", "_show_training_plan", (None,), "Summarize the selected player's saved review errors and training themes."),
            ("Create targeted exercises", "_create_targeted_exercises", (None,), "Create non-duplicate exercises from the selected player's reviewed critical positions."),
            ("Practice player's exercises", "_practice_player_exercises", (None,), "Open Training workspace filtered to exercises where the selected player is to move."),
            ("Prepare against selected player", "_prepare_opponent", (None,), "Summarize the selected player's openings and imported-game tendencies."),
            ("Show mistake pattern profile", "_show_mistake_profile", (None,), "Review error classifications and saved engine comparisons for the selected player."),
            ("Show player progress trend", "_show_player_progress", (None,), "Compare recent reviewed-game performance with the selected player's earlier baseline."),
        ),
        "OpponentStyleTrainingDialog": (
            ("Train player style model", "_start_training", (None,), "Build a local opponent-style model from selected player games."),
            ("Cancel player model training", "_cancel_training", (None,), "Cancel the current player-model training job."),
        ),
        "PositionSearchDialog": (
            ("Search library for position", "_start_search", (None,), "Find imported games that reached the entered legal position."),
            ("Previous position results page", "_previous_page", (None,), "Show the previous page of matching games."),
            ("Next position results page", "_next_page", (None,), "Show the next page of matching games."),
        ),
        "TournamentWorkspaceDialog": (
            ("Create event", "_create_event", (None,), "Create a local event with player, date, and notes."),
            ("Open selected tournament page", "_open_event_page", (None,), "Open the selected event page in your default browser."),
            ("Add / update round", "_add_round", (None,), "Plan a round and optionally link its saved game."),
            ("Import Chess-Results round sheet…", "_import_round_csv", (None,), "Import a downloaded CSV or XLSX pairing sheet."),
            ("Match saved games", "_match_saved_games", (None,), "Link only unambiguous imported games to tournament rounds."),
            ("Open linked game review", "_open_game_review", (None,), "Review the saved game linked to the selected round."),
            ("Mark round reviewed", "_mark_reviewed", (None,), "Mark the selected round as reviewed."),
            ("Prepare for opponent", "_prepare_opponent", (None,), "Build opponent preparation from imported games."),
            ("Delete event", "_delete_event", (None,), "Delete the selected event and its round plan."),
        ),
        "CoachJournalDialog": (
            ("Add a coach note or goal", "_add", (None,), "Save a personal chess note or improvement goal."),
            ("Mark selected note done or reopen it", "_toggle", (None,), "Change the selected goal status."),
            ("Delete selected coach note", "_delete", (None,), "Delete the selected personal note or goal."),
            ("Compare progress across games", "_show_progress", (None,), "Read historical trends from your reviewed games."),
        ),
        "GameOrganizationDialog": (
            ("Apply tags to selected games", "_apply_tags", (None,), "Replace tags on the selected library games."),
            ("Add selected games to collection", "_assign", (True,), "Add selected games to the chosen collection."),
            ("Remove selected games from collection", "_assign", (False,), "Remove selected games from the chosen collection."),
            ("Create collection and add selected games", "_create", (None,), "Create a collection and add the selected games."),
        ),
        "DuplicateGamesDialog": (
            ("Merge selected duplicate group", "_merge", (None,), "Keep the oldest game and preserve tags and collection links."),
        ),
        "GameReportDialog": (
            ("Export game report as PDF", "_export_pdf", (None,), "Save the current Stockfish and AI report as a PDF."),
        ),
        "GameFiltersDialog": (
            ("Apply game filters", "_apply_command_filters", (), "Apply these filters to the game library."),
        ),
        "StockfishGameConfigurationDialog": (
            ("Start game with these settings", "_confirm_start_game", (), "Save the selected side, engine strength, clock, and opponent, then open the playing board."),
            ("Train or configure selected bot", "_train_selected_profile", (None,), "Train the chosen player's local style model or configure the selected Maia-3 bot."),
        ),
        "OpeningPracticeDialog": (
            ("Finish opening practice", "_finish", (None,), "Save practice progress and close the opening exercise."),
        ),
        "SettingsCenterDialog": (
            ("Save current settings tab", "_save_current_tab", (None,), "Validate and save all settings on the selected tab."),
            ("Test and apply selected engine", "_probe_selected_engine", (None,), "Probe the selected UCI engine and save it only after a successful handshake."),
            ("Test configured engine", "_test_configured_engine", (None,), "Run the currently configured UCI engine's verification check."),
            ("Refresh library status", "_refresh_library_summary", (None,), "Run database integrity and record-count checks in the background."),
            ("Change library location…", "_open_setting", ("_change_database_location",), "Choose another active SQLite library or copy the current library to a new location."),
            ("Create library backup…", "_open_setting", ("_backup_database",), "Create a consistent SQLite backup of games, analysis, annotations, repertoire, and study progress."),
            ("Restore library backup…", "_open_setting", ("_restore_database",), "Validate and restore a selected SQLite library backup."),
            ("Check and optimize library", "_open_setting", ("_maintain_database",), "Run integrity checks and optimize the library indexes."),
            ("Open workspace dashboard", "_open_setting", ("_show_dashboard",), "Close settings and open current workspace activity and connection status."),
            ("Open application diagnostics", "_open_setting", ("_show_diagnostics",), "Close settings and inspect application, database, engine, and provider diagnostics."),
        ),
        "BoardShortcutsDialog": (
            ("Restore default board shortcuts", "_restore_defaults", (None,), "Restore the default board and analysis key bindings."),
        ),
    }
    specs = specs_by_workspace.get(workspace, ())
    entries = []
    for label, method_name, args, description in specs:
        action = getattr(owner, method_name, None)
        if not callable(action):
            continue
        enabled = True
        if workspace == "ChessLessonsDialog":
            enabled = bool(getattr(owner, "practice_button", None)
                           and owner.practice_button.IsEnabled()
                           and owner._selected_lesson())
        elif workspace == "TrainingWorkspaceDialog":
            selected = owner._selected()
            enabled = (not owner._generation_active if method_name == "_generate_from_reviews" else
                       bool(selected) if method_name in {"_practice", "_delete"} else
                       bool(selected and selected.get("source_game_id")))
            selected_player = owner._selected_player_filter()
            if method_name == "_generate_from_reviews" and selected_player:
                label = f"Generate {selected_player}'s exercises from reviews"
                description += f" The player filter is set to {selected_player}; only their reviewed moves will be used."
        elif workspace == "OpeningRepertoireDialog":
            enabled = method_name == "_add_line" or owner._selected_entry() is not None
        elif workspace == "OpeningExplorerDialog" and method_name == "_save_selected_study_line":
            index = owner.list.GetFirstSelected()
            enabled = 0 <= index < len(owner._visible_records) and bool(
                owner._visible_records[index].get("theory_line")
            )
        elif workspace == "OpponentStyleTrainingDialog":
            enabled = (bool(owner.start_button.IsEnabled())
                       if method_name == "_start_training" else
                       bool(owner.cancel_button.IsEnabled()))
        elif workspace == "PositionSearchDialog":
            if method_name == "_previous_page":
                enabled = bool(owner.previous.IsEnabled())
            elif method_name == "_next_page":
                enabled = bool(owner.next.IsEnabled())
            else:
                enabled = not bool(getattr(owner, "_working", False))
        elif workspace == "OpeningDatabaseDialog":
            if method_name == "_load_next_page":
                enabled = bool(owner.more_button.IsEnabled())
            else:
                enabled = owner._selected_line is not None
        elif workspace == "CoachJournalDialog":
            enabled = method_name in {"_add", "_show_progress"} or owner._selected() is not None
        elif workspace == "DuplicateGamesDialog":
            enabled = bool(owner.groups) and owner.list.GetFirstSelected() >= 0
        elif workspace == "GameOrganizationDialog":
            enabled = bool(owner.game_ids)
            if method_name == "_assign":
                enabled = enabled and owner.collection.GetSelection() >= 0
        elif workspace == "GameFiltersDialog":
            enabled = True
        elif workspace == "SettingsCenterDialog":
            if method_name == "_save_current_tab":
                enabled = bool(owner.save_tab_button.IsEnabled())
            elif method_name == "_probe_selected_engine":
                enabled = Path(owner.engine_path_picker.GetPath()).is_file()
            elif method_name == "_test_configured_engine":
                configured_engine = owner.frame.database.get_setting("engine.path", "") or ""
                enabled = Path(configured_engine).is_file()
            elif method_name == "_refresh_library_summary":
                worker = getattr(owner, "_storage_status_thread", None)
                enabled = not bool(worker and worker.is_alive())
        elif workspace == "ChessIntelligenceDialog":
            profile = owner._selected_profile()
            if method_name == "_predict_maia":
                model_path = _maia3_executable(owner.database)
                enabled = (not owner._prediction_busy and bool(model_path)
                           and Path(model_path).is_file())
            elif method_name == "_predict_player":
                model = owner.database.get_player_style_model(profile["name"]) if profile else None
                enabled = bool(profile and model and owner._selected_player_is_to_move(profile))
            elif method_name == "_train_player":
                games_with_moves = (owner.database.player_style_training_game_count(profile["name"])
                                    if profile else 0)
                enabled = bool(profile and games_with_moves >= MIN_GAMES_FOR_STYLE_MODEL
                                and owner.player_train_button.IsEnabled())
                if not profile:
                    description += " Select a player from imported games first."
                elif games_with_moves < MIN_GAMES_FOR_STYLE_MODEL:
                    description += (
                        f" {profile['name']} has {games_with_moves} imported games with moves; "
                        f"import {MIN_GAMES_FOR_STYLE_MODEL - games_with_moves} more. The learner requires "
                        f"at least {MIN_GAMES_FOR_STYLE_MODEL} usable games."
                    )
            elif method_name == "_create_targeted_exercises":
                enabled = bool(profile and not owner._targeted_exercise_generation_active)
                if owner._targeted_exercise_generation_active:
                    description += " Targeted exercise generation is already running."
            elif method_name in {
                "_show_training_plan", "_prepare_opponent", "_show_mistake_profile", "_show_player_progress"
            }:
                enabled = bool(profile and not owner._profile_report_busy)
                if owner._profile_report_busy:
                    description += " A player report is already being prepared."
            else:
                enabled = (method_name == "_open_model_settings" or profile is not None)
        elif workspace == "StockfishGameConfigurationDialog":
            enabled = (bool(owner.start_button.IsEnabled())
                       if method_name == "_confirm_start_game" else
                       bool(owner.train_selected_button.IsEnabled()))
        elif workspace == "OpeningPracticeDialog":
            enabled = True
        elif workspace == "ManualRecordingDialog":
            enabled = (bool(owner.record_button.IsEnabled())
                       if method_name == "_record_move" else
                       bool(owner.legal_moves_button.IsEnabled())
                       if method_name == "_show_legal_moves" else True)
        elif workspace == "TournamentWorkspaceDialog":
            event = owner._selected_event()
            round_index = owner.rounds_list.GetFirstSelected()
            selected_round = (owner.rounds[round_index]
                              if 0 <= round_index < len(owner.rounds) else None)
            if method_name in {"_create_event", "_import_round_csv"}:
                enabled = method_name == "_create_event" or event is not None
            elif method_name == "_open_event_page":
                enabled = bool(event and _validated_http_url(event.get("site", "")))
            elif method_name in {"_add_round", "_delete_event"}:
                enabled = event is not None
            elif method_name == "_match_saved_games":
                enabled = bool(owner.match_games_button.IsEnabled())
            elif method_name == "_open_game_review":
                enabled = bool(selected_round and selected_round.get("game_id"))
            else:
                enabled = selected_round is not None

        def run(method=action, method_args=args):
            if not owner.IsBeingDeleted():
                return method(*method_args)
            return None

        # Actions that dismiss their owning workspace must first dismiss the
        # nested command palette. Otherwise its modal loop can outlive (or
        # parent to) the settings, recording, or practice window being closed.
        closes_workspace = (
            (workspace == "SettingsCenterDialog" and method_name == "_open_setting")
            or (workspace == "OpeningPracticeDialog" and method_name == "_finish")
            or (workspace == "ManualRecordingDialog" and method_name == "_leave")
        )
        entries.append(CommandPaletteEntry(
            workspace.removesuffix("Dialog"), label,
            f"workspace:{workspace}:{method_name}:{re.sub(r'[^a-z0-9]+', '-', label.casefold()).strip('-')}",
            workspace.removesuffix("Dialog"), description, run, not closes_workspace, enabled=enabled,
        ))
    return entries


def _unlisted_button_palette_commands(owner, existing_commands):
    """Expose labeled workspace buttons that do not yet have a named palette route."""
    existing_labels = {
        item.label.casefold().strip()
        for item in existing_commands
        if isinstance(item, CommandPaletteEntry)
    }
    standard_ids = {wx.ID_OK, wx.ID_CANCEL, wx.ID_CLOSE, wx.ID_HELP}
    workspace = ("Main window" if type(owner).__name__ == "ChessFrame" else
                 type(owner).__name__.removesuffix("Dialog").removesuffix("Frame") or "Workspace")
    entries = []
    used_labels = set(existing_labels)
    stack = [owner]
    while stack:
        parent = stack.pop()
        try:
            children = parent.GetChildren()
        except (AttributeError, RuntimeError):
            continue
        stack.extend(children)
        for button in children:
            if not isinstance(button, wx.Button) or button.GetId() in standard_ids:
                continue
            button_parent = button.GetParent()
            if isinstance(button_parent, (wx.FilePickerCtrl, wx.DirPickerCtrl)):
                continue
            if type(button_parent).__name__ == "ChessBoardPanel":
                continue
            raw_label = button.GetLabel().split("\t", 1)[0].replace("&", "").strip()
            if not raw_label or raw_label.casefold() in {"ok", "cancel", "close", "help", "browse..."}:
                continue
            if raw_label.casefold() in existing_labels:
                continue
            suffix = f" — {workspace}"
            label = raw_label + suffix
            duplicate_index = 2
            while label.casefold() in used_labels:
                label = f"{raw_label}{suffix} ({duplicate_index})"
                duplicate_index += 1
            used_labels.add(label.casefold())
            try:
                accessible_name = button.GetName().strip()
            except (AttributeError, RuntimeError):
                accessible_name = ""

            def invoke(target=button, name=raw_label):
                if target.IsBeingDeleted():
                    return "The workspace closed before this action could run."
                event = wx.CommandEvent(wx.wxEVT_BUTTON, target.GetId())
                event.SetEventObject(target)
                if not target.GetEventHandler().ProcessEvent(event):
                    return f"The {name} action is no longer available."
                return f"Ran {name}."

            entries.append(CommandPaletteEntry(
                f"{workspace} / Buttons", label,
                f"button:{type(owner).__name__}:{button.GetId()}",
                "Workspace actions",
                accessible_name or f"Run the {raw_label} button in the current {workspace} workspace.",
                invoke, enabled=button.IsEnabled(),
            ))
    return entries


def _workspace_field_palette_commands(owner, existing_commands):
    """Make named fields and read-only outputs searchable from Ctrl+K."""
    is_main_window = isinstance(owner, wx.Frame) and type(owner).__name__ == "ChessFrame"
    is_workspace_window = isinstance(owner, (wx.Dialog, wx.Frame))
    if not is_workspace_window or type(owner).__name__ == "CommandPaletteDialog":
        return []
    existing_labels = {
        item.label.casefold().strip()
        for item in existing_commands
        if isinstance(item, CommandPaletteEntry)
    }
    value_types = (wx.CheckBox, wx.Choice, wx.ComboBox, wx.RadioBox, wx.SpinCtrl,
                   wx.FilePickerCtrl, wx.DirPickerCtrl, wx.TextCtrl)
    secret_terms = ("password", "token", "api key", "secret", "credential")
    workspace = "Main window" if is_main_window else type(owner).__name__.removesuffix("Dialog") or "Workspace"
    entries = []
    used_labels = set(existing_labels)
    stack = [owner]
    while stack:
        parent = stack.pop()
        try:
            children = parent.GetChildren()
        except (AttributeError, RuntimeError):
            continue
        stack.extend(children)
        for control in children:
            if not isinstance(control, value_types):
                continue
            try:
                name = control.GetName().strip()
                if not name or any(term in name.casefold() for term in secret_terms):
                    continue
                is_readonly_text = (
                    isinstance(control, wx.TextCtrl)
                    and bool(control.GetWindowStyleFlag() & wx.TE_READONLY)
                    and not bool(control.GetWindowStyleFlag() & wx.TE_PASSWORD)
                )
                if type(owner).__name__ == "SettingsCenterDialog" and not is_readonly_text:
                    # Settings fields use their tab-aware catalog below; do not
                    # create duplicate commands that bypass that routing.
                    continue
                if isinstance(control, wx.TextCtrl):
                    style = control.GetWindowStyleFlag()
                    if style & wx.TE_PASSWORD:
                        continue
                    if style & wx.TE_READONLY:
                        label_suffix = f" — {workspace}"
                        label = f"Read: {name}{label_suffix}"
                        duplicate_index = 2
                        while label.casefold() in used_labels:
                            label = f"Read: {name}{label_suffix} ({duplicate_index})"
                            duplicate_index += 1
                        used_labels.add(label.casefold())

                        def read_output(target=control, output_name=name):
                            try:
                                value = target.GetValue().strip()
                            except (AttributeError, RuntimeError, wx.wxAssertionError):
                                value = ""
                            return CommandPaletteOutput(
                                output_name,
                                value or f"{output_name} is empty or not available yet.",
                            )

                        entries.append(CommandPaletteEntry(
                            f"{workspace} / Read-only information", label,
                            f"output:{type(owner).__name__}:{control.GetId()}",
                            "Read-only information",
                            f"Show the current read-only {name} output in the command center.",
                            read_output, keep_open=True, enabled=control.IsEnabled(),
                        ))
                        continue
            except (AttributeError, RuntimeError, wx.wxAssertionError):
                continue
            label_suffix = f" — {workspace}"
            label = name + label_suffix
            duplicate_index = 2
            while label.casefold() in used_labels:
                label = f"{name}{label_suffix} ({duplicate_index})"
                duplicate_index += 1
            used_labels.add(label.casefold())

            def focus_control(target=control, accessible_name=name):
                ancestor = target
                parent = target.GetParent()
                scroll_parent = None
                while parent is not None and parent is not owner:
                    if isinstance(parent, wx.Notebook):
                        page_index = parent.FindPage(ancestor)
                        if page_index != wx.NOT_FOUND:
                            parent.SetSelection(page_index)
                    if scroll_parent is None and isinstance(parent, wx.ScrolledWindow):
                        scroll_parent = parent
                    ancestor = parent
                    parent = parent.GetParent()
                if scroll_parent is not None:
                    try:
                        scroll_parent.ScrollChildIntoView(target)
                    except (AttributeError, RuntimeError, wx.wxAssertionError):
                        log.debug("Could not scroll to workspace field %s", accessible_name, exc_info=True)
                target.SetFocus()
                return f"Focused {accessible_name}."

            entries.append(CommandPaletteEntry(
                f"{workspace} / Fields", label,
                f"field:{type(owner).__name__}:{control.GetId()}", "Form fields",
                f"Focus this editable field in the current {workspace} workspace.",
                focus_control, enabled=control.IsEnabled(),
            ))
    return entries


def _main_window_palette_commands(frame):
    """Expose important library buttons and paging actions that have no menu item."""
    selected_ids = frame._selected_game_ids()
    single_game = len(selected_ids) == 1
    page = max(0, int(getattr(frame, "_game_library_page", 0)))
    entries = [
        CommandPaletteEntry(
            "Library", "Open selected game for review", "library:open-selected", "Library",
            "Open the selected imported game on the accessible review board.",
            lambda: frame._open_game(None), enabled=single_game,
            shortcut="Enter",
        ),
        CommandPaletteEntry(
            "Library", "Compare two players across the library", "library:compare-players", "Library",
            "Compare imported game records, openings, and head-to-head results for two players.",
            lambda: frame._compare_players(None),
        ),
        CommandPaletteEntry(
            "Library", "Focus game search", "library:focus-search", "Library",
            "Return to the main window and focus the player/opening search field.",
            lambda: frame.search.SetFocus(),
        ),
        CommandPaletteEntry(
            "Library", "Previous game results page", "library:previous-page", "Library",
            "Show the previous page of up to 200 matching saved games.",
            lambda: frame._previous_games_page(None), enabled=page > 0,
        ),
        CommandPaletteEntry(
            "Library", "Next game results page", "library:next-page", "Library",
            "Show the next page of up to 200 matching saved games.",
            lambda: frame._next_games_page(None), enabled=frame.next_games_page.IsEnabled(),
        ),
    ]
    return entries


def _window_palette_commands(frame, owner):
    def show_main():
        frame.Show()
        frame.Iconize(False)
        frame.Raise()
        return "Main Chess Assistant window restored and focused."

    def minimize_main():
        frame.Iconize(True)
        return "Chess Assistant minimized. Use the configured global shortcut to restore it."

    def show_dashboard():
        wx.CallAfter(frame._show_dashboard, None)
        return "Opening the workspace dashboard."

    def show_settings(tab=None):
        if type(owner).__name__ == "SettingsCenterDialog":
            if tab is None:
                return "Settings Center is already open. Choose a settings tab or close this window."
            page_index = next((index for index in range(owner.notebook.GetPageCount())
                               if owner.notebook.GetPageText(index) == tab), wx.NOT_FOUND)
            if page_index == wx.NOT_FOUND:
                return f"The {tab} settings tab is not available."
            owner.notebook.SetSelection(page_index)
            owner._update_save_button()
            return f"Showing the {tab} settings tab. Unsaved edits on other tabs are preserved."
        wx.CallAfter(frame._show_settings_center, None, tab)
        return f"Opening the {tab or 'all'} settings tab."

    def settings_field_commands():
        """Let Ctrl+K find settings fields and read-only settings output."""
        if type(owner).__name__ != "SettingsCenterDialog":
            return []
        commands = []
        value_controls = (wx.CheckBox, wx.Choice, wx.ComboBox, wx.RadioBox, wx.SpinCtrl,
                          wx.FilePickerCtrl, wx.DirPickerCtrl, wx.TextCtrl)
        secret_terms = ("password", "token", "api key", "secret", "credential")
        for tab_name, page in owner._pages.items():
            stack = [page]
            while stack:
                parent = stack.pop()
                try:
                    children = parent.GetChildren()
                except (AttributeError, RuntimeError):
                    continue
                stack.extend(children)
                for control in children:
                    if not isinstance(control, value_controls):
                        continue
                    try:
                        accessible_name = control.GetName().strip()
                        if (not accessible_name
                                or any(term in accessible_name.casefold() for term in secret_terms)):
                            continue
                        if isinstance(control, wx.TextCtrl):
                            style = control.GetWindowStyleFlag()
                            if style & wx.TE_PASSWORD:
                                continue
                            if style & wx.TE_READONLY:
                                def read_settings_output(target=control, name=accessible_name):
                                    try:
                                        value = target.GetValue().strip()
                                    except (AttributeError, RuntimeError, wx.wxAssertionError):
                                        value = ""
                                    return CommandPaletteOutput(
                                        name, value or f"{name} is empty or has not been loaded yet."
                                    )

                                commands.append(CommandPaletteEntry(
                                    f"Settings / {tab_name} / Read-only information",
                                    f"Read: {accessible_name} — {tab_name}",
                                    f"output:SettingsCenterDialog:{tab_name}:{control.GetId()}",
                                    "Read-only information",
                                    f"Show the current read-only {accessible_name} output.",
                                    read_settings_output, keep_open=True,
                                    enabled=control.IsEnabled(),
                                ))
                                continue
                    except (AttributeError, RuntimeError, wx.wxAssertionError):
                        continue

                    def focus_field(tab=tab_name, target=control, name=accessible_name):
                        page_index = owner.notebook.FindPage(owner._pages[tab])
                        if page_index == wx.NOT_FOUND:
                            return f"The {tab} settings tab is not available."
                        owner.notebook.SetSelection(page_index)
                        try:
                            owner._pages[tab].ScrollChildIntoView(target)
                        except (AttributeError, RuntimeError, wx.wxAssertionError):
                            log.debug("Could not scroll to setting %s", name, exc_info=True)
                        target.SetFocus()
                        return f"Focused setting: {name}. Unsaved edits are preserved."

                    label = f"{accessible_name} — {tab_name}"
                    commands.append(CommandPaletteEntry(
                        f"Settings / {tab_name}", label,
                        f"settings:field:{tab_name}:{control.GetId()}", "Settings",
                        f"Focus this editable setting in the {tab_name} tab without discarding pending edits.",
                        focus_field, enabled=control.IsEnabled(),
                    ))
        return commands

    def show_tournament_desk():
        game = getattr(owner, "_game", None)
        game_id = game.get("id") if isinstance(game, dict) else None
        if owner is frame and callable(getattr(frame, "_selected_game_id", None)):
            game_id = frame._selected_game_id()
        dialog = TournamentWorkspaceDialog(owner, frame.database, game_id)
        dialog.ShowModal()
        dialog.Destroy()

    def restart_app():
        return frame._restart_from_command_center(owner)

    commands = [
        CommandPaletteEntry("Window controls", "Show or focus Chess Assistant", "window:show",
                            "Window controls", "Restore and focus the main application window.", show_main),
        CommandPaletteEntry("Window controls", "Minimize Chess Assistant", "window:minimize",
                            "Window controls", "Minimize the main application window.", minimize_main),
        CommandPaletteEntry("Workspace", "Open dashboard", "window:dashboard", "Workspace",
                            "Show connection, library, and current activity status.", show_dashboard),
        CommandPaletteEntry("Workspace", "Open tournament desk", "window:tournament", "Workspace",
                            "Plan tournament rounds and prepare opponents; preselect the current saved game when available.",
                            show_tournament_desk),
        CommandPaletteEntry("Settings", "Open settings center", "window:settings", "Settings",
                            "Open application settings organized into tabs.", show_settings),
        *[CommandPaletteEntry(
            "Settings", f"Open {tab} settings", f"settings:{index}", "Settings",
            f"Open the settings center directly on the {tab} tab.",
            lambda tab=tab: show_settings(tab),
        ) for index, tab in enumerate(("General & access", "Lichess & live", "Engine & analysis", "AI coach", "On-device intelligence", "Storage & library", "Workspace"))],
        *settings_field_commands(),
        CommandPaletteEntry("Application control", "Restart Chess Assistant", "app:restart",
                            "Window controls", "Restart the app when no board or background operation is active.", restart_app),
    ]
    if isinstance(owner, wx.Dialog) and owner is not frame and type(owner).__name__ != "CommandPaletteDialog":
        specific_close = next((getattr(owner, name, None) for name in
                               ("_request_close", "_leave", "_close_dialog", "_close")
                               if callable(getattr(owner, name, None))), None)
        if specific_close is None and type(owner).__name__ == "OpeningPracticeDialog":
            specific_close = getattr(owner, "_finish", None)
        if specific_close is not None:
            def close_workspace(action=specific_close):
                action(None)
                return "Closing the current workspace."
        else:
            def close_workspace():
                if owner.IsBeingDeleted():
                    return "The current workspace is already closing."
                if owner.IsModal():
                    owner.EndModal(wx.ID_CANCEL)
                else:
                    owner.Close()
                return "Closing the current workspace."
        commands.append(CommandPaletteEntry(
            "Window controls", "Close current workspace", f"window:close:{type(owner).__name__}",
            "Window controls", "Close the current dialog or board and return to its parent workspace.",
            close_workspace, enabled=not bool(getattr(owner, "_busy", False)),
        ))
    dashboard_actions = getattr(owner, "workspace_action_buttons", None)
    if isinstance(dashboard_actions, dict):
        for label, method_name in (
            ("Teach me", "_show_teach_me"),
            ("Study tools", "_show_study_resources"),
            ("Game library", "_show_game_library"),
            ("Import games", "_import_pgn"),
            ("My study lines", "_show_saved_repertoire"),
            ("Opening performance", "_show_opening_explorer"),
            ("Training", "_show_training_workspace"),
            ("Chess intelligence", "_show_local_chess_intelligence"),
            ("Reviewed games", "_show_reviewed_games"),
            ("Games needing review", "_show_unreviewed_games"),
            ("Play vs engine", "_play_stockfish_game"),
            ("Board editor", "_open_board_editor"),
            ("Monitor Lichess", "_start_lichess_monitor"),
            ("Tournament desk", "_show_tournament_workspace"),
            ("Historical statistics", "_show_historical_stats"),
            ("Coach notes and goals", "_show_coach_journal"),
            ("Settings", "_show_settings_center"),
            ("Review latest game", "_open_latest_game"),
            ("Resume recording", "_resume_manual_recording"),
            ("Diagnostics", "_show_diagnostics"),
        ):
            button = dashboard_actions.get(label)
            action = getattr(frame, method_name, None)
            if button is None or not callable(action):
                continue

            def open_dashboard_workspace(method=method_name):
                owner.EndModal(wx.ID_OK)
                wx.CallAfter(getattr(frame, method), None)

            commands.append(CommandPaletteEntry(
                "Dashboard quick actions", label, f"dashboard:workspace:{method_name}", "Workspace",
                f"Close the dashboard and open {label.casefold()}.", open_dashboard_workspace,
                enabled=button.IsEnabled(),
            ))
    recommended_buttons = getattr(owner, "recommended_action_buttons", {})
    recommended_methods = getattr(owner, "recommended_action_methods", {})
    if isinstance(recommended_buttons, dict) and isinstance(recommended_methods, dict):
        for label, button in recommended_buttons.items():
            method_name = recommended_methods.get(label)
            action = getattr(frame, method_name, None)
            if not callable(action):
                continue

            def open_recommended_workspace(method=method_name):
                if owner.IsModal():
                    owner.EndModal(wx.ID_OK)
                wx.CallAfter(getattr(frame, method), None)

            commands.append(CommandPaletteEntry(
                "Dashboard recommended next steps", label,
                f"dashboard:recommendation:{method_name}:{label.casefold()}", "Workspace",
                f"Follow the dashboard recommendation: {button.GetName()}.",
                open_recommended_workspace, enabled=button.IsEnabled(),
            ))
    # A monitor can keep running while the main library window is active. Its
    # keyboard shortcuts must remain reachable from Ctrl+K in every workspace,
    # including the library (where there is no visible board object to inspect).
    if not getattr(owner, "_watch_live", False):
        active = frame._lichess_monitor_stop is not None
        live_snapshot = frame._live_game_snapshot or {}
        live_assistance = (active and live_snapshot.get("is_account_player") is False
                           and live_snapshot.get("feed_mode") in {"public_delayed", "broadcast"})
        live_engine_actions = (live_assistance and _spectator_analysis_enabled(frame.database)
                               and _analysis_engine_configured(frame.database))
        live_specs = (
            ("Analyze monitored live position", "_analyze_position", "Queue Stockfish for the current verified monitored position.", "analyze"),
            ("Speak monitored best move", "_gesture_announce_best_move", "Read the current live Stockfish best move and evaluation.", "best"),
            ("Speak monitored candidate moves", "_gesture_announce_candidates", "Read Stockfish candidate moves for the monitored position.", "candidates"),
            ("Speak monitored evaluation", "_gesture_announce_evaluation", "Read the current White and Black Stockfish evaluations.", "evaluation"),
            ("Describe monitored position", "_gesture_announce_position", "Read the verified monitored-game position.", "position"),
            ("Read monitored game status", "_gesture_announce_game_status", "Read players, verified player color, move number, and status.", "status"),
            ("Speak monitored opening", "_gesture_announce_opening", "Identify the opening in the monitored position.", "opening"),
            ("Ask AI about monitored position", "_ask_coach", "Ask the configured AI coach about the monitored live position.", "coach"),
        )
        for label, action, description, shortcut_action in live_specs:
            configured = frame.database.get_setting(
                f"keyboard.board.{shortcut_action}", BOARD_SHORTCUT_DEFAULTS[shortcut_action]
            )
            try:
                shortcut = _normalize_shortcut(configured)
            except (TypeError, ValueError):
                shortcut = BOARD_SHORTCUT_DEFAULTS[shortcut_action]
            commands.append(CommandPaletteEntry(
                "Monitored live game", label, f"monitor:live:{shortcut_action}", "Live games",
                description, lambda action=action: frame.dispatch_game_action(action), True,
                enabled=(active and (
                    live_engine_actions if shortcut_action in {"analyze", "best", "candidates", "evaluation"}
                    else live_assistance if shortcut_action == "coach"
                    else shortcut_action in {"position", "status", "opening"}
                )),
                shortcut=shortcut,
            ))
        for label, action, description, shortcut_action in (
            ("Read monitored last move", "last_move", "Announce the most recent verified live move.", "last_move"),
            ("Browse local move tree for monitor", "tree", "Read imported-game frequencies at the monitored position.", "tree"),
            (("Turn monitored live AI commentary off" if frame._live_commentary_item.IsChecked()
              else "Turn monitored live AI commentary on"), "commentary",
             "Toggle commentary for a verified spectator game or broadcast.", "review_commentary"),
        ):
            if action == "commentary" and not live_assistance:
                continue
            configured = frame.database.get_setting(
                f"keyboard.board.{shortcut_action}", BOARD_SHORTCUT_DEFAULTS[shortcut_action]
            )
            try:
                shortcut = _normalize_shortcut(configured)
            except (TypeError, ValueError):
                shortcut = BOARD_SHORTCUT_DEFAULTS[shortcut_action]

            def run_monitor_action(action=action):
                if frame._lichess_monitor_stop is None:
                    return "Start a Lichess monitor before using live-game commands."
                snapshot = frame._live_game_snapshot or {}
                if action == "last_move":
                    san = snapshot.get("last_move_san")
                    message = "Last move: " + (_spoken_move(frame.database, san) if san else "none yet") + "."
                    frame.announce_to_screen_reader(message)
                    return message
                if action == "tree":
                    fen = snapshot.get("fen")
                    if fen:
                        _show_local_move_tree(owner, frame.database, fen)
                        return "Opened the local move tree for the monitored position."
                    return "The monitored position is not verified yet."
                if (snapshot.get("is_account_player") is not False
                        or snapshot.get("feed_mode") not in {"public_delayed", "broadcast"}):
                    return "AI commentary is available only for verified spectator games and broadcasts."
                frame._live_commentary_item.Check(not frame._live_commentary_item.IsChecked())
                frame._toggle_live_commentary(None)
                return "Toggled monitored live AI commentary."

            commands.append(CommandPaletteEntry(
                "Monitored live game", label, f"monitor:live:{shortcut_action}", "Live games",
                description, run_monitor_action, True, enabled=active, shortcut=shortcut,
            ))
    return commands


def _command_palette_context(owner, main_frame):
    """Return a concise live status snapshot for the command palette's read-only context pane."""
    rows = ["Application: Chess Assistant", f"Current view: {type(owner).__name__.removesuffix('Dialog')}"]
    board = getattr(owner, "board_state", None)
    if isinstance(board, chess.Board):
        board = board.copy()
        human_color = getattr(owner, "human_color", None)
        if human_color in {chess.WHITE, chess.BLACK}:
            color_name = "White" if human_color == chess.WHITE else "Black"
            opponent = getattr(owner, "opponent_name", None) or getattr(owner, "engine_name", "engine")
            rows.append(f"Local game: you play {color_name} against {opponent}.")
        ply_count = len(board.move_stack)
        ply_label = "ply" if ply_count == 1 else "plies"
        rows.append(f"Local game progress: {ply_count} {ply_label}; move {board.fullmove_number}.")
        if hasattr(owner, "_thinking"):
            rows.append("Engine turn: " + ("thinking" if owner._thinking else "ready"))
    else:
        board = None
    current_node = getattr(owner, "_current_node", None)
    if board is None and current_node is not None:
        try:
            board = current_node.board()
        except (AttributeError, ValueError):
            board = None
    position = getattr(owner, "position", None)
    if board is None and isinstance(position, chess.Board):
        board = position.copy()
    panel_position = getattr(getattr(owner, "board", None), "_board", None)
    if board is None and isinstance(panel_position, chess.Board):
        board = panel_position.copy()
    live_frame = getattr(owner, "_live_frame", None) or main_frame
    snapshot = getattr(live_frame, "_live_game_snapshot", None) or {}
    if board is None and snapshot.get("fen"):
        try:
            board = chess.Board(snapshot["fen"])
        except ValueError:
            board = None
    fen_control = getattr(owner, "fen", None)
    if board is None and callable(getattr(fen_control, "GetValue", None)):
        try:
            board = chess.Board(fen_control.GetValue().strip())
        except (ValueError, TypeError):
            rows.append("Position FEN: the current field does not contain a valid chess position.")
    if board is not None:
        rows.extend((f"Side to move: {'White' if board.turn else 'Black'}",
                     f"Position FEN: {board.fen()}"))
        if board.move_stack:
            previous_position = board.copy()
            last_move = previous_position.pop()
            rows.append(f"Last move: {previous_position.san(last_move)}.")
        session = getattr(owner, "_session", None)
        if isinstance(session, dict) and "moves" in session:
            rows.append(f"Recording: {session.get('status', 'unknown')}; position {getattr(owner, '_view_ply', 0)} of {len(session['moves'])} recorded moves.")
    notebook = getattr(owner, "notebook", None)
    if notebook is not None and notebook.GetSelection() >= 0:
        settings_tab = notebook.GetPageText(notebook.GetSelection())
        rows.append("Settings category: " + settings_tab)
        if type(owner).__name__ == "SettingsCenterDialog":
            page = notebook.GetPage(notebook.GetSelection())
            controls = [page]
            settings = []
            while controls:
                parent = controls.pop()
                try:
                    children = parent.GetChildren()
                except (AttributeError, RuntimeError):
                    continue
                controls.extend(children)
                for control in children:
                    try:
                        name = control.GetName().strip()
                    except (AttributeError, RuntimeError):
                        continue
                    if (not name or name.casefold().endswith(" label")
                            or any(secret in name.casefold()
                                   for secret in ("password", "token", "api key", "secret", "credential"))):
                        continue
                    value = None
                    try:
                        if isinstance(control, wx.TextCtrl):
                            if control.GetWindowStyleFlag() & wx.TE_PASSWORD:
                                continue
                            value = control.GetValue()
                        elif isinstance(control, (wx.CheckBox, wx.RadioButton)):
                            value = "On" if control.GetValue() else "Off"
                        elif isinstance(control, wx.Choice):
                            value = control.GetStringSelection()
                        elif isinstance(control, wx.ComboBox):
                            value = control.GetValue()
                        elif isinstance(control, wx.SpinCtrl):
                            value = control.GetValue()
                        elif isinstance(control, (wx.FilePickerCtrl, wx.DirPickerCtrl)):
                            value = control.GetPath()
                    except (AttributeError, RuntimeError, wx.wxAssertionError):
                        continue
                    if value is not None:
                        rendered = str(value).strip().replace("\n", " ")
                        if rendered:
                            settings.append(f"{name}: {rendered[:240]}")
            if settings:
                rows.append("Current tab values:")
                rows.extend(f"  {value}" for value in settings[:40])
    if snapshot:
        rows.extend((f"Live game: {snapshot.get('white') or 'Unknown'} versus {snapshot.get('black') or 'Unknown'}",
                     f"Live status: {snapshot.get('status') or 'in progress'}"))
        if snapshot.get("is_account_player") is True:
            rows.append("Live assistance: Stockfish, AI coaching, and commentary are disabled for your own active online game.")
        elif (snapshot.get("is_account_player") is False
              and snapshot.get("feed_mode") in {"public_delayed", "broadcast"}):
            rows.append("Live assistance: spectator analysis and commentary are available when enabled in settings.")
        player_color = snapshot.get("player_color")
        if player_color in {"white", "black"}:
            rows.append(f"Your side: {player_color.title()}" +
                        (" (your game)" if snapshot.get("is_account_player") is True else ""))
        feed_name = {"realtime": "authenticated real-time", "broadcast": "broadcast",
                     "public": "public spectator"}.get(snapshot.get("feed_mode"), "unknown")
        move_count = snapshot.get("move_count")
        move_count = move_count if isinstance(move_count, int) and move_count >= 0 else 0
        rows.append(f"Live feed: {feed_name}; verified move updates: {move_count}")
        clocks = []
        for side, key in (("White", "white_clock_ms"), ("Black", "black_clock_ms")):
            milliseconds = snapshot.get(key)
            if isinstance(milliseconds, int) and milliseconds >= 0:
                seconds = milliseconds // 1000
                clocks.append(f"{side} {seconds // 60}:{seconds % 60:02d}")
        if clocks:
            rows.append("Live clocks: " + "; ".join(clocks))
        analysis = snapshot.get("spectator_analysis") or {}
        if analysis:
            rows.extend((f"White evaluation: {analysis.get('white_eval', 'unavailable')}",
                         f"Black evaluation: {analysis.get('black_eval', 'unavailable')}",
                         f"Best move: {analysis.get('best_move', 'unavailable')}",
                         f"Candidate lines: {analysis.get('candidate_lines') or 'unavailable'}"))
        if snapshot.get("last_ai_commentary"):
            rows.append("Latest commentary: " + str(snapshot["last_ai_commentary"]))
    database = getattr(owner, "database", None) or getattr(main_frame, "database", None)
    filter_summary = getattr(main_frame, "filter_summary", None)
    if filter_summary is not None:
        try:
            rows.append("Library search and filters: " + filter_summary.GetLabel())
        except (AttributeError, RuntimeError):
            log.debug("Could not read library filter context", exc_info=True)
    game = getattr(owner, "_game", None)
    game_id = game.get("id") if isinstance(game, dict) else None
    if game_id is None:
        selected_id = getattr(main_frame, "_selected_game_id", None)
        if callable(selected_id):
            game_id = selected_id()
    if database is not None and game_id is not None:
        try:
            game = database.get_game(game_id) or game
        except (KeyError, RuntimeError, sqlite3.Error):
            log.debug("Could not load selected game context", exc_info=True)
        if isinstance(game, dict):
            rows.append(f"Selected game: {game.get('white') or 'Unknown'} versus {game.get('black') or 'Unknown'}")
            headers = {}
            try:
                stored_game = chess.pgn.read_game(StringIO(game.get("pgn") or ""))
                if stored_game is not None:
                    headers = stored_game.headers
            except (ValueError, TypeError):
                log.debug("Could not read selected game headers for command-center context", exc_info=True)
            for label, key in (("Event", "event"), ("Date", "date"), ("Result", "result"),
                               ("Opening", "opening"), ("ECO", "eco"),
                               ("Time control", "time_control")):
                value = game.get(key) or headers.get(key.title())
                if value:
                    rows.append(f"{label}: {value}")
    candidates = (getattr(owner, "_last_candidates", None)
                  or getattr(owner, "_local_position_candidates", None) or [])
    if candidates:
        rows.append("Current analysis candidates (scores use the active engine perspective):")
        for candidate in candidates[:5]:
            if isinstance(candidate, dict):
                san = candidate.get("san", "move")
                score_cp = candidate.get("score_cp")
                mate = candidate.get("mate_plies", candidate.get("mate"))
                pv = candidate.get("pv", "")
                depth = candidate.get("depth")
            else:
                san = getattr(candidate, "san", "move")
                score_cp = getattr(candidate, "score_cp", None)
                mate = getattr(candidate, "mate", None)
                pv = getattr(candidate, "pv", "")
                depth = getattr(candidate, "depth", None)
            if mate is not None:
                score_text = f"mate in {mate}" if int(mate) >= 0 else f"getting mated in {abs(int(mate))}"
            elif isinstance(score_cp, (int, float)):
                score_text = f"{score_cp / 100:+.2f}"
            else:
                score_text = "score unavailable"
            details = [f"{san}: {score_text}"]
            if depth is not None:
                details.append(f"depth {depth}")
            if pv:
                details.append(f"line {pv}")
            rows.append("  " + "; ".join(details))
    context_output_limit = 12000
    context_output_length = 0
    seen_output_controls = set()

    def add_context_output(control, control_name, content, section):
        nonlocal context_output_length
        if control is None or id(control) in seen_output_controls or not content:
            return False
        seen_output_controls.add(id(control))
        displayed_name = ""
        get_name = getattr(control, "GetName", None)
        if callable(get_name):
            displayed_name = get_name().strip()
        if not displayed_name or displayed_name.casefold() in {"textctrl", "statictext"}:
            displayed_name = control_name.replace("_", " ").strip()
        remaining = context_output_limit - context_output_length
        excerpt = content[:min(5000, max(0, remaining))]
        if excerpt:
            rows.append(f"{section}: {displayed_name}\n{excerpt}")
            context_output_length += len(excerpt)
        truncated = len(content) > len(excerpt) or context_output_length >= context_output_limit
        if truncated:
            rows.append("Additional workspace output is omitted from this snapshot to keep it responsive.")
        return truncated

    output_limit_reached = False
    for control_name in ("config_summary", "clock_status", "evaluation_label",
                         "live_analysis_output", "current_engine_output", "analysis_output",
                         "engine_output", "ai_commentary_output", "commentary_output",
                         "_live_status", "details", "article", "output", "report", "content", "answer",
                         "model_state", "profile_note", "course_progress_label", "overall_progress_label", "status"):
        control = getattr(owner, control_name, None)
        if control is None or id(control) in seen_output_controls:
            continue
        if control is not None and callable(getattr(control, "GetValue", None)):
            content = control.GetValue().strip()
            if content:
                section = ("Current workspace details" if control_name in {
                    "details", "article", "output", "report", "content", "answer", "model_state",
                    "profile_note", "course_progress_label", "overall_progress_label", "config_summary",
                }
                           else "Analysis and board status")
                if add_context_output(control, control_name, content, section):
                    output_limit_reached = True
                    break
        if control is not None and callable(getattr(control, "GetLabel", None)):
            content = control.GetLabel().strip()
            if content:
                section = ("Current workspace details" if control_name in {
                    "model_state", "profile_note", "course_progress_label", "overall_progress_label",
                } else "Analysis and board status")
                if add_context_output(control, control_name, content, section):
                    output_limit_reached = True
                    break
    if not output_limit_reached and callable(getattr(owner, "GetChildren", None)):
        pending_controls = [owner]
        while pending_controls and context_output_length < context_output_limit:
            parent = pending_controls.pop()
            try:
                children = parent.GetChildren()
            except RuntimeError:
                continue
            pending_controls.extend(children)
            for control in children:
                if not isinstance(control, wx.TextCtrl) or id(control) in seen_output_controls:
                    continue
                style = control.GetWindowStyleFlag()
                if not (style & wx.TE_READONLY) or style & wx.TE_PASSWORD:
                    continue
                content = control.GetValue().strip()
                if add_context_output(control, control.GetName(), content, "Current workspace details"):
                    output_limit_reached = True
                    break
    if database is not None:
        engine = (database.get_setting("engine.path", "") or "").strip()
        model = (database.get_setting("ai.model", "") or "").strip()
        rows.append("Stockfish: " + (Path(engine).name if engine else "not configured"))
        rows.append("AI coach model: " + (model if model else "not configured"))
        live_commentary = database.get_setting("ai.live_commentary_enabled", "false").casefold() == "true"
        live_announcements = _live_announcements_enabled(database)
        spectator_engine = _spectator_analysis_enabled(database)
        rows.append("Live AI commentary: " + ("on" if live_commentary else "off"))
        rows.append("Live move announcements: " + ("on" if live_announcements else "off"))
        rows.append("Spectator Stockfish analysis: " + ("on" if spectator_engine else "off"))
        selected = getattr(main_frame, "_selected_game_ids", None)
        if callable(selected):
            count = len(selected())
            rows.append(f"Library selection: {count} game(s).")
        monitor = getattr(main_frame, "_lichess_monitor_stop", None)
        rows.append("Lichess monitor: " + ("active" if monitor is not None else "stopped"))
    return "\n".join(rows)


def _spectator_analysis_enabled(database: GameDatabase) -> bool:
    """Read the global preference, preserving the earlier Lichess-only setting."""
    return database.get_setting(
        "engine.spectator_analysis",
        database.get_setting("lichess.spectator_engine_analysis", "false"),
    ) == "true"


def _live_announcements_enabled(database: GameDatabase) -> bool:
    """Whether live move, status, and analysis updates may be spoken."""
    return database.get_setting("live.announcements_enabled", "true") == "true"


def _spectator_search_settings(database: GameDatabase) -> tuple[int | None, float | None, int]:
    """Apply the saved position-analysis limit and candidate count to live spectators."""
    try:
        multipv = min(3, max(1, int(database.get_setting("engine.multipv", "3"))))
        if database.get_setting("engine.limit_mode", "depth") == "time":
            time_limit = float(database.get_setting("engine.time_limit", "2.0"))
            if not 0.05 <= time_limit <= 300:
                raise ValueError
            return None, time_limit, multipv
        depth = int(database.get_setting("engine.depth", "16"))
        if not 1 <= depth <= 99:
            raise ValueError
        return depth, None, multipv
    except (TypeError, ValueError) as exc:
        raise ValueError("Saved Stockfish position-analysis settings are invalid; configure them before spectator analysis.") from exc


def _dashboard_spectator_analysis(snapshot: dict, label: str) -> list[str]:
    """Describe live Stockfish output only when it belongs to the current FEN."""
    analysis = snapshot.get("spectator_analysis") or {}
    if not snapshot.get("fen"):
        return [f"{label} Stockfish analysis: waiting for a verified position."]
    if analysis.get("fen") != snapshot["fen"]:
        return [f"{label} Stockfish evaluation and candidates: pending for the current position."]
    side_to_move = "White" if chess.Board(snapshot["fen"]).turn == chess.WHITE else "Black"
    return [
        (
            f"{label} Stockfish evaluation: White {analysis.get('white_eval', 'unavailable')}; "
            f"Black {analysis.get('black_eval', 'unavailable')}; best move for {side_to_move} "
            f"{analysis.get('best_move', 'unavailable')}."
        ),
        f"{label} Stockfish candidate lines: {analysis.get('candidate_lines') or 'unavailable'}.",
    ]


def schedule_startup_view(frame: ChessFrame) -> None:
    """Open the requested initial view after either launcher shows the frame."""
    if frame.database.get_setting("general.startup_view", "library") == "dashboard":
        wx.CallAfter(frame._show_dashboard, None)


class ChessFrame(AccessibleFrame):
    @staticmethod
    def _size_for_work_area(requested, work_area):
        """Keep the library window inside the monitor work area above the taskbar."""
        width, height = requested
        available_width = max(1, int(work_area.width) - 48)
        available_height = max(1, int(work_area.height) - 48)
        return min(width, available_width), min(height, available_height)

    def __init__(self, database: GameDatabase):
        initial_size = (1080, 760)
        try:
            if wx.Display.GetCount() > 0:
                initial_size = self._size_for_work_area(initial_size, wx.Display(0).GetClientArea())
        except (AttributeError, RuntimeError, TypeError, wx.wxAssertionError):
            log.debug("Could not determine main-window display work area", exc_info=True)
        super().__init__(None, title="Chess Assistant — Chess Library", size=initial_size)
        self.database = database
        global _ACTIVE_SOUND_THEME, _SPEAK_LEGAL_MOVES_ON_FOCUS
        saved_sound_theme = database.get_setting("sound.theme", "lichess")
        _ACTIVE_SOUND_THEME = saved_sound_theme if saved_sound_theme in _SOUND_THEME_FILES else "lichess"
        _SPEAK_LEGAL_MOVES_ON_FOCUS = (
            database.get_setting("chess.speak_legal_moves_on_focus", "false").casefold() == "true"
        )
        self._accessibility_output = WindowsAccessibilityOutput()
        self._accessibility_output.on_speech_error = self._on_speech_error
        self._registered_windows_hotkeys = []
        if not database.get_setting("engine.path", ""):
            bundled_engine = bundled_stockfish_path()
            if bundled_engine is not None:
                database.set_setting("engine.path", str(bundled_engine))
        self._closing = False
        self._restore_in_progress = False
        self._history_import_in_progress = False
        self._history_stats_in_progress = False
        self._database_maintenance_in_progress = False
        self._opening_repertoire_in_progress = False
        self._stockfish_setup_in_progress = False
        self._stockfish_game_frame = None
        self._pgn_import_in_progress = False
        self._auto_player_learning_thread = None
        self._auto_player_learning_pending = False
        self._active_game_viewer = None
        self._lichess_monitor_stop = None
        self._lichess_monitor_client = None
        self._live_game_snapshot = None
        self._spectator_analysis_queue = queue.Queue(maxsize=1)
        self._spectator_analysis_stop = threading.Event()
        self._spectator_analysis_worker_started = False
        self._spectator_analysis_active = None
        threading.Thread(target=preload_model, name="voice-model-preload", daemon=True).start()
        self._live_commentary_queue = queue.Queue()
        self._live_commentary_stop = threading.Event()
        threading.Thread(target=self._live_commentary_worker, name="live-ai-commentary", daemon=True).start()
        self._game_filters = {}
        self._game_library_page = 0
        self._game_library_page_size = 200
        self._workspace_metrics = None
        self._metrics_loaded = False
        self._metrics_refreshing = False
        self._metrics_refresh_pending = False
        self._workspace_recent_game = None
        self._workspace_has_open_recordings = False
        self._workspace_open_recording_count = 0
        self._main_recommendation_method = None
        panel = wx.ScrolledWindow(self, style=wx.VSCROLL)
        panel.SetName("Scrollable main workspace. Tab through controls or use Ctrl+K to reach the complete game library and workspace actions.")
        panel.SetScrollRate(0, 14)
        self.main_scroll_area = panel
        root = wx.BoxSizer(wx.VERTICAL)
        title_row = wx.BoxSizer(wx.VERTICAL)
        title_stack = wx.BoxSizer(wx.VERTICAL)
        heading = wx.StaticText(panel, label="Chess Assistant")
        heading.SetName("Chess Assistant professional chess workspace")
        heading_font = heading.GetFont()
        heading_font.SetPointSize(max(heading_font.GetPointSize() + 3, round(heading_font.GetPointSize() * 1.3)))
        heading_font.SetWeight(wx.FONTWEIGHT_BOLD)
        heading.SetFont(heading_font)
        title_stack.Add(heading, 0, wx.BOTTOM, 3)
        subtitle = wx.StaticText(panel, label="Your game library, preparation, analysis, and training workspace")
        subtitle.SetName("Chess Assistant workspace description")
        title_stack.Add(subtitle, 0)
        scroll_hint = wx.StaticText(
            panel,
            label="Tab through the workspace; press Ctrl+K to find and run any action.",
        )
        scroll_hint.SetName("Keyboard instructions for scrolling the main workspace and searching all commands")
        title_stack.Add(scroll_hint, 0, wx.TOP, 3)
        title_row.Add(title_stack, 0, wx.EXPAND)
        self.dashboard_button = wx.Button(panel, label="Workspace dashboard")
        self.dashboard_button.SetName("Open workspace dashboard and current chess activity")
        self.dashboard_button.Bind(wx.EVT_BUTTON, self._show_dashboard)
        title_row.Add(self.dashboard_button, 0, wx.ALIGN_RIGHT | wx.TOP, 8)
        root.Add(title_row, 0, wx.EXPAND | wx.ALL, 14)
        library_heading = wx.StaticText(panel, label="LIBRARY OVERVIEW")
        library_heading.SetName("Library overview section heading")
        root.Add(library_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)
        self.library_metrics = wx.Panel(panel)
        self.library_metrics.SetName("Chess library overview cards")
        metrics_row = wx.FlexGridSizer(rows=0, cols=3, vgap=7, hgap=8)
        for column in range(3):
            metrics_row.AddGrowableCol(column, 1)
        self._library_metric_values = {}
        for key, label in (("games", "Saved games"), ("players", "Players"),
                           ("reviewed_games", "Reviewed"),
                           ("games_needing_review", "Games needing review"),
                           ("opening_lines", "Saved lines"),
                           ("training_positions", "Exercises"), ("tournaments", "Events")):
            box = wx.StaticBoxSizer(wx.VERTICAL, self.library_metrics, label)
            value = wx.StaticText(box.GetStaticBox(), label="Loading")
            value.SetName(f"{label} in your chess library")
            value_font = value.GetFont()
            value_font.SetPointSize(max(value_font.GetPointSize() + 2, round(value_font.GetPointSize() * 1.2)))
            value_font.SetWeight(wx.FONTWEIGHT_BOLD)
            value.SetFont(value_font)
            box.Add(value, 0, wx.ALL, 8)
            metrics_row.Add(box, 1, wx.EXPAND)
            self._library_metric_values[key] = value
        self.library_metrics.SetSizer(metrics_row)
        self._update_library_metrics()
        root.Add(self.library_metrics, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        next_step = wx.StaticBoxSizer(wx.HORIZONTAL, panel, "Recommended next step")
        self.main_recommendation_summary = wx.StaticText(
            next_step.GetStaticBox(), label="Checking your chess library…"
        )
        self.main_recommendation_summary.SetName(
            "Recommended next workflow based on saved games, reviews, training, and lesson progress"
        )
        next_step.Add(self.main_recommendation_summary, 1, wx.ALIGN_CENTER_VERTICAL | wx.ALL, 7)
        self.main_recommendation_button = wx.Button(next_step.GetStaticBox(), label="Checking…")
        self.main_recommendation_button.SetName("Recommended next workflow action; availability is being checked")
        self.main_recommendation_button.Disable()
        self.main_recommendation_button.Bind(wx.EVT_BUTTON, self._run_main_recommendation)
        next_step.Add(self.main_recommendation_button, 0, wx.ALIGN_CENTER_VERTICAL | wx.ALL, 5)
        root.Add(next_step, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        find_heading = wx.StaticText(panel, label="FIND AND ORGANIZE GAMES")
        find_heading.SetName("Find and organize games section heading")
        root.Add(find_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
        search_controls = wx.BoxSizer(wx.HORIZONTAL)
        self.search = wx.TextCtrl(panel, style=wx.TE_PROCESS_ENTER)
        self.search.SetName("Search games by player, opening, or ECO code")
        self.search.SetHint("Search by player, opening, or ECO code")
        self.search.Bind(wx.EVT_TEXT_ENTER, self._search_games)
        search_controls.Add(self.search, 1, wx.RIGHT, 8)
        filters_button = wx.Button(panel, label="Filters…")
        filters_button.SetName("Filter saved games by results, rating, date, review status, tags, and tournament")
        filters_button.Bind(wx.EVT_BUTTON, self._configure_game_filters)
        search_controls.Add(filters_button, 0)
        root.Add(search_controls, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        controls = wx.GridSizer(rows=0, cols=4, vgap=4, hgap=8)
        self._main_library_action_grid = controls
        self.clear_filters_button = wx.Button(panel, label="Clear filters")
        self.clear_filters_button.SetName("Remove saved-game filters while keeping the text search")
        self.clear_filters_button.Bind(wx.EVT_BUTTON, self._clear_game_filters)
        self.clear_filters_button.Disable()
        controls.Add(self.clear_filters_button, 0, wx.EXPAND)
        self.reviewed_games_button = wx.Button(panel, label="Reviewed games")
        self.reviewed_games_button.SetName("Show games with a saved Stockfish move review")
        self.reviewed_games_button.Bind(wx.EVT_BUTTON, self._show_reviewed_games)
        controls.Add(self.reviewed_games_button, 0, wx.EXPAND)
        self.unreviewed_games_button = wx.Button(panel, label="Games needing review")
        self.unreviewed_games_button.SetName("Show imported games that do not yet have a saved Stockfish review")
        self.unreviewed_games_button.Bind(wx.EVT_BUTTON, self._show_unreviewed_games)
        controls.Add(self.unreviewed_games_button, 0, wx.EXPAND)
        self.import_button = wx.Button(panel, label="Import PGN…")
        self.import_button.Bind(wx.EVT_BUTTON, self._import_pgn)
        controls.Add(self.import_button, 0, wx.EXPAND)
        compare_players_button = wx.Button(panel, label="Compare players…")
        compare_players_button.SetName("Compare two players across games in the library")
        compare_players_button.Bind(wx.EVT_BUTTON, self._compare_players)
        controls.Add(compare_players_button, 0, wx.EXPAND)
        board_editor_button = wx.Button(panel, label="Board editor…")
        board_editor_button.SetName(
            "Open the shared accessible board editor from the starting position or a legal FEN"
        )
        board_editor_button.Bind(wx.EVT_BUTTON, self._open_board_editor)
        controls.Add(board_editor_button, 0, wx.EXPAND)
        self._main_library_action_cell_width = max(
            1, (controls.CalcMin()[0] - 8 * 3) // 4
        )
        root.Add(controls, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self.filter_summary = wx.StaticText(panel, label="Active filters: none.")
        self.filter_summary.SetName("Current saved-game filters and search summary")
        root.Add(self.filter_summary, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        workspace_heading = wx.StaticText(panel, label="WORKSPACES")
        workspace_heading.SetName("Chess workspaces grouped by learning, play, review, preparation, and improvement")
        root.Add(workspace_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
        workflow_map = wx.StaticText(
            panel,
            label=("Connected workflows: game library → review → reports and exercises; "
                   "openings → repertoire → practice; tournament rounds → opponent preparation → game review."),
        )
        workflow_map.SetName("How game review, training, opening preparation, tournaments, and opponent research connect")
        self.workflow_map = workflow_map
        root.Add(workflow_map, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 8)
        workspace_grid = wx.GridSizer(rows=0, cols=2, vgap=8, hgap=8)
        self._main_workspace_grid = workspace_grid
        self.main_workspace_action_buttons = {}
        self.workspace_action_groups = {}
        for group_name, items in (
            ("Learn and study", (
                ("Teach me", "Learn chess through guided lessons and accessible practice", self._show_teach_me),
                ("Study tools", "Open Lichess puzzles, the Masters database, and chess books", self._show_study_resources),
                ("My study lines", "Open saved opening study lines and practice them", self._show_saved_repertoire),
                ("Opening performance", "Explore opening performance in imported games", self._show_opening_explorer),
                ("Training workspace", "Practice saved chess exercises", self._show_training_workspace),
            )),
            ("Play and analyze", (
                ("Play vs engine", "Start a chess game against the configured UCI engine", self._play_stockfish_game),
                ("Board editor", "Analyze or play a legal position from its FEN on the shared accessible board", self._open_board_editor),
                ("Monitor Lichess", "Monitor a Lichess game or broadcast and review its verified live position", self._start_lichess_monitor),
            )),
            ("Review and library", (
                ("Reviewed games", "Find saved games with Stockfish move-by-move reviews", self._show_reviewed_games),
                ("Games needing review", "Find saved games without a Stockfish move-by-move review", self._show_unreviewed_games),
            )),
            ("Prepare and improve", (
                ("Chess intelligence", "Open on-device move prediction, player models, training insights, and opponent preparation", self._show_local_chess_intelligence),
                ("Tournament desk", "Prepare for opponents and track tournament rounds", self._show_tournament_workspace),
                ("Historical statistics", "Compare results and performance trends from imported games", self._show_historical_stats),
                ("Coach notes and goals", "Review personal chess notes, goals, and game-linked progress", self._show_coach_journal),
            )),
        ):
            group = wx.StaticBoxSizer(wx.VERTICAL, panel, group_name)
            group.GetStaticBox().SetName(f"Main-window workspace group: {group_name}")
            actions = wx.GridSizer(rows=0, cols=2, vgap=4, hgap=6)
            group_buttons = []
            for label, accessible_name, handler in items:
                button = wx.Button(group.GetStaticBox(), label=label)
                button.SetName(accessible_name)
                button.Bind(wx.EVT_BUTTON, handler)
                actions.Add(button, 0, wx.EXPAND)
                self.main_workspace_action_buttons[label] = button
                group_buttons.append(button)
            group.Add(actions, 0, wx.ALL | wx.EXPAND, 5)
            workspace_grid.Add(group, 1, wx.EXPAND)
            self.workspace_action_groups[group_name] = tuple(group_buttons)
        self._main_workspace_group_min_width = max(
            (group.CalcMin()[0] for group in workspace_grid.GetChildren() if group.IsSizer()), default=1
        )
        root.Add(workspace_grid, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        games_heading = wx.StaticText(panel, label="YOUR GAMES")
        games_heading.SetName("Your saved games section heading")
        root.Add(games_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
        self.games = wx.ListCtrl(panel, style=wx.LC_REPORT)
        self.games.SetName("Saved chess games")
        self.games.SetMinSize((320, 180))
        for index, (label, width) in enumerate((("White", 150), ("Black", 150), ("Date", 100),
                                                 ("Result", 80), ("Opening", 220), ("Tags", 180))):
            self.games.InsertColumn(index, label, width=width)
        self.games.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self._open_game)
        self.games.Bind(wx.EVT_LIST_ITEM_SELECTED, self._update_game_action_states)
        self.games.Bind(wx.EVT_LIST_ITEM_DESELECTED, self._update_game_action_states)
        self.games.Bind(wx.EVT_CHAR_HOOK, self._on_game_library_shortcut)
        root.Add(self.games, 1, wx.EXPAND | wx.ALL, 10)
        selection_actions = wx.StaticBoxSizer(wx.VERTICAL, panel, "Selected game actions")
        self.library_action_shortcut_help = wx.StaticText(
            selection_actions.GetStaticBox(),
            label=("Shortcuts: Enter opens one game; Ctrl+Shift+R reports; Ctrl+Shift+C compares; "
                   "Ctrl+Shift+G organizes; Ctrl+Shift+E exports; Ctrl+Shift+T prepares for an opponent."),
        )
        self.library_action_shortcut_help.SetName("Keyboard shortcuts for selected game actions")
        self.library_action_shortcut_help.Wrap(460)
        selection_actions.Add(self.library_action_shortcut_help, 0, wx.ALL, 6)
        self.selection_summary = wx.StaticText(selection_actions.GetStaticBox(), label="No games selected")
        self.selection_summary.SetName("Number of selected games and available library actions")
        selection_actions.Add(self.selection_summary, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        selection_row = wx.FlexGridSizer(rows=0, cols=2, vgap=4, hgap=8)
        selection_row.AddGrowableCol(0, 1)
        selection_row.AddGrowableCol(1, 1)
        self.open_selected_button = wx.Button(selection_actions.GetStaticBox(), label="Open and review")
        self.open_selected_button.SetName("Open the selected game on the accessible review board")
        self.open_selected_button.Bind(wx.EVT_BUTTON, self._open_game)
        selection_row.Add(self.open_selected_button, 0, wx.EXPAND)
        self.report_selected_button = wx.Button(selection_actions.GetStaticBox(), label="Game report")
        self.report_selected_button.SetName("Create an AI and Stockfish report for the selected game")
        self.report_selected_button.Bind(wx.EVT_BUTTON, self._create_selected_game_report)
        selection_row.Add(self.report_selected_button, 0, wx.EXPAND)
        self.compare_selected_button = wx.Button(selection_actions.GetStaticBox(), label="Compare games")
        self.compare_selected_button.SetName("Compare two or more selected games")
        self.compare_selected_button.Bind(wx.EVT_BUTTON, self._compare_selected_games)
        selection_row.Add(self.compare_selected_button, 0, wx.EXPAND)
        self.organize_selected_button = wx.Button(selection_actions.GetStaticBox(), label="Tag and organize")
        self.organize_selected_button.SetName("Add tags and organize the selected games into collections")
        self.organize_selected_button.Bind(wx.EVT_BUTTON, self._organize_selected_games)
        selection_row.Add(self.organize_selected_button, 0, wx.EXPAND)
        self.export_selected_button = wx.Button(selection_actions.GetStaticBox(), label="Export PGN")
        self.export_selected_button.SetName("Export selected games as a PGN file")
        self.export_selected_button.Bind(wx.EVT_BUTTON, self._export_selected)
        selection_row.Add(self.export_selected_button, 0, wx.EXPAND)
        self.prepare_selected_button = wx.Button(selection_actions.GetStaticBox(), label="Tournament preparation")
        self.prepare_selected_button.SetName("Prepare for the selected game's opponent and track tournament rounds")
        self.prepare_selected_button.Bind(wx.EVT_BUTTON, self._show_tournament_workspace)
        selection_row.Add(self.prepare_selected_button, 0, wx.EXPAND)
        selection_actions.Add(selection_row, 0, wx.EXPAND | wx.ALL, 6)
        root.Add(selection_actions, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 10)
        paging = wx.BoxSizer(wx.HORIZONTAL)
        self.previous_games_page = wx.Button(panel, label="Previous 200 games")
        self.previous_games_page.Bind(wx.EVT_BUTTON, self._previous_games_page)
        paging.Add(self.previous_games_page, 0, wx.RIGHT, 8)
        self.game_page_label = wx.StaticText(panel, label="Page 1")
        paging.Add(self.game_page_label, 1, wx.ALIGN_CENTER_VERTICAL)
        self.next_games_page = wx.Button(panel, label="Next 200 games")
        self.next_games_page.Bind(wx.EVT_BUTTON, self._next_games_page)
        paging.Add(self.next_games_page, 0, wx.LEFT, 8)
        root.Add(paging, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self.status = StatusOutput(panel, label="Ready. Import a PGN file or search saved games.")
        root.Add(self.status, 0, wx.EXPAND | wx.ALL, 10)
        panel.SetSizer(root)
        panel.FitInside()
        panel.Bind(wx.EVT_SIZE, self._on_main_workspace_size)
        self.Bind(wx.EVT_SIZE, self._on_main_workspace_size)
        self._update_main_workspace_responsive_layout()
        menu_bar = wx.MenuBar()
        file_menu = wx.Menu()
        library_menu = wx.Menu()
        play_menu = wx.Menu()
        study_menu = wx.Menu()
        live_menu = wx.Menu()
        settings_menu = wx.Menu()
        help_menu = wx.Menu()
        import_item = file_menu.Append(wx.ID_OPEN, "Import PGN…\tCtrl+O")
        clipboard_import_item = file_menu.Append(wx.ID_ANY, "Import PGN from clipboard…")
        self._pgn_import_items = (import_item, clipboard_import_item)
        start_recording_item = file_menu.Append(wx.ID_ANY, "Start manual game recording…")
        resume_recording_item = file_menu.Append(wx.ID_ANY, "Resume manual game recording…")
        lichess_item = file_menu.Append(wx.ID_ANY, "Import Lichess game, study, or broadcast by URL…")
        engine_item = play_menu.Append(wx.ID_ANY, "Select analysis UCI engine…")
        self._engine_selection_item = engine_item
        self._engine_probe_item = play_menu.Append(wx.ID_ANY, "Test configured UCI engine…")
        self._engine_probe_item.Enable(bool(self.database.get_setting("engine.path", "")))
        self._play_stockfish_item = play_menu.Append(wx.ID_ANY, "Play a game against the engine…\tF5")
        engine_settings_item = play_menu.Append(wx.ID_ANY, "Analysis engine settings…")
        username_item = live_menu.Append(wx.ID_ANY, "Configure Lichess account…")
        self._lichess_item = lichess_item
        self._lichess_history_item = live_menu.Append(wx.ID_ANY, "Import Lichess game history…")
        self._lichess_monitor_item = live_menu.Append(wx.ID_ANY, "Monitor Lichess public game moves…")
        self._lichess_monitor_stop_item = live_menu.Append(wx.ID_ANY, "Stop Lichess move monitoring")
        self._lichess_monitor_stop_item.Enable(False)
        self._spectator_analysis_item = live_menu.AppendCheckItem(
            wx.ID_ANY, "Stockfish analysis for verified spectator positions"
        )
        spectator_enabled = _spectator_analysis_enabled(self.database)
        self._spectator_analysis_item.Check(spectator_enabled)
        self._spectator_analysis_item.Enable(_analysis_engine_configured(self.database))
        self._live_commentary_item = live_menu.AppendCheckItem(
            wx.ID_ANY, "AI commentary for local and spectator live moves"
        )
        self._live_commentary_item.Check(self.database.get_setting("ai.live_commentary_enabled", "false").casefold() == "true")
        self._live_announcements_item = live_menu.AppendCheckItem(wx.ID_ANY, "Announce live game updates")
        self._live_announcements_item.Check(_live_announcements_enabled(self.database))
        self._postgame_review_stop_item = live_menu.Append(wx.ID_ANY, "Cancel automatic post-game review")
        self._postgame_review_stop_item.Enable(False)
        ai_item = play_menu.Append(wx.ID_ANY, "Configure AI coach…")
        coaching_history_item = play_menu.Append(wx.ID_ANY, "AI coaching history…")
        export_item = file_menu.Append(wx.ID_ANY, "Export selected game(s) as PGN…")
        game_report_item = play_menu.Append(wx.ID_ANY, "Create AI + Stockfish report for selected game…")
        train_opponent_item = play_menu.Append(wx.ID_ANY, "Train/update local opponent style model…")
        on_device_settings_item = play_menu.Append(wx.ID_ANY, "On-device intelligence settings…")
        compare_item = library_menu.Append(wx.ID_ANY, "Compare selected games…")
        organize_item = library_menu.Append(wx.ID_ANY, "Tag and organize selected games…")
        deduplicate_item = library_menu.Append(wx.ID_ANY, "Find and merge duplicate games…")
        training_item = study_menu.Append(wx.ID_ANY, "Training workspace…\tCtrl+T")
        tournament_item = study_menu.Append(wx.ID_ANY, "Tournament preparation and rounds…\tCtrl+Shift+T")
        journal_item = study_menu.Append(wx.ID_ANY, "Personal coach notes and goals…")
        filter_item = library_menu.Append(wx.ID_ANY, "Filter saved games…")
        position_search_item = library_menu.Append(wx.ID_ANY, "Search library by chess position…")
        clear_filter_item = library_menu.Append(wx.ID_ANY, "Clear game filters")
        self._clear_filter_item = clear_filter_item
        reviewed_games_item = library_menu.Append(wx.ID_ANY, "Show games with saved Stockfish reviews")
        unreviewed_games_item = library_menu.Append(wx.ID_ANY, "Show games needing Stockfish review")
        delete_item = library_menu.Append(wx.ID_ANY, "Delete selected game…")
        self._selection_menu_items = {
            "export": export_item,
            "report": game_report_item,
            "compare": compare_item,
            "organize": organize_item,
            "delete": delete_item,
        }
        backup_item = library_menu.Append(wx.ID_ANY, "Back up game library…")
        restore_item = library_menu.Append(wx.ID_ANY, "Restore game library from backup…")
        database_location_item = library_menu.Append(wx.ID_ANY, "Change game library location…")
        self._database_maintenance_item = library_menu.Append(wx.ID_ANY, "Check and maintain game library…")
        history_item = library_menu.Append(wx.ID_ANY, "Historical statistics…")
        opening_item = library_menu.Append(wx.ID_ANY, "Opening performance from saved games…")
        dossier_item = library_menu.Append(wx.ID_ANY, "Player dossier and name aliases…")
        save_search_item = library_menu.Append(wx.ID_ANY, "Save current library search…")
        load_search_item = library_menu.Append(wx.ID_ANY, "Load saved library search…")
        delete_search_item = library_menu.Append(wx.ID_ANY, "Delete saved library search…")
        motif_item = library_menu.Append(wx.ID_ANY, "Search games by move motif…")
        board_editor_item = library_menu.Append(wx.ID_ANY, "Open position board editor…")
        teach_item = study_menu.Append(wx.ID_ANY, "Teach me: guided chess lessons…")
        study_resources_item = study_menu.Append(wx.ID_ANY, "Study tools: Lichess puzzles, Masters, and chess books…\tCtrl+Shift+L")
        saved_repertoire_item = study_menu.Append(wx.ID_ANY, "My study lines and practice…")
        thresholds_item = play_menu.Append(wx.ID_ANY, "Game analysis thresholds…")
        position_style_item = study_menu.Append(wx.ID_ANY, "Position announcement style…")
        move_style_item = study_menu.Append(wx.ID_ANY, "Move announcement style…")
        speech_settings_item = settings_menu.Append(wx.ID_ANY, "Speech and accessibility settings…")
        general_settings_item = settings_menu.Append(wx.ID_ANY, "General settings…")
        settings_center_item = settings_menu.Append(wx.ID_ANY, "Settings center: all categories…")
        board_shortcuts_item = settings_menu.Append(wx.ID_ANY, "Board keyboard shortcuts…")
        windows_shortcuts_item = settings_menu.Append(wx.ID_ANY, "Windows global shortcuts…")
        self._command_palette_item = help_menu.Append(wx.ID_ANY, "Find a command…\tCtrl+K")
        diagnostics_item = help_menu.Append(wx.ID_ANY, "Run diagnostics…")
        dashboard_item = help_menu.Append(wx.ID_ANY, "Dashboard…")
        file_menu.AppendSeparator()
        file_menu.Append(wx.ID_EXIT, "Exit\tAlt+F4")
        self.Bind(wx.EVT_MENU, self._import_pgn, import_item)
        self.Bind(wx.EVT_MENU, self._import_clipboard_pgn, clipboard_import_item)
        self.Bind(wx.EVT_MENU, self._start_manual_recording, start_recording_item)
        self.Bind(wx.EVT_MENU, self._resume_manual_recording, resume_recording_item)
        self.Bind(wx.EVT_MENU, self._import_lichess, lichess_item)
        self.Bind(wx.EVT_MENU, lambda event: self._show_settings_center(event, "Engine & analysis"), engine_item)
        self.Bind(wx.EVT_MENU, self._test_engine_path, self._engine_probe_item)
        self.Bind(wx.EVT_MENU, self._play_stockfish_game, self._play_stockfish_item)
        self.Bind(wx.EVT_MENU, lambda event: self._show_settings_center(event, "Engine & analysis"), engine_settings_item)
        self.Bind(wx.EVT_MENU, lambda event: self._show_settings_center(event, "Lichess & live"), username_item)
        self.Bind(wx.EVT_MENU, self._import_lichess_history, self._lichess_history_item)
        self.Bind(wx.EVT_MENU, self._start_lichess_monitor, self._lichess_monitor_item)
        self.Bind(wx.EVT_MENU, self._stop_lichess_monitor, self._lichess_monitor_stop_item)
        self.Bind(wx.EVT_MENU, self._toggle_spectator_analysis, self._spectator_analysis_item)
        self.Bind(wx.EVT_MENU, self._toggle_live_commentary, self._live_commentary_item)
        self.Bind(wx.EVT_MENU, self._toggle_live_announcements, self._live_announcements_item)
        self.Bind(wx.EVT_MENU, self._cancel_postgame_review, self._postgame_review_stop_item)
        self.Bind(wx.EVT_MENU, lambda event: self._show_settings_center(event, "AI coach"), ai_item)
        self.Bind(wx.EVT_MENU, self._show_all_coaching_history, coaching_history_item)
        self.Bind(wx.EVT_MENU, self._export_selected, export_item)
        self.Bind(wx.EVT_MENU, self._create_selected_game_report, game_report_item)
        self.Bind(wx.EVT_MENU, self._train_opponent_style, train_opponent_item)
        self.Bind(wx.EVT_MENU, lambda event: self._show_settings_center(event, "On-device intelligence"), on_device_settings_item)
        self.Bind(wx.EVT_MENU, self._compare_selected_games, compare_item)
        self.Bind(wx.EVT_MENU, self._organize_selected_games, organize_item)
        self.Bind(wx.EVT_MENU, self._find_duplicate_games, deduplicate_item)
        self.Bind(wx.EVT_MENU, self._show_teach_me, teach_item)
        self.Bind(wx.EVT_MENU, self._show_training_workspace, training_item)
        self.Bind(wx.EVT_MENU, self._show_tournament_workspace, tournament_item)
        self.Bind(wx.EVT_MENU, self._show_coach_journal, journal_item)
        self.Bind(wx.EVT_MENU, self._configure_game_filters, filter_item)
        self.Bind(wx.EVT_MENU, self._search_database_position, position_search_item)
        self.Bind(wx.EVT_MENU, self._clear_game_filters, clear_filter_item)
        self.Bind(wx.EVT_MENU, self._show_reviewed_games, reviewed_games_item)
        self.Bind(wx.EVT_MENU, self._show_unreviewed_games, unreviewed_games_item)
        self.Bind(wx.EVT_MENU, self._delete_selected, delete_item)
        self.Bind(wx.EVT_MENU, self._backup_database, backup_item)
        self.Bind(wx.EVT_MENU, self._restore_database, restore_item)
        self.Bind(wx.EVT_MENU, self._change_database_location, database_location_item)
        self.Bind(wx.EVT_MENU, self._maintain_database, self._database_maintenance_item)
        self._history_stats_item = history_item
        self.Bind(wx.EVT_MENU, self._show_historical_stats, history_item)
        self.Bind(wx.EVT_MENU, self._show_opening_explorer, opening_item)
        self.Bind(wx.EVT_MENU, self._show_player_dossier, dossier_item)
        self.Bind(wx.EVT_MENU, self._save_library_search, save_search_item)
        self.Bind(wx.EVT_MENU, self._load_library_search, load_search_item)
        self.Bind(wx.EVT_MENU, self._delete_library_search, delete_search_item)
        self.Bind(wx.EVT_MENU, self._search_library_motif, motif_item)
        self.Bind(wx.EVT_MENU, self._open_board_editor, board_editor_item)
        self.Bind(wx.EVT_MENU, self._show_study_resources, study_resources_item)
        self.Bind(wx.EVT_MENU, self._show_saved_repertoire, saved_repertoire_item)
        self.Bind(wx.EVT_MENU, lambda event: self._show_settings_center(event, "Engine & analysis"), thresholds_item)
        self.Bind(wx.EVT_MENU, lambda event: self._show_settings_center(event, "General & access"), position_style_item)
        self.Bind(wx.EVT_MENU, lambda event: self._show_settings_center(event, "General & access"), move_style_item)
        self.Bind(wx.EVT_MENU, lambda event: self._show_settings_center(event, "General & access"), speech_settings_item)
        self.Bind(wx.EVT_MENU, lambda event: self._show_settings_center(event, "General & access"), general_settings_item)
        self.Bind(wx.EVT_MENU, self._show_settings_center, settings_center_item)
        self.Bind(wx.EVT_MENU, lambda event: self._show_settings_center(event, "General & access"), board_shortcuts_item)
        self.Bind(wx.EVT_MENU, lambda event: self._show_settings_center(event, "General & access"), windows_shortcuts_item)
        self.Bind(wx.EVT_MENU, self._show_command_palette, self._command_palette_item)
        self.Bind(wx.EVT_MENU, self._show_diagnostics, diagnostics_item)
        self.Bind(wx.EVT_MENU, self._show_dashboard, dashboard_item)
        self.Bind(wx.EVT_MENU, lambda _event: self.Close(), id=wx.ID_EXIT)
        menu_bar.Append(file_menu, "&File")
        menu_bar.Append(library_menu, "&Library")
        menu_bar.Append(play_menu, "&Play and Analyze")
        menu_bar.Append(study_menu, "&Study and Train")
        menu_bar.Append(live_menu, "&Live Games")
        menu_bar.Append(settings_menu, "Se&ttings")
        menu_bar.Append(help_menu, "&Help")
        self.SetMenuBar(menu_bar)
        self.Bind(wx.EVT_CLOSE, self._close_database)
        self.Bind(wx.EVT_HOTKEY, self._on_windows_hotkey)
        self._refresh_games()
        self._update_game_action_states()
        _ensure_accessible_names(self)
        _bind_key_releases(self)
        self._register_windows_hotkeys()
        self.Centre()
        self.search.SetFocus()

    def _close_database(self, event):
        if (self._restore_in_progress or self._history_import_in_progress or self._history_stats_in_progress
                or self._database_maintenance_in_progress
                or self._pgn_import_in_progress
                or (self._auto_player_learning_thread is not None
                    and self._auto_player_learning_thread.is_alive())
                or getattr(self, "_postgame_review_in_progress", False)) and event.CanVeto():
            task = ("post-game review" if getattr(self, "_postgame_review_in_progress", False) else
                    "automatic player learning" if (self._auto_player_learning_thread is not None
                    and self._auto_player_learning_thread.is_alive()) else
                    "PGN import" if self._pgn_import_in_progress else
                    "historical statistics" if self._history_stats_in_progress else
                    "database maintenance" if self._database_maintenance_in_progress else
                    "history import" if self._history_import_in_progress else "library restore")
            self.status.SetLabel(f"Wait for {task} to finish before closing.")
            self.announce_to_screen_reader(f"Wait for {task} to finish before closing.")
            event.Veto()
            return
        self._closing = True
        for hotkey_id in self._registered_windows_hotkeys:
            try:
                self.UnregisterHotKey(hotkey_id)
            except RuntimeError:
                log.debug("Could not unregister Windows shortcut %s", hotkey_id, exc_info=True)
        self._registered_windows_hotkeys = []
        if self._lichess_monitor_stop is not None:
            self._lichess_monitor_stop.set()
            self._lichess_monitor_client.close_stream()
        self._spectator_analysis_stop.set()
        self._live_commentary_stop.set()
        try:
            self._live_commentary_queue.put_nowait(None)
        except queue.Full:
            pass
        if self._spectator_analysis_active is not None:
            self._spectator_analysis_active[1].set()
        self.database.close()
        event.Skip()

    def _show_diagnostics(self, _event):
        TextDisplayDialog(self, "Chess Assistant diagnostics", collect_diagnostics(self.database)).ShowModal()

    def _menu_command_catalog(self):
        """Return every menu action and preserve whether it is currently available."""
        catalog = []
        # These library actions have direct accelerator bindings handled by the
        # selection shortcut router, rather than wx menu accelerators. Keep the
        # same shortcuts discoverable and searchable from Ctrl+K.
        selection_shortcuts = {
            self._selection_menu_items[name].GetId(): shortcut
            for name, shortcut in {
                "report": "Ctrl+Shift+R",
                "compare": "Ctrl+Shift+C",
                "organize": "Ctrl+Shift+G",
                "export": "Ctrl+Shift+E",
            }.items()
        }
        selection_actions = {
            self._selection_menu_items[name].GetId(): name
            for name in ("export", "report", "compare", "organize", "delete")
        }
        selected_count = len(self._selected_game_ids())

        def unavailable_reason(item):
            action = selection_actions.get(item.GetId())
            if action in {"report", "delete"}:
                if selected_count == 0:
                    return "Select exactly one saved game first."
                if selected_count != 1:
                    return "Select exactly one saved game; clear the multi-selection first."
            elif action == "compare" and selected_count < 2:
                return "Select at least two saved games to compare."
            elif action in {"export", "organize"} and selected_count == 0:
                return "Select one or more saved games first."
            elif item.GetId() == self._clear_filter_item.GetId() and not self._game_filters:
                return "There are no active filters to clear."
            return "This action is unavailable in the current workspace state."

        def collect(menu, path):
            for item in menu.GetMenuItems():
                if item.IsSeparator():
                    continue
                complete_label = item.GetItemLabel()
                label_parts = complete_label.split(chr(9), 1)
                label = label_parts[0].replace("&", "").strip()
                shortcut = label_parts[1].strip() if len(label_parts) > 1 else ""
                shortcut = shortcut or selection_shortcuts.get(item.GetId(), "")
                submenu = item.GetSubMenu()
                if submenu is not None:
                    collect(submenu, f"{path} / {label}")
                elif (item.GetId() != wx.ID_NONE
                      and item.GetId() != self._command_palette_item.GetId()):
                    enabled = item.IsEnabled()
                    availability = "" if enabled else f" Unavailable: {unavailable_reason(item)}"
                    catalog.append(CommandPaletteEntry(
                        path, label, item.GetId(), path.split(" / ", 1)[0],
                        f"Open {label} from {path}.{availability}", enabled=enabled,
                        shortcut=shortcut,
                    ))

        for index in range(self.GetMenuBar().GetMenuCount()):
            label = self.GetMenuBar().GetMenuLabel(index).replace("&", "").strip()
            collect(self.GetMenuBar().GetMenu(index), label)
        return catalog

    def _show_command_palette(self, _event=None):
        _open_command_palette(self)

    def _restart_from_command_center(self, owner):
        if owner is not self or self._active_game_viewer is not None or self._stockfish_game_frame is not None:
            message = "Close the active board and return to the main window before restarting, so the current game is not interrupted."
            self.announce_to_screen_reader(message)
            return message
        busy = (self._restore_in_progress or self._history_import_in_progress
                or self._history_stats_in_progress or self._database_maintenance_in_progress
                or self._pgn_import_in_progress
                or (self._auto_player_learning_thread is not None
                    and self._auto_player_learning_thread.is_alive())
                or getattr(self, "_postgame_review_in_progress", False))
        if busy:
            message = "Wait for the current library task to finish before restarting Chess Assistant."
            self.announce_to_screen_reader(message)
            return message
        if wx.MessageBox(
            "Restart Chess Assistant now? The current library will close and reopen with its saved data.",
            "Restart Chess Assistant", wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION, self,
        ) != wx.YES:
            return "Restart cancelled."
        command = ([sys.executable, *sys.argv[1:]] if getattr(sys, "frozen", False)
                   else [sys.executable, *sys.argv])
        try:
            subprocess.Popen(
                command,
                cwd=str(Path(sys.argv[0]).resolve().parent),
                close_fds=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            message = f"Could not restart Chess Assistant: {exc}"
            self.announce_to_screen_reader(message)
            return message
        self.Close()
        return "Restarting Chess Assistant."

    def _show_all_coaching_history(self, _event):
        sessions = self.database.get_recent_coaching_sessions()
        if not sessions:
            wx.MessageBox("No AI coaching sessions have been saved yet.", "AI coaching history",
                          wx.OK | wx.ICON_INFORMATION, self)
            return
        lines = []
        for session in sessions:
            game_label = f"game {session['game_id']}" if session["game_id"] is not None else "live position"
            lines.append(
                f"{session['created_at']}. {game_label}, ply {session['ply'] or 0}.\n"
                f"Question: {session['question']}\nAI response: {session['answer']}"
            )
        dialog = TextDisplayDialog(self, "AI coaching history", "\n\n".join(lines))
        dialog.ShowModal()
        dialog.Destroy()

    def _show_dashboard(self, _event=None):
        """Show an accessible, evidence-based snapshot of current assistant state."""
        lines = []
        recent_game = self._workspace_recent_game
        monitor_active = self._lichess_monitor_stop is not None
        connections = []
        if monitor_active:
            feed_mode = (self._live_game_snapshot or {}).get("feed_mode")
            connections.append("Lichess real-time position stream" if feed_mode == "realtime"
                               else "Lichess public game stream")
        lines.append(f"Connection status: {'Connected to ' + ' and '.join(connections) if connections else 'Not connected to a live game'}.")
        live_game = self._live_game_snapshot if monitor_active else None
        if live_game:
            white = live_game.get("white") or "Unknown"
            black = live_game.get("black") or "Unknown"
            player_color = live_game.get("player_color") or "unknown"
            lines.append(
                f"Live monitored game {live_game['game_id']}: {white} as White versus {black} as Black; "
                f"your color {player_color}; status {live_game.get('status') or 'unknown'}; "
                f"{live_game.get('move_count', 0)} verified move update(s) received."
            )
            if live_game.get("fen"):
                live_board = chess.Board(live_game["fen"])
                source = ("authenticated real-time stream" if live_game.get("feed_mode") == "realtime"
                          else "live broadcast stream" if live_game.get("feed_mode") == "broadcast"
                          else "public feed delayed by three moves")
                lines.append(f"Current live position from the {source}: {describe_position(live_board)}")
            else:
                lines.append("Current live position: waiting for the first validated position update.")
            clocks = []
            for color, key in (("White", "white_clock_ms"), ("Black", "black_clock_ms")):
                milliseconds = live_game.get(key)
                if isinstance(milliseconds, int) and milliseconds >= 0:
                    seconds = milliseconds // 1000
                    clocks.append(f"{color} {seconds // 60}:{seconds % 60:02d}")
            if clocks:
                lines.append("Last streamed clock values: " + "; ".join(clocks) + ".")
            if live_game.get("is_account_player") is True:
                lines.append("Your account is a player in this game. Live engine advice is unavailable during your active game.")
            elif live_game.get("is_account_player") is False:
                enabled = _spectator_analysis_enabled(self.database)
                lines.append("Verified spectator game. Stockfish analysis is " + ("enabled." if enabled else "disabled in Settings."))
                if enabled:
                    lines.extend(_dashboard_spectator_analysis(live_game, "Live game"))
            else:
                lines.append("Player identity is not verified. Engine evaluations and move advice remain disabled.")
        selection = self.games.GetFirstSelected()
        game = None
        if selection != -1:
            game = self.database.get_game(self.games.GetItemData(selection))
        if game is None:
            lines.append("Selected saved game: none.")
            lines.append("Selected saved-game position and opening: unavailable.")
            lines.append("Saved-game Stockfish evaluation, best move, and candidates: unavailable until a game is selected and analyzed.")
        else:
            username = (self.database.get_setting("lichess.username", "divine-9552") or "").strip()
            color = "White" if (game.get("white") or "").casefold() == username.casefold() and username else (
                "Black" if (game.get("black") or "").casefold() == username.casefold() and username else "unknown")
            lines.append(f"Selected saved game: {game.get('white') or 'Unknown'} as White versus {game.get('black') or 'Unknown'} as Black; result {game.get('result') or 'unknown'}; your color {color}.")
            fen = game.get("final_fen")
            if fen:
                lines.append(f"Selected saved-game position: {describe_position(fen)}")
                opening = recognize_position(fen)
                if opening:
                    lines.append(f"Selected saved-game opening: verified database match, {opening.name}, ECO {opening.eco}.")
                elif (game.get("opening") or "").strip() not in {"", "-", "?"}:
                    lines.append(f"Selected saved-game opening: no database position match; PGN header says {game['opening']} (ECO {game.get('eco') or 'not recorded'}).")
                else:
                    lines.append("Selected saved-game opening: no database position match and no PGN opening header.")
            else:
                lines.append("Selected saved-game position and opening: unavailable; saved game has no final position.")
            ply = int(game.get("move_count") or 0)
            candidates = self.database.get_analysis_candidates(game["id"], ply)
            if candidates:
                first = candidates[0]
                score = f"mate in {first['mate_plies']}" if first["mate_plies"] is not None else (
                    _spoken_evaluation(f"{(first['score_cp'] or 0) / 100:+.2f}") if first["score_cp"] is not None else "score unavailable")
                lines.append(f"Selected saved game's latest Stockfish result at final position: best candidate {first['san']}, {score}; depth {first['depth']}; {len(candidates)} candidate(s).")
            else:
                lines.append("Selected saved-game Stockfish evaluation, best move, and candidates: no analysis saved for the final position.")
        session_count = self._workspace_open_recording_count
        record_state = (f"{session_count} manual recording session(s) open" if session_count
                        else "No manual recording in progress")
        active_recording_sources = []
        if monitor_active:
            active_recording_sources.append("Lichess game monitor active")
        recording_suffix = "; " + "; ".join(active_recording_sources) if active_recording_sources else ""
        lines.append(f"Recording status: {record_state}{recording_suffix}.")
        try:
            ai_key_present = bool(CredentialStore().get("openai_api_key"))
        except (OSError, RuntimeError):
            ai_key_present = False
        model = (self.database.get_setting("ai.model", "") or "").strip()
        lines.append(f"AI connection status: {'configured' if model and ai_key_present else 'not configured'}{f' (model {model})' if model else ''}.")
        try:
            health = self.database.get_health_summary()
            lines.append(f"Database file: {self.database.path}.")
            lines.append(f"Database status: integrity {health['integrity']}; schema {health['schema_version']}; {health['game_count']} saved games.")
        except sqlite3.Error as exc:
            lines.append(f"Database status: unable to read health information ({type(exc).__name__}).")
        current_snapshot = self._live_game_snapshot if monitor_active else None
        dialog = DashboardDialog(self, "Chess assistant dashboard", "\n\n".join(lines),
                                 fen=(current_snapshot or {}).get("fen"), live_frame=self,
                                 metrics=self._workspace_metrics if self._metrics_loaded else None,
                                 recent_game=recent_game, has_open_recordings=bool(session_count))
        dialog.ShowModal()
        dialog.Destroy()

    def _set_position_announcement_style(self, _event):
        self._show_settings_center(initial_tab="General & access")

    def _set_move_announcement_style(self, _event):
        self._show_settings_center(initial_tab="General & access")

    def _set_speech_settings(self, _event):
        self._show_settings_center(initial_tab="General & access")

    def _set_general_settings(self, _event):
        self._show_settings_center(initial_tab="General & access")

    def _show_settings_center(self, _event=None, initial_tab=None):
        dialog = SettingsCenterDialog(self, self, initial_tab=initial_tab)
        dialog.ShowModal()
        dialog.Destroy()

    def _set_board_shortcuts(self, _event):
        self._show_settings_center(initial_tab="General & access")

    def _set_windows_shortcuts(self, _event):
        self._show_settings_center(initial_tab="General & access")

    @staticmethod
    def _windows_hotkey_parts(shortcut):
        normalized = _normalize_shortcut(shortcut)
        parts = normalized.split("+")
        key = parts[-1]
        modifiers = 0
        if "ctrl" in parts:
            modifiers |= wx.MOD_CONTROL
        if "alt" in parts:
            modifiers |= wx.MOD_ALT
        if "shift" in parts:
            modifiers |= wx.MOD_SHIFT
        repeat_flag = getattr(wx, "MOD_NOREPEAT", 0)
        return modifiers | repeat_flag, ord(key.upper())

    def _register_windows_hotkeys(self):
        for hotkey_id in self._registered_windows_hotkeys:
            try:
                self.UnregisterHotKey(hotkey_id)
            except RuntimeError:
                pass
        self._registered_windows_hotkeys = []
        self._windows_hotkey_actions = {}
        if not hasattr(self, "RegisterHotKey"):
            return
        conflicts = []
        base_id = wx.ID_HIGHEST + 500
        for offset, (action, default) in enumerate(WINDOWS_SHORTCUT_DEFAULTS.items()):
            shortcut = self.database.get_setting(f"keyboard.global.{action}", default)
            hotkey_id = base_id + offset
            try:
                modifiers, key = self._windows_hotkey_parts(shortcut)
            except ValueError:
                shortcut = default
                modifiers, key = self._windows_hotkey_parts(shortcut)
            if self.RegisterHotKey(hotkey_id, modifiers, key):
                self._registered_windows_hotkeys.append(hotkey_id)
                self._windows_hotkey_actions[hotkey_id] = action
            else:
                conflicts.append(f"{WINDOWS_SHORTCUT_LABELS[action]} ({shortcut})")
        if conflicts and hasattr(self, "status"):
            log.warning("Windows global shortcuts could not be registered: %s", "; ".join(conflicts))
            self.status.SetLabel(
                "Some global shortcuts are already in use. Change them in Settings → General & access."
            )

    def _on_windows_hotkey(self, event):
        action = getattr(self, "_windows_hotkey_actions", {}).get(event.GetId())
        if action == "open":
            self.Show()
            self.Iconize(False)
            self.Raise()
            return
        action_map = {
            "analyze": "_analyze_position", "best": "_gesture_announce_best_move",
            "position": "_gesture_announce_position", "evaluation": "_gesture_announce_evaluation",
            "opening": "_gesture_announce_opening", "status": "_gesture_announce_game_status",
            "coach": "_ask_coach",
        }
        if action == "history":
            self._show_historical_stats(None)
        elif action in action_map:
            if not self.dispatch_game_action(action_map[action]):
                self.announce_to_screen_reader("Open a saved game or live dashboard to use this shortcut.")
        elif action == "commentary_toggle":
            self._live_commentary_item.Check(not self._live_commentary_item.IsChecked())
            self._toggle_live_commentary(None)
        elif action == "voice_move":
            frame = self._stockfish_game_frame
            if frame is None or frame._closing:
                self.announce_to_screen_reader("Start a local Stockfish game before using voice move input.")
            else:
                frame.start_voice_move()

    def _toggle_live_commentary(self, _event, *, persist=True):
        enabled = self._live_commentary_item.IsChecked()
        if persist:
            self.database.set_setting("ai.live_commentary_enabled", str(enabled).lower())
        local_game = self._stockfish_game_frame
        if local_game is not None and not local_game._closing:
            local_game.commentary_toggle.SetValue(enabled)
        if hasattr(self, "_active_game_viewer") and self._active_game_viewer is not None:
            try:
                viewer = self._active_game_viewer
                viewer.review_commentary.SetValue(enabled)
                self.database.set_setting("ai.review_commentary_enabled", str(enabled).lower())
                if enabled:
                    viewer._queue_review_commentary(max(0, viewer.move_list.GetSelection()))
            except (AttributeError, RuntimeError):
                pass
        self.announce_to_screen_reader(
            "Live AI commentary is enabled for local games and verified spectator games or broadcasts. "
            "It is disabled for your own active online game." if enabled
            else "Live AI commentary disabled."
        )

    def _live_commentary_worker(self):
        while not self._live_commentary_stop.is_set():
            payload = self._live_commentary_queue.get()
            if payload is None:
                return
            try:
                from .ai_coach import AICoach, CoachContext
                model = (self.database.get_setting("ai.model", "") or "").strip()
                api_key = CredentialStore().get("openai_api_key")
                if not model or not api_key:
                    raise RuntimeError("Configure the AI model and API key in Settings → Settings center → AI coach tab.")
                temperature = (self.database.get_setting("ai.temperature", "") or "").strip()
                prompt_preset = self.database.get_setting("ai.prompt_preset", "commentator") or "commentator"
                coach = AICoach(
                    api_key=api_key, model=model,
                    base_url=self.database.get_setting("ai.endpoint", "") or None,
                    timeout=min(15, int(self.database.get_setting("ai.timeout", "30"))),
                    temperature=float(temperature) if temperature else None,
                    max_output_tokens=min(120, int(self.database.get_setting("ai.max_output_tokens", "600"))),
                    streaming=self.database.get_setting("ai.streaming", "false").casefold() == "true",
                    custom_instructions=self.database.get_setting("ai.instructions", "") or "",
                    prompt_preset=prompt_preset,
                    detail_level=self.database.get_setting("ai.detail_level", "standard") or "standard",
                )
                context = CoachContext(
                    fen=payload["fen"], pgn=payload["pgn"],
                    player_color=payload.get("player_color"),
                    opening=payload.get("opening"),
                    engine_summary=payload.get("engine_summary"),
                )
                answer = coach.ask(
                    f"Briefly comment on move {payload['move_count']}: {payload['mover']} played {payload['san']}. "
                    "Use supplied Stockfish analysis only as evidence, and ground the observation in this position.",
                    context, concise=True,
                )
                wx.CallAfter(self._announce_live_commentary, payload, answer)
            except Exception as exc:
                log.warning("Live AI commentary failed (%s)", type(exc).__name__)
                wx.CallAfter(self._announce_live_commentary_error, payload, str(exc))

    def _announce_live_commentary(self, payload, text):
        if self._closing or self.IsBeingDeleted():
            return
        review_frame = payload.get("review_frame")
        if review_frame is not None:
            if (review_frame._closing or review_frame.IsBeingDeleted()
                    or not review_frame.review_commentary.GetValue()
                    or review_frame._review_selection_generation != payload.get("review_request_id")
                    or review_frame.move_list.GetSelection() != payload.get("move_count")):
                return
        elif not self._live_commentary_item.IsChecked():
            return
        local_target = payload.get("local_frame")
        if local_target is not None and (local_target._closing or local_target.IsBeingDeleted()):
            return
        if local_target is not None and local_target.board_state.fen() != payload.get("fen"):
            return
        if review_frame is None:
            snapshot_now = self._live_game_snapshot
            if snapshot_now and snapshot_now.get("game_id") == payload.get("game_id") and snapshot_now.get("fen") != payload.get("fen"):
                return
        announcement = f"Move {payload['move_count']}. {text.strip()}"
        snapshot = self._live_game_snapshot
        if snapshot and snapshot.get("fen") == payload.get("fen"):
            snapshot["last_ai_commentary"] = text
        if review_frame is not None:
            review_frame.ai_commentary_output.ChangeValue(announcement)
            review_frame._speak_commentary_with_piper(announcement)
            return
        local_frame = local_target or self._stockfish_game_frame
        if local_frame is not None and not local_frame._closing:
            local_frame.commentary_output.ChangeValue(announcement)
        self.status.SetLabel(announcement)
        self._speak_commentary_with_piper(announcement)

    def _announce_live_commentary_error(self, payload, message):
        review_frame = payload.get("review_frame")
        if review_frame is not None:
            if (review_frame._closing or review_frame.IsBeingDeleted()
                    or review_frame._review_selection_generation != payload.get("review_request_id")
                    or review_frame.move_list.GetSelection() != payload.get("move_count")):
                return
            error = f"AI commentary failed: {message}"
            review_frame.ai_commentary_output.ChangeValue(error)
            review_frame._speak_gesture_text(error)
            return
        if not self._closing and self._live_commentary_item.IsChecked():
            self.status.SetLabel(f"Live AI commentary paused: {message}")
            local_frame = payload.get("local_frame") or self._stockfish_game_frame
            if local_frame is not None and not local_frame._closing:
                local_frame.commentary_output.ChangeValue(f"Live AI commentary failed: {message}")
            if self._live_game_snapshot is not None:
                self._live_game_snapshot["last_ai_commentary"] = f"Commentary failed: {message}"
            self.announce_to_screen_reader(f"Live AI commentary failed: {message}", force=True)
            # A transient/provider error must not silently disable commentary
            # for every later move. Keep the user's opt-in and show the error.

    def _queue_ai_commentary(self, payload):
        enabled = payload.get("review_frame") is not None or self._live_commentary_item.IsChecked()
        if enabled and not self._live_commentary_stop.is_set():
            if payload.get("review_frame") is None:
                # Keep live commentary current instead of building a backlog.
                preserved = []
                while True:
                    try:
                        queued = self._live_commentary_queue.get_nowait()
                    except queue.Empty:
                        break
                    if queued is None or queued.get("review_frame") is not None:
                        preserved.append(queued)
                for queued in preserved:
                    self._live_commentary_queue.put_nowait(queued)
            self._live_commentary_queue.put_nowait(payload)
            return True
        return False

    def _speak_commentary_with_piper(self, text):
        mode = self.database.get_setting("accessibility.output_mode", "both")
        if mode not in {"both", "speech"}:
            return False
        priority = "now"
        from .accessibility import bundled_voice_asset
        voice_model = bundled_voice_asset("en_US-hfc_female-medium.onnx")
        if not voice_model.is_file():
            self.status.SetLabel("AI commentary was generated, but the bundled Piper voice model is missing.")
            return False
        queued = self._accessibility_output.announce_with_piper(
            text, priority=priority, voice_model=str(voice_model),
        )
        if not queued:
            self.status.SetLabel("AI commentary was generated, but Piper speech could not be queued.")
        return queued

    def _on_speech_error(self, engine, text, error):
        wx.CallAfter(self._finish_speech_error, engine, text, error)

    def _finish_speech_error(self, engine, text, error):
        if self._closing or self.IsBeingDeleted():
            return
        failure = f"{engine.upper()} speech failed: {error}"
        self.status.SetLabel(failure)

    def announce_to_screen_reader(self, text, *, force=False):
        """Send a non-blocking announcement through Windows accessibility output."""
        live_monitoring = self._lichess_monitor_stop is not None
        if live_monitoring and not _live_announcements_enabled(self.database) and not force:
            return False
        mode = self.database.get_setting("accessibility.output_mode")
        if mode not in {"both", "speech", "none"}:
            legacy_enabled = self.database.get_setting("accessibility.speech_enabled", "true")
            mode = "both" if (legacy_enabled or "true").casefold() == "true" else "none"
        if mode == "none":
            return False
        priority = self.database.get_setting("accessibility.announcement_priority", "normal")
        if priority not in {"normal", "next", "now"}:
            priority = "normal"
        external_announce = getattr(self, "nvda_announce", None)
        if callable(external_announce):
            external_announce(text, priority=priority)
            return True
        from .accessibility import bundled_voice_asset
        model_path = bundled_voice_asset("en_US-hfc_female-medium.onnx")
        tts_engine = self.database.get_setting("accessibility.tts_engine", "piper")
        return self._accessibility_output.announce(
            text, mode=mode, priority=priority, engine=tts_engine,
            voice_model=str(model_path) if model_path.is_file() else None,
        )

    def _refresh_games(self, _event=None):
        self._update_filter_summary()
        self.games.DeleteAllItems()
        page_size = self._game_library_page_size
        games = self.database.search_games(self.search.GetValue(), limit=page_size + 1,
                                           offset=self._game_library_page * page_size,
                                           **self._game_filters)
        has_next = len(games) > page_size
        games = games[:page_size]
        if not games and self._game_library_page:
            self._game_library_page -= 1
            return self._refresh_games()
        for game in games:
            row = self.games.InsertItem(self.games.GetItemCount(), game["white"] or "Unknown")
            for col, key in enumerate(("black", "date", "result", "opening", "tags"), 1):
                self.games.SetItem(row, col, game.get(key) or "")
            self.games.SetItemData(row, game["id"])
        self.previous_games_page.Enable(self._game_library_page > 0)
        self.next_games_page.Enable(has_next)
        self.game_page_label.SetLabel(
            f"Page {self._game_library_page + 1} · {len(games)} shown"
            + (" · more results available" if has_next else " · end of results")
        )
        visible_count = self.games.GetItemCount()
        if visible_count:
            page_status = "Use Next 200 games to continue." if has_next else "End of matching results."
            message = f"Showing {visible_count} games on this page. {page_status}"
        elif not self.search.GetValue().strip() and not self._game_filters:
            message = (
                "Your game library is empty. Import a PGN with File → Import PGN, or import a Lichess game, "
                "study, or broadcast from File → Import Lichess game, study, or broadcast by URL."
            )
        else:
            message = (
                "No games match the current search and filters. Edit the search, clear filters, or import more games."
            )
        self.status.SetLabel(message)
        self._update_game_action_states()

    def _update_game_action_states(self, _event=None):
        """Keep contextual library actions synchronized with the current selection."""
        selected_count = len(self._selected_game_ids())
        single_game = selected_count == 1
        has_games = selected_count > 0
        self.open_selected_button.Enable(single_game)
        self.report_selected_button.Enable(single_game)
        self.prepare_selected_button.Enable(single_game)
        self.compare_selected_button.Enable(selected_count >= 2)
        self.organize_selected_button.Enable(has_games)
        self.export_selected_button.Enable(has_games)
        for name, enabled in (
            ("export", has_games), ("report", single_game), ("compare", selected_count >= 2),
            ("organize", has_games), ("delete", single_game),
        ):
            item = getattr(self, "_selection_menu_items", {}).get(name)
            if item is not None:
                item.Enable(enabled)
        if selected_count == 0:
            summary = "No games selected"
        elif single_game:
            summary = "1 game selected · open, review, report, organize, export, or prepare"
        else:
            summary = f"{selected_count} games selected · compare, organize, or export"
        self.selection_summary.SetLabel(summary)

    def _update_filter_summary(self):
        """Show active library constraints beside search so narrow results stay explainable."""
        if not hasattr(self, "filter_summary"):
            return
        labels = {
            "result": {"1-0": "White won", "0-1": "Black won", "1/2-1/2": "Draw", "*": "Unfinished"},
            "rated": {True: "Rated", False: "Unrated", "unknown": "Rating unknown"},
            "reviewed": {True: "Has saved engine review", False: "No saved engine review"},
            "player_color": {"white": "My games as White", "black": "My games as Black"},
            "sort_by": {"date_desc": "Newest first", "date_asc": "Oldest first", "white": "White player",
                        "black": "Black player", "rating_desc": "Highest rating", "result": "Result", "opening": "Opening"},
        }
        active = []
        for key, label in (
            ("result", "Result"), ("rated", "Rated status"), ("reviewed", "Engine review"),
            ("date_from", "From"), ("date_to", "To"), ("min_rating", "Minimum rating"),
            ("max_rating", "Maximum rating"), ("time_control", "Time control"),
            ("player_color", "Color"), ("tag", "Tag"), ("collection_id", "Collection"),
            ("tournament_id", "Tournament"), ("sort_by", "Sort"),
        ):
            value = self._game_filters.get(key)
            if value is None or value == "" or (key == "sort_by" and value == "date_desc"):
                continue
            if key == "collection_id":
                value = next((item["name"] for item in self.database.get_collections()
                              if item["id"] == value), f"collection {value}")
            elif key == "tournament_id":
                value = next((item["name"] for item in self.database.get_tournaments()
                              if item["id"] == value), f"event {value}")
            else:
                value = labels.get(key, {}).get(value, value)
            active.append(f"{label}: {value}")
        query = self.search.GetValue().strip()
        if query:
            active.insert(0, f"Search: {query[:160]}")
        message = ("Active filters: " + " · ".join(active) + ".") if active else "Active filters: none."
        if self.filter_summary.GetLabel() != message:
            self.filter_summary.SetLabel(message)
        self.clear_filters_button.Enable(bool(self._game_filters))
        clear_menu_item = getattr(self, "_clear_filter_item", None)
        if clear_menu_item is not None:
            clear_menu_item.Enable(bool(self._game_filters))

    def _update_library_metrics(self):
        if self._closing or self.IsBeingDeleted():
            return
        if self._metrics_refreshing:
            self._metrics_refresh_pending = True
            return
        self._metrics_refreshing = True

        def load_metrics():
            result = None
            error = None
            try:
                result = self.database.get_workspace_metrics()
            except Exception as exc:
                log.exception("Could not refresh chess library overview")
                error = exc
            try:
                recent_game = (self.database.search_games(limit=1, sort_by="date_desc") or [None])[0]
            except Exception:
                log.exception("Could not locate the most recent saved game for workspace recommendations")
                recent_game = None
            try:
                recording_count = len(self.database.get_open_recordings())
            except Exception:
                log.exception("Could not inspect unfinished recordings for workspace recommendations")
                recording_count = 0
            wx.CallAfter(self._finish_library_metrics, result, error, recent_game, recording_count)

        threading.Thread(target=load_metrics, name="library-overview", daemon=True).start()

    def _finish_library_metrics(self, metrics, error, recent_game=None, recording_count=0):
        self._metrics_refreshing = False
        if self._closing or self.IsBeingDeleted():
            return
        self._workspace_recent_game = recent_game
        self._workspace_open_recording_count = max(0, int(recording_count or 0))
        self._workspace_has_open_recordings = bool(self._workspace_open_recording_count)
        if metrics is not None:
            self._workspace_metrics = metrics
            self._metrics_loaded = True
            for key, control in self._library_metric_values.items():
                value = metrics.get(key)
                if key == "games_needing_review" and value is None:
                    value = _unreviewed_games_count(metrics)
                control.SetLabel(f"{int(value):,}" if value is not None else "Unavailable")
            self._update_main_recommendation(metrics, recent_game, self._workspace_has_open_recordings)
        elif not self._metrics_loaded:
            for control in self._library_metric_values.values():
                control.SetLabel("Unavailable")
            self.main_recommendation_summary.SetLabel(
                "Library progress is unavailable, so there is no data-based suggestion right now."
            )
            self.main_recommendation_button.SetLabel("No recommendation")
            self.main_recommendation_button.SetName("No recommended action is available because library metrics could not be loaded")
            self.main_recommendation_button.Disable()
        if self._metrics_refresh_pending:
            self._metrics_refresh_pending = False
            self._update_library_metrics()

    def _update_main_recommendation(self, metrics, recent_game, has_open_recordings=False):
        recommendations = _dashboard_recommendations(metrics, recent_game, has_open_recordings)
        summary_width = max(220, self.GetClientSize().width - 310)
        if not recommendations:
            self._main_recommendation_method = None
            self.main_recommendation_summary.SetLabel("Your library is up to date. Choose a workspace below to continue.")
            self.main_recommendation_summary.Wrap(summary_width)
            self.main_recommendation_button.SetLabel("Browse workspaces")
            self.main_recommendation_button.SetName("No follow-up is pending; choose a workspace from the grouped buttons below")
            self.main_recommendation_button.Disable()
            return
        label, accessible_name, method = recommendations[0]
        self._main_recommendation_method = method
        self.main_recommendation_summary.SetLabel(accessible_name)
        self.main_recommendation_summary.Wrap(summary_width)
        self.main_recommendation_button.SetLabel(label)
        self.main_recommendation_button.SetName(accessible_name)
        self.main_recommendation_button.Enable(True)

    def _run_main_recommendation(self, _event=None):
        method = self._main_recommendation_method
        action = getattr(self, method, None) if method else None
        if not callable(action):
            self.status.SetLabel("There is no recommended next action in the current library state.")
            return
        action(None)

    def _update_main_workspace_responsive_layout(self):
        """Reflow the library home controls to the current usable width."""
        panel = getattr(self, "main_scroll_area", None)
        if panel is None or not hasattr(self, "_main_library_action_grid"):
            return
        panel_width = panel.GetClientSize().width
        width = max(1, panel_width if panel_width > 0 else self.GetClientSize().width)
        self._fit_game_columns(width)
        workflow_map = getattr(self, "workflow_map", None)
        if workflow_map is not None:
            workflow_map.Wrap(max(260, width - 40))
        action_cell_width = max(1, self._main_library_action_cell_width)
        usable_action_width = max(1, width - 28)  # reserve the library row's left/right padding
        action_columns = max(1, min(4, (usable_action_width + 8) // (action_cell_width + 8)))
        changed = self._main_library_action_grid.GetCols() != action_columns
        if changed:
            self._main_library_action_grid.SetCols(action_columns)

        group_width = max(1, self._main_workspace_group_min_width)
        workspace_columns = 2 if width >= 2 * group_width + 24 else 1
        if self._main_workspace_grid.GetCols() != workspace_columns:
            self._main_workspace_grid.SetCols(workspace_columns)
            changed = True

        help_width = max(260, min(600, width - 100))
        self.library_action_shortcut_help.Wrap(help_width)
        if changed:
            panel.Layout()
            panel.FitInside()

    def _fit_game_columns(self, panel_width):
        """Keep the library table within the viewport instead of forcing horizontal scrolling."""
        games = getattr(self, "games", None)
        if games is None or games.GetColumnCount() != 6:
            return
        available = max(320, int(panel_width) - 40)
        minimums = (58, 58, 54, 48, 82, 54)
        weights = (1.0, 1.0, 0.72, 0.5, 1.8, 0.95)
        minimum_total = sum(minimums)
        if available < minimum_total:
            scale = available / minimum_total
            widths = [max(32, int(value * scale)) for value in minimums]
            widths[-1] += available - sum(widths)
        else:
            extra = available - minimum_total
            weight_total = sum(weights)
            widths = [minimums[index] + int(extra * weights[index] / weight_total)
                      for index in range(len(minimums))]
            widths[-1] += available - sum(widths)
        for index, column_width in enumerate(widths):
            games.SetColumnWidth(index, column_width)

    def _on_main_workspace_size(self, event):
        self._update_main_workspace_responsive_layout()
        event.Skip()

    def _search_games(self, _event=None):
        self._game_library_page = 0
        self._refresh_games()

    def _previous_games_page(self, _event=None):
        if self._game_library_page:
            self._game_library_page -= 1
            self._refresh_games()

    def _next_games_page(self, _event=None):
        if self.next_games_page.IsEnabled():
            self._game_library_page += 1
            self._refresh_games()

    def _import_pgn(self, _event):
        with wx.FileDialog(self, "Import PGN", wildcard="PGN files (*.pgn)|*.pgn|All files|*.*", style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            selected_path = dialog.GetPath()
        self._start_pgn_import("file", path=selected_path)

    def _import_clipboard_pgn(self, _event):
        if not wx.TheClipboard.Open():
            wx.MessageBox("The clipboard is currently in use. Try again in a moment.", "Could not read clipboard", wx.OK | wx.ICON_INFORMATION, self)
            return
        try:
            data = wx.TextDataObject()
            if not wx.TheClipboard.GetData(data):
                wx.MessageBox("The clipboard does not contain text PGN.", "No PGN text", wx.OK | wx.ICON_INFORMATION, self)
                return
            pgn_text = data.GetText()
        finally:
            wx.TheClipboard.Close()
        self._start_pgn_import("clipboard", text=pgn_text)

    def _start_pgn_import(self, source, *, text=None, path=None):
        if self._pgn_import_in_progress:
            return
        self._pgn_import_in_progress = True
        for item in self._pgn_import_items:
            item.Enable(False)
        self.import_button.Enable(False)
        self.status.SetLabel("Reading and validating PGN in a background task…")

        def work():
            imported = 0
            error = None
            try:
                if path is not None:
                    with open(path, encoding="utf-8-sig", errors="replace") as pgn_file:
                        games = iter_pgn_games(pgn_file)
                        for batch in _iter_pgn_batches(games):
                            imported += self.database.import_games_batch(batch, source=source)
                            wx.CallAfter(self._update_pgn_import_progress, imported)
                else:
                    if text is None:
                        raise ValueError("No PGN text was supplied.")
                    if len(text.encode("utf-8", errors="replace")) > 50 * 1024 * 1024:
                        raise ValueError("Clipboard PGN exceeds the 50 MB import limit.")
                    games = iter_pgn_games(StringIO(text))
                    for batch in _iter_pgn_batches(games):
                        imported += self.database.import_games_batch(batch, source=source)
                        wx.CallAfter(self._update_pgn_import_progress, imported)
            except Exception as exc:
                log.exception("Background PGN import failed")
                error = (imported, str(exc))
            wx.CallAfter(self._finish_pgn_import, imported, error)

        threading.Thread(target=work, name="pgn-import", daemon=True).start()

    def _update_pgn_import_progress(self, imported):
        if self._pgn_import_in_progress and not self._closing:
            self.status.SetLabel(f"Imported {imported} games so far…")

    def _finish_pgn_import(self, imported, error):
        self._pgn_import_in_progress = False
        if self._closing or self.IsBeingDeleted():
            return
        for item in self._pgn_import_items:
            item.Enable(True)
        self.import_button.Enable(True)
        self._refresh_games()
        if error:
            partial_count, message = error
            _play_ui_sound("Error")
            prefix = f"Imported {partial_count} game(s) before the error. " if partial_count else ""
            self.status.SetLabel(f"PGN import failed: {prefix}{message}")
            wx.MessageBox(f"{prefix}{message}", "Could not import PGN", wx.OK | wx.ICON_ERROR, self)
        else:
            _play_ui_sound("GenericNotify")
            self.status.SetLabel(f"Imported {imported} game(s) successfully.")
        self._update_library_metrics()
        self._queue_auto_player_learning_from_import(imported if not error else error[0])

    def _start_manual_recording(self, _event):
        dialog = NewRecordingDialog(self)
        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            return
        white, black = dialog.white.GetValue().strip(), dialog.black.GetValue().strip()
        dialog.Destroy()
        try:
            session_id = self.database.create_recording(white, black)
        except ValueError as exc:
            wx.MessageBox(str(exc), "Could not start recording", wx.OK | wx.ICON_ERROR, self)
            return
        self._show_manual_recording(session_id)

    def _resume_manual_recording(self, _event):
        sessions = self.database.get_open_recordings()
        if not sessions:
            wx.MessageBox("There are no paused or unfinished manual recordings.", "No recordings to resume", wx.OK | wx.ICON_INFORMATION, self)
            return
        labels = [f"{item['white']} versus {item['black']}; {item['move_count']} plies; {item['status']}" for item in sessions]
        dialog = wx.SingleChoiceDialog(self, "Choose a saved manual recording to resume.", "Resume manual recording", labels)
        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            return
        session_id = sessions[dialog.GetSelection()]["id"]
        dialog.Destroy()
        try:
            self.database.set_recording_status(session_id, "recording")
        except ValueError as exc:
            wx.MessageBox(str(exc), "Recording could not be resumed", wx.OK | wx.ICON_ERROR, self)
            return
        self._show_manual_recording(session_id)

    def _show_manual_recording(self, session_id):
        dialog = ManualRecordingDialog(self, self.database, session_id)
        dialog.ShowModal()
        dialog.Destroy()
        self._refresh_games()

    def _import_lichess(self, _event):
        with wx.TextEntryDialog(
            self,
            "Paste the full Lichess game, study, or broadcast URL copied from Lichess. "
            "A broadcast overview link imports all rounds, a round link imports that round, and a game-specific link imports only that game.",
            "Import from Lichess",
        ) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            url = dialog.GetValue().strip()
        if not url:
            return
        self._download_lichess_game(url)

    def _download_lichess_game(self, url):
        self.status.SetLabel("Downloading the Lichess game, study, or broadcast PGN…")

        def download():
            try:
                token = CredentialStore().get("lichess_api_token")
                with LichessClient(token=token) as client:
                    pgn = client.export_game(url)
                    result = (pgn, None)
            except Exception as exc:
                log.exception("Lichess import failed")
                result = (None, str(exc))
            wx.CallAfter(self._finish_lichess_import, url, result)

        threading.Thread(target=download, name="lichess-game-import", daemon=True).start()

    def _set_engine_path(self, _event):
        with wx.FileDialog(self, "Select a UCI chess engine", wildcard="Windows executables (*.exe)|*.exe|All files|*.*",
                           style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            path = dialog.GetPath()
        self._probe_engine_async(path, save_after_probe=True)

    def _test_engine_path(self, _event):
        path = (self.database.get_setting("engine.path", "") or "").strip()
        if not path:
            self.status.SetLabel("Select an analysis UCI engine first.")
            self.announce_to_screen_reader(self.status.GetLabel())
            return
        self._probe_engine_async(path, save_after_probe=False)

    def _probe_engine_async(self, path, *, save_after_probe):
        if getattr(self, "_engine_probe_in_progress", False):
            return
        self._engine_probe_in_progress = True
        self._engine_selection_item.Enable(False)
        self._engine_probe_item.Enable(False)
        self.status.SetLabel("Starting the selected UCI engine and checking its handshake…")
        self.announce_to_screen_reader(self.status.GetLabel())

        def work():
            try:
                result = (probe_uci_engine(path), None)
            except Exception as exc:  # UCI startup and vendor engine errors vary.
                log.exception("UCI engine verification failed")
                result = (None, str(exc))
            wx.CallAfter(self._finish_engine_probe, path, save_after_probe, result)

        threading.Thread(target=work, name="uci-engine-probe", daemon=True).start()

    def _finish_engine_probe(self, path, save_after_probe, result):
        self._engine_probe_in_progress = False
        if self._closing or self.IsBeingDeleted():
            return
        self._engine_selection_item.Enable(True)
        current = (self.database.get_setting("engine.path", "") or "").strip()
        self._engine_probe_item.Enable(bool(current))
        info, error = result
        if error:
            self.status.SetLabel(f"UCI engine check failed: {error}")
            self.announce_to_screen_reader(self.status.GetLabel())
            return
        if save_after_probe:
            old_path = (self.database.get_setting("engine.path", "") or "").casefold()
            new_path = info["path"]
            if old_path != new_path.casefold():
                self.database.set_setting("engine.custom_options", "{}")
            self.database.set_setting("engine.path", new_path)
            settings_center = getattr(self, "_active_settings_center", None)
            if (settings_center is not None and not settings_center.IsBeingDeleted()
                    and settings_center.engine_path_picker.GetPath().casefold() == new_path.casefold()):
                settings_center._mark_control_saved("Engine & analysis", settings_center.engine_path_picker)
            self._engine_probe_item.Enable(True)
            if hasattr(self, "_spectator_analysis_item"):
                self._spectator_analysis_item.Enable(True)
        self.database.set_setting("engine.identity", json.dumps(info["identity"], ensure_ascii=False))
        self.database.set_setting("engine.uci_options", json.dumps(info["options"], ensure_ascii=False))
        identity = info["identity"]
        engine_name = identity.get("name") or Path(path).stem
        supported_count = len(info["options"])
        self.status.SetLabel(
            f"UCI engine ready: {engine_name}. Found {supported_count} advertised options; review them in Analysis engine settings."
        )
        self.announce_to_screen_reader(self.status.GetLabel())

    def _play_stockfish_game(self, _event):
        if self._stockfish_setup_in_progress:
            return
        current_game = self._stockfish_game_frame
        if current_game is not None and not current_game.IsBeingDeleted():
            current_game.Raise()
            current_game.SetFocus()
            return
        self._stockfish_game_frame = None
        engine_path = self.database.get_setting("engine.path", "") or ""
        if not _analysis_engine_configured(self.database):
            self.status.SetLabel("Select a local UCI engine or connect a cloud engine in Settings → Settings center → Engine & analysis tab.")
            self.announce_to_screen_reader(self.status.GetLabel())
            return
        self._stockfish_setup_in_progress = True
        config = StockfishGameConfigurationDialog(self, self.database)
        try:
            if config.ShowModal() != wx.ID_OK:
                return
            (human_color, play_depth, clock_enabled, clock_seconds, clock_increment,
             opponent_name, style_safety_cp) = config.get_configuration()
        finally:
            config.Destroy()
            self._stockfish_setup_in_progress = False
        self.database.set_setting("engine.play_depth", str(play_depth))
        self.database.set_setting("engine.game_player_color", "white" if human_color == chess.WHITE else "black")
        self.database.set_setting("engine.clock_enabled", str(clock_enabled).lower())
        self.database.set_setting("engine.clock_minutes", str(clock_seconds // 60))
        self.database.set_setting("engine.clock_increment", str(clock_increment))
        self.database.set_setting("engine.opponent_profile", opponent_name or "")
        self.database.set_setting("engine.style_safety_cp", str(style_safety_cp))
        game = PlayStockfishFrame(
            self, self.database, engine_path, human_color=human_color,
            clock_enabled=clock_enabled, clock_seconds=clock_seconds,
            clock_increment=clock_increment, opponent_name=opponent_name,
            style_safety_cp=style_safety_cp,
        )
        self._stockfish_game_frame = game
        game.Show()
        try:
            configured_identity = json.loads(self.database.get_setting("engine.identity", "{}") or "{}")
        except (TypeError, ValueError):
            configured_identity = {}
        engine_name = configured_identity.get("name", Path(engine_path).stem) if isinstance(configured_identity, dict) else Path(engine_path).stem
        display_opponent = "Maia-3 human-style model" if opponent_name == "__maia3__" else opponent_name or engine_name
        self.status.SetLabel(
            f"Game against {display_opponent} started. The game is in its own window; Escape closes it."
        )
        self.announce_to_screen_reader(self.status.GetLabel())

    def _open_board_editor(self, _event=None, *, initial_fen=None, initial_moves_san=()):
        """Open the shared editable engine board from a legal FEN or one PGN game."""
        engine_path = self.database.get_setting("engine.path", "") or ""
        if not _analysis_engine_configured(self.database):
            message = "Select a local UCI engine or connect a cloud engine in Settings → Engine & analysis before opening the position board."
            self.status.SetLabel(message)
            self.announce_to_screen_reader(message)
            return
        if initial_fen is None:
            dialog = PositionBoardSetupDialog(self, self.database)
            try:
                if dialog.ShowModal() != wx.ID_OK:
                    return
                initial_fen, initial_moves_san = dialog.get_position()
            except (ValueError, TypeError) as exc:
                wx.MessageBox(str(exc), "Invalid board position", wx.OK | wx.ICON_ERROR, self)
                return
            finally:
                dialog.Destroy()
        try:
            board = chess.Board(initial_fen)
            for san in initial_moves_san:
                board.push_san(san)
        except (ValueError, TypeError) as exc:
            wx.MessageBox(str(exc), "Invalid board position", wx.OK | wx.ICON_ERROR, self)
            return
        if not board.is_valid():
            wx.MessageBox("The board editor requires a legal standard-chess position with both kings.",
                          "Invalid board position", wx.OK | wx.ICON_ERROR, self)
            return
        opponent_name = self.database.get_setting("engine.opponent_profile", "") or None
        try:
            clock_seconds = max(60, int(self.database.get_setting("engine.clock_minutes", "5")) * 60)
            clock_increment = max(0, int(self.database.get_setting("engine.clock_increment", "0")))
            style_safety = int(self.database.get_setting("engine.style_safety_cp", "150"))
        except ValueError:
            clock_seconds, clock_increment, style_safety = 300, 0, 150
        editor = PlayStockfishFrame(
            self, self.database, engine_path, human_color=board.turn,
            clock_enabled=self.database.get_setting("engine.clock_enabled", "false").casefold() == "true",
            clock_seconds=clock_seconds, clock_increment=clock_increment,
            opponent_name=opponent_name, style_safety_cp=style_safety,
            initial_fen=initial_fen, initial_moves_san=initial_moves_san,
            position_editor=True,
        )
        if not hasattr(self, "_board_editor_frames"):
            self._board_editor_frames = []
        self._board_editor_frames = [frame for frame in self._board_editor_frames
                                     if frame and not frame.IsBeingDeleted()]
        self._board_editor_frames.append(editor)
        editor.Show()
        editor.board.squares[editor.board._cursor_square].SetFocus()

    def _configure_engine_settings(self, _event):
        self._show_settings_center(initial_tab="Engine & analysis")

    def _configure_lichess_account(self, _event):
        self._show_settings_center(initial_tab="Lichess & live")

    def _import_lichess_history(self, _event):
        if self._history_import_in_progress:
            return
        username = self.database.get_setting("lichess.username", "divine-9552") or ""
        if not username.strip():
            wx.MessageBox("Configure your Lichess username first.", "Username required", wx.OK | wx.ICON_INFORMATION, self)
            return
        from wx import NumberEntryDialog
        dialog = NumberEntryDialog(
            self,
            f"Download the newest finished games for {username}. Only games whose PGN headers match this username are imported.",
            "Maximum games:",
            "Import Lichess game history",
            100,
            1,
            LichessClient.MAX_HISTORY_GAMES,
        )
        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            return
        max_games = dialog.GetValue()
        dialog.Destroy()
        self._history_import_in_progress = True
        self._lichess_history_item.Enable(False)
        self._lichess_item.Enable(False)
        self.status.SetLabel(f"Downloading up to {max_games} finished games from Lichess…")

        def download_and_import():
            try:
                token = CredentialStore().get("lichess_api_token")
                with LichessClient(token=token) as client:
                    pgn_text = client.export_user_games(username, max_games)
                games = parse_pgns(pgn_text)
                own_games, skipped = filter_games_for_user(games, username)
                imported = 0
                for game in own_games:
                    self.database.import_game(game, source="lichess_history")
                    imported += 1
                result = (imported, skipped, None)
            except Exception as exc:  # noqa: BLE001 - network, credential, PGN, and SQLite failures vary.
                log.error("Lichess history import failed (%s)", type(exc).__name__)
                result = (0, 0, str(exc))
            wx.CallAfter(self._finish_lichess_history_import, username, result)

        threading.Thread(target=download_and_import, name="lichess-history-import", daemon=True).start()

    def _toggle_spectator_analysis(self, _event, *, persist=True):
        enabled = self._spectator_analysis_item.IsChecked()
        if enabled and not _analysis_engine_configured(self.database):
            self._spectator_analysis_item.Check(False)
            wx.MessageBox("Set a Stockfish executable before enabling spectator analysis.",
                          "Stockfish required", wx.OK | wx.ICON_INFORMATION, self)
            return
        if persist:
            self.database.set_setting("engine.spectator_analysis", str(enabled).lower())
        if not enabled and self._spectator_analysis_active is not None:
            self._spectator_analysis_active[1].set()
        if not enabled and self._live_game_snapshot is not None:
            self._live_game_snapshot.pop("spectator_analysis", None)
        live_player = (self._live_game_snapshot or {}).get("is_account_player")
        if enabled and live_player is True:
            message = "Spectator Stockfish is enabled for spectator views; analysis stays off in your current game."
        elif enabled:
            message = "Spectator Stockfish analysis enabled. Lichess game identities or your explicit spectator confirmation control where it runs."
        else:
            message = "Spectator Stockfish analysis disabled."
        self._on_lichess_stream_announcement(message)
        if enabled and self._live_game_snapshot:
            self._queue_spectator_analysis(self._live_game_snapshot)

    def _toggle_live_announcements(self, event, *, persist=True):
        enabled = bool(event.IsChecked())
        if persist:
            self.database.set_setting("live.announcements_enabled", str(enabled).lower())
        self._live_announcements_item.Check(enabled)
        message = ("Live game announcements enabled." if enabled
                   else "Live game announcements disabled. Position fetching continues.")
        self.status.SetLabel(message)
        if enabled:
            self.announce_to_screen_reader(message)

    def _queue_spectator_analysis(self, snapshot, *, source="lichess", force=False):
        own_game = snapshot.get("is_account_player") is True
        if own_game:
            active = self._spectator_analysis_active
            if active is not None and active[0][0] == source:
                active[1].set()
            return
        enabled = not own_game and _spectator_analysis_enabled(self.database)
        allowed = (self._lichess_monitor_stop is not None and not self._lichess_monitor_stop.is_set()
                   and not own_game and snapshot.get("is_account_player") is False
                   and snapshot.get("feed_mode") in {"public_delayed", "broadcast"})
        if not enabled or not allowed or not snapshot.get("fen") or self._spectator_analysis_stop.is_set():
            return
        if not force:
            mode = self.database.get_setting("lichess.live_announcement_mode", "every_move")
            ply = snapshot.get("move_count", snapshot.get("ply", 0))
            if mode == "status_only" or (mode == "every_second_move" and ply % 2):
                return
        active = self._spectator_analysis_active
        key = (source, snapshot["fen"], snapshot.get("game_id"))
        if active is not None and active[0] != key:
            active[1].set()
        try:
            self._spectator_analysis_queue.put_nowait((source, snapshot["fen"], snapshot.get("game_id")))
        except queue.Full:
            try:
                self._spectator_analysis_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._spectator_analysis_queue.put_nowait((source, snapshot["fen"], snapshot.get("game_id")))
            except queue.Full:
                return
        if not self._spectator_analysis_worker_started:
            self._spectator_analysis_worker_started = True
            threading.Thread(target=self._spectator_analysis_worker, name="spectator-stockfish", daemon=True).start()

    def _spectator_analysis_worker(self):
        engine_path = self.database.get_setting("engine.path", "") or ""
        try:
            threads = max(1, int(self.database.get_setting("engine.threads", "1")))
            hash_mb = max(16, int(self.database.get_setting("engine.hash_mb", "128")))
            multipv = min(3, max(1, int(self.database.get_setting("engine.multipv", "3"))))
            with _configured_analysis_engine(self.database, engine_path, threads=threads, hash_mb=hash_mb,
                                             options=_configured_engine_options(self.database)) as engine:
                while not self._spectator_analysis_stop.is_set():
                    try:
                        source, fen, game_id = self._spectator_analysis_queue.get(timeout=0.25)
                    except queue.Empty:
                        continue
                    snapshot = self._live_game_snapshot or {}
                    enabled = (snapshot.get("is_account_player") is False
                               and _spectator_analysis_enabled(self.database))
                    if not enabled:
                        continue
                    cancel = threading.Event()
                    key = (source, fen, game_id)
                    self._spectator_analysis_active = (key, cancel)
                    try:
                        depth, time_limit, multipv = _spectator_search_settings(self.database)
                        candidates = engine.analyse(
                            fen, depth=depth, time_limit=time_limit, multipv=multipv, cancel=cancel
                        )
                    except (OSError, RuntimeError, ValueError, chess.engine.EngineError) as exc:
                        if self._spectator_analysis_active == (key, cancel):
                            self._spectator_analysis_active = None
                        if cancel.is_set():
                            continue
                        wx.CallAfter(
                            self._resume_live_commentary_without_engine, fen, game_id,
                            f"Stockfish analysis failed ({type(exc).__name__}).",
                        )
                        wx.CallAfter(self._on_lichess_stream_announcement,
                                     f"Spectator Stockfish analysis failed: {type(exc).__name__}.")
                        continue
                    if self._spectator_analysis_active == (key, cancel):
                        self._spectator_analysis_active = None
                    if not cancel.is_set():
                        wx.CallAfter(self._finish_spectator_analysis, source, fen, game_id, candidates)
        except Exception as exc:
            log.exception("Could not start spectator Stockfish analysis")
            snapshot = self._live_game_snapshot or {}
            if snapshot.get("fen"):
                wx.CallAfter(
                    self._resume_live_commentary_without_engine, snapshot.get("fen"),
                    snapshot.get("game_id"), f"Stockfish could not start ({type(exc).__name__}).",
                )
            wx.CallAfter(self._on_lichess_stream_announcement,
                         f"Spectator Stockfish could not start: {type(exc).__name__}.")
            self._spectator_analysis_worker_started = False

    def _resume_live_commentary_without_engine(self, fen, game_id, reason):
        snapshot = self._live_game_snapshot or {}
        if snapshot.get("fen") != fen or snapshot.get("game_id") != game_id:
            return
        payload = snapshot.pop("_pending_ai_commentary", None)
        if payload is None:
            return
        payload["engine_summary"] = (
            f"Stockfish analysis could not be produced for this exact FEN: {reason} "
            "Do not claim an engine evaluation; use the supplied PGN and FEN only."
        )
        if self._queue_ai_commentary(payload):
            snapshot["last_ai_commentary"] = "Generating AI commentary; Stockfish analysis failed for this position."

    def _finish_spectator_analysis(self, source, fen, game_id, candidates):
        snapshot = self._live_game_snapshot or {}
        own_game = snapshot.get("is_account_player") is True
        enabled = not own_game and _spectator_analysis_enabled(self.database)
        allowed = (self._lichess_monitor_stop is not None and not self._lichess_monitor_stop.is_set()
                   and not own_game and snapshot.get("is_account_player") is False
                   and snapshot.get("feed_mode") in {"public_delayed", "broadcast"})
        if (self._closing or self.IsBeingDeleted() or not enabled
                or not allowed or snapshot.get("fen") != fen or snapshot.get("game_id") != game_id or not candidates):
            return
        board = chess.Board(fen)
        side = "White" if board.turn == chess.WHITE else "Black"
        best = candidates[0]
        if best.mate is not None:
            white_eval = f"mate in {abs(best.mate)} for {'White' if best.mate > 0 else 'Black'}"
            black_eval = f"mate in {abs(best.mate)} for {'Black' if best.mate > 0 else 'White'}"
        elif best.score_cp is not None:
            white_eval = _spoken_evaluation(f"{best.score_cp / 100:+.2f}")
            black_eval = _spoken_evaluation(f"{-best.score_cp / 100:+.2f}")
        else:
            white_eval = black_eval = "unavailable"
        alternatives = "; ".join(
                f"{_spoken_move(self.database, candidate.san)} ({_spoken_evaluation(candidate.score)}): "
            f"{_spoken_line(self.database, candidate.pv)}" for candidate in candidates[:3]
        )
        snapshot["spectator_analysis"] = {
            "fen": fen,
            "ai_engine_summary": _stockfish_context(candidates, fen,
                depth=getattr(best, "depth", None), perspective="White"),
            "white_eval": white_eval,
            "black_eval": black_eval,
            "white_score_cp": best.score_cp,
            "wdl_percent": (best.win_percent, best.draw_percent, best.loss_percent),
            "best_move": _spoken_move(self.database, best.san),
            "best_score": best.score,
            "candidate_lines": alternatives,
            "candidates": [
                {"san": candidate.san, "score": candidate.score, "score_cp": candidate.score_cp,
                 "mate": candidate.mate, "win_percent": candidate.win_percent,
                 "draw_percent": candidate.draw_percent, "loss_percent": candidate.loss_percent}
                for candidate in candidates[:3]
            ],
        }
        pending_commentary = snapshot.get("_pending_ai_commentary")
        if pending_commentary:
            pending_commentary["engine_summary"] = snapshot["spectator_analysis"]["ai_engine_summary"]
            if self._queue_ai_commentary(pending_commentary):
                snapshot.pop("_pending_ai_commentary", None)
                snapshot["last_ai_commentary"] = "AI commentary is using matching Stockfish analysis."
        source_label = "Spectator Stockfish"
        snapshot["analysis_label"] = source_label
        move_quality = ""
        context = snapshot.get("_move_quality_context")
        if context and context.get("mover") in {"White", "Black"} and best.score_cp is not None:
            try:
                inaccuracy = int(self.database.get_setting("analysis.inaccuracy_cp", "50"))
                mistake = int(self.database.get_setting("analysis.mistake_cp", "100"))
                blunder = int(self.database.get_setting("analysis.blunder_cp", "300"))
            except ValueError:
                inaccuracy, mistake, blunder = 50, 100, 300
            loss = (context["white_score_cp"] - best.score_cp
                    if context["mover"] == "White"
                    else best.score_cp - context["white_score_cp"])
            if loss >= blunder:
                classification = "blunder"
            elif loss >= mistake:
                classification = "mistake"
            elif loss >= inaccuracy:
                classification = "inaccuracy"
            else:
                classification = "good"
            move_quality = (f" {context['mover']}'s {context['san']} was a {classification}"
                            f" (evaluation loss {max(0, loss) / 100:.2f}).")
            snapshot["last_move_feedback"] = move_quality.strip()
        wdl_text = (f"Estimated White win/draw/Black win: {best.win_percent}/{best.draw_percent}/{best.loss_percent} percent. "
                    "These are Stockfish model estimates, not guaranteed outcomes. "
                    if best.win_percent is not None else "")
        self._on_lichess_stream_announcement(
            f"{source_label}: White evaluation {white_eval}; Black evaluation {black_eval}. "
            f"{wdl_text}"
            f"Best move for {side}: {_spoken_move(self.database, best.san)}. "
            f"Candidate lines: {alternatives}.{move_quality}"
        )

    def _finish_lichess_history_import(self, username, result):
        self._history_import_in_progress = False
        if self._closing or self.IsBeingDeleted():
            return
        self._lichess_history_item.Enable(True)
        self._lichess_item.Enable(True)
        imported, skipped, error = result
        if error:
            self.status.SetLabel("Lichess history import failed.")
            wx.MessageBox(error, "Lichess history import failed", wx.OK | wx.ICON_ERROR, self)
            return
        self._refresh_games()
        self.status.SetLabel(f"Processed {imported} own Lichess game(s); ignored {skipped} entries without a matching player name.")
        self._queue_auto_player_learning_from_import(imported)

    def _start_lichess_monitor(self, _event):
        if self._lichess_monitor_stop is not None:
            return
        username = self.database.get_setting("lichess.username", "divine-9552") or ""
        token = CredentialStore().get("lichess_api_token")
        dialog = LichessMonitorDialog(
            self, username,
            engine_configured=_analysis_engine_configured(self.database),
            board_api_available=bool(token),
        )
        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            return
        (game_ref, analyze_after_game, realtime) = dialog.get_values()
        dialog.Destroy()
        announcement_mode = self.database.get_setting("lichess.live_announcement_mode", "every_move")
        if realtime and not token:
            wx.MessageBox("Save a Lichess API token with board:play scope before using real-time positions.",
                          "Real-time Lichess positions", wx.OK | wx.ICON_INFORMATION, self)
            return
        broadcast_ref = None
        try:
            if "://" in game_ref and "/broadcast/" in game_ref:
                broadcast_ref = broadcast_reference_from_url(game_ref)
                game_id = broadcast_ref[1]
            else:
                game_id = game_id_from_url(game_ref) if "://" in game_ref else game_ref
            if game_id and not re.fullmatch(r"[A-Za-z0-9]{8}(?:[A-Za-z0-9]{2}|[A-Za-z0-9]{4})?", game_id):
                raise LichessError("Enter a valid Lichess game or broadcast URL, or an 8-, 10-, or 12-character ID.")
            if game_id and not broadcast_ref:
                game_id = game_id[:8]
        except LichessError as exc:
            wx.MessageBox(str(exc), "Invalid Lichess game", wx.OK | wx.ICON_ERROR, self)
            return
        if broadcast_ref and game_id is None:
            wx.MessageBox(
                "This URL identifies the broadcast round but not one game. Use File → Import Lichess game to import the round PGN. "
                "To monitor a live game, open that game on Lichess and copy its game-specific URL, which ends with both the round ID and game ID.",
                "Select a broadcast game", wx.OK | wx.ICON_INFORMATION, self,
            )
            return
        if broadcast_ref and realtime:
            wx.MessageBox("Broadcast games use the broadcast stream. Turn off the Board API real-time option.",
                          "Lichess broadcast", wx.OK | wx.ICON_INFORMATION, self)
            return
        if not game_id and not token:
            wx.MessageBox("Enter a Lichess game URL or save an API token to detect your active game.",
                          "Lichess game required", wx.OK | wx.ICON_INFORMATION, self)
            return
        stop_event = threading.Event()
        client = LichessClient(token=token, timeout=300.0)
        self._lichess_monitor_stop = stop_event
        self._lichess_monitor_client = client
        self._live_game_snapshot = {
            "game_id": game_id or "Detecting active game",
            "white": None,
            "black": None,
            "player_color": None,
            "fen": None,
            "move_count": 0,
            "status": "Connecting",
            "feed_mode": "broadcast" if broadcast_ref else "realtime" if realtime else "public_delayed",
            # Do not enable engine analysis until player identities have been
            # checked against the configured name and authenticated token owner.
            "is_account_player": None,
        }
        self._lichess_monitor_item.Enable(False)
        self._lichess_monitor_stop_item.Enable(True)
        self._lichess_item.Enable(False)
        self._lichess_history_item.Enable(False)
        self._on_lichess_stream_announcement(
            "Connecting to Lichess live broadcast PGN stream. A study:read token is required; no moves are submitted."
            if broadcast_ref else
            "Connecting to the authenticated Lichess position stream. It only reads the game state; "
            "it never submits moves. Your active game will be saved for review after it ends."
            if realtime else
            "Connecting to Lichess public game stream. Move updates are delayed by three moves."
        )

        def monitor():
            error = None
            saved_id = None
            previous_fen = None
            move_count = 0
            pgn_initial_fen = chess.STARTING_FEN
            pgn_moves = []
            active_game_id = game_id
            identity_announcement_sent = False
            terminal_seen = False
            final_result = "*"
            player_context = {"white": None, "black": None, "player_color": None, "is_account_player": None}
            recorder = None
            broadcast_recorder = None
            try:
                token_username = None
                if token:
                    try:
                        token_username = client.get_account_username()
                    except LichessError:
                        log.warning("Could not verify the Lichess API token owner; username matching remains active.",
                                    exc_info=True)
                if active_game_id is None:
                    ongoing_games = client.get_ongoing_games()
                    if not ongoing_games:
                        raise LichessError("Lichess did not report an active game for this account.")
                    if len(ongoing_games) != 1:
                        raise LichessError(
                            f"Lichess reported {len(ongoing_games)} active games. Enter the game URL or ID to choose one."
                        )
                    active_game_id = ongoing_games[0]["gameId"]
                    wx.CallAfter(self._set_live_game_id, active_game_id)
                recorder = OwnGameRecorder(username or token_username or "", active_game_id)
                if broadcast_ref:
                    normalizer = BroadcastStreamNormalizer(broadcast_ref[1])
                    broadcast_recorder = BroadcastGameRecorder(broadcast_ref[1])
                    raw_events = client.stream_broadcast_games(broadcast_ref[0], stop_event)
                    def normalize_broadcast():
                        for game in raw_events:
                            if broadcast_recorder is not None:
                                broadcast_recorder.consume(game)
                            yield from normalizer.consume(game)
                    stream_events = normalize_broadcast()
                elif realtime:
                    normalizer = BoardStreamNormalizer()
                    raw_events = client.stream_board_game_states(active_game_id, stop_event)
                    stream_events = (normalized for raw in raw_events for normalized in normalizer.consume(raw))
                else:
                    stream_events = client.stream_game_events(active_game_id, stop_event)
                for event in stream_events:
                    event["game_id"] = active_game_id
                    received_players = stream_player_context(event, username, token_username)
                    if received_players["white"] or received_players["black"]:
                        player_context = received_players
                    if realtime:
                        # The authenticated Board API stream is specific to the
                        # account's own game. Always treat it as such even if a
                        # missing user ID prevents name-based confirmation.
                        player_context["is_account_player"] = True
                    elif received_players["is_account_player"] is not None:
                        player_context["is_account_player"] = received_players["is_account_player"]
                    variant = event.get("variant")
                    if isinstance(variant, dict) and variant.get("key") not in {None, "standard"}:
                        raise LichessError("Move announcements currently support standard chess only.")
                    if previous_fen is None and event.get("initialFen"):
                        initial_fen = event["initialFen"]
                        if initial_fen == "startpos":
                            initial_fen = chess.STARTING_FEN
                        initial = validate_game_stream_event({"fen": initial_fen, "variant": variant})
                        previous_fen = initial["fen"]
                        pgn_initial_fen = initial["fen"]
                    update = validate_game_stream_event(event, previous_fen)
                    if previous_fen is None and update["fen"] and not update["san"]:
                        # A public stream can join after a game has started and
                        # omit its initialFen. Keep any partial recording legal
                        # by treating the first verified position as its root.
                        pgn_initial_fen = update["fen"]
                    if update["san"] and previous_fen:
                        try:
                            history_board = chess.Board(previous_fen)
                            pgn_moves.append(history_board.parse_san(update["san"]))
                        except (ValueError, chess.InvalidMoveError, chess.IllegalMoveError, chess.AmbiguousMoveError):
                            log.debug("Could not extend live PGN history for commentary")
                    last_move_uci = None
                    if update["san"] and previous_fen:
                        try:
                            before_move = chess.Board(previous_fen)
                            last_move_uci = before_move.parse_san(update["san"]).uci()
                        except (ValueError, chess.InvalidMoveError, chess.IllegalMoveError, chess.AmbiguousMoveError):
                            last_move_uci = None
                    if recorder is not None:
                        recorder.consume(event, update, previous_fen)
                        if recorder.rejected_start and not recorder.start_notice_sent:
                            wx.CallAfter(self._on_lichess_stream_announcement,
                                         "This stream did not begin at the standard starting position; it will not be recorded.")
                            recorder.start_notice_sent = True
                    if update["fen"]:
                        previous_fen = update["fen"]
                    if update["san"]:
                        move_count = int(event.get("turns", move_count + 1))
                        announce_move = not event.get("_suppress_announcement") and (
                            announcement_mode == "every_move" or (
                                announcement_mode == "every_second_move" and move_count % 2 == 0
                            )
                        )
                        if announce_move:
                            side = "White" if chess.Board(update["fen"]).turn == chess.WHITE else "Black"
                            mover = update["mover"]
                            announced_move = _spoken_move(self.database, update["san"])
                            if player_context["player_color"]:
                                relation = "you" if mover.casefold() == player_context["player_color"].casefold() else "your opponent"
                                message = f"{relation.capitalize()} played {announced_move}. {side} to move."
                            else:
                                message = f"{mover} played {announced_move}. {side} to move."
                            wx.CallAfter(self._on_lichess_stream_announcement, message)
                    status = game_status_announcement(update["status"])
                    if status:
                        terminal_seen = True
                        status_value = update["status"]
                        status_id = status_value.get("id") if isinstance(status_value, dict) else status_value
                        winner = event.get("winner")
                        final_result = ("1-0" if winner == "white" else "0-1" if winner == "black"
                                        else "1/2-1/2" if status_id in {"draw", "stalemate"} else "*")
                    live_snapshot = {
                        "game_id": active_game_id,
                        "white": player_context["white"],
                        "black": player_context["black"],
                        "player_color": player_context["player_color"],
                        "is_account_player": player_context["is_account_player"],
                        "fen": update["fen"] or previous_fen,
                        "move_count": int(event.get("turns", move_count)),
                        "last_move_san": update["san"],
                        "last_move_uci": last_move_uci,
                        "last_mover": update["mover"],
                        "status": status.removeprefix("Lichess game status: ").rstrip(".") if status else "In progress",
                        "feed_mode": "broadcast" if broadcast_ref else "realtime" if realtime else "public_delayed",
                        "white_clock_ms": event.get("white_clock_ms"),
                        "black_clock_ms": event.get("black_clock_ms"),
                    }
                    if update["san"]:
                        try:
                            game = chess.pgn.Game()
                            if pgn_initial_fen != chess.STARTING_FEN:
                                game.setup(chess.Board(pgn_initial_fen))
                            node = game
                            for history_move in pgn_moves:
                                node = node.add_variation(history_move)
                            live_snapshot["pgn"] = game.accept(
                                chess.pgn.StringExporter(headers=True, variations=False, comments=False)
                            )
                            live_snapshot["_commentary_payload"] = {
                                "fen": live_snapshot["fen"], "pgn": live_snapshot["pgn"],
                                "san": update["san"], "mover": update["mover"],
                                "move_count": live_snapshot["move_count"],
                                "player_color": ("white" if player_context["player_color"] is True
                                                 else "black" if player_context["player_color"] is False else None),
                            }
                        except Exception:
                            log.debug("Could not build live commentary PGN", exc_info=True)
                    wx.CallAfter(self._update_live_game_snapshot, live_snapshot)
                    if (status_message := game_status_announcement(update["status"])):
                        wx.CallAfter(self._on_lichess_stream_announcement, status_message)
                    elif (received_players["white"] and received_players["black"]
                          and not identity_announcement_sent):
                        wx.CallAfter(self._on_lichess_stream_announcement,
                                     f"Monitoring {received_players['white']} as White versus "
                                     f"{received_players['black']} as Black. "
                                     f"Your color: {received_players['player_color'] or 'unknown'}.")
                        identity_announcement_sent = True
            except LichessError as exc:
                error = str(exc)
            except Exception as exc:
                if not stop_event.is_set():
                    log.exception("Lichess game monitoring failed")
                    error = f"Lichess move monitoring stopped ({type(exc).__name__})."
            finally:
                if pgn_moves:
                    try:
                        pgn = (broadcast_recorder.pgn() if broadcast_recorder is not None else None)
                        if not pgn and recorder is not None and recorder.terminal_seen:
                            pgn = recorder.pgn()
                        if terminal_seen and not broadcast_ref:
                            # Prefer the full exported PGN at completion, which can
                            # include earlier moves and official headers absent from
                            # the live stream. Fall back to the validated moves seen.
                            try:
                                exported = client.export_game(active_game_id)
                                exported_games = parse_pgns(exported)
                                if recorder is not None and recorder.identity_seen:
                                    exported_games, _skipped = filter_games_for_user(
                                        exported_games, username or token_username or ""
                                    )
                                completed = [game for game in exported_games
                                             if game.headers.get("Result") in {"1-0", "0-1", "1/2-1/2"}]
                                if completed:
                                    pgn = completed[0].pgn
                            except Exception:
                                log.warning("Full PGN export failed; saving the validated moves seen in the stream", exc_info=True)
                        if not pgn:
                            game = chess.pgn.Game()
                            if pgn_initial_fen != chess.STARTING_FEN:
                                game.setup(chess.Board(pgn_initial_fen))
                            game.headers["Event"] = "Lichess monitored game"
                            game.headers["Site"] = f"https://lichess.org/{active_game_id}"
                            game.headers["GameId"] = active_game_id
                            game.headers["White"] = player_context.get("white") or "Unknown"
                            game.headers["Black"] = player_context.get("black") or "Unknown"
                            game.headers["Result"] = final_result
                            node = game
                            for recorded_move in pgn_moves:
                                node = node.add_variation(recorded_move)
                            pgn = game.accept(chess.pgn.StringExporter(headers=True, variations=False, comments=False))
                        parsed_games = parse_pgns(pgn)
                        if not parsed_games:
                            raise LichessError("The monitored game did not produce a readable PGN.")
                        parsed = parsed_games[0]
                        saved_id = self.database.import_game(
                            parsed,
                            source="lichess_broadcast" if broadcast_ref else "lichess_live",
                            game_url=(f"https://lichess.org/broadcast/{broadcast_ref[0]}/{broadcast_ref[1]}"
                                      if broadcast_ref else f"https://lichess.org/{active_game_id}"),
                        )
                        qualifier = "complete" if terminal_seen else "partial"
                        wx.CallAfter(self._on_lichess_stream_announcement,
                                     f"The {qualifier} monitored game was saved to the library as game {saved_id}. "
                                     "Open it from the library to review or analyze it.")
                    except Exception as exc:
                        log.exception("Could not save monitored Lichess game")
                        error = f"The game stream ended, but the recording could not be saved: {exc}"
                client.close()
                wx.CallAfter(
                    self._finish_lichess_monitor,
                    error,
                    saved_id,
                    (analyze_after_game and saved_id is not None and error is None
                     and terminal_seen and player_context.get("is_account_player") is True),
                )

        threading.Thread(target=monitor, name="lichess-move-monitor", daemon=True).start()

    def _update_live_game_snapshot(self, snapshot):
        if self._closing or self.IsBeingDeleted():
            return
        previous = self._live_game_snapshot
        if (snapshot.get("last_move_san") and previous
                and previous.get("spectator_analysis", {}).get("fen") == previous.get("fen")):
            previous_score = previous["spectator_analysis"].get("white_score_cp")
            if isinstance(previous_score, int):
                snapshot["_move_quality_context"] = {
                    "white_score_cp": previous_score,
                    "san": snapshot["last_move_san"],
                    "mover": snapshot.get("last_mover"),
                }
        self._live_game_snapshot = snapshot
        commentary = snapshot.get("_commentary_payload")
        self._queue_spectator_analysis(
            snapshot,
            force=bool(commentary and self._live_commentary_item.IsChecked()),
        )
        if commentary:
            if snapshot.get("is_account_player") is True:
                snapshot["last_ai_commentary"] = "Live AI commentary is unavailable during your active online game."
                return
            if (snapshot.get("is_account_player") is not False
                    or snapshot.get("feed_mode") not in {"public_delayed", "broadcast"}):
                snapshot["last_ai_commentary"] = "Waiting until Lichess confirms this is a spectator game."
                return
            analysis = snapshot.get("spectator_analysis") or {}
            if analysis.get("fen") == snapshot.get("fen"):
                commentary["engine_summary"] = analysis.get("ai_engine_summary")
                if self._queue_ai_commentary(commentary):
                    snapshot["last_ai_commentary"] = "Commentary is being generated with Stockfish analysis."
                return
            analysis_enabled = _spectator_analysis_enabled(self.database)
            analysis_allowed = (
                self._lichess_monitor_stop is not None and not self._lichess_monitor_stop.is_set()
                and snapshot.get("is_account_player") is False
                and snapshot.get("feed_mode") in {"public_delayed", "broadcast"}
            )
            if analysis_enabled and analysis_allowed:
                snapshot["_pending_ai_commentary"] = commentary
                snapshot["last_ai_commentary"] = "Waiting for Stockfish analysis before AI commentary."
                return
            commentary["engine_summary"] = (
                "No Stockfish analysis is available for this live position. Do not claim an engine evaluation. "
                "Live Stockfish analysis is available for verified spectator games when enabled in Live Games settings."
            )
            if self._queue_ai_commentary(commentary):
                snapshot["last_ai_commentary"] = "Commentary is being generated; live Stockfish analysis is off."

    def _set_live_game_id(self, game_id):
        if self._closing or self.IsBeingDeleted() or self._live_game_snapshot is None:
            return
        self._live_game_snapshot["game_id"] = game_id

    def _stop_lichess_monitor(self, _event):
        if self._lichess_monitor_stop is None:
            return
        self._lichess_monitor_stop.set()
        active = self._spectator_analysis_active
        if active is not None and active[0][0] == "lichess":
            active[1].set()
        self._lichess_monitor_client.close_stream()
        self.status.SetLabel("Stopping Lichess move monitoring…")

    def _on_lichess_stream_announcement(self, message):
        if self._closing or self.IsBeingDeleted():
            return
        self.status.SetLabel(message)
        self.announce_to_screen_reader(message)

    def _finish_lichess_monitor(self, error, saved_id=None, analyze_after_game=False):
        self._lichess_monitor_stop = None
        self._lichess_monitor_client = None
        if self._closing or self.IsBeingDeleted():
            return
        self._lichess_monitor_item.Enable(True)
        self._lichess_monitor_stop_item.Enable(False)
        self._lichess_item.Enable(True)
        self._lichess_history_item.Enable(True)
        if saved_id is not None:
            self._refresh_games()
        if error:
            self._on_lichess_stream_announcement(f"Lichess move monitoring ended: {error}")
        else:
            self._on_lichess_stream_announcement("Lichess move monitoring stopped.")
        if analyze_after_game and saved_id is not None and not error:
            self._start_postgame_review(saved_id)

    def _start_postgame_review(self, game_id):
        if getattr(self, "_postgame_review_in_progress", False):
            self._on_lichess_stream_announcement("Post-game Stockfish review is already running.")
            return
        engine_path = self.database.get_setting("engine.path", "") or ""
        if not _analysis_engine_configured(self.database):
            self._on_lichess_stream_announcement(
                "The game was recorded, but post-game review needs a configured local or cloud analysis engine."
            )
            return
        try:
            depth = int(self.database.get_setting("engine.game_depth", "14"))
            threads = int(self.database.get_setting("engine.threads", "1"))
            hash_mb = int(self.database.get_setting("engine.hash_mb", "128"))
            inaccuracy_cp = int(self.database.get_setting("analysis.inaccuracy_cp", "50"))
            mistake_cp = int(self.database.get_setting("analysis.mistake_cp", "100"))
            blunder_cp = int(self.database.get_setting("analysis.blunder_cp", "300"))
            if not 1 <= depth <= 99 or not 0 <= inaccuracy_cp < mistake_cp < blunder_cp:
                raise ValueError("Review depth or evaluation thresholds are invalid.")
            parsed = parse_pgn(self.database.get_game_pgn(game_id))
            username = self.database.get_setting("lichess.username", "") or ""
            white = (parsed.headers.get("White") or "").strip().casefold()
            black = (parsed.headers.get("Black") or "").strip().casefold()
            own_color = "White" if white == username.strip().casefold() else "Black" if black == username.strip().casefold() else None
            if not username or own_color is None or (white == black):
                raise ValueError("The saved game's player headers no longer verify the configured account.")
            moves = [
                {"ply": ply, "san": san, "fen": parsed.positions[ply]}
                for ply, san in enumerate(parsed.sans, 1)
            ]
        except (ChessDataError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
            self._on_lichess_stream_announcement(f"The game was recorded, but its post-game review could not start: {exc}")
            return

        self._postgame_review_in_progress = True
        cancel = threading.Event()
        self._postgame_review_cancel = cancel
        self._postgame_review_stop_item.Enable(True)
        self.status.SetLabel("Game finished. Running the selected fixed-depth post-game Stockfish review…")

        def work():
            try:
                with _configured_analysis_engine(self.database, engine_path, threads=threads, hash_mb=hash_mb,
                                                 options=_configured_engine_options(self.database)) as engine:
                    reviews = analyze_game(
                        engine,
                        parsed.positions[0],
                        moves,
                        depth=depth,
                        inaccuracy_cp=inaccuracy_cp,
                        mistake_cp=mistake_cp,
                        blunder_cp=blunder_cp,
                        cancel=cancel,
                    )
                self.database.save_game_review(game_id, depth, reviews)
                result = ([asdict(review) for review in reviews], own_color,
                          parsed.headers.get("Opening", ""), None, game_id)
            except AnalysisCancelled:
                result = (None, own_color, "", "cancelled", game_id)
            except Exception as exc:
                log.exception("Automatic post-game Stockfish review failed")
                result = (None, own_color, "", str(exc), game_id)
            wx.CallAfter(self._finish_postgame_review, result)

        threading.Thread(target=work, name="stockfish-postgame-review", daemon=True).start()

    def _cancel_postgame_review(self, _event):
        cancel = getattr(self, "_postgame_review_cancel", None)
        if cancel is not None:
            cancel.set()
            self._postgame_review_stop_item.Enable(False)
            self.status.SetLabel("Cancelling post-game review after the current engine position…")

    def _finish_postgame_review(self, result):
        self._postgame_review_in_progress = False
        self._postgame_review_cancel = None
        self._postgame_review_stop_item.Enable(False)
        if self._closing or self.IsBeingDeleted():
            return
        reviews, own_color, opening, error, game_id = result
        if error == "cancelled":
            self._on_lichess_stream_announcement("Post-game review was cancelled. No partial review was saved.")
            return
        if error:
            self._on_lichess_stream_announcement(
                f"The game was recorded, but automatic Stockfish review failed: {error}"
            )
            return
        own_reviews = [review for review in reviews if review["mover"] == own_color]
        opponent_reviews = [review for review in reviews if review["mover"] != own_color]
        self._on_lichess_stream_announcement("Post-game Stockfish review is complete. The accessible report is open.")
        body = (
            f"Completed Lichess game. The game had ended before this review started. "
            f"Verified account color: {own_color}. Opening: {opening or 'not recorded'}. "
            f"Fixed-depth engine estimates; threshold labels do not prove objective errors. "
            f"The review covers all {len(reviews)} moves. Your {len(own_reviews)} moves and the opponent's "
            f"{len(opponent_reviews)} moves are assessed independently. AI is not required for these Stockfish findings.\n\n"
        )
        username = self.database.get_setting("lichess.username", "") or ""
        try:
            reviewed_game = self.database.get_game(game_id)
            phase_summary = phase_accuracy_summary(reviewed_game["initial_fen"], reviews) if reviewed_game else {}
            phase_text = "Phase accuracy estimates: " + "; ".join(
                f"{phase.lower()} {stats['accuracy']:.1f}% across {stats['moves']} moves "
                f"(average loss {stats['mean_loss_cp']:.1f} centipawns)"
                for phase, stats in phase_summary.items()
            ) + ". These are local loss-based estimates, not official ratings."
        except (KeyError, ValueError):
            phase_text = "Phase accuracy estimates are unavailable."
        try:
            history_comparison = build_postgame_history_comparison(self.database, game_id, username)
        except (KeyError, ValueError, sqlite3.Error) as exc:
            log.exception("Could not compare the completed game with saved history")
            history_comparison = f"Historical comparison unavailable ({type(exc).__name__})."
        def side_summary(side_reviews):
            return (f"{sum(r['classification'] == 'Blunder threshold' for r in side_reviews)} blunder threshold, "
                    f"{sum(r['classification'] == 'Mistake threshold' for r in side_reviews)} mistake threshold, "
                    f"{sum(r['classification'] == 'Inaccuracy threshold' for r in side_reviews)} inaccuracy threshold, "
                    f"{sum(r['classification'] == 'Excellent move' for r in side_reviews)} excellent, "
                    f"{sum(r['classification'] == 'Good move' for r in side_reviews)} good")

        lines = [body, phase_text, history_comparison, "",
                 (f"Your move classifications: {side_summary(own_reviews)}. "
                  f"Opponent move classifications: {side_summary(opponent_reviews)}.\n"
                  f"Your missed winning opportunities: {sum(r['classification'] == 'Missed winning opportunity' for r in own_reviews)}."),
                 "Key moments (mistakes, inaccuracies, missed wins, and mate changes):"]
        key_moments = [review for review in reviews if review["classification"] in {
            "Blunder threshold", "Mistake threshold", "Inaccuracy threshold", "Missed winning opportunity",
            "Mate evaluation worsened",
        }]
        if key_moments:
            for review in key_moments:
                lines.append(f"Ply {review['ply']}: {review['mover']} {_spoken_move(self.database, review['san'])} — "
                             f"{review['classification']}; engine preferred {_spoken_move(self.database, review['best_move'])}.")
        else:
            lines.append("No threshold-level turning point was identified at this search depth.")
        lines.extend(["", "Complete move-by-move review:"])
        for review in reviews:
            loss = (f"{review['loss_cp']} centipawns estimated loss" if review["loss_cp"] is not None
                    else "mate score changed")
            lines.append(
                f"Ply {review['ply']}: {review['mover']} played {_spoken_move(self.database, review['san'])}. "
                f"{review['classification']}; {loss}. "
                f"Engine choice: {review['best_move']}. Before: {review['score_before']}; after: {review['score_after']}. "
                f"Line: {review['principal_variation'] or 'No continuation supplied.'}"
            )
        dialog = TextDisplayDialog(self, "Post-game Stockfish review", "\n".join(lines))
        dialog.ShowModal()
        dialog.Destroy()

    def _configure_ai(self, _event):
        self._show_settings_center(initial_tab="AI coach")

    def _selected_game_id(self):
        selected = self._selected_game_ids()
        return selected[0] if selected else None

    def _selected_game_ids(self):
        ids = []
        index = self.games.GetFirstSelected()
        while index >= 0:
            ids.append(self.games.GetItemData(index))
            index = self.games.GetNextSelected(index)
        return ids

    def _configure_game_filters(self, _event):
        dialog = GameFiltersDialog(self, self._game_filters, self.database)
        if dialog.ShowModal() == wx.ID_OK:
            try:
                filters = dialog.get_filters()
                self.database.search_games(self.search.GetValue(), **filters)
            except ValueError as exc:
                wx.MessageBox(str(exc), "Invalid game filters", wx.OK | wx.ICON_ERROR, self)
                dialog.Destroy()
                return
            self._game_filters = filters
            self._game_library_page = 0
            self._refresh_games()
        dialog.Destroy()

    def _show_reviewed_games(self, _event=None):
        """Open the library on games with saved Stockfish move reviews."""
        self.search.ChangeValue("")
        self._game_filters = {"reviewed": True}
        self._game_library_page = 0
        self.Show()
        self.Iconize(False)
        self.Raise()
        self._refresh_games()
        self.games.SetFocus()
        message = "Showing games with saved Stockfish reviews. Use Filters to adjust the review status."
        self.status.SetLabel(message)
        self.announce_to_screen_reader(message)

    def _show_unreviewed_games(self, _event=None):
        """Open the library on games that do not yet have saved engine reviews."""
        self.search.ChangeValue("")
        self._game_filters = {"reviewed": False}
        self._game_library_page = 0
        self.Show()
        self.Iconize(False)
        self.Raise()
        self._refresh_games()
        self.games.SetFocus()
        message = "Showing games without a saved Stockfish review. Open a game and choose Analyze game to review it."
        self.status.SetLabel(message)
        self.announce_to_screen_reader(message)

    def _show_game_library(self, _event=None):
        """Bring the main library workspace to the foreground."""
        self.Show()
        self.Iconize(False)
        self.Raise()
        self.games.SetFocus()
        message = "Game library ready. " + self.game_page_label.GetLabel()
        self.status.SetLabel(message)
        self.announce_to_screen_reader(message)

    def _search_database_position(self, _event):
        current = getattr(self, "_position_search_dialog", None)
        if current is not None and not current.IsBeingDeleted():
            current.Raise()
            current.SetFocus()
            return
        self._position_search_dialog = PositionSearchDialog(self, self.database)
        self._position_search_dialog.Show()

    def _save_library_search(self, _event=None):
        dialog = wx.TextEntryDialog(self, "Name this reusable search and filter set.", "Save library search")
        try:
            if dialog.ShowModal() != wx.ID_OK:
                return
            query = {"query": self.search.GetValue().strip(), **self._game_filters}
            self.database.save_library_search(dialog.GetValue(), query)
        except (ValueError, sqlite3.Error) as exc:
            wx.MessageBox(str(exc), "Could not save search", wx.OK | wx.ICON_INFORMATION, self)
            return
        self.status.SetLabel(f"Saved library search: {dialog.GetValue().strip()}.")

    def _choose_saved_search(self):
        searches = self.database.get_library_saved_searches()
        if not searches:
            wx.MessageBox("Save a library search first.", "No saved searches", wx.OK | wx.ICON_INFORMATION, self)
            return None
        dialog = wx.SingleChoiceDialog(self, "Choose a saved library search.", "Saved library searches",
                                       [entry["name"] for entry in searches])
        try:
            if dialog.ShowModal() != wx.ID_OK:
                return None
            return searches[dialog.GetSelection()]
        finally:
            dialog.Destroy()

    def _load_library_search(self, _event=None):
        try:
            item = self._choose_saved_search()
        except (sqlite3.Error, ValueError) as exc:
            wx.MessageBox(str(exc), "Could not load saved searches", wx.OK | wx.ICON_ERROR, self)
            return
        if item is None:
            return
        self.search.SetValue(str(item["query"].get("query", "")))
        self._game_filters = {key: value for key, value in item["query"].items() if key != "query"}
        self._game_library_page = 0
        self._refresh_games()
        self.status.SetLabel(f"Loaded saved library search: {item['name']}.")

    def _delete_library_search(self, _event=None):
        item = self._choose_saved_search()
        if item is None:
            return
        try:
            self.database.delete_library_saved_search(item["id"])
        except (KeyError, sqlite3.Error) as exc:
            wx.MessageBox(str(exc), "Could not delete saved search", wx.OK | wx.ICON_ERROR, self)
            return
        self.status.SetLabel(f"Deleted saved library search: {item['name']}.")

    def _show_player_dossier(self, _event=None):
        selected = self._selected_game_ids()
        default_name = ""
        if len(selected) == 1:
            game = self.database.get_game(selected[0])
            if game:
                default_name = game.get("white") or game.get("black") or ""
        name_dialog = wx.TextEntryDialog(self, "Enter the canonical player name from your library.",
                                         "Player dossier", default_name)
        try:
            if name_dialog.ShowModal() != wx.ID_OK:
                return
            player = name_dialog.GetValue().strip()
        finally:
            name_dialog.Destroy()
        if not player:
            return
        existing_aliases = self.database.get_player_aliases(player)
        alias_dialog = wx.TextEntryDialog(
            self, "Optional: comma-separated alternate spellings or usernames. Leave blank to clear aliases.",
            f"Name aliases for {player}", ", ".join(existing_aliases),
        )
        try:
            if alias_dialog.ShowModal() == wx.ID_OK:
                self.database.set_player_aliases(player, alias_dialog.GetValue().split(","))
        except (ValueError, sqlite3.Error) as exc:
            wx.MessageBox(str(exc), "Could not save aliases", wx.OK | wx.ICON_ERROR, self)
            return
        finally:
            alias_dialog.Destroy()
        try:
            profile = self.database.get_player_dossier(player)
        except (ValueError, sqlite3.Error) as exc:
            wx.MessageBox(str(exc), "Player dossier unavailable", wx.OK | wx.ICON_ERROR, self)
            return
        totals = profile["totals"]
        text = (f"{player}\nAliases: {', '.join(profile['aliases']) or 'none'}\n"
                f"Games: {totals.get('games', 0)}; wins {totals.get('wins', 0)}, draws {totals.get('draws', 0)}, "
                f"losses {totals.get('losses', 0)}, unfinished {totals.get('unfinished', 0)}. "
                f"Score: {profile['score_percent'] if profile['score_percent'] is not None else 'unavailable'}%. "
                f"Average recorded rating: {profile['average_rating'] or 'unknown'}.\n\n"
                "Results by year:\n" + "\n".join(
                    f"{item['year']}: {item.get('wins', 0)} wins, {item.get('draws', 0)} draws, "
                    f"{item.get('losses', 0)} losses, {item['games']} games" for item in profile["years"]
                ) + "\n\nMost played openings:\n" + "\n".join(
                    f"{item['opening']}: {item['games']} games" for item in profile["openings"]
                ) + "\n\nFrequent opponents:\n" + "\n".join(
                    f"{item['opponent']}: {item['games']} games, {item.get('wins', 0)} wins, "
                    f"{item.get('draws', 0)} draws, {item.get('losses', 0)} losses" for item in profile["opponents"]
                ))
        report = TextDisplayDialog(self, f"Player dossier: {player}", text)
        try:
            report.ShowModal()
        finally:
            report.Destroy()

    def _search_library_motif(self, _event=None):
        current = getattr(self, "_library_motif_dialog", None)
        if current is not None and not current.IsBeingDeleted():
            current.Raise()
            current.SetFocus()
            return
        self._library_motif_dialog = LibraryMotifSearchDialog(self, self.database)
        self._library_motif_dialog.Show()

    def _clear_game_filters(self, _event):
        self._game_filters = {}
        self._game_library_page = 0
        self._refresh_games()

    def _export_selected(self, _event):
        game_ids = self._selected_game_ids()
        if not game_ids:
            wx.MessageBox("Select a game first.", "No game selected", wx.OK | wx.ICON_INFORMATION, self)
            return
        with wx.FileDialog(self, "Export selected games as PGN", wildcard="PGN files (*.pgn)|*.pgn", style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            try:
                with open(dialog.GetPath(), "w", encoding="utf-8", newline="\n") as output:
                    output.write(self.database.get_games_pgn(game_ids))
            except (OSError, KeyError) as exc:
                wx.MessageBox(str(exc), "Could not export PGN", wx.OK | wx.ICON_ERROR, self)
                return
        self.status.SetLabel("PGN exported.")

    def _compare_selected_games(self, _event):
        game_ids = self._selected_game_ids()
        if len(game_ids) < 2:
            wx.MessageBox("Select at least two games to compare.", "Select games", wx.OK | wx.ICON_INFORMATION, self)
            return
        username = self.database.get_setting("lichess.username", "divine-9552") or ""
        try:
            report = build_game_comparison_report(self.database, game_ids, username)
        except (ValueError, KeyError, sqlite3.Error) as exc:
            wx.MessageBox(str(exc), "Could not compare games", wx.OK | wx.ICON_ERROR, self)
            return
        dialog = TextDisplayDialog(self, "Compare selected games", report)
        dialog.ShowModal()
        dialog.Destroy()

    def _compare_players(self, _event):
        username = (self.database.get_setting("lichess.username", "") or "").strip()
        dialog = PlayerComparisonInputDialog(self, username)
        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            return
        first, second = dialog.get_values()
        dialog.Destroy()
        try:
            result = self.database.compare_player_records(first, second)
        except (ValueError, sqlite3.Error) as exc:
            wx.MessageBox(str(exc), "Player comparison unavailable", wx.OK | wx.ICON_INFORMATION, self)
            return
        report = _format_player_comparison(result)
        view = TextDisplayDialog(self, f"Player comparison: {first} and {second}", report)
        view.ShowModal()
        view.Destroy()

    def _train_opponent_style(self, _event):
        dialog = OpponentStyleTrainingDialog(self, self.database)
        dialog.ShowModal()
        dialog.Destroy()

    def _queue_auto_player_learning(self):
        """Refresh at most two stale, previously trained player models off the UI thread."""
        if (self._closing or self.database.get_setting("ml.player.auto_learn", "true").casefold() != "true"):
            return
        running = self._auto_player_learning_thread
        if running is not None and running.is_alive():
            self._auto_player_learning_pending = True
            return
        try:
            names = self.database.stale_player_style_models(limit=2)
        except (ValueError, sqlite3.Error):
            log.exception("Could not list stale player models for automatic learning")
            return
        if not names:
            return
        self.status.SetLabel("Automatically updating previously trained player models in the background…")

        def work():
            updated, skipped, more_data = [], [], False
            for name in names:
                try:
                    old_signature = self.database.player_style_source_signature(name)
                    old_model = self.database.get_player_style_model(name, include_stale=True)
                    if old_signature is None or old_model is None:
                        skipped.append(name)
                        continue
                    old_game_id = int(old_model.get("last_game_id", 0))
                    if not self.database.incremental_player_learning_is_safe(name, old_signature):
                        skipped.append(name)
                        continue
                    if old_game_id:
                        initial_model = old_model
                    else:
                        # Older models did not store a resume point. Rebuild from the
                        # beginning in small batches instead of retraining all at once.
                        old_game_id = 0
                        initial_model = None

                    current_signature = self.database.player_style_signature(name)
                    last_game_id = old_game_id
                    consumed = 0

                    def next_games():
                        nonlocal last_game_id, consumed
                        for game_id, initial_fen, sans, color in self.database.iter_player_style_games_with_ids(
                                name, after_game_id=old_game_id):
                            if consumed >= 100:
                                break
                            consumed += 1
                            last_game_id = game_id
                            yield initial_fen, sans, color

                    model = train_player_style(next_games(), initial_model=initial_model, max_alternatives=4)
                    if consumed == 0 or model["positions"] <= int((old_model or {}).get("positions", 0)):
                        skipped.append(name)
                        continue
                    model["last_game_id"] = last_game_id
                    has_more = self.database.has_player_style_games_after(name, last_game_id)
                    self.database.save_player_style_model(
                        name, model, expected_signature=current_signature,
                        source_signature_override=old_signature if has_more else None,
                    )
                    updated.append((name, model["games"], model["positions"]))
                    more_data = more_data or has_more
                except Exception:
                    log.exception("Automatic local learning failed for %s", name)
                    skipped.append(name)
            if updated and not skipped:
                more_data = more_data or bool(self.database.stale_player_style_models(limit=1))
            wx.CallAfter(self._finish_auto_player_learning, updated, skipped, more_data)

        self._auto_player_learning_pending = False
        self._auto_player_learning_thread = threading.Thread(
            target=work, name="automatic-player-model-learning", daemon=True
        )
        self._auto_player_learning_thread.start()

    def _finish_auto_player_learning(self, updated, skipped, more_data):
        self._auto_player_learning_thread = None
        if self._closing or self.IsBeingDeleted():
            return
        if updated:
            message = "Automatic learning updated " + "; ".join(
                f"{name} ({games} games, {positions} decisions)" for name, games, positions in updated
            ) + "."
            self.status.SetLabel(message)
            self.announce_to_screen_reader(message)
        elif skipped:
            self.status.SetLabel(
                "Some player models remain stale. Use Ctrl+Alt+P on the relevant player's turn for a full refresh."
            )
        if self._auto_player_learning_pending:
            self._auto_player_learning_pending = False
            self._queue_auto_player_learning()
        elif more_data and self.database.get_setting("ml.player.auto_learn", "true").casefold() == "true":
            # Spread large-library updates over time rather than monopolizing a CPU core.
            wx.CallLater(10_000, self._queue_auto_player_learning)

    def _queue_auto_player_learning_from_import(self, imported):
        if imported and self.database.get_setting("ml.player.auto_learn", "true").casefold() == "true":
            self._queue_auto_player_learning()

    def _organize_selected_games(self, _event):
        game_ids = self._selected_game_ids()
        if not game_ids:
            wx.MessageBox("Select one or more games first.", "No games selected", wx.OK | wx.ICON_INFORMATION, self)
            return
        dialog = GameOrganizationDialog(self, self.database, game_ids)
        dialog.ShowModal()
        dialog.Destroy()
        self._refresh_games()

    def _find_duplicate_games(self, _event):
        dialog = DuplicateGamesDialog(self, self.database)
        dialog.ShowModal()
        dialog.Destroy()
        self._refresh_games()

    def _show_training_workspace(self, _event):
        dialog = TrainingWorkspaceDialog(self, self.database)
        dialog.ShowModal()
        dialog.Destroy()
        self._update_library_metrics()

    def _show_training_from_reviews(self, _event=None):
        """Open Training and start the saved-review exercise generator directly."""
        dialog = TrainingWorkspaceDialog(self, self.database)
        wx.CallAfter(dialog._generate_from_reviews, None)
        dialog.ShowModal()
        dialog.Destroy()
        self._update_library_metrics()

    def _show_local_chess_intelligence(self, _event=None):
        dialog = ChessIntelligenceDialog(self, self.database)
        dialog.ShowModal()
        dialog.Destroy()

    def _show_teach_me(self, _event):
        dialog = ChessLessonsDialog(self, self.database)
        dialog.ShowModal()
        dialog.Destroy()
        self._update_library_metrics()

    def _show_tournament_workspace(self, _event):
        dialog = TournamentWorkspaceDialog(self, self.database, self._selected_game_id())
        dialog.ShowModal()
        dialog.Destroy()
        self._update_library_metrics()

    def _show_coach_journal(self, _event):
        game_id = self._selected_game_id()
        game = self.database.get_game(game_id) if game_id is not None else None
        fen = game.get("final_fen") if game else None
        dialog = CoachJournalDialog(self, self.database, game_id=game_id, fen=fen)
        dialog.ShowModal()
        dialog.Destroy()

    def _create_selected_game_report(self, _event):
        game_id = self._selected_game_id()
        if game_id is None:
            wx.MessageBox("Select one saved game first.", "No game selected", wx.OK | wx.ICON_INFORMATION, self)
            return
        game = self.database.get_game(game_id)
        if game is None:
            wx.MessageBox("The selected game is no longer in the library.", "Game not found",
                          wx.OK | wx.ICON_INFORMATION, self)
            return
        dialog = GameViewerDialog(self, game, self.database.get_game_moves(game_id), self.database)
        self._active_game_viewer = dialog
        try:
            # Let the modal event loop start, then launch the report directly.
            wx.CallAfter(dialog._create_game_report)
            dialog.ShowModal()
        finally:
            self._active_game_viewer = None
            dialog.Destroy()

    def _delete_selected(self, _event):
        game_ids = self._selected_game_ids()
        if not game_ids:
            wx.MessageBox("Select a game first.", "No game selected", wx.OK | wx.ICON_INFORMATION, self)
            return
        rows = [self.database.get_delete_details(game_id) for game_id in game_ids]
        rows = [row for row in rows if row is not None]
        if not rows:
            self._refresh_games()
            wx.MessageBox("The selected games are no longer in the library.", "Games not found", wx.OK | wx.ICON_INFORMATION, self)
            return
        sample = "; ".join(
            f"{row['white'] or 'Unknown'} versus {row['black'] or 'Unknown'} ({row['date'] or 'date unknown'})"
            for row in rows[:3]
        )
        prompt = f"Permanently delete {len(rows)} selected game(s): {sample}"
        if len(rows) > 3:
            prompt += "; and others"
        if wx.MessageBox(prompt + "?", "Delete saved games", wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self) != wx.YES:
            return
        deleted_count = self.database.delete_games(game_ids)
        self._refresh_games()
        self._update_library_metrics()
        self.status.SetLabel(f"Deleted {deleted_count} game(s).")

    def _backup_database(self, _event):
        with wx.FileDialog(self, "Back up game library", wildcard="SQLite database (*.sqlite3)|*.sqlite3|All files|*.*", style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            try:
                self.database.backup_to(dialog.GetPath())
            except (OSError, ValueError) as exc:
                wx.MessageBox(str(exc), "Backup failed", wx.OK | wx.ICON_ERROR, self)
                return
        self.status.SetLabel("Game library backup created.")

    def _maintain_database(self, _event):
        if self._database_maintenance_in_progress:
            return
        self._database_maintenance_in_progress = True
        self._database_maintenance_item.Enable(False)
        self.status.SetLabel("Checking game library integrity and optimizing its indexes…")

        def work():
            try:
                result = (self.database.maintain(), None)
            except Exception as exc:
                log.exception("Game library maintenance failed")
                result = (None, f"{type(exc).__name__}: {exc}")
            wx.CallAfter(self._finish_database_maintenance, result)

        threading.Thread(target=work, name="database-maintenance", daemon=True).start()

    def _finish_database_maintenance(self, result):
        self._database_maintenance_in_progress = False
        if self._closing or self.IsBeingDeleted():
            return
        self._database_maintenance_item.Enable(True)
        summary, error = result
        if error:
            self.status.SetLabel("Game library maintenance failed; the library was not replaced.")
            self.announce_to_screen_reader(f"Game library maintenance failed: {error}")
            return
        message = (f"Game library integrity is {summary['integrity']}. "
                   f"Indexes optimized for {summary['game_count']} saved games.")
        self.status.SetLabel(message)
        self.announce_to_screen_reader(message)

    def _change_database_location(self, _event):
        if (self._restore_in_progress or self._history_import_in_progress or self._history_stats_in_progress
                or self._database_maintenance_in_progress
                or self._pgn_import_in_progress
                or self._lichess_monitor_stop is not None
                or getattr(self, "_postgame_review_in_progress", False)):
            wx.MessageBox("Stop active imports and monitoring before changing the game library location.",
                          "Library is busy", wx.OK | wx.ICON_INFORMATION, self)
            return
        with wx.FileDialog(
            self, "Choose game library file", defaultDir=str(self.database.path.parent),
            defaultFile=self.database.path.name,
            wildcard="SQLite database (*.sqlite3)|*.sqlite3|SQLite files (*.db)|*.db|All files|*.*",
            style=wx.FD_SAVE,
        ) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            target_path = Path(dialog.GetPath()).expanduser().resolve()
        if target_path == self.database.path.resolve():
            self.status.SetLabel("The selected file is already the active game library.")
            return
        existing_library = target_path.is_file() and target_path.stat().st_size > 0
        prompt = (
            f"Open the existing game library at {target_path}? The current library will remain unchanged."
            if existing_library else
            f"Copy the current game library to {target_path} and use that copy from now on?"
        )
        if wx.MessageBox(prompt, "Change game library location", wx.YES_NO | wx.ICON_QUESTION, self) != wx.YES:
            return
        new_database = None
        try:
            if existing_library:
                new_database = GameDatabase(target_path)
                health = new_database.get_health_summary()
                if health["integrity"] != "ok":
                    raise ValueError(f"The selected library failed SQLite integrity validation: {health['integrity']}")
            else:
                self.database.backup_to(target_path)
                new_database = GameDatabase(target_path)
                health = new_database.get_health_summary()
            save_database_path(target_path)
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
            if new_database is not None:
                new_database.close()
            wx.MessageBox(str(exc), "Could not change game library", wx.OK | wx.ICON_ERROR, self)
            return
        previous = self.database
        self.database = new_database
        previous.close()
        self._spectator_analysis_item.Check(_spectator_analysis_enabled(new_database))
        self._spectator_analysis_item.Enable(_analysis_engine_configured(new_database))
        self._refresh_games()
        self.status.SetLabel(f"Game library is now {target_path}.")
        self.announce_to_screen_reader(f"Game library changed. {health['game_count']} saved games.")

    def _restore_database(self, _event):
        with wx.FileDialog(
            self,
            "Select game library backup",
            wildcard="SQLite database (*.sqlite3;*.db)|*.sqlite3;*.db|All files|*.*",
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST,
        ) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            source = dialog.GetPath()
        answer = wx.MessageBox(
            "Restoring replaces the current game library, settings, analysis, and coaching history with the selected backup. Continue?",
            "Replace current game library",
            wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
            self,
        )
        if answer != wx.YES:
            return
        self._restore_in_progress = True
        self.Disable()
        self.status.SetLabel("Validating and restoring the selected backup…")

        def restore():
            try:
                self.database.restore_from(source)
                result = None
            except (OSError, ValueError, RuntimeError) as exc:
                result = str(exc)
            wx.CallAfter(self._finish_database_restore, result)

        threading.Thread(target=restore, name="database-restore", daemon=True).start()

    def _finish_database_restore(self, error):
        self._restore_in_progress = False
        if self._closing or self.IsBeingDeleted():
            return
        self.Enable()
        if error:
            self.status.SetLabel("Game library restore failed; the existing library was retained.")
            wx.MessageBox(error, "Restore failed", wx.OK | wx.ICON_ERROR, self)
            return
        self.search.SetValue("")
        self._spectator_analysis_item.Check(_spectator_analysis_enabled(self.database))
        self._spectator_analysis_item.Enable(_analysis_engine_configured(self.database))
        self._refresh_games()
        self.status.SetLabel("Game library restored from backup.")

    def _show_historical_stats(self, _event):
        if self._history_stats_in_progress:
            return
        username = self.database.get_setting("lichess.username", "divine-9552") or ""
        if not username:
            summary = "No player username is configured. Set a Lichess username to build historical statistics."
            dialog = TextDisplayDialog(self, "Historical statistics", summary)
            dialog.ShowModal()
            dialog.Destroy()
            return
        self._history_stats_in_progress = True
        self._history_stats_item.Enable(False)
        self.status.SetLabel("Building historical statistics from saved games…")

        def build_report():
            try:
                summary = self.database.historical_summary(username)
                pgns, truncated = self.database.get_player_game_pgns(username)
                clock_summary = summarize_clock_usage(pgns, username, truncated=truncated)
                if summary is None:
                    summary = f"No stored games could be matched to {username}. Import games with player names to build historical statistics."
                summary = f"{summary}\n\n{clock_summary}"
                result = (summary, None)
            except Exception as exc:
                log.exception("Could not build historical statistics")
                result = (None, str(exc))
            wx.CallAfter(self._finish_historical_stats, result)

        threading.Thread(target=build_report, name="historical-statistics", daemon=True).start()

    def _finish_historical_stats(self, result):
        self._history_stats_in_progress = False
        self._history_stats_item.Enable(True)
        if self._closing or self.IsBeingDeleted():
            return
        summary, error = result
        if error:
            self.status.SetLabel("Historical statistics could not be built.")
            wx.MessageBox(error, "Historical statistics failed", wx.OK | wx.ICON_ERROR, self)
            return
        self.status.SetLabel("Historical statistics ready.")
        dialog = TextDisplayDialog(self, "Historical statistics", summary)
        dialog.ShowModal()
        dialog.Destroy()

    def _show_opening_explorer(self, _event):
        if self._opening_repertoire_in_progress:
            return
        username = (self.database.get_setting("lichess.username", "") or "").strip()
        if not username:
            dialog = wx.TextEntryDialog(
                self,"Enter the exact player name used in your imported PGN headers.",
                "Opening performance", "",
            )
            if dialog.ShowModal() != wx.ID_OK:
                dialog.Destroy()
                return
            username = dialog.GetValue().strip()
            dialog.Destroy()
        if not username:
            wx.MessageBox("Enter your exact PGN player name to build an opening performance report.",
                          "Player name required", wx.OK | wx.ICON_INFORMATION, self)
            return
        self._opening_repertoire_in_progress = True
        self.status.SetLabel("Building your opening repertoire from saved games…")

        def work():
            try:
                result = (self.database.opening_repertoire(username), None)
            except Exception as exc:
                log.exception("Could not build the opening repertoire")
                result = (None, str(exc))
            wx.CallAfter(self._finish_opening_explorer, username, result)

        threading.Thread(target=work, name="opening-repertoire", daemon=True).start()

    def _finish_opening_explorer(self, username, result):
        self._opening_repertoire_in_progress = False
        if self._closing or self.IsBeingDeleted():
            return
        records, error = result
        if error:
            self.status.SetLabel(f"Opening repertoire could not be built: {error}")
            wx.MessageBox(error,"Opening performance unavailable",wx.OK|wx.ICON_ERROR,self)
            self.announce_to_screen_reader(f"Opening performance unavailable: {error}")
            return
        self.status.SetLabel(f"Opening repertoire ready: {sum(item['games'] for item in records)} games grouped.")
        dialog = OpeningExplorerDialog(self, records, username)
        dialog.ShowModal()
        dialog.Destroy()

    def _show_repertoire(self, _event):
        # The primary repertoire view is generated from the player's actual
        # saved games; manual study lines remain available from that view.
        self._show_opening_explorer(_event)

    def _show_saved_repertoire(self, _event):
        dialog = OpeningRepertoireDialog(self, self.database)
        dialog.ShowModal()
        dialog.Destroy()

    def _show_study_resources(self, _event):
        dialog = StudyResourcesDialog(self, self.database)
        dialog.ShowModal()
        dialog.Destroy()
        self._update_library_metrics()

    def _set_analysis_thresholds(self, _event):
        self._show_settings_center(initial_tab="Engine & analysis")

    def _finish_lichess_import(self, url, result):
        if self._closing or self.IsBeingDeleted():
            return
        pgn_text, error = result
        if error:
            self.status.SetLabel(f"Lichess import failed: {error}")
            _play_ui_sound("Error")
            self.announce_to_screen_reader(f"Lichess import failed: {error}")
            return
        try:
            games = parse_pgns(pgn_text)
            for game in games:
                self.database.import_game(game, source="lichess", game_url=url)
        except (ChessDataError, ValueError, sqlite3.Error) as exc:
            self.status.SetLabel(f"Lichess PGN was invalid: {exc}")
            _play_ui_sound("Error")
            self.announce_to_screen_reader(f"Lichess import failed: {exc}")
            return
        self._refresh_games()
        _play_ui_sound("GenericNotify")
        self.status.SetLabel(f"Imported {len(games)} Lichess game(s).")
        self._update_library_metrics()
        self.announce_to_screen_reader(self.status.GetLabel())
        self._queue_auto_player_learning_from_import(len(games))

    def _open_game(self, event=None):
        get_index = getattr(event, "GetIndex", None)
        index = get_index() if callable(get_index) else self.games.GetFirstSelected()
        if index < 0:
            self.announce_to_screen_reader("Select one game to open and review.")
            return
        game_id = self.games.GetItemData(index)
        self._open_game_by_id(game_id)

    def _open_latest_game(self, _event=None):
        """Resume the most recent dated game from a dashboard or command palette."""
        try:
            latest = self.database.search_games(limit=1, sort_by="date_desc")
        except (sqlite3.Error, ValueError) as exc:
            message = f"Could not find a recent game: {exc}"
            self.status.SetLabel(message)
            self.announce_to_screen_reader(message)
            return
        if not latest:
            message = "There are no saved games to review yet. Import a PGN or a Lichess game first."
            self.status.SetLabel(message)
            self.announce_to_screen_reader(message)
            return
        self._open_game_by_id(latest[0]["id"])

    def _open_game_by_id(self, game_id):
        """Open a saved game by its stable database identity, independent of list selection."""
        row = self.database.get_game(game_id)
        if row:
            moves = self.database.get_game_moves(game_id)
            dialog = GameViewerDialog(self, row, moves, self.database)
            self._active_game_viewer = dialog
            try:
                dialog.ShowModal()
            finally:
                self._active_game_viewer = None
                dialog.Destroy()
                self._update_library_metrics()

    def _on_game_library_shortcut(self, event):
        key = event.GetKeyCode()
        held = getattr(self, "_held_dialog_keys", set())
        if key in held:
            return
        held.add(key)
        shortcut = _event_shortcut(event)
        contextual_actions = {
            "ctrl+shift+r": ("one", self._create_selected_game_report, "Select one game to create its report."),
            "ctrl+shift+c": ("many", self._compare_selected_games, "Select at least two games to compare."),
            "ctrl+shift+g": ("many", self._organize_selected_games, "Select one or more games to organize."),
            "ctrl+shift+e": ("many", self._export_selected, "Select one or more games to export."),
            "ctrl+shift+t": ("one", self._show_tournament_workspace, "Select one game to prepare for its opponent."),
        }
        if shortcut in contextual_actions:
            selection_kind, action, empty_message = contextual_actions[shortcut]
            selected_count = len(self._selected_game_ids())
            valid = selected_count == 1 if selection_kind == "one" else selected_count > 0
            if shortcut == "ctrl+shift+c":
                valid = selected_count >= 2
            if valid:
                action(None)
            else:
                self.announce_to_screen_reader(empty_message)
            return
        plain_key = not (event.ControlDown() or event.AltDown() or event.ShiftDown())
        if plain_key and key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER, ord("O"), ord("o")):
            index = self.games.GetFirstSelected()
            if index >= 0:
                class SelectedGameEvent:
                    def GetIndex(self):
                        return index
                self._open_game(SelectedGameEvent())
                return
            self.announce_to_screen_reader("Select a saved game first.")
            return
        event.Skip()

    def _ask_ai_about_live_position(self, live, board):
        dialog = AICoachPromptDialog(
            self, "Ask about the current verified live position.",
            self.database.get_setting("ai.prompt_preset", "coach"),
        )
        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            return
        question, prompt_preset = dialog.get_values()
        dialog.Destroy()
        if not question:
            return
        self.database.set_setting("ai.prompt_preset", prompt_preset)
        model = (self.database.get_setting("ai.model", "") or "").strip()
        if not model:
            wx.MessageBox("Set an AI model in Settings → Settings center → AI coach tab first.",
                          "AI coach not configured", wx.OK | wx.ICON_INFORMATION, self)
            return
        opening = recognize_position(board.fen())
        analysis = live.get("spectator_analysis") or {}
        engine_summary = None
        if analysis.get("fen") == board.fen():
            engine_summary = analysis.get("ai_engine_summary")
        username = (self.database.get_setting("lichess.username", "divine-9552") or "").strip()
        try:
            history = self.database.historical_summary(username) if username else None
        except sqlite3.Error:
            log.exception("Could not load live-game coaching history")
            history = None
        from .ai_coach import CoachContext
        color = live.get("player_color")
        context = CoachContext(
            fen=board.fen(),
            player_color="white" if color is True else "black" if color is False else None,
            pgn=live.get("pgn"),
            opening=opening.name if opening else None,
            engine_summary=engine_summary,
            historical_context=history,
        )
        try:
            temperature_value = (self.database.get_setting("ai.temperature", "") or "").strip()
            settings = {
                "model": model,
                "base_url": self.database.get_setting("ai.endpoint", "") or None,
                "timeout": int(self.database.get_setting("ai.timeout", "30")),
                "temperature": float(temperature_value) if temperature_value else None,
                "max_output_tokens": int(self.database.get_setting("ai.max_output_tokens", "600")),
                "streaming": self.database.get_setting("ai.streaming", "false").casefold() == "true",
                "custom_instructions": self.database.get_setting("ai.instructions", "") or "",
                "prompt_preset": prompt_preset,
                "detail_level": self.database.get_setting("ai.detail_level", "standard") or "standard",
            }
        except ValueError as exc:
            wx.MessageBox(f"AI settings are invalid: {exc}", "AI coach settings", wx.OK | wx.ICON_ERROR, self)
            return
        ply = int(live.get("move_count", live.get("ply", 0)) or 0)
        answer_dialog = CoachAnswerDialog(self, "")
        answer_dialog.set_generating()

        def work():
            try:
                api_key = CredentialStore().get("openai_api_key")
                if not api_key:
                    raise RuntimeError("Save an API key in Settings → Settings center → AI coach tab first.")
                from .ai_coach import AICoach
                coach = AICoach(api_key=api_key, **settings)
                answer = coach.ask(
                    question,
                    context,
                    on_chunk=lambda chunk: wx.CallAfter(answer_dialog.append_chunk, chunk),
                )
                result = (answer, None)
            except Exception as exc:  # noqa: BLE001 - provider and network exceptions vary.
                log.error("Live-position AI coaching failed (%s)", type(exc).__name__)
                result = (None, str(exc))
            wx.CallAfter(self._finish_live_coaching, question, context, ply, answer_dialog, result)

        threading.Thread(target=work, name="live-ai-coaching-request", daemon=True).start()
        answer_dialog.ShowModal()
        answer_dialog.Destroy()

    def _finish_live_coaching(self, question, context, ply, answer_dialog, result):
        if self._closing or self.IsBeingDeleted():
            return
        answer, error = result
        if error:
            answer_dialog.finish(f"AI coaching failed: {error}")
            self.announce_to_screen_reader("AI coaching request failed. The response window contains the error.")
            return
        try:
            self.database.save_coaching_session(None, ply, question, answer, asdict(context))
        except Exception as exc:
            log.exception("Could not save live-position coaching session")
            wx.MessageBox(f"The answer arrived but could not be saved: {exc}", "AI coach",
                          wx.OK | wx.ICON_WARNING, self)
        answer_dialog.finish(answer)
        self.announce_to_screen_reader("AI coaching response is complete. Read the response window and close it when finished.")

    def dispatch_game_action(self, action):
        viewer = self._active_game_viewer
        callback = getattr(viewer, action, None) if viewer is not None else None
        if callable(callback) and not viewer.IsBeingDeleted():
            callback(None)
            return True
        if self._lichess_monitor_stop is None:
            return False
        live = self._live_game_snapshot or {}
        board = chess.Board(live["fen"]) if live.get("fen") else None
        if action == "_gesture_announce_position":
            if board is None:
                self.announce_to_screen_reader("The live position is not verified yet.")
            else:
                style = self.database.get_setting("chess.position_announcement_style", "full")
                self.announce_to_screen_reader(describe_position(board, style=style))
            return True
        if action == "_gesture_announce_game_status":
            if board is None:
                self.announce_to_screen_reader("The live game is connecting; its position and status are not verified yet.")
            else:
                white = live.get("white") or "Unknown"
                black = live.get("black") or "Unknown"
                color = live.get("player_color") or "unknown"
                side = "White" if board.turn == chess.WHITE else "Black"
                self.announce_to_screen_reader(
                    f"Live game status: {white} as White versus {black} as Black; your verified color {color}; "
                    f"{live.get('status') or live.get('result') or 'in progress'}; {side} to move on move {board.fullmove_number}; "
                    f"{live.get('move_count', live.get('ply', 0))} verified ply updates received."
                )
            return True
        spectator_source = live.get("feed_mode") in {"public_delayed", "broadcast"}
        verified_spectator = live.get("is_account_player") is False and spectator_source
        spectator_analysis_allowed = verified_spectator and _spectator_analysis_enabled(self.database)
        if verified_spectator and action == "_ask_coach":
            if board is not None:
                self._ask_ai_about_live_position(live, board)
            else:
                self.announce_to_screen_reader("The live spectator position is not verified yet; AI coaching is unavailable.")
            return True
        if spectator_analysis_allowed:
            analysis = live.get("spectator_analysis", {})
            if action == "_analyze_position":
                if board is not None:
                    self._queue_spectator_analysis(live, force=True)
                    self.announce_to_screen_reader("Spectator Stockfish analysis queued for the current verified position.")
                else:
                    self.announce_to_screen_reader("The live spectator position is not verified yet.")
                return True
            if action == "_gesture_announce_best_move":
                if analysis.get("fen") == live.get("fen"):
                    self.announce_to_screen_reader(
                        f"{analysis['best_move']} {_spoken_evaluation(analysis['best_score'])}"
                    )
                else:
                    self.announce_to_screen_reader("Spectator Stockfish analysis is pending for this position.")
                    self._queue_spectator_analysis(live, force=True)
                return True
            if action == "_gesture_announce_evaluation":
                if analysis.get("fen") == live.get("fen"):
                    self.announce_to_screen_reader(
                        f"{analysis['white_eval']}; {analysis['black_eval']}"
                    )
                else:
                    self.announce_to_screen_reader("Spectator Stockfish evaluation is pending for this position.")
                    self._queue_spectator_analysis(live, force=True)
                return True
            if action == "_gesture_announce_candidates":
                if analysis.get("fen") == live.get("fen"):
                    self.announce_to_screen_reader(
                        "; ".join(
                            f"{item['san']} {_spoken_evaluation(item['score'])}"
                            for item in analysis.get("candidates", [])
                        ) or "No candidates available."
                    )
                else:
                    self.announce_to_screen_reader("Stockfish candidate lines are pending for this position.")
                    self._queue_spectator_analysis(live, force=True)
                return True
            if action == "_gesture_announce_opening" and board is not None:
                match = recognize_position(board.fen())
                if match:
                    self.announce_to_screen_reader(
                        f"Verified opening theory: {match.name}, ECO {match.eco}, matched through {match.matched_ply} plies."
                    )
                else:
                    self.announce_to_screen_reader("No opening matched this position in the bundled database.")
                return True
        if action in {
            "_analyze_position", "_ask_coach", "_gesture_announce_best_move",
            "_gesture_announce_evaluation", "_gesture_announce_candidates", "_gesture_announce_opening",
        }:
            message = ("Live engine and AI move advice are available only for verified spectator games and broadcasts. "
                       "Your own active online game is saved for post-game analysis.")
            if live.get("is_account_player") is False and not _spectator_analysis_enabled(self.database):
                message = "Enable Stockfish analysis for verified spectator positions in Settings → Lichess & live."
            self.announce_to_screen_reader(message)
            return True
        return False


class _ChessSquareAccessible(wx.Accessible):
    """Expose each square's changing piece and legal moves through MSAA/UIA."""

    def __init__(self, window, name_getter, description_getter):
        super().__init__(window)
        self._name_getter = name_getter
        self._description_getter = description_getter

    def GetName(self, child_id):
        return wx.ACC_OK, self._name_getter()

    def GetDescription(self, child_id):
        return wx.ACC_OK, self._description_getter()

    def GetRole(self, child_id):
        return wx.ACC_OK, wx.ROLE_SYSTEM_PUSHBUTTON

    def GetDefaultAction(self, child_id):
        return wx.ACC_OK, "Select square"


class ChessBoardPanel(wx.Panel):
    """Lichess-style chessboard with square names and arrow-key navigation."""

    _GLYPHS: ClassVar[dict[tuple[chess.Color, int], str]] = {
        (chess.WHITE, chess.KING): "♔", (chess.WHITE, chess.QUEEN): "♕",
        (chess.WHITE, chess.ROOK): "♖", (chess.WHITE, chess.BISHOP): "♗",
        (chess.WHITE, chess.KNIGHT): "♘", (chess.WHITE, chess.PAWN): "♙",
        (chess.BLACK, chess.KING): "♚", (chess.BLACK, chess.QUEEN): "♛",
        (chess.BLACK, chess.ROOK): "♜", (chess.BLACK, chess.BISHOP): "♝",
        (chess.BLACK, chess.KNIGHT): "♞", (chess.BLACK, chess.PAWN): "♟",
    }

    def __init__(self, parent, *, announce=None, square_selected=None, shortcut_pressed=None):
        super().__init__(parent)
        self._board = chess.Board()
        self._flipped = False
        self._cursor_square = chess.E4
        self._last_move = None
        self._announce = announce
        self._square_selected = square_selected
        self._shortcut_pressed = shortcut_pressed
        self._voice_move_active = False
        self._voice_move_release = None
        self._selected_recording_square = None
        self._position_initialized = False
        self._last_layout_flipped = None
        self._engine_hint_move = None
        self._engine_hint_line = ""
        self._engine_hint_visible = False
        self._annotation_arrows: list[tuple[int, int, str]] = []
        self._annotation_squares: list[tuple[int, str]] = []
        self._legal_destinations_by_square = {}
        self._current_square_size = 30
        self._current_glyph_size = 36
        self.squares = {}
        self._square_accessibles = {}
        self.SetName("Chessboard")
        self.position_summary = wx.StaticText(self, label="Move 1 · White to move")
        self.position_summary.SetName("Chessboard move number, side to move, and check status")
        summary_font = self.position_summary.GetFont()
        summary_font.SetWeight(wx.FONTWEIGHT_BOLD)
        self.position_summary.SetFont(summary_font)
        grid = wx.GridBagSizer(vgap=1, hgap=1)
        self._square_grid = grid
        self._coordinate_labels = []
        for column in range(10):
            blank = wx.StaticText(self, label="")
            blank.SetMinSize((17, 17))
            grid.Add(blank, (0, column), flag=wx.ALIGN_CENTER)
            self._coordinate_labels.append(blank)
        # Explicitly select Windows' chess-symbol font. Generic dialog fonts can
        # render these characters as tiny fallback glyphs or empty boxes.
        font = wx.Font(36, wx.FONTFAMILY_DEFAULT, wx.FONTSTYLE_NORMAL,
                       wx.FONTWEIGHT_NORMAL, faceName="Segoe UI Symbol")
        for row in range(8):
            rank = 1 + row if self._flipped else 8 - row
            left_rank = wx.StaticText(self, label=str(rank))
            left_rank.SetName(f"Rank {rank} coordinate")
            left_rank.SetMinSize((17, -1))
            grid.Add(left_rank, (row + 1, 0), flag=wx.ALIGN_CENTER)
            self._coordinate_labels.append(left_rank)
            for column in range(8):
                square = self._square_at(row, column)
                button = wx.Button(self, label="", style=wx.BU_EXACTFIT)
                button.SetName(self._square_name(square))
                # Keep the custom object on the control: wx owns the native
                # accessible interface, while the getters read live board state.
                accessible = _ChessSquareAccessible(
                    button,
                    lambda sq=square: self._square_accessible_name(sq),
                    lambda sq=square: self._square_accessible_description(sq),
                )
                button.SetAccessible(accessible)
                self._square_accessibles[square] = accessible
                button.SetFont(font)
                button.SetMinSize((30, 30))
                button.Bind(wx.EVT_BUTTON, lambda _event, sq=square: self._on_square_button(sq))
                self.squares[square] = button
                grid.Add(button, (row + 1, column + 1), flag=wx.EXPAND)
            right_rank = wx.StaticText(self, label=str(rank))
            right_rank.SetName(f"Rank {rank} coordinate")
            right_rank.SetMinSize((17, -1))
            grid.Add(right_rank, (row + 1, 9), flag=wx.ALIGN_CENTER)
            self._coordinate_labels.append(right_rank)
        for column in range(10):
            blank = wx.StaticText(self, label="")
            blank.SetMinSize((17, 17))
            grid.Add(blank, (9, column), flag=wx.ALIGN_CENTER)
            self._coordinate_labels.append(blank)
        for column in range(8):
            file_index = 7 - column if self._flipped else column
            coordinate = wx.StaticText(self, label=chess.FILE_NAMES[file_index])
            coordinate.SetName(f"File {chess.FILE_NAMES[file_index]} coordinate")
            coordinate.SetMinSize((-1, 17))
            # Replace the bottom-row blank at this square's column.
            grid.Detach(self._coordinate_labels[26 + column + 1])
            grid.Add(coordinate, (9, column + 1), flag=wx.ALIGN_CENTER)
            self._coordinate_labels[26 + column + 1] = coordinate
        for index in range(1, 9):
            grid.AddGrowableCol(index, 1)
            grid.AddGrowableRow(index, 1)
        layout = wx.BoxSizer(wx.VERTICAL)
        layout.Add(self.position_summary, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 4)
        layout.Add(grid, 1, wx.EXPAND | wx.ALL, 3)
        self.SetSizer(layout)
        self.SetMinSize((280, 310))
        self.Bind(wx.EVT_SIZE, self._resize_to_available_space)
        self.Bind(wx.EVT_CHAR_HOOK, self._on_key_down)
        self.set_position(self._board.fen())

    def _resize_to_available_space(self, event):
        """Scale the board squares and chess glyphs to fit the parent workspace."""
        width, height = self.GetClientSize()
        if width > 0 and height > 0:
            # Keep room for both coordinate gutters, the move summary, and grid borders.
            square_size = max(30, min(58, (width - 42) // 8, (height - 58) // 8))
            glyph_size = max(18, min(36, round(square_size * 0.62)))
            if square_size != self._current_square_size:
                self._current_square_size = square_size
                for button in self.squares.values():
                    button.SetMinSize((square_size, square_size))
            if glyph_size != self._current_glyph_size:
                self._current_glyph_size = glyph_size
                font = wx.Font(glyph_size, wx.FONTFAMILY_DEFAULT, wx.FONTSTYLE_NORMAL,
                               wx.FONTWEIGHT_NORMAL, faceName="Segoe UI Symbol")
                for button in self.squares.values():
                    button.SetFont(font)
            self.Layout()
        if event is not None:
            event.Skip()

    @staticmethod
    def _square_name(square):
        return chess.square_name(square)

    def _square_at(self, row, column):
        rank = row if self._flipped else 7 - row
        file_index = 7 - column if self._flipped else column
        return chess.square(file_index, rank)

    def set_position(self, fen, last_move=None):
        previous_board = self._board
        previous_fen = previous_board.fen()
        layout_needed = self._last_layout_flipped != self._flipped
        self._board = chess.Board(fen)
        legal_destinations = {}
        for move in self._board.legal_moves:
            legal_destinations.setdefault(move.from_square, []).append(chess.square_name(move.to_square))
        self._legal_destinations_by_square = {
            square: tuple(destinations) for square, destinations in legal_destinations.items()
        }
        if (self._position_initialized and fen != previous_fen and last_move is not None
                and last_move in previous_board.legal_moves):
            _play_chess_move_sound(
                self._board, last_move, previous_board.is_capture(last_move)
            )
        self._position_initialized = True
        self._last_move = last_move
        self._update_coordinates()
        self._update_position_summary()
        for row in range(8):
            for column in range(8):
                square = self._square_at(row, column)
                button = self.squares[square]
                piece = self._board.piece_at(square)
                if piece:
                    glyph = self._GLYPHS[(piece.color, piece.piece_type)]
                    label = glyph
                else:
                    label = ""
                arrow_glyph = self._annotation_arrow_glyph(square)
                square_mark = self._annotation_square_glyph(square)
                accessible_name = self._square_accessible_name(square)
                if button.GetName() != accessible_name:
                    button.SetName(accessible_name)
                rendered_label = label + arrow_glyph + square_mark
                if button.GetLabel() != rendered_label:
                    button.SetLabel(rendered_label)
                background = self._square_background(square)
                annotation_color = self._annotation_color(square)
                if annotation_color:
                    background = annotation_color
                if button.GetBackgroundColour().GetAsString(wx.C2S_HTML_SYNTAX).casefold() != background.casefold():
                    button.SetBackgroundColour(background)
                if button.GetForegroundColour().GetAsString(wx.C2S_HTML_SYNTAX).casefold() != "#202020":
                    button.SetForegroundColour("#202020")
        # Moves do not change the board's geometry. Running a full layout after
        # every position update needlessly adds work to the UI event handler.
        if layout_needed:
            self.Layout()

    def _update_coordinates(self):
        files = [chess.FILE_NAMES[7 - index if self._flipped else index] for index in range(8)]
        ranks = [str(index + 1 if self._flipped else 8 - index) for index in range(8)]
        if self._last_layout_flipped != self._flipped:
            for button in self.squares.values():
                self._square_grid.Detach(button)
            for row in range(8):
                for column in range(8):
                    square = self._square_at(row, column)
                    button = self.squares[square]
                    self._square_grid.Add(button, (row + 1, column + 1), flag=wx.EXPAND)
            self._last_layout_flipped = self._flipped
        # The coordinate grid contains its top file row, side ranks, and bottom row.
        for index, file_name in enumerate(files):
            self._coordinate_labels[1 + index].SetLabel(file_name)
            self._coordinate_labels[1 + index].SetName(f"File {file_name} coordinate")
            self._coordinate_labels[-9 + index].SetLabel(file_name)
            self._coordinate_labels[-9 + index].SetName(f"File {file_name} coordinate")
        for index, rank in enumerate(ranks):
            row_start = 10 + index * 2
            self._coordinate_labels[row_start].SetLabel(rank)
            self._coordinate_labels[row_start].SetName(f"Rank {rank} coordinate")
            self._coordinate_labels[row_start + 1].SetLabel(rank)
            self._coordinate_labels[row_start + 1].SetName(f"Rank {rank} coordinate")

    def _update_position_summary(self):
        side = "White" if self._board.turn == chess.WHITE else "Black"
        details = [f"Move {self._board.fullmove_number}", f"{side} to move"]
        if self._board.is_checkmate():
            details.append("checkmate")
        elif self._board.is_check():
            details.append("in check")
        elif self._board.is_stalemate():
            details.append("stalemate")
        self.position_summary.SetLabel("   ·   ".join(details))

    def set_selected_square(self, square):
        previous = self._selected_recording_square
        self._selected_recording_square = square
        self._refresh_square_colors(previous, square)

    def _square_background(self, square):
        if self._engine_hint_move and square in {
            self._engine_hint_move.from_square, self._engine_hint_move.to_square
        }:
            if self._engine_hint_visible:
                return "#F7A94A" if square == self._engine_hint_move.from_square else "#E97637"
        if square == self._selected_recording_square:
            return "#8BC6F2"
        if square == self._cursor_square:
            return "#F7EC6E"
        annotation_color = self._annotation_color(square)
        if annotation_color:
            return annotation_color
        if self._last_move and square in {self._last_move.from_square, self._last_move.to_square}:
            return "#CDD26A"
        light_square = (chess.square_file(square) + chess.square_rank(square)) % 2 == 1
        return "#F0D9B5" if light_square else "#769656"

    def _engine_hint_description(self, square):
        move = getattr(self, "_engine_hint_move", None)
        if move is None or square not in {move.from_square, move.to_square}:
            return ""
        source, destination = chess.square_name(move.from_square), chess.square_name(move.to_square)
        role = "arrow starts here" if square == move.from_square else "arrow points here"
        line = getattr(self, "_engine_hint_line", "")
        return f"Stockfish arrow {source} to {destination}; {role}. {line}".strip()

    def set_engine_hint(self, move=None, line=""):
        self._engine_hint_move = move
        self._engine_hint_line = line
        self._engine_hint_visible = True
        self.set_position(self._board.fen(), self._last_move)

    def set_annotation_marks(self, arrows=(), squares=()):
        self._annotation_arrows = list(arrows)
        self._annotation_squares = list(squares)
        self.set_position(self._board.fen(), self._last_move)

    def _annotation_description(self, square):
        pieces = []
        for source, target, color in self._annotation_arrows:
            if square == source:
                pieces.append(f"{color} arrow starts here and points to {chess.square_name(target)}")
            elif square == target:
                pieces.append(f"{color} arrow arrives here from {chess.square_name(source)}")
        for target, color in self._annotation_squares:
            if square == target:
                pieces.append(f"{color} square mark")
        return "; ".join(pieces)

    def _annotation_arrow_glyph(self, square):
        for source, target, _color in self._annotation_arrows:
            if square != source:
                continue
            dx = chess.square_file(target) - chess.square_file(source)
            dy = chess.square_rank(target) - chess.square_rank(source)
            if dx == 0: return " ↑" if dy > 0 else " ↓"
            if dy == 0: return " →" if dx > 0 else " ←"
            if dx > 0: return " ↗" if dy > 0 else " ↘"
            return " ↖" if dy > 0 else " ↙"
        return ""

    def _annotation_square_glyph(self, square):
        return " ●" if any(target == square for target, _color in self._annotation_squares) else ""

    def _annotation_color(self, square):
        for source, target, color in self._annotation_arrows:
            if square in {source, target}:
                return {"green": "#A8D5A2", "red": "#F0A7A7", "blue": "#A9C9EA", "yellow": "#F1DC83"}.get(color)
        for target, color in self._annotation_squares:
            if square == target:
                return {"green": "#A8D5A2", "red": "#F0A7A7", "blue": "#A9C9EA", "yellow": "#F1DC83"}.get(color)
        return None

    def toggle_engine_hint_flash(self):
        if self._engine_hint_move is None:
            return
        self._engine_hint_visible = not self._engine_hint_visible
        for square in {self._engine_hint_move.from_square, self._engine_hint_move.to_square}:
            button = self.squares[square]
            button.SetBackgroundColour(self._square_background(square))
            button.Refresh()

    def clear_engine_hint(self):
        if getattr(self, "_engine_hint_move", None) is None:
            return
        self._engine_hint_move = None
        self._engine_hint_line = ""
        self._engine_hint_visible = False
        self.set_position(self._board.fen(), self._last_move)

    def _announce_square(self, square, *, activate=False):
        description = self._square_accessible_name(square)
        if activate:
            if self._square_selected:
                self._square_selected(square, description)
            return
        if self._announce:
            self._announce(description)

    def _square_accessible_name(self, square):
        piece = self._board.piece_at(square)
        square_name = chess.square_name(square)
        if piece is None:
            return square_name
        parts = [square_name, f"{'White' if piece.color == chess.WHITE else 'Black'} {chess.piece_name(piece.piece_type)}"]
        destinations = self._legal_destinations_by_square.get(square, ())
        if destinations and _SPEAK_LEGAL_MOVES_ON_FOCUS:
            parts.append("legal moves " + ", ".join(destinations))
        return ", ".join(parts)

    def _square_accessible_description(self, square):
        details = []
        hint = self._engine_hint_description(square)
        if hint:
            details.append(hint)
        annotation = self._annotation_description(square)
        if annotation:
            details.append("Study annotation: " + annotation)
        return ". ".join(details)

    def _refresh_square_colors(self, *squares):
        for square in set(item for item in squares if item is not None):
            button = self.squares[square]
            button.SetBackgroundColour(self._square_background(square))
            button.Refresh()

    def _on_square_button(self, square):
        previous = self._cursor_square
        self._cursor_square = square
        self._refresh_square_colors(previous, square)
        self._announce_square(square, activate=True)

    def _move_cursor(self, key):
        file_index = chess.square_file(self._cursor_square)
        rank = chess.square_rank(self._cursor_square)
        if key == wx.WXK_LEFT:
            file_index += 1 if self._flipped else -1
        elif key == wx.WXK_RIGHT:
            file_index += -1 if self._flipped else 1
        elif key == wx.WXK_UP:
            rank += -1 if self._flipped else 1
        elif key == wx.WXK_DOWN:
            rank += 1 if self._flipped else -1
        if not (0 <= file_index < 8 and 0 <= rank < 8):
            _play_ui_sound("GenericNotify")
            if self._announce:
                self._announce("Edge of board.")
            return
        self._focus_square(chess.square(file_index, rank))

    def _focus_square(self, square):
        previous = self._cursor_square
        self._cursor_square = square
        self._refresh_square_colors(previous, square)
        self.squares[self._cursor_square].SetFocus()

    def _jump_to_piece(self, piece_type):
        preferred = [square for square in chess.SQUARES
                     if (piece := self._board.piece_at(square))
                     and piece.piece_type == piece_type and piece.color == self._board.turn]
        other = [square for square in chess.SQUARES
                 if (piece := self._board.piece_at(square))
                 and piece.piece_type == piece_type and piece.color != self._board.turn]
        matches = preferred + other
        if not matches:
            if self._announce:
                self._announce(f"No {chess.piece_name(piece_type)} is on the board.")
            return
        after_cursor = [square for square in matches if square > self._cursor_square]
        target = after_cursor[0] if after_cursor else matches[0]
        self._focus_square(target)

    def _on_key_down(self, event):
        key = event.GetKeyCode()
        shortcut = _event_shortcut(event)
        if self._square_selected and self._matches_board_shortcut("voice_move", shortcut):
            self._start_voice_move(key)
            return
        if event.AltDown() and not event.ControlDown() and not event.ShiftDown():
            if 0 <= key < 128 and chr(key).casefold() in {
                "k", "q", "r", "b", "n", "p",
            }:
                piece_types = {"k": chess.KING, "q": chess.QUEEN, "r": chess.ROOK,
                               "b": chess.BISHOP, "n": chess.KNIGHT, "p": chess.PAWN}
                self._jump_to_piece(piece_types[chr(key).casefold()])
                return
            if ord("1") <= key <= ord("8"):
                rank = chess.square_rank(self._cursor_square)
                self._focus_square(chess.square(key - ord("1"), rank))
                return
        # Let modified cursor keys reach replay actions such as switching PGN
        # branches before the board consumes the arrow for square navigation.
        if (key in (wx.WXK_LEFT, wx.WXK_RIGHT, wx.WXK_UP, wx.WXK_DOWN)
                and (event.ShiftDown() or event.ControlDown() or event.AltDown())
                and self._shortcut_pressed and self._shortcut_pressed(event)):
            return
        if key in (wx.WXK_LEFT, wx.WXK_RIGHT, wx.WXK_UP, wx.WXK_DOWN):
            self._move_cursor(key)
            return
        if key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER, wx.WXK_SPACE):
            self._on_square_button(self._cursor_square)
            return
        if self._shortcut_pressed and self._shortcut_pressed(event):
            return
        event.Skip()

    def _matches_board_shortcut(self, action, shortcut):
        owner = self.GetParent()
        seen = set()
        while owner is not None and id(owner) not in seen:
            seen.add(id(owner))
            database = getattr(owner, "database", None)
            if database is not None:
                configured = database.get_setting(
                    f"keyboard.board.{action}", BOARD_SHORTCUT_DEFAULTS[action]
                )
                try:
                    return _normalize_shortcut(configured) == shortcut
                except ValueError:
                    return shortcut == BOARD_SHORTCUT_DEFAULTS[action]
            try:
                owner = owner.GetParent()
            except (AttributeError, RuntimeError):
                owner = None
        return shortcut == BOARD_SHORTCUT_DEFAULTS[action]

    def _start_voice_move(self, release_key_code):
        """Use the shared offline recognizer, then submit through this board's move callback."""
        if self._voice_move_active:
            # wx can repeat key-down while Shift+V remains held. Repeats must
            # not act as a second press and cancel the microphone session.
            return
        try:
            from .accessibility import bundled_voice_asset
            if not bundled_voice_asset("vosk-model-small-en-us-0.15", directory=True).is_dir():
                raise RuntimeError("Offline voice recognition is not installed in the app package.")
        except Exception as exc:
            if self._announce:
                self._announce(str(exc))
            return
        self._voice_move_active = True
        board = self._board.copy(stack=True)
        start_fen = board.fen()
        released = threading.Event()
        ready = threading.Event()
        self._voice_move_release = released
        if self._announce:
            self._announce("Opening the microphone. Hold Shift plus V until you hear Listening, then say your move.")

        def recognize():
            try:
                from .voice_moves import recognize_move, resolve_spoken_move
                spoken = recognize_move(board, released, on_ready=lambda: (
                    ready.set(), wx.CallAfter(
                        self._announce, "Listening. Say source and destination, for example e two to e four."
                    ) if self._announce else None
                ))
                result = (spoken, resolve_spoken_move(board, spoken), None)
            except Exception as exc:
                released.set()
                ready.set()
                result = ("", None, str(exc))
            wx.CallAfter(self._finish_board_voice_move, start_fen, result)

        def watch_release():
            import ctypes
            virtual_key = release_key_code & 0xFF
            while not released.is_set() and not ready.wait(0.025):
                pass
            if released.is_set():
                return
            user32 = ctypes.windll.user32
            if not (user32.GetAsyncKeyState(virtual_key) & 0x8000):
                released.set()
                return
            while not released.is_set():
                if not (user32.GetAsyncKeyState(virtual_key) & 0x8000):
                    released.set()
                    return
                released.wait(0.025)

        threading.Thread(target=recognize, name="board-voice-move", daemon=True).start()
        threading.Thread(target=watch_release, name="board-voice-release", daemon=True).start()

    def _finish_board_voice_move(self, start_fen, result):
        self._voice_move_active = False
        if getattr(self, "_voice_move_release", None) is not None:
            self._voice_move_release = None
        try:
            if self.IsBeingDeleted():
                return
        except RuntimeError:
            return
        spoken, move, error = result
        if error:
            if self._announce:
                self._announce(f"Voice move failed: {error}")
            return
        if self._board.fen() != start_fen:
            if self._announce:
                self._announce("The board changed while listening. Say the move again from the current position.")
            return
        if not isinstance(move, chess.Move) or move not in self._board.legal_moves:
            if self._announce:
                self._announce(f"I heard {spoken or 'no move'}, but could not match it to a legal move.")
            return
        source, destination = move.from_square, move.to_square
        self._on_square_button(source)
        self._on_square_button(destination)
        self.squares[destination].SetFocus()

    def flip(self):
        self.set_orientation(not self._flipped)

    def set_orientation(self, flipped):
        """Set White-at-bottom or Black-at-bottom board orientation."""
        flipped = bool(flipped)
        if self._flipped == flipped:
            return
        self._flipped = flipped
        self.set_position(self._board.fen(), self._last_move)
        self.squares[self._cursor_square].SetFocus()


class EvaluationBar(wx.Panel):
    """Compact visual score scale, centered at an equal position."""

    def __init__(self, parent):
        super().__init__(parent, size=(-1, 34))
        self._score_cp = None
        self.SetName("Stockfish evaluation bar from Black advantage through equal to White advantage")
        self.SetMinSize((-1, 34))
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.Bind(wx.EVT_PAINT, self._paint)

    def set_score(self, score_cp):
        self._score_cp = score_cp if isinstance(score_cp, (int, float)) else None
        self.Refresh()

    def _paint(self, _event):
        dc = wx.AutoBufferedPaintDC(self)
        system_surface = wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOW)
        system_ink = wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOWTEXT)
        system_highlight = wx.SystemSettings.GetColour(wx.SYS_COLOUR_HIGHLIGHT)
        system_muted = wx.SystemSettings.GetColour(wx.SYS_COLOUR_GRAYTEXT)
        luminance = (0.2126 * system_surface.Red() + 0.7152 * system_surface.Green()
                     + 0.0722 * system_surface.Blue()) / 255
        use_system_colours = _high_contrast_enabled() or luminance < 0.30
        surface = system_surface if use_system_colours else wx.Colour(255, 255, 255)
        dc.SetBackground(wx.Brush(surface))
        dc.Clear()
        width, height = self.GetClientSize()
        left, right = 8, max(8, width - 8)
        center = left + (right - left) // 2
        top, bottom = 6, max(7, height - 13)
        dc.SetPen(wx.Pen(system_ink if use_system_colours else wx.Colour(116, 129, 143), 1))
        dc.SetBrush(wx.Brush(system_muted if use_system_colours else wx.Colour(231, 235, 240)))
        dc.DrawRectangle(left, top, right - left, bottom - top)
        if self._score_cp is not None:
            fraction = max(-1.0, min(1.0, float(self._score_cp) / 500.0))
            point = round(center + fraction * (right - left) / 2)
            if point < center:
                dc.SetBrush(wx.Brush(system_muted if use_system_colours else wx.Colour(61, 75, 91)))
            else:
                dc.SetBrush(wx.Brush(system_highlight if use_system_colours else wx.Colour(43, 123, 102)))
            dc.SetPen(wx.Pen(system_ink if use_system_colours else wx.Colour(43, 57, 73), 1))
            dc.DrawRectangle(min(center, point), top, max(2, abs(point - center)), bottom - top)
            dc.SetBrush(wx.Brush(system_ink if use_system_colours else wx.Colour(28, 42, 58)))
            dc.DrawRectangle(point - 2, top - 2, 4, bottom - top + 4)
        else:
            dc.SetPen(wx.Pen(system_ink if use_system_colours else wx.Colour(132, 143, 154), 1))
            dc.DrawLine(center, top, center, bottom)
        dc.SetTextForeground(system_ink if use_system_colours else wx.Colour(66, 79, 94))
        dc.SetFont(wx.Font(8, wx.FONTFAMILY_DEFAULT, wx.FONTSTYLE_NORMAL, wx.FONTWEIGHT_NORMAL))
        dc.DrawText("Black advantage", left, bottom + 1)
        dc.DrawText("White advantage", max(left, right - 85), bottom + 1)


class EvaluationGraph(wx.Panel):
    """White-perspective evaluation timeline for a saved Stockfish review."""

    def __init__(self, parent):
        super().__init__(parent, size=(-1, 96))
        self._scores = []
        self._score_labels = []
        self._selected_ply = 0
        self.SetName("Stockfish evaluation graph across game positions; positive favors White")
        self.SetMinSize((-1, 96))
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.Bind(wx.EVT_PAINT, self._paint)

    @staticmethod
    def _score_pawns(score):
        match = re.fullmatch(r"\s*([+-]?\d+(?:\.\d+)?)\s+pawns?\s*", str(score), re.IGNORECASE)
        return float(match.group(1)) if match else None

    def set_reviews(self, reviews):
        self._scores = []
        self._score_labels = []
        if reviews:
            self._scores.append(self._score_pawns(reviews[0].get("score_before")))
            self._scores.extend(self._score_pawns(row.get("score_after")) for row in reviews)
            self._score_labels = [str(reviews[0].get("score_before") or "")]
            self._score_labels.extend(str(row.get("score_after") or "") for row in reviews)
        self.Refresh()

    def set_position_score(self, ply, score_cp):
        if not isinstance(score_cp, (int, float)):
            return
        if len(self._scores) <= ply:
            self._scores.extend([None] * (ply + 1 - len(self._scores)))
            self._score_labels.extend([""] * (ply + 1 - len(self._score_labels)))
        self._scores[ply] = float(score_cp) / 100
        self._score_labels[ply] = f"{float(score_cp) / 100:+.2f} pawns"
        self.Refresh()

    def select_ply(self, ply):
        self._selected_ply = max(0, int(ply))
        self.Refresh()

    def truncate(self, position_count):
        count = max(0, int(position_count))
        self._scores = self._scores[:count]
        self._score_labels = self._score_labels[:count]
        self.Refresh()

    def score_at(self, ply):
        return self._scores[ply] if 0 <= ply < len(self._scores) else None

    def score_label_at(self, ply):
        return self._score_labels[ply] if 0 <= ply < len(self._score_labels) else ""

    def _paint(self, _event):
        dc = wx.AutoBufferedPaintDC(self)
        system_surface = wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOW)
        system_ink = wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOWTEXT)
        system_highlight = wx.SystemSettings.GetColour(wx.SYS_COLOUR_HIGHLIGHT)
        system_muted = wx.SystemSettings.GetColour(wx.SYS_COLOUR_GRAYTEXT)
        luminance = (0.2126 * system_surface.Red() + 0.7152 * system_surface.Green()
                     + 0.0722 * system_surface.Blue()) / 255
        use_system_colours = _high_contrast_enabled() or luminance < 0.30
        surface = system_surface if use_system_colours else wx.Colour(255, 255, 255)
        ink = system_ink if use_system_colours else wx.Colour(74, 88, 102)
        grid_colour = system_muted if use_system_colours else wx.Colour(205, 213, 221)
        graph_colour = system_highlight if use_system_colours else wx.Colour(36, 103, 159)
        dc.SetBackground(wx.Brush(surface))
        dc.Clear()
        width, height = self.GetClientSize()
        left, right, top, bottom = 42, max(43, width - 10), 14, max(16, height - 21)
        dc.SetFont(wx.Font(8, wx.FONTFAMILY_DEFAULT, wx.FONTSTYLE_NORMAL, wx.FONTWEIGHT_NORMAL))
        for pawns, label in ((5, "+5"), (0, "0"), (-5, "−5")):
            y = top + round((5 - pawns) * (bottom - top) / 10)
            dc.SetPen(wx.Pen(grid_colour if pawns else ink, 1))
            dc.DrawLine(left, y, right, y)
            dc.SetTextForeground(ink)
            dc.DrawText(label, 8, y - 7)
        dc.SetTextForeground(ink)
        dc.DrawText("White advantage", left, 0)
        points = []
        count = len(self._scores)
        for index, value in enumerate(self._scores):
            if value is None:
                points.append(None)
                continue
            x = left + (right - left) * index / max(1, count - 1)
            clipped = max(-5.0, min(5.0, value))
            y = top + (5.0 - clipped) * (bottom - top) / 10
            points.append((round(x), round(y)))
        dc.SetPen(wx.Pen(graph_colour, 2))
        previous = None
        for point in points:
            if point is None:
                previous = None
                continue
            if previous is not None:
                dc.DrawLine(previous[0], previous[1], point[0], point[1])
            previous = point
        if 0 <= self._selected_ply < len(points) and points[self._selected_ply] is not None:
            x, y = points[self._selected_ply]
            dc.SetPen(wx.Pen(system_highlight if use_system_colours else wx.Colour(176, 74, 44), 2))
            dc.SetBrush(wx.Brush(surface))
            dc.DrawCircle(x, y, 4)
        if not self._scores:
            dc.SetTextForeground(ink)
            dc.DrawText("Full-game graph appears after Stockfish review", left, bottom - 12)
        dc.SetTextForeground(ink)
        dc.DrawText("Start", left, bottom + 2)
        dc.DrawText("Moves", max(left, right - 35), bottom + 2)


class GameViewerDialog(AccessibleDialog):
    """Move-by-move replay with a visual and screen-reader chessboard."""

    def __init__(self, parent, game, moves, database):
        white, black = game.get("white") or "Unknown", game.get("black") or "Unknown"
        try:
            display_index = wx.Display.GetFromWindow(parent)
            display_area = wx.Display(display_index).GetClientArea()
            dialog_size = (min(1180, max(800, display_area.GetWidth() - 48)),
                           min(920, max(720, display_area.GetHeight() - 48)))
        except (AttributeError, RuntimeError, TypeError):
            dialog_size = (1120, 860)
        super().__init__(parent, title=f"Game: {white} versus {black}", size=dialog_size,
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER | wx.MAXIMIZE_BOX)
        self._game = game
        self._closing = False
        self._review_commentary_requested = None
        self._review_selection_generation = 0
        try:
            self._pgn_root = chess.pgn.read_game(StringIO(game.get("pgn") or ""))
        except (ValueError, UnicodeError):
            self._pgn_root = None
        if self._pgn_root is None:
            self._pgn_root = chess.pgn.Game()
            initial_board = chess.Board(game["initial_fen"])
            if initial_board.fen() != chess.STARTING_FEN:
                self._pgn_root.setup(initial_board)
            for header, key in (("White", "white"), ("Black", "black"), ("Result", "result"),
                                ("Date", "date"), ("Opening", "opening"), ("ECO", "eco")):
                value = game.get(key)
                if value:
                    self._pgn_root.headers[header] = str(value)
            fallback_board = self._pgn_root.board()
            node = self._pgn_root
            for item in moves:
                try:
                    move = fallback_board.parse_san(item["san"])
                except (ValueError, KeyError):
                    break
                node = node.add_variation(move)
                fallback_board.push(move)
        self._active_line_nodes = []
        self._current_node = self._pgn_root
        # These are consumed by the board's announce-evaluation and best-move
        # shortcuts before (or without) an analysis having run.
        self._last_analysis = None
        self._last_candidates = []
        self._auto_position_analysis_cancel = None
        self._auto_position_analysis_key = None
        self._analysis_on_mainline = False
        self._auto_analysis_started = False
        self._live_analysis_cancel = None
        self._live_analysis_handle = None
        self._moves = []
        self._positions = []
        if not self._pgn_root.variations and moves:
            # Some imported games have a valid PGN header but no move text;
            # reconstruct its main line from the normalized database index.
            replay = self._pgn_root.board()
            node = self._pgn_root
            for item in moves:
                try:
                    move = replay.parse_san(item["san"])
                except (ValueError, KeyError):
                    break
                node = node.add_variation(move)
                replay.push(move)
        self._original_mainline_nodes = [self._pgn_root, *self._pgn_root.mainline()]
        self._set_active_line(self._original_mainline_nodes[-1])
        self.database = database
        self._variation_from_square = None
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        metadata = f"{white} versus {black}. {game.get('result', '*')}. {game.get('date') or 'Date unknown'}. {game.get('opening') or 'Opening unknown'}."
        root.Add(wx.StaticText(panel, label=metadata), 0, wx.ALL | wx.EXPAND, 8)
        body = wx.BoxSizer(wx.HORIZONTAL)
        self._body_sizer = body
        moves_column = wx.BoxSizer(wx.VERTICAL)
        self.move_counter = wx.StaticText(panel, label="Starting position · 0 moves")
        self.move_counter.SetName("Current move number and position count")
        moves_column.Add(self.move_counter, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 8)
        self.move_list = wx.ListBox(panel, choices=self._move_labels(), style=wx.LB_SINGLE)
        self.move_list.SetName("Game positions and moves")
        self.move_list.Bind(wx.EVT_LISTBOX, self._select_position)
        moves_column.Add(self.move_list, 1, wx.ALL | wx.EXPAND, 8)
        self.evaluation_graph = EvaluationGraph(panel)
        moves_column.Add(self.evaluation_graph, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        body.Add(moves_column, 1, wx.ALL | wx.EXPAND, 4)
        details = wx.BoxSizer(wx.VERTICAL)
        self.board = ChessBoardPanel(
            panel, announce=self._speak_gesture_text, square_selected=self._select_variation_square,
            shortcut_pressed=self._dispatch_board_shortcut,
        )
        self.board.SetName("Chessboard. Enter a piece square, then Enter its destination to add a PGN variation.")
        details.Add(self.board, 3, wx.ALL | wx.EXPAND, 8)
        self.evaluation_label = wx.StaticText(panel, label="Stockfish evaluation: waiting for analysis")
        self.evaluation_label.SetName("Current White-perspective Stockfish evaluation score")
        details.Add(self.evaluation_label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
        self.evaluation_bar = EvaluationBar(panel)
        details.Add(self.evaluation_bar, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        self.position = wx.TextCtrl(panel, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.position.SetName("Spoken chess position")
        details.Add(self.position, 1, wx.ALL | wx.EXPAND, 8)
        body.Add(details, 3, wx.ALL | wx.EXPAND, 4)
        root.Add(body, 1, wx.EXPAND)
        self.analysis_tabs = wx.Notebook(panel)
        self.analysis_tabs.SetName("Game review, position analysis, and AI commentary")
        review_page = wx.Panel(self.analysis_tabs)
        engine_page = wx.Panel(self.analysis_tabs)
        commentary_page = wx.Panel(self.analysis_tabs)
        self.analysis_tabs.AddPage(review_page, "Game review")
        self.analysis_tabs.AddPage(engine_page, "Position analysis")
        self.analysis_tabs.AddPage(commentary_page, "AI commentary")
        review_sizer = wx.BoxSizer(wx.VERTICAL)
        engine_sizer = wx.BoxSizer(wx.VERTICAL)
        commentary_sizer = wx.BoxSizer(wx.VERTICAL)
        self.live_analysis_output = wx.TextCtrl(
            review_page, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP
        )
        self.live_analysis_output.SetName("Read-only Stockfish analysis results and live updates")
        self.live_analysis_output.SetMinSize((-1, 120))
        self.current_engine_output = wx.TextCtrl(
            engine_page, value="Stockfish automatically analyzes the selected position as you navigate.",
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP,
        )
        self.current_engine_output.SetName("Stockfish analysis for the currently selected board position")
        self.current_engine_output.SetMinSize((-1, 120))
        self.ai_commentary_output = wx.TextCtrl(
            commentary_page, value="Turn on AI commentary while reviewing, then select a move (not the starting position).",
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP,
        )
        self.ai_commentary_output.SetName("AI commentary for the selected move in this game review")
        self.ai_commentary_output.SetMinSize((-1, 120))
        review_sizer.Add(self.live_analysis_output, 1, wx.EXPAND | wx.ALL, 6)
        engine_sizer.Add(self.current_engine_output, 1, wx.EXPAND | wx.ALL, 6)
        commentary_sizer.Add(self.ai_commentary_output, 1, wx.EXPAND | wx.ALL, 6)
        review_page.SetSizer(review_sizer)
        engine_page.SetSizer(engine_sizer)
        commentary_page.SetSizer(commentary_sizer)
        root.Add(self.analysis_tabs, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 8)
        controls = wx.FlexGridSizer(rows=2, cols=2, vgap=4, hgap=8)
        self._controls_sizer = controls
        controls.AddGrowableCol(0, 1)
        controls.AddGrowableCol(1, 1)
        analysis_group = wx.StaticBoxSizer(wx.VERTICAL, panel, "Analyze this position")
        analysis_actions = wx.WrapSizer(wx.HORIZONTAL)
        analysis_group.Add(analysis_actions, 0, wx.EXPAND | wx.ALL, 2)
        review_group = wx.StaticBoxSizer(wx.VERTICAL, panel, "Review this game")
        review_actions = wx.WrapSizer(wx.HORIZONTAL)
        review_group.Add(review_actions, 0, wx.EXPAND | wx.ALL, 2)
        study_group = wx.StaticBoxSizer(wx.VERTICAL, panel, "Study and improve")
        study_actions = wx.WrapSizer(wx.HORIZONTAL)
        study_group.Add(study_actions, 0, wx.EXPAND | wx.ALL, 2)
        board_group = wx.StaticBoxSizer(wx.VERTICAL, panel, "Board and navigation")
        board_actions = wx.WrapSizer(wx.HORIZONTAL)
        board_group.Add(board_actions, 0, wx.EXPAND | wx.ALL, 2)
        self.analyze_button = wx.Button(panel, label="Analyze position")
        self.analyze_button.SetName("Analyze selected chess position")
        self.analyze_button.Bind(wx.EVT_BUTTON, self._analyze_position)
        analysis_actions.Add(self.analyze_button, 0, wx.ALL, 4)
        self.search_position_button = wx.Button(panel, label="Search this position in library")
        self.search_position_button.SetName("Find the selected game position in the saved game library")
        self.search_position_button.Bind(wx.EVT_BUTTON, self._search_current_position)
        analysis_actions.Add(self.search_position_button, 0, wx.ALL, 4)
        self.live_interval = wx.Choice(panel, choices=["0.5 seconds", "1 second", "2 seconds"])
        self.live_interval.SetName("Live Stockfish update interval")
        interval_values = (0.5, 1.0, 2.0)
        try:
            saved_interval = float(database.get_setting("engine.live_update_interval", "1.0"))
        except ValueError:
            saved_interval = 1.0
        selected_interval = min(range(len(interval_values)), key=lambda i: abs(interval_values[i] - saved_interval))
        self.live_interval.SetSelection(selected_interval)
        self.live_interval.Bind(wx.EVT_CHOICE, self._save_live_interval)
        analysis_actions.Add(self.live_interval, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 4)
        self.live_analysis_button = wx.Button(panel, label="Start live analysis")
        self.live_analysis_button.SetName("Start Stockfish live analysis of selected local position")
        self.live_analysis_button.SetToolTip("Runs Stockfish on this saved position only. It does not connect to or interact with an online game.")
        self.live_analysis_button.Bind(wx.EVT_BUTTON, self._start_live_analysis)
        analysis_actions.Add(self.live_analysis_button, 0, wx.ALL, 4)
        self.stop_live_analysis_button = wx.Button(panel, label="Stop live analysis")
        self.stop_live_analysis_button.SetName("Stop Stockfish live analysis")
        self.stop_live_analysis_button.Disable()
        self.stop_live_analysis_button.Bind(wx.EVT_BUTTON, self._stop_live_analysis)
        analysis_actions.Add(self.stop_live_analysis_button, 0, wx.ALL, 4)
        self.coach_button = wx.Button(panel, label="Ask AI coach…")
        self.coach_button.SetName("Ask AI coach about selected position")
        self.coach_button.Bind(wx.EVT_BUTTON, self._ask_coach)
        analysis_actions.Add(self.coach_button, 0, wx.ALL, 4)
        self.review_commentary = wx.CheckBox(panel, label="AI commentary while reviewing")
        self.review_commentary.SetName("Generate and speak AI commentary while moving through this game")
        self.review_commentary.SetValue(
            self.database.get_setting("ai.review_commentary_enabled", "false").casefold() == "true"
        )
        self.review_commentary.Bind(wx.EVT_CHECKBOX, self._toggle_review_commentary)
        analysis_actions.Add(self.review_commentary, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 4)
        self.whole_game_button = wx.Button(panel, label="Analyze whole game")
        self.whole_game_button.SetName("Analyze every position in the saved game")
        self.whole_game_button.Bind(wx.EVT_BUTTON, self._analyze_whole_game)
        review_actions.Add(self.whole_game_button, 0, wx.ALL, 4)
        self.create_report_button = wx.Button(panel, label="Create AI + Stockfish report")
        self.create_report_button.SetName("Create a detailed AI and Stockfish report for this saved game")
        self.create_report_button.Bind(wx.EVT_BUTTON, self._create_game_report)
        review_actions.Add(self.create_report_button, 0, wx.ALL, 4)
        self.game_review_button = wx.Button(panel, label="Whole-game review")
        self.game_review_button.SetName("Read the saved whole-game engine review")
        self.game_review_button.Bind(wx.EVT_BUTTON, self._show_game_review)
        review_actions.Add(self.game_review_button, 0, wx.ALL, 4)
        self.variation_browser_button = wx.Button(panel, label="Browse PGN variations")
        self.variation_browser_button.SetName("Browse alternate PGN move variations")
        self.variation_browser_button.Bind(wx.EVT_BUTTON, self._browse_pgn_variations)
        review_actions.Add(self.variation_browser_button, 0, wx.ALL, 4)
        shortcuts_button = wx.Button(panel, label="Keyboard shortcuts…")
        shortcuts_button.SetName("View and configure shared chessboard shortcuts")
        shortcuts_button.Bind(wx.EVT_BUTTON, lambda _event: _show_board_shortcuts(
            self, self.database, self._speak_gesture_text
        ))
        board_actions.Add(shortcuts_button, 0, wx.ALL, 4)
        self.command_finder_button = _add_board_command_finder(panel, self, board_actions)
        mainline_button = wx.Button(panel, label="Return to original main line")
        mainline_button.SetName("Switch the chessboard replay back to the original PGN main line")
        mainline_button.Bind(wx.EVT_BUTTON, self._show_original_mainline)
        review_actions.Add(mainline_button, 0, wx.ALL, 4)
        self.repertoire_button = wx.Button(panel, label="Save opening line…")
        self.repertoire_button.SetName("Save moves through selected position to my repertoire")
        self.repertoire_button.Bind(wx.EVT_BUTTON, self._save_repertoire_line)
        study_actions.Add(self.repertoire_button, 0, wx.ALL, 4)
        training_button = wx.Button(panel, label="Save training exercise…")
        training_button.SetName("Save the selected game position as a training exercise")
        training_button.Bind(wx.EVT_BUTTON, self._save_training_position)
        study_actions.Add(training_button, 0, wx.ALL, 4)
        annotate_button = wx.Button(panel, label="Annotate position…")
        annotate_button.SetName("Add a PGN comment, colored arrow, or marked square at the selected position")
        annotate_button.Bind(wx.EVT_BUTTON, self._annotate_position)
        study_actions.Add(annotate_button, 0, wx.ALL, 4)
        study_button = wx.Button(panel, label="Study tools at this position…")
        study_button.SetName("Open puzzles, Masters Explorer, and book tools initialized with this position")
        study_button.Bind(wx.EVT_BUTTON, self._open_study_tools)
        study_actions.Add(study_button, 0, wx.ALL, 4)
        intelligence_button = wx.Button(panel, label="Chess intelligence…")
        intelligence_button.SetName(
            "Open local human-move predictions, personalized player model, review-based training, opponent preparation, and mistake patterns"
        )
        intelligence_button.Bind(wx.EVT_BUTTON, self._show_chess_intelligence)
        study_actions.Add(intelligence_button, 0, wx.ALL, 4)
        journal_button = wx.Button(panel, label="Coach note or goal…")
        journal_button.SetName("Save a personal coach note or improvement goal for this position")
        journal_button.Bind(wx.EVT_BUTTON, self._add_position_journal_entry)
        study_actions.Add(journal_button, 0, wx.ALL, 4)
        self.legal_moves_button = wx.Button(panel, label="List legal moves")
        self.legal_moves_button.SetName("Read legal moves for the selected game position")
        self.legal_moves_button.Bind(wx.EVT_BUTTON, self._show_legal_moves)
        analysis_actions.Add(self.legal_moves_button, 0, wx.ALL, 4)
        self.cancel_review_button = wx.Button(panel, label="Cancel game analysis")
        self.cancel_review_button.Disable()
        self.cancel_review_button.Bind(wx.EVT_BUTTON, self._cancel_whole_game_analysis)
        review_actions.Add(self.cancel_review_button, 0, wx.ALL, 4)
        history_button = wx.Button(panel, label="Coaching history")
        history_button.SetName("Read AI coaching history for this saved game")
        history_button.Bind(wx.EVT_BUTTON, self._show_coaching_history)
        review_actions.Add(history_button, 0, wx.ALL, 4)
        analysis_button = wx.Button(panel, label="Saved engine results")
        analysis_button.SetName("Read saved Stockfish results for this game")
        analysis_button.Bind(wx.EVT_BUTTON, self._show_saved_analysis)
        review_actions.Add(analysis_button, 0, wx.ALL, 4)
        for label, target in (("First", 0), ("Previous", -1), ("Next", 1), ("Last", len(self._positions) - 1)):
            button = wx.Button(panel, label=label)
            button.SetName(f"Move to {label.casefold()} position in the saved game")
            button.Bind(wx.EVT_BUTTON, lambda _event, value=target: self._go(value))
            board_actions.Add(button, 0, wx.ALL, 4)
        close_button = wx.Button(panel, wx.ID_OK, "Close")
        close_button.SetName("Close saved-game review and return to the library")
        close_button.Bind(wx.EVT_BUTTON, self._close_dialog)
        board_actions.Add(close_button, 0, wx.ALL, 4)
        controls.Add(analysis_group, 1, wx.EXPAND)
        controls.Add(review_group, 1, wx.EXPAND)
        controls.Add(study_group, 1, wx.EXPAND)
        controls.Add(board_group, 1, wx.EXPAND)
        root.Add(controls, 0, wx.EXPAND | wx.ALL, 6)
        panel.SetSizer(root)
        self.move_list.SetSelection(0)
        self._announce_position(0)
        self._game_view_mode = "actions"
        self.Bind(wx.EVT_CLOSE, self._mark_closing)
        self.Bind(wx.EVT_CHAR_HOOK, self._on_board_shortcut)
        wx.CallAfter(self._set_game_view, "board", announce=False)
        wx.CallAfter(self._auto_analyze_loaded_game)

    def _set_game_view(self, view, *, announce=True):
        """Switch between a board-first layout and the review action workspace."""
        if view not in {"board", "actions"} or self._closing or self.IsBeingDeleted():
            return
        show_actions = view == "actions"
        self._game_view_mode = view
        # The left move list, analysis tabs, and action groups are useful on
        # demand; hiding them gives the visual board more room during replay.
        self._body_sizer.Show(0, show_actions)
        root = self.board.GetParent().GetSizer()
        root.Show(self.analysis_tabs, show_actions)
        root.Show(self._controls_sizer, show_actions)
        root.Layout()
        self.Layout()
        if show_actions:
            self.analyze_button.SetFocus()
            message = "Actions view. Analysis and review actions are available. Press Control plus Up for the board view."
        else:
            self.board.squares[self.board._cursor_square].SetFocus()
            message = "Board view. Press Control plus Down for actions."
        if announce:
            self._speak_gesture_text(message)

    def _auto_analyze_loaded_game(self):
        if self._closing or self._auto_analysis_started:
            return
        self._auto_analysis_started = True
        reviews = self.database.get_game_review(self._game["id"])
        try:
            target_depth = int(self.database.get_setting("engine.game_depth", "14"))
        except (TypeError, ValueError):
            target_depth = 100
        if _saved_review_covers_game(reviews, len(self._moves), target_depth):
            self._display_game_review(reviews)
            self._speak_gesture_text("Loaded the saved whole-game engine review.")
            self._ensure_auto_stockfish_analysis(max(0, self.move_list.GetSelection()))
            if self.review_commentary.GetValue():
                self._queue_review_commentary(max(0, self.move_list.GetSelection()))
            return
        if not self._moves:
            message = "This game has no moves to review."
            self.live_analysis_output.ChangeValue(message)
            self._speak_gesture_text(message)
            self._ensure_auto_stockfish_analysis(0)
            return
        if not _analysis_engine_configured(self.database):
            message = ("This game's complete move-by-move engine review is not saved. Automatic review "
                       "will run when you configure a local or cloud engine in Settings → Engine & analysis.")
            if reviews:
                self._display_game_review(reviews)
                message = ("The saved engine review is incomplete or below the configured depth. "
                           "A complete automatic review will run when an engine is configured in "
                           "Settings → Engine & analysis.")
            self.live_analysis_output.ChangeValue(message)
            self._speak_gesture_text(message)
            return
        if reviews:
            self._display_game_review(reviews)
            message = "Refreshing the incomplete or lower-depth saved review. The complete review will be saved automatically."
            self.live_analysis_output.ChangeValue(message)
        self._speak_gesture_text("Game loaded. Starting automatic whole-game engine review; results save when the review finishes.")
        self._analyze_whole_game(None)

    def _set_active_line(self, end_node):
        path = []
        node = end_node
        while node.parent is not None:
            path.append(node)
            node = node.parent
        path.reverse()
        self._active_line_nodes = [self._pgn_root, *path]
        self._current_node = end_node
        board = self._pgn_root.board()
        self._positions = [board.fen()]
        self._moves = []
        for child in path:
            san = board.san(child.move)
            board.push(child.move)
            self._moves.append({"san": san, "fen": board.fen()})
            self._positions.append(board.fen())
        if hasattr(self, "evaluation_graph"):
            is_mainline = (
                len(self._active_line_nodes) <= len(self._original_mainline_nodes)
                and all(node is self._original_mainline_nodes[index]
                        for index, node in enumerate(self._active_line_nodes))
            )
            reviews = self.database.get_game_review(self._game["id"]) if is_mainline else []
            self.evaluation_graph.set_reviews(reviews)
            if not is_mainline:
                self.evaluation_label.SetLabel("Stockfish evaluation: analyze this variation for a score")
                self.evaluation_bar.set_score(None)

    def _position_is_original_mainline(self, ply):
        return (0 <= ply < len(self._original_mainline_nodes)
                and ply < len(self._active_line_nodes)
                and self._active_line_nodes[ply] is self._original_mainline_nodes[ply])

    def _select_variation_square(self, square, description):
        board = self.board._board
        piece = board.piece_at(square)
        if self._variation_from_square is None:
            if piece is None or piece.color != board.turn:
                self._speak_gesture_text("No movable piece on this square.")
                return
            self._variation_from_square = square
            self.board.set_selected_square(square)
            return
        moves = [move for move in board.legal_moves
                 if move.from_square == self._variation_from_square and move.to_square == square]
        if not moves:
            if piece is not None and piece.color == board.turn:
                self._variation_from_square = square
                self.board.set_selected_square(square)
            else:
                self._variation_from_square = None
                self.board.set_selected_square(None)
                self._speak_gesture_text("Illegal destination. Selection cleared.")
            return
        move = next((candidate for candidate in moves if candidate.promotion == chess.QUEEN), moves[0])
        san = board.san(move)
        parent = self._current_node
        child = next((candidate for candidate in parent.variations if candidate.move == move), None)
        added = child is None
        if added:
            child = parent.add_variation(move)
        self._variation_from_square = None
        self.board.set_selected_square(None)
        self._set_active_line(child)
        self.move_list.Set(self._move_labels())
        target_ply = len(self._moves)
        self.move_list.SetSelection(target_ply)
        self._announce_position(target_ply)
        self.board._cursor_square = move.to_square
        self.board.set_position(self._positions[target_ply], move)
        self.board.squares[move.to_square].SetFocus()
        if added:
            try:
                pgn_text = self._pgn_root.accept(
                    chess.pgn.StringExporter(headers=True, variations=True, comments=True)
                )
                parsed = parse_pgn(pgn_text)
                self.database.update_game_pgn(self._game["id"], parsed.pgn)
                self._game["pgn"] = parsed.pgn
            except (ChessDataError, ValueError, KeyError, sqlite3.Error) as exc:
                log.exception("Could not save an exploratory PGN variation")
                self._speak_gesture_text(
                    f"{_spoken_move(self.database, san)} was added in this review, but could not be saved: {exc}"
                )
                return
            self._speak_gesture_text(
                f"Added {_spoken_move(self.database, san)} as a PGN variation. The original game line is preserved."
            )
        else:
            self._speak_gesture_text(f"Following saved variation {_spoken_move(self.database, san)}.")

    def _switch_variation_branch(self, direction):
        """Cycle a PGN branch at or immediately before the selected position."""
        ply = self.move_list.GetSelection()
        if ply < 0:
            ply = 0
        branch_parent = self._active_line_nodes[ply]
        branches = list(branch_parent.variations)
        current_branch = self._active_line_nodes[ply + 1] if ply + 1 < len(self._active_line_nodes) else None
        target_ply = ply + 1
        if len(branches) < 2 and ply > 0:
            branch_parent = self._active_line_nodes[ply].parent
            branches = list(branch_parent.variations) if branch_parent is not None else []
            current_branch = self._active_line_nodes[ply]
            target_ply = ply
        if len(branches) < 2 or current_branch not in branches:
            self._speak_gesture_text("There are no alternate PGN branches at this position.")
            return
        branch_index = branches.index(current_branch)
        selected = branches[(branch_index + direction) % len(branches)]
        end_node = selected
        while end_node.variations:
            end_node = end_node.variations[0]
        self._variation_from_square = None
        self._set_active_line(end_node)
        self.move_list.Set(self._move_labels())
        target_ply = min(target_ply, len(self._positions) - 1)
        self.move_list.SetSelection(target_ply)
        self._announce_position(target_ply)
        self.board.squares[self.board._cursor_square].SetFocus()
        last_move = _spoken_move(self.database, self._moves[target_ply - 1]["san"]) if target_ply else "Starting position"
        self._speak_gesture_text(
            f"Switched to PGN branch {branch_index + 1} of {len(branches)}. "
            f"Position {target_ply}. {last_move}."
        )

    def _show_original_mainline(self, _event=None):
        self._variation_from_square = None
        self._set_active_line(self._original_mainline_nodes[-1])
        self.move_list.Set(self._move_labels())
        self.move_list.SetSelection(0)
        self._announce_position(0)
        self.board.squares[self.board._cursor_square].SetFocus()
        self._speak_gesture_text("Returned to the original PGN main line.")


    def _mark_closing(self, event):
        self._closing = True
        _close_board_ml_predictor(self)
        self._request_live_analysis_stop()
        if self._auto_position_analysis_cancel is not None:
            self._auto_position_analysis_cancel.set()
        if getattr(self, "_game_analysis_cancel", None) is not None:
            self._game_analysis_cancel.set()
        event.Skip()

    def _close_dialog(self, _event):
        self._closing = True
        self._request_live_analysis_stop()
        if self._auto_position_analysis_cancel is not None:
            self._auto_position_analysis_cancel.set()
        if getattr(self, "_game_analysis_cancel", None) is not None:
            self._game_analysis_cancel.set()
        self.EndModal(wx.ID_OK)

    def _selected_live_interval(self):
        return (0.5, 1.0, 2.0)[max(0, self.live_interval.GetSelection())]

    def _save_live_interval(self, _event):
        self.database.set_setting("engine.live_update_interval", str(self._selected_live_interval()))

    def _start_live_analysis(self, _event):
        if self._live_analysis_cancel is not None:
            return
        if not self.analyze_button.IsEnabled() or not self.whole_game_button.IsEnabled():
            wx.MessageBox("Wait for the current Stockfish analysis to finish first.",
                          "Stockfish is busy", wx.OK | wx.ICON_INFORMATION, self)
            return
        engine_path = self.database.get_setting("engine.path")
        if not _analysis_engine_configured(self.database):
            wx.MessageBox("Select a local or cloud engine in Settings → Engine & analysis first.",
                          "Analysis engine not configured", wx.OK | wx.ICON_INFORMATION, self)
            return
        try:
            multipv = int(self.database.get_setting("engine.multipv", "3"))
            threads = int(self.database.get_setting("engine.threads", "1"))
            hash_mb = int(self.database.get_setting("engine.hash_mb", "128"))
            interval = self._selected_live_interval()
        except ValueError as exc:
            wx.MessageBox(str(exc), "Invalid engine settings", wx.OK | wx.ICON_ERROR, self)
            return
        ply = max(0, self.move_list.GetSelection())
        fen = self._positions[ply]
        perspective = self._player_color()
        cancel = threading.Event()
        self._live_analysis_cancel = cancel
        self._live_analysis_handle = None
        self.analyze_button.Disable()
        self.whole_game_button.Disable()
        self.live_analysis_button.Disable()
        self.stop_live_analysis_button.Enable()
        self.live_analysis_output.ChangeValue(
            f"Starting live Stockfish analysis for the selected local position (ply {ply}). Updates every {interval:g} seconds."
        )

        def work():
            try:
                with _configured_analysis_engine(self.database, engine_path, threads=threads, hash_mb=hash_mb,
                                                 options=_configured_engine_options(self.database)) as engine:
                    candidates = engine.analyse_live(
                        fen,
                        multipv=multipv,
                        perspective=chess.WHITE if perspective is None else perspective,
                        cancel=cancel,
                        update_interval=interval,
                        progress=lambda values: wx.CallAfter(self._update_live_analysis, values, ply, perspective is None),
                        on_started=lambda handle: wx.CallAfter(self._set_live_analysis_handle, handle),
                    )
                result = (candidates, None)
            except Exception as exc:
                log.exception("Live Stockfish analysis failed")
                result = (None, str(exc))
            wx.CallAfter(self._finish_live_analysis, result, cancel.is_set())

        threading.Thread(target=work, name="stockfish-live-analysis", daemon=True).start()

    def _set_live_analysis_handle(self, handle):
        if self._closing or self._live_analysis_cancel is None or self._live_analysis_cancel.is_set():
            handle.stop()
        else:
            self._live_analysis_handle = handle

    def _update_live_analysis(self, candidates, ply, perspective_unconfirmed):
        if self._closing:
            return
        lines = [f"Live Stockfish analysis for selected ply {ply}."]
        if perspective_unconfirmed:
            lines.append("Your color is not confirmed; scores use White's perspective.")
        for rank, candidate in enumerate(candidates, 1):
            lines.append(
                f"Candidate {rank}: {_spoken_move(self.database, candidate.san)}. {_spoken_evaluation(candidate.score)}. "
                f"Line: {_spoken_line(self.database, candidate.pv) or 'No continuation supplied.'}"
            )
        self.live_analysis_output.ChangeValue("\n".join(lines))

    def _request_live_analysis_stop(self):
        if self._live_analysis_cancel is not None:
            self._live_analysis_cancel.set()
        if self._live_analysis_handle is not None:
            self._live_analysis_handle.stop()

    def _stop_live_analysis(self, _event=None):
        if self._live_analysis_cancel is None:
            return
        self._request_live_analysis_stop()
        self.stop_live_analysis_button.Disable()
        self.live_analysis_output.AppendText("\nStopping live analysis…")

    def _finish_live_analysis(self, result, was_cancelled):
        if self._closing:
            return
        candidates, error = result
        self._live_analysis_cancel = None
        self._live_analysis_handle = None
        self.analyze_button.Enable()
        self.whole_game_button.Enable()
        self.live_analysis_button.Enable()
        self.stop_live_analysis_button.Disable()
        if error:
            self.live_analysis_output.AppendText(f"\nLive analysis failed: {error}")
            return
        if was_cancelled:
            self.live_analysis_output.AppendText("\nLive analysis stopped.")
        elif not candidates:
            self.live_analysis_output.AppendText("\nThe engine returned no legal candidates.")

    def _save_repertoire_line(self, _event):
        ply = max(0, self.move_list.GetSelection())
        if ply == 0:
            wx.MessageBox("Move to a position after at least one move, then save the opening line.",
                          "Opening line is empty", wx.OK | wx.ICON_INFORMATION, self)
            return
        username_color = self._player_color()
        default_color = "white" if username_color is True else ("black" if username_color is False else None)
        dialog = SaveRepertoireLineDialog(self, self._game, default_color)
        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            return
        values = dialog.get_values()
        dialog.Destroy()

        try:
            entry_id = self.database.save_repertoire_line(
                values["name"], values["color"], [move["san"] for move in self._moves[:ply]],
                eco=values["eco"], source_game_id=self._game["id"],
            )
        except ValueError as exc:
            wx.MessageBox(str(exc), "Could not save opening line", wx.OK | wx.ICON_ERROR, self)
            return
        wx.MessageBox(f"Saved repertoire line {values['name']} (ID {entry_id}).", "Opening line saved",
                      wx.OK | wx.ICON_INFORMATION, self)

    def _save_training_position(self, _event):
        ply = max(0, self.move_list.GetSelection())
        candidates = self._candidates_for_position(ply, self._positions[ply])
        solution = ""
        if candidates:
            candidate = candidates[0]
            solution = candidate.get("principal_variation", "") if isinstance(candidate, dict) else candidate.pv
        dialog = TrainingPositionSetupDialog(self, solution)
        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            return
        prompt, line, theme = dialog.get_values()
        dialog.Destroy()
        try:
            position_id = self.database.save_training_position(
                self._positions[ply], prompt, line,
                source_game_id=self._game["id"], source_ply=ply,
                theme=theme,
            )
        except (ValueError, sqlite3.Error) as exc:
            wx.MessageBox(str(exc), "Could not save training exercise", wx.OK | wx.ICON_ERROR, self)
            return
        self._speak_gesture_text(f"Saved training exercise {position_id} from move {ply}.")

    def _add_position_journal_entry(self, _event):
        dialog = CoachJournalEntryDialog(self, game_id=self._game["id"],
                                         fen=self._positions[max(0, self.move_list.GetSelection())])
        if dialog.ShowModal() == wx.ID_OK:
            try:
                dialog.save(self.database)
            except ValueError as exc:
                wx.MessageBox(str(exc), "Could not save coach journal entry", wx.OK | wx.ICON_ERROR, self)
        dialog.Destroy()

    def _show_chess_intelligence(self, _event=None):
        index = max(0, self.move_list.GetSelection())
        position_board = self._current_node.board()
        fen = position_board.fen()
        dialog = ChessIntelligenceDialog(self, self.database, game=self._game,
                                         fen=fen, position_board=position_board, position_ply=index)
        dialog.ShowModal()
        dialog.Destroy()

    def _analyze_position(self, _event):
        if self._live_analysis_cancel is not None or not self.whole_game_button.IsEnabled():
            return
        engine_path = self.database.get_setting("engine.path")
        if not _analysis_engine_configured(self.database):
            wx.MessageBox("Select a local or cloud engine in Settings → Engine & analysis first.", "Analysis engine not configured", wx.OK | wx.ICON_INFORMATION, self)
            return
        index = self.move_list.GetSelection()
        fen = self._positions[max(0, index)]
        try:
            limit_mode = self.database.get_setting("engine.limit_mode", "depth")
            if limit_mode not in {"depth", "time"}:
                raise ValueError("Position analysis limit mode must be depth or time.")
            depth = int(self.database.get_setting("engine.depth", "16")) if limit_mode == "depth" else None
            time_limit = float(self.database.get_setting("engine.time_limit", "2.0")) if limit_mode == "time" else None
            multipv = int(self.database.get_setting("engine.multipv", "3"))
            threads = int(self.database.get_setting("engine.threads", "1"))
            hash_mb = int(self.database.get_setting("engine.hash_mb", "128"))
            perspective = self._player_color()
        except ValueError as exc:
            wx.MessageBox(str(exc), "Invalid engine settings", wx.OK | wx.ICON_ERROR, self)
            return
        self.analyze_button.Disable()
        self.whole_game_button.Disable()
        self.live_analysis_button.Disable()
        self.SetTitle("Analyzing position…")
        self._analysis_perspective = perspective
        self._analysis_fen = fen
        self._analysis_ply = index
        self._analysis_on_mainline = self._position_is_original_mainline(index)
        self._analysis_depth = depth
        self._analysis_time_limit = time_limit

        def work():
            try:
                with _configured_analysis_engine(self.database, engine_path,
                    threads=threads, hash_mb=hash_mb, options=_configured_engine_options(self.database)) as engine:
                    candidates = engine.analyse(
                        fen, depth=depth, multipv=multipv,
                        perspective=chess.WHITE if perspective is None else perspective,
                        time_limit=time_limit,
                    )
                result = (candidates, None)
            except Exception as exc:
                log.exception("Stockfish analysis failed")
                result = (None, str(exc))
            wx.CallAfter(self._finish_analysis, result, fen, index)

        threading.Thread(target=work, name="stockfish-analysis", daemon=True).start()

    def _player_color(self):
        username = self.database.get_setting("lichess.username", "divine-9552")
        if username:
            if (self._game_player("white") or "").casefold() == username.casefold():
                return True
            if (self._game_player("black") or "").casefold() == username.casefold():
                return False
        return None

    def _game_player(self, color):
        return self._game.get(color)

    def _finish_analysis(self, result, fen, ply):
        if self._closing:
            return
        self.analyze_button.Enable()
        self.whole_game_button.Enable()
        self.live_analysis_button.Enable()
        self.SetTitle(f"Game: {self._game.get('white') or 'Unknown'} versus {self._game.get('black') or 'Unknown'}")
        candidates, error = result
        if error:
            if getattr(self, "_play_best_after_analysis", None) == (fen, ply):
                self._play_best_after_analysis = None
            self.live_analysis_output.ChangeValue(f"Stockfish analysis failed: {error}")
            self._speak_gesture_text(f"Stockfish analysis failed: {error}")
            return
        try:
            actual_depth = candidates[0].depth if candidates and candidates[0].depth else self._analysis_depth
            if actual_depth is not None and self._analysis_on_mainline:
                self.database.save_analysis(
                    self._game["id"], ply, actual_depth, candidates,
                    perspective="black" if self._analysis_perspective is False else "white",
                )
        except Exception:
            log.exception("Could not save Stockfish analysis")
        self._last_candidates = candidates
        perspective = self._analysis_perspective
        color = "White" if perspective is not False else "Black"
        if perspective is None:
            lines = ["Your color was not confirmed. Evaluation is from White's perspective."]
        else:
            lines = [f"Evaluation from your color, {color}."]
        if self._analysis_depth is not None:
            lines.append(f"Search completed at depth {self._analysis_depth}.")
        else:
            lines.append(f"Search used a {self._analysis_time_limit:g} second time limit.")
        if not candidates:
            lines.append("The engine returned no legal candidate moves.")
        for index, candidate in enumerate(candidates, 1):
            lines.append(f"Candidate {index}: {_spoken_move(self.database, candidate.san)}. {_spoken_evaluation(candidate.score)}. "
                         f"Depth {candidate.depth or 'unknown'}. Line: "
                         f"{_spoken_line(self.database, candidate.pv) or 'No continuation supplied.'}")
        self._last_analysis = (fen, _stockfish_context(
            candidates, fen, depth=actual_depth,
            perspective="Black" if perspective is False else "White",
        ))
        if self.move_list.GetSelection() == ply and self._positions[ply] == fen:
            self.current_engine_output.ChangeValue(
                _stockfish_context(candidates, fen, depth=actual_depth,
                                   perspective="Black" if perspective is False else "White")
            )
            self.current_engine_output.SetInsertionPoint(0)
        # Keep analysis in the replay window's read-only text area. A modal
        # message box interrupts board navigation and is awkward to review
        # with a screen reader. Keep the board focused; Ctrl+Down opens the
        # actions view and its analysis text for keyboard review.
        self.live_analysis_output.SetValue("\n".join(lines))
        self.live_analysis_output.SetInsertionPoint(0)
        summary = "Stockfish analysis complete. "
        if candidates:
            summary += f"Best candidate: {_spoken_move(self.database, candidates[0].san)}, {candidates[0].score}. "
        summary += "Full candidate lines are in the read-only analysis results field."
        self._speak_gesture_text(summary)
        pending_play = getattr(self, "_play_best_after_analysis", None)
        self._play_best_after_analysis = None
        selected_ply = max(0, self.move_list.GetSelection())
        if (self.review_commentary.GetValue() and selected_ply == ply
                and self._positions[selected_ply] == fen):
            self._queue_review_commentary(ply)
        if pending_play == (fen, ply) and candidates and self._positions[selected_ply] == fen:
            self._apply_engine_move_as_variation(candidates[0].san)

    def _analyze_whole_game(self, _event):
        if self._live_analysis_cancel is not None or not self.analyze_button.IsEnabled():
            return
        engine_path = self.database.get_setting("engine.path")
        if not _analysis_engine_configured(self.database):
            message = "Select a local or cloud engine in Settings → Engine & analysis before analyzing this game."
            self.live_analysis_output.ChangeValue(message)
            self._speak_gesture_text(message)
            return
        try:
            depth = int(self.database.get_setting("engine.game_depth", "14"))
            threads = int(self.database.get_setting("engine.threads", "1"))
            hash_mb = int(self.database.get_setting("engine.hash_mb", "128"))
            inaccuracy_cp = int(self.database.get_setting("analysis.inaccuracy_cp", "50"))
            mistake_cp = int(self.database.get_setting("analysis.mistake_cp", "100"))
            blunder_cp = int(self.database.get_setting("analysis.blunder_cp", "300"))
            if not 1 <= depth <= 99:
                raise ValueError("Whole-game analysis depth must be between 1 and 99.")
            if not 0 <= inaccuracy_cp < mistake_cp < blunder_cp:
                raise ValueError("Thresholds must satisfy 0 <= inaccuracy < mistake < blunder.")
        except ValueError as exc:
            self.live_analysis_output.ChangeValue(f"Invalid whole-game analysis settings: {exc}")
            self._speak_gesture_text(f"Invalid whole-game analysis settings: {exc}")
            return

        cancel = threading.Event()
        self._game_analysis_cancel = cancel
        self.whole_game_button.Disable()
        self.analyze_button.Disable()
        self.live_analysis_button.Disable()
        self.cancel_review_button.Enable()
        self.SetTitle("Analyzing whole game…")
        moves = list(self._moves)

        def work():
            try:
                with _configured_analysis_engine(self.database, engine_path, threads=threads, hash_mb=hash_mb,
                                                 options=_configured_engine_options(self.database)) as engine:
                    reviews = analyze_game(
                        engine,
                        self._game["initial_fen"],
                        moves,
                        depth=depth,
                        inaccuracy_cp=inaccuracy_cp,
                        mistake_cp=mistake_cp,
                        blunder_cp=blunder_cp,
                        cancel=cancel,
                        progress=lambda done, total: wx.CallAfter(self._update_game_review_progress, done, total),
                    )
                self.database.save_game_review(self._game["id"], depth, reviews)
                result = ([asdict(review) for review in reviews], None)
            except AnalysisCancelled:
                result = (None, "cancelled")
            except Exception as exc:  # noqa: BLE001 - UCI provider errors vary by engine and platform.
                log.exception("Whole-game analysis failed")
                result = (None, str(exc))
            wx.CallAfter(self._finish_whole_game_analysis, result, depth)

        threading.Thread(target=work, name="stockfish-game-analysis", daemon=True).start()

    def _update_game_review_progress(self, done, total):
        if not self._closing:
            self.SetTitle(f"Analyzing game positions: {done} of {total}")

    def _cancel_whole_game_analysis(self, _event):
        if getattr(self, "_game_analysis_cancel", None):
            self._game_analysis_cancel.set()
            self.cancel_review_button.Disable()
            self.SetTitle("Cancelling whole-game analysis after the current position…")

    def _finish_whole_game_analysis(self, result, depth):
        if self._closing:
            return
        self._game_analysis_cancel = None
        self.whole_game_button.Enable()
        self.analyze_button.Enable()
        self.live_analysis_button.Enable()
        self.cancel_review_button.Disable()
        self.SetTitle(f"Game: {self._game.get('white') or 'Unknown'} versus {self._game.get('black') or 'Unknown'}")
        reviews, error = result
        if error == "cancelled":
            message = "Analysis was cancelled. No partial review was saved."
            self.live_analysis_output.ChangeValue(message)
            self._speak_gesture_text(message)
            self._ensure_auto_stockfish_analysis(max(0, self.move_list.GetSelection()))
            return
        if error:
            self.live_analysis_output.ChangeValue(f"Whole-game analysis failed: {error}")
            self._speak_gesture_text(f"Whole-game analysis failed: {error}")
            self._ensure_auto_stockfish_analysis(max(0, self.move_list.GetSelection()))
            return
        self._display_game_review(reviews)
        try:
            created = self.database.generate_training_exercises_from_reviews(
                game_id=self._game["id"],limit=25,
            )
        except (sqlite3.Error,ValueError):
            log.exception("Could not create training exercises from the completed game review")
            created = 0
        if created:
            notice = f"\n\nTraining workspace: {created} new exercise(s) created from this engine review."
            self.live_analysis_output.AppendText(notice)
            self.live_analysis_output.SetInsertionPoint(0)
        self._ensure_auto_stockfish_analysis(max(0, self.move_list.GetSelection()))
        if self.review_commentary.GetValue():
            self._queue_review_commentary(max(0, self.move_list.GetSelection()))

    def _show_game_review(self, _event):
        reviews = self.database.get_game_review(self._game["id"])
        if not reviews:
            message = "No whole-game review is saved yet. Choose Analyze whole game."
            self.live_analysis_output.ChangeValue(message)
            self._speak_gesture_text(message)
            return
        self._display_game_review(reviews)

    def _create_game_report(self, _event=None):
        """Run/reuse a complete Stockfish review, then request a grounded AI report."""
        if getattr(self, "_game_analysis_cancel", None) is not None:
            self._speak_gesture_text("A whole-game analysis is already running.")
            return
        engine_path = (self.database.get_setting("engine.path", "") or "").strip()
        if not _analysis_engine_configured(self.database):
            self.live_analysis_output.ChangeValue("Choose a local or cloud analysis engine in Settings → Settings center → Engine & analysis before creating a combined report.")
            self._speak_gesture_text("No local or cloud analysis engine is configured.")
            return
        try:
            depth = int(self.database.get_setting("engine.game_depth", "14"))
            threads = int(self.database.get_setting("engine.threads", "1"))
            hash_mb = int(self.database.get_setting("engine.hash_mb", "128"))
            inaccuracy_cp = int(self.database.get_setting("analysis.inaccuracy_cp", "50"))
            mistake_cp = int(self.database.get_setting("analysis.mistake_cp", "100"))
            blunder_cp = int(self.database.get_setting("analysis.blunder_cp", "300"))
            if not 1 <= depth <= 99 or not 0 <= inaccuracy_cp < mistake_cp < blunder_cp:
                raise ValueError("Review depth or move-classification thresholds are invalid.")
        except ValueError as exc:
            self.live_analysis_output.ChangeValue(f"Invalid game-report settings: {exc}")
            return

        cancel = threading.Event()
        self._game_analysis_cancel = cancel
        self.create_report_button.Disable()
        self.whole_game_button.Disable()
        self.analyze_button.Disable()
        self.live_analysis_button.Disable()
        self.cancel_review_button.Enable()
        self.SetTitle("Preparing detailed game report…")
        game = dict(self._game)
        moves = list(self.database.get_game_moves(game["id"]))
        username = (self.database.get_setting("lichess.username", "divine-9552") or "").strip()
        database = self.database

        def work():
            reviews = []
            try:
                reviews = database.get_game_review(game["id"])
                complete_saved_review = (
                    len(reviews) == len(moves)
                    and all(review.get("san") == move.get("san") for review, move in zip(reviews, moves))
                )
                if complete_saved_review:
                    depth_used = int(reviews[0]["depth"]) if reviews else depth
                    reviews_for_report = reviews
                else:
                    def report_progress(done, total):
                        wx.CallAfter(self._update_game_report_progress, done, total, "Stockfish")

                    with _configured_analysis_engine(self.database, engine_path, threads=threads, hash_mb=hash_mb,
                                                     options=_configured_engine_options(self.database)) as engine:
                        analyzed = analyze_game(
                            engine, game["initial_fen"], moves, depth=depth,
                            inaccuracy_cp=inaccuracy_cp, mistake_cp=mistake_cp, blunder_cp=blunder_cp,
                            cancel=cancel, progress=report_progress,
                        )
                    database.save_game_review(game["id"], depth, analyzed)
                    reviews_for_report = [asdict(item) for item in analyzed]
                    depth_used = depth
                if cancel.is_set():
                    raise AnalysisCancelled("Game report was cancelled.")
                opening_match = recognize_game_opening(
                    game["initial_fen"], [move["san"] for move in moves],
                )
                opening_name = (opening_match.name if opening_match else
                                game.get("opening") or game.get("eco"))
                report_game = dict(game)
                if opening_name and not (report_game.get("opening") or "").strip():
                    report_game["opening"] = opening_name
                engine_evidence = build_engine_evidence(report_game, reviews_for_report, username, depth_used, moves)
                own_color = player_color_for_game(game, username)
                final_fen = game.get("final_fen") or game["initial_fen"]
                historical = None
                if own_color and username:
                    try:
                        historical = database.historical_summary(username)
                    except (sqlite3.Error, ValueError):
                        log.exception("Could not add the player's history to the game report")
                from .ai_coach import AICoach, CoachContext
                from .credentials import CredentialStore
                model = (database.get_setting("ai.model", "") or "").strip()
                api_key = CredentialStore().get("openai_api_key")
                ai_analysis = None
                ai_error = None
                if not model or not api_key:
                    ai_error = "Configure an AI model and API key in Settings → Settings center → AI coach tab, then create the report again to add coaching analysis."
                else:
                    try:
                        requested_tokens = int(database.get_setting("ai.max_output_tokens", "600"))
                        max_tokens = max(2400, min(6000, requested_tokens))
                        temperature_value = (database.get_setting("ai.temperature", "") or "").strip()
                        coach = AICoach(
                            api_key=api_key,
                            model=model,
                            base_url=database.get_setting("ai.endpoint", "") or None,
                            timeout=min(120, int(database.get_setting("ai.timeout", "60"))),
                            temperature=float(temperature_value) if temperature_value else None,
                            max_output_tokens=max_tokens,
                            streaming=False,
                            custom_instructions=database.get_setting("ai.instructions", "") or "",
                            prompt_preset=database.get_setting("ai.prompt_preset", "super_gm") or "super_gm",
                            detail_level=database.get_setting("ai.detail_level", "detailed") or "detailed",
                        )
                        context = CoachContext(
                            fen=final_fen,
                            player_color=own_color,
                            pgn=game.get("pgn"),
                            opening=opening_name,
                            engine_summary=engine_evidence,
                            historical_context=historical,
                        )
                        question = (
                            f"Create a detailed post-game coaching report for {game.get('white') or 'Unknown'} "
                            f"versus {game.get('black') or 'Unknown'} (result {game.get('result') or '*'}). "
                            f"The user's configured account name is {username or 'not configured'!r}; exact matched side: "
                            f"{own_color or 'unknown'}. Use the full PGN and the supplied fixed-depth Stockfish move review. "
                            "Explain the opening choices, key tactical and strategic turning points, conversion or defense, "
                            "specific strengths worth praising, and the three most useful improvements. Give concrete "
                            "alternatives only when supported by engine lines, explain why, and finish with a practical "
                            "training plan. Assess both players when the account side is unverified."
                        )
                        wx.CallAfter(self._update_game_report_phase, "Generating the detailed AI coaching analysis…")
                        ai_analysis = coach.ask(question, context, game_report=True)
                    except Exception as exc:  # noqa: BLE001 - provider exceptions vary.
                        log.exception("AI section of the post-game report failed")
                        ai_error = str(exc)
                report = build_game_report(report_game, reviews_for_report, username, depth_used,
                                           ai_analysis, ai_error, moves)
                result = (report, None)
            except AnalysisCancelled:
                result = (None, "cancelled")
            except Exception as exc:  # noqa: BLE001 - engine/database failures vary.
                log.exception("Could not create the AI and Stockfish game report")
                result = (None, str(exc))
            wx.CallAfter(self._finish_game_report, result)

        threading.Thread(target=work, name="ai-stockfish-game-report", daemon=True).start()

    def _update_game_report_progress(self, done, total, phase):
        if not self._closing:
            self.SetTitle(f"{phase} report: position {done} of {total}")

    def _update_game_report_phase(self, message):
        if not self._closing:
            self.SetTitle(message)

    def _finish_game_report(self, result):
        self._game_analysis_cancel = None
        if self._closing or self.IsBeingDeleted():
            return
        self.create_report_button.Enable()
        self.whole_game_button.Enable()
        self.analyze_button.Enable()
        self.live_analysis_button.Enable()
        self.cancel_review_button.Disable()
        self.SetTitle(f"Game: {self._game.get('white') or 'Unknown'} versus {self._game.get('black') or 'Unknown'}")
        report, error = result
        if error == "cancelled":
            self.live_analysis_output.ChangeValue("Game report cancelled.")
            self._speak_gesture_text("Game report cancelled.")
            return
        if error:
            self.live_analysis_output.ChangeValue(f"Game report failed: {error}")
            self._speak_gesture_text(f"Game report failed: {error}")
            return
        self.live_analysis_output.ChangeValue("Detailed AI and Stockfish report is ready. The report window is open.")
        dialog = GameReportDialog(self, report)
        dialog.ShowModal()
        dialog.Destroy()

    def _browse_pgn_variations(self, _event):
        try:
            variations, truncated = read_pgn_variations(self._game.get("pgn") or "")
        except ChessDataError as exc:
            wx.MessageBox(str(exc), "Could not read PGN variations", wx.OK | wx.ICON_ERROR, self)
            return
        if not variations:
            wx.MessageBox("This saved PGN contains no alternate move variations.", "No PGN variations", wx.OK | wx.ICON_INFORMATION, self)
            return
        dialog = PGNVariationDialog(self, variations, truncated)
        dialog.ShowModal()
        dialog.Destroy()

    def _display_game_review(self, reviews):
        self.evaluation_graph.set_reviews(reviews)
        selected_ply = max(0, self.move_list.GetSelection())
        score_pawns = self.evaluation_graph.score_at(selected_ply)
        if score_pawns is not None:
            self._show_evaluation_score(selected_ply, round(score_pawns * 100))
        elif self.evaluation_graph.score_label_at(selected_ply):
            self.evaluation_label.SetLabel(
                f"Stockfish evaluation: {self.evaluation_graph.score_label_at(selected_ply)} "
                "(mate or terminal score)"
            )
            self.evaluation_bar.set_score(None)
        else:
            self.evaluation_label.SetLabel("Stockfish evaluation: unavailable for this position")
            self.evaluation_bar.set_score(None)
        counts = {label: sum(item["classification"] == label for item in reviews) for label in (
            "Blunder threshold", "Mistake threshold", "Inaccuracy threshold", "Below threshold",
            "Excellent move", "Good move", "Missed winning opportunity",
            "Mate evaluation worsened", "Mate evaluation held or improved",
        )}
        try:
            phase_summary = phase_accuracy_summary(self._game["initial_fen"], reviews)
        except (KeyError, ValueError):
            phase_summary = {}
        phase_lines = [
            f"{phase}: {stats['accuracy']:.1f} loss-based accuracy estimate across {stats['moves']} numeric evaluations; "
            f"average loss {stats['mean_loss_cp']:.1f} centipawns."
            for phase, stats in phase_summary.items()
        ]
        lines = [
            f"Fixed-depth Stockfish review. {len(reviews)} moves reviewed.",
            "Evaluation loss compares each player's best-position score before the move with the evaluated position after it.",
            "Threshold labels are configurable and are engine estimates, not proof that a move is objectively wrong.",
            "Phase accuracy uses a documented loss-based index; it is not an official rating or win probability.",
            "Phase breakdown: " + (" ".join(phase_lines) if phase_lines else "unavailable."),
            "",
            (f"Blunder threshold: {counts['Blunder threshold']}; mistake threshold: {counts['Mistake threshold']}; "
             f"inaccuracy threshold: {counts['Inaccuracy threshold']}; "
             f"excellent: {counts['Excellent move']}; good: {counts['Good move']}; "
             f"missed winning opportunities: {counts['Missed winning opportunity']}."),
            "",
            format_evaluation_timeline(reviews),
            "",
        ]
        for item in reviews:
            loss = f"{item['loss_cp']} centipawns estimated loss" if item["loss_cp"] is not None else "mate score changed"
            lines.append(
                f"Ply {item['ply']}, {item['mover']} played {item['san']}. {item['classification']}; {loss}. "
                f"Engine choice: {item['best_move']}. Before: {item['score_before']}; after: {item['score_after']}. "
                f"Line: {item['principal_variation'] or 'No continuation supplied.'}"
            )
        self.live_analysis_output.ChangeValue("\n".join(lines))
        self.live_analysis_output.SetInsertionPoint(0)
        self._speak_gesture_text(f"Stockfish review available: {len(reviews)} moves reviewed. Read the analysis results field.")

    def _show_evaluation_score(self, ply, score_cp):
        if self.move_list.GetSelection() != ply:
            return
        score = _spoken_evaluation(f"{score_cp / 100:+.2f}")
        self.evaluation_label.SetLabel(f"Stockfish evaluation · White perspective: {score}")
        self.evaluation_bar.set_score(score_cp)

    def _ask_coach(self, _event):
        dialog = AICoachPromptDialog(
            self, "Ask about the selected position.",
            self.database.get_setting("ai.prompt_preset", "coach"),
        )
        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            return
        question, prompt_preset = dialog.get_values()
        dialog.Destroy()
        if not question:
            return
        self.database.set_setting("ai.prompt_preset", prompt_preset)
        model = (self.database.get_setting("ai.model", "") or "").strip()
        if not model:
            wx.MessageBox("Set an AI model in Settings → Settings center → AI coach tab first.", "AI coach not configured", wx.OK | wx.ICON_INFORMATION, self)
            return
        index = max(0, self.move_list.GetSelection())
        fen = self._positions[index]
        color = self._player_color()
        username = self.database.get_setting("lichess.username", "divine-9552") or ""
        history = self.database.historical_summary(username) if username else None
        engine_summary = self._last_analysis[1] if getattr(self, "_last_analysis", None) and self._last_analysis[0] == fen else None
        from .ai_coach import CoachContext
        context = CoachContext(
            fen=fen,
            player_color="white" if color is True else ("black" if color is False else None),
            pgn=self._game.get("pgn"),
            opening=self._game.get("opening"),
            engine_summary=engine_summary,
            historical_context=history,
        )
        try:
            settings = {
                "model": model,
                "base_url": self.database.get_setting("ai.endpoint", "") or None,
                "timeout": int(self.database.get_setting("ai.timeout", "30")),
                "temperature": self._optional_float(self.database.get_setting("ai.temperature", "")),
                "max_output_tokens": int(self.database.get_setting("ai.max_output_tokens", "600")),
                "streaming": self.database.get_setting("ai.streaming", "false").casefold() == "true",
                "custom_instructions": self.database.get_setting("ai.instructions", "") or "",
                "prompt_preset": prompt_preset,
                "detail_level": self.database.get_setting("ai.detail_level", "standard") or "standard",
            }
        except ValueError as exc:
            wx.MessageBox(f"AI settings are invalid: {exc}", "AI coach settings", wx.OK | wx.ICON_ERROR, self)
            return
        self.coach_button.Disable()
        self.SetTitle("Asking AI coach…")
        answer_dialog = CoachAnswerDialog(self, "")
        answer_dialog.set_generating()

        def work():
            try:
                api_key = CredentialStore().get("openai_api_key")
                if not api_key:
                    raise RuntimeError("Save an API key in Settings → Settings center → AI coach tab first.")
                from .ai_coach import AICoach
                coach = AICoach(api_key=api_key, **settings)
                answer = coach.ask(
                    question, context,
                    on_chunk=lambda chunk: wx.CallAfter(answer_dialog.append_chunk, chunk),
                )
                result = (answer, None)
            except Exception as exc:  # noqa: BLE001 - SDK/network errors vary by provider and version.
                log.error("AI coaching request failed (%s): %s", type(exc).__name__, _safe_error_message(exc))
                result = (None, str(exc))
            wx.CallAfter(self._finish_coaching, question, context, index, answer_dialog, result)

        threading.Thread(target=work, name="ai-coaching-request", daemon=True).start()
        answer_dialog.ShowModal()
        answer_dialog.Destroy()

    @staticmethod
    def _optional_float(value):
        return float(value) if value and value.strip() else None

    def _finish_coaching(self, question, context, ply, answer_dialog, result):
        if self._closing:
            return
        self.coach_button.Enable()
        self.SetTitle(f"Game: {self._game.get('white') or 'Unknown'} versus {self._game.get('black') or 'Unknown'}")
        answer, error = result
        if error:
            answer_dialog.finish(f"AI coaching failed: {error}")
            self._speak_gesture_text("AI coaching request failed. The response window contains the error.")
            return
        try:
            self.database.save_coaching_session(self._game["id"], ply, question, answer, asdict(context))
        except Exception as exc:
            log.exception("Could not save AI coaching session")
            wx.MessageBox(f"The answer was received but could not be saved: {exc}", "AI coach", wx.OK | wx.ICON_WARNING, self)
        answer_dialog.finish(answer)
        self._speak_gesture_text("AI coaching response is complete. Read the response window and close it when finished.")

    def _show_coaching_history(self, _event):
        sessions = self.database.get_coaching_sessions(self._game["id"])
        if not sessions:
            wx.MessageBox("There are no saved coaching sessions for this game.", "Coaching history", wx.OK | wx.ICON_INFORMATION, self)
            return
        body = "\n\n".join(
            f"{session['created_at']}. Position after ply {session['ply']}.\nQuestion: {session['question']}\nAI response: {session['answer']}"
            for session in sessions
        )
        dialog = TextDisplayDialog(self, "Saved coaching sessions", body)
        dialog.ShowModal()
        dialog.Destroy()

    def _show_saved_analysis(self, _event):
        ply = max(0, self.move_list.GetSelection())
        if not self._position_is_original_mainline(ply):
            self._speak_gesture_text(
                "Saved analysis is indexed for the original main line. Analyze this variation to get a current evaluation."
            )
            return
        rows = self.database.get_analysis_candidates(self._game["id"], ply)
        if not rows:
            wx.MessageBox("There are no saved Stockfish results for this position.", "Saved engine results", wx.OK | wx.ICON_INFORMATION, self)
            return
        lines = []
        for row in rows:
            score = f"mate in {row['mate_plies']}" if row["mate_plies"] is not None else _spoken_evaluation(f"{(row['score_cp'] or 0) / 100:+.2f}")
            lines.append(f"Depth {row['depth']}, candidate {row['rank']}: {row['san']}; {score}; line {row['principal_variation']}")
        body = "\n".join(lines)
        dialog = TextDisplayDialog(self, "Saved Stockfish analysis", body)
        dialog.ShowModal()
        dialog.Destroy()

    def _show_legal_moves(self, _event):
        index = max(0, self.move_list.GetSelection())
        choices = list(legal_moves_san(self._positions[index]))
        text = "Legal moves: " + (", ".join(choices) if choices else "none; this position is terminal.")
        dialog = TextDisplayDialog(self, "Legal moves", text)
        dialog.ShowModal()
        dialog.Destroy()

    def _move_labels(self):
        labels = ["Starting position"]
        for index, move in enumerate(self._moves):
            move_no = index // 2 + 1
            prefix = f"{move_no}. " if index % 2 == 0 else f"{move_no}... "
            if (index + 1 < len(self._active_line_nodes)
                    and self._active_line_nodes[index + 1].parent.variations[0]
                    is not self._active_line_nodes[index + 1]):
                prefix += "(variation) "
            labels.append(prefix + move["san"])
        return labels

    def _select_position(self, event):
        self._variation_from_square = None
        if self._live_analysis_cancel is not None and not self._live_analysis_cancel.is_set():
            self._stop_live_analysis()
        self._announce_position(event.GetSelection())

    def _announce_position(self, index):
        self._review_selection_generation += 1
        if self._review_commentary_requested and self._review_commentary_requested != (
                index, self._positions[index]):
            self._review_commentary_requested = None
        style = self.database.get_setting("chess.position_announcement_style", "full")
        self.position.SetValue(describe_position(self._positions[index], style=style))
        current_board = chess.Board(self._positions[index])
        side = "White" if current_board.turn == chess.WHITE else "Black"
        if index == 0:
            move_label = f"Starting position · Move {current_board.fullmove_number} · {side} to move"
        else:
            move_label = (f"Position {index} of {len(self._positions) - 1} · Move "
                          f"{current_board.fullmove_number} · {side} to move")
        self.move_counter.SetLabel(move_label)
        self.evaluation_graph.select_ply(index)
        score = self.evaluation_graph.score_at(index)
        if score is None:
            self.evaluation_bar.set_score(None)
            score_label = self.evaluation_graph.score_label_at(index)
            if score_label:
                self.evaluation_label.SetLabel(f"Stockfish evaluation: {score_label} (mate or terminal score)")
            else:
                self.evaluation_label.SetLabel("Stockfish evaluation: waiting for analysis")
        else:
            self._show_evaluation_score(index, round(score * 100))
        self._current_node = self._active_line_nodes[index]
        last_move = self._current_node.move if index > 0 else None
        self.board.set_position(self._positions[index], last_move)
        self._show_position_annotations()
        self._ensure_auto_stockfish_analysis(index)
        self._queue_review_commentary(index)
        _maybe_auto_board_maia(self)

    def _search_current_position(self, _event=None):
        index = self.move_list.GetSelection()
        if index < 0 or index >= len(self._positions):
            index = 0
        current = getattr(self, "_position_search_dialog", None)
        if current is not None and not current.IsBeingDeleted():
            current.Raise()
            current.fen.SetValue(self._positions[index])
            current._start_search()
            return
        self._position_search_dialog = PositionSearchDialog(
            self, self.database, initial_fen=self._positions[index]
        )
        self._position_search_dialog.Show()

    def _toggle_review_commentary(self, _event=None):
        if _event is None:
            self.review_commentary.SetValue(not self.review_commentary.GetValue())
        enabled = self.review_commentary.GetValue()
        self.database.set_setting("ai.review_commentary_enabled", str(enabled).lower())
        self._review_commentary_requested = None
        self._review_selection_generation += 1
        if enabled:
            self.ai_commentary_output.ChangeValue("AI commentary will be generated for the selected move.")
            self._queue_review_commentary(max(0, self.move_list.GetSelection()))
            self._speak_gesture_text("AI move commentary while reviewing enabled. Select a move after the starting position. Configure the AI model and key in Play and Analyze if commentary fails.")
        else:
            self.ai_commentary_output.ChangeValue("AI move commentary is off.")
            self._speak_gesture_text("AI move commentary while reviewing disabled.")

    def _saved_engine_context(self, ply):
        fen = self._positions[ply]
        if self._last_analysis and self._last_analysis[0] == fen:
            return self._last_analysis[1]
        if not self._position_is_original_mainline(ply):
            return None
        candidates = self.database.get_analysis_candidates(self._game["id"], ply)
        candidates = [row for row in candidates if row.get("perspective") in {"white", "black"}]
        if candidates:
            depth = candidates[0]["depth"]
            candidates = [row for row in candidates if row["depth"] == depth][:3]
            perspective = "Black" if candidates[0]["perspective"] == "black" else "White"
            return _stockfish_context(
                candidates, fen, depth=depth,
                perspective=perspective,
            )
        reviews = self.database.get_game_review(self._game["id"])
        if not reviews:
            return None
        by_ply = {item["ply"]: item for item in reviews}
        if ply == 0:
            item = by_ply.get(1)
            if item is None:
                return None
            return (
                f"Stockfish fixed-depth analysis for this exact FEN ({fen}), from White's perspective. "
                f"Depth {item['depth']}; evaluation {_evaluation_for_ai(item['score_before'])}; best move {item['best_move']}; "
                f"principal variation {item['principal_variation'] or 'unavailable'}."
            )
        previous = by_ply.get(ply)
        if previous is None:
            return None
        next_move = by_ply.get(ply + 1)
        details = (
            f"Stockfish fixed-depth analysis for this exact FEN after ply {ply} ({fen}), "
            f"from White's perspective. Depth {previous['depth']}; evaluation {_evaluation_for_ai(previous['score_after'])}. "
            f"The move just played was {previous['mover']} {previous['san']}, classified {previous['classification']} "
            f"with estimated loss {previous['loss_cp'] if previous['loss_cp'] is not None else 'mate-score change'} centipawns."
        )
        if next_move:
            details += (
                f" Best continuation for the side to move: {next_move['best_move']}; "
                f"principal variation {next_move['principal_variation'] or 'unavailable'}."
            )
        return details

    def _ensure_auto_stockfish_analysis(self, ply):
        if self._closing or not getattr(self, "_auto_analysis_started", False):
            return
        if not 0 <= ply < len(self._positions):
            return
        fen = self._positions[ply]
        context = self._saved_engine_context(ply)
        has_candidates = bool(
            self._last_analysis and self._last_analysis[0] == fen and self._last_candidates
        )
        if not has_candidates and self._position_is_original_mainline(ply):
            has_candidates = any(row.get("perspective") in {"white", "black"}
                                 for row in self.database.get_analysis_candidates(self._game["id"], ply))
        if context:
            if self.move_list.GetSelection() == ply:
                self._last_analysis = (fen, context)
                self.current_engine_output.ChangeValue(context)
                self.current_engine_output.SetInsertionPoint(0)
            if has_candidates:
                return
        key = (ply, fen)
        if self._auto_position_analysis_key == key:
            return
        cancel = getattr(self, "_auto_position_analysis_cancel", None)
        if cancel is not None:
            cancel.set()
        engine_path = self.database.get_setting("engine.path", "") or ""
        if not _analysis_engine_configured(self.database):
            if self.review_commentary.GetValue():
                self.ai_commentary_output.ChangeValue("AI commentary is waiting for analysis. Configure a local or cloud engine in Settings → Settings center → Engine & analysis tab.")
            return
        try:
            _depth, _time_limit, multipv = _spectator_search_settings(self.database)
            # Browsing should return useful alternatives quickly; the full
            # depth remains available through Analyze position / whole game.
            time_limit = float(self.database.get_setting("engine.auto_analysis_seconds", "0.75"))
            if not 0.1 <= time_limit <= 10:
                raise ValueError("Automatic candidate analysis time must be between 0.1 and 10 seconds.")
            depth = None
            threads = max(1, int(self.database.get_setting("engine.threads", "1")))
            hash_mb = max(16, int(self.database.get_setting("engine.hash_mb", "128")))
        except ValueError as exc:
            self.live_analysis_output.ChangeValue(f"Automatic engine analysis settings are invalid: {exc}")
            return
        self._auto_position_analysis_key = key
        cancel = threading.Event()
        self._auto_position_analysis_cancel = cancel
        save_to_mainline = self._position_is_original_mainline(ply)
        if self.move_list.GetSelection() == ply:
            self.current_engine_output.ChangeValue(f"Stockfish is automatically analyzing position {ply}.")

        def work():
            try:
                with _configured_analysis_engine(self.database, engine_path, threads=threads, hash_mb=hash_mb,
                                                 options=_configured_engine_options(self.database)) as engine:
                    candidates = engine.analyse(
                        fen, depth=depth, time_limit=time_limit, multipv=multipv,
                        perspective=chess.WHITE, cancel=cancel,
                    )
                error = "cancelled" if cancel.is_set() else None
            except Exception as exc:
                candidates, error = [], str(exc)
                log.exception("Automatic selected-position analysis failed")
            if candidates and save_to_mainline:
                try:
                    actual_depth = candidates[0].depth or depth or 1
                    self.database.save_analysis(self._game["id"], ply, actual_depth, candidates)
                except Exception:
                    log.exception("Could not cache automatic selected-position analysis")
            wx.CallAfter(self._finish_auto_stockfish_analysis, key, candidates, error, depth)

        threading.Thread(target=work, name="automatic-review-position-analysis", daemon=True).start()

    def _finish_auto_stockfish_analysis(self, key, candidates, error, depth):
        if self._closing or self.IsBeingDeleted():
            return
        if self._auto_position_analysis_key == key:
            self._auto_position_analysis_key = None
            self._auto_position_analysis_cancel = None
        ply, fen = key
        if error == "cancelled":
            return
        if error:
            if self.move_list.GetSelection() == ply and self._positions[ply] == fen:
                self.current_engine_output.ChangeValue(f"Automatic Stockfish analysis failed: {error}")
                self.evaluation_label.SetLabel("Stockfish evaluation failed; see Position analysis.")
                if self.review_commentary.GetValue():
                    self.ai_commentary_output.ChangeValue(f"AI commentary needs this position's Stockfish analysis: {error}")
            return
        if not candidates:
            board = chess.Board(fen)
            summary = ("Stockfish confirms checkmate in this position." if board.is_checkmate()
                       else "Stockfish confirms a terminal draw in this position.")
            self._last_candidates = []
            if self.move_list.GetSelection() == ply and self._positions[ply] == fen:
                self.evaluation_label.SetLabel(
                    "Stockfish evaluation: checkmate" if board.is_checkmate()
                    else "Stockfish evaluation: equal, terminal draw"
                )
                self.evaluation_bar.set_score(None)
        else:
            summary = _stockfish_context(candidates, fen, depth=depth, perspective="White")
            try:
                reviews = self.database.get_game_review(self._game["id"])
                previous_move = next((row for row in reviews if row["ply"] == ply), None)
            except Exception:
                previous_move = None
            if previous_move:
                loss = previous_move.get("loss_cp")
                loss_text = f" Evaluation loss {_spoken_evaluation(loss / 100)}." if loss is not None else ""
                summary += (
                    f"\nLast move {previous_move['mover']} {previous_move['san']}: "
                    f"{previous_move['classification']}.{loss_text}"
                )
            self._last_candidates = candidates
        self._last_analysis = (fen, summary)
        if (candidates and 0 <= ply < len(self._positions) and self._positions[ply] == fen
                and self.evaluation_graph.score_at(ply) is None):
            self.evaluation_graph.set_position_score(ply, candidates[0].score_cp)
        if (self.move_list.GetSelection() == ply and self._positions[ply] == fen
                and candidates and candidates[0].score_cp is not None):
            self._show_evaluation_score(ply, candidates[0].score_cp)
        if (self.move_list.GetSelection() == ply and self._positions[ply] == fen):
            self.current_engine_output.ChangeValue(summary)
            self.current_engine_output.SetInsertionPoint(0)
            if candidates:
                classification = ""
                try:
                    reviews = self.database.get_game_review(self._game["id"])
                    previous_move = next((row for row in reviews if row["ply"] == ply), None)
                    if previous_move:
                        classification = f" Last move: {previous_move['classification']}."
                except Exception:
                    pass
                self._speak_gesture_text(
                    f"Evaluation {_spoken_evaluation(candidates[0].score)}. Candidates: "
                    + "; ".join(
                        f"{_spoken_move(self.database, candidate.san)} "
                        f"{_spoken_evaluation(candidate.score)}" for candidate in candidates[:3]
                    ) + classification
                )
            if self.review_commentary.GetValue():
                self._queue_review_commentary(ply)

    def _queue_review_commentary(self, ply):
        if not self.review_commentary.GetValue():
            return
        if ply <= 0 or ply >= len(self._positions):
            self.ai_commentary_output.ChangeValue(
                "Select a move after the starting position to request AI commentary."
            )
            return
        fen = self._positions[ply]
        engine_summary = self._saved_engine_context(ply)
        if not engine_summary:
            self.ai_commentary_output.ChangeValue(
                "Waiting for automatic Stockfish analysis of this position; AI commentary will follow."
            )
            self._ensure_auto_stockfish_analysis(ply)
            return
        request_key = (ply, fen)
        if request_key == self._review_commentary_requested:
            return
        self._review_commentary_requested = request_key
        parent = self.GetParent()
        enqueue = getattr(parent, "_queue_ai_commentary", None)
        if not callable(enqueue):
            self.ai_commentary_output.ChangeValue("AI commentary is unavailable from this game window.")
            return
        pgn_game = chess.pgn.Game()
        pgn_game.headers.update(self._pgn_root.headers)
        initial_board = self._pgn_root.board()
        if initial_board.fen() != chess.STARTING_FEN:
            pgn_game.setup(initial_board)
        node = pgn_game
        for active_node in self._active_line_nodes[1:ply + 1]:
            node = node.add_variation(active_node.move)
        before = self._pgn_root.board()
        for active_node in self._active_line_nodes[1:ply]:
            before.push(active_node.move)
        san = self._moves[ply - 1]["san"]
        mover = "White" if before.turn == chess.WHITE else "Black"
        pgn = pgn_game.accept(
            chess.pgn.StringExporter(headers=True, variations=False, comments=False)
        )
        color = self._player_color()
        payload = {
            "fen": fen, "pgn": pgn, "san": san, "mover": mover, "move_count": ply,
            "player_color": "white" if color is True else "black" if color is False else None,
            "engine_summary": engine_summary,
            "review_frame": self,
            "review_request_id": self._review_selection_generation,
        }
        if enqueue(payload):
            self.ai_commentary_output.ChangeValue(
                f"Generating AI commentary for move {ply}: {_spoken_move(self.database, san)}. Check Settings → Settings center → AI coach tab for provider, model, and API key."
            )
        else:
            self.ai_commentary_output.ChangeValue(
                "AI commentary could not be queued. Close and reopen the game review, then try again."
            )

    def _speak_commentary_with_piper(self, text):
        parent = self.GetParent()
        speak = getattr(parent, "_speak_commentary_with_piper", None)
        if callable(speak):
            speak(text)

    def _speak_gesture_text(self, text):
        parent = self.GetParent()
        announce = getattr(parent, "announce_to_screen_reader", None)
        if callable(announce):
            announce(text)
            return

    def _gesture_announce_position(self, _event=None):
        index = max(0, self.move_list.GetSelection())
        self._announce_position(index)
        self._speak_gesture_text(self.position.GetValue())

    def _gesture_announce_evaluation(self, _event=None):
        index = max(0, self.move_list.GetSelection())
        fen = self._positions[index]
        candidates = self._candidates_for_position(index, fen)
        if candidates:
            first = candidates[0]
            if isinstance(first, dict):
                score = (_spoken_evaluation(first["score_cp"] / 100) if first.get("score_cp") is not None
                         else f"mate {first['mate_plies']}" if first.get("mate_plies") is not None else "unavailable")
            else:
                score = _spoken_evaluation(first.score)
            self._speak_gesture_text(score)
        else:
            self._speak_gesture_text("Evaluation is being calculated." if self._auto_analysis_started
                                     else "Evaluation unavailable.")
            self._ensure_auto_stockfish_analysis(index)

    def _candidates_for_position(self, index, fen=None):
        fen = fen or self._positions[index]
        if self._last_analysis and self._last_analysis[0] == fen and self._last_candidates:
            return self._last_candidates
        if self._position_is_original_mainline(index):
            return [row for row in self.database.get_analysis_candidates(self._game["id"], index)
                    if row.get("perspective") in {"white", "black"}]
        return []

    def _gesture_announce_candidates(self, _event=None):
        index = max(0, self.move_list.GetSelection())
        candidates = self._candidates_for_position(index)
        if not candidates:
            self._speak_gesture_text("Candidate moves are being calculated.")
            self._ensure_auto_stockfish_analysis(index)
            return
        parts = []
        for candidate in candidates[:3]:
            if isinstance(candidate, dict):
                san, cp, mate = candidate.get("san", ""), candidate.get("score_cp"), candidate.get("mate_plies")
                score = f"mate {mate}" if mate is not None else _spoken_evaluation(cp / 100) if cp is not None else "unavailable"
            else:
                san = candidate.san
                score = _spoken_evaluation(candidate.score)
            parts.append(f"{_spoken_move(self.database, san)} {score}")
        self._speak_gesture_text("; ".join(parts))

    def _gesture_announce_best_move(self, _event=None):
        index = max(0, self.move_list.GetSelection())
        candidates = self._candidates_for_position(index)
        if candidates:
            first = candidates[0]
            if isinstance(first, dict):
                san = first["san"]
                score = (_spoken_evaluation(first["score_cp"] / 100) if first.get("score_cp") is not None
                         else f"mate {first['mate_plies']}" if first.get("mate_plies") is not None else "")
            else:
                san, score = first.san, _spoken_evaluation(first.score)
            text = f"{_spoken_move(self.database, san)} {score}".strip()
        else:
            self._ensure_auto_stockfish_analysis(index)
            text = "Best move is being calculated."
        self._speak_gesture_text(text)

    def _play_best_move(self, _event=None):
        ply = max(0, self.move_list.GetSelection())
        fen = self._positions[ply]
        if self._last_analysis and self._last_analysis[0] == fen and getattr(self, "_last_candidates", None):
            self._apply_engine_move_as_variation(self._last_candidates[0].san)
            return
        rows = (self.database.get_analysis_candidates(self._game["id"], ply)
                if self._position_is_original_mainline(ply) else [])
        if rows:
            self._apply_engine_move_as_variation(rows[0]["san"])
            return
        if self._live_analysis_cancel is not None or not self.analyze_button.IsEnabled():
            self._speak_gesture_text("Stockfish is already analyzing. Wait for it to finish before playing the best move.")
            return
        if not _analysis_engine_configured(self.database):
            message = "Select a local or cloud engine in Settings → Engine & analysis before playing the best move."
            self.live_analysis_output.ChangeValue(message)
            self._speak_gesture_text(message)
            _play_ui_sound("Error")
            return
        self._play_best_after_analysis = (fen, ply)
        self._speak_gesture_text("Analyzing this position, then adding Stockfish's best move as a PGN variation.")
        self._analyze_position(None)

    def _apply_engine_move_as_variation(self, san):
        move = self.board._board.parse_san(san)
        self._variation_from_square = move.from_square
        self._select_variation_square(move.to_square, f"Playing Stockfish's best move {_spoken_move(self.database, san)}.")

    def _gesture_announce_opening(self, _event=None):
        index = max(0, self.move_list.GetSelection())
        match = recognize_position(self._positions[index])
        if match:
            text = (f"Verified opening theory from the bundled Lichess CC0 database: {match.name}, "
                    f"ECO {match.eco}, matched through {match.matched_ply} plies.")
            self._speak_gesture_text(text)
            return
        name = (self._game.get("opening") or "").strip()
        eco = (self._game.get("eco") or "").strip()
        if name in {"", "-", "?"}:
            text = "No opening matched this position in the bundled database, and this game's PGN has no opening tag."
        else:
            text = f"No opening matched this position in the bundled database. This game's PGN header labels it {name}." + (f" ECO {eco}." if eco and eco not in {"-", "?"} else "")
        self._speak_gesture_text(text)

    def _gesture_announce_game_status(self, _event=None):
        color = self._player_color()
        color_label = "White" if color is True else "Black" if color is False else "unknown"
        self._speak_gesture_text(
            f"{self._game.get('white') or 'Unknown'} as White versus "
            f"{self._game.get('black') or 'Unknown'} as Black. "
            f"Result {self._game.get('result') or 'unknown'}. Your color: {color_label}."
        )

    def _go(self, target):
        self._variation_from_square = None
        current = self.move_list.GetSelection()
        if target == -1:
            target = max(0, current - 1)
        elif target == 1:
            target = min(len(self._positions) - 1, current + 1)
        else:
            target = min(max(0, target), len(self._positions) - 1)
        self.move_list.SetSelection(target)
        self._announce_position(target)
        move = self._moves[target - 1]["san"] if target > 0 else "Starting position"
        if target > 0:
            move = _spoken_move(self.database, move)
        self._speak_gesture_text(f"Position {target} of {len(self._moves)}. {move}.")

    def _on_board_shortcut(self, event):
        key_code = event.GetKeyCode()
        if event.ControlDown() and key_code in {wx.WXK_UP, wx.WXK_DOWN}:
            self._set_game_view("board" if key_code == wx.WXK_UP else "actions")
            return
        if key_code == wx.WXK_ESCAPE:
            self._close_dialog(None)
            return
        held = getattr(self, "_held_dialog_keys", set())
        if key_code in held:
            return
        if self._dispatch_board_shortcut(event):
            return
        event.Skip()

    def _dispatch_board_shortcut(self, event):
        key_code = event.GetKeyCode()
        held = getattr(self, "_held_dialog_keys", set())
        if key_code in held:
            return True
        key = _event_shortcut(event)
        # ChessBoardPanel receives modified cursor keys before the dialog's
        # char hook. Route the view commands here too, or Ctrl+Up/Down falls
        # through to the board's square navigator and never reaches the dialog.
        if key == "ctrl+up":
            held.add(key_code)
            self._set_game_view("board")
            return True
        if key == "ctrl+down":
            held.add(key_code)
            self._set_game_view("actions")
            return True
        bindings = {
            "command_palette": lambda: _open_command_palette(self),
            "previous": lambda: self._go(-1), "next": lambda: self._go(1),
            "first": lambda: self._go(0), "last": lambda: self._go(len(self._positions) - 1),
            "analyze": lambda: self._analyze_position(None),
            "best": lambda: self._gesture_announce_best_move(None),
            "play_best": self._play_best_move,
            "evaluation": lambda: self._gesture_announce_evaluation(None),
            "candidates": lambda: self._gesture_announce_candidates(None),
            "legal": lambda: self._show_legal_moves(None),
            "position": lambda: self._gesture_announce_position(None),
            "opening": lambda: self._gesture_announce_opening(None),
            "status": lambda: self._gesture_announce_game_status(None),
            "coach": lambda: self._ask_coach(None),
            "review_commentary": lambda: self._toggle_review_commentary(None),
            "flip": self._flip_board,
            "variations": lambda: self._browse_pgn_variations(None),
            "previous_branch": lambda: self._switch_variation_branch(-1),
            "next_branch": lambda: self._switch_variation_branch(1),
            "last_move": self._announce_last_move,
            "annotate": lambda: self._annotate_position(None),
            "study_tools": lambda: self._open_study_tools(None),
            "tree": lambda: _show_local_move_tree(
                self, self.database, self._positions[max(0, self.move_list.GetSelection())]
            ),
        }
        for action, callback in bindings.items():
            saved = self.database.get_setting(f"keyboard.board.{action}", BOARD_SHORTCUT_DEFAULTS[action])
            try:
                saved = _normalize_shortcut(saved)
            except ValueError:
                saved = BOARD_SHORTCUT_DEFAULTS[action]
            if key and key == saved:
                held.add(key_code)
                callback()
                return True
        for action in BOARD_ML_SHORTCUTS:
            saved = self.database.get_setting(f"keyboard.board.{action}", BOARD_SHORTCUT_DEFAULTS[action])
            try:
                saved = _normalize_shortcut(saved)
            except ValueError:
                saved = BOARD_SHORTCUT_DEFAULTS[action]
            if key and key == saved:
                held.add(key_code)
                return _board_ml_action(self, action)
        return False

    def _announce_last_move(self):
        index = max(0, self.move_list.GetSelection())
        if index <= 0 or index > len(self._moves):
            text = "Starting position; there is no last move."
        else:
            text = "Last move: " + _spoken_move(self.database, self._moves[index - 1]["san"]) + "."
        self._speak_gesture_text(text)

    def _show_position_annotations(self):
        comment = self._current_node.comment or ""
        color_names = {"G": "green", "R": "red", "B": "blue", "Y": "yellow"}
        arrows = [(chess.parse_square(source), chess.parse_square(target), color_names[color])
                  for color, source, target in re.findall(r"\[%cal\s+([GRBY])([a-h][1-8])([a-h][1-8])\]", comment)]
        squares = [(chess.parse_square(square), color_names[color])
                   for color, square in re.findall(r"\[%csl\s+([GRBY])([a-h][1-8])\]", comment)]
        self.board.set_annotation_marks(arrows, squares)
        spoken_comment = re.sub(r"\[%c(?:al|sl)\s+[^\]]+\]", "", comment).strip()
        notes = []
        if spoken_comment:
            notes.append("Move comment: " + spoken_comment)
        if arrows:
            notes.extend(f"{color} arrow from {chess.square_name(source)} to {chess.square_name(target)}"
                         for source, target, color in arrows)
        if squares:
            notes.extend(f"{color} marked square {chess.square_name(square)}" for square, color in squares)
        if notes:
            self._speak_gesture_text("Position annotation. " + ". ".join(notes))

    def _annotate_position(self, _event=None):
        node = self._current_node
        comment = node.comment or ""
        plain_comment = re.sub(r"\[%c(?:al|sl)\s+[^\]]+\]", "", comment).strip()
        old_arrow = re.search(r"\[%cal\s+([GRBY])([a-h][1-8])([a-h][1-8])\]", comment)
        old_square = re.search(r"\[%csl\s+([GRBY])([a-h][1-8])\]", comment)
        code_to_color = {"G": "Green", "R": "Red", "B": "Blue", "Y": "Yellow"}
        dialog = MoveAnnotationDialog(
            self, plain_comment,
            arrow_from=old_arrow.group(2) if old_arrow else "",
            arrow_to=old_arrow.group(3) if old_arrow else "",
            mark_square=old_square.group(2) if old_square else "",
            color=code_to_color.get(old_arrow.group(1) if old_arrow else old_square.group(1) if old_square else "G", "Green"),
        )
        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            return
        try:
            values = dialog.get_values()
            directives = []
            if values["arrow_from"] and values["arrow_to"]:
                directives.append(f"[%cal {values['color'][0].upper()}{values['arrow_from']}{values['arrow_to']}]")
            if values["mark_square"]:
                directives.append(f"[%csl {values['color'][0].upper()}{values['mark_square']}]")
            node.comment = " ".join(part for part in (values["comment"], *directives) if part)
            pgn_text = self._pgn_root.accept(chess.pgn.StringExporter(headers=True, variations=True, comments=True))
            parsed = parse_pgn(pgn_text)
            self.database.update_game_pgn(self._game["id"], parsed.pgn)
            self._game["pgn"] = parsed.pgn
            self._show_position_annotations()
            self._speak_gesture_text("Position annotation saved to the PGN.")
        except (ChessDataError, ValueError, KeyError, sqlite3.Error) as exc:
            log.exception("Could not save PGN position annotation")
            wx.MessageBox(str(exc), "Annotation could not be saved", wx.OK | wx.ICON_ERROR, self)
        finally:
            dialog.Destroy()

    def _open_study_tools(self, _event=None):
        index = self.move_list.GetSelection()
        if index < 0 or index >= len(self._positions):
            index = 0
        dialog = StudyResourcesDialog(self, self.database, initial_fen=self._positions[index])
        dialog.ShowModal()
        dialog.Destroy()

    def _flip_board(self):
        self.board.flip()
        self._speak_gesture_text("Board orientation flipped." if self.board._flipped else "Board orientation reset.")


class StockfishGameConfigurationDialog(AccessibleDialog):
    """Choose the local game's side and search strength before the board opens."""

    def __init__(self, parent, database):
        super().__init__(parent, title="Local game configuration", size=(720, 760))
        self.database = database
        self.engine_name = _configured_engine_name(database)
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label="Set up this local game before the chessboard opens."),
                 0, wx.ALL | wx.EXPAND, 12)
        self.side_choice = wx.RadioBox(panel, label="Play as", choices=["White", "Black"],
                                       majorDimension=2, style=wx.RA_SPECIFY_COLS)
        self.side_choice.SetName(f"Choose to play White or Black against {self.engine_name}")
        color = (database.get_setting("engine.game_player_color", "white") or "white").casefold()
        self.side_choice.SetSelection(0 if color != "black" else 1)
        root.Add(self.side_choice, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        self.depth = wx.SpinCtrl(panel, min=1, max=99)
        self.depth.SetName(f"{self.engine_name} move search depth for this game")
        try:
            self.depth.SetValue(int(database.get_setting("engine.play_depth", "12")))
        except ValueError:
            self.depth.SetValue(12)
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(panel, label=f"{self.engine_name} search depth"), 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        row.Add(self.depth, 0)
        root.Add(row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        profiles = database.list_opponent_profiles(1000)
        self._profiles = profiles
        self._profile_names = [None, "__maia3__"] + [item["name"] for item in profiles]
        labels = [self.engine_name, "Maia-3 human-like bot (configure engine first)"] + [
            (f"Player model: {item['name']} ({item['games']} games)" if item["model_trained"]
             else f"Player style: {item['name']} ({item['games']} games; needs {MIN_GAMES_FOR_STYLE_MODEL})")
            for item in profiles
        ]
        self.opponent_choice = wx.Choice(panel, choices=labels)
        self.opponent_choice.SetName(f"Choose {self.engine_name}, Maia-3 human-like play, or a personalized player-style bot")
        saved_opponent = database.get_setting("engine.opponent_profile", "") or ""
        selected = next((i for i, name in enumerate(self._profile_names)
                         if name and name.casefold() == saved_opponent.casefold()), 0)
        self.opponent_choice.SetSelection(selected)
        profile_row = wx.BoxSizer(wx.HORIZONTAL)
        profile_row.Add(wx.StaticText(panel, label="Opponent"), 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        profile_row.Add(self.opponent_choice, 2)
        root.Add(profile_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        model_row = wx.BoxSizer(wx.HORIZONTAL)
        self.train_selected_button = wx.Button(panel, label="Create/update or configure selected bot…")
        self.train_selected_button.SetName(
            "Train or retrain the selected player's bot (50 usable games minimum), or configure the optional Maia-3 engine"
        )
        self.train_selected_button.Bind(wx.EVT_BUTTON, self._train_selected_profile)
        model_row.Add(self.train_selected_button, 0, wx.RIGHT, 8)
        self.model_state = wx.StaticText(panel, label="Select a player profile to view its training status.")
        self.model_state.SetName("Selected player's game count, model status, and learned chess style")
        model_row.Add(self.model_state, 1, wx.ALIGN_CENTER_VERTICAL)
        root.Add(model_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        self.profile_note = wx.StaticText(panel, label=(
            f"Create a player bot from this dialog. At least {MIN_GAMES_FOR_STYLE_MODEL} imported games are required. "
            "The local model learns "
            f"move preferences from all imported games. {self.engine_name} supplies candidate moves, and the safety window "
            "prevents choosing candidates far below its best line."
        ))
        self.profile_note.SetName("Explanation of local opponent style model and configured engine fallback")
        root.Add(self.profile_note, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)
        self.style_safety = wx.SpinCtrl(panel, min=0, max=1000)
        self.style_safety.SetName("Maximum centipawn loss allowed when selecting a player-style move")
        try:
            self.style_safety.SetValue(int(database.get_setting("engine.style_safety_cp", "150")))
        except ValueError:
            self.style_safety.SetValue(150)
        style_safety_row = wx.BoxSizer(wx.HORIZONTAL)
        style_safety_row.Add(wx.StaticText(panel, label=f"Maximum style deviation from {self.engine_name} (centipawns)"),
                             1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        style_safety_row.Add(self.style_safety, 0)
        root.Add(style_safety_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        self.clock_enabled = wx.CheckBox(panel, label="Use a game clock")
        self.clock_enabled.SetName(f"Enable or disable the chess clock for this {self.engine_name} game")
        self.clock_enabled.SetValue(
            database.get_setting("engine.clock_enabled", "false").casefold() == "true"
        )
        root.Add(self.clock_enabled, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        clock_row = wx.BoxSizer(wx.HORIZONTAL)
        clock_row.Add(wx.StaticText(panel, label="Starting time (minutes)"), 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        self.clock_minutes = wx.SpinCtrl(panel, min=1, max=180)
        self.clock_minutes.SetName("Starting time per player in minutes")
        try:
            self.clock_minutes.SetValue(int(database.get_setting("engine.clock_minutes", "5")))
        except ValueError:
            self.clock_minutes.SetValue(5)
        clock_row.Add(self.clock_minutes, 0, wx.RIGHT, 16)
        clock_row.Add(wx.StaticText(panel, label="Increment (seconds per move)"), 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        self.clock_increment = wx.SpinCtrl(panel, min=0, max=180)
        self.clock_increment.SetName("Clock increment in seconds after each move")
        try:
            self.clock_increment.SetValue(int(database.get_setting("engine.clock_increment", "0")))
        except ValueError:
            self.clock_increment.SetValue(0)
        clock_row.Add(self.clock_increment, 0)
        root.Add(clock_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        self.clock_enabled.Bind(wx.EVT_CHECKBOX, self._toggle_clock_fields)
        self._toggle_clock_fields(None)
        details = (f"Engine resources: {database.get_setting('engine.threads', '1')} thread(s), "
                   f"{database.get_setting('engine.hash_mb', '128')} MB hash. "
                   "Change these in Settings → Settings center → Engine & analysis tab.")
        root.Add(wx.StaticText(panel, label=details), 0, wx.ALL | wx.EXPAND, 12)
        buttons = wx.StdDialogButtonSizer()
        start = wx.Button(panel, wx.ID_OK, "Start game")
        self.start_button = start
        start.SetDefault()
        start.SetName("Save game configuration and start playing")
        buttons.AddButton(start)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        panel.SetSizer(root)
        self.opponent_choice.Bind(wx.EVT_CHOICE, self._update_selected_profile)
        self._update_selected_profile(None)
        self.side_choice.SetFocus()

    def _selected_profile(self):
        selected = self.opponent_choice.GetSelection()
        if selected <= 0 or selected >= len(self._profile_names):
            return None
        name = self._profile_names[selected]
        if name == "__maia3__":
            return {"name": name, "games": 0, "model_trained": bool(
                _maia3_executable(self.database)
            ), "model_stale": False}
        return next((profile for profile in self._profiles if profile["name"].casefold() == name.casefold()), None)

    def _update_selected_profile(self, _event):
        profile = self._selected_profile()
        if profile is None:
            self.model_state.SetLabel(f"{self.engine_name} uses its strongest engine move.")
            self.start_button.Enable(True)
            self.train_selected_button.Disable()
            return
        if profile["name"] == "__maia3__":
            self.train_selected_button.Enable(True)
            configured = bool(_maia3_executable(self.database))
            self.model_state.SetLabel(
                "Maia-3 is ready (5M CPU model recommended)." if configured else
                "Maia-3 is optional; configure its UCI executable in Chess intelligence before starting."
            )
            self.start_button.Enable(configured)
            return
        self.train_selected_button.Enable(profile["games"] >= MIN_GAMES_FOR_STYLE_MODEL)
        if profile["games"] < MIN_GAMES_FOR_STYLE_MODEL:
            self.model_state.SetLabel(
                f"{profile['games']} games; import {MIN_GAMES_FOR_STYLE_MODEL - profile['games']} more to create this bot."
            )
            self.start_button.Disable()
        elif profile["model_trained"]:
            model = self.database.get_player_style_model(profile["name"])
            style = classify_player_style(model or {})
            self.model_state.SetLabel(f"Ready · {style['title']}: {style['summary']}")
            self.start_button.Enable(True)
        else:
            status = "New games imported; update required" if profile["model_stale"] else "Model not created yet"
            self.model_state.SetLabel(f"{profile['games']} games · {status}; create/update the bot to continue.")
            self.start_button.Disable()

    def _train_selected_profile(self, _event):
        profile = self._selected_profile()
        if profile is None:
            return
        if profile["name"] == "__maia3__":
            dialog = ChessIntelligenceDialog(self, self.database)
            dialog.ShowModal()
            dialog.Destroy()
            self._update_selected_profile(None)
            return
        name = profile["name"]
        dialog = OpponentStyleTrainingDialog(self, self.database, player_name=name)
        dialog.ShowModal()
        dialog.Destroy()
        self._profiles = self.database.list_opponent_profiles(1000)
        choices = [self.engine_name, "Maia-3 human-like bot (configure engine first)"] + [
            f"Player model: {item['name']} ({item['games']} games)" if item["model_trained"]
            else f"Player style: {item['name']} ({item['games']} games; needs {MIN_GAMES_FOR_STYLE_MODEL})"
            for item in self._profiles
        ]
        selected_name = self._profile_names[self.opponent_choice.GetSelection()]
        self._profile_names = [None, "__maia3__"] + [item["name"] for item in self._profiles]
        self.opponent_choice.SetItems(choices)
        selected = next((i for i, current in enumerate(self._profile_names)
                         if current and selected_name and current.casefold() == selected_name.casefold()), 0)
        self.opponent_choice.SetSelection(selected)
        self._update_selected_profile(None)

    def get_configuration(self):
        color = chess.WHITE if self.side_choice.GetSelection() == 0 else chess.BLACK
        return (color, int(self.depth.GetValue()), self.clock_enabled.GetValue(),
                int(self.clock_minutes.GetValue()) * 60, int(self.clock_increment.GetValue()),
                self._profile_names[self.opponent_choice.GetSelection()], int(self.style_safety.GetValue()))

    def _confirm_start_game(self):
        self.EndModal(wx.ID_OK)

    def _toggle_clock_fields(self, _event):
        enabled = self.clock_enabled.GetValue()
        self.clock_minutes.Enable(enabled)
        self.clock_increment.Enable(enabled)


class PositionBoardSetupDialog(AccessibleDialog):
    """Paste a legal FEN or one PGN game for the shared analysis board."""

    def __init__(self, parent, database):
        super().__init__(parent, title="Open board editor", size=(780, 560))
        self.database = database
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        help_text = wx.StaticText(panel, label=(
            "Paste a standard-chess FEN or one PGN game. A PGN loads from its starting position through its main line; "
            "you can then continue, undo, annotate, analyze, and save it on the board. The board opens with the side "
            "to move assigned to you and includes Stockfish, AI coach, Maia, and board shortcuts."
        ))
        help_text.SetName("How the shared position board editor works")
        help_text.Wrap(650)
        root.Add(help_text, 0, wx.ALL | wx.EXPAND, 12)
        self.fen = wx.TextCtrl(
            panel,
            value=(database.get_setting("board.editor.last_input", "")
                   or database.get_setting("board.editor.last_fen", chess.STARTING_FEN)
                   or chess.STARTING_FEN),
            style=wx.TE_MULTILINE | wx.TE_WORDWRAP,
        )
        self.fen.SetName("Paste a standard-chess FEN or one PGN game for the board editor")
        self.fen.SetHint("Paste a complete FEN or one PGN game; leave blank for the standard starting position")
        root.Add(wx.StaticText(panel, label="Starting position FEN or PGN game"), 0,
                 wx.LEFT | wx.RIGHT | wx.TOP, 10)
        root.Add(self.fen, 1, wx.ALL | wx.EXPAND, 10)
        self.status = wx.StaticText(panel, label="Paste a FEN or PGN, or leave blank for the standard starting position.")
        self.status.SetName("FEN or PGN validation and import status")
        root.Add(self.status, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)
        buttons = wx.StdDialogButtonSizer()
        start = wx.Button(panel, wx.ID_OK, "Open board editor")
        start.SetName("Validate the FEN and open the shared chess board")
        start.SetDefault()
        start.Bind(wx.EVT_BUTTON, self._accept)
        buttons.AddButton(start)
        cancel = wx.Button(panel, wx.ID_CANCEL, "Cancel")
        buttons.AddButton(cancel)
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        panel.SetSizer(root)
        self.fen.SetFocus()

    def get_position(self):
        """Return the root FEN and main-line SAN moves from the pasted input."""
        raw = self.fen.GetValue().strip()
        if not raw:
            return chess.STARTING_FEN, ()
        if raw.casefold() == "startpos":
            return chess.STARTING_FEN, ()
        try:
            board = chess.Board(raw)
        except (ValueError, TypeError):
            board = None
        if board is not None:
            if not board.is_valid():
                raise ValueError("This FEN is not a legal standard-chess position.")
            return board.fen(), ()

        try:
            games = parse_pgns(raw)
        except (ChessDataError, ValueError, TypeError) as exc:
            raise ValueError("Paste a complete legal standard-chess FEN or one PGN game.") from exc
        if len(games) != 1:
            raise ValueError("Paste one PGN game at a time in the Board Editor.")
        game = games[0]
        if not game.sans and not raw.lstrip().startswith("["):
            raise ValueError("Paste a complete legal standard-chess FEN or one PGN game.")
        variant = (game.headers.get("Variant") or "standard").strip().casefold()
        if variant not in {"standard", "chess"}:
            raise ValueError("The Board Editor currently accepts standard-chess PGNs only.")
        initial_fen = game.positions[0]
        initial_board = chess.Board(initial_fen)
        if not initial_board.is_valid():
            raise ValueError("The PGN starting position is not a legal standard-chess position.")
        self.status.SetLabel(f"PGN ready: {len(game.sans)} main-line move(s). The board will open at its final position.")
        return initial_board.fen(), game.sans

    def get_fen(self):
        """Backward-compatible accessor for callers that need only the root FEN."""
        return self.get_position()[0]

    def _accept(self, _event=None):
        try:
            fen, _moves = self.get_position()
        except ValueError as exc:
            self.status.SetLabel(str(exc))
            return
        self.database.set_setting("board.editor.last_fen", fen)
        self.database.set_setting("board.editor.last_input", self.fen.GetValue().strip())
        self.EndModal(wx.ID_OK)


class PlayStockfishFrame(AccessibleFrame):
    """Non-modal keyboard board for a game against the configured UCI engine."""

    def __init__(self, parent, database, engine_path, *, human_color=chess.WHITE,
                 clock_enabled=False, clock_seconds=300, clock_increment=0, opponent_name=None,
                 style_safety_cp=150, initial_fen=chess.STARTING_FEN,
                 initial_moves_san=(), position_editor=False):
        try:
            display_index = wx.Display.GetFromWindow(parent)
            display_area = wx.Display(display_index).GetClientArea()
            frame_size = (min(920, max(760, display_area.GetWidth() - 64)),
                          min(980, max(820, display_area.GetHeight() - 48)))
        except (AttributeError, RuntimeError, TypeError):
            frame_size = (820, 900)
        self.engine_name = _configured_engine_name(database)
        opponent_title = "Maia-3" if opponent_name == "__maia3__" else opponent_name or self.engine_name
        title = f"Position board editor — {opponent_title}" if position_editor else f"Play against {opponent_title}"
        super().__init__(parent, title=title, size=frame_size)
        self.database = database
        self.engine_path = engine_path
        try:
            self._starting_board = chess.Board(initial_fen)
        except (ValueError, TypeError) as exc:
            raise ValueError("The board editor FEN is invalid.") from exc
        if not self._starting_board.is_valid():
            raise ValueError("The board editor requires a legal standard-chess position with both kings.")
        self.board_state = self._starting_board.copy(stack=True)
        self._initial_moves = []
        try:
            for san in initial_moves_san:
                move = self.board_state.parse_san(san)
                self.board_state.push(move)
                self._initial_moves.append(move)
        except (ValueError, TypeError) as exc:
            raise ValueError("The board editor opening line contains an invalid move.") from exc
        self._position_editor_mode = bool(position_editor)
        self.human_color = human_color
        self.opponent_name = opponent_name
        self._maia_predictor = None
        self.style_safety_cp = max(0, min(1000, int(style_safety_cp)))
        self.moves = list(self._initial_moves)
        self._selected_square = None
        self._thinking = False
        self._engine_cancel = None
        self._analysis_cancel = None
        self._closing = False
        self._voice_listening = False
        self._local_position_analysis_cancel = None
        self._local_position_analysis_fen = None
        self._local_position_eval = None
        self._local_position_candidates = []
        self._clock_enabled = bool(clock_enabled)
        self._clock_initial_seconds = max(60, int(clock_seconds))
        self._clock_increment_seconds = max(0, int(clock_increment))
        self._clock_remaining = {chess.WHITE: float(self._clock_initial_seconds),
                                 chess.BLACK: float(self._clock_initial_seconds)}
        self._clock_running_color = None
        self._clock_last_update = time.monotonic()
        self._clock_expired_color = None
        self._game_view_mode = "board"
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        self._main_view_sizer = root
        self.config_summary = wx.StaticText(panel, label="")
        self.config_summary.SetName(f"Current {self.engine_name} game configuration")
        root.Add(self.config_summary, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)
        clock_controls = wx.BoxSizer(wx.HORIZONTAL)
        self.clock_toggle = wx.CheckBox(panel, label="Clock enabled")
        self.clock_toggle.SetName(f"Turn the {self.engine_name} game clock on or off")
        self.clock_toggle.SetValue(self._clock_enabled)
        self.clock_toggle.Bind(wx.EVT_CHECKBOX, self._toggle_game_clock)
        clock_controls.Add(self.clock_toggle, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 4)
        self.clock_status = wx.StaticText(panel, label="White 05:00   Black 05:00" if self._clock_enabled else "Clock disabled")
        self.clock_status.SetName("Accessible remaining time for White and Black")
        clock_controls.Add(self.clock_status, 1, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 4)
        root.Add(clock_controls, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)
        self.board = ChessBoardPanel(
            panel, announce=self._announce, square_selected=self._select_square,
            shortcut_pressed=self._dispatch_play_shortcut,
        )
        self.board.SetName(f"Board for local {self.engine_name} game. Use arrows to explore squares; Enter selects squares.")
        self.board.set_orientation(self.human_color == chess.BLACK)
        root.Add(self.board, 0, wx.ALIGN_CENTER | wx.ALL, 8)
        self.evaluation_label = wx.StaticText(panel, label=f"{self.engine_name} evaluation: waiting for the first position check")
        self.evaluation_label.SetName(f"Live {self.engine_name} evaluation for the current local-game position")
        root.Add(self.evaluation_label, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 8)
        self.evaluation_bar = EvaluationBar(panel)
        root.Add(self.evaluation_bar, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 4)
        self.evaluation_graph = EvaluationGraph(panel)
        self.evaluation_graph.SetMinSize((-1, 76))
        root.Add(self.evaluation_graph, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        self.status = wx.StaticText(panel, label="Your move. Explore the board with arrows, then press Enter on a source and destination square.")
        self.status.SetName(f"{self.engine_name} game status and spoken move list")
        root.Add(self.status, 0, wx.EXPAND | wx.ALL, 8)
        self.annotation_output = wx.TextCtrl(
            panel, value="No local annotation on this position.",
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP,
        )
        self.annotation_output.SetName("Local board comment and annotation for the current position")
        self.annotation_output.SetMinSize((-1, 42))
        root.Add(self.annotation_output, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        self.commentary_output = wx.TextCtrl(
            panel, value="AI commentary is off.",
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP,
        )
        self.commentary_output.SetName(f"AI move commentary for this {self.engine_name} game")
        self.commentary_output.SetMinSize((-1, 54))
        root.Add(self.commentary_output, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.commentary_toggle = wx.CheckBox(panel, label="AI commentary for each move")
        self.commentary_toggle.SetName(f"Enable or disable AI commentary during this {self.engine_name} game")
        self.commentary_toggle.SetValue(parent._live_commentary_item.IsChecked())
        self.commentary_toggle.Bind(wx.EVT_CHECKBOX, self._toggle_commentary)
        root.Add(self.commentary_toggle, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        self.engine_output = wx.TextCtrl(
            panel, value=f"{self.engine_name} will automatically show evaluation and candidate moves.",
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP,
        )
        self.engine_output.SetName(f"Automatic {self.engine_name} evaluation, candidate moves, and last move classification")
        self.engine_output.SetMinSize((-1, 56))
        root.Add(self.engine_output, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        buttons = wx.WrapSizer(wx.HORIZONTAL)
        self.undo_button = wx.Button(panel, label="Undo last turn")
        self.undo_button.SetName(f"Undo the last {self.engine_name} game turn")
        self.undo_button.Bind(wx.EVT_BUTTON, self._undo)
        buttons.Add(self.undo_button, 0, wx.ALL, 4)
        self.save_button = wx.Button(panel, label="Save game")
        self.save_button.SetName(f"Save this {self.engine_name} game to the library")
        self.save_button.Bind(wx.EVT_BUTTON, self._save_game)
        buttons.Add(self.save_button, 0, wx.ALL, 4)
        shortcut_button = wx.Button(panel, label="Keyboard shortcuts…")
        shortcut_button.SetName("View and configure shared chessboard shortcuts")
        shortcut_button.Bind(wx.EVT_BUTTON, lambda _event: _show_board_shortcuts(self, self.database, self._announce))
        buttons.Add(shortcut_button, 0, wx.ALL, 4)
        command_row = wx.BoxSizer(wx.HORIZONTAL)
        self.command_finder_button = _add_board_command_finder(panel, self, command_row)
        root.Add(command_row, 0, wx.ALIGN_CENTER | wx.LEFT | wx.RIGHT | wx.BOTTOM, 4)
        self.new_button = wx.Button(panel, label="New game")
        self.new_button.SetName(f"Start a new {self.engine_name} game")
        self.new_button.Bind(wx.EVT_BUTTON, self._new_game)
        buttons.Add(self.new_button, 0, wx.ALL, 4)
        if self._position_editor_mode:
            self.load_position_button = wx.Button(panel, label="Load FEN/PGN…")
            self.load_position_button.SetName("Replace this board editor position with a pasted FEN or PGN game")
            self.load_position_button.Bind(wx.EVT_BUTTON, self._load_position_into_editor)
            buttons.Add(self.load_position_button, 0, wx.ALL, 4)
        self.voice_move_button = wx.Button(panel, label="Start voice move")
        self.voice_move_button.SetName("Start and stop push-to-talk voice move input for this local game")
        self.voice_move_button.SetToolTip("Click to listen, say a legal move, then click again to submit it. Ctrl+Alt+Shift+V also works as hold-to-talk.")
        self.voice_move_button.Bind(wx.EVT_BUTTON, self._toggle_voice_move_listening)
        buttons.Add(self.voice_move_button, 0, wx.ALL, 4)
        close_button = wx.Button(panel, wx.ID_CLOSE, "Close")
        close_button.Bind(wx.EVT_BUTTON, self._close)
        buttons.Add(close_button, 0, wx.ALL, 4)
        root.Add(buttons, 0, wx.ALIGN_CENTER | wx.ALL, 4)
        analysis_buttons = wx.BoxSizer(wx.HORIZONTAL)
        for label, name, action in (
            ("Analyze position", "Analyze current position", "analysis"),
            ("Best move", "Announce the current best move", "best"),
            ("Play best move", f"Play {self.engine_name}'s best move on this local board", "best_play"),
            ("Evaluation", "Announce evaluation from both sides", "evaluation"),
            ("Candidates", f"Announce {self.engine_name} candidate lines", "candidates"),
        ):
            button = wx.Button(panel, label=label)
            button.SetName(name)
            button.Bind(wx.EVT_BUTTON, lambda _event, selected=action: self._request_play_analysis(selected))
            analysis_buttons.Add(button, 0, wx.ALL, 3)
        root.Add(analysis_buttons, 0, wx.ALIGN_CENTER | wx.ALL, 2)
        self._action_view_sizers = (buttons, analysis_buttons, command_row)
        panel.SetSizer(root)
        self._clock_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._on_clock_timer, self._clock_timer)
        self._thinking_flash_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._toggle_thinking_flash, self._thinking_flash_timer)
        self._announced_thinking_move = None
        self.Bind(wx.EVT_CLOSE, self._mark_closing)
        self.Bind(wx.EVT_CHAR_HOOK, self._on_key)
        self._set_game_view("board", announce=False)
        self.board.squares[chess.E4].SetFocus()
        self._new_game(None)

    def _announce(self, text):
        parent = self.GetParent()
        announce = getattr(parent, "announce_to_screen_reader", None)
        if callable(announce):
            announce(text)

    def _set_game_view(self, view, *, announce=True):
        """Switch the local game/editor between the board and its action workspace."""
        if view not in {"board", "actions"} or self._closing or self.IsBeingDeleted():
            return
        show_actions = view == "actions"
        self._game_view_mode = view
        sizer = self._main_view_sizer
        sizer.Show(self.board, not show_actions)
        sizer.Show(self.evaluation_label, not show_actions)
        sizer.Show(self.evaluation_bar, not show_actions)
        sizer.Show(self.evaluation_graph, show_actions)
        for control in (self.annotation_output, self.commentary_output,
                        self.commentary_toggle, self.engine_output):
            sizer.Show(control, show_actions)
        for action_sizer in self._action_view_sizers:
            sizer.Show(action_sizer, show_actions)
        sizer.Layout()
        self.Layout()
        if show_actions:
            target = self.command_finder_button if self.command_finder_button.IsShown() else self.save_button
            target.SetFocus()
            message = "Actions view. Use Tab or the command palette to reach game actions. Press Control plus Up for the board."
        else:
            self.board.squares[self.board._cursor_square].SetFocus()
            message = "Board view. Press Control plus Down for actions."
        if announce:
            self._announce(message)

    def _toggle_voice_move_listening(self, _event=None):
        """Button-operated push-to-talk for keyboard and mouse users."""
        if self._voice_listening:
            self._voice_release_event.set()
            self.voice_move_button.SetLabel("Processing voice move…")
            self.voice_move_button.Disable()
            self._announce("Voice capture stopped. Checking the move.")
            return
        self.start_voice_move(until_key_release=False)

    def start_voice_move(self, *, until_key_release=True, release_key_code=None):
        """Listen for a legal move; the global shortcut stops on key release."""
        if self._voice_listening:
            self._voice_release_event.set()
            self._announce("Voice capture stopped. Checking the move.")
            return
        if (self._thinking or self.board_state.turn != self.human_color
                or self.board_state.is_game_over(claim_draw=True)):
            self._announce(f"Voice move input is unavailable while {self.engine_name} is moving or the game has ended.")
            return
        try:
            from .accessibility import bundled_voice_asset
            if not bundled_voice_asset("vosk-model-small-en-us-0.15", directory=True).is_dir():
                raise RuntimeError("Offline voice recognition is not installed in the app package.")
        except Exception as exc:
            self._announce(str(exc))
            return
        self._voice_listening = True
        self.voice_move_button.SetLabel("Stop voice input")
        self.voice_move_button.Enable()
        starting_fen = self.board_state.fen()
        released = threading.Event()
        self._voice_release_event = released
        ready = threading.Event()
        self._announce("Opening the microphone. Wait for the listening cue, then say a move.")
        if release_key_code is None:
            try:
                release_key_code = self.GetParent()._windows_hotkey_parts(
                    self.database.get_setting("keyboard.global.voice_move", WINDOWS_SHORTCUT_DEFAULTS["voice_move"])
                )[1]
            except Exception:
                release_key_code = ord("V")

        def work():
            try:
                from .voice_moves import recognize_move, resolve_spoken_move
                board = chess.Board(starting_fen)
                spoken = recognize_move(board, released, on_ready=lambda: (
                    ready.set(), wx.CallAfter(self._announce, "Listening. Say source and destination, for example e two to e four.")
                ))
                move = resolve_spoken_move(board, spoken)
                result = (spoken, move, None)
            except Exception as exc:
                released.set()
                ready.set()
                result = ("", None, str(exc))
            wx.CallAfter(self._finish_voice_move, starting_fen, result)

        def wait_for_release():
            import ctypes
            user32 = ctypes.windll.user32
            virtual_key = release_key_code & 0xFF
            # Wait for the listening cue, then stop if the user released the
            # key while the audio device was opening. Otherwise an early
            # release could leave this worker waiting for a second key-down.
            while not released.is_set() and not ready.wait(0.025):
                pass
            if released.is_set():
                return
            if not (user32.GetAsyncKeyState(virtual_key) & 0x8000):
                released.set()
                return
            while not released.is_set():
                if not (user32.GetAsyncKeyState(virtual_key) & 0x8000):
                    released.set()
                    break
                released.wait(0.025)

        threading.Thread(target=work, name="voice-move-recognition", daemon=True).start()
        if until_key_release:
            threading.Thread(target=wait_for_release, name="voice-move-key-release", daemon=True).start()

    def _finish_voice_move(self, starting_fen, result):
        self._voice_listening = False
        if self._closing or self.IsBeingDeleted():
            return
        if hasattr(self, "voice_move_button"):
            self.voice_move_button.SetLabel("Start voice move")
            self.voice_move_button.Enable()
        if self._clock_expired_color is not None or self.board_state.fen() != starting_fen:
            return
        spoken, move, error = result
        if error:
            self._announce(f"Voice move failed: {error}")
            return
        current_board = chess.Board(starting_fen)
        if not isinstance(move, chess.Move) or move not in current_board.legal_moves:
            self._announce(f"I heard {spoken or 'no move'}, but could not match it to a legal move. Try saying e two to e four.")
            return
        if not self._finish_clock_move(self.board_state.turn):
            return
        if self._local_position_analysis_cancel is not None:
            self._local_position_analysis_cancel.set()
        self._selected_square = None
        san = current_board.san(move)
        self.board_state.push(move)
        self.moves.append(move)
        self.board._cursor_square = move.to_square
        self._refresh(f"Voice move confirmed: {_spoken_move(self.database, san)}.")
        self.board.squares[move.to_square].SetFocus()
        self._start_clock_for_turn()
        if self.board_state.is_game_over(claim_draw=True):
            self._queue_ai_commentary_for_local_move(san)
            self._announce("Game over. " + self.board_state.result(claim_draw=True))
        else:
            cached = self._local_position_eval
            before_score = cached[1] if cached and cached[0] == starting_fen else None
            self._pending_move_commentary = (san, self.board_state.fen(), before_score)
            self.commentary_output.ChangeValue(f"{self.engine_name} is analyzing the position before AI commentary.")
            self._request_engine_move()

    def _refresh(self, message):
        self._selected_square = None
        last_move = self.board_state.peek() if self.board_state.move_stack else None
        self.board.set_position(self.board_state.fen(), last_move)
        annotation = _read_board_annotation(self.database, _local_annotation_key(self.board_state.fen()))
        if annotation:
            arrows = ([(chess.parse_square(annotation["arrow_from"]),
                        chess.parse_square(annotation["arrow_to"]), annotation.get("color", "green"))]
                      if annotation.get("arrow_from") and annotation.get("arrow_to") else [])
            squares = ([(chess.parse_square(annotation["mark_square"]), annotation.get("color", "green"))]
                       if annotation.get("mark_square") else [])
            self.board.set_annotation_marks(arrows, squares)
            self.annotation_output.ChangeValue(_describe_local_annotation(annotation) or "Board marks are shown for this position.")
            if annotation.get("comment"):
                message += " Current position annotation: " + annotation["comment"]
        else:
            self.board.set_annotation_marks([], [])
            self.annotation_output.ChangeValue("No local annotation on this position.")
        san_moves = []
        replay = self._starting_board.copy(stack=False)
        for move in self.moves:
            san_moves.append(replay.san(move))
            replay.push(move)
        self.status.SetLabel(f"{message} Moves: {' '.join(san_moves) if san_moves else 'none'}")
        self._refresh_clock_label()
        self._announce(message)
        _maybe_auto_board_maia(self)

    @staticmethod
    def _clock_text(seconds):
        remaining = max(0, int(seconds + 0.999))
        minutes, seconds = divmod(remaining, 60)
        return f"{minutes}:{seconds:02d}"

    def _refresh_clock_label(self):
        if not self._clock_enabled:
            self.clock_status.SetLabel("Clock disabled")
            return
        white = self._clock_text(self._clock_remaining[chess.WHITE])
        black = self._clock_text(self._clock_remaining[chess.BLACK])
        self.clock_status.SetLabel(f"White {white}   Black {black}")

    def _start_clock_for_turn(self):
        if (not self._clock_enabled or self._clock_expired_color is not None
                or self.board_state.is_game_over(claim_draw=True)):
            self._clock_running_color = None
            self._clock_timer.Stop()
            self._refresh_clock_label()
            return
        self._clock_running_color = self.board_state.turn
        self._clock_last_update = time.monotonic()
        self._clock_timer.Start(250)
        self._refresh_clock_label()

    def _advance_clock(self):
        if self._clock_expired_color is not None:
            return False
        color = self._clock_running_color
        if not self._clock_enabled or color is None:
            return True
        now = time.monotonic()
        elapsed = max(0.0, now - self._clock_last_update)
        self._clock_last_update = now
        self._clock_remaining[color] = max(0.0, self._clock_remaining[color] - elapsed)
        if self._clock_remaining[color] <= 0:
            self._clock_expired_color = color
            self._clock_running_color = None
            self._clock_timer.Stop()
            if self._engine_cancel is not None:
                self._engine_cancel.set()
            if getattr(self, "_voice_release_event", None) is not None:
                self._voice_release_event.set()
            self.board.Disable()
            loser = "White" if color == chess.WHITE else "Black"
            winner = "Black" if color == chess.WHITE else "White"
            self._refresh_clock_label()
            self.status.SetLabel(f"{loser} ran out of time. {winner} wins on time.")
            self._announce(self.status.GetLabel())
            return False
        self._refresh_clock_label()
        return True

    def _finish_clock_move(self, color):
        if not self._advance_clock():
            return False
        if self._clock_enabled:
            self._clock_remaining[color] += self._clock_increment_seconds
            self._clock_running_color = None
            self._clock_timer.Stop()
            self._refresh_clock_label()
        return True

    def _on_clock_timer(self, _event):
        self._advance_clock()

    def _toggle_game_clock(self, _event):
        self._clock_enabled = self.clock_toggle.GetValue()
        self.database.set_setting("engine.clock_enabled", str(self._clock_enabled).lower())
        if self._clock_enabled:
            self._clock_remaining = {
                chess.WHITE: float(self._clock_initial_seconds),
                chess.BLACK: float(self._clock_initial_seconds),
            }
            self._clock_expired_color = None
            self._start_clock_for_turn()
            self._announce(
                f"Game clock enabled: {self._clock_initial_seconds // 60} minutes per side, "
                f"{self._clock_increment_seconds} second increment."
            )
        else:
            self._advance_clock()
            self._clock_running_color = None
            self._clock_timer.Stop()
            self._refresh_clock_label()
            self._announce("Game clock disabled.")

    def _toggle_commentary(self, _event):
        parent = self.GetParent()
        enabled = self.commentary_toggle.GetValue()
        parent._live_commentary_item.Check(enabled)
        parent._toggle_live_commentary(None)

    def _toggle_commentary_shortcut(self):
        self.commentary_toggle.SetValue(not self.commentary_toggle.GetValue())
        self._toggle_commentary(None)

    def _game_configuration(self):
        color = "White" if self.human_color == chess.WHITE else "Black"
        try:
            depth = int(self.database.get_setting("engine.play_depth", "12"))
            threads = int(self.database.get_setting("engine.threads", "1"))
            hash_mb = int(self.database.get_setting("engine.hash_mb", "128"))
        except ValueError:
            return f"You play {color}. Analysis engine settings need correction in Settings → Settings center → Engine & analysis tab."
        clock = (f" Game clock: {self._clock_initial_seconds // 60} minutes per side, "
                 f"{self._clock_increment_seconds} second increment."
                 if self._clock_enabled else " Game clock disabled.")
        return f"You play {color}. {self.engine_name} search: depth {depth}, {threads} thread(s), {hash_mb} MB hash.{clock}"

    def _new_game(self, _event):
        if self._thinking:
            message = f"{self.engine_name} is thinking; the current game will continue."
            self.status.SetLabel(message)
            self._announce(message)
            return
        self.config_summary.SetLabel(self._game_configuration())
        self.board_state = self._starting_board.copy(stack=True)
        for move in self._initial_moves:
            self.board_state.push(move)
        self.board.set_orientation(self.human_color == chess.BLACK)
        self.moves = list(self._initial_moves)
        self.evaluation_graph.set_reviews([])
        self.evaluation_bar.set_score(None)
        self.evaluation_label.SetLabel(f"{self.engine_name} evaluation: checking the starting position")
        self._local_position_eval = None
        self._local_position_candidates = []
        if self._local_position_analysis_cancel is not None:
            self._local_position_analysis_cancel.set()
        self._clock_expired_color = None
        self._clock_remaining = {
            chess.WHITE: float(self._clock_initial_seconds),
            chess.BLACK: float(self._clock_initial_seconds),
        }
        self._start_clock_for_turn()
        self._refresh("New game. You are " + ("White." if self.human_color else "Black."))
        if self.board_state.turn != self.human_color:
            self._request_engine_move()
        else:
            self._start_local_position_analysis()

    def _load_position_into_editor(self, _event=None):
        if not self._position_editor_mode:
            self._announce("Load FEN or PGN is available in the position Board Editor.")
            return
        if self._thinking:
            self._announce(f"Wait until {self.engine_name} finishes before replacing the board position.")
            return
        if self._voice_listening:
            self._announce("Stop voice input before replacing the board position.")
            return
        dialog = PositionBoardSetupDialog(self, self.database)
        try:
            if dialog.ShowModal() != wx.ID_OK:
                return
            initial_fen, initial_moves_san = dialog.get_position()
        except (ValueError, TypeError) as exc:
            self._announce(str(exc))
            return
        finally:
            dialog.Destroy()
        if self.moves or self.board_state.fen() != self._starting_board.fen():
            answer = wx.MessageBox(
                "Replace this board position and its current line? Unsaved moves will be lost.",
                "Replace Board Editor position", wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION, self,
            )
            if answer != wx.YES:
                return
        try:
            starting_board = chess.Board(initial_fen)
            imported_moves = []
            for san in initial_moves_san:
                move = starting_board.parse_san(san)
                imported_moves.append(move)
                starting_board.push(move)
        except (ValueError, TypeError) as exc:
            self._announce(f"The pasted PGN line could not be loaded: {exc}")
            return
        self._starting_board = chess.Board(initial_fen)
        self._initial_moves = imported_moves
        self.human_color = starting_board.turn
        self.board.set_orientation(self.human_color == chess.BLACK)
        self._new_game(None)

    def _start_local_position_analysis(self, *, before_score=None, last_san=None,
                                       mover_color=None, commentary_move=None):
        if self._closing or self.board_state.is_game_over(claim_draw=True):
            return
        fen = self.board_state.fen()
        if self._local_position_analysis_cancel is not None:
            self._local_position_analysis_cancel.set()
        cancel = threading.Event()
        self._local_position_analysis_cancel = cancel
        self._local_position_analysis_fen = fen
        self.engine_output.ChangeValue(f"{self.engine_name} is checking this position.")
        engine_path = self.engine_path
        try:
            seconds = float(self.database.get_setting("engine.auto_analysis_seconds", "0.75"))
            multipv = min(3, max(1, int(self.database.get_setting("engine.multipv", "3"))))
            threads = max(1, int(self.database.get_setting("engine.threads", "1")))
            hash_mb = max(16, int(self.database.get_setting("engine.hash_mb", "128")))
            if not 0.1 <= seconds <= 10:
                raise ValueError("Automatic analysis time must be between 0.1 and 10 seconds.")
        except ValueError as exc:
            self.engine_output.ChangeValue(f"Automatic engine analysis settings are invalid: {exc}")
            return

        def work():
            try:
                with _configured_analysis_engine(self.database, engine_path, threads=threads, hash_mb=hash_mb,
                                                 options=_configured_engine_options(self.database)) as engine:
                    candidates = engine.analyse(
                        fen, depth=None, time_limit=seconds, multipv=multipv,
                        perspective=chess.WHITE, cancel=cancel,
                    )
                result = (candidates, None)
            except Exception as exc:
                log.exception("Automatic %s game-position analysis failed", self.engine_name)
                result = ([], str(exc))
            wx.CallAfter(self._finish_local_position_analysis, fen, cancel, result,
                         before_score, last_san, mover_color, commentary_move)

        threading.Thread(target=work, name="automatic-stockfish-game-position", daemon=True).start()

    def _finish_local_position_analysis(self, fen, cancel, result, before_score,
                                        last_san, mover_color, commentary_move):
        if self._closing or self.IsBeingDeleted() or cancel.is_set() or self.board_state.fen() != fen:
            return
        if self._local_position_analysis_cancel is cancel:
            self._local_position_analysis_cancel = None
        candidates, error = result
        if error or not candidates:
            self.engine_output.ChangeValue(f"Automatic {self.engine_name} analysis failed: {error or 'no candidates returned.'}")
            self.evaluation_label.SetLabel(f"{self.engine_name} evaluation unavailable for this position")
            return
        self._local_position_eval = (fen, candidates[0].score_cp)
        self._local_position_candidates = candidates
        if candidates[0].score_cp is not None:
            self.evaluation_graph.set_position_score(len(self.moves), candidates[0].score_cp)
            self.evaluation_bar.set_score(candidates[0].score_cp)
            wdl_text = (f" · White win/draw/Black win estimate: {candidates[0].win_percent}/"
                        f"{candidates[0].draw_percent}/{candidates[0].loss_percent}%"
                        if candidates[0].win_percent is not None else "")
            self.evaluation_label.SetLabel(
                f"{self.engine_name} evaluation · White perspective: "
                + _spoken_evaluation(candidates[0].score_cp / 100) + wdl_text
            )
        else:
            self.evaluation_bar.set_score(None)
            self.evaluation_label.SetLabel(f"{self.engine_name} evaluation: mate {candidates[0].mate}")
        parts = []
        for candidate in candidates[:3]:
            score = (f"mate {candidate.mate}" if candidate.mate is not None
                     else _spoken_evaluation(candidate.score_cp / 100)
                     if candidate.score_cp is not None else "unavailable")
            parts.append(f"{_spoken_move(self.database, candidate.san)} {score}")
        summary = f"White {_spoken_evaluation(candidates[0].score_cp / 100) if candidates[0].score_cp is not None else candidates[0].score}; "
        summary += f"Black {_spoken_evaluation(-candidates[0].score_cp / 100) if candidates[0].score_cp is not None else 'unavailable'}. "
        if candidates[0].win_percent is not None:
            summary += (f"Estimated White win/draw/Black win: {candidates[0].win_percent}/"
                        f"{candidates[0].draw_percent}/{candidates[0].loss_percent} percent. ")
        summary += "Candidates: " + "; ".join(parts)
        if before_score is not None and candidates[0].score_cp is not None and mover_color is not None:
            loss = max(0, before_score - candidates[0].score_cp) if mover_color == chess.WHITE else max(0, candidates[0].score_cp - before_score)
            try:
                inaccuracy = int(self.database.get_setting("analysis.inaccuracy_cp", "50"))
                mistake = int(self.database.get_setting("analysis.mistake_cp", "100"))
                blunder = int(self.database.get_setting("analysis.blunder_cp", "300"))
            except ValueError:
                inaccuracy, mistake, blunder = 50, 100, 300
            quality = "blunder" if loss >= blunder else "mistake" if loss >= mistake else "inaccuracy" if loss >= inaccuracy else "good"
            summary = f"{('White' if mover_color else 'Black')} {last_san}: {quality}. " + summary
        self.engine_output.ChangeValue(summary)
        self._announce(summary)
        if commentary_move:
            engine_summary = _stockfish_context(candidates, fen, depth=candidates[0].depth, perspective="White")
            self._queue_ai_commentary_for_local_move(
                commentary_move, engine_summary=engine_summary, position_fen=fen
            )

    def _select_square(self, square, description):
        if self._thinking or self._clock_expired_color is not None or self.board_state.is_game_over(claim_draw=True):
            self._announce(f"The game is over or {self.engine_name} is moving.")
            return
        if self.board_state.turn != self.human_color:
            self._announce(f"Wait for {self.engine_name} to move.")
            return
        piece = self.board_state.piece_at(square)
        if self._selected_square is None:
            if piece is None or piece.color != self.human_color:
                self._announce("No movable piece on this square.")
                return
            self._selected_square = square
            return
        candidates = [move for move in self.board_state.legal_moves
                      if move.from_square == self._selected_square and move.to_square == square]
        if not candidates:
            if piece is not None and piece.color == self.human_color:
                self._selected_square = square
            else:
                self._announce("Illegal destination. Selection cleared.")
                self._selected_square = None
            return
        move = next((candidate for candidate in candidates if candidate.promotion == chess.QUEEN), candidates[0])
        if not self._finish_clock_move(self.board_state.turn):
            return
        if self._local_position_analysis_cancel is not None:
            self._local_position_analysis_cancel.set()
        san = self.board_state.san(move)
        before_fen = self.board_state.fen()
        cached = self._local_position_eval
        before_score = cached[1] if cached and cached[0] == before_fen else None
        spoken_move = _spoken_move(self.database, san)
        self.board_state.push(move)
        self.moves.append(move)
        self.board._cursor_square = move.to_square
        self._refresh(f"You played {spoken_move}.")
        self.board.squares[move.to_square].SetFocus()
        self._start_clock_for_turn()
        if self.board_state.is_game_over(claim_draw=True):
            self._queue_ai_commentary_for_local_move(san)
            self._announce("Game over. " + self.board_state.result(claim_draw=True))
        else:
            self._pending_move_commentary = (san, self.board_state.fen(), before_score)
            self.commentary_output.ChangeValue(f"{self.engine_name} is analyzing the position before AI commentary.")
            self._request_engine_move()

    def _request_engine_move(self):
        if self._closing or self._clock_expired_color is not None or self.board_state.is_game_over(claim_draw=True):
            return
        self._thinking = True
        if self.opponent_name == "__maia3__":
            self.status.SetLabel(f"Maia-3 is predicting a human-like move; {self.engine_name} will check the safety window…")
        elif self.opponent_name:
            self.status.SetLabel(f"Player model for {self.opponent_name} is checking candidate moves…")
        else:
            self.status.SetLabel(f"{self.engine_name} is thinking…")
        self._announced_thinking_move = None
        self.board.clear_engine_hint()
        self.board.Disable()
        fen = self.board_state.fen()
        position_board = self.board_state.copy(stack=True)
        engine_path = self.engine_path
        cancel = threading.Event()
        self._engine_cancel = cancel
        try:
            depth = int(self.database.get_setting("engine.play_depth", "12"))
            threads = int(self.database.get_setting("engine.threads", "1"))
            hash_mb = int(self.database.get_setting("engine.hash_mb", "128"))
        except ValueError as exc:
            self._thinking = False
            self.board.Enable()
            self.status.SetLabel(f"Invalid {self.engine_name} settings: {exc}")
            self._announce(f"Invalid {self.engine_name} settings: {exc}")
            return

        def work():
            try:
                board = position_board
                bot_color = "black" if self.human_color == chess.WHITE else "white"
                if self.opponent_name == "__maia3__":
                    maia_path = _maia3_executable(self.database)
                    maia_model = self.database.get_setting("ml.maia3.model", "maia3-5m") or "maia3-5m"
                    maia_elo = int(self.database.get_setting("ml.maia3.elo", "1500"))
                    if self._maia_predictor is None:
                        self._maia_predictor = Maia3Predictor(maia_path, model=maia_model, elo=maia_elo)
                    predictions = self._maia_predictor.predict(board, count=5)
                    root_moves = [board.parse_san(item["san"]) for item in predictions]
                    if not root_moves:
                        raise RuntimeError("Maia-3 returned no legal move predictions.")
                    with _configured_analysis_engine(self.database, engine_path, threads=threads, hash_mb=hash_mb,
                                                     options=_configured_engine_options(self.database)) as engine:
                        baseline = engine.analyse(
                            fen, depth=depth, multipv=1, cancel=cancel,
                            progress=lambda candidates: wx.CallAfter(
                                self._show_thinking_line, fen, candidates[0]
                            ) if candidates else None,
                        )
                        result = engine.analyse(
                            fen, depth=depth, multipv=len(root_moves), root_moves=root_moves,
                            cancel=cancel,
                            progress=lambda candidates: wx.CallAfter(
                                self._show_thinking_line, fen, candidates[0]
                            ) if candidates else None,
                        )
                    perspective = board.turn
                    scores = {}
                    for candidate in result:
                        if candidate.mate is not None:
                            mate = candidate.mate if perspective == chess.WHITE else -candidate.mate
                            scores[candidate.san] = (100_000 - abs(mate)) if mate > 0 else (-100_000 + abs(mate))
                        elif candidate.score_cp is not None:
                            scores[candidate.san] = candidate.score_cp if perspective == chess.WHITE else -candidate.score_cp
                    best_score = None
                    if baseline:
                        top = baseline[0]
                        if top.mate is not None:
                            mate = top.mate if perspective == chess.WHITE else -top.mate
                            best_score = (100_000 - abs(mate)) if mate > 0 else (-100_000 + abs(mate))
                        elif top.score_cp is not None:
                            best_score = top.score_cp if perspective == chess.WHITE else -top.score_cp
                    safe = ({san for san, score in scores.items()
                             if best_score - score <= self.style_safety_cp}
                            if best_score is not None else set())
                    selected_prediction = next((item for item in predictions if item["san"] in safe), None)
                    if selected_prediction:
                        selected_move = board.parse_san(selected_prediction["san"])
                        style_choice = {"kind": "maia3", "prediction_rank": int(selected_prediction["rank"]),
                                        "candidate_count": len(result), "elo": maia_elo}
                    elif baseline:
                        selected_move = board.parse_san(baseline[0].san)
                        style_choice = {"kind": "maia3_safety_fallback", "candidate_count": len(result),
                                        "elo": maia_elo}
                    else:
                        selected_move, style_choice = None, None
                    payload = (selected_move.uci() if selected_move else None, baseline + result, None, style_choice)
                    wx.CallAfter(self._show_maia_status, maia_model, maia_elo)
                    wx.CallAfter(self._finish_engine_move, payload)
                    return
                style_model = self.database.get_player_style_model(self.opponent_name) if self.opponent_name else None
                if style_model:
                    with _configured_analysis_engine(self.database, engine_path, threads=threads, hash_mb=hash_mb,
                                                     options=_configured_engine_options(self.database)) as engine:
                        result = engine.analyse(
                            fen, depth=depth, multipv=5, cancel=cancel,
                            progress=lambda candidates: wx.CallAfter(
                                self._show_thinking_line, fen, candidates[0]
                            ) if candidates else None,
                        )
                    perspective = chess.WHITE if bot_color == "white" else chess.BLACK
                    scores = {}
                    for candidate in result:
                        if candidate.mate is not None:
                            mate = candidate.mate if perspective == chess.WHITE else -candidate.mate
                            scores[candidate.san] = (100_000 - abs(mate)) if mate > 0 else (-100_000 + abs(mate))
                        elif candidate.score_cp is not None:
                            scores[candidate.san] = candidate.score_cp if perspective == chess.WHITE else -candidate.score_cp
                    selected_san = choose_style_candidate(
                        style_model, fen, [candidate.san for candidate in result],
                        mover_color=perspective, engine_scores=scores,
                        safety_cp=self.style_safety_cp,
                    )
                    selected = board.parse_san(selected_san) if selected_san else result[0] if result else None
                    if selected is not None:
                        selected_san = selected.san if hasattr(selected, "san") else board.san(selected)
                        selected_move = board.parse_san(selected_san)
                        style_choice = {"kind": "trained", "positions": int(style_model.get("positions", 0)),
                                        "candidate_count": len(result)}
                    else:
                        selected_move, style_choice = None, None
                    payload = (selected_move.uci() if selected_move else None, result, None, style_choice)
                else:
                    profile_choice = (self.database.opponent_style_move(
                        self.opponent_name, fen, bot_color
                    ) if self.opponent_name else None)
                    if profile_choice:
                        try:
                            historical_move = board.parse_san(profile_choice["san"])
                        except ValueError:
                            profile_choice = None
                    if profile_choice:
                        style_choice = {"kind": "frequency", **profile_choice}
                        payload = (historical_move.uci(), None, None, style_choice)
                    else:
                        with _configured_analysis_engine(self.database, engine_path, threads=threads, hash_mb=hash_mb,
                                                         options=_configured_engine_options(self.database)) as engine:
                            result = engine.analyse(
                                fen, depth=depth, multipv=1, cancel=cancel,
                                progress=lambda candidates: wx.CallAfter(
                                    self._show_thinking_line, fen, candidates[0]
                                ) if candidates else None,
                            )
                        move = board.parse_san(result[0].san).uci() if result else None
                        payload = (move, result, None, None)
            except Exception as exc:
                log.exception("%s game move failed", self.engine_name)
                payload = (None, None, str(exc))
            wx.CallAfter(self._finish_engine_move, payload)

        threading.Thread(target=work, name="stockfish-game-move", daemon=True).start()

    def _show_thinking_line(self, fen, candidate):
        if (self._closing or not self._thinking or self.board_state.fen() != fen
                or self.IsBeingDeleted()):
            return
        board = chess.Board(fen)
        try:
            move = board.parse_san(candidate.san)
        except ValueError:
            return
        line = _spoken_line(self.database, candidate.pv) or _spoken_move(self.database, candidate.san)
        self.board.set_engine_hint(move, line)
        depth = candidate.depth or "searching"
        self.status.SetLabel(
            f"{self.engine_name} thinking at depth {depth}. Arrow flashes from "
            f"{chess.square_name(move.from_square)} to {chess.square_name(move.to_square)}. Line: {line}"
        )
        if candidate.san != self._announced_thinking_move:
            self._announced_thinking_move = candidate.san
            self._announce(
                f"{self.engine_name} is considering {_spoken_move(self.database, candidate.san)}. The board arrow shows "
                f"{chess.square_name(move.from_square)} to {chess.square_name(move.to_square)}. {line}"
            )
        if not self._thinking_flash_timer.IsRunning():
            self._thinking_flash_timer.Start(300)

    def _show_maia_status(self, model, elo):
        if self._closing or self.IsBeingDeleted():
            return
        self.status.SetLabel(f"Maia-3 human-move model ({model}, rating {elo}) ranked the move; {self.engine_name} checked candidate safety.")

    def _toggle_thinking_flash(self, _event):
        self.board.toggle_engine_hint_flash()

    def _finish_engine_move(self, payload):
        if self._closing or self.IsBeingDeleted():
            return
        self._thinking = False
        self._engine_cancel = None
        self._thinking_flash_timer.Stop()
        self.board.clear_engine_hint()
        self.board.Enable()
        if self._clock_expired_color is not None:
            self.board.Disable()
            return
        move_uci, _last_candidate, error, *metadata = payload
        style_choice = metadata[0] if metadata else None
        candidates = (_last_candidate if isinstance(_last_candidate, (list, tuple))
                      else [_last_candidate] if _last_candidate is not None else [])
        pending = getattr(self, "_pending_move_commentary", None)
        if pending and pending[1] == self.board_state.fen():
            self._pending_move_commentary = None
            summary = (_stockfish_context(candidates, pending[1],
                                          depth=getattr(candidates[0], "depth", None),
                                          perspective="White")
                       if candidates and not error else None)
            self._queue_ai_commentary_for_local_move(pending[0], engine_summary=summary,
                                                     position_fen=pending[1])
            if candidates and candidates[0].score_cp is not None and pending[2] is not None:
                loss = (max(0, pending[2] - candidates[0].score_cp) if self.human_color == chess.WHITE
                        else max(0, candidates[0].score_cp - pending[2]))
                try:
                    inaccuracy = int(self.database.get_setting("analysis.inaccuracy_cp", "50"))
                    mistake = int(self.database.get_setting("analysis.mistake_cp", "100"))
                    blunder = int(self.database.get_setting("analysis.blunder_cp", "300"))
                except ValueError:
                    inaccuracy, mistake, blunder = 50, 100, 300
                quality = ("blunder" if loss >= blunder else "mistake" if loss >= mistake
                           else "inaccuracy" if loss >= inaccuracy else "good")
                self.engine_output.ChangeValue(f"Your move {pending[0]}: {quality}. Evaluation change {loss / 100:.2f}.")
                self._announce(f"Your move {pending[0]}: {quality}. Evaluation loss {loss / 100:.2f}.")
        if error:
            _play_ui_sound("Error")
            self._announce(f"{self.engine_name} move failed: {error}")
            return
        if not move_uci:
            _play_ui_sound("Error")
            self._announce(f"{self.engine_name} did not return a legal move.")
            return
        move = chess.Move.from_uci(move_uci)
        if move not in self.board_state.legal_moves:
            _play_ui_sound("Error")
            self._announce(f"{self.engine_name} returned an illegal move; the position was not changed.")
            return
        if not self._finish_clock_move(self.board_state.turn):
            return
        san = self.board_state.san(move)
        mover_color = self.board_state.turn
        before_score = candidates[0].score_cp if candidates else None
        spoken_move = _spoken_move(self.database, san)
        self.board_state.push(move)
        self.moves.append(move)
        self.board._cursor_square = move.to_square
        source = ("Maia-3 human-like bot" if style_choice and style_choice.get("kind", "").startswith("maia3")
                  else f"{self.opponent_name} style bot" if style_choice else self.engine_name)
        self._refresh(f"{source} played {spoken_move}.")
        self.board.squares[move.to_square].SetFocus()
        self._start_clock_for_turn()
        if style_choice and style_choice.get("kind") == "trained":
            self._announce(
                f"{self.opponent_name} style model chose {_spoken_move(self.database, san)} among "
                f"{style_choice['candidate_count']} {self.engine_name} candidates, using preferences trained on "
                f"{style_choice['positions']} positions."
            )
        elif style_choice and style_choice.get("kind") == "maia3":
            self._announce(
                f"Maia-3 predicted {_spoken_move(self.database, san)} as its number {style_choice['prediction_rank']} "
                f"human-like choice for rating {style_choice['elo']}; {self.engine_name} kept it inside the safety window."
            )
        elif style_choice and style_choice.get("kind") == "maia3_safety_fallback":
            self._announce(
                f"Maia-3's predicted moves were outside the configured safety window. "
                f"{self.engine_name} chose {_spoken_move(self.database, san)} instead."
            )
        elif style_choice:
            self._announce(
                f"{self.opponent_name} profile played {_spoken_move(self.database, san)} from "
                f"{style_choice['frequency']} matching historical moves across {style_choice['games']} games. "
                "Train a generalized model from Play and Analyze menu for style choices in new positions."
            )
        if self.board_state.is_game_over(claim_draw=True):
            self._queue_ai_commentary_for_local_move(san)
            self._announce("Game over. " + self.board_state.result(claim_draw=True))
        else:
            self._start_local_position_analysis(
                before_score=before_score, last_san=san, mover_color=mover_color,
                commentary_move=san,
            )

    def _undo(self, _event):
        if self._thinking:
            self._announce(f"Wait until {self.engine_name} finishes before undoing.")
            return
        if not self.moves:
            self._announce("There are no moves to undo.")
            return
        count = 1 if self.board_state.turn != self.human_color else min(2, len(self.moves))
        for _ in range(count):
            self.board_state.pop()
            self.moves.pop()
        self.evaluation_graph.truncate(len(self.moves) + 1)
        self.evaluation_label.SetLabel(f"{self.engine_name} evaluation: checking the restored position")
        self.evaluation_bar.set_score(None)
        self._refresh("Last turn undone. Your move.")
        self._start_clock_for_turn()
        self._start_local_position_analysis()

    def _save_game(self, _event):
        game = chess.pgn.Game()
        if self._starting_board.fen() != chess.STARTING_FEN:
            game.setup(self._starting_board)
        starting_annotation = _read_board_annotation(
            self.database, _local_annotation_key(self._starting_board.fen())
        )
        if starting_annotation:
            game.comment = _annotation_as_pgn_comment(starting_annotation)
        game.headers["Event"] = "Chess Assistant local game"
        opponent_label = ("Maia-3" if self.opponent_name == "__maia3__" else self.opponent_name or self.engine_name)
        game.headers["White"] = "You" if self.human_color else opponent_label
        game.headers["Black"] = opponent_label if self.human_color else "You"
        if self._clock_enabled:
            game.headers["TimeControl"] = f"{self._clock_initial_seconds}+{self._clock_increment_seconds}"
        if self._clock_expired_color is not None:
            game.headers["Result"] = "0-1" if self._clock_expired_color == chess.WHITE else "1-0"
            game.headers["Termination"] = "Time forfeit"
        node = game
        board = self._starting_board.copy(stack=False)
        for move in self.moves:
            node = node.add_variation(move)
            board.push(move)
            annotation = _read_board_annotation(self.database, _local_annotation_key(board.fen()))
            if annotation:
                node.comment = _annotation_as_pgn_comment(annotation)
        if self._clock_expired_color is None and self.board_state.is_game_over(claim_draw=True):
            game.headers["Result"] = self.board_state.result(claim_draw=True)
        try:
            parsed = parse_pgn(game.accept(chess.pgn.StringExporter(headers=True, variations=False, comments=True)))
            self.database.import_game(parsed, source="local_stockfish")
        except (ChessDataError, ValueError, sqlite3.Error) as exc:
            message = f"Could not save {self.engine_name} game: {exc}"
            self.status.SetLabel(message)
            self._announce(message)
            return
        _queue_auto_learning_from_owner(self)
        self._announce(f"{self.engine_name} game saved to the game library.")
        _play_ui_sound("GenericNotify")

    def _on_key(self, event):
        if event.GetKeyCode() == wx.WXK_ESCAPE:
            self._close(None)
            return
        if self._dispatch_play_shortcut(event):
            return
        event.Skip()

    def _dispatch_play_shortcut(self, event):
        shortcut = _event_shortcut(event)
        held = getattr(self, "_held_dialog_keys", set())
        key = event.GetKeyCode()
        if key in held:
            return True
        held.add(key)
        if shortcut == "ctrl+up":
            self._set_game_view("board")
            return True
        if shortcut == "ctrl+down":
            self._set_game_view("actions")
            return True
        actions = {
            "command_palette": lambda _event: _open_command_palette(self),
            "undo": self._undo, "new_game": self._new_game, "save_game": self._save_game,
            "flip": lambda _event: self._flip_board(),
            "analyze": lambda _event: self._request_play_analysis("analysis"),
            "best": lambda _event: self._announce_cached_play_analysis("best"),
            "play_best": lambda _event: self._request_play_analysis("best_play"),
            "evaluation": lambda _event: self._announce_cached_play_analysis("evaluation"),
            "candidates": lambda _event: self._announce_cached_play_analysis("candidates"),
            "last_move": lambda _event: self._announce_last_move(),
            "position": lambda _event: self._gesture_announce_position(),
            "opening": lambda _event: self._gesture_announce_opening(),
            "status": lambda _event: self._gesture_announce_game_status(),
            "legal": lambda _event: self._show_legal_moves(),
            "coach": lambda _event: self._ask_coach_about_position(),
            "annotate": self._annotate_position,
            "review_commentary": lambda _event: self._toggle_commentary_shortcut(),
            "tree": lambda _event: _show_local_move_tree(
                self, self.database, self.board_state.fen()
            ),
            "voice_move": lambda _event: self.start_voice_move(
                until_key_release=True, release_key_code=ord("V")
            ),
        }
        for action, callback in actions.items():
            saved = self.database.get_setting(f"keyboard.board.{action}", BOARD_SHORTCUT_DEFAULTS[action])
            try:
                saved = _normalize_shortcut(saved)
            except ValueError:
                saved = BOARD_SHORTCUT_DEFAULTS[action]
            if shortcut == saved:
                callback(None)
                return True
        for action in BOARD_ML_SHORTCUTS:
            saved = self.database.get_setting(f"keyboard.board.{action}", BOARD_SHORTCUT_DEFAULTS[action])
            try:
                saved = _normalize_shortcut(saved)
            except ValueError:
                saved = BOARD_SHORTCUT_DEFAULTS[action]
            if shortcut == saved:
                return _board_ml_action(self, action)
        return False

    def _flip_board(self):
        self.board.flip()
        self._announce(
            "Board orientation flipped." if self.board._flipped else "Board orientation reset."
        )

    def _announce_cached_play_analysis(self, action):
        cached = self._local_position_eval
        candidates = (self._local_position_candidates
                      if cached and cached[0] == self.board_state.fen() else [])
        if not candidates:
            self._announce("Stockfish is calculating this position.")
            self._start_local_position_analysis()
            return
        best = candidates[0]
        if action == "best":
            message = f"{_spoken_move(self.database, best.san)} {_spoken_evaluation(best.score)}"
        elif action == "evaluation":
            if best.score_cp is None:
                message = _spoken_evaluation(best.score)
            else:
                message = (f"{_spoken_evaluation(best.score_cp / 100)}; "
                           f"{_spoken_evaluation(-best.score_cp / 100)}")
        else:
            message = "; ".join(
                f"{_spoken_move(self.database, candidate.san)} {_spoken_evaluation(candidate.score)}"
                for candidate in candidates[:3]
            )
        self._announce(message)

    def _announce_last_move(self):
        if not self.moves:
            self._announce("Starting position; there is no last move.")
            return
        board = self._starting_board.copy(stack=False)
        for move in self.moves:
            san = board.san(move)
            board.push(move)
        self._announce("Last move: " + _spoken_move(self.database, san) + ".")

    def _gesture_announce_position(self, _event=None):
        style = self.database.get_setting("chess.position_announcement_style", "full")
        self._announce(describe_position(self.board_state, style=style))

    def _gesture_announce_opening(self, _event=None):
        match = recognize_position(self.board_state.fen())
        self._announce(
            f"Opening: {match.name}, ECO {match.eco}." if match
            else "No opening match is available for this position."
        )

    def _gesture_announce_game_status(self, _event=None):
        turn = "White" if self.board_state.turn else "Black"
        message = f"Move {self.board_state.fullmove_number}. {turn} to move."
        if self.board_state.is_check():
            message += f" {turn} is in check."
        if self.board_state.is_game_over(claim_draw=True):
            message += f" Game over: {self.board_state.result(claim_draw=True)}."
        if self._clock_enabled:
            message += f" {self.clock_status.GetLabel()}"
        self._announce(message)

    def _show_legal_moves(self, _event=None):
        sans = [self.board_state.san(move) for move in self.board_state.legal_moves]
        self._announce("Legal moves: " + (", ".join(sans) if sans else "none; this position is terminal."))

    def _ask_coach_about_position(self, _event=None):
        parent = self.GetParent()
        ask = getattr(parent, "_ask_ai_about_live_position", None)
        if not callable(ask):
            self._announce("The AI coach is unavailable from this board.")
            return
        game = chess.pgn.Game()
        if self._starting_board.fen() != chess.STARTING_FEN:
            game.setup(self._starting_board)
        node = game
        for move in self.moves:
            node = node.add_variation(move)
        pgn = game.accept(chess.pgn.StringExporter(headers=True, variations=False, comments=False))
        ask({
            "fen": self.board_state.fen(), "pgn": pgn,
            "move_count": len(self.moves), "player_color": self.human_color,
            "white": "You" if self.human_color else (self.opponent_name or self.engine_name),
            "black": (self.opponent_name or self.engine_name) if self.human_color else "You",
            "status": "Local position board",
        }, self.board_state.copy(stack=True))

    def _ask_coach(self, _event=None):
        return self._ask_coach_about_position(_event)

    def _show_chess_intelligence(self, _event=None):
        """Open player-model tools with the editable board's exact game context."""
        game = {
            "white": "You" if self.human_color == chess.WHITE else (self.opponent_name or self.engine_name),
            "black": (self.opponent_name or self.engine_name) if self.human_color == chess.WHITE else "You",
        }
        dialog = ChessIntelligenceDialog(
            self, self.database, game=game, fen=self.board_state.fen(),
            position_board=self.board_state, position_ply=len(self.moves),
        )
        dialog.ShowModal()
        dialog.Destroy()

    def _save_training_position(self, _event=None):
        """Save the current local-board position as a reusable training exercise."""
        suggested_line = []
        if (self._local_position_analysis_fen == self.board_state.fen()
                and self._local_position_candidates):
            suggested_line = [self._local_position_candidates[0].san]
        dialog = TrainingPositionSetupDialog(self, " ".join(suggested_line))
        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            return
        prompt, solution, theme = dialog.get_values()
        dialog.Destroy()
        try:
            position_id = self.database.save_training_position(
                self.board_state.fen(), prompt, solution, source_ply=len(self.moves), theme=theme,
            )
        except (ValueError, sqlite3.Error) as exc:
            wx.MessageBox(str(exc), "Could not save training exercise", wx.OK | wx.ICON_ERROR, self)
            return
        self._announce(f"Saved training exercise {position_id} from this board position.")
        _play_ui_sound("GenericNotify")

    def _save_repertoire_line(self, _event=None):
        """Save the current standard-starting-position line to My study lines."""
        if self._starting_board.fen() != chess.STARTING_FEN:
            self._announce("A repertoire line can be saved only when this board started from the standard chess position.")
            return
        if not self.moves:
            self._announce("Play or load at least one move before saving an opening line.")
            return
        default_color = "white" if self.human_color == chess.WHITE else "black"
        dialog = SaveRepertoireLineDialog(self, {"opening": "", "eco": ""}, default_color)
        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            return
        values = dialog.get_values()
        dialog.Destroy()
        board = chess.Board()
        moves_san = []
        try:
            for move in self.moves:
                moves_san.append(board.san(move))
                board.push(move)
            entry_id = self.database.save_repertoire_line(
                values["name"], values["color"], moves_san, eco=values["eco"],
            )
        except (ValueError, sqlite3.Error) as exc:
            wx.MessageBox(str(exc), "Could not save opening line", wx.OK | wx.ICON_ERROR, self)
            return
        self._announce(f"Saved opening line {values['name']} to My study lines, entry {entry_id}.")
        _play_ui_sound("GenericNotify")

    def _add_position_journal_entry(self, _event=None):
        dialog = CoachJournalEntryDialog(self, fen=self.board_state.fen())
        if dialog.ShowModal() == wx.ID_OK:
            try:
                dialog.save(self.database)
                self._announce("Coach note or goal saved for this position.")
                _play_ui_sound("GenericNotify")
            except (ValueError, sqlite3.Error) as exc:
                wx.MessageBox(str(exc), "Could not save coach journal entry", wx.OK | wx.ICON_ERROR, self)
        dialog.Destroy()

    def _open_study_tools(self, _event=None):
        dialog = StudyResourcesDialog(self, self.database, initial_fen=self.board_state.fen())
        dialog.ShowModal()
        dialog.Destroy()

    def _annotate_position(self, _event=None):
        return _apply_position_annotation(
            self, database=self.database, board_panel=self.board,
            fen=self.board_state.fen(), key=_local_annotation_key(self.board_state.fen()),
            announcer=self._announce,
        )

    def _queue_ai_commentary_for_local_move(self, san, *, engine_summary=None, position_fen=None):
        parent = self.GetParent()
        queue_commentary = getattr(parent, "_queue_ai_commentary", None)
        live_toggle = getattr(parent, "_live_commentary_item", None)
        if (not callable(queue_commentary) or not self.moves
                or live_toggle is None or not live_toggle.IsChecked()):
            return
        fen = position_fen or self.board_state.fen()
        game = chess.pgn.Game()
        if self._starting_board.fen() != chess.STARTING_FEN:
            game.setup(self._starting_board)
        node = game
        board = game.board()
        for move in self.moves:
            node = node.add_variation(move)
            board.push(move)
        pgn = game.accept(chess.pgn.StringExporter(headers=True, variations=False, comments=False))
        mover_is_white = not board.turn
        payload = {
            "fen": fen, "pgn": pgn, "san": san,
            "mover": "White" if mover_is_white else "Black",
            "move_count": len(self.moves),
            "player_color": "white" if self.human_color == chess.WHITE else "black",
            "local_frame": self,
        }
        if engine_summary:
            self._deliver_local_ai_commentary(payload, engine_summary, None)
            return
        engine_path = self.engine_path
        try:
            depth, time_limit, multipv = _spectator_search_settings(self.database)
            threads = max(1, int(self.database.get_setting("engine.threads", "1")))
            hash_mb = max(16, int(self.database.get_setting("engine.hash_mb", "128")))
        except ValueError as exc:
            self._deliver_local_ai_commentary(payload, None, str(exc))
            return
        self.commentary_output.ChangeValue(f"Stockfish is analyzing position after move {len(self.moves)} for AI commentary.")

        def work():
            try:
                with _configured_analysis_engine(self.database, engine_path, threads=threads, hash_mb=hash_mb,
                                                 options=_configured_engine_options(self.database)) as engine:
                    candidates = engine.analyse(
                        fen, depth=depth, time_limit=time_limit, multipv=multipv,
                        perspective=chess.WHITE,
                    )
                summary = _stockfish_context(candidates, fen, depth=depth, perspective="White")
                error = None
            except Exception as exc:
                summary, error = None, str(exc)
                log.exception("Stockfish context analysis for AI commentary failed")
            wx.CallAfter(self._deliver_local_ai_commentary, payload, summary, error)

        threading.Thread(target=work, name="local-ai-commentary-stockfish", daemon=True).start()

    def _deliver_local_ai_commentary(self, payload, engine_summary, error):
        if self._closing or self.IsBeingDeleted():
            return
        if error or not engine_summary:
            message = f"AI commentary needs Stockfish analysis: {error or 'no analysis was returned.'}"
            self.commentary_output.ChangeValue(message)
            self._announce(message)
            return
        payload["engine_summary"] = engine_summary
        parent = self.GetParent()
        queue_commentary = getattr(parent, "_queue_ai_commentary", None)
        if callable(queue_commentary) and queue_commentary(payload):
            self.commentary_output.ChangeValue(f"Generating AI commentary with Stockfish context for move {payload['move_count']}.")

    def _request_play_analysis(self, action):
        if self._thinking:
            self._announce("Wait for Stockfish to finish its move before analyzing.")
            return
        if self._analysis_cancel is not None:
            self._announce("Stockfish analysis is already running.")
            return
        fen = self.board_state.fen()
        cancel = threading.Event()
        self._analysis_cancel = cancel
        self._announce("Stockfish analysis started.")

        def work():
            try:
                depth, time_limit, multipv = _spectator_search_settings(self.database)
                with _configured_analysis_engine(
                    self.database, self.engine_path,
                    threads=int(self.database.get_setting("engine.threads", "1")),
                    hash_mb=int(self.database.get_setting("engine.hash_mb", "128")),
                    options=_configured_engine_options(self.database),
                ) as engine:
                    candidates = engine.analyse(
                        fen, depth=depth, time_limit=time_limit, multipv=multipv, cancel=cancel
                    )
                result = (candidates, None)
            except Exception as exc:
                result = (None, str(exc))
            wx.CallAfter(self._finish_play_analysis, fen, action, result)

        threading.Thread(target=work, name="stockfish-play-analysis", daemon=True).start()

    def _finish_play_analysis(self, fen, action, result):
        self._analysis_cancel = None
        if self._closing or self.IsBeingDeleted():
            return
        candidates, error = result
        if error:
            _play_ui_sound("Error")
            self._announce(f"Stockfish analysis failed: {error}")
            return
        if self.board_state.fen() != fen:
            self._announce("The position changed; this analysis was discarded.")
            return
        if not candidates:
            self._announce("Stockfish returned no candidate moves.")
            return
        best = candidates[0]
        if action == "best_play":
            board = chess.Board(fen)
            try:
                move = board.parse_san(best.san)
            except ValueError as exc:
                self._announce(f"Stockfish's best move could not be played: {exc}")
                _play_ui_sound("Error")
                return
            if board.turn != self.human_color:
                self._announce("It is not your turn. The best move was not played.")
                return
            if not self._finish_clock_move(self.board_state.turn):
                return
            spoken = _spoken_move(self.database, best.san)
            self.board_state.push(move)
            self.moves.append(move)
            self.board._cursor_square = move.to_square
            self._refresh(f"Played Stockfish's best move: {spoken}.")
            self.board.squares[move.to_square].SetFocus()
            self._start_clock_for_turn()
            if not self.board_state.is_game_over(claim_draw=True):
                self._request_engine_move()
            return
        if action == "best":
            message = f"{_spoken_move(self.database, best.san)} {_spoken_evaluation(best.score)}."
        elif action == "evaluation":
            if best.score_cp is None:
                message = f"Evaluation: {_spoken_evaluation(best.score)}."
            else:
                message = (f"Evaluation: White {_spoken_evaluation(best.score_cp / 100)}; "
                           f"Black {_spoken_evaluation(-best.score_cp / 100)}.")
        elif action == "candidates":
            message = "; ".join(
                f"{_spoken_move(self.database, candidate.san)} {_spoken_evaluation(candidate.score)}"
                for candidate in candidates[:3]
            )
        else:
            message = (f"{_spoken_move(self.database, best.san)} {_spoken_evaluation(best.score)}. "
                       + "; ".join(f"{_spoken_move(self.database, candidate.san)} "
                                    f"{_spoken_evaluation(candidate.score)}" for candidate in candidates[:3]))
        self._announce(message)
        _play_ui_sound("GenericNotify")

    def _mark_closing(self, event):
        self._closing = True
        _close_board_ml_predictor(self)
        self._thinking_flash_timer.Stop()
        self._clock_timer.Stop()
        if self._local_position_analysis_cancel is not None:
            self._local_position_analysis_cancel.set()
        if getattr(self, "_voice_release_event", None) is not None:
            self._voice_release_event.set()
        if self._engine_cancel is not None:
            self._engine_cancel.set()
        if self._maia_predictor is not None:
            threading.Thread(target=self._maia_predictor.close, name="maia3-engine-shutdown", daemon=True).start()
        if self._analysis_cancel is not None:
            self._analysis_cancel.set()
        parent = self.GetParent()
        if parent is not None and getattr(parent, "_stockfish_game_frame", None) is self:
            parent._stockfish_game_frame = None
        event.Skip()

    def _close(self, _event):
        self.Close()


class LichessMonitorDialog(AccessibleDialog):
    """Choose a game and a read-only live position feed."""

    def __init__(self, parent, username="", *, engine_configured=False, board_api_available=False):
        super().__init__(parent, title="Monitor Lichess game", size=(600, 390))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label=(
            "This monitor reads and validates live positions and never submits moves. Live engine analysis and AI "
            "commentary are available for verified spectator games and broadcasts; your own game is saved for review "
            "after it ends. The public stream is delayed by three moves."
        )),
                 0, wx.ALL | wx.EXPAND, 10)
        self.game = wx.TextCtrl(panel)
        self.game.SetName("Lichess game URL, broadcast game URL, or ID; blank detects one active game")
        self.game.SetHint("Paste a Lichess game or broadcast game URL or ID, or leave blank to detect one active game")
        self._add_row(panel, root, "Game or broadcast URL/ID (blank detects one active game)", self.game)
        self.realtime = wx.CheckBox(panel, label="Use authenticated real-time position stream (read-only)")
        self.realtime.SetName("Use the authenticated real-time Lichess position stream")
        self.realtime.SetValue(False)
        self.realtime.Enable(board_api_available)
        root.Add(self.realtime, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        scope_note = (
            "Real-time access needs a token with board:play scope. That scope can authorize Board API actions; "
            "this app only makes GET requests and never submits moves or other actions."
        )
        if not board_api_available:
            scope_note += " Configure a token in Lichess account settings to enable it."
        root.Add(wx.StaticText(panel, label=scope_note), 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self.auto_save_note = wx.StaticText(
            panel, label="Monitored games are saved to your library automatically, including the moves collected if you stop monitoring early."
        )
        self.auto_save_note.SetName("Automatic PGN saving behavior for monitored games")
        root.Add(self.auto_save_note, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)
        self.analyze_after_game = wx.CheckBox(panel, label="Review my completed game with Stockfish after it finishes")
        self.analyze_after_game.SetName("Review the configured account's completed game with Stockfish after it finishes")
        self.analyze_after_game.SetValue(False)
        self.analyze_after_game.Enable(bool(username.strip()) and engine_configured)
        root.Add(self.analyze_after_game, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self._engine_configured = engine_configured
        review_note = "Post-game review is available when Stockfish is configured." if engine_configured else (
            "Set a Stockfish executable to enable automatic post-game review."
        )
        root.Add(wx.StaticText(panel, label=review_note), 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self.account = wx.StaticText(panel, label=(f"Configured Lichess account: {username}" if username else
                                                   "Set a Lichess username to enable post-game account verification."))
        root.Add(self.account, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        buttons = wx.StdDialogButtonSizer()
        start = wx.Button(panel, wx.ID_OK, "Start monitoring")
        start.SetDefault()
        buttons.AddButton(start)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)

    @staticmethod
    def _add_row(parent, sizer, label, control):
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(parent, label=label), 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        row.Add(control, 2)
        sizer.Add(row, 0, wx.EXPAND | wx.ALL, 8)

    def get_values(self):
        return (self.game.GetValue().strip(), self.analyze_after_game.GetValue(), self.realtime.GetValue())


class SaveRepertoireLineDialog(AccessibleDialog):
    """Name a validated opening line saved from game replay."""

    def __init__(self, parent, game, default_color):
        super().__init__(parent, title="Save opening line", size=(500, 300))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        name = (game.get("opening") or "").strip()
        if name in {"-", "?"}:
            name = ""
        self.name = wx.TextCtrl(panel, value=name)
        self.name.SetName("Opening repertoire line name")
        self._add_row(panel, root, "Opening name", self.name)
        eco = (game.get("eco") or "").strip()
        self.eco = wx.TextCtrl(panel, value=eco if eco not in {"-", "?"} else "")
        self.eco.SetName("Optional ECO opening code")
        self._add_row(panel, root, "ECO code (optional)", self.eco)
        self.color = wx.Choice(panel, choices=["White repertoire", "Black repertoire"])
        self.color.SetName("Choose which color this opening line belongs to")
        self.color.SetSelection(1 if default_color == "black" else 0)
        self._add_row(panel, root, "Repertoire color", self.color)
        buttons = wx.StdDialogButtonSizer()
        save = wx.Button(panel, wx.ID_OK, "Save line")
        save.SetDefault()
        buttons.AddButton(save)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)

    @staticmethod
    def _add_row(parent, sizer, label, control):
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(parent, label=label), 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        row.Add(control, 2)
        sizer.Add(row, 0, wx.EXPAND | wx.ALL, 8)

    def get_values(self):
        return {
            "name": self.name.GetValue().strip(),
            "eco": self.eco.GetValue().strip() or None,
            "color": ("white", "black")[self.color.GetSelection()],
        }


class ManualOpeningLineDialog(AccessibleDialog):
    """Enter a complete opening line directly in standard algebraic notation."""

    def __init__(self, parent):
        super().__init__(parent, title="Add opening line by SAN", size=(680, 400))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label=(
            "Enter a name and moves from the standard starting position. Separate SAN moves with spaces; "
            "for example: 1. e4 e5 2. Nf3 Nc6 3. Bb5. The app checks every move for legality."
        )), 0, wx.ALL | wx.EXPAND, 10)
        self.name = wx.TextCtrl(panel)
        self.name.SetName("Name for the saved opening line")
        self.eco = wx.TextCtrl(panel)
        self.eco.SetName("Optional ECO code for the opening line")
        self.color = wx.Choice(panel, choices=["White repertoire", "Black repertoire"])
        self.color.SetName("Color this saved repertoire line prepares")
        self.color.SetSelection(0)
        self.moves = wx.TextCtrl(panel, style=wx.TE_MULTILINE | wx.TE_WORDWRAP)
        self.moves.SetName("Opening move sequence in standard algebraic notation")
        self.moves.SetMinSize((-1, 115))
        for label, control in (("Opening name", self.name), ("ECO code (optional)", self.eco),
                               ("Prepare as", self.color), ("Moves (SAN)", self.moves)):
            row = wx.BoxSizer(wx.HORIZONTAL)
            row.Add(wx.StaticText(panel, label=label), 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
            row.Add(control, 3)
            root.Add(row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        buttons = wx.StdDialogButtonSizer()
        save = wx.Button(panel, wx.ID_OK, "Validate and save line")
        save.SetDefault()
        buttons.AddButton(save)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)
        self.name.SetFocus()

    def get_values(self):
        tokens = []
        for token in self.moves.GetValue().replace("\n", " ").split():
            token = re.sub(r"^\d+\.(?:\.\.)?", "", token)
            if token and token not in {"1-0", "0-1", "1/2-1/2", "*"}:
                tokens.append(token)
        return {"name": self.name.GetValue().strip(), "eco": self.eco.GetValue().strip() or None,
                "color": ("white", "black")[self.color.GetSelection()], "moves_san": tokens}


class StudyResourcesDialog(AccessibleDialog):
    """Keyboard-first hub for Lichess study data and accessible chess books."""

    def __init__(self, parent, database, *, initial_fen=None):
        super().__init__(parent, title="Study tools: puzzles, Masters, and chess books", size=(900, 680))
        self.owner = parent
        self.database = database
        self._busy = False
        self._book = None
        self._position_fens: list[tuple[str, str]] = []
        self._active_puzzle = None
        self._active_training_id = None
        self._hint_level = 0
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        intro = wx.StaticText(panel, label=(
            "Use Lichess puzzles for guided tactics, compare a position with master games and your own library, "
            "or read a local EPUB, text, HTML, or PGN chess book. Network lookups run in the background. "
            "Shortcuts: Ctrl+P puzzle, Ctrl+M Masters lookup, Ctrl+O open book, Ctrl+B bookmark, "
            "Ctrl+Enter open position, Ctrl+Shift+Enter practice a parsed book line."
        ))
        intro.SetName("Study tools help and keyboard shortcuts")
        root.Add(intro, 0, wx.ALL | wx.EXPAND, 10)
        puzzle_section = wx.StaticBoxSizer(wx.VERTICAL, panel, "Lichess puzzles")
        puzzle_row = wx.BoxSizer(wx.HORIZONTAL)
        self.puzzle_id = wx.TextCtrl(panel, value="daily", style=wx.TE_PROCESS_ENTER)
        self.puzzle_id.SetName("Lichess puzzle ID, daily puzzle, or fresh next puzzle")
        self.puzzle_id.SetHint("daily, next, or puzzle ID")
        self.puzzle_id.Bind(wx.EVT_TEXT_ENTER, self._fetch_puzzle)
        puzzle_row.Add(self.puzzle_id, 1, wx.RIGHT, 8)
        self.puzzle_button = wx.Button(panel, label="Fetch puzzle and save to training")
        self.puzzle_button.SetName("Fetch a Lichess puzzle and save it as a training exercise")
        self.puzzle_button.Bind(wx.EVT_BUTTON, self._fetch_puzzle)
        puzzle_row.Add(self.puzzle_button, 0)
        self.hint_button = wx.Button(panel, label="Hint")
        self.hint_button.SetName("Give a progressively revealing hint for the current Lichess puzzle")
        self.hint_button.Bind(wx.EVT_BUTTON, self._give_hint)
        puzzle_row.Add(self.hint_button, 0, wx.LEFT, 6)
        self.practice_puzzle_button = wx.Button(panel, label="Practice this puzzle")
        self.practice_puzzle_button.SetName("Open the fetched Lichess puzzle on the shared accessible training board")
        self.practice_puzzle_button.Disable()
        self.practice_puzzle_button.Bind(wx.EVT_BUTTON, self._practice_puzzle)
        puzzle_row.Add(self.practice_puzzle_button, 0, wx.LEFT, 6)
        puzzle_section.Add(puzzle_row, 0, wx.ALL | wx.EXPAND, 4)
        root.Add(puzzle_section, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 8)
        position_section = wx.StaticBoxSizer(wx.VERTICAL, panel, "Explore a position")
        fen_row = wx.BoxSizer(wx.HORIZONTAL)
        self.fen = wx.TextCtrl(panel, value=initial_fen or chess.STARTING_FEN, style=wx.TE_PROCESS_ENTER)
        self.fen.SetName("Legal chess position FEN for Masters and local library lookup")
        self.fen.SetHint("Paste a legal standard chess FEN")
        self.fen.Bind(wx.EVT_TEXT_ENTER, self._lookup_masters)
        fen_row.Add(self.fen, 1, wx.RIGHT, 8)
        self.masters_button = wx.Button(panel, label="Compare Masters and my library")
        self.masters_button.SetName("Look up master opening statistics and matching local games")
        self.masters_button.Bind(wx.EVT_BUTTON, self._lookup_masters)
        fen_row.Add(self.masters_button, 0)
        position_section.Add(fen_row, 0, wx.ALL | wx.EXPAND, 4)
        masters_row = wx.BoxSizer(wx.HORIZONTAL)
        self.masters_move_choice = wx.Choice(panel, choices=["Run Masters lookup to list moves"])
        self.masters_move_choice.SetName("Popular master moves from this position")
        self.masters_move_choice.SetSelection(0)
        masters_row.Add(self.masters_move_choice, 1, wx.RIGHT, 8)
        self.play_master_button = wx.Button(panel, label="Open after selected master move")
        self.play_master_button.SetName("Play the selected Masters Explorer move and open the resulting position")
        self.play_master_button.Bind(wx.EVT_BUTTON, self._open_masters_move)
        masters_row.Add(self.play_master_button, 0)
        position_section.Add(masters_row, 0, wx.ALL | wx.EXPAND, 4)
        local_row = wx.BoxSizer(wx.HORIZONTAL)
        self.local_move_choice = wx.Choice(panel, choices=["Run lookup to build your local opening tree"])
        self.local_move_choice.SetName("Most common next moves from your local game collection")
        self.local_move_choice.SetSelection(0)
        local_row.Add(self.local_move_choice, 1, wx.RIGHT, 8)
        self.open_local_move_button = wx.Button(panel, label="Open after selected library move")
        self.open_local_move_button.SetName("Play the selected local-library move and open the resulting position")
        self.open_local_move_button.Bind(wx.EVT_BUTTON, self._open_local_move)
        local_row.Add(self.open_local_move_button, 0)
        position_section.Add(local_row, 0, wx.ALL | wx.EXPAND, 4)
        root.Add(position_section, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 8)
        book_section = wx.StaticBoxSizer(wx.VERTICAL, panel, "Chess books")
        book_row = wx.BoxSizer(wx.HORIZONTAL)
        self.book_button = wx.Button(panel, label="Open chess book…")
        self.book_button.SetName("Open a local EPUB, text, HTML, or PGN chess book")
        self.book_button.Bind(wx.EVT_BUTTON, self._open_book)
        book_row.Add(self.book_button, 0, wx.RIGHT, 8)
        self.position_choice = wx.Choice(panel, choices=["No playable book positions loaded"])
        self.position_choice.SetName("Playable positions and game positions extracted from the book")
        self.position_choice.SetSelection(0)
        book_row.Add(self.position_choice, 1, wx.RIGHT, 8)
        self.open_position_button = wx.Button(panel, label="Open selected position on board")
        self.open_position_button.SetName("Open the selected book position on the accessible chessboard")
        self.open_position_button.Bind(wx.EVT_BUTTON, self._open_book_position)
        book_row.Add(self.open_position_button, 0)
        book_section.Add(book_row, 0, wx.ALL | wx.EXPAND, 4)
        book_line_row = wx.BoxSizer(wx.HORIZONTAL)
        self.book_line_choice = wx.Choice(panel, choices=["No playable move lines detected"])
        self.book_line_choice.SetName("Parsed legal chess move lines from the open book")
        self.book_line_choice.SetSelection(0)
        book_line_row.Add(self.book_line_choice, 1, wx.RIGHT, 8)
        self.book_line_color = wx.Choice(panel, choices=["Practice as White", "Practice as Black"])
        self.book_line_color.SetName("Choose which side to practice in this book line")
        self.book_line_color.SetSelection(0)
        book_line_row.Add(self.book_line_color, 0, wx.RIGHT, 8)
        self.review_book_line_button = wx.Button(panel, label="Review line and variations")
        self.review_book_line_button.SetName("Open the selected book move line and its variations on the accessible board")
        self.review_book_line_button.Bind(wx.EVT_BUTTON, self._review_book_line)
        book_line_row.Add(self.review_book_line_button, 0, wx.RIGHT, 8)
        self.practice_book_line_button = wx.Button(panel, label="Practice selected line")
        self.practice_book_line_button.SetName("Practice the selected book move line on the board")
        self.practice_book_line_button.Bind(wx.EVT_BUTTON, self._practice_book_line)
        self.review_book_line_button.Enable(False)
        self.practice_book_line_button.Enable(False)
        book_line_row.Add(self.practice_book_line_button, 0)
        book_section.Add(book_line_row, 0, wx.ALL | wx.EXPAND, 4)
        root.Add(book_section, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 8)
        bookmark_section = wx.StaticBoxSizer(wx.VERTICAL, panel, "Bookmarks")
        action_row = wx.BoxSizer(wx.HORIZONTAL)
        self.bookmark_button = wx.Button(panel, label="Bookmark current FEN")
        self.bookmark_button.SetName("Save the current FEN as a study bookmark")
        self.bookmark_button.Bind(wx.EVT_BUTTON, self._bookmark_fen)
        action_row.Add(self.bookmark_button, 0, wx.RIGHT, 8)
        self.bookmarks_button = wx.Button(panel, label="Read bookmarks")
        self.bookmarks_button.SetName("Read saved FEN study bookmarks")
        self.bookmarks_button.Bind(wx.EVT_BUTTON, self._read_bookmarks)
        action_row.Add(self.bookmarks_button, 0)
        self.bookmark_choice = wx.Choice(panel, choices=["No bookmarks loaded"])
        self.bookmark_choice.SetName("Saved study position bookmarks")
        self.bookmark_choice.SetSelection(0)
        action_row.Add(self.bookmark_choice, 1, wx.LEFT, 8)
        self.open_bookmark_button = wx.Button(panel, label="Open bookmark")
        self.open_bookmark_button.SetName("Open the selected saved study position on the chessboard")
        self.open_bookmark_button.Disable()
        self.open_bookmark_button.Bind(wx.EVT_BUTTON, self._open_bookmark)
        action_row.Add(self.open_bookmark_button, 0, wx.LEFT, 6)
        self.status = wx.StaticText(panel, label="Ready")
        self.status.SetName("Study tools status")
        action_row.Add(self.status, 1, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, 10)
        bookmark_section.Add(action_row, 0, wx.ALL | wx.EXPAND, 4)
        root.Add(bookmark_section, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 8)
        self.output = wx.TextCtrl(panel, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_RICH2 | wx.HSCROLL)
        self.output.SetName("Study results and accessible chess book text")
        self.output.SetValue("Results, puzzle instructions, and book text will appear here.")
        root.Add(self.output, 1, wx.ALL | wx.EXPAND, 8)
        self.close_button = wx.Button(panel, wx.ID_CLOSE, "Close")
        self.close_button.Bind(wx.EVT_BUTTON, self._request_close)
        root.Add(self.close_button, 0, wx.ALL | wx.ALIGN_RIGHT, 8)
        panel.SetSizer(root)
        self._sync_action_states()
        self.Bind(wx.EVT_CHAR_HOOK, self._shortcut)
        self.Bind(wx.EVT_CLOSE, self._close_dialog)

    def _close_dialog(self, event):
        if self._busy:
            self.status.SetLabel("Please wait for the current study import to finish before closing")
            event.Veto()
            return
        self.EndModal(wx.ID_CLOSE)

    def _request_close(self, _event):
        if self._busy:
            self.status.SetLabel("Please wait for the current study import to finish before closing")
            return
        self.EndModal(wx.ID_CLOSE)

    def _shortcut(self, event):
        if _board_shortcut_matches(self.database, "command_palette", _event_shortcut(event)):
            _open_command_palette(self)
            return
        key = event.GetKeyCode()
        if event.ControlDown() and key in (ord("P"), ord("p")):
            self._fetch_puzzle(None)
        elif event.ControlDown() and key in (ord("M"), ord("m")):
            self._lookup_masters(None)
        elif event.ControlDown() and key in (ord("O"), ord("o")):
            self._open_book(None)
        elif event.ControlDown() and key in (ord("B"), ord("b")):
            self._bookmark_fen(None)
        elif event.ControlDown() and event.ShiftDown() and key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            self._practice_book_line(None)
        elif event.ControlDown() and key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            self._open_book_position(None)
        else:
            event.Skip()

    def _start_worker(self, label, action, complete):
        if self._busy:
            self.status.SetLabel("Another study task is running. Wait for it to finish before starting another.")
            return False
        self._busy = True
        self.status.SetLabel(label)
        self._sync_action_states()

        def work():
            try:
                value, error = action(), None
            except Exception as exc:  # network, parser, and data validation errors become visible status.
                log.exception("Study resource operation failed")
                value, error = None, str(exc)
            wx.CallAfter(self._finish_worker, value, error, complete)

        threading.Thread(target=work, name="study-resource-import", daemon=True).start()
        return True

    def _finish_worker(self, value, error, complete):
        self._busy = False
        if self.IsBeingDeleted():
            return
        if error:
            self.status.SetLabel("Study operation failed")
            self.output.SetValue(error)
            self._announce(error)
            self._sync_action_states()
            return
        try:
            complete(value)
        except Exception as exc:
            log.exception("Could not apply completed study resource")
            self.status.SetLabel("Study resource could not be saved or displayed")
            self.output.SetValue(str(exc))
            self._announce(f"Study resource could not be saved or displayed: {exc}")
        finally:
            self._sync_action_states()

    def _sync_action_states(self):
        """Keep study actions enabled only when their required data is loaded."""
        busy = self._busy
        for control in (self.puzzle_id, self.fen):
            control.Enable(not busy)
        self.puzzle_button.Enable(not busy)
        self.hint_button.Enable(not busy and self._active_puzzle is not None)
        self.practice_puzzle_button.Enable(not busy and bool(self._active_training_id))
        self.masters_button.Enable(not busy)
        result = getattr(self, "_masters_result", None) or {}
        master_moves = bool(result.get("moves"))
        local_moves = bool(result.get("local_moves"))
        self.masters_move_choice.Enable(not busy and master_moves)
        self.local_move_choice.Enable(not busy and local_moves)
        self.play_master_button.Enable(not busy and master_moves)
        self.open_local_move_button.Enable(not busy and local_moves)
        self.book_button.Enable(not busy)
        book_positions = bool(self._position_fens)
        self.position_choice.Enable(not busy and book_positions)
        self.open_position_button.Enable(not busy and book_positions)
        book_lines = getattr(self, "_book_lines", [])
        self.book_line_choice.Enable(not busy and bool(book_lines))
        self.book_line_color.Enable(not busy and bool(book_lines))
        self.review_book_line_button.Enable(not busy and bool(book_lines))
        self.practice_book_line_button.Enable(not busy and bool(book_lines))
        self.bookmark_button.Enable(not busy)
        self.bookmarks_button.Enable(not busy)
        bookmarks = bool(getattr(self, "_saved_bookmarks", []))
        self.bookmark_choice.Enable(not busy and bookmarks)
        self.open_bookmark_button.Enable(not busy and bookmarks)
        self.close_button.Enable(not busy)

    def _announce(self, text):
        window = self.owner
        while window and not hasattr(window, "announce_to_screen_reader"):
            window = window.GetParent()
        if window:
            window.announce_to_screen_reader(text)

    def _fetch_puzzle(self, _event):
        if self._busy:
            self.status.SetLabel("Another study task is running. Wait for it to finish before fetching a puzzle.")
            return
        query = self.puzzle_id.GetValue().strip() or "daily"
        self._active_puzzle = None
        self._active_training_id = None
        self._sync_action_states()
        self._start_worker("Fetching and validating puzzle…", lambda: fetch_puzzle(query), self._show_puzzle)

    def _show_puzzle(self, puzzle):
        self._active_puzzle = puzzle
        self._active_training_id = None
        self._hint_level = 0
        self.fen.SetValue(puzzle.fen)
        board = chess.Board(puzzle.fen)
        line = []
        for san in puzzle.solution_san:
            move = board.parse_san(san)
            line.append(board.san(move))
            board.push(move)
        prompt = (f"Lichess puzzle {puzzle.puzzle_id}. Find the best continuation. "
                  f"Rating {puzzle.rating or 'not provided'}; themes: {', '.join(puzzle.themes) or 'not tagged'}. "
                  f"Source: {puzzle.source_url}")
        try:
            imported = json.loads(self.database.get_setting("study.lichess_puzzles", "{}") or "{}")
            if not isinstance(imported, dict):
                imported = {}
        except (TypeError, json.JSONDecodeError):
            imported = {}
        known_id = imported.get(puzzle.puzzle_id)
        try:
            known_id = int(known_id) if known_id is not None else None
        except (TypeError, ValueError):
            known_id = None
        if known_id and known_id > 0 and any(
                int(item["id"]) == known_id for item in self.database.get_training_positions()):
            position_id = known_id
            message = f"This puzzle is already in your training library as exercise {position_id}."
        else:
            position_id = self.database.save_training_position(
                puzzle.fen, prompt, line, theme="Tactics"
            )
            imported[puzzle.puzzle_id] = position_id
            self.database.set_setting("study.lichess_puzzles", json.dumps(dict(list(imported.items())[-5000:])))
            message = f"Saved as training exercise {position_id}. Choose Practice this puzzle to solve it on the accessible board."
        self._active_training_id = position_id
        self.output.SetValue(
            f"Lichess puzzle {puzzle.puzzle_id}\nRating: {puzzle.rating or 'not provided'}\n"
            f"Themes: {', '.join(puzzle.themes) or 'not tagged'}\n"
            f"Position: {puzzle.fen}\nSolution (hidden until you practice): {len(line)} legal move(s).\n"
            f"{message}\n"
            f"Source: {puzzle.source_url}"
        )
        self.status.SetLabel("Puzzle validated and saved to your training library")
        self._announce("Lichess puzzle validated and saved to the training workspace.")
        self._sync_action_states()

    def _practice_puzzle(self, _event=None):
        if not self._active_training_id:
            self.status.SetLabel("Fetch and save a puzzle before starting practice")
            self._announce("Fetch a puzzle before starting practice.")
            return
        exercise = next((item for item in self.database.get_training_positions()
                         if int(item["id"]) == int(self._active_training_id)), None)
        if exercise is None:
            self.practice_puzzle_button.Disable()
            self.status.SetLabel("This puzzle is no longer in the training library")
            self._announce("The saved puzzle exercise could not be found.")
            return
        try:
            dialog = TrainingExerciseDialog(self, exercise, self.database, lichess_puzzle=True)
        except (ValueError, TypeError) as exc:
            wx.MessageBox(f"The saved puzzle position or solution is invalid: {exc}",
                          "Puzzle could not be opened", wx.OK | wx.ICON_ERROR, self)
            return
        dialog.ShowModal()
        dialog.Destroy()

    def _fetch_next_puzzle(self):
        """Load a fresh puzzle from Lichess after the learner chooses Continue."""
        self.puzzle_id.SetValue("next")
        self._fetch_puzzle(None)

    def _give_hint(self, _event):
        puzzle = self._active_puzzle
        if puzzle is None:
            self.status.SetLabel("Fetch a puzzle before asking for a hint")
            return
        board = chess.Board(puzzle.fen)
        move = board.parse_san(puzzle.solution_san[0])
        piece = board.piece_at(move.from_square)
        piece_name = chess.piece_name(piece.piece_type) if piece else "piece"
        if self._hint_level == 0:
            hint = f"Hint 1: Look for forcing checks, captures, and threats with your {piece_name}."
        elif self._hint_level == 1:
            hint = f"Hint 2: The key {piece_name} starts on {chess.square_name(move.from_square)}."
        else:
            hint = f"Hint 3: Move that piece to {chess.square_name(move.to_square)}."
        self._hint_level = min(3, self._hint_level + 1)
        self.output.SetValue(self.output.GetValue() + "\n\n" + hint)
        self.status.SetLabel(f"Puzzle hint {self._hint_level} of 3")
        self._announce(hint)

    def _lookup_masters(self, _event):
        if self._busy:
            self.status.SetLabel("Another study task is running. Wait for it to finish before looking up a position.")
            return
        fen = self.fen.GetValue().strip()
        self._masters_result = None
        self._sync_action_states()
        def lookup():
            try:
                token = CredentialStore().get("lichess_api_token")
            except (OSError, RuntimeError):
                token = None
            masters = fetch_masters_position(fen, token=token)
            masters["local"] = self.database.search_position(fen, limit=5)
            masters["local_moves"] = self.database.position_move_tree(fen)
            return masters
        self._start_worker("Looking up master games and local matches…", lookup, self._show_masters)

    def _show_masters(self, result):
        self._masters_result = result
        opening = result.get("opening") or {}
        rows = [f"Position: {result['fen']}",
                f"Opening: {opening.get('name', 'not named')} ({opening.get('eco', 'no ECO')})",
                f"Master games: {result['white']} White wins, {result['draws']} draws, {result['black']} Black wins.",
                "Master move statistics (wins, draws, losses are from White's perspective):"]
        for i, item in enumerate(result["moves"], 1):
            move_total = item["white"] + item["draws"] + item["black"]
            rows.append(f"{i}. {item['san']}: {item['white']} White wins, {item['draws']} draws, "
                        f"{item['black']} Black wins; {move_total} games; average rating "
                        f"{item['average_rating'] or 'not supplied'}.")
        local = result.get("local", {}).get("stats", {})
        rows.extend(["", f"Your local library: {local.get('games', 0)} games at this position; "
                          f"{local.get('white_wins', 0)} White wins, {local.get('draws', 0)} draws, "
                          f"{local.get('black_wins', 0)} Black wins."])
        local_moves = result.get("local_moves", [])
        if local_moves:
            rows.append("Local opening tree (outcomes from the side to move):")
            rows.extend(f"{item['san']}: {item['games']} games; {item['wins']} wins, {item['draws']} draws, "
                        f"{item['losses']} losses, {item['unknown']} unfinished; average rating "
                        f"{item['average_rating'] or 'not recorded'}." for item in local_moves)
        examples = result.get("recent_games") or []
        if examples:
            rows.append("Top master game references:")
            for item in examples[:5]:
                if not isinstance(item, dict):
                    continue
                players = item.get("players") or {}
                white = (players.get("white") or {}).get("name", "White") if isinstance(players, dict) else "White"
                black = (players.get("black") or {}).get("name", "Black") if isinstance(players, dict) else "Black"
                rows.append(f"{item.get('year', 'year unknown')}: {white} versus {black}; "
                            f"winner: {item.get('winner') or 'draw/unknown'}; game ID: {item.get('id') or 'not supplied'}.")
        self.output.SetValue("\n".join(rows))
        self.masters_move_choice.SetItems([
            f"{item['san']} — {item['white'] + item['draws'] + item['black']} master games"
            for item in result["moves"]
        ] or ["No master moves are available for this position"])
        self.masters_move_choice.SetSelection(0)
        local_moves = result.get("local_moves", [])
        self.local_move_choice.SetItems([
            f"{item['san']} — {item['games']} games, {item['wins']} wins / {item['draws']} draws / {item['losses']} losses"
            for item in local_moves
        ] or ["No next moves found in your local library"])
        self.local_move_choice.SetSelection(0)
        self.status.SetLabel("Masters and local database comparison ready")
        self._announce(f"Masters lookup complete. {len(result['moves'])} legal moves listed.")
        self._sync_action_states()

    def _open_masters_move(self, _event):
        result = getattr(self, "_masters_result", None)
        index = self.masters_move_choice.GetSelection()
        if not result or not 0 <= index < len(result["moves"]):
            wx.MessageBox("Run a Masters lookup with at least one move first.", "No master move selected",
                          wx.OK | wx.ICON_INFORMATION, self)
            return
        board = chess.Board(result["fen"])
        move = chess.Move.from_uci(result["moves"][index]["uci"])
        if move not in board.legal_moves:
            wx.MessageBox("The selected master move is not legal in the current position.", "Position changed",
                          wx.OK | wx.ICON_ERROR, self)
            return
        san = board.san(move)
        board.push(move)
        self._open_study_position(f"Masters move {san}", board.fen())

    def _open_local_move(self, _event):
        result = getattr(self, "_masters_result", None)
        moves = result.get("local_moves", []) if result else []
        index = self.local_move_choice.GetSelection()
        if not 0 <= index < len(moves):
            wx.MessageBox("Run a position lookup with matching local games first.", "No local move selected",
                          wx.OK | wx.ICON_INFORMATION, self)
            return
        board = chess.Board(result["fen"])
        try:
            move = board.parse_san(moves[index]["san"])
        except ValueError:
            wx.MessageBox("The selected local move is invalid for this position.", "Position changed",
                          wx.OK | wx.ICON_ERROR, self)
            return
        san = board.san(move)
        board.push(move)
        self._open_study_position(f"Local opening tree move {san}", board.fen())

    def _open_book(self, _event):
        if self._busy:
            self.status.SetLabel("Another study task is running. Wait for it to finish before opening a book.")
            return
        with wx.FileDialog(self, "Open an accessible chess book", wildcard=
                           "Chess books (*.epub;*.pgn;*.txt;*.html;*.htm)|*.epub;*.pgn;*.txt;*.html;*.htm|"
                           "All files|*.*", style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            path = dialog.GetPath()
        self._book = None
        self._position_fens = []
        self._book_lines = []
        self._sync_action_states()
        self._start_worker("Opening and extracting book text…", lambda: read_chess_book(path), self._show_book)

    def _show_book(self, book):
        self._book = book
        self._position_fens = list(book.positions)
        self._book_lines = list(book.lines)
        labels = [label for label, _fen in self._position_fens] or ["No FEN positions detected"]
        self.position_choice.SetItems(labels)
        self.position_choice.SetSelection(0)
        self.book_line_choice.SetItems([label for label, _pgn in self._book_lines] or ["No playable move lines detected"])
        self.book_line_choice.SetSelection(0)
        self.output.SetValue(f"{book.title}\n\n{book.text}\n\n"
                             f"Extracted {len(self._position_fens)} playable FEN position(s) and "
                             f"{len(self._book_lines)} legal move line(s). "
                             "EPUB diagram images are described only when the book supplies alt text; verify positions before study.")
        self.status.SetLabel(f"Book opened: {len(self._position_fens)} positions, {len(self._book_lines)} legal lines")
        self._announce(f"Book {book.title} opened. {len(self._position_fens)} positions and {len(self._book_lines)} legal move lines detected.")
        self._sync_action_states()

    def _selected_book_line(self):
        lines = getattr(self, "_book_lines", [])
        selection = self.book_line_choice.GetSelection()
        if not 0 <= selection < len(lines):
            wx.MessageBox("Open a book with a legal move line and select it first.", "No book line selected",
                          wx.OK | wx.ICON_INFORMATION, self)
            return None
        return lines[selection]

    def _review_book_line(self, _event):
        selected = self._selected_book_line()
        if selected is None:
            return
        label, pgn = selected
        try:
            parsed = parse_pgn(pgn)
            game_id = self.database.import_game(parsed, source="book-study")
            self.database.tag_games([game_id], ["Study book", "Book line"])
            row = self.database.get_game(game_id)
            viewer = GameViewerDialog(self.owner, row, self.database.get_game_moves(game_id), self.database)
        except Exception as exc:
            log.exception("Could not open parsed book line")
            wx.MessageBox(f"The parsed book line could not be opened: {exc}", "Book line error",
                          wx.OK | wx.ICON_ERROR, self)
            return
        self._announce(f"Opening {label} on the chessboard with its saved PGN branches.")
        viewer.ShowModal()
        viewer.Destroy()

    def _practice_book_line(self, _event):
        selected = self._selected_book_line()
        if selected is None:
            return
        label, pgn = selected
        try:
            game = chess.pgn.read_game(StringIO(pgn))
            if game is None or game.errors:
                raise ValueError("The selected book line is not a valid PGN game.")
            board = game.board()
            starting_fen = board.fen()
            moves = []
            practice_moves = 0
            practice_color = chess.WHITE if self.book_line_color.GetSelection() == 0 else chess.BLACK
            for move in game.mainline_moves():
                practice_moves += board.turn == practice_color
                moves.append(board.san(move))
                board.push(move)
            color = "white" if self.book_line_color.GetSelection() == 0 else "black"
            if not practice_moves:
                raise ValueError(f"This line contains no {color} move to practice.")
            name = str(label).replace("Book line: ", "", 1)[:120] or "Imported book line"
            if starting_fen == chess.STARTING_FEN:
                existing = next((item for item in self.database.get_repertoire_entries(name, color)
                                 if item["moves_san"] == moves), None)
                if existing is None:
                    entry_id = self.database.save_repertoire_line(name, color, moves)
                    item = next(entry for entry in self.database.get_repertoire_entries(name, color)
                                if entry["id"] == entry_id)
                else:
                    item = existing
                practice = OpeningPracticeDialog(self, item, self.database)
            else:
                item = {"name": name, "color": color, "moves_san": moves}
                practice = OpeningPracticeDialog(
                    self, item, self.database, starting_fen=starting_fen,
                    save_progress=False, source_label="book line",
                )
            if starting_fen == chess.STARTING_FEN:
                self._announce(f"Practicing {name} as {color.title()}; it is saved in My opening repertoire.")
            else:
                self._announce(
                    f"Practicing {name} as {color.title()} from its book position. "
                    "The temporary line will not be added to My opening repertoire."
                )
        except Exception as exc:
            log.exception("Could not start book line practice")
            wx.MessageBox(f"The selected line cannot be practiced: {exc}", "Book line practice error",
                          wx.OK | wx.ICON_ERROR, self)
            return
        practice.ShowModal()
        practice.Destroy()

    def _current_position(self):
        try:
            board = chess.Board(self.fen.GetValue().strip())
            if not board.is_valid():
                raise ValueError
            return board.fen()
        except (ValueError, TypeError):
            wx.MessageBox("Enter a legal standard-chess FEN first.", "Invalid position", wx.OK | wx.ICON_ERROR, self)
            return None

    def _bookmark_fen(self, _event):
        fen = self._current_position()
        if fen is None:
            return
        try:
            bookmarks = json.loads(self.database.get_setting("study.bookmarks", "[]") or "[]")
            if not isinstance(bookmarks, list):
                bookmarks = []
        except (TypeError, json.JSONDecodeError):
            bookmarks = []
        if not any(item.get("fen") == fen for item in bookmarks if isinstance(item, dict)):
            bookmarks.append({"label": f"Study position {len(bookmarks) + 1}", "fen": fen})
        self.database.set_setting("study.bookmarks", json.dumps(bookmarks[-500:]))
        self.status.SetLabel(f"Bookmark saved. {len(bookmarks)} study positions stored.")
        self._announce("Study position bookmarked.")

    def _read_bookmarks(self, _event):
        try:
            bookmarks = json.loads(self.database.get_setting("study.bookmarks", "[]") or "[]")
            if not isinstance(bookmarks, list):
                bookmarks = []
        except (TypeError, json.JSONDecodeError):
            bookmarks = []
        valid_bookmarks = []
        for item in bookmarks:
            if not isinstance(item, dict) or not isinstance(item.get("fen"), str):
                continue
            try:
                board = chess.Board(item["fen"].strip())
            except (ValueError, TypeError):
                continue
            if not board.is_valid():
                continue
            label = item.get("label")
            label = str(label).strip()[:120] if label else "Study position"
            valid_bookmarks.append({"label": label or "Study position", "fen": board.fen()})

        self._saved_bookmarks = valid_bookmarks
        self._sync_action_states()
        if not valid_bookmarks:
            self.bookmark_choice.SetItems(["No valid bookmarks loaded"])
            self.bookmark_choice.SetSelection(0)
            if bookmarks:
                message = (f"No valid study bookmarks were found in the {len(bookmarks)} saved record(s). "
                           "The saved data was left unchanged.")
            else:
                message = "No saved study bookmarks yet. Enter a position FEN and press Ctrl+B."
            self.output.SetValue(message)
            self.status.SetLabel("No valid study bookmarks available")
            return
        self.bookmark_choice.SetItems([
            f"{item['label']} — {item['fen']}" for item in valid_bookmarks
        ])
        self.bookmark_choice.SetSelection(0)
        self.output.SetValue("Study bookmarks\n\n" + "\n".join(
            f"{index}. {item['label']}: {item['fen']}"
            for index, item in enumerate(valid_bookmarks, 1)
        ))
        skipped = len(bookmarks) - len(valid_bookmarks)
        message = f"Loaded {len(valid_bookmarks)} legal study bookmark(s)."
        if skipped:
            message += f" Skipped {skipped} invalid record(s); stored data was left unchanged."
        self.status.SetLabel(message)
        self._announce(message)

    def _open_bookmark(self, _event):
        selection = self.bookmark_choice.GetSelection()
        if selection < 0 or selection >= len(getattr(self, "_saved_bookmarks", [])):
            message = "Load bookmarks and select a valid saved position first."
            self.status.SetLabel(message)
            self._announce(message)
            return message
        item = self._saved_bookmarks[selection]
        try:
            board = chess.Board(item["fen"])
            if not board.is_valid():
                raise ValueError("The saved bookmark is not a legal chess position.")
        except (KeyError, TypeError, ValueError) as exc:
            message = f"That bookmark is no longer a valid chess position: {exc}"
            self.status.SetLabel(message)
            self._announce(message)
            return message
        fen = board.fen()
        self.fen.SetValue(fen)
        self._open_study_position(item.get("label", "Bookmarked study position"), fen)

    def _open_book_position(self, _event):
        selection = self.position_choice.GetSelection()
        if selection < 0 or selection >= len(self._position_fens):
            wx.MessageBox("Open a book that contains a validated FEN position first.", "No book position",
                          wx.OK | wx.ICON_INFORMATION, self)
            return
        label, fen = self._position_fens[selection]
        self._open_study_position(label, fen)

    def _open_study_position(self, label, fen):
        board = chess.Board(fen)
        game = chess.pgn.Game()
        game.setup(board)
        game.headers["Event"] = f"Study book: {self._book.title if self._book else 'Chess book'}"
        game.headers["Site"] = "Chess Assistant study position"
        game.headers["White"] = "Study position"
        game.headers["Black"] = "Continue the line"
        game.headers["Result"] = "*"
        pgn = game.accept(chess.pgn.StringExporter(headers=True, variations=True, comments=True))
        from .chess_data import parse_pgn
        parsed = parse_pgn(pgn)
        game_id = self.database.import_game(parsed, source="book-study")
        self.database.tag_games([game_id], ["Study position"])
        row = self.database.get_game(game_id)
        viewer = GameViewerDialog(self.owner, row, self.database.get_game_moves(game_id), self.database)
        viewer.ShowModal()
        viewer.Destroy()


class OpeningRepertoireDialog(AccessibleDialog):
    """Manage, study, and practice user-saved opening lines."""

    def __init__(self, parent, database):
        super().__init__(parent, title="My study lines (opening repertoire)", size=(980, 700))
        self.database = database
        self._visible = []
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        help_text = wx.StaticText(panel, label=(
            "Build your repertoire from a game: open it from the library, navigate to the end of the line you want, "
            "then choose ‘Save opening line’ on its board. You can also add a line directly below. "
            "Select a saved line to read its moves and notes, then choose Practice selected line."
        ))
        help_text.SetName("How to add, review, and practice opening repertoire lines")
        root.Add(help_text, 0, wx.ALL | wx.EXPAND, 10)
        self.search = wx.TextCtrl(panel, style=wx.TE_PROCESS_ENTER)
        self.search.SetName("Search repertoire by opening name or ECO")
        self.search.Bind(wx.EVT_TEXT, self._refresh)
        search_row = wx.BoxSizer(wx.HORIZONTAL)
        search_row.Add(self.search, 1, wx.RIGHT, 8)
        self.color_filter = wx.Choice(panel, choices=["All lines", "White repertoire", "Black repertoire"])
        self.color_filter.SetName("Filter saved repertoire by side")
        self.color_filter.SetSelection(0)
        self.color_filter.Bind(wx.EVT_CHOICE, self._refresh)
        search_row.Add(self.color_filter, 0)
        root.Add(search_row, 0, wx.ALL | wx.EXPAND, 8)
        self.list = wx.ListCtrl(panel, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        self.list.SetName("My validated opening repertoire lines")
        for index, (label, width) in enumerate((("Opening", 260), ("ECO", 70), ("Color", 80),
                                                 ("Plies", 60), ("Practiced", 80))):
            self.list.InsertColumn(index, label, width=width)
        self.list.Bind(wx.EVT_LIST_ITEM_SELECTED, self._select)
        self.list.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self._practice_selected)
        root.Add(self.list, 1, wx.ALL | wx.EXPAND, 8)
        self.details = wx.TextCtrl(panel, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.details.SetName("Selected repertoire opening line")
        self.details.SetMinSize((-1, 150))
        root.Add(wx.StaticText(panel, label="Selected line, notes, and practice history:"), 0, wx.LEFT | wx.RIGHT, 8)
        root.Add(self.details, 1, wx.ALL | wx.EXPAND, 8)
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        self.add_button = wx.Button(panel, label="Add line by SAN…")
        self.add_button.SetName("Create an opening repertoire line by entering its moves in standard algebraic notation")
        self.add_button.Bind(wx.EVT_BUTTON, self._add_line)
        buttons.Add(self.add_button, 0, wx.RIGHT, 8)
        self.practice_button = wx.Button(panel, label="Practice selected line")
        self.practice_button.SetName("Practice the selected saved repertoire line on the chessboard")
        self.practice_button.Bind(wx.EVT_BUTTON, self._practice_selected)
        buttons.Add(self.practice_button, 0, wx.RIGHT, 8)
        self.analyze_button = wx.Button(panel, label="Analyze selected line on board")
        self.analyze_button.SetName(
            "Open the selected saved opening line's final position on the full analysis board with engine, Maia, AI, and commentary tools"
        )
        self.analyze_button.Bind(wx.EVT_BUTTON, self._analyze_selected_line)
        buttons.Add(self.analyze_button, 0, wx.RIGHT, 8)
        self.notes_button = wx.Button(panel, label="Edit preparation notes")
        self.notes_button.SetName("Edit preparation notes for the selected opening line")
        self.notes_button.Bind(wx.EVT_BUTTON, self._edit_notes)
        buttons.Add(self.notes_button, 0, wx.RIGHT, 8)
        self.delete_button = wx.Button(panel, label="Delete selected line")
        self.delete_button.SetName("Delete the selected saved repertoire line")
        self.delete_button.Bind(wx.EVT_BUTTON, self._delete_selected)
        buttons.Add(self.delete_button, 0, wx.RIGHT, 8)
        close = wx.Button(panel, wx.ID_OK, "Close")
        close.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK))
        buttons.Add(close, 0)
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)
        self._refresh()
        self.search.SetFocus()

    def _refresh(self, _event=None):
        color = (None, "white", "black")[max(0, min(2, self.color_filter.GetSelection()))]
        self._visible = self.database.get_repertoire_entries(self.search.GetValue(), color)
        self.list.DeleteAllItems()
        self.details.SetValue(
            f"{len(self._visible)} saved repertoire line(s). Select a row to read the complete move sequence, "
            "preparation notes, and practice statistics. Use Add line by SAN to create a line here, or open a saved "
            "game and use Save opening line on its board. Analyze selected line on board opens its final position "
            "in the full analysis workspace."
        )
        has_selection = self.list.GetFirstSelected() != -1
        self.practice_button.Enable(has_selection)
        self.analyze_button.Enable(has_selection and _analysis_engine_configured(self.database))
        self.notes_button.Enable(has_selection)
        self.delete_button.Enable(has_selection)
        for item in self._visible:
            row = self.list.InsertItem(self.list.GetItemCount(), item["name"])
            for column, value in enumerate((item["eco"] or "", item["color"].title(),
                                            str(len(item["moves_san"])), str(item.get("practice_count", 0))), 1):
                self.list.SetItem(row, column, value)
            self.list.SetItemData(row, item["id"])

    def _add_line(self, _event):
        dialog = ManualOpeningLineDialog(self)
        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            return
        values = dialog.get_values()
        dialog.Destroy()
        try:
            entry_id = self.database.save_repertoire_line(
                values["name"], values["color"], values["moves_san"], eco=values["eco"]
            )
        except ValueError as exc:
            wx.MessageBox(str(exc), "Opening line could not be saved", wx.OK | wx.ICON_ERROR, self)
            return
        self._refresh()
        index = next((i for i, item in enumerate(self._visible) if item["id"] == entry_id), -1)
        if index >= 0:
            self.list.SetItemState(index, wx.LIST_STATE_SELECTED, wx.LIST_STATE_SELECTED)
            self._select(type("Selection", (), {"GetIndex": lambda _self: index})())

    def _select(self, event):
        index = event.GetIndex()
        if not 0 <= index < len(self._visible):
            return
        item = self._visible[index]
        self.practice_button.Enable(True)
        self.analyze_button.Enable(_analysis_engine_configured(self.database))
        self.notes_button.Enable(True)
        self.delete_button.Enable(True)
        turns = []
        for ply in range(0, len(item["moves_san"]), 2):
            fullmove = ply // 2 + 1
            white_move = item["moves_san"][ply]
            black_move = item["moves_san"][ply + 1] if ply + 1 < len(item["moves_san"]) else None
            turns.append(f"{fullmove}. {white_move}" + (f" {black_move}" if black_move else ""))
        self.details.SetValue(f"{item['name']} ({item['color']}; ECO {item['eco'] or 'not recorded'}). "
                              f"Practice sessions: {item.get('practice_sessions', 0)}; completed: {item.get('completed_practices') or 0}; "
                              f"moves tried: {item.get('practiced_moves') or 0}; errors: {item.get('practice_errors') or 0}. "
                              f"Notes: {item.get('notes') or 'none'}. "
                              + " ".join(turns))

    def _selected_entry(self):
        index = self.list.GetFirstSelected()
        return self._visible[index] if 0 <= index < len(self._visible) else None

    def _edit_notes(self, _event):
        item = self._selected_entry()
        if not item:
            wx.MessageBox("Select an opening line first.", "No line selected", wx.OK | wx.ICON_INFORMATION, self)
            return
        dialog = OpeningNotesDialog(self, item["name"], item.get("notes", ""))
        if dialog.ShowModal() == wx.ID_OK:
            try:
                self.database.update_repertoire_notes(item["id"], dialog.value.GetValue())
            except (ValueError, KeyError) as exc:
                wx.MessageBox(str(exc), "Could not save opening notes", wx.OK | wx.ICON_ERROR, self)
        dialog.Destroy()
        self._refresh()

    def _practice_selected(self, _event):
        item = self._selected_entry()
        if not item:
            wx.MessageBox("Select an opening line first.", "No line selected", wx.OK | wx.ICON_INFORMATION, self)
            return
        dialog = OpeningPracticeDialog(self, item, self.database)
        dialog.ShowModal()
        dialog.Destroy()
        self._refresh()

    def _analyze_selected_line(self, _event=None):
        item = self._selected_entry()
        if not item:
            wx.MessageBox("Select an opening line first.", "No line selected", wx.OK | wx.ICON_INFORMATION, self)
            return
        if not _analysis_engine_configured(self.database):
            wx.MessageBox(
                "Configure a local or cloud analysis engine in Settings → Engine & analysis before opening the analysis board.",
                "Engine required", wx.OK | wx.ICON_INFORMATION, self,
            )
            return
        board = chess.Board()
        try:
            for san in item["moves_san"]:
                board.push_san(san)
        except (ValueError, TypeError) as exc:
            wx.MessageBox(f"This saved line is invalid and cannot be opened on the board: {exc}",
                          "Invalid saved line", wx.OK | wx.ICON_ERROR, self)
            return
        frame = self.GetParent()
        while frame is not None and not callable(getattr(frame, "_open_board_editor", None)):
            frame = frame.GetParent()
        if frame is None:
            wx.MessageBox(
                "The analysis board is unavailable from this study window. Reopen My study lines from the main library.",
                "Analysis board unavailable", wx.OK | wx.ICON_ERROR, self,
            )
            return
        moves_san = list(item["moves_san"])
        self.EndModal(wx.ID_OK)
        wx.CallAfter(lambda: frame._open_board_editor(
            None, initial_fen=chess.STARTING_FEN, initial_moves_san=moves_san,
        ))

    def _delete_selected(self, _event):
        index = self.list.GetFirstSelected()
        if index == -1:
            wx.MessageBox("Select a repertoire line first.", "No line selected", wx.OK | wx.ICON_INFORMATION, self)
            return
        item = self._visible[index]
        if wx.MessageBox(f"Delete the saved {item['color']} line {item['name']}?", "Delete repertoire line",
                         wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self) != wx.YES:
            return
        self.database.delete_repertoire_entry(item["id"])
        self._refresh()


class OpeningExplorerDialog(AccessibleDialog):
    """Searchable, keyboard-accessible opening results from saved games."""

    def __init__(self, parent, records, username):
        super().__init__(parent, title="Opening explorer", size=(820, 560))
        self.records = records
        self.username = username.strip()
        self._visible_records = []
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label=(
            f"Opening results for {username or 'the configured player'}; openings are inferred from actual moves "
            "when PGN tags are missing. Results and average opponent rating are grouped by color. "
            "Select an opening to review its theory line, then choose Save selected theory line. "
            "Find saved lines in My study lines and practice them on the chessboard."
        )),
                 0, wx.ALL | wx.EXPAND, 8)
        self.search = wx.TextCtrl(panel, style=wx.TE_PROCESS_ENTER)
        self.search.SetName("Search openings by name or ECO code")
        self.search.SetHint("Search opening name or ECO code")
        self.search.Bind(wx.EVT_TEXT_ENTER, self._refresh)
        self.search.Bind(wx.EVT_TEXT, self._refresh)
        root.Add(self.search, 0, wx.ALL | wx.EXPAND, 8)
        self.list = wx.ListCtrl(panel, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        self.list.SetName("Opening repertoire results")
        for index, (label, width) in enumerate((("Opening", 260), ("ECO", 70), ("Color", 90), ("Games", 70), ("Score", 90), ("Last played", 110))):
            self.list.InsertColumn(index, label, width=width)
        self.list.Bind(wx.EVT_LIST_ITEM_SELECTED, self._select)
        root.Add(self.list, 1, wx.ALL | wx.EXPAND, 8)
        self.details = wx.TextCtrl(panel, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.details.SetName("Selected opening results")
        self.details.SetMinSize((-1, 100))
        root.Add(self.details, 0, wx.ALL | wx.EXPAND, 8)
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        browse_theory = wx.Button(panel, label="Browse theoretical opening database…")
        browse_theory.SetName("Browse bundled theoretical openings")
        browse_theory.Bind(wx.EVT_BUTTON, self._browse_theory)
        buttons.Add(browse_theory, 0, wx.RIGHT, 8)
        saved_lines = wx.Button(panel, label="My study lines…")
        saved_lines.SetName("Open and practice my saved opening study lines")
        saved_lines.Bind(wx.EVT_BUTTON, self._browse_saved_lines)
        buttons.Add(saved_lines, 0, wx.RIGHT, 8)
        self.save_study_line_button = wx.Button(panel, label="Save selected theory line…")
        self.save_study_line_button.SetName(
            "Save the selected opening's validated theory line to My study lines"
        )
        self.save_study_line_button.Disable()
        self.save_study_line_button.Bind(wx.EVT_BUTTON, self._save_selected_study_line)
        buttons.Add(self.save_study_line_button, 0, wx.RIGHT, 8)
        close = wx.Button(panel, wx.ID_OK, "Close")
        close.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK))
        buttons.Add(close, 0)
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)
        self._refresh()
        self.search.SetFocus()

    def _browse_theory(self, _event):
        dialog = OpeningDatabaseDialog(self)
        dialog.ShowModal()
        dialog.Destroy()

    def _browse_saved_lines(self, _event):
        dialog = OpeningRepertoireDialog(self, self.GetParent().database)
        dialog.ShowModal()
        dialog.Destroy()

    def _save_selected_study_line(self, _event=None):
        index = self.list.GetFirstSelected()
        if not 0 <= index < len(self._visible_records):
            return
        item = self._visible_records[index]
        line = list(item.get("theory_line") or ())
        if not line:
            self.details.SetValue(
                "This opening has no matched theory line to save. Search the opening database or save a line from a reviewed game."
            )
            return
        database = self.GetParent().database
        try:
            existing = database.get_repertoire_entries(item["opening"], item["color"])
            duplicate = any(entry["moves_san"] == line for entry in existing)
            if duplicate:
                message = f"This {item['color']} line is already in My study lines."
            else:
                entry_id = database.save_repertoire_line(
                    item["opening"], item["color"], line, eco=item.get("eco")
                )
                message = f"Saved {item['opening']} for {item['color']} to My study lines as line {entry_id}."
        except (ValueError, KeyError, sqlite3.Error) as exc:
            message = f"Could not save the study line: {exc}"
        self.details.SetValue(self.details.GetValue() + "\n\n" + message)
        frame = self.GetParent()
        if callable(getattr(frame, "announce_to_screen_reader", None)):
            frame.announce_to_screen_reader(message)

    def _refresh(self, _event=None):
        term = self.search.GetValue().strip().casefold()
        self._visible_records = [record for record in self.records
                                 if not term or term in record["opening"].casefold()
                                 or term in (record["eco"] or "").casefold()]
        self.list.DeleteAllItems()
        if self._visible_records:
            self.details.SetValue(f"{len(self._visible_records)} opening record(s). Select a row for results by outcome, sample size, and the matching theory line.")
        elif not self.username:
            self.details.SetValue("Configure your Lichess username under Settings → Settings center → Lichess & live tab, or import PGNs that contain your exact player name. Then reopen this report.")
        else:
            self.details.SetValue(f"No saved games match {self.username} yet. Import your PGN files or Lichess game history; openings will be identified from moves even if the PGN has no Opening or ECO tags.")
        for record in self._visible_records:
            row = self.list.InsertItem(self.list.GetItemCount(), record["opening"])
            score = "No completed games" if record["score_percent"] is None else f"{record['score_percent']:.1f}%"
            values = (record["eco"] or "", record["color"].title(), str(record["games"]), score, record["last_played"] or "Unknown")
            for column, value in enumerate(values, 1):
                self.list.SetItem(row, column, value)
            self.list.SetItemData(row, row)
        self.save_study_line_button.Disable()
        if self.list.GetFirstSelected() >= 0:
            self.save_study_line_button.Enable(bool(
                self._visible_records[self.list.GetFirstSelected()].get("theory_line")
            ))

    def _select(self, event):
        index = event.GetIndex()
        if not 0 <= index < len(self._visible_records):
            return
        item = self._visible_records[index]
        self.save_study_line_button.Enable(bool(item.get("theory_line")))
        score = "unavailable: no completed games" if item["score_percent"] is None else f"{item['score_percent']:.1f}%"
        self.details.SetValue(
            f"{item['opening']}. ECO {item['eco'] or 'not recorded'}. Played as {item['color']}. "
            f"{item['games']} games: {item['wins']} wins, {item['draws']} draws, "
            f"{item['losses']} losses, {item['unfinished']} unfinished. Score: {score}. "
            f"Last played: {item['last_played'] or 'date unknown'}. "
            f"Average opponent rating: {item['average_opponent_rating'] or 'not recorded'}. "
            f"Bundled theory line: {' '.join(item.get('theory_line') or []) or 'No matching theory line was found.'}"
        )


class OpeningDatabaseDialog(AccessibleDialog):
    """Browse validated opening theory lines bundled with the application."""

    def __init__(self, parent):
        super().__init__(parent, title="Theoretical opening database", size=(1120, 760))
        self._visible = []
        self._selected_line = None
        self._selected_ply = 0
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(
            panel,
            label=("Search the bundled Lichess opening table by name or ECO. These reference lines are theory data; "
                   "they are separate from your saved repertoire, previous results, and Stockfish choices."),
        ), 0, wx.ALL | wx.EXPAND, 8)
        self.search = wx.TextCtrl(panel, style=wx.TE_PROCESS_ENTER)
        self.search.SetName("Search theoretical openings by name or ECO")
        self.search.SetHint("Opening name or ECO code")
        self.search.Bind(wx.EVT_TEXT_ENTER, self._refresh)
        self.search.Bind(wx.EVT_TEXT, self._refresh)
        root.Add(self.search, 0, wx.ALL | wx.EXPAND, 8)
        self.more_button = wx.Button(panel, label="Show more openings")
        self.more_button.SetName("Load the next page of theoretical openings")
        self.more_button.Bind(wx.EVT_BUTTON, self._load_next_page)
        root.Add(self.more_button, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.list = wx.ListCtrl(panel, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        self.list.SetName("Bundled theoretical opening lines")
        for index, (label, width) in enumerate((("ECO", 70), ("Opening", 470), ("Plies", 70))):
            self.list.InsertColumn(index, label, width=width)
        self.list.Bind(wx.EVT_LIST_ITEM_SELECTED, self._select)
        content = wx.BoxSizer(wx.HORIZONTAL)
        content.Add(self.list, 1, wx.ALL | wx.EXPAND, 8)
        board_column = wx.BoxSizer(wx.VERTICAL)
        self.board = ChessBoardPanel(panel, announce=self._announce_board_square,
                                     shortcut_pressed=self._handle_board_shortcut)
        self.board.SetName("Theoretical opening replay board; use arrow keys to explore squares")
        board_column.Add(self.board, 0, wx.ALL | wx.ALIGN_CENTER, 8)
        navigation = wx.BoxSizer(wx.HORIZONTAL)
        for label, name, handler in (
            ("First", "Go to opening start", self._first),
            ("Previous", "Previous opening move", self._previous),
            ("Next", "Next opening move", self._next),
            ("Last", "Go to opening end", self._last),
        ):
            button = wx.Button(panel, label=label)
            button.SetName(name)
            button.Bind(wx.EVT_BUTTON, handler)
            navigation.Add(button, 0, wx.ALL, 3)
        board_column.Add(navigation, 0, wx.ALIGN_CENTER | wx.BOTTOM, 6)
        shortcuts = wx.Button(panel, label="Keyboard shortcuts…")
        shortcuts.SetName("View and configure shared chessboard shortcuts")
        shortcuts.Bind(wx.EVT_BUTTON, lambda _event: _show_board_shortcuts(
            self, self.GetParent().database, self._announce_board_square
        ))
        board_column.Add(shortcuts, 0, wx.ALIGN_CENTER | wx.BOTTOM, 6)
        self.command_finder_button = _add_board_command_finder(panel, self, board_column, border=3)
        content.Add(board_column, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 6)
        root.Add(content, 1, wx.EXPAND)
        self.details = wx.TextCtrl(panel, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.details.SetName("Selected theoretical opening move line")
        self.details.SetMinSize((-1, 110))
        root.Add(self.details, 0, wx.ALL | wx.EXPAND, 8)
        close = wx.Button(panel, wx.ID_OK, "Close")
        close.SetDefault()
        close.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK))
        root.Add(close, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)
        self._refresh()
        self.search.SetFocus()

    def _refresh(self, _event=None):
        self._visible = []
        self._offset = 0
        self.list.DeleteAllItems()
        self._load_page()

    def _load_next_page(self, _event=None):
        self._load_page()

    def _load_page(self):
        page = search_openings(self.search.GetValue(), limit=200, offset=self._offset)
        self._visible.extend(page)
        for line in page:
            row = self.list.InsertItem(self.list.GetItemCount(), line.eco)
            self.list.SetItem(row, 1, line.name)
            self.list.SetItem(row, 2, str(len(line.moves_san)))
            self.list.SetItemData(row, row)
        self._offset += len(page)
        self.more_button.Enable(len(page) == 200)
        self.details.SetValue(
            f"{len(self._visible)} bundled opening line(s) shown. "
            f"{'Choose Show more openings for the next page. ' if len(page) == 200 else 'No more matching lines. ' }"
            "Select a row to read its SAN moves. Source: Lichess chess-openings, CC0."
        )

    def _select(self, event):
        index = event.GetIndex()
        if not 0 <= index < len(self._visible):
            return
        line = self._visible[index]
        self._selected_line = line
        self._selected_ply = 0
        self._show_ply(0)
        turns = []
        for ply in range(0, len(line.moves_san), 2):
            move_number = ply // 2 + 1
            white_move = line.moves_san[ply]
            black_move = line.moves_san[ply + 1] if ply + 1 < len(line.moves_san) else None
            turns.append(f"{move_number}. {white_move}" + (f" {move_number}... {black_move}" if black_move else ""))
        line_text = " ".join(turns) if turns else "No moves are stored for this entry."
        self.details.SetValue(
            f"{line.name}. ECO {line.eco}. {len(line.moves_san)} plies. "
            f"Theory line: {line_text} Source: Lichess chess-openings, CC0."
        )

    def _show_ply(self, ply):
        line = self._selected_line
        if line is None:
            return
        board = chess.Board()
        last_move = None
        for san in line.moves_san[:ply]:
            last_move = board.parse_san(san)
            board.push(last_move)
        self._selected_ply = ply
        self.board.set_position(board.fen(), last_move)
        if ply and last_move is not None:
            san = line.moves_san[ply - 1]
            parent = self.GetParent()
            move = _spoken_move(parent.database, san) if hasattr(parent, "database") else san
            self._announce_board_square(f"Opening position {ply} of {len(line.moves_san)}. {move}.")
        else:
            self._announce_board_square(f"Opening starting position. {line.name}.")

    def _announce_board_square(self, message):
        announce = getattr(self.GetParent(), "announce_to_screen_reader", None)
        if announce:
            announce(message)

    def _previous(self, _event=None):
        if self._selected_line:
            self._show_ply(max(0, self._selected_ply - 1))

    def _next(self, _event=None):
        if self._selected_line:
            self._show_ply(min(len(self._selected_line.moves_san), self._selected_ply + 1))

    def _first(self, _event=None):
        self._show_ply(0)

    def _last(self, _event=None):
        if self._selected_line:
            self._show_ply(len(self._selected_line.moves_san))

    def _handle_board_shortcut(self, event):
        callbacks = {"previous": self._previous, "next": self._next,
                     "first": self._first, "last": self._last}
        shortcut = _event_shortcut(event)
        database = getattr(self.GetParent(), "database", None)
        if database and _board_shortcut_matches(database, "command_palette", shortcut):
            _open_command_palette(self)
            return True
        for action, callback in callbacks.items():
            saved = (database.get_setting(f"keyboard.board.{action}", BOARD_SHORTCUT_DEFAULTS[action])
                     if database else BOARD_SHORTCUT_DEFAULTS[action])
            try:
                saved = _normalize_shortcut(saved)
            except ValueError:
                saved = BOARD_SHORTCUT_DEFAULTS[action]
            if shortcut == saved:
                callback()
                return True
        return False


class GameFiltersDialog(AccessibleDialog):
    """Accessible result/date/rating filters and safe fixed sort choices."""

    def __init__(self, parent, current, database=None):
        super().__init__(parent, title="Filter saved games", size=(560, 680))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label="Ratings match either player. Date formats YYYY-MM-DD and YYYY.MM.DD are accepted."),
                 0, wx.ALL | wx.EXPAND, 10)
        self.result = wx.Choice(panel, choices=["All results", "White won", "Draw", "Black won", "Unfinished"])
        result_values = (None, "1-0", "1/2-1/2", "0-1", "*")
        result_value = current.get("result")
        self.result.SetSelection(result_values.index(result_value) if result_value in result_values else 0)
        self.result.SetName("Filter games by result")
        self._add_row(panel, root, "Game result", self.result)
        rated_values = (None, True, False, "unknown")
        self.rated = wx.Choice(panel, choices=["All rating statuses", "Rated", "Unrated", "Rating status unknown"])
        rated_value = current.get("rated")
        self.rated.SetSelection(rated_values.index(rated_value) if rated_value in rated_values else 0)
        self.rated.SetName("Filter by explicit rated or unrated PGN status")
        self._add_row(panel, root, "Rated status", self.rated)
        self.reviewed = wx.Choice(
            panel, choices=["All review statuses", "Has saved Stockfish review", "No saved Stockfish review"],
        )
        self.reviewed.SetSelection({None: 0, True: 1, False: 2}.get(current.get("reviewed"), 0))
        self.reviewed.SetName("Filter games by whether a Stockfish move review is saved")
        self._add_row(panel, root, "Engine review", self.reviewed)
        self.date_from = wx.TextCtrl(panel, value=current.get("date_from") or "")
        self.date_from.SetName("Filter games on or after date")
        self._add_row(panel, root, "Start date", self.date_from)
        self.date_to = wx.TextCtrl(panel, value=current.get("date_to") or "")
        self.date_to.SetName("Filter games on or before date")
        self._add_row(panel, root, "End date", self.date_to)
        self.min_rating = wx.TextCtrl(panel, value="" if current.get("min_rating") is None else str(current["min_rating"]))
        self.min_rating.SetName("Minimum rating for either player")
        self._add_row(panel, root, "Minimum rating", self.min_rating)
        self.max_rating = wx.TextCtrl(panel, value="" if current.get("max_rating") is None else str(current["max_rating"]))
        self.max_rating.SetName("Maximum rating for either player")
        self._add_row(panel, root, "Maximum rating", self.max_rating)
        self.time_control = wx.TextCtrl(panel, value=current.get("time_control") or "")
        self.time_control.SetName("Filter by time control")
        self._add_row(panel, root, "Time control contains", self.time_control)
        self.player_color = wx.Choice(panel, choices=["Any color", "My games as White", "My games as Black"])
        color_values = (None, "white", "black")
        color_value = current.get("player_color")
        self.player_color.SetSelection(color_values.index(color_value) if color_value in color_values else 0)
        self.player_color.SetName("Filter by my color")
        self._add_row(panel, root, "My color", self.player_color)
        self.tags = [""] + (database.list_game_tags() if database else [])
        self.tag = wx.Choice(panel, choices=["All tags"] + self.tags[1:])
        selected_tag = current.get("tag")
        self.tag.SetSelection(self.tags.index(selected_tag) if selected_tag in self.tags else 0)
        self.tag.SetName("Filter by game tag")
        self._add_row(panel, root, "Tag", self.tag)
        self.collections = database.get_collections() if database else []
        self._collection_ids = [None] + [item["id"] for item in self.collections]
        self.collection = wx.Choice(panel, choices=["All collections"] + [item["name"] for item in self.collections])
        selected_collection = current.get("collection_id")
        self.collection.SetSelection(self._collection_ids.index(selected_collection)
                                     if selected_collection in self._collection_ids else 0)
        self.collection.SetName("Filter by game collection")
        self._add_row(panel, root, "Collection", self.collection)
        self.tournaments = database.get_tournaments() if database else []
        self._tournament_ids = [None] + [item["id"] for item in self.tournaments]
        self.tournament = wx.Choice(panel, choices=["All tournaments"] + [item["name"] for item in self.tournaments])
        selected_tournament = current.get("tournament_id")
        self.tournament.SetSelection(self._tournament_ids.index(selected_tournament)
                                    if selected_tournament in self._tournament_ids else 0)
        self.tournament.SetName("Filter by tournament")
        self._add_row(panel, root, "Tournament", self.tournament)
        self.sort = wx.Choice(panel, choices=["Newest first", "Oldest first", "White player", "Black player", "Highest rating", "Result", "Opening"])
        sort_values = ("date_desc", "date_asc", "white", "black", "rating_desc", "result", "opening")
        self.sort.SetSelection(sort_values.index(current.get("sort_by", "date_desc")))
        self.sort.SetName("Sort saved games")
        self._add_row(panel, root, "Sort order", self.sort)
        buttons = wx.StdDialogButtonSizer()
        apply_button = wx.Button(panel, wx.ID_OK, "Apply filters")
        apply_button.SetDefault()
        buttons.AddButton(apply_button)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        panel.SetSizer(root)

    @staticmethod
    def _add_row(parent, sizer, label, control):
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(parent, label=label), 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        row.Add(control, 2)
        sizer.Add(row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)

    def _apply_command_filters(self):
        self.EndModal(wx.ID_OK)

    def get_filters(self):
        result_values = (None, "1-0", "1/2-1/2", "0-1", "*")
        sort_values = ("date_desc", "date_asc", "white", "black", "rating_desc", "result", "opening")

        def rating_value(control):
            value = control.GetValue().strip()
            if not value:
                return None
            try:
                return int(value)
            except ValueError as exc:
                raise ValueError("Ratings must be whole numbers between 0 and 4000.") from exc

        return {
            "result": result_values[self.result.GetSelection()],
            "rated": (None, True, False, "unknown")[self.rated.GetSelection()],
            "reviewed": (None, True, False)[self.reviewed.GetSelection()],
            "date_from": self.date_from.GetValue().strip() or None,
            "date_to": self.date_to.GetValue().strip() or None,
            "min_rating": rating_value(self.min_rating),
            "max_rating": rating_value(self.max_rating),
            "time_control": self.time_control.GetValue().strip() or None,
            "player_color": (None, "white", "black")[self.player_color.GetSelection()],
            "tag": self.tags[self.tag.GetSelection()] or None,
            "collection_id": self._collection_ids[self.collection.GetSelection()],
            "tournament_id": self._tournament_ids[self.tournament.GetSelection()],
            "sort_by": sort_values[self.sort.GetSelection()],
        }


class ChessIntelligenceDialog(AccessibleDialog):
    """Accessible hub for local move prediction, personalization, and study insights."""

    def __init__(self, parent, database, *, game=None, fen=None, position_board=None, position_ply=None):
        super().__init__(parent, title="On-device chess intelligence", size=(880, 690))
        self.database = database
        self.game = game
        self.position_ply = position_ply
        self.fen = fen or (position_board.fen() if position_board else chess.STARTING_FEN)
        self.position_board = position_board.copy(stack=True) if position_board else chess.Board(self.fen)
        self._prediction_busy = False
        self._targeted_exercise_generation_active = False
        self._profile_report_busy = False
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        intro = wx.StaticText(panel, label=(
            "Local move prediction, player-specific learning, personal review insights, and opponent preparation. "
            "Predictions describe patterns in the selected model or imported sample; Stockfish remains the position evaluator."
        ))
        intro.SetName("Overview of local chess intelligence features and the difference between predictions and engine analysis")
        root.Add(intro, 0, wx.ALL | wx.EXPAND, 12)
        if game:
            context = wx.StaticText(panel, label=(
                f"Game: {game.get('white') or 'Unknown'} versus {game.get('black') or 'Unknown'}; "
                f"prediction position: {self.position_board.fullmove_number}, "
                f"{'White' if self.position_board.turn else 'Black'} to move."
            ))
        else:
            context = wx.StaticText(panel, label="No saved-game position selected. Open Chess intelligence from a game board to predict moves at that position.")
        context.SetName("Selected game and chess position for human move predictions")
        root.Add(context, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)

        self.profiles = database.list_opponent_profiles(1000)
        self.profile_choice = wx.Choice(panel, choices=[
            f"{item['name']} · {item['games']} imported games" for item in self.profiles
        ])
        self.profile_choice.SetName("Select an imported player for personal modeling, training recommendations, and opponent preparation")
        if self.profiles:
            selected_name = None
            if game:
                selected_name = game.get("white") if self.position_board.turn else game.get("black")
            selected = next((i for i, item in enumerate(self.profiles)
                             if selected_name and item["name"].casefold() == selected_name.casefold()), 0)
            self.profile_choice.SetSelection(selected)
        else:
            self.profile_choice.Disable()
        player_row = wx.BoxSizer(wx.HORIZONTAL)
        player_row.Add(wx.StaticText(panel, label="Player from imported games"), 0,
                       wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        player_row.Add(self.profile_choice, 1)
        root.Add(player_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self.model_status = wx.StaticText(panel, label="Import at least 50 usable games to create a personalized bot.")
        self.model_status.SetName("Selected player's local model readiness, game count, and learned style summary")
        root.Add(self.model_status, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)

        self.maia_settings_button = wx.Button(panel, label="Configure Maia-3 and automatic learning…")
        self.maia_settings_button.SetName(
            "Open unified settings for Maia-3 engine, model, rating, automatic predictions, and player-model updates"
        )
        self.maia_settings_button.Bind(wx.EVT_BUTTON, self._open_model_settings)
        root.Add(self.maia_settings_button, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        note = wx.StaticText(panel, label=(
            "Maia-3 setup and automatic model-learning preferences are shared application settings. "
            "This workspace uses the saved settings; its first Maia prediction may download and cache model weights."
        ))
        note.SetName("Location of shared Maia-3 settings and first-run model download behavior")
        root.Add(note, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)

        self.report = wx.TextCtrl(panel, value=(
            "Choose a feature below. Results are shown here as readable text and can be reviewed with normal screen-reader commands."
        ), style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.report.SetName("Read-only results for human move predictions, player style, training plan, opponent preparation, and mistake profile")
        root.Add(self.report, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        actions = wx.FlexGridSizer(rows=1, cols=3, vgap=4, hgap=8)
        for column in range(3):
            actions.AddGrowableCol(column, 1)
        self._profile_action_buttons = {}
        action_groups = (
            ("Predict moves", (
                ("Configure Maia-3 model…", "Open shared settings for Maia-3 and automatic model learning", self._open_model_settings),
                ("Predict with Maia-3", "Ask the optional Maia-3 human move model to rank legal moves for the selected position", self._predict_maia),
                ("Predict from player model", "Rank legal moves using the selected player's locally learned style model", self._predict_player),
            )),
            ("Train and practice", (
                ("Create/update player model", "Train or update the selected player's local move-preference model", self._train_player),
                ("Personal training plan", "Summarize this player's saved review errors and recommend training themes", self._show_training_plan),
                ("Create targeted exercises", "Create chess exercises from the selected player's reviewed critical moves", self._create_targeted_exercises),
                ("Practice player's exercises", "Open Training workspace filtered to exercises where this player is to move", self._practice_player_exercises),
            )),
            ("Player preparation and reports", (
                ("Prepare against player", "Show opening and game tendencies from this player's imported games", self._prepare_opponent),
                ("Mistake pattern profile", "Summarize mistake, inaccuracy, blunder, and missed-win patterns in saved reviews", self._show_mistake_profile),
                ("Progress trend", "Compare recent reviewed-game performance with the player's earlier baseline", self._show_player_progress),
            )),
        )
        for heading, commands in action_groups:
            group = wx.StaticBoxSizer(wx.VERTICAL, panel, heading)
            group_actions = wx.WrapSizer(wx.HORIZONTAL)
            for title, accessible, handler in commands:
                button = wx.Button(panel, label=title)
                button.SetName(accessible)
                button.Bind(wx.EVT_BUTTON, handler)
                if handler.__name__ in {
                    "_predict_player", "_train_player", "_show_training_plan",
                    "_create_targeted_exercises", "_practice_player_exercises",
                    "_prepare_opponent", "_show_mistake_profile", "_show_player_progress",
                }:
                    self._profile_action_buttons[handler.__name__] = (button, accessible)
                if title == "Predict with Maia-3":
                    self.maia_button = button
                elif title == "Create/update player model":
                    self.player_train_button = button
                group_actions.Add(button, 0, wx.ALL, 4)
            group.Add(group_actions, 0, wx.EXPAND | wx.ALL, 2)
            actions.Add(group, 1, wx.EXPAND)
        close = wx.Button(panel, wx.ID_CANCEL, "Close")
        close.SetName("Close on-device chess intelligence")
        action_footer = wx.BoxSizer(wx.HORIZONTAL)
        action_footer.Add(actions, 1, wx.EXPAND | wx.RIGHT, 8)
        action_footer.Add(close, 0, wx.ALIGN_BOTTOM | wx.ALL, 4)
        root.Add(action_footer, 0, wx.EXPAND | wx.ALL, 6)
        panel.SetSizer(root)
        self.profile_choice.Bind(wx.EVT_CHOICE, self._update_model_status)
        self._update_model_status(None)

    def _show_report(self, text):
        self.report.ChangeValue(str(text))
        self.report.SetFocus()

    def _selected_profile(self):
        index = self.profile_choice.GetSelection()
        return self.profiles[index] if 0 <= index < len(self.profiles) else None

    def _selected_player_is_to_move(self, profile):
        if not self.game or self.position_ply is None:
            return True
        name = self.game.get("white") if self.position_board.turn else self.game.get("black")
        return bool(name and profile and name.casefold() == profile["name"].casefold())

    def _update_model_status(self, _event):
        profile = self._selected_profile()
        self.profile_choice.Enable(bool(self.profiles) and not self._profile_report_busy)
        if profile is None:
            self.model_status.SetLabel("Import player games to enable personalized models and reports.")
            for button, accessible in self._profile_action_buttons.values():
                button.SetName(f"{accessible}; unavailable until a player from imported games is selected")
                button.Disable()
            return
        training_game_count = self.database.player_style_training_game_count(profile["name"])
        can_train = training_game_count >= MIN_GAMES_FOR_STYLE_MODEL
        model = self.database.get_player_style_model(profile["name"])
        player_to_move = self._selected_player_is_to_move(profile)
        for method_name, (button, accessible) in self._profile_action_buttons.items():
            enabled = True
            reason = ""
            if self._profile_report_busy and method_name in {
                "_show_training_plan", "_prepare_opponent", "_show_mistake_profile", "_show_player_progress"
            }:
                enabled = False
                reason = "a player report is being prepared"
            elif method_name == "_train_player" and not can_train:
                enabled = False
                reason = (
                    f"Import {MIN_GAMES_FOR_STYLE_MODEL - training_game_count} more games with moves; "
                    f"training requires at least {MIN_GAMES_FOR_STYLE_MODEL} usable games"
                )
            elif method_name == "_predict_player":
                if model is None:
                    enabled = False
                    reason = "create a current player-style model first; training requires at least 50 usable games"
                elif not player_to_move:
                    enabled = False
                    reason = "the selected player is not the player to move in this position"
            elif method_name == "_create_targeted_exercises" and self._targeted_exercise_generation_active:
                enabled = False
                reason = "targeted exercise generation is already running"
            button.SetName(accessible if enabled else f"{accessible}; unavailable because {reason}")
            button.Enable(enabled)
        if model:
            style = classify_player_style(model)
            state = "Current local model"
            self.model_status.SetLabel(
                f"{profile['name']} · {training_game_count} games with moves · {state} "
                f"({model['games']} usable games) · {style['title']}: {style['summary']}"
            )
        elif profile["model_stale"]:
            self.model_status.SetLabel(
                f"{profile['name']} · {training_game_count} games with moves · new imports detected; "
                "retrain to refresh the model."
            )
        elif not can_train:
            needed = MIN_GAMES_FOR_STYLE_MODEL - training_game_count
            self.model_status.SetLabel(
                f"{profile['name']} · {training_game_count} games with moves · import {needed} more "
                f"game(s). The learner needs at least {MIN_GAMES_FOR_STYLE_MODEL} usable games."
            )
        else:
            self.model_status.SetLabel(
                f"{profile['name']} · {training_game_count} games with moves · no local model yet; "
                "create one when ready. The learner validates usable games during training."
            )

    def _predict_player(self, _event):
        profile = self._selected_profile()
        if not profile:
            self._show_report("Select a player from your imported games first.")
            return
        if not self._selected_player_is_to_move(profile):
            self._show_report("The selected player is not the player to move in this saved-game position. Select the player whose turn it is.")
            return
        model = self.database.get_player_style_model(profile["name"])
        if model is None:
            self._show_report("This player has no current model. Create or update it first. The model requires at least 50 usable games.")
            return
        predictions = rank_human_moves(model, self.fen)
        lines = [f"Move preferences learned from {profile['name']}'s imported games at this position:"]
        lines.extend(f"{item['rank']}. {item['san']} · {item['preference_percent']}% relative preference"
                     for item in predictions)
        lines.append("These percentages are normalized model scores over legal moves in this position, not calibrated odds of the player choosing them.")
        self._show_report("\n".join(lines))

    def _predict_maia(self, _event):
        if self._prediction_busy:
            return
        path = _maia3_executable(self.database)
        if not path or not Path(path).is_file():
            self._show_report("Maia-3 is not configured. Use Configure Maia-3 model or Settings → Settings center → On-device intelligence.")
            return
        model = self.database.get_setting("ml.maia3.model", "maia3-5m") or "maia3-5m"
        try:
            elo = max(400, min(3000, int(self.database.get_setting("ml.maia3.elo", "1500"))))
        except ValueError:
            elo = 1500
        self._prediction_busy = True
        self.maia_button.Disable()
        self._show_report("Starting Maia-3 on CPU. Its first use may download the model and take longer; later predictions use the local cache…")
        fen = self.fen
        board = self.position_board.copy(stack=True)

        def work():
            predictor = Maia3Predictor(path, model=model, elo=elo)
            try:
                predictions = predictor.predict(board, count=5)
                result = (predictions, None)
            except Exception as exc:
                log.exception("Maia-3 human-move prediction failed")
                result = (None, str(exc))
            finally:
                predictor.close()
            wx.CallAfter(self._finish_maia_prediction, fen, result)

        threading.Thread(target=work, name="maia3-local-prediction", daemon=True).start()

    def _open_model_settings(self, _event=None):
        target = self.GetParent()
        while target is not None and not callable(getattr(target, "_show_settings_center", None)):
            target = target.GetParent() if callable(getattr(target, "GetParent", None)) else None
        if target is None:
            self._show_report("Open Settings → Settings center → On-device intelligence to configure Maia-3.")
            return
        self.EndModal(wx.ID_CANCEL)
        wx.CallAfter(target._show_settings_center, None, "On-device intelligence")

    def _finish_maia_prediction(self, fen, result):
        if self.IsBeingDeleted():
            return
        self._prediction_busy = False
        self.maia_button.Enable()
        predictions, error = result
        if fen != self.fen:
            return
        if error:
            self._show_report(f"Maia-3 prediction failed: {error}")
        elif not predictions:
            self._show_report("Maia-3 returned no legal move predictions for this position.")
        else:
            self._show_report("Maia-3 human-like move ranking (not Stockfish evaluation):\n" +
                                 "\n".join(f"{item['rank']}. {item['san']}" for item in predictions) +
                                 "\n\nThe first run may download the selected model; subsequent use is local from its cache.")

    def _train_player(self, _event):
        profile = self._selected_profile()
        if not profile:
            return
        dialog = OpponentStyleTrainingDialog(self, self.database, player_name=profile["name"])
        dialog.ShowModal()
        dialog.Destroy()
        self.profiles = self.database.list_opponent_profiles(1000)
        self.profile_choice.SetItems([f"{item['name']} · {item['games']} imported games" for item in self.profiles])
        selected = next((i for i, item in enumerate(self.profiles)
                         if item["name"].casefold() == profile["name"].casefold()), 0)
        if self.profiles:
            self.profile_choice.SetSelection(selected)
        self._update_model_status(None)

    def _start_profile_report(self, builder):
        profile = self._selected_profile()
        if not profile:
            self._show_report("Select a player from your imported games first.")
            return
        if self._profile_report_busy:
            return
        context = {
            "profile": dict(profile),
            "game": dict(self.game) if self.game else None,
            "position_ply": self.position_ply,
            "fen": self.fen,
            "player_to_move": self._selected_player_is_to_move(profile),
        }
        self._profile_report_busy = True
        self._update_model_status(None)
        self._show_report(f"Preparing report for {profile['name']}…")

        def work():
            try:
                result = (builder(context), None)
            except Exception as exc:  # noqa: BLE001 - report failures are returned to the workspace.
                log.exception("Could not prepare chess intelligence report for %s", profile["name"])
                result = (None, str(exc))
            wx.CallAfter(self._finish_profile_report, profile["name"], result)

        threading.Thread(target=work, name="chess-intelligence-player-report", daemon=True).start()

    def _finish_profile_report(self, player_name, result):
        if self.IsBeingDeleted():
            return
        self._profile_report_busy = False
        self._update_model_status(None)
        report, error = result
        if error:
            self._show_report(f"Could not prepare report for {player_name}: {error}")
        else:
            self._show_report(report)

    def _show_training_plan(self, _event):
        self._start_profile_report(self._build_training_plan)

    def _build_training_plan(self, context):
        profile = context["profile"]
        summary = self.database.get_player_review_profile(profile["name"])
        if not summary["positions_reviewed"]:
            return (
                f"No saved Stockfish reviews for {profile['name']} yet. Analyze their imported games, then return here. "
                "Review-based recommendations are local and use saved engine classifications."
            )
            return
        counts = summary["classifications"]
        total_errors = sum(count for label, count in counts.items() if label in {
            "Inaccuracy threshold", "Mistake threshold", "Blunder threshold",
            "Missed winning opportunity", "Mate evaluation worsened"})
        lines = [f"Personal review-based training plan for {profile['name']}.",
                 f"Saved reviewed moves: {summary['positions_reviewed']}; critical/error moves: {total_errors}."]
        if counts:
            lines.append("Review classifications: " + "; ".join(f"{key}: {value}" for key, value in counts.items()) + ".")
        if summary["average_loss_cp"]:
            lines.append("Average centipawn loss by review label: " + "; ".join(
                f"{key}: {value}" for key, value in summary["average_loss_cp"].items()) + ".")
        if summary["reviewed_openings"]:
            lines.append("Most reviewed openings: " + "; ".join(
                f"{name} ({count} reviewed positions)" for name, count in summary["reviewed_openings"][:5]) + ".")
        themes = []
        if counts.get("Blunder threshold", 0) or counts.get("Missed winning opportunity", 0):
            themes.append("tactics and calculation")
        lines.append("Suggested focus: " + (", ".join(themes) if themes else "review the most frequent error labels") + ".")
        lines.append("Open Training workspace and practice the targeted exercises generated from these reviewed positions.")
        return "\n".join(lines)

    def _create_targeted_exercises(self, _event):
        profile = self._selected_profile()
        if not profile:
            self._show_report("Select a player from your imported games first.")
            return
        if self._targeted_exercise_generation_active:
            return
        player_name = profile["name"]
        self._targeted_exercise_generation_active = True
        button, accessible = self._profile_action_buttons["_create_targeted_exercises"]
        button.Disable()
        button.SetName(f"{accessible}; generating targeted exercises in the background")
        self._show_report(f"Creating validated exercises from {player_name}'s saved critical-move reviews…")

        def work():
            try:
                result = (self.database.generate_training_exercises_from_reviews(player=player_name, limit=100), None)
            except Exception as exc:
                log.exception("Could not create targeted training exercises for %s", player_name)
                result = (None, str(exc))
            wx.CallAfter(self._finish_targeted_exercises, player_name, result)

        threading.Thread(target=work, name="targeted-exercise-generation", daemon=True).start()

    def _finish_targeted_exercises(self, player_name, result):
        if self.IsBeingDeleted():
            return
        self._targeted_exercise_generation_active = False
        self._update_model_status(None)
        created, error = result
        if error:
            self._show_report(f"Could not create player-specific exercises: {error}")
        elif created:
            self._show_report(
                f"Created {created} new exercises from {player_name}'s saved critical-move reviews. "
                "Choose Practice player's exercises to open them filtered to this player. Existing exercises were preserved."
            )
        else:
            self._show_report(
                f"No new exercises created for {player_name}. Review some of that player's games first; "
                "existing positions were not duplicated."
            )

    def _practice_player_exercises(self, _event):
        profile = self._selected_profile()
        if not profile:
            self._show_report("Select a player from your imported games first.")
            return
        dialog = TrainingWorkspaceDialog(self, self.database, player=profile["name"])
        dialog.ShowModal()
        dialog.Destroy()

    def _prepare_opponent(self, _event):
        self._start_profile_report(self._build_opponent_preparation)

    def _build_opponent_preparation(self, context):
        return self.database.opponent_preparation_summary(context["profile"]["name"], limit=5000)

    def _show_mistake_profile(self, _event):
        self._start_profile_report(self._build_mistake_profile)

    def _build_mistake_profile(self, context):
        profile = context["profile"]
        summary = self.database.get_player_review_profile(profile["name"])
        counts = summary["classifications"]
        total = summary["positions_reviewed"]
        if not total:
            return f"No saved engine reviews for {profile['name']}. Analyze games to build a mistake profile."
        error_labels = ("Inaccuracy threshold", "Mistake threshold", "Blunder threshold",
                        "Missed winning opportunity", "Mate evaluation worsened")
        errors = sum(counts.get(label, 0) for label in error_labels)
        rate = round(100 * errors / total, 1)
        lines = [f"Historical mistake pattern for {profile['name']}.",
                 f"{errors} critical/error moves in {total} reviewed positions ({rate}%). This describes saved reviews; it does not predict a specific future mistake."]
        lines.extend(f"{label}: {counts[label]}" for label in error_labels if counts.get(label))
        if summary["average_loss_cp"]:
            lines.append("Mean loss by classification: " + "; ".join(
                f"{label}: {value} centipawns" for label, value in summary["average_loss_cp"].items()) + ".")
        model = self.database.get_player_style_model(profile["name"])
        game = context["game"]
        position_ply = context["position_ply"]
        if (game and model is not None and position_ply is not None and context["player_to_move"]):
            predictions = rank_human_moves(model, context["fen"], limit=3)
            saved = self.database.get_analysis_candidates(int(game["id"]), int(position_ply))
            if saved:
                depth = max(int(row["depth"]) for row in saved)
                saved = [row for row in saved if int(row["depth"]) == depth]
                mover = "White" if self.position_board.turn else "Black"
                scores = {}
                for row in saved:
                    score = row["score_cp"]
                    if score is None:
                        continue
                    perspective = str(row["perspective"] or "unknown").casefold()
                    scores[row["san"]] = int(score) if perspective == mover.casefold() else -int(score)
                if scores:
                    best = max(scores.values())
                    lines.append(f"Saved Stockfish comparison at depth {depth} for this position:")
                    for prediction in predictions:
                        score = scores.get(prediction["san"])
                        if score is None:
                            lines.append(f"Likely move {prediction['san']}: no saved Stockfish candidate score.")
                            continue
                        loss = max(0, best - score)
                        label = ("blunder-range risk" if loss >= 300 else
                                 "mistake-range risk" if loss >= 100 else
                                 "inaccuracy-range risk" if loss >= 50 else "close to best saved line")
                        lines.append(f"Likely move {prediction['san']}: about {loss} centipawns below the best saved line ({label}).")
                    lines.append("This is a fixed-depth comparison of saved candidates, not a prediction that a mistake will happen.")
                else:
                    lines.append("Saved analysis has no centipawn candidate scores for this position.")
            else:
                lines.append("No Stockfish candidate analysis is saved for this selected position. Analyze it first for an engine risk comparison.")
        lines.append("Generate targeted exercises to practice the reviewed critical positions.")
        return "\n".join(lines)

    def _show_player_progress(self, _event):
        self._start_profile_report(self._build_player_progress)

    def _build_player_progress(self, context):
        return self.database.player_progress_trend_report(context["profile"]["name"])


class OpponentStyleTrainingDialog(AccessibleDialog):
    """Train and inspect a local, lightweight per-player move-preference model."""

    def __init__(self, parent, database, player_name=None):
        super().__init__(parent, title="Train local opponent style model", size=(680, 390))
        self.database = database
        self.profiles = database.list_opponent_profiles(1000)
        self.cancel_event = None
        self._training = False
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label=(
            "Training uses every imported main-line game for the selected player. It learns move preferences "
            "locally with a small pure-Python ranking model; it does not use an LLM or send games online."
        )), 0, wx.ALL | wx.EXPAND, 12)
        labels = []
        for item in self.profiles:
            state = "model ready" if item["model_trained"] else "update model" if item["model_stale"] else "not trained"
            labels.append(f"{item['name']} · {item['games']} games · {state}")
        self.player = wx.Choice(panel, choices=labels)
        self.player.SetName("Choose a saved player whose games will train the local style model")
        if labels:
            chosen = next((index for index, profile in enumerate(self.profiles)
                           if player_name and profile["name"].casefold() == player_name.casefold()), 0)
            self.player.SetSelection(chosen)
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(panel, label="Player"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        row.Add(self.player, 1)
        root.Add(row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        self.status = wx.StaticText(panel, label="Choose a player and start training. New imports make its model due for an update.")
        self.status.SetName("Opponent model training progress and result")
        root.Add(self.status, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)
        self.progress = wx.Gauge(panel, range=100)
        self.progress.SetName("Percentage of saved games processed for the opponent model")
        root.Add(self.progress, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        controls = wx.BoxSizer(wx.HORIZONTAL)
        self.start_button = wx.Button(panel, label="Train or update model")
        self.start_button.SetName("Train a local move preference model from all imported games for this player")
        self.start_button.Bind(wx.EVT_BUTTON, self._start_training)
        controls.Add(self.start_button, 0, wx.RIGHT, 8)
        self.cancel_button = wx.Button(panel, label="Cancel training")
        self.cancel_button.SetName("Cancel local opponent model training")
        self.cancel_button.Disable()
        self.cancel_button.Bind(wx.EVT_BUTTON, self._cancel_training)
        controls.Add(self.cancel_button, 0, wx.RIGHT, 8)
        close = wx.Button(panel, wx.ID_CANCEL, "Close")
        close.SetDefault()
        controls.Add(close, 0)
        root.Add(controls, 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        panel.SetSizer(root)
        self.player.Bind(wx.EVT_CHOICE, self._update_eligibility)
        self._update_eligibility(None)
        if not labels:
            self.start_button.Disable()
            self.status.SetLabel("No imported player games found. Import PGN games before training a style model.")
        self.Bind(wx.EVT_CLOSE, self._on_close)

    def _update_eligibility(self, _event):
        index = self.player.GetSelection()
        if index < 0 or index >= len(self.profiles) or self._training:
            self.start_button.Disable()
            return
        profile = self.profiles[index]
        if profile["games"] < MIN_GAMES_FOR_STYLE_MODEL:
            needed = MIN_GAMES_FOR_STYLE_MODEL - profile["games"]
            self.start_button.Disable()
            self.status.SetLabel(
                f"{profile['name']}: {profile['games']} imported games; add {needed} more to reach the "
                f"{MIN_GAMES_FOR_STYLE_MODEL}-game minimum."
            )
        else:
            self.start_button.Enable(True)
            if profile["model_stale"]:
                self.status.SetLabel(f"{profile['name']} has new imported games. Retrain to refresh its playing style.")
            elif profile["model_trained"]:
                model = self.database.get_player_style_model(profile["name"])
                style = classify_player_style(model or {})
                self.status.SetLabel(f"{profile['name']} · current model · {style['title']}: {style['summary']}")
            else:
                self.status.SetLabel(f"Ready to create a local bot for {profile['name']} from {profile['games']} games.")

    def _start_training(self, _event):
        if self._training:
            return
        selected = self.player.GetSelection()
        if selected < 0 or selected >= len(self.profiles):
            return
        profile = self.profiles[selected]
        name, total_games = profile["name"], profile["games"]
        self._training = True
        self.cancel_event = threading.Event()
        self.start_button.Disable()
        self.player.Disable()
        self.cancel_button.Enable()
        self.progress.SetValue(0)
        self.status.SetLabel(f"Training {name} from {total_games} saved game(s)…")
        cancel = self.cancel_event

        def work():
            try:
                source_signature = self.database.player_style_signature(name)
                model = train_player_style(
                    self.database.iter_player_style_games(name), cancel=cancel,
                    progress=lambda games, positions: wx.CallAfter(
                        self._update_training_progress, name, games, positions, total_games
                    ),
                )
                if not model["positions"]:
                    raise ValueError("No legal move positions for this player were found in the saved games.")
                self.database.save_player_style_model(
                    name, model, expected_signature=source_signature
                )
                payload = (model, None)
            except StyleTrainingCancelled as exc:
                payload = (None, str(exc))
            except Exception as exc:
                log.exception("Local opponent style training failed for %s", name)
                payload = (None, str(exc))
            wx.CallAfter(self._finish_training, name, payload)

        threading.Thread(target=work, name="local-opponent-style-training", daemon=True).start()

    def _update_training_progress(self, name, games, positions, total_games):
        if self.IsBeingDeleted():
            return
        percentage = min(100, round(100 * games / max(1, total_games)))
        self.progress.SetValue(percentage)
        self.status.SetLabel(f"Training {name}: processed {games} of {total_games} games and {positions} move positions…")

    def _finish_training(self, name, payload):
        if self.IsBeingDeleted():
            return
        self._training = False
        self.cancel_event = None
        self.cancel_button.Disable()
        self.start_button.Enable()
        self.player.Enable()
        model, error = payload
        if error:
            self._update_eligibility(None)
            self.status.SetLabel(f"Training failed: {error}")
            return
        self.progress.SetValue(100)
        style = classify_player_style(model)
        self.status.SetLabel(
            f"Model ready for {name}: trained on {model['games']} games and {model['positions']} positions. "
            f"Style profile — {style['title']}: {style['summary']} New imports mark this bot for retraining."
        )
        self.profiles = self.database.list_opponent_profiles(1000)
        index = next((i for i, profile in enumerate(self.profiles)
                      if profile["name"].casefold() == name.casefold()), -1)
        if index >= 0:
            self.player.SetSelection(index)
        self._update_eligibility(None)

    def _cancel_training(self, _event):
        if self.cancel_event is not None:
            self.cancel_event.set()
            self.cancel_button.Disable()
            self.status.SetLabel("Cancellation requested; stopping after the current chess position…")

    def _on_close(self, event):
        if self._training:
            if self.cancel_event is not None:
                self.cancel_event.set()
            self.status.SetLabel("Cancellation requested. Please wait for training to stop before closing.")
            event.Veto()
            return
        event.Skip()


class LibraryMotifSearchDialog(AccessibleDialog):
    """Paged, background search for reproducible main-line chess motifs."""

    PAGE_SIZE = 100
    MOTIFS = ["check", "capture", "promotion", "castling", "fork", "pin", "discovered check"]

    def __init__(self, parent, database):
        super().__init__(parent, title="Search game library by move motif", size=(940, 590))
        self.database = database
        self._offset = 0
        self._working = False
        self._rows = []
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label=(
            "Search imported main lines for checks, captures, promotions, castling, forks, pins, or discovered checks. "
            "Fork and pin labels use explicit board-pattern heuristics; they are not engine judgments."
        )), 0, wx.ALL | wx.EXPAND, 10)
        filters = wx.BoxSizer(wx.HORIZONTAL)
        self.motif = wx.Choice(panel, choices=self.MOTIFS)
        self.motif.SetName("Choose the move motif to search for in the game library")
        filters.Add(wx.StaticText(panel, label="Move motif"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        filters.Add(self.motif, 0, wx.RIGHT, 16)
        self.player = wx.TextCtrl(panel, size=(240, -1))
        self.player.SetName("Optional player name filter for move motif results")
        filters.Add(wx.StaticText(panel, label="Player contains"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        filters.Add(self.player, 0, wx.RIGHT, 12)
        self.search_button = wx.Button(panel, label="Search")
        self.search_button.SetName("Search imported main lines for the selected motif")
        self.search_button.Bind(wx.EVT_BUTTON, self._start_search)
        filters.Add(self.search_button, 0)
        root.Add(filters, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.status = wx.TextCtrl(panel, style=wx.TE_READONLY)
        self.status.SetName("Move motif search status and selected occurrence details")
        root.Add(self.status, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.results = wx.ListCtrl(panel, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        self.results.SetName("Paged main-line move motif search results")
        for column, (label, width) in enumerate((("Date", 100), ("White", 170), ("Black", 170),
                                                  ("Move", 90), ("Result", 80), ("Game ID", 80))):
            self.results.InsertColumn(column, label, width=width)
        self.results.Bind(wx.EVT_LIST_ITEM_SELECTED, self._select)
        self.results.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self._open_game)
        root.Add(self.results, 1, wx.EXPAND | wx.ALL, 8)
        paging = wx.BoxSizer(wx.HORIZONTAL)
        self.previous = wx.Button(panel, label="Previous 100")
        self.previous.SetName("Show the previous page of move motif matches")
        self.previous.Bind(wx.EVT_BUTTON, self._previous)
        self.previous.Disable()
        paging.Add(self.previous, 0, wx.RIGHT, 8)
        self.page = wx.StaticText(panel, label="No results")
        paging.Add(self.page, 1, wx.ALIGN_CENTER_VERTICAL)
        self.next = wx.Button(panel, label="Next 100")
        self.next.SetName("Show the next page of move motif matches")
        self.next.Bind(wx.EVT_BUTTON, self._next)
        self.next.Disable()
        paging.Add(self.next, 0, wx.RIGHT, 8)
        close = wx.Button(panel, wx.ID_CLOSE, "Close")
        close.Bind(wx.EVT_BUTTON, lambda _event: self.Close())
        paging.Add(close, 0)
        root.Add(paging, 0, wx.EXPAND | wx.ALL, 10)
        panel.SetSizer(root)
        self.motif.SetSelection(0)
        self.motif.SetFocus()

    def _start_search(self, _event=None):
        if self._working:
            return
        self._offset = 0
        self._run_search()

    def _previous(self, _event=None):
        if not self._working and self._offset >= self.PAGE_SIZE:
            self._offset -= self.PAGE_SIZE
            self._run_search()

    def _next(self, _event=None):
        if not self._working and len(self._rows) == self.PAGE_SIZE:
            self._offset += self.PAGE_SIZE
            self._run_search()

    def _run_search(self):
        self._working = True
        self.search_button.Disable()
        self.previous.Disable()
        self.next.Disable()
        motif = self.MOTIFS[self.motif.GetSelection()]
        player = self.player.GetValue().strip()
        offset = self._offset
        self.status.ChangeValue(f"Searching for {motif} moves in the imported main lines…")

        def work():
            try:
                rows = self.database.search_game_motifs(motif, player=player, limit=self.PAGE_SIZE, offset=offset)
                error = None
            except Exception as exc:
                rows, error = [], str(exc)
            wx.CallAfter(self._finish_search, motif, rows, error)

        threading.Thread(target=work, name="library-motif-search", daemon=True).start()

    def _finish_search(self, motif, rows, error):
        if self.IsBeingDeleted():
            return
        self._working = False
        self.search_button.Enable()
        self._rows = rows
        self.results.DeleteAllItems()
        if error:
            self.status.ChangeValue(f"Motif search failed: {error}")
            self.page.SetLabel("Search failed")
            self.previous.Disable()
            self.next.Disable()
            return
        for index, item in enumerate(rows):
            row = self.results.InsertItem(index, item["date"] or "Unknown")
            for column, value in enumerate((item["white"] or "Unknown", item["black"] or "Unknown",
                                            f"{item['ply']}. {item['san']}", item["result"] or "*",
                                            str(item["id"])), 1):
                self.results.SetItem(row, column, value)
            self.results.SetItemData(row, index)
        self.page.SetLabel(f"Matches {self._offset + 1}–{self._offset + len(rows)}") if rows else self.page.SetLabel("No matches")
        self.previous.Enable(self._offset > 0)
        self.next.Enable(len(rows) == self.PAGE_SIZE)
        self.status.ChangeValue(
            f"Showing {len(rows)} {motif} match(es). Activate a row to open its saved game. "
            "Forks mean the moved piece attacks at least two higher-valued enemy pieces. Pins mean the move newly "
            "pins an opposing non-king piece. These are search heuristics, not engine evaluations."
        )

    def _select(self, event):
        index = event.GetIndex()
        if 0 <= index < len(self._rows):
            item = self._rows[index]
            self.status.ChangeValue(f"Game {item['id']}, move {item['ply']}: {item['san']}. "
                                    f"{item['white']} vs {item['black']}, {item['result'] or '*'}.")

    def _open_game(self, event):
        index = event.GetIndex()
        if 0 <= index < len(self._rows):
            frame = self.GetParent()
            frame._open_game_by_id(self._rows[index]["id"])


class PositionSearchDialog(AccessibleDialog):
    """Indexed exact-position search with aggregate game statistics."""

    PAGE_SIZE = 100

    def __init__(self, parent, database, *, initial_fen=chess.STARTING_FEN):
        super().__init__(parent, title="Search game library by position", size=(1160, 760),
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER | wx.MAXIMIZE_BOX)
        self.database = database
        self._offset = 0
        self._working = False
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        intro = wx.StaticText(panel, label=(
            "Search positions in saved games. The search matches piece placement, side to move, "
            "castling rights, and legal en-passant availability; move counters are ignored."
        ))
        root.Add(intro, 0, wx.ALL | wx.EXPAND, 10)
        self.fen = wx.TextCtrl(panel, value=initial_fen)
        self.fen.SetName("Standard chess FEN position to search in the library")
        self.fen.Bind(wx.EVT_TEXT, self._reset_page)
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(panel, label="Position FEN"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        row.Add(self.fen, 1)
        root.Add(row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        filters = wx.BoxSizer(wx.HORIZONTAL)
        self.min_rating = wx.TextCtrl(panel, size=(90, -1))
        self.min_rating.SetName("Minimum player rating for position search")
        filters.Add(wx.StaticText(panel, label="Minimum rating"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 5)
        filters.Add(self.min_rating, 0, wx.RIGHT, 14)
        self.max_rating = wx.TextCtrl(panel, size=(90, -1))
        self.max_rating.SetName("Maximum player rating for position search")
        filters.Add(wx.StaticText(panel, label="Maximum rating"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 5)
        filters.Add(self.max_rating, 0, wx.RIGHT, 14)
        self.rated = wx.Choice(panel, choices=["Any rated status", "Rated", "Unrated", "Status unknown"])
        self.rated.SetName("Filter position games by rated status")
        self.rated.Bind(wx.EVT_CHOICE, self._reset_page)
        filters.Add(wx.StaticText(panel, label="Rated status"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 5)
        filters.Add(self.rated, 0, wx.RIGHT, 12)
        self.result = wx.Choice(panel, choices=["Any result", "White win", "Draw", "Black win", "Unfinished"])
        self.result.SetName("Filter position games by result")
        self.result.Bind(wx.EVT_CHOICE, self._reset_page)
        filters.Add(wx.StaticText(panel, label="Result"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 5)
        filters.Add(self.result, 0, wx.RIGHT, 8)
        self.search_button = wx.Button(panel, label="Search position")
        self.search_button.SetName("Search the game library for this exact position")
        self.search_button.Bind(wx.EVT_BUTTON, self._start_search)
        filters.Add(self.search_button, 0)
        self.reference_tree_button = wx.Button(panel, label="Local continuation tree")
        self.reference_tree_button.SetName("Show next moves and results from this local game-library position")
        self.reference_tree_button.Bind(wx.EVT_BUTTON, self._show_local_reference_tree)
        filters.Add(self.reference_tree_button, 0, wx.LEFT, 8)
        root.Add(filters, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.min_rating.Bind(wx.EVT_TEXT, self._reset_page)
        self.max_rating.Bind(wx.EVT_TEXT, self._reset_page)
        type_row = wx.BoxSizer(wx.HORIZONTAL)
        type_row.Add(wx.StaticText(panel, label="Player contains"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        self.player = wx.TextCtrl(panel, size=(200, -1))
        self.player.SetName("Filter position results by either player's name")
        self.player.Bind(wx.EVT_TEXT, self._reset_page)
        type_row.Add(self.player, 0, wx.RIGHT, 16)
        type_row.Add(wx.StaticText(panel, label="Time control contains"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        self.time_control = wx.TextCtrl(panel, size=(220, -1))
        self.time_control.SetName("Filter position results by time control or game speed")
        self.time_control.Bind(wx.EVT_TEXT, self._reset_page)
        type_row.Add(self.time_control, 0, wx.RIGHT, 12)
        type_row.Add(wx.StaticText(panel, label="Leave blank for any game type"), 0, wx.ALIGN_CENTER_VERTICAL)
        root.Add(type_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.stats = wx.TextCtrl(panel, value="Enter a FEN and search.",
                                 style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.stats.SetName("Position search statistics including frequency, outcomes, and rating averages")
        self.stats.SetMinSize((-1, 105))
        root.Add(self.stats, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.results = wx.ListCtrl(panel, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        self.results.SetName("Games that reached the searched chess position")
        for col, (label, width) in enumerate((("Date", 100), ("White", 180), ("Black", 180),
                                               ("Result", 90), ("Ratings", 140), ("Opening", 230),
                                               ("Ply", 60), ("Rated", 80))):
            self.results.InsertColumn(col, label, width=width)
        self.results.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self._open_selected_game)
        root.Add(self.results, 1, wx.EXPAND | wx.ALL, 8)
        paging = wx.BoxSizer(wx.HORIZONTAL)
        self.previous = wx.Button(panel, label="Previous 100")
        self.previous.SetName("Show the previous page of position matches")
        self.previous.Bind(wx.EVT_BUTTON, self._previous_page)
        paging.Add(self.previous, 0, wx.RIGHT, 8)
        self.page = wx.StaticText(panel, label="No results")
        paging.Add(self.page, 1, wx.ALIGN_CENTER_VERTICAL)
        self.next = wx.Button(panel, label="Next 100")
        self.next.SetName("Show the next page of position matches")
        self.next.Bind(wx.EVT_BUTTON, self._next_page)
        paging.Add(self.next, 0)
        root.Add(paging, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        panel.SetSizer(root)
        self.previous.Disable()
        self.next.Disable()
        self.Bind(wx.EVT_CLOSE, self._on_close)
        self.fen.SetFocus()

    def _show_local_reference_tree(self, _event=None):
        try:
            board = chess.Board(self.fen.GetValue().strip())
            moves = self.database.position_move_tree(board.fen(), limit=30)
        except (ValueError, TypeError, sqlite3.Error) as exc:
            wx.MessageBox(str(exc), "Local reference tree unavailable", wx.OK | wx.ICON_ERROR, self)
            return
        if not moves:
            report = "No imported games reached this position and continued with a recorded move."
        else:
            report = "Local game-library continuations from the side-to-move perspective. These are historical results, not engine recommendations.\n\n"
            report += "\n".join(
                f"{index}. {item['san']}: {item['games']} games; {item['wins']} wins, {item['draws']} draws, "
                f"{item['losses']} losses, {item['unknown']} unfinished; average player rating "
                f"{item['average_rating'] or 'unknown'}"
                for index, item in enumerate(moves, 1)
            )
        TextDisplayDialog(self, "Local opening reference tree", report).ShowModal()

    def _reset_page(self, _event=None):
        self._offset = 0

    def _filters(self):
        def rating(control, label):
            text = control.GetValue().strip()
            if not text:
                return None
            try:
                value = int(text)
            except ValueError as exc:
                raise ValueError(f"{label} rating must be a whole number.") from exc
            if not 0 <= value <= 4000:
                raise ValueError(f"{label} rating must be between 0 and 4000.")
            return value
        rated = (None, True, False, "unknown")[self.rated.GetSelection()]
        result = (None, "1-0", "1/2-1/2", "0-1", "*")[self.result.GetSelection()]
        return {"min_rating": rating(self.min_rating, "Minimum"),
                "max_rating": rating(self.max_rating, "Maximum"),
                "rated": rated, "result": result,
                "time_control": self.time_control.GetValue().strip() or None,
                "player": self.player.GetValue().strip() or None}

    def _start_search(self, _event=None):
        if self._working:
            return
        try:
            fen = self.fen.GetValue().strip()
            filters = self._filters()
            chess.Board(fen)
        except (ValueError, TypeError) as exc:
            wx.MessageBox(str(exc), "Invalid position search", wx.OK | wx.ICON_ERROR, self)
            return
        self._working = True
        self.search_button.Disable()
        self.stats.ChangeValue("Searching indexed positions…")
        offset = self._offset

        def work():
            try:
                result = self.database.search_position(fen, limit=self.PAGE_SIZE, offset=offset, **filters)
                payload = (result, None)
            except Exception as exc:
                payload = (None, str(exc))
            wx.CallAfter(self._finish_search, payload)

        threading.Thread(target=work, name="chess-position-search", daemon=True).start()

    def _finish_search(self, payload):
        if self.IsBeingDeleted():
            return
        self._working = False
        self.search_button.Enable()
        result, error = payload
        if error:
            self.stats.ChangeValue(f"Position search failed: {error}")
            self.results.DeleteAllItems()
            return
        stats = result["stats"]
        time_text = ", ".join(f"{item['label']} ({item['games']})" for item in result["time_controls"]) or "none recorded"
        opening_text = ", ".join(f"{item['label']} ({item['games']})" for item in result["openings"]) or "none recorded"
        white_range = (f"{stats['minimum_white_rating']}–{stats['maximum_white_rating']}"
                       if stats["minimum_white_rating"] is not None else "unknown")
        black_range = (f"{stats['minimum_black_rating']}–{stats['maximum_black_rating']}"
                       if stats["minimum_black_rating"] is not None else "unknown")
        self.stats.ChangeValue(
            f"Position: {result['position_key']}\n"
            f"Reached {stats['occurrences']} times across {stats['games']} games. "
            f"Results: White wins {stats['white_wins']}, draws {stats['draws']}, "
            f"Black wins {stats['black_wins']}, unfinished {stats['unfinished']}. "
            f"Average ratings: White {stats['average_white_rating'] or 'unknown'}, "
            f"Black {stats['average_black_rating'] or 'unknown'}; rating ranges White {white_range}, Black {black_range}. "
            f"Rated: {stats['rated_games']}; unrated: {stats['unrated_games']}; "
            f"status unknown: {stats['status_unknown_games']}.\n"
            f"Most common time controls: {time_text}. Most common openings: {opening_text}."
        )
        self.results.DeleteAllItems()
        for item in result["occurrences"]:
            row = self.results.InsertItem(self.results.GetItemCount(), item.get("date") or "Unknown")
            self.results.SetItem(row, 1, item.get("white") or "Unknown")
            self.results.SetItem(row, 2, item.get("black") or "Unknown")
            self.results.SetItem(row, 3, item.get("result") or "*")
            white_elo, black_elo = item.get("white_elo"), item.get("black_elo")
            self.results.SetItem(row, 4, f"{white_elo or '?'} – {black_elo or '?'}")
            self.results.SetItem(row, 5, item.get("opening") or item.get("eco") or "Unknown")
            self.results.SetItem(row, 6, str(item["ply"]))
            self.results.SetItem(row, 7, "Rated" if item.get("rated") == 1 else
                                 "Unrated" if item.get("rated") == 0 else "Unknown")
            self.results.SetItemData(row, int(item["game_id"]))
        first = result["offset"]
        last = first + len(result["occurrences"])
        self.page.SetLabel(
            f"Matches {first + 1}–{last} of {stats['occurrences']} occurrences"
            if stats["occurrences"] else "No matching positions"
        )
        self.previous.Enable(first > 0)
        self.next.Enable(last < stats["occurrences"])

    def _next_page(self, _event):
        self._offset += self.PAGE_SIZE
        self._start_search()

    def _previous_page(self, _event):
        self._offset = max(0, self._offset - self.PAGE_SIZE)
        self._start_search()

    def _open_selected_game(self, event):
        game_id = self.results.GetItemData(event.GetIndex())
        game = self.database.get_game(game_id)
        if game:
            viewer = GameViewerDialog(self, game, self.database.get_game_moves(game_id), self.database)
            viewer.ShowModal()
            viewer.Destroy()

    def _on_close(self, event):
        parent = self.GetParent()
        if getattr(parent, "_position_search_dialog", None) is self:
            parent._position_search_dialog = None
        event.Skip()


class NewRecordingDialog(AccessibleDialog):
    """Collect the two player labels before a manually recorded game starts."""

    def __init__(self, parent):
        super().__init__(parent, title="Start manual game recording", size=(460, 210))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        self.white = wx.TextCtrl(panel, value="White player")
        self.white.SetName("White player name")
        self.black = wx.TextCtrl(panel, value="Black player")
        self.black.SetName("Black player name")
        for label, control in (("White player", self.white), ("Black player", self.black)):
            row = wx.BoxSizer(wx.HORIZONTAL)
            row.Add(wx.StaticText(panel, label=label), 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
            row.Add(control, 2)
            root.Add(row, 0, wx.EXPAND | wx.ALL, 10)
        buttons = wx.StdDialogButtonSizer()
        start = wx.Button(panel, wx.ID_OK, "Start recording")
        start.SetDefault()
        buttons.AddButton(start)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        panel.SetSizer(root)
        self.white.SetFocus()


class ManualRecordingDialog(AccessibleDialog):
    """Enter legal SAN moves, pause safely, and save the completed PGN."""

    def __init__(self, parent, database, session_id):
        session = database.get_recording(session_id)
        if session is None:
            raise KeyError(f"No recording session has ID {session_id}.")
        super().__init__(parent, title=f"Recording: {session['white']} versus {session['black']}", size=(1020, 760))
        self.database = database
        self.session_id = session_id
        self._session = session
        self._view_ply = len(session["moves"])
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label=f"{session['white']} versus {session['black']}. Enter moves in standard algebraic notation."),
                 0, wx.ALL | wx.EXPAND, 10)
        self.status = wx.StaticText(panel, label="Recording in progress." if session["status"] == "recording" else "Recording paused.")
        self.status.SetName("Manual game recording status")
        root.Add(self.status, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        body = wx.BoxSizer(wx.HORIZONTAL)
        self.board = ChessBoardPanel(
            panel, announce=self._announce, square_selected=self._select_board_square,
            shortcut_pressed=self._dispatch_recording_shortcut,
        )
        self.board.SetName(
            "Manual recording chessboard. Use arrow keys to explore; Enter on a source and destination to record a move."
        )
        body.Add(self.board, 2, wx.ALL | wx.EXPAND, 8)
        details = wx.BoxSizer(wx.VERTICAL)
        self.move_list = wx.ListBox(panel, choices=self._move_labels(), style=wx.LB_SINGLE)
        self.move_list.SetName("Recorded moves in standard algebraic notation")
        self.move_list.Bind(wx.EVT_LISTBOX, self._select_recorded_move)
        details.Add(self.move_list, 2, wx.ALL | wx.EXPAND, 8)
        self.position = wx.TextCtrl(panel, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.position.SetName("Current position in manual recording")
        details.Add(self.position, 1, wx.ALL | wx.EXPAND, 8)
        body.Add(details, 1, wx.ALL | wx.EXPAND, 4)
        root.Add(body, 1, wx.EXPAND)
        entry_row = wx.BoxSizer(wx.HORIZONTAL)
        self.san = wx.TextCtrl(panel, style=wx.TE_PROCESS_ENTER)
        self.san.SetName("Enter next move in standard algebraic notation")
        self.san.SetHint("For example: Nf3, exd5, or O-O")
        self.san.Bind(wx.EVT_TEXT_ENTER, self._record_move)
        self.record_button = wx.Button(panel, label="Record move")
        self.record_button.SetName("Record this legal chess move")
        self.record_button.Bind(wx.EVT_BUTTON, self._record_move)
        entry_row.Add(self.san, 1, wx.RIGHT, 8)
        entry_row.Add(self.record_button, 0)
        root.Add(entry_row, 0, wx.EXPAND | wx.ALL, 10)
        controls = wx.WrapSizer(wx.HORIZONTAL)
        self.legal_moves_button = wx.Button(panel, label="List legal moves")
        self.legal_moves_button.SetName("Read legal moves for the current recording position")
        self.legal_moves_button.Bind(wx.EVT_BUTTON, self._show_legal_moves)
        controls.Add(self.legal_moves_button, 0, wx.ALL, 4)
        self.pause_button = wx.Button(panel, label="Pause recording" if session["status"] == "recording" else "Resume recording")
        self.pause_button.SetName("Pause or resume this manual game recording")
        self.pause_button.Bind(wx.EVT_BUTTON, self._toggle_pause)
        controls.Add(self.pause_button, 0, wx.ALL, 4)
        shortcut_button = wx.Button(panel, label="Keyboard shortcuts…")
        shortcut_button.SetName("View and configure shared chessboard shortcuts")
        shortcut_button.Bind(wx.EVT_BUTTON, lambda _event: _show_board_shortcuts(self, self.database, self._announce))
        controls.Add(shortcut_button, 0, wx.ALL, 4)
        self.command_finder_button = _add_board_command_finder(panel, self, controls)
        self.result = wx.Choice(panel, choices=["Game unfinished", "White won", "Black won", "Draw"])
        self.result.SetName("Game result when recording is finished")
        self.result.SetSelection(0)
        controls.Add(self.result, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 4)
        finish = wx.Button(panel, label="Finish and save game")
        finish.Bind(wx.EVT_BUTTON, self._finish)
        controls.Add(finish, 0, wx.ALL, 4)
        leave = wx.Button(panel, wx.ID_CANCEL, "Save and close")
        leave.Bind(wx.EVT_BUTTON, self._leave)
        controls.Add(leave, 0, wx.ALL, 4)
        root.Add(controls, 0, wx.EXPAND | wx.ALL, 6)
        panel.SetSizer(root)
        self.Bind(wx.EVT_CLOSE, self._on_close)
        self.Bind(wx.EVT_CHAR_HOOK, self._on_board_shortcut)
        self._refresh_position()
        self.board.squares[self.board._cursor_square].SetFocus()
        if session["status"] == "paused":
            self._set_move_controls(False)

    def _move_labels(self):
        return [f"Ply {move['ply']}: {move['san']}" for move in self._session["moves"]]

    def _refresh_position(self):
        self._session = self.database.get_recording(self.session_id)
        self.board._selected_recording_square = None
        self.move_list.Set(self._move_labels())
        self._view_ply = min(max(0, self._view_ply), len(self._session["moves"]))
        if self._view_ply:
            self.move_list.SetSelection(self._view_ply - 1)
        else:
            self.move_list.SetSelection(wx.NOT_FOUND)
        fen = self._session["initial_fen"] if self._view_ply == 0 else self._session["moves"][self._view_ply - 1]["fen"]
        last_move = None
        if self._view_ply:
            try:
                replay_board = chess.Board(self._session["initial_fen"])
                for move in self._session["moves"][:self._view_ply]:
                    last_move = replay_board.parse_san(move["san"])
                    replay_board.push(last_move)
                fen = replay_board.fen()
            except (ValueError, KeyError):
                last_move = None
        self.board.set_position(fen, last_move)
        style = self.database.get_setting("chess.position_announcement_style", "full")
        self.position.SetValue(describe_position(fen, style=style))
        side = "White" if chess.Board(fen).turn == chess.WHITE else "Black"
        suffix = " Return to the last position to record the next move." if self._view_ply < len(self._session["moves"]) else ""
        self.status.SetLabel(
            f"{self._session['status'].capitalize()}. Viewing ply {self._view_ply} of {len(self._session['moves'])}. "
            f"{side} to move.{suffix}"
        )

    def _announce(self, text):
        announce = getattr(self.GetParent(), "announce_to_screen_reader", None)
        if callable(announce):
            announce(text)

    def _select_recorded_move(self, _event):
        selection = self.move_list.GetSelection()
        if selection != wx.NOT_FOUND:
            self._view_ply = selection + 1
            self._refresh_position()

    def _go_to_ply(self, ply):
        self._view_ply = min(max(0, ply), len(self._session["moves"]))
        self._refresh_position()
        square = self.board.squares[self.board._cursor_square]
        square.SetFocus()
        self.board._announce_square(self.board._cursor_square)

    def _on_board_shortcut(self, event):
        if event.GetKeyCode() == wx.WXK_ESCAPE:
            self._leave(None)
            return
        if wx.Window.FindFocus() not in self.board.squares.values():
            event.Skip()
            return
        if self._dispatch_recording_shortcut(event):
            return
        event.Skip()

    def _dispatch_recording_shortcut(self, event):
        key = event.GetKeyCode()
        held = getattr(self, "_held_dialog_keys", set())
        if key in held:
            return True
        shortcut = _event_shortcut(event)
        actions = {
            "command_palette": lambda: _open_command_palette(self),
            "previous": lambda: self._go_to_ply(self._view_ply - 1),
            "next": lambda: self._go_to_ply(self._view_ply + 1),
            "first": lambda: self._go_to_ply(0),
            "last": lambda: self._go_to_ply(len(self._session["moves"])),
            "position": lambda: self._announce(self.position.GetValue()),
            "legal": lambda: self._show_legal_moves(None),
            "status": lambda: self._announce(self.status.GetLabel()),
            "flip": self._flip_board,
            "last_move": self._announce_last_move,
            "tree": lambda: _show_local_move_tree(
                self, self.database, self.board._board.fen()
            ),
        }
        for action, callback in actions.items():
            saved = self.database.get_setting(f"keyboard.board.{action}", BOARD_SHORTCUT_DEFAULTS[action])
            try:
                saved = _normalize_shortcut(saved)
            except ValueError:
                saved = BOARD_SHORTCUT_DEFAULTS[action]
            if shortcut == saved:
                held.add(key)
                callback()
                return True
        return False

    def _announce_last_move(self):
        if self._view_ply <= 0:
            self._announce("Starting position; there is no last move.")
            return
        san = self._session["moves"][self._view_ply - 1]["san"]
        self._announce("Last move: " + _spoken_move(self.database, san) + ".")

    def _select_board_square(self, square, description):
        if self._view_ply != len(self._session["moves"]):
            self._announce("Return to the last position before recording a move.")
            return
        if self._session["status"] != "recording":
            self._announce("Resume recording before entering a move.")
            return
        board = chess.Board(self._session["current_fen"])
        piece = board.piece_at(square)
        if self.board._selected_recording_square is None:
            if piece is None or piece.color != board.turn:
                self._announce("No movable piece on this square.")
                return
            self.board.set_selected_square(square)
            return
        source = self.board._selected_recording_square
        choices = [move for move in board.legal_moves if move.from_square == source and move.to_square == square]
        if not choices:
            if piece is not None and piece.color == board.turn:
                self.board.set_selected_square(square)
            else:
                self.board.set_selected_square(None)
                self._announce("Illegal destination. Selection cleared.")
            return
        move = next((candidate for candidate in choices if candidate.promotion == chess.QUEEN), choices[0])
        try:
            self.database.append_recording_move(self.session_id, board.san(move))
        except (ValueError, KeyError) as exc:
            self._announce(f"Move not recorded: {exc}")
            return
        san = board.san(move)
        self.board.set_selected_square(None)
        self._view_ply = len(self._session["moves"]) + 1
        self._refresh_position()
        self._announce(f"Recorded {san}.")
        self.board.squares[square].SetFocus()

    def _set_move_controls(self, enabled):
        self.san.Enable(enabled)
        self.record_button.Enable(enabled)

    def _record_move(self, _event):
        if self._view_ply != len(self._session["moves"]):
            wx.MessageBox("Return to the last position before recording the next move.",
                          "Earlier position selected", wx.OK | wx.ICON_INFORMATION, self)
            return
        try:
            self.database.append_recording_move(self.session_id, self.san.GetValue())
        except (ValueError, KeyError) as exc:
            wx.MessageBox(str(exc), "Move not recorded", wx.OK | wx.ICON_ERROR, self)
            self.san.SetFocus()
            return
        self.san.SetValue("")
        self._view_ply = len(self._session["moves"]) + 1
        self._refresh_position()
        self.board.squares[self.board._cursor_square].SetFocus()

    def _toggle_pause(self, _event):
        target = "paused" if self._session["status"] == "recording" else "recording"
        self.database.set_recording_status(self.session_id, target)
        self.pause_button.SetLabel("Resume recording" if target == "paused" else "Pause recording")
        self._set_move_controls(target == "recording")
        self._refresh_position()

    def _flip_board(self):
        self.board.flip()
        self._announce("Board orientation flipped." if self.board._flipped else "Board orientation reset.")

    def _show_legal_moves(self, _event):
        board = chess.Board(self._session["initial_fen"])
        for move in self._session["moves"][:self._view_ply]:
            board.push_san(move["san"])
        choices = list(legal_moves_san(board.fen()))
        text = "Legal moves: " + (", ".join(choices) if choices else "none; this position is terminal.")
        dialog = TextDisplayDialog(self, "Legal moves", text)
        dialog.ShowModal()
        dialog.Destroy()

    def _finish(self, _event):
        if not self._session["moves"]:
            wx.MessageBox("Record at least one move before saving this game.", "No moves recorded", wx.OK | wx.ICON_INFORMATION, self)
            return
        result = ("*", "1-0", "0-1", "1/2-1/2")[self.result.GetSelection()]
        try:
            game_id = self.database.finish_recording(self.session_id, result)
        except (ValueError, KeyError) as exc:
            wx.MessageBox(str(exc), "Could not save recorded game", wx.OK | wx.ICON_ERROR, self)
            return
        self.EndModal(wx.ID_OK)
        wx.MessageBox(f"Recorded game saved to the library as game {game_id}.", "Game saved", wx.OK | wx.ICON_INFORMATION, self.GetParent())

    def _leave(self, _event):
        if self._session["status"] == "recording":
            self.database.set_recording_status(self.session_id, "paused")
        self.EndModal(wx.ID_CANCEL)

    def _on_close(self, event):
        if self._session["status"] == "recording":
            self.database.set_recording_status(self.session_id, "paused")
        if event.CanVeto():
            event.Veto()
            self.EndModal(wx.ID_CANCEL)
        else:
            event.Skip()


class MoveAnnouncementStyleDialog(AccessibleDialog):
    """Choose whether chess moves are read as SAN, names, or both."""

    _VALUES = ("san", "spoken", "both")
    _LABELS = (
        "Standard notation (Bc4, O-O, O-O-O)",
        "Spoken piece names (bishop to c4, short castling, long castling)",
        "Notation followed by spoken piece names",
    )

    def __init__(self, parent, current_style):
        super().__init__(parent, title="Move announcement style", size=(600, 280))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label="Choose how moves are spoken during games and analysis."),
                 0, wx.ALL | wx.EXPAND, 10)
        self.style = wx.Choice(panel, choices=list(self._LABELS))
        self.style.SetName("Chess move announcement style")
        self.style.SetSelection(self._VALUES.index(current_style) if current_style in self._VALUES else 1)
        root.Add(self.style, 0, wx.ALL | wx.EXPAND, 10)
        root.Add(wx.StaticText(panel, label=(
            "Examples: Bc4 → bishop to c4; O-O → short castling; O-O-O → long castling."
        )), 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)
        buttons = wx.StdDialogButtonSizer()
        save = wx.Button(panel, wx.ID_OK, "Save")
        save.SetDefault()
        buttons.AddButton(save)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)
        self.style.SetFocus()

    def get_value(self):
        selection = self.style.GetSelection()
        return self._VALUES[selection] if 0 <= selection < len(self._VALUES) else "spoken"


class PositionAnnouncementStyleDialog(AccessibleDialog):
    """Choose how much detail replay and recording positions speak."""

    def __init__(self, parent, current_style):
        super().__init__(parent, title="Position announcement style", size=(540, 270))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label="Choose how much detail to include when reading a position."),
                 0, wx.ALL | wx.EXPAND, 10)
        self._style_values = ("full", "summary", "ranks", "files", "threats")
        self.style = wx.Choice(panel, choices=[
            "Full piece list", "Compact side and piece-count summary", "Read rank by rank",
            "Read file by file", "Attacked pieces, empty squares, and king safety",
        ])
        self.style.SetName("Position announcement detail")
        self.style.SetSelection(self._style_values.index(current_style) if current_style in self._style_values else 0)
        root.Add(self.style, 0, wx.ALL | wx.EXPAND, 10)
        buttons = wx.StdDialogButtonSizer()
        save = wx.Button(panel, wx.ID_OK, "Save")
        save.SetDefault()
        buttons.AddButton(save)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)

    def get_value(self):
        selection = self.style.GetSelection()
        return self._style_values[selection] if 0 <= selection < len(self._style_values) else "full"


class WindowsShortcutsDialog(AccessibleDialog):
    """Configure Win32 RegisterHotKey commands while the app is running."""

    def __init__(self, parent, database):
        super().__init__(parent, title="Windows global shortcuts", size=(620, 540))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(
            panel,
            label="These Windows shortcuts work while Chess Assistant is running, including when another app is active. "
                  "If Windows cannot register a shortcut because another app owns it, the assistant reports the conflict.",
        ), 0, wx.ALL | wx.EXPAND, 12)
        grid = wx.FlexGridSizer(cols=2, vgap=8, hgap=12)
        grid.AddGrowableCol(1, 1)
        self.controls = {}
        for action, default in WINDOWS_SHORTCUT_DEFAULTS.items():
            label = wx.StaticText(panel, label=WINDOWS_SHORTCUT_LABELS[action])
            control = wx.TextCtrl(
                panel, value=database.get_setting(f"keyboard.global.{action}", default)
            )
            control.SetName(f"Windows global shortcut: {WINDOWS_SHORTCUT_LABELS[action]}")
            self.controls[action] = control
            grid.Add(label, 0, wx.ALIGN_CENTER_VERTICAL)
            grid.Add(control, 1, wx.EXPAND)
        root.Add(grid, 1, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)
        buttons = wx.StdDialogButtonSizer()
        save = wx.Button(panel, wx.ID_OK, "Save")
        save.SetDefault()
        buttons.AddButton(save)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        panel.SetSizer(root)

    def save(self, database):
        values = {
            action: _normalize_shortcut(control.GetValue())
            for action, control in self.controls.items()
        }
        if len(set(values.values())) != len(values):
            raise ValueError("Assign a different Windows shortcut to each command.")
        for action, value in values.items():
            database.set_setting(f"keyboard.global.{action}", value)


class BoardShortcutsDialog(AccessibleDialog):
    """Edit unique direct keyboard bindings shared across chess boards."""

    _LABELS: ClassVar[dict[str, str]] = {
        "previous": "Previous move", "next": "Next move", "first": "First position", "last": "Last position",
        "command_palette": "Find a command across the application menus",
        "analyze": "Analyze position", "best": "Announce best move", "evaluation": "Announce evaluation",
        "candidates": "Announce candidate lines", "legal": "List legal moves", "position": "Describe position",
        "opening": "Announce opening", "status": "Announce game status", "coach": "Ask AI coach",
        "flip": "Flip board", "variations": "Browse PGN variations",
        "previous_branch": "Switch to previous PGN branch", "next_branch": "Switch to next PGN branch",
        "play_best": "Play Stockfish best move (local/review boards only)",
        "undo": "Undo local Stockfish turn", "new_game": "Start local Stockfish game",
        "save_game": "Save local Stockfish game", "last_move": "Speak last move",
        "review_commentary": "Toggle AI commentary while reviewing",
        "annotate": "Annotate selected PGN position (saved-game review)",
        "study_tools": "Open study tools at this position (saved-game review)",
        "tree": "Open the local library move tree for this position",
        "intelligence": "Open Chess intelligence settings and reports",
        "maia_predict": "Predict moves with Maia-3 at this position",
        "maia_auto": "Toggle automatic Maia-3 predictions after position changes",
        "player_predict": "Predict this player's likely moves",
        "player_train": "Train or update the player-style model",
        "auto_learn": "Toggle automatic updates for trained player models",
        "player_progress": "Read the recent reviewed-game progress trend",
        "training_plan": "Read the player's review-based training plan",
        "targeted_exercises": "Create exercises from the player's reviewed games",
        "opponent_prep": "Read opponent preparation summary",
        "mistake_profile": "Read the player's saved mistake profile",
    }

    def __init__(self, parent, database):
        super().__init__(parent, title="Board keyboard shortcuts", size=(760, 1000))
        self.database = database
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label="Set a unique key or modifier+key for chess-board actions. Examples: a, shift+d, ctrl+home."),
                 0, wx.ALL | wx.EXPAND, 10)
        grid = wx.FlexGridSizer(cols=2, vgap=5, hgap=10)
        grid.AddGrowableCol(1, 1)
        self.controls = {}
        for action, label in self._LABELS.items():
            grid.Add(wx.StaticText(panel, label=label), 0, wx.ALIGN_CENTER_VERTICAL)
            control = wx.TextCtrl(panel, value=database.get_setting(
                f"keyboard.board.{action}", BOARD_SHORTCUT_DEFAULTS[action]
            ))
            control.SetName(f"Keyboard shortcut for {label}")
            self.controls[action] = control
            grid.Add(control, 1, wx.EXPAND)
        root.Add(grid, 1, wx.LEFT | wx.RIGHT | wx.EXPAND, 12)
        buttons = wx.StdDialogButtonSizer()
        reset = wx.Button(panel, label="Restore defaults")
        reset.Bind(wx.EVT_BUTTON, self._restore_defaults)
        buttons.Add(reset, 0, wx.RIGHT, 8)
        save = wx.Button(panel, wx.ID_OK, "Save")
        save.SetDefault()
        buttons.AddButton(save)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        panel.SetSizer(root)
        self.controls["previous"].SetFocus()

    def _restore_defaults(self, _event):
        for action, value in BOARD_SHORTCUT_DEFAULTS.items():
            self.controls[action].SetValue(value)

    def save(self, database):
        normalized = {action: _normalize_shortcut(control.GetValue())
                      for action, control in self.controls.items()}
        if len(set(normalized.values())) != len(normalized):
            raise ValueError("Each board command must have a different shortcut.")
        for action, value in normalized.items():
            database.set_setting(f"keyboard.board.{action}", value)


class GeneralSettingsDialog(AccessibleDialog):
    """Persist startup destination and commonly used announcement preferences."""

    def __init__(self, parent, database):
        super().__init__(parent, title="General settings", size=(620, 500))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        grid = wx.FlexGridSizer(cols=2, vgap=10, hgap=12)
        grid.AddGrowableCol(1, 1)
        grid.Add(wx.StaticText(panel, label="Language"), 0, wx.ALIGN_CENTER_VERTICAL)
        self.language = wx.Choice(panel, choices=["English"])
        self.language.SetName("Chess Assistant interface language")
        self.language.SetSelection(0)
        grid.Add(self.language, 1, wx.EXPAND)

        grid.Add(wx.StaticText(panel, label="Startup view"), 0, wx.ALIGN_CENTER_VERTICAL)
        self.startup_view = wx.Choice(panel, choices=["Game library", "Dashboard"])
        self.startup_view.SetName("View shown when Chess Assistant opens")
        saved_view = database.get_setting("general.startup_view", "library")
        self.startup_view.SetSelection(1 if saved_view == "dashboard" else 0)
        grid.Add(self.startup_view, 1, wx.EXPAND)

        root.Add(grid, 0, wx.ALL | wx.EXPAND, 12)
        root.Add(wx.StaticText(panel, label="Chess and interface sound theme"), 0, wx.LEFT | wx.RIGHT | wx.TOP, 12)
        self.sound_theme = wx.Choice(panel, choices=[label for label, _value in SOUND_THEME_CHOICES])
        self.sound_theme.SetName("Chessboard and application sound theme")
        saved_theme = database.get_setting("sound.theme", "lichess")
        theme_values = [value for _label, value in SOUND_THEME_CHOICES]
        self.sound_theme.SetSelection(theme_values.index(saved_theme) if saved_theme in theme_values else 0)
        root.Add(self.sound_theme, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)
        root.Add(wx.StaticText(panel, label="Themes change move, capture, check, completion, error, and interface sounds."),
                 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)
        self.position_style = wx.Choice(panel, choices=[
            "Full piece list", "Compact side and piece-count summary", "Read rank by rank",
            "Read file by file", "Attacked pieces, empty squares, and king safety",
        ])
        self.position_style.SetName("Default position announcement detail")
        styles = ("full", "summary", "ranks", "files", "threats")
        current_style = database.get_setting("chess.position_announcement_style", "full")
        self.position_style.SetSelection(styles.index(current_style) if current_style in styles else 0)
        style_row = wx.BoxSizer(wx.HORIZONTAL)
        style_row.Add(wx.StaticText(panel, label="Position speech detail"), 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 10)
        style_row.Add(self.position_style, 2)
        root.Add(style_row, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)

        self.speak_legal_moves = wx.CheckBox(panel, label="Speak legal moves when navigating to a piece")
        self.speak_legal_moves.SetName(
            "Speak each piece's legal destination squares when its board square receives focus"
        )
        self.speak_legal_moves.SetValue(
            database.get_setting("chess.speak_legal_moves_on_focus", "false").casefold() == "true"
        )
        root.Add(self.speak_legal_moves, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)

        self.announcement_priority = wx.Choice(panel, choices=[
            "Normal", "Next (after the current utterance)", "Now (interrupt low-priority speech)",
        ])
        self.announcement_priority.SetName("Screen reader speech priority for Chess Assistant announcements")
        priorities = ("normal", "next", "now")
        saved_priority = database.get_setting("accessibility.announcement_priority", "normal")
        self.announcement_priority.SetSelection(priorities.index(saved_priority) if saved_priority in priorities else 0)
        priority_row = wx.BoxSizer(wx.HORIZONTAL)
        priority_row.Add(wx.StaticText(panel, label="Windows announcement priority"), 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 10)
        priority_row.Add(self.announcement_priority, 2)
        root.Add(priority_row, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)
        root.Add(wx.StaticText(panel, label=(
            "English is currently the only interface language. Configure application-wide Windows shortcuts in Settings."
        )), 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)
        buttons = wx.StdDialogButtonSizer()
        save = wx.Button(panel, wx.ID_OK, "Save")
        save.SetDefault()
        buttons.AddButton(save)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        panel.SetSizer(root)

    def save(self, database):
        global _ACTIVE_SOUND_THEME, _SPEAK_LEGAL_MOVES_ON_FOCUS
        theme_values = [value for _label, value in SOUND_THEME_CHOICES]
        selected = self.sound_theme.GetSelection()
        _ACTIVE_SOUND_THEME = theme_values[selected] if 0 <= selected < len(theme_values) else "lichess"
        database.set_setting("sound.theme", _ACTIVE_SOUND_THEME)
        database.set_setting("general.language", "en")
        database.set_setting("general.startup_view", "dashboard" if self.startup_view.GetSelection() == 1 else "library")
        styles = ("full", "summary", "ranks", "files", "threats")
        selection = self.position_style.GetSelection()
        database.set_setting("chess.position_announcement_style", styles[selection] if 0 <= selection < len(styles) else "full")
        _SPEAK_LEGAL_MOVES_ON_FOCUS = self.speak_legal_moves.GetValue()
        database.set_setting("chess.speak_legal_moves_on_focus", str(_SPEAK_LEGAL_MOVES_ON_FOCUS).lower())
        priorities = ("normal", "next", "now")
        selection = self.announcement_priority.GetSelection()
        database.set_setting("accessibility.announcement_priority", priorities[selection] if 0 <= selection < len(priorities) else "normal")


class SpeechSettingsDialog(AccessibleDialog):
    """Choose whether Chess Assistant messages use speech, Braille, both, or neither."""

    def __init__(self, parent, database):
        super().__init__(parent, title="Speech and accessibility settings", size=(560, 400))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        self.output_mode = wx.Choice(panel, choices=[
            "Speech and accessible controls", "Speech only", "Accessible controls only",
        ])
        self.output_mode.SetName("Chess Assistant speech and accessibility output")
        mode_values = ("both", "speech", "none")
        current_mode = database.get_setting("accessibility.output_mode")
        if current_mode not in mode_values:
            legacy_enabled = database.get_setting("accessibility.speech_enabled", "true")
            current_mode = "both" if (legacy_enabled or "true").casefold() == "true" else "none"
        self.output_mode.SetSelection(mode_values.index(current_mode))
        root.Add(self.output_mode, 0, wx.ALL | wx.EXPAND, 12)
        root.Add(wx.StaticText(panel, label="App speech voice"), 0, wx.LEFT | wx.RIGHT | wx.TOP, 12)
        self.tts_engine = wx.Choice(panel, choices=[
            "Piper HFC Female English (United States), offline",
            "NVDA configured voice",
            "System default voice (SAPI)",
        ])
        self.tts_engine.SetName("Voice used for Chess Assistant interface, board, and action announcements")
        tts_values = ("piper", "nvda", "sapi")
        saved_tts = database.get_setting("accessibility.tts_engine", "piper")
        self.tts_engine.SetSelection(tts_values.index(saved_tts) if saved_tts in tts_values else 0)
        root.Add(self.tts_engine, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)
        root.Add(wx.StaticText(
            panel,
            label="Chess Assistant interface, board, and action announcements use the selected app voice. AI commentary always uses the bundled Piper HFC Female English (United States) voice. Piper works offline. NVDA uses its configured voice. System default uses Windows SAPI. If the selected app voice is unavailable, the app falls back to another available voice. Native screen-reader focus speech remains controlled by your screen reader. App speech runs in the background. Turn speech off here to mute app announcements. Chessboard squares remain available through Windows accessibility APIs.",
        ), 0, wx.ALL | wx.EXPAND, 12)
        buttons = wx.StdDialogButtonSizer()
        save = wx.Button(panel, wx.ID_OK, "Save")
        save.SetDefault()
        buttons.AddButton(save)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)

    def save(self, database):
        mode = ("both", "speech", "none")[self.output_mode.GetSelection()]
        database.set_setting("accessibility.output_mode", mode)
        database.set_setting("accessibility.speech_enabled", str(mode in {"both", "speech"}).lower())
        tts_values = ("piper", "nvda", "sapi")
        selection = self.tts_engine.GetSelection()
        database.set_setting(
            "accessibility.tts_engine",
            tts_values[selection] if 0 <= selection < len(tts_values) else "piper",
        )


class LichessAccountSettingsDialog(AccessibleDialog):
    """Username and optional API token form; token contents are never re-shown."""

    def __init__(self, parent, database):
        super().__init__(parent, title="Lichess account settings", size=(560, 320))
        self.database = database
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label=(
            "The token is optional for public games and is stored in the credential vault. "
            "Use board:play for real-time positions or study:read for live broadcasts. "
            "These scopes permit API actions; this app only sends read requests."
        )),
                 0, wx.ALL | wx.EXPAND, 10)
        username_label = wx.StaticText(panel, label="Lichess username")
        self.username = wx.TextCtrl(panel, value=database.get_setting("lichess.username", "divine-9552") or "")
        self.username.SetName("Lichess username")
        self._add_row(panel, root, username_label, self.username)
        token_label = wx.StaticText(panel, label="Personal API token (leave blank to keep current token)")
        self.token = wx.TextCtrl(panel, style=wx.TE_PASSWORD)
        self.token.SetName("Lichess personal API token")
        self._add_row(panel, root, token_label, self.token)
        self.remove_token = wx.CheckBox(panel, label="Remove the saved Lichess API token")
        self.remove_token.SetName("Remove the saved Lichess API token")
        root.Add(self.remove_token, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        buttons = wx.StdDialogButtonSizer()
        save = wx.Button(panel, wx.ID_OK, "Save")
        save.SetDefault()
        buttons.AddButton(save)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        panel.SetSizer(root)

    @staticmethod
    def _add_row(parent, sizer, label, control):
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(label, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        row.Add(control, 2)
        sizer.Add(row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)

    def save(self):
        username = self.username.GetValue().strip()
        if not username:
            raise ValueError("Enter a Lichess username.")
        token = self.token.GetValue().strip()
        if token and self.remove_token.GetValue():
            raise ValueError("Enter a new token or choose to remove the saved token, not both.")
        self.database.set_setting("lichess.username", username)
        if token or self.remove_token.GetValue():
            credentials = CredentialStore()
            if token:
                credentials.set("lichess_api_token", token)
            else:
                credentials.delete("lichess_api_token")
        self.token.SetValue("")


class StockfishSettingsDialog(AccessibleDialog):
    """Accessible UCI resource, engine-specific options, and search settings."""

    def __init__(self, parent, database):
        super().__init__(parent, title="Analysis engine settings", size=(680, 690))
        self.database = database
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label="Choose either fixed search depth or a time limit for position analysis."),
                 0, wx.ALL | wx.EXPAND, 10)
        grid = wx.FlexGridSizer(cols=2, vgap=8, hgap=10)
        grid.AddGrowableCol(1, 1)
        self.mode = wx.Choice(panel, choices=["Fixed depth", "Time limit"])
        self.mode.SetName("Position analysis search limit mode")
        self.mode.SetSelection(1 if database.get_setting("engine.limit_mode", "depth") == "time" else 0)
        self.depth = wx.SpinCtrl(panel, min=1, max=99)
        self.depth.SetName("Position analysis depth")
        self.depth.SetValue(int(database.get_setting("engine.depth", "16")))
        self.time_limit = wx.TextCtrl(panel, value=database.get_setting("engine.time_limit", "2.0"))
        self.time_limit.SetName("Position analysis time limit in seconds")
        self.threads = wx.SpinCtrl(panel, min=1, max=256)
        self.threads.SetName("Analysis engine threads")
        self.threads.SetValue(int(database.get_setting("engine.threads", "1")))
        self.hash_mb = wx.SpinCtrl(panel, min=16, max=65536)
        self.hash_mb.SetName("Analysis engine hash size in megabytes")
        self.hash_mb.SetValue(int(database.get_setting("engine.hash_mb", "128")))
        self.multipv = wx.SpinCtrl(panel, min=1, max=10)
        self.multipv.SetName("Analysis engine candidate move count")
        self.multipv.SetValue(int(database.get_setting("engine.multipv", "3")))
        self.live_interval = wx.Choice(panel, choices=["0.5 seconds", "1 second", "2 seconds"])
        self.live_interval.SetName("Live analysis update interval")
        try:
            saved_interval = float(database.get_setting("engine.live_update_interval", "1.0"))
        except ValueError:
            saved_interval = 1.0
        self.live_interval.SetSelection(min(range(3), key=lambda i: abs((0.5, 1.0, 2.0)[i] - saved_interval)))
        for label, control in (
            ("Search limit mode", self.mode), ("Depth (1 to 99)", self.depth),
            ("Time limit (0.05 to 300 seconds)", self.time_limit), ("Threads (1 to 256)", self.threads),
            ("Hash (16 to 65536 MB)", self.hash_mb), ("Candidate moves (1 to 10)", self.multipv),
            ("Live update interval", self.live_interval),
        ):
            grid.Add(wx.StaticText(panel, label=label), 0, wx.ALIGN_CENTER_VERTICAL)
            grid.Add(control, 1, wx.EXPAND)
        root.Add(grid, 1, wx.ALL | wx.EXPAND, 12)
        identity = {}
        option_descriptions = {}
        try:
            identity = json.loads(database.get_setting("engine.identity", "{}") or "{}")
            option_descriptions = json.loads(database.get_setting("engine.uci_options", "{}") or "{}")
        except (TypeError, ValueError):
            pass
        engine_name = identity.get("name", "No engine handshake recorded") if isinstance(identity, dict) else "Configured UCI engine"
        root.Add(wx.StaticText(panel, label=f"Configured engine: {engine_name}"), 0,
                 wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 10)
        option_lines = []
        if isinstance(option_descriptions, dict):
            for name, item in sorted(option_descriptions.items(), key=lambda pair: pair[0].casefold()):
                if name.casefold() in {"threads", "hash", "multipv", "uci_chess960", "uci_variant"} or not isinstance(item, dict):
                    continue
                description = f"{name} ({item.get('type', 'unknown')})"
                if item.get("type") == "spin":
                    description += f", range {item.get('min')} to {item.get('max')}, default {item.get('default')}"
                elif item.get("type") == "combo":
                    description += f", choices: {', '.join(map(str, item.get('choices', [])))}"
                option_lines.append(description)
        options_view = wx.TextCtrl(panel, value="\n".join(option_lines) or "Select an engine and use Test configured UCI engine to discover its options.",
                                   style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP, size=(-1, 115))
        options_view.SetName("Supported engine-specific UCI options")
        root.Add(wx.StaticText(panel, label="Supported engine-specific options (read only)"), 0,
                 wx.LEFT | wx.RIGHT | wx.TOP, 10)
        root.Add(options_view, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 10)
        root.Add(wx.StaticText(panel, label=(
            'Custom UCI values as a JSON object, for example: {"Skill Level": 12, "UCI_LimitStrength": true}. '
            "Only options advertised by the selected engine are applied; Threads and Hash use the controls above."
        )), 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 10)
        self.custom_options = wx.TextCtrl(
            panel, value=database.get_setting("engine.custom_options", "{}") or "{}",
            style=wx.TE_MULTILINE | wx.TE_WORDWRAP, size=(-1, 90),
        )
        self.custom_options.SetName("Custom UCI engine options as JSON")
        root.Add(self.custom_options, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 10)
        buttons = wx.StdDialogButtonSizer()
        save = wx.Button(panel, wx.ID_OK, "Save")
        save.SetDefault()
        buttons.AddButton(save)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        panel.SetSizer(root)

    def save(self):
        try:
            seconds = float(self.time_limit.GetValue())
        except ValueError as exc:
            raise ValueError("Enter a numeric time limit between 0.05 and 300 seconds.") from exc
        if not 0.05 <= seconds <= 300:
            raise ValueError("Time limit must be between 0.05 and 300 seconds.")
        try:
            custom = json.loads(self.custom_options.GetValue() or "{}")
        except (TypeError, ValueError) as exc:
            raise ValueError("Custom UCI options must be a valid JSON object.") from exc
        if not isinstance(custom, dict):
            raise ValueError("Custom UCI options must be a JSON object of option names and values.")
        if len(custom) > 100 or len(self.custom_options.GetValue()) > 8192:
            raise ValueError("Custom UCI options are too large; use at most 100 options and 8192 characters.")
        metadata = {}
        try:
            metadata = json.loads(self.database.get_setting("engine.uci_options", "{}") or "{}")
        except (TypeError, ValueError):
            pass
        for name, value in custom.items():
            if str(name).casefold() in {"threads", "hash", "multipv", "uci_chess960", "uci_variant"}:
                raise ValueError(f"Configure {name} through the app's standard-chess controls, not custom UCI options.")
            option = metadata.get(name) if isinstance(metadata, dict) else None
            if not isinstance(option, dict):
                raise ValueError(f"The configured engine does not advertise the UCI option {name!r}.")
            kind = option.get("type")
            if kind == "spin" and (isinstance(value, bool) or not isinstance(value, int)):
                raise ValueError(f"UCI option {name!r} requires a whole-number value.")
            if kind == "spin":
                minimum, maximum = option.get("min"), option.get("max")
                if isinstance(minimum, int) and value < minimum:
                    raise ValueError(f"UCI option {name!r} must be at least {minimum}.")
                if isinstance(maximum, int) and value > maximum:
                    raise ValueError(f"UCI option {name!r} must be no more than {maximum}.")
            if kind == "check" and not isinstance(value, bool):
                raise ValueError(f"UCI option {name!r} requires true or false.")
            if kind == "combo" and value not in option.get("choices", []):
                raise ValueError(f"Choose one of the engine-advertised values for UCI option {name!r}.")
            if kind == "string" and (not isinstance(value, str) or len(value) > 2048):
                raise ValueError(f"UCI option {name!r} requires text no longer than 2048 characters.")
            if kind not in {"spin", "check", "combo", "string"}:
                raise ValueError(f"UCI option {name!r} has an unsupported type.")
        self.database.set_setting("engine.limit_mode", "time" if self.mode.GetSelection() == 1 else "depth")
        self.database.set_setting("engine.depth", str(self.depth.GetValue()))
        self.database.set_setting("engine.time_limit", str(seconds))
        self.database.set_setting("engine.threads", str(self.threads.GetValue()))
        self.database.set_setting("engine.hash_mb", str(self.hash_mb.GetValue()))
        self.database.set_setting("engine.multipv", str(self.multipv.GetValue()))
        self.database.set_setting("engine.live_update_interval", ("0.5", "1.0", "2.0")[self.live_interval.GetSelection()])
        self.database.set_setting("engine.custom_options", json.dumps(custom, ensure_ascii=False, sort_keys=True))


class GameAnalysisSettingsDialog(AccessibleDialog):
    """Accessible thresholds and fixed depth for whole-game evaluation reviews."""

    def __init__(self, parent, database):
        super().__init__(parent, title="Whole-game analysis settings", size=(440, 300))
        self.database = database
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        self.depth = self._field(panel, root, "Engine depth per position", "engine.game_depth", "14", 1, 30)
        self.inaccuracy = self._field(panel, root, "Inaccuracy threshold (centipawns)", "analysis.inaccuracy_cp", "50", 0, 3000)
        self.mistake = self._field(panel, root, "Mistake threshold (centipawns)", "analysis.mistake_cp", "100", 1, 3000)
        self.blunder = self._field(panel, root, "Blunder threshold (centipawns)", "analysis.blunder_cp", "300", 2, 3000)
        buttons = wx.StdDialogButtonSizer()
        save = wx.Button(panel, wx.ID_OK, "Save")
        save.SetDefault()
        buttons.AddButton(save)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        panel.SetSizer(root)

    def _field(self, parent, sizer, label, key, default, minimum, maximum):
        control = wx.SpinCtrl(parent, min=minimum, max=maximum)
        control.SetName(label)
        control.SetValue(int(self.database.get_setting(key, default)))
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(parent, label=label), 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        row.Add(control, 0)
        sizer.Add(row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 10)
        return control

    def save(self):
        inaccuracy = self.inaccuracy.GetValue()
        mistake = self.mistake.GetValue()
        blunder = self.blunder.GetValue()
        if not inaccuracy < mistake < blunder:
            raise ValueError("Thresholds must satisfy inaccuracy < mistake < blunder.")
        self.database.set_setting("engine.game_depth", str(self.depth.GetValue()))
        self.database.set_setting("analysis.inaccuracy_cp", str(inaccuracy))
        self.database.set_setting("analysis.mistake_cp", str(mistake))
        self.database.set_setting("analysis.blunder_cp", str(blunder))


class AICoachPromptDialog(AccessibleDialog):
    """Choose an AI response style and enter an optional one-turn question."""

    _VALUES = ("coach", "super_gm", "move_by_move", "commentator")
    _LABELS = ("Coach", "Super GM analysis", "Move-by-move review", "Live commentator")

    def __init__(self, parent, prompt, current_preset):
        super().__init__(parent, title="Ask AI chess assistant", size=(620, 390))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label="Choose how the AI should analyze this position or game."),
                 0, wx.ALL | wx.EXPAND, 10)
        self.preset = wx.Choice(panel, choices=list(self._LABELS))
        self.preset.SetName("AI response style preset")
        self.preset.SetSelection(self._VALUES.index(current_preset) if current_preset in self._VALUES else 0)
        root.Add(self.preset, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)
        self.question = wx.TextCtrl(panel, value=prompt, style=wx.TE_MULTILINE | wx.TE_WORDWRAP, size=(-1, 150))
        self.question.SetName("Question for AI chess assistant")
        root.Add(self.question, 1, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)
        root.Add(wx.StaticText(panel, label=(
            "Move-by-move review uses the available game record. Live commentator gives commentary for the "
            "current position; ask again after new moves for updated commentary."
        )), 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)
        buttons = wx.StdDialogButtonSizer()
        ask = wx.Button(panel, wx.ID_OK, "Ask")
        ask.SetDefault()
        buttons.AddButton(ask)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)
        self.question.SetFocus()

    def get_values(self):
        index = self.preset.GetSelection()
        preset = self._VALUES[index] if 0 <= index < len(self._VALUES) else "coach"
        question = self.question.GetValue().strip()
        if not question:
            question = {
                "coach": "Explain the key plans and the best practical continuation.",
                "super_gm": "Analyze the position deeply: compare candidate moves, concrete lines, and the opponent's best reply.",
                "move_by_move": "Review the available game move by move and explain the important turning points and improvements.",
                "commentator": "Give concise live broadcast commentary on this position, the latest move, and both players' plans.",
            }[preset]
        return question, preset


class AICoachSettingsDialog(AccessibleDialog):
    """Accessible form for endpoint settings and a masked credential entry."""

    def __init__(self, parent, database):
        super().__init__(parent, title="AI coach settings", size=(620, 620))
        self.database = database
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        grid = wx.FlexGridSizer(cols=2, vgap=8, hgap=10)
        grid.AddGrowableCol(1, 1)
        self.endpoint = wx.TextCtrl(panel, value=database.get_setting("ai.endpoint", "") or "")
        self.model = wx.TextCtrl(panel, value=database.get_setting("ai.model", "") or "")
        self.temperature = wx.TextCtrl(panel, value=database.get_setting("ai.temperature", "") or "")
        self.max_tokens = wx.TextCtrl(panel, value=database.get_setting("ai.max_output_tokens", "600") or "600")
        self.timeout = wx.TextCtrl(panel, value=database.get_setting("ai.timeout", "30") or "30")
        self.api_key = wx.TextCtrl(panel, style=wx.TE_PASSWORD)
        self.api_key.SetHint("Leave blank to keep the saved key")
        self.instructions = wx.TextCtrl(panel, value=database.get_setting("ai.instructions", "") or "",
                                        style=wx.TE_MULTILINE | wx.TE_WORDWRAP, size=(-1, 90))
        for label, control in (("API endpoint (blank uses SDK default)", self.endpoint),
                               ("Model name", self.model), ("Temperature (blank uses model default)", self.temperature),
                               ("Maximum output tokens", self.max_tokens), ("Timeout in seconds", self.timeout),
                               ("API key (stored securely)", self.api_key), ("Coaching instructions", self.instructions)):
            control.SetName(label)
            grid.Add(wx.StaticText(panel, label=label), 0, wx.ALIGN_CENTER_VERTICAL)
            grid.Add(control, 1, wx.EXPAND)
        root.Add(grid, 1, wx.ALL | wx.EXPAND, 12)
        preset_values = ("coach", "super_gm", "move_by_move", "commentator")
        self.prompt_preset = wx.Choice(
            panel, choices=["Coach", "Super GM analysis", "Move-by-move review", "Live commentator"]
        )
        self.prompt_preset.SetName("AI style used for live and saved-game commentary")
        saved_preset = database.get_setting("ai.prompt_preset", "commentator") or "commentator"
        self.prompt_preset.SetSelection(preset_values.index(saved_preset) if saved_preset in preset_values else 3)
        preset_row = wx.BoxSizer(wx.HORIZONTAL)
        preset_row.Add(wx.StaticText(panel, label="AI response style"), 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 10)
        preset_row.Add(self.prompt_preset, 2)
        root.Add(preset_row, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)
        detail_values = ("concise", "standard", "detailed")
        self.detail_level = wx.Choice(panel, choices=["Concise", "Standard", "Detailed"])
        self.detail_level.SetName("Default AI coaching detail level")
        saved_detail = database.get_setting("ai.detail_level", "standard") or "standard"
        self.detail_level.SetSelection(detail_values.index(saved_detail) if saved_detail in detail_values else 1)
        detail_row = wx.BoxSizer(wx.HORIZONTAL)
        detail_row.Add(wx.StaticText(panel, label="Default answer detail"), 1,
                       wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 10)
        detail_row.Add(self.detail_level, 2)
        root.Add(detail_row, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)
        root.Add(wx.StaticText(panel, label=(
            "Enter the base URL of an OpenAI-compatible Chat Completions API and the model name published by your provider. "
            "Leave the URL blank to use the SDK default. The API key is stored in Windows Credential Manager."
        )), 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)
        self.streaming = wx.CheckBox(panel, label="Use streamed API responses")
        self.streaming.SetName("Use streamed API responses")
        self.streaming.SetValue(database.get_setting("ai.streaming", "false").casefold() == "true")
        self.remove_key = wx.CheckBox(panel, label="Remove the saved API key")
        self.remove_key.SetName("Remove the saved AI API key")
        root.Add(self.streaming, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        root.Add(self.remove_key, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        buttons = wx.StdDialogButtonSizer()
        save = wx.Button(panel, wx.ID_OK, "Save")
        save.SetDefault()
        buttons.AddButton(save)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 12)
        panel.SetSizer(root)

    def save(self):
        model = self.model.GetValue().strip()
        if not model:
            raise ValueError("Enter an AI model name.")
        temperature = self.temperature.GetValue().strip()
        if temperature:
            parsed_temperature = float(temperature)
            if not 0 <= parsed_temperature <= 2:
                raise ValueError("Temperature must be between 0 and 2.")
        max_tokens = int(self.max_tokens.GetValue())
        timeout = int(self.timeout.GetValue())
        if not 1 <= max_tokens <= 16000:
            raise ValueError("Maximum output tokens must be between 1 and 16000.")
        if not 1 <= timeout <= 600:
            raise ValueError("Timeout must be between 1 and 600 seconds.")
        secret = self.api_key.GetValue()
        if secret and self.remove_key.GetValue():
            raise ValueError("Enter a new key or choose to remove the saved key, not both.")
        values = {
            "ai.endpoint": self.endpoint.GetValue().strip(),
            "ai.model": model,
            "ai.temperature": temperature,
            "ai.max_output_tokens": str(max_tokens),
            "ai.timeout": str(timeout),
            "ai.streaming": str(self.streaming.GetValue()).lower(),
            "ai.instructions": self.instructions.GetValue(),
            "ai.prompt_preset": ("coach", "super_gm", "move_by_move", "commentator")[
                max(0, min(3, self.prompt_preset.GetSelection()))
            ],
            "ai.detail_level": ("concise", "standard", "detailed")[
                max(0, min(2, self.detail_level.GetSelection()))
            ],
        }
        for key, value in values.items():
            self.database.set_setting(key, value)
        if secret or self.remove_key.GetValue():
            credentials = CredentialStore()
            if secret:
                credentials.set("openai_api_key", secret)
            else:
                credentials.delete("openai_api_key")
        self.api_key.SetValue("")


class CoachAnswerDialog(AccessibleDialog):
    """Large, selectable answer text for accessible review."""

    def __init__(self, parent, answer):
        super().__init__(parent, title="AI chess coach response", size=(700, 520))
        self._destroyed = False
        self.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label="AI-generated coaching; this is not a Stockfish result."),
                 0, wx.ALL | wx.EXPAND, 10)
        self.answer = wx.TextCtrl(panel, value=answer, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.answer.SetName("AI coach response")
        root.Add(self.answer, 1, wx.ALL | wx.EXPAND, 10)
        self.close_button = wx.Button(panel, wx.ID_OK, "Close")
        self.close_button.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK))
        root.Add(self.close_button, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)
        self.answer.SetFocus()

    def set_generating(self):
        self._raw_answer = ""
        self.answer.SetValue("Waiting for the AI coach. The response will appear here as it arrives.")
        self.close_button.Disable()

    def append_chunk(self, chunk):
        if not self._destroyed:
            self._raw_answer = getattr(self, "_raw_answer", "") + chunk
            self.answer.SetValue(_markdown_to_plain_text(self._raw_answer))
            self.answer.SetInsertionPointEnd()

    def finish(self, answer):
        if self._destroyed:
            return
        self.answer.SetValue(_markdown_to_plain_text(answer))
        self.close_button.Enable()
        self.close_button.SetFocus()

    def _on_destroy(self, event):
        if event.GetEventObject() is self:
            self._destroyed = True
        event.Skip()


def _unreviewed_games_count(metrics):
    """Read the pending-review count, deriving it for older callers and test data."""
    if not isinstance(metrics, dict):
        return None
    count = metrics.get("games_needing_review")
    if count is not None:
        return max(0, int(count))
    games = metrics.get("games")
    reviewed = metrics.get("reviewed_games")
    if games is None or reviewed is None:
        return None
    return max(0, int(games) - int(reviewed))


def _dashboard_recommendations(metrics, recent_game, has_open_recordings=False):
    """Suggest a few concrete next actions that connect completed workflows."""
    counts = metrics if isinstance(metrics, dict) else None
    games = counts.get("games") if counts else None
    reviewed = counts.get("reviewed_games") if counts else None
    training = counts.get("training_positions") if counts else None
    repertoire = counts.get("opening_lines") if counts else None
    lessons = counts.get("lessons_completed") if counts else None
    recommendations = []

    def add(label, accessible_name, method):
        if len(recommendations) < 3:
            recommendations.append((label, accessible_name, method))

    if has_open_recordings:
        add("Resume game recording", "Continue an unfinished manual game recording and save it to the library",
            "_resume_manual_recording")
    if games == 0:
        add("Import games to start your library",
            "Import PGN games. Saved games become the source for review reports, training, opening preparation, and player statistics.",
            "_import_pgn")
        if lessons is not None and lessons < len(LESSONS):
            add("Continue chess lessons" if lessons else "Start with a chess lesson",
                f"Open the guided chess course. {lessons} of {len(LESSONS)} lessons are complete; progress is saved and the next topic unlocks as you advance.",
                "_show_teach_me")
    elif games is not None:
        if reviewed is not None and reviewed < games:
            add("Review games without analysis",
                f"Show the {games - reviewed:,} saved game(s) without a Stockfish review; reviewed games can produce reports and training exercises.",
                "_show_unreviewed_games")
        if reviewed and training == 0:
            add("Create training from game reviews",
                "Open Training and automatically generate exercises from saved Stockfish reviews; select an exercise to practice it on the accessible board.",
                "_show_training_from_reviews")
        if games > 0 and repertoire == 0:
            add("Build an opening repertoire",
                "Open your newest saved game and save the opening moves as a White or Black preparation line.",
                "_open_latest_game" if recent_game else "_show_saved_repertoire")
        if lessons is not None and lessons < len(LESSONS):
            add("Continue chess lessons" if lessons else "Start with a chess lesson",
                f"Open the guided chess course. {lessons} of {len(LESSONS)} lessons are complete; progress is saved and the next topic unlocks as you advance.",
                "_show_teach_me")
    if not recommendations and counts is not None:
        if recent_game:
            add("Review your newest game", "Open the newest game on its review board and continue analysis.", "_open_latest_game")
        add("Explore player preparation", "Open Chess intelligence for player models, preparation, and progress insights.",
            "_show_local_chess_intelligence")
        add("Practice chess", "Open the Training workspace to practice saved exercises.", "_show_training_workspace")
    return recommendations


class DashboardDialog(AccessibleDialog):
    """Keyboard-first snapshot of known connection, game, engine, and storage state."""

    @staticmethod
    def _size_for_work_area(requested, work_area):
        """Keep the dashboard within the usable display area while retaining useful size."""
        width, height = requested
        available_width = max(1, int(work_area.width) - 48)
        available_height = max(1, int(work_area.height) - 48)
        return min(width, available_width), min(height, available_height)

    @staticmethod
    def _page_scroll_delta(client_height, pixels_per_unit):
        """Return one viewport of scrolling in wx scroll units."""
        unit = max(1, int(pixels_per_unit))
        return max(1, int(client_height) // unit - 1)

    def _viewport_width(self):
        panel_width = self.content_panel.GetClientSize().width
        if panel_width <= 1:
            return max(1, self.GetClientSize().width)
        try:
            if not self.IsShownOnScreen():
                return max(panel_width, self.GetClientSize().width)
        except RuntimeError:
            return max(panel_width, self.GetClientSize().width)
        width = panel_width
        return max(1, width)

    def __init__(self, parent, title, report, *, fen=None, live_frame=None, metrics=None,
                 recent_game=None, has_open_recordings=False):
        self._watch_live = bool(fen or (live_frame and live_frame._lichess_monitor_stop is not None))
        requested_size = (920, 900 if self._watch_live else 700)
        try:
            display_index = wx.Display.GetFromWindow(parent) if parent is not None else wx.NOT_FOUND
            display = wx.Display(display_index if display_index != wx.NOT_FOUND else 0)
            work_area = display.GetClientArea()
            requested_size = self._size_for_work_area(requested_size, work_area)
        except (AttributeError, RuntimeError, TypeError, wx.wxAssertionError):
            log.debug("Could not determine display work area for dashboard", exc_info=True)
        super().__init__(parent, title=title, size=requested_size)
        self._live_frame = live_frame
        self._last_live_fen = None
        self._live_orientation_color = None
        panel = wx.ScrolledWindow(self, style=wx.VSCROLL)
        panel.SetName("Scrollable dashboard; use standard scrolling keys to reach all workspace sections")
        panel.SetScrollRate(0, 14)
        root = wx.BoxSizer(wx.VERTICAL)
        scroll_hint = wx.StaticText(panel, label="Use Page Up/Down or the mouse wheel to reach all dashboard sections.")
        scroll_hint.SetName("Instructions for scrolling through the complete dashboard")
        root.Add(scroll_hint, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 10)
        overview = wx.StaticText(panel, label="Your chess workspace")
        overview.SetName("Chess workspace dashboard overview")
        overview_font = overview.GetFont()
        overview_font.SetPointSize(max(overview_font.GetPointSize() + 2, round(overview_font.GetPointSize() * 1.2)))
        overview_font.SetWeight(wx.FONTWEIGHT_BOLD)
        overview.SetFont(overview_font)
        root.Add(overview, 0, wx.LEFT | wx.RIGHT | wx.TOP, 12)
        self.workflow_guide = wx.StaticText(
            panel,
            label=("Games: import → review → reports and exercises. "
                   "Preparation: openings → repertoire → practice; tournament rounds → opponent prep → review."),
        )
        self.workflow_guide.SetName(
            "Workflow guide linking game imports, reviews, reports, training, opening preparation, and tournaments"
        )
        root.Add(self.workflow_guide, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 10)
        snapshot_heading = wx.StaticText(panel, label="WORKSPACE AT A GLANCE")
        snapshot_heading.SetName("Workspace metrics section heading")
        root.Add(snapshot_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 14)
        metric_values = metrics or {}
        grid = wx.GridSizer(rows=0, cols=4, vgap=8, hgap=8)
        metric_cards = []
        action_specs = {
            "games": ("Browse games", "_show_game_library", "Open the saved-game library"),
            "players": ("Compare players", "_compare_players", "Compare players in imported games"),
            "reviewed_games": ("See reviewed games", "_show_reviewed_games", "Open games with saved Stockfish reviews"),
            "games_needing_review": ("Find games", "_show_unreviewed_games", "Open games without saved Stockfish reviews"),
            "opening_lines": ("Open repertoire", "_show_saved_repertoire", "Open saved White and Black preparation lines"),
            "training_positions": ("Practice", "_show_training_workspace", "Open saved chess exercises"),
            "tournaments": ("Events", "_show_tournament_workspace", "Open tournament preparation and round tracking"),
            "lessons_completed": ("Lessons", "_show_teach_me", "Continue the guided chess course"),
        }
        self.metric_action_buttons = {}
        self.metric_count_labels = {}
        for key, label in (("games", "Saved games"), ("players", "Players in library"),
                           ("reviewed_games", "Games reviewed"),
                           ("games_needing_review", "Games needing review"),
                           ("opening_lines", "Saved repertoire lines"),
                           ("training_positions", "Training exercises"), ("tournaments", "Tournament events"),
                           ("lessons_completed", "Chess lessons completed")):
            card = wx.StaticBoxSizer(wx.VERTICAL, panel, label)
            card.GetStaticBox().SetName(f"Dashboard metric card: {label}")
            metric_value = metric_values.get(key)
            if key == "games_needing_review" and metric_value is None:
                metric_value = _unreviewed_games_count(metric_values)
            if metric_value is None:
                value_text = "Loading"
            elif key == "lessons_completed":
                value_text = f"{int(metric_value):,} / {len(LESSONS)}"
            else:
                value_text = f"{int(metric_value):,}"
            value = wx.StaticText(card.GetStaticBox(), label=value_text)
            value.SetName(
                f"Dashboard course progress: {value_text} lessons completed"
                if key == "lessons_completed" and metric_value is not None
                else f"Dashboard count: {label}"
            )
            value_font = value.GetFont()
            value_font.SetPointSize(max(value_font.GetPointSize() + 2, round(value_font.GetPointSize() * 1.2)))
            value_font.SetWeight(wx.FONTWEIGHT_BOLD)
            value.SetFont(value_font)
            card.Add(value, 0, wx.ALL, 7)
            button_label, method_name, action_description = action_specs[key]
            action_button = wx.Button(card.GetStaticBox(), label=button_label)
            action_button.SetName(f"{action_description}; dashboard count is {value_text}")
            action_button.Bind(
                wx.EVT_BUTTON,
                lambda _event, method=method_name: self._open_workspace_tool(method),
            )
            count = metric_value
            if count is not None and ((key in {"reviewed_games", "games_needing_review"} and count <= 0)
                                      or (key == "players" and count < 2)):
                reason = ("fewer than two players are in the library" if key == "players" else
                          "no games are waiting for review" if key == "games_needing_review" else
                          "no games have a saved Stockfish review")
                action_button.SetName(f"{action_description}; unavailable because {reason}.")
                action_button.Disable()
                visible_reason = ("Needs at least two imported players." if key == "players" else
                                  "All saved games have a Stockfish review." if key == "games_needing_review" else
                                  "Analyze a game to create a saved review.")
                reason_text = wx.StaticText(card.GetStaticBox(), label=visible_reason)
                reason_text.SetName(f"Why {button_label} is unavailable: {reason}")
                card.Add(reason_text, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 7)
            card.Add(action_button, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
            grid.Add(card, 1, wx.EXPAND)
            metric_cards.append(card)
            self.metric_action_buttons[key] = action_button
            self.metric_count_labels[key] = value
        root.Add(grid, 0, wx.EXPAND | wx.ALL, 10)
        self.workspace_action_buttons = {}
        recommendations = _dashboard_recommendations(metrics, recent_game, has_open_recordings)
        if recommendations:
            next_steps_box = wx.StaticBoxSizer(wx.VERTICAL, panel, "Recommended next steps")
            next_steps_help = wx.StaticText(
                next_steps_box.GetStaticBox(),
                label="These suggestions use your saved games, reviews, exercises, and lesson progress.",
            )
            next_steps_help.SetName("How dashboard recommendations connect saved work to the next chess workflow")
            next_steps_box.Add(next_steps_help, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.BOTTOM | wx.EXPAND, 8)
            next_steps_row = wx.WrapSizer(wx.HORIZONTAL)
            self.recommended_action_buttons = {}
            self.recommended_action_methods = {}
            for label, accessible_name, handler in recommendations:
                button = wx.Button(next_steps_box.GetStaticBox(), label=label)
                button.SetName(accessible_name)
                button.Bind(wx.EVT_BUTTON, lambda _event, method=handler: self._open_workspace_tool(method))
                next_steps_row.Add(button, 0, wx.RIGHT | wx.BOTTOM, 8)
                self.workspace_action_buttons[f"Recommended: {label}"] = button
                self.recommended_action_buttons[label] = button
                self.recommended_action_methods[label] = handler
            next_steps_box.Add(next_steps_row, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)
            root.Add(next_steps_box, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        actions_heading = wx.StaticText(panel, label="PICK UP WHERE YOU LEFT OFF")
        actions_heading.SetName("Workspace quick actions section heading")
        root.Add(actions_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 12)
        self.workspace_action_groups = {}
        self._workspace_action_grids = []
        action_groups = (
            ("Learn and study", (
                ("Teach me", "Learn chess with guided lessons and accessible practice", "_show_teach_me"),
                ("Study tools", "Open Lichess puzzles, Masters Explorer, and chess books", "_show_study_resources"),
                ("My study lines", "Open saved opening study lines", "_show_saved_repertoire"),
                ("Opening performance", "Review opening results from imported games", "_show_opening_explorer"),
                ("Training", "Open training exercises", "_show_training_workspace"),
            )),
            ("Play and analyze", (
                ("Play vs engine", "Start a local game against Stockfish", "_play_stockfish_game"),
                ("Board editor", "Open the accessible position board with Stockfish, coach, commentary, and Maia actions", "_open_board_editor"),
                ("Monitor Lichess", "Follow a Lichess game or broadcast", "_start_lichess_monitor"),
            )),
            ("Review and library", (
                ("Review latest game", "Open the most recent saved game directly on its review board",
                 "_open_latest_game"),
                ("Resume recording", "Continue an unfinished manual game recording",
                 "_resume_manual_recording"),
                ("Game library", "Return to saved games and search", "_show_game_library"),
                ("Reviewed games", "Open games with a saved Stockfish move review", "_show_reviewed_games"),
                ("Games needing review", "Open games without a saved Stockfish move review", "_show_unreviewed_games"),
                ("Import games", "Import PGN games", "_import_pgn"),
            )),
            ("Prepare and improve", (
                ("Chess intelligence", "Open Maia, player models, opponent preparation, and progress tools",
                 "_show_local_chess_intelligence"),
                ("Tournament desk", "Open tournament preparation", "_show_tournament_workspace"),
                ("Historical statistics", "Compare results and trends from imported games", "_show_historical_stats"),
                ("Coach notes and goals", "Review chess notes, improvement goals, and progress", "_show_coach_journal"),
            )),
            ("Settings and app", (
                ("Settings", "Open all application settings in the tabbed Settings Center", "_show_settings_center"),
                ("Diagnostics", "Inspect application, database, engine, and provider status", "_show_diagnostics"),
            )),
        )
        for group_label, group_items in action_groups:
            group_heading = wx.StaticText(panel, label=group_label)
            group_heading.SetName(f"Dashboard quick action group: {group_label}")
            group_font = group_heading.GetFont()
            group_font.SetWeight(wx.FONTWEIGHT_BOLD)
            group_heading.SetFont(group_font)
            root.Add(group_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 12)
            actions = wx.GridSizer(rows=0, cols=min(4, len(group_items)), vgap=4, hgap=8)
            action_cell_width = 1
            group_buttons = []
            for label, name, handler in group_items:
                button = wx.Button(panel, label=label)
                action_cell_width = max(action_cell_width, button.GetBestSize().width)
                button.SetName(name)
                button.Bind(wx.EVT_BUTTON, lambda _event, method=handler: self._open_workspace_tool(method))
                if label == "Review latest game":
                    if recent_game:
                        players = f"{recent_game.get('white') or 'Unknown'} versus {recent_game.get('black') or 'Unknown'}"
                        button.SetName(f"Review the most recent saved game: {players}")
                    else:
                        button.SetName("Review the most recent saved game; unavailable because the library is empty")
                    button.Enable(recent_game is not None)
                elif label == "Resume recording":
                    button.SetName(
                        "Choose and resume an unfinished manual game recording"
                        if has_open_recordings else
                        "Resume manual recording; unavailable because no unfinished recording exists"
                    )
                    button.Enable(bool(has_open_recordings))
                actions.Add(button, 0, wx.RIGHT, 8)
                self.workspace_action_buttons[label] = button
                group_buttons.append(button)
            root.Add(actions, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)
            initial_columns = min(4, len(group_items))
            action_cell_width = max(
                action_cell_width,
                (actions.CalcMin()[0] - 8 * (initial_columns - 1)) // initial_columns,
            )
            self._workspace_action_grids.append((actions, action_cell_width, min(4, len(group_items))))
            self.workspace_action_groups[group_label] = tuple(group_buttons)
        self.command_finder_button = wx.Button(panel, label="Find a command…")
        self.command_finder_button.SetName(
            "Search all available application commands and open the selected feature"
        )
        self.command_finder_button.Bind(wx.EVT_BUTTON, self._open_command_finder)
        root.Add(self.command_finder_button, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        if self._watch_live:
            live_heading = wx.StaticText(panel, label="LIVE BOARD AND ANALYSIS")
            live_heading.SetName("Live game section heading")
            root.Add(live_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
            board = ChessBoardPanel(
                panel, announce=getattr(parent, "announce_to_screen_reader", None),
                shortcut_pressed=self._dispatch_live_shortcut,
            )
            board.SetName("Current monitored live chessboard; use arrow keys to explore squares")
            board.set_position(fen or chess.STARTING_FEN)
            snapshot = getattr(live_frame, "_live_game_snapshot", None) or {}
            if snapshot.get("is_account_player") is True:
                player_color = snapshot.get("player_color")
                if player_color is not None:
                    board.set_orientation(player_color is False)
                    self._live_orientation_color = player_color
            root.Add(board, 0, wx.ALIGN_CENTER | wx.ALL, 8)
            self._board = board
            if live_frame is not None:
                shortcut_button = wx.Button(panel, label="Keyboard shortcuts…")
                shortcut_button.SetName("View and configure shared chessboard shortcuts")
                shortcut_button.Bind(wx.EVT_BUTTON, lambda _event: _show_board_shortcuts(
                    self, live_frame.database, live_frame.announce_to_screen_reader
                ))
                root.Add(shortcut_button, 0, wx.ALIGN_CENTER | wx.BOTTOM, 6)
                self.live_command_finder_button = _add_board_command_finder(
                    panel, self, root, border=3
                )
            self._live_status = wx.TextCtrl(
                panel,
                value="Live position is updating…",
                style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP | wx.BORDER_NONE,
            )
            self._live_status.SetName("Live game dashboard status, clocks, and engine analysis")
            self._live_status.SetMinSize((260, 96))
            root.Add(self._live_status, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
            self._last_live_fen = fen
        else:
            status_heading = wx.StaticText(panel, label="STATUS AND CONNECTIONS")
            status_heading.SetName("Workspace status section heading")
            root.Add(status_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
        self.report = wx.TextCtrl(panel, value=report,
                                  style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.report.SetName("Chess assistant dashboard status report")
        self.report.SetMinSize((-1, 180))
        root.Add(self.report, 1, wx.ALL | wx.EXPAND, 10)
        close = wx.Button(panel, wx.ID_OK, "Close")
        close.SetDefault()
        close.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK))
        root.Add(close, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)
        panel.FitInside()
        self.content_panel = panel
        self._metric_grid = grid
        self._metric_card_min_width = max((card.CalcMin()[0] for card in metric_cards), default=1)
        self.Bind(wx.EVT_SIZE, self._on_dashboard_size)
        self._update_dashboard_metric_grid()
        self.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)
        self.Bind(wx.EVT_CHAR_HOOK, self._on_dashboard_key)
        if self._watch_live:
            board.squares[board._cursor_square].SetFocus()
            self._timer = wx.Timer(self)
            self.Bind(wx.EVT_TIMER, self._refresh_live_position, self._timer)
            self._timer.Start(500)
            self._refresh_live_position(None)
        else:
            self.report.SetFocus()
        self.Bind(wx.EVT_CLOSE, self._on_dashboard_close)

    def _update_dashboard_metric_grid(self):
        """Fit dashboard metrics to the current viewport using up to four columns."""
        if not hasattr(self, "_metric_grid") or not hasattr(self, "content_panel"):
            return
        # The scrolled panel can still report zero width until the dialog is
        # shown. Use the native dialog client size as an initialization fallback.
        width = self._viewport_width()
        self.workflow_guide.Wrap(max(260, width - 40))
        cell_width = max(1, self._metric_card_min_width)
        columns = max(1, min(4, (width + 8) // (cell_width + 8)))
        changed = self._metric_grid.GetCols() != columns
        if changed:
            self._metric_grid.SetCols(columns)
        for action_grid, action_cell_width, max_columns in self._workspace_action_grids:
            action_columns = max(1, min(max_columns, (width + 8) // (action_cell_width + 8)))
            if action_grid.GetCols() != action_columns:
                action_grid.SetCols(action_columns)
                changed = True
        if changed:
            self.content_panel.Layout()
            self.content_panel.FitInside()

    def _on_dashboard_size(self, event):
        self._update_dashboard_metric_grid()
        event.Skip()

    def _on_dashboard_close(self, event):
        _close_board_ml_predictor(self)
        if getattr(self, "_timer", None) is not None:
            self._timer.Stop()
        event.Skip()

    def _on_dashboard_key(self, event):
        key_code = event.GetKeyCode()
        focused = wx.Window.FindFocus()
        if key_code in {wx.WXK_PAGEUP, wx.WXK_PAGEDOWN} and focused is not self.report:
            self._scroll_dashboard_page(-1 if key_code == wx.WXK_PAGEUP else 1)
            return
        if self._watch_live and self._dispatch_live_shortcut(event):
            return
        event.Skip()

    def _scroll_dashboard_page(self, direction):
        _, pixels_per_unit = self.content_panel.GetScrollPixelsPerUnit()
        delta = self._page_scroll_delta(self.content_panel.GetClientSize().height, pixels_per_unit)
        x, y = self.content_panel.GetViewStart()
        self.content_panel.Scroll(x, max(0, y + (delta if direction >= 0 else -delta)))

    def _open_workspace_tool(self, method_name):
        frame = self._live_frame
        self.EndModal(wx.ID_OK)
        if frame is not None:
            wx.CallAfter(getattr(frame, method_name), None)

    def _open_command_finder(self, _event=None):
        _open_command_palette(self)

    def _refresh_live_position(self, _event):
        frame = self._live_frame
        if frame is None or frame.IsBeingDeleted():
            return
        snapshot = frame._live_game_snapshot if frame._lichess_monitor_stop is not None else None
        if not snapshot or not snapshot.get("fen"):
            self._live_status.ChangeValue("Waiting for a verified live chess position.")
            return
        if snapshot.get("is_account_player") is True:
            player_color = snapshot.get("player_color")
            if (player_color is not None and player_color != self._live_orientation_color):
                self._board.set_orientation(player_color is False)
                self._live_orientation_color = player_color
        fen = snapshot["fen"]
        if fen != self._last_live_fen:
            move_uci = snapshot.get("last_move_uci")
            try:
                last_move = chess.Move.from_uci(move_uci) if move_uci else None
            except ValueError:
                last_move = None
            self._board.set_position(fen, last_move)
            self._last_live_fen = fen
            _maybe_auto_board_maia(self)
        board = chess.Board(fen)
        clocks = []
        for color, key in (("White", "white_clock_ms"), ("Black", "black_clock_ms")):
            milliseconds = snapshot.get(key)
            if isinstance(milliseconds, int) and milliseconds >= 0:
                seconds = milliseconds // 1000
                clocks.append(f"{color} {seconds // 60}:{seconds % 60:02d}")
        pieces = [
            f"{snapshot.get('white') or 'Unknown'} versus {snapshot.get('black') or 'Unknown'}",
            f"{snapshot.get('status') or 'In progress'}; {'White' if board.turn else 'Black'} to move",
            f"ply {snapshot.get('move_count', snapshot.get('ply', 0))}",
        ]
        if clocks:
            pieces.append("clocks " + ", ".join(clocks))
        if snapshot.get("last_ai_commentary"):
            pieces.append("AI commentary: " + snapshot["last_ai_commentary"])
        analysis = snapshot.get("spectator_analysis") or {}
        if analysis.get("fen") == fen:
            pieces.extend((
                f"White evaluation {analysis.get('white_eval', 'unavailable')}",
                f"Black evaluation {analysis.get('black_eval', 'unavailable')}",
                f"best move {analysis.get('best_move', 'unavailable')}",
                f"candidate lines {analysis.get('candidate_lines') or 'unavailable'}",
            ))
        else:
            pieces.append("Stockfish evaluation pending or disabled")
        self._live_status.ChangeValue(". ".join(pieces) + ".")

    def _on_live_shortcut(self, event):
        if self._dispatch_live_shortcut(event):
            return
        event.Skip()

    def _dispatch_live_shortcut(self, event):
        key_code = event.GetKeyCode()
        held = getattr(self, "_held_dialog_keys", set())
        if key_code in held:
            return True
        actions = {
            "analyze": "_analyze_position", "best": "_gesture_announce_best_move",
            "evaluation": "_gesture_announce_evaluation", "position": "_gesture_announce_position",
            "candidates": "_gesture_announce_candidates", "status": "_gesture_announce_game_status",
            "opening": "_gesture_announce_opening", "coach": "_ask_coach",
        }
        shortcut = _event_shortcut(event)
        database = self._live_frame.database
        if _board_shortcut_matches(database, "command_palette", shortcut):
            held.add(key_code)
            _open_command_palette(self)
            return True
        saved_tree = database.get_setting("keyboard.board.tree", BOARD_SHORTCUT_DEFAULTS["tree"])
        try:
            saved_tree = _normalize_shortcut(saved_tree)
        except ValueError:
            saved_tree = BOARD_SHORTCUT_DEFAULTS["tree"]
        if shortcut == saved_tree:
            held.add(key_code)
            snapshot = self._live_frame._live_game_snapshot or {}
            fen = snapshot.get("fen")
            if fen:
                _show_local_move_tree(self, database, fen)
            else:
                self._live_frame.announce_to_screen_reader(
                    "The monitored game position is not available yet."
                )
            return True
        for action_name, action in actions.items():
            saved = database.get_setting(f"keyboard.board.{action_name}", BOARD_SHORTCUT_DEFAULTS[action_name])
            try:
                saved = _normalize_shortcut(saved)
            except ValueError:
                saved = BOARD_SHORTCUT_DEFAULTS[action_name]
            if shortcut == saved:
                held.add(key_code)
                self._live_frame.dispatch_game_action(action)
                return True
        saved_last_move = database.get_setting("keyboard.board.last_move", BOARD_SHORTCUT_DEFAULTS["last_move"])
        try:
            saved_last_move = _normalize_shortcut(saved_last_move)
        except ValueError:
            saved_last_move = BOARD_SHORTCUT_DEFAULTS["last_move"]
        if shortcut == saved_last_move:
            held.add(key_code)
            snapshot = self._live_frame._live_game_snapshot or {}
            san = snapshot.get("last_move_san")
            message = "Last move: " + (_spoken_move(database, san) if san else "none yet") + "."
            self._live_frame.announce_to_screen_reader(message)
            return True
        saved_flip = database.get_setting("keyboard.board.flip", BOARD_SHORTCUT_DEFAULTS["flip"])
        try:
            saved_flip = _normalize_shortcut(saved_flip)
        except ValueError:
            saved_flip = BOARD_SHORTCUT_DEFAULTS["flip"]
        if shortcut == saved_flip:
            held.add(key_code)
            self._board.flip()
            self._live_frame.announce_to_screen_reader(
                "Board orientation flipped." if self._board._flipped else "Board orientation reset."
            )
            return True
        saved_commentary = database.get_setting(
            "keyboard.board.review_commentary", BOARD_SHORTCUT_DEFAULTS["review_commentary"]
        )
        try:
            saved_commentary = _normalize_shortcut(saved_commentary)
        except ValueError:
            saved_commentary = BOARD_SHORTCUT_DEFAULTS["review_commentary"]
        if shortcut == saved_commentary:
            held.add(key_code)
            frame = self._live_frame
            frame._live_commentary_item.Check(not frame._live_commentary_item.IsChecked())
            frame._toggle_live_commentary(None)
            return True
        for action in BOARD_ML_SHORTCUTS:
            saved = database.get_setting(f"keyboard.board.{action}", BOARD_SHORTCUT_DEFAULTS[action])
            try:
                saved = _normalize_shortcut(saved)
            except ValueError:
                saved = BOARD_SHORTCUT_DEFAULTS[action]
            if shortcut == saved:
                held.add(key_code)
                return _board_ml_action(self, action)
        return False

    def _on_destroy(self, event):
        if event.GetEventObject() is self and hasattr(self, "_timer"):
            self._timer.Stop()
        event.Skip()


class PlayerComparisonInputDialog(AccessibleDialog):
    """Enter two player names for a whole-library record comparison."""

    def __init__(self, parent, default_name=""):
        super().__init__(parent, title="Compare players in the library", size=(620, 300))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label=(
            "Compare imported results, average recorded ratings, opening records, and head-to-head games. "
            "Enter the exact player names as written in your PGN headers."
        )), 0, wx.ALL | wx.EXPAND, 10)
        self.first = wx.TextCtrl(panel)
        self.first.SetName("First player name for library comparison")
        self.second = wx.TextCtrl(panel)
        self.second.SetName("Second player name for library comparison")
        if default_name:
            self.first.SetValue(default_name)
        for label, control in (("First player", self.first), ("Second player", self.second)):
            row = wx.BoxSizer(wx.HORIZONTAL)
            row.Add(wx.StaticText(panel, label=label), 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
            row.Add(control, 2)
            root.Add(row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        buttons = wx.StdDialogButtonSizer()
        compare = wx.Button(panel, wx.ID_OK, "Compare records")
        compare.SetDefault()
        buttons.AddButton(compare)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        panel.SetSizer(root)
        self.first.SetFocus()

    def get_values(self):
        return self.first.GetValue().strip(), self.second.GetValue().strip()


def _format_player_comparison(result):
    lines = ["PLAYER RECORDS ACROSS THE IMPORTED LIBRARY", ""]
    for player in (result["first"], result["second"]):
        lines.extend((player["name"],
                      f"{player['games']} games · {player['wins']} wins · {player['draws']} draws · "
                      f"{player['losses']} losses · {player['unfinished']} unfinished"))
        if player["average_rating"] is not None:
            lines.append(f"Average recorded rating: {player['average_rating']} ({player['rated_games']} rated games)")
        if player["openings"]:
            lines.append("Most frequent openings: " + "; ".join(
                f"{name} ({count})" for name, count in player["openings"]
            ))
        else:
            lines.append("No opening labels are recorded for this player yet.")
        lines.append("")
    first_name = result["first"]["name"]
    head = result["head_to_head"]
    lines.extend((f"HEAD TO HEAD ({result['head_to_head_games']} imported games)",
                  f"{first_name}: {head['wins']} wins, {head['draws']} draws, {head['losses']} losses, "
                  f"{head['unfinished']} unfinished."))
    if result["head_to_head_games"] == 0:
        lines.append("No direct games between these two players were found in the current library.")
    lines.append("\nResults describe the imported sample only; incomplete or filtered external records may change the picture.")
    return "\n".join(lines)


def _show_local_move_tree(owner, database, fen):
    """Show move frequencies from the local game library for a verified position."""
    try:
        board = chess.Board(fen)
        rows = database.position_move_tree(board.fen(), limit=30)
    except (ValueError, sqlite3.Error) as exc:
        message = f"Could not read the local move tree: {exc}"
        reporter = getattr(owner, "_announce", None) or getattr(owner, "_speak_gesture_text", None)
        if callable(reporter):
            reporter(message)
        return

    side = "White" if board.turn == chess.WHITE else "Black"
    lines = [f"Local game library move tree. {side} to move.",
             f"Position: {board.fen()}",
             "Results are from the perspective of the side to move; only imported games are included.", ""]
    if not rows:
        lines.append("No games in the local library contain this position with a recorded next move.")
        lines.append("Import PGN games or a chess database to build this position tree.")
    else:
        for index, row in enumerate(rows, 1):
            games = int(row["games"] or 0)
            wins = int(row["wins"] or 0)
            draws = int(row["draws"] or 0)
            losses = int(row["losses"] or 0)
            unknown = int(row["unknown"] or 0)
            score = (wins + draws / 2) / games * 100 if games else 0
            rating = row["average_rating"]
            rating_text = f", average player rating {rating}" if rating is not None else ""
            lines.append(
                f"{index}. {row['san']}: {games} games; {wins} wins, {draws} draws, "
                f"{losses} losses, {unknown} unfinished; score {score:.1f}%{rating_text}."
            )
    report = "\n".join(lines)
    reporter = getattr(owner, "_announce", None) or getattr(owner, "_speak_gesture_text", None)
    if not callable(reporter):
        live_frame = getattr(owner, "_live_frame", None)
        reporter = getattr(live_frame, "announce_to_screen_reader", None)
    if callable(reporter):
        reporter("Local library move tree opened. " + (
            f"{len(rows)} candidate moves from {sum(int(row['games'] or 0) for row in rows)} game records."
            if rows else "No matching games were found."
        ))
    dialog = TextDisplayDialog(owner, "Local library move tree", report)
    try:
        dialog.ShowModal()
    finally:
        dialog.Destroy()


class SettingsCenterDialog(AccessibleDialog):
    """Tabbed settings workspace with the actual app, engine, Lichess, AI, and shortcut controls."""

    def __init__(self, parent, frame, initial_tab=None):
        super().__init__(parent, title="Chess Assistant settings center",
                         size=_fit_dialog_to_work_area(parent, (920, 700)),
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.frame = frame
        frame._active_settings_center = self
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        help_text = wx.StaticText(panel, label=(
            "All settings are edited in these tabs. Choose a tab, change its controls, then press "
            "Save this tab or Ctrl+S. Changes in other tabs remain pending until saved."
        ))
        help_text.SetName("Settings center usage instructions")
        root.Add(help_text, 0, wx.ALL | wx.EXPAND, 10)
        self.notebook = wx.Notebook(panel)
        self.notebook.SetName("Tabbed Chess Assistant application settings")

        self._page_sizers = {}
        self._pages = {}
        self._forms_by_page = {}
        self._form_owners = []

        def make_page(title, intro):
            page = wx.ScrolledWindow(self.notebook)
            page.SetName(f"{title} settings")
            page.SetScrollRate(0, 12)
            page_root = wx.BoxSizer(wx.VERTICAL)
            description = wx.StaticText(page, label=intro)
            description.SetName(f"{title} settings description")
            page_root.Add(description, 0, wx.ALL | wx.EXPAND, 12)
            page.SetSizer(page_root)
            self._page_sizers[title] = page_root
            self._pages[title] = page
            self._forms_by_page[title] = []
            self.notebook.AddPage(page, title)
            return page

        def detach_window(sizer, window):
            if sizer is None:
                return False
            for item in list(sizer.GetChildren()):
                if item.IsWindow() and item.GetWindow() is window:
                    sizer.Detach(window)
                    return True
                if item.IsSizer() and detach_window(item.GetSizer(), window):
                    return True
            return False

        def embed_form(page_title, page, section_title, dialog, save_callback):
            form_panel = next(child for child in dialog.GetChildren() if isinstance(child, wx.Panel))
            form_sizer = form_panel.GetSizer()
            for child in list(form_panel.GetChildren()):
                if isinstance(child, wx.Button) and child.GetId() in {wx.ID_OK, wx.ID_CANCEL}:
                    detach_window(form_sizer, child)
                    child.Destroy()
            heading = wx.StaticText(page, label=section_title)
            heading.SetName(f"Settings section: {section_title}")
            heading_font = heading.GetFont()
            heading_font.SetWeight(wx.FONTWEIGHT_BOLD)
            heading.SetFont(heading_font)
            self._page_sizers[page_title].Add(heading, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 12)
            if not form_panel.Reparent(page):
                raise RuntimeError(f"Could not place {section_title} settings in the tabbed settings center.")
            form_panel.SetName(f"{section_title} settings controls")
            self._page_sizers[page_title].Add(form_panel, 0, wx.EXPAND | wx.ALL, 6)
            self._forms_by_page[page_title].append((dialog, save_callback))
            self._form_owners.append(dialog)

        general_page = make_page(
            "General & access",
            "Startup, screen-reader output, move and position speech, and configurable keyboard shortcuts.",
        )
        embed_form("General & access", general_page, "General and startup",
                   GeneralSettingsDialog(self, frame.database), lambda form: form.save(frame.database))
        embed_form("General & access", general_page, "Speech and accessibility",
                   SpeechSettingsDialog(self, frame.database), lambda form: form.save(frame.database))
        embed_form("General & access", general_page, "Move announcement style",
                   MoveAnnouncementStyleDialog(self, frame.database.get_setting("chess.move_announcement_style", "spoken")),
                   lambda form: frame.database.set_setting("chess.move_announcement_style", form.get_value()))
        embed_form("General & access", general_page, "Position announcement detail",
                   PositionAnnouncementStyleDialog(self, frame.database.get_setting("chess.position_announcement_style", "full")),
                   lambda form: frame.database.set_setting("chess.position_announcement_style", form.get_value()))
        embed_form("General & access", general_page, "Chessboard keyboard shortcuts",
                   BoardShortcutsDialog(self, frame.database), lambda form: form.save(frame.database))
        embed_form("General & access", general_page, "Windows global shortcuts",
                   WindowsShortcutsDialog(self, frame.database), lambda form: form.save(frame.database))

        live_page = make_page(
            "Lichess & live",
            "Lichess account credentials and optional spectator-game analysis, commentary, and announcements.",
        )
        embed_form("Lichess & live", live_page, "Lichess account",
                   LichessAccountSettingsDialog(self, frame.database), lambda form: form.save())
        self.spectator_analysis = wx.CheckBox(live_page, label="Stockfish analysis for verified broadcasts and spectator games")
        self.spectator_analysis.SetName("Enable or disable Stockfish analysis for verified spectator positions")
        self.spectator_analysis.SetValue(_spectator_analysis_enabled(frame.database))
        self.live_commentary = wx.CheckBox(live_page, label="AI commentary for local and spectator live moves")
        self.live_commentary.SetName("Enable or disable AI commentary for local games and verified spectator feeds")
        self.live_commentary.SetValue(frame.database.get_setting("ai.live_commentary_enabled", "false").casefold() == "true")
        self.live_announcements = wx.CheckBox(live_page, label="Announce live game updates")
        self.live_announcements.SetName("Enable or disable spoken live moves, clocks, and status updates")
        self.live_announcements.SetValue(_live_announcements_enabled(frame.database))
        self.live_frequency = wx.Choice(
            live_page,
            choices=["Every verified move", "Every second verified move", "Game status changes only"],
        )
        self.live_frequency.SetName("Lichess move announcement frequency")
        announcement_modes = ("every_move", "every_second_move", "status_only")
        saved_mode = frame.database.get_setting("lichess.live_announcement_mode", "every_move")
        self.live_frequency.SetSelection(
            announcement_modes.index(saved_mode) if saved_mode in announcement_modes else 0
        )
        live_root = self._page_sizers["Lichess & live"]
        frequency_row = wx.BoxSizer(wx.HORIZONTAL)
        frequency_label = wx.StaticText(live_page, label="Announcement frequency")
        frequency_label.SetName("Lichess move announcement frequency label")
        frequency_row.Add(frequency_label, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        frequency_row.Add(self.live_frequency, 1)
        live_root.Add(frequency_row, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)
        for control in (self.spectator_analysis, self.live_commentary, self.live_announcements):
            live_root.Add(control, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        live_engine_info = wx.StaticText(live_page, label=(
            "Live engine analysis is limited to verified spectator games and broadcasts. A game matched to your "
            "configured username or authenticated API-token account is saved for post-game analysis only."
        ))
        live_engine_info.SetName("Live analysis requirements and behavior")
        live_root.Add(live_engine_info, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)
        engine_page = make_page(
            "Engine & analysis",
            "Stockfish limits and UCI options plus the depth and centipawn thresholds used for game reviews.",
        )
        engine_root = self._page_sizers["Engine & analysis"]
        engine_picker_label = wx.StaticText(engine_page, label="Analysis UCI engine executable")
        engine_picker_label.SetName("Analysis engine executable settings section")
        engine_root.Add(engine_picker_label, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 12)
        self.engine_path_picker = wx.FilePickerCtrl(
            engine_page,
            path=frame.database.get_setting("engine.path", "") or "",
            message="Select a UCI chess engine executable",
            wildcard="Windows executables (*.exe)|*.exe|All files|*.*",
            style=wx.FLP_OPEN | wx.FLP_FILE_MUST_EXIST,
        )
        self.engine_path_picker.SetName("UCI analysis engine executable path")
        engine_root.Add(self.engine_path_picker, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 12)
        engine_buttons = wx.BoxSizer(wx.HORIZONTAL)
        apply_engine = wx.Button(engine_page, label="Test and apply selected engine")
        apply_engine.SetName("Probe the selected UCI engine and save it only after a successful handshake")
        apply_engine.Bind(wx.EVT_BUTTON, self._probe_selected_engine)
        engine_buttons.Add(apply_engine, 0, wx.RIGHT, 8)
        test_engine = wx.Button(engine_page, label="Test configured engine")
        test_engine.SetName("Test the currently configured UCI engine")
        test_engine.Bind(wx.EVT_BUTTON, self._test_configured_engine)
        engine_buttons.Add(test_engine, 0)
        engine_root.Add(engine_buttons, 0, wx.LEFT | wx.RIGHT | wx.TOP, 12)
        analysis_source_label = wx.StaticText(engine_page, label="Analysis engine source")
        analysis_source_label.SetName("Analysis engine source setting label")
        engine_root.Add(analysis_source_label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 12)
        self.analysis_source_choice = wx.Choice(
            engine_page, choices=["Local UCI executable", "Lichess registered cloud engine"],
        )
        self.analysis_source_choice.SetName(
            "Select local UCI or connected Lichess cloud engine for analysis and local engine play"
        )
        saved_source = frame.database.get_setting("engine.analysis_backend", "local")
        self.analysis_source_choice.SetSelection(1 if saved_source == "lichess_external" else 0)
        engine_root.Add(self.analysis_source_choice, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        cloud_id = (frame.database.get_setting("engine.cloud.id", "") or "").strip()
        cloud_name = (frame.database.get_setting("engine.cloud.name", "") or "").strip()
        self.cloud_engine_choice = wx.Choice(engine_page, choices=[])
        self.cloud_engine_choice.SetName("Select one of your registered Lichess remote analysis engines")
        self._cloud_engine_records = []
        if cloud_id:
            self._cloud_engine_records.append({"id": cloud_id, "name": cloud_name or cloud_id})
            self.cloud_engine_choice.Append(f"{cloud_name or 'Saved engine'} · {cloud_id}")
            self.cloud_engine_choice.SetSelection(0)
        engine_root.Add(wx.StaticText(engine_page, label="Registered Lichess cloud engine"),
                        0, wx.LEFT | wx.RIGHT | wx.TOP, 12)
        engine_root.Add(self.cloud_engine_choice, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 12)
        cloud_buttons = wx.BoxSizer(wx.HORIZONTAL)
        self.refresh_cloud_engines_button = wx.Button(engine_page, label="Refresh cloud engines")
        self.refresh_cloud_engines_button.SetName(
            "Load engines registered to the configured Lichess account using its engine:read token"
        )
        self.refresh_cloud_engines_button.Bind(wx.EVT_BUTTON, self._refresh_cloud_engines)
        cloud_buttons.Add(self.refresh_cloud_engines_button, 0, wx.RIGHT, 8)
        self.connect_cloud_engine_button = wx.Button(engine_page, label="Test and connect cloud engine")
        self.connect_cloud_engine_button.SetName(
            "Verify the selected remote engine responds, then securely save its credential and select it for analysis"
        )
        self.connect_cloud_engine_button.Bind(wx.EVT_BUTTON, self._connect_cloud_engine)
        cloud_buttons.Add(self.connect_cloud_engine_button, 0)
        engine_root.Add(cloud_buttons, 0, wx.LEFT | wx.RIGHT | wx.TOP, 12)
        cloud_help = wx.StaticText(engine_page, label=(
            "Register and run an external engine provider through Lichess first. Create a Lichess API token with "
            "engine:read, configure it under Lichess & live, refresh this list, then test and connect an engine. "
            "Its client secret is stored in Windows Credential Manager. The local UCI path remains saved and "
            "can be selected at any time."
        ))
        cloud_help.SetName("Steps, requirements, and secure storage for connecting remote Lichess engines")
        cloud_help.Wrap(760)
        engine_root.Add(cloud_help, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 12)
        embed_form("Engine & analysis", engine_page, "Position and live engine settings",
                   StockfishSettingsDialog(self, frame.database), lambda form: form.save())
        embed_form("Engine & analysis", engine_page, "Whole-game review settings",
                   GameAnalysisSettingsDialog(self, frame.database), lambda form: form.save())

        ai_page = make_page(
            "AI coach",
            "Provider endpoint, model, coaching presets, speech commentary, and response limits.",
        )
        embed_form("AI coach", ai_page, "AI coach and commentary",
                   AICoachSettingsDialog(self, frame.database), lambda form: form.save())

        on_device_page = make_page(
            "On-device intelligence",
            "Configure Maia-3 local move prediction and automatic updates to trained player-style models.",
        )
        on_device_root = self._page_sizers["On-device intelligence"]
        self.maia_path_picker = wx.FilePickerCtrl(
            on_device_page,
            path=_maia3_executable(frame.database) or "",
            message="Select the Maia-3 UCI executable",
            wildcard="Windows executables (*.exe)|*.exe|All files|*.*",
            style=wx.FLP_OPEN,
        )
        self.maia_path_picker.SetName("Path to the optional Maia-3 UCI engine executable")
        maia_path_label = wx.StaticText(on_device_page, label="Maia-3 UCI executable (optional)")
        maia_path_label.SetName("Maia-3 executable path setting label")
        on_device_root.Add(maia_path_label, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 12)
        on_device_root.Add(self.maia_path_picker, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 12)
        model_label = wx.StaticText(on_device_page, label="Neural model size")
        model_label.SetName("Maia-3 model size setting label")
        on_device_root.Add(model_label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 12)
        self.maia_model_choice = wx.Choice(
            on_device_page, choices=["5M · fastest CPU model", "23M · larger CPU model", "79M · largest model"]
        )
        self.maia_model_choice.SetName("Choose Maia-3 neural model size; 5M is recommended for CPU use")
        maia_models = ("maia3-5m", "maia3-23m", "maia3-79m")
        current_model = frame.database.get_setting("ml.maia3.model", "maia3-5m") or "maia3-5m"
        self.maia_model_choice.SetSelection(maia_models.index(current_model) if current_model in maia_models else 0)
        on_device_root.Add(self.maia_model_choice, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 12)
        elo_label = wx.StaticText(on_device_page, label="Player rating for Maia predictions (400–3000)")
        elo_label.SetName("Maia rating setting label")
        on_device_root.Add(elo_label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 12)
        try:
            maia_elo = int(frame.database.get_setting("ml.maia3.elo", "1500"))
        except ValueError:
            maia_elo = 1500
        self.maia_elo_spin = wx.SpinCtrl(on_device_page, min=400, max=3000, initial=max(400, min(3000, maia_elo)))
        self.maia_elo_spin.SetName("Player rating used to condition Maia-3 human move predictions")
        on_device_root.Add(self.maia_elo_spin, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        self.maia_auto_prediction = wx.CheckBox(on_device_page, label="Predict automatically when board positions change")
        self.maia_auto_prediction.SetName("Enable or disable automatic Maia-3 move predictions on supported boards")
        self.maia_auto_prediction.SetValue(
            frame.database.get_setting("ml.maia3.auto_prediction_enabled", "false").casefold() == "true"
        )
        on_device_root.Add(self.maia_auto_prediction, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        self.player_auto_learning = wx.CheckBox(on_device_page, label="Update trained player-style models after game imports")
        self.player_auto_learning.SetName("Enable or disable background updates to already-trained player-style models")
        self.player_auto_learning.SetValue(
            frame.database.get_setting("ml.player.auto_learn", "true").casefold() == "true"
        )
        on_device_root.Add(self.player_auto_learning, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        model_help = wx.StaticText(on_device_page, label=(
            "Maia-3 is optional and is installed separately; first prediction may download its selected weights. "
            "Automatic player learning only refreshes models you have already trained and runs in bounded background batches."
        ))
        model_help.SetName("Explanation of Maia installation and automatic player model updates")
        on_device_root.Add(model_help, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)

        storage_page = make_page(
            "Storage & library",
            "Manage the active SQLite game library, create or restore backups, and check database integrity.",
        )
        storage_root = self._page_sizers["Storage & library"]
        database_path_label = wx.StaticText(storage_page, label="Active game library file")
        database_path_label.SetName("Active SQLite game library path label")
        storage_root.Add(database_path_label, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 12)
        self.database_path = wx.TextCtrl(
            storage_page, value=str(frame.database.path), style=wx.TE_READONLY | wx.TE_DONTWRAP
        )
        self.database_path.SetName("Read-only active game library database file path")
        storage_root.Add(self.database_path, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 12)
        self.database_summary = wx.TextCtrl(
            storage_page, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP
        )
        self.database_summary.SetName("Read-only game library health and record counts")
        self.database_summary.SetMinSize((-1, 100))
        self.database_summary.ChangeValue(
            "Library status has not been checked in this session. Refresh runs integrity and record-count "
            "checks in the background, so the settings interface stays responsive."
        )
        storage_root.Add(self.database_summary, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)
        self.refresh_library_status_button = wx.Button(storage_page, label="Refresh library status")
        self.refresh_library_status_button.SetName(
            "Run game library integrity and record-count checks in the background"
        )
        self.refresh_library_status_button.Bind(wx.EVT_BUTTON, self._refresh_library_summary)
        storage_root.Add(self.refresh_library_status_button, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        storage_actions = (
            ("Change library location…", "Choose another active SQLite game library", "_change_database_location"),
            ("Create library backup…", "Save a consistent backup of the current game library", "_backup_database"),
            ("Restore library backup…", "Validate and restore a selected game library backup", "_restore_database"),
            ("Check and optimize library", "Run SQLite integrity checks and optimize library indexes", "_maintain_database"),
        )
        for label, accessible_name, method_name in storage_actions:
            button = wx.Button(storage_page, label=label)
            button.SetName(accessible_name)
            button.Bind(wx.EVT_BUTTON, lambda _event, method=method_name: self._open_setting(method))
            storage_root.Add(button, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)

        workspace_page = make_page(
            "Workspace",
            "Open live workspace status or diagnostics while keeping configuration in the settings center.",
        )
        for label, accessible_name, method in (
            ("Workspace dashboard…", "Review library, live connection, engine, and AI status", "_show_dashboard"),
            ("Run diagnostics…", "Inspect app, database, engine, and provider setup", "_show_diagnostics"),
        ):
            button = wx.Button(workspace_page, label=label)
            button.SetName(accessible_name)
            button.Bind(wx.EVT_BUTTON, lambda _event, target=method: self._open_setting(target))
            self._page_sizers["Workspace"].Add(button, 0, wx.ALL, 12)
        for title in self._page_sizers:
            self._page_sizers[title].FitInside(self._pages[title])
        root.Add(self.notebook, 1, wx.ALL | wx.EXPAND, 8)
        self.save_tab_button = wx.Button(panel, label="Save this tab")
        self.save_tab_button.SetName("Validate and save all controls on the selected settings tab")
        self.save_tab_button.Bind(wx.EVT_BUTTON, self._save_current_tab)
        root.Add(self.save_tab_button, 0, wx.RIGHT | wx.ALIGN_RIGHT, 8)
        self.notebook.Bind(wx.EVT_NOTEBOOK_PAGE_CHANGED, self._on_page_changed)
        if initial_tab:
            selected_tab = self.notebook.FindPage(self._pages.get(initial_tab))
            if selected_tab != wx.NOT_FOUND:
                self.notebook.SetSelection(selected_tab)
        self._update_save_button()
        close = wx.Button(panel, wx.ID_CLOSE, "Close")
        close.SetName("Close the settings center")
        close.Bind(wx.EVT_BUTTON, self._request_close)
        root.Add(close, 0, wx.ALL | wx.ALIGN_RIGHT, 8)
        panel.SetSizer(root)
        self.Bind(wx.EVT_WINDOW_DESTROY, self._destroy_form_owners)
        self.Bind(wx.EVT_CHAR_HOOK, self._on_key)
        self.Bind(wx.EVT_CLOSE, self._on_close)
        self._saved_tab_states = {
            title: self._capture_tab_state(title) for title in self._page_sizers
            if title != "Workspace"
        }

    @staticmethod
    def _setting_control_value(control):
        if isinstance(control, (wx.FilePickerCtrl, wx.DirPickerCtrl)):
            return control.GetPath()
        if isinstance(control, wx.CheckBox):
            return control.GetValue()
        if isinstance(control, wx.RadioBox):
            return control.GetSelection()
        if isinstance(control, wx.SpinCtrl):
            return control.GetValue()
        if isinstance(control, wx.ComboBox):
            return control.GetValue()
        if isinstance(control, wx.Choice):
            return control.GetSelection()
        if isinstance(control, wx.TextCtrl):
            return control.GetValue()
        return None

    def _capture_tab_state(self, title):
        state = {}
        pending = [self._pages[title]]
        value_types = (wx.FilePickerCtrl, wx.DirPickerCtrl, wx.CheckBox, wx.RadioBox,
                       wx.SpinCtrl, wx.ComboBox, wx.Choice, wx.TextCtrl)
        while pending:
            parent = pending.pop()
            children = parent.GetChildren()
            pending.extend(children)
            for control in children:
                if isinstance(control, value_types):
                    if isinstance(control, wx.TextCtrl):
                        style = control.GetWindowStyleFlag()
                        if style & wx.TE_READONLY:
                            continue
                        if style & wx.TE_PASSWORD:
                            # Detect that a masked credential was entered without
                            # retaining its contents in the dirty-state snapshot.
                            state[id(control)] = ("TextCtrl credential", bool(control.GetValue()))
                            continue
                    state[id(control)] = (type(control).__name__, self._setting_control_value(control))
        return state

    def _dirty_settings_tabs(self):
        return [title for title, saved_state in self._saved_tab_states.items()
                if self._capture_tab_state(title) != saved_state]

    def _confirm_discard_settings(self):
        dirty = self._dirty_settings_tabs()
        if not dirty:
            return True
        tabs = ", ".join(dirty)
        message = (f"Unsaved settings changes are present in: {tabs}.\n\n"
                   "Choose Yes to discard these edits and close, or No to return and save each changed tab.")
        return wx.MessageBox(message, "Discard unsaved settings?",
                             wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self) == wx.YES

    def _mark_control_saved(self, title, control):
        state = self._saved_tab_states.get(title)
        if state is not None:
            state[id(control)] = (type(control).__name__, self._setting_control_value(control))

    def _request_close(self, _event=None):
        if self._confirm_discard_settings():
            self.EndModal(wx.ID_CANCEL)

    def _on_close(self, event):
        if not self._confirm_discard_settings():
            event.Veto()
            return
        event.Skip()

    def _open_setting(self, method_name):
        if not self._confirm_discard_settings():
            return
        self.EndModal(wx.ID_OK)
        wx.CallAfter(getattr(self.frame, method_name), None)

    def _refresh_library_summary(self, _event=None):
        worker = getattr(self, "_storage_status_thread", None)
        if worker is not None and worker.is_alive():
            return "Library status check is already running."
        database = self.frame.database
        self.refresh_library_status_button.Enable(False)
        self.database_summary.ChangeValue("Checking database integrity and counting saved records…")

        def work():
            try:
                health = database.get_health_summary()
                metrics = database.get_workspace_metrics()
                result = (health, metrics, None)
            except Exception as exc:  # noqa: BLE001 - database state may change during a long check.
                log.exception("Could not refresh settings-center library status")
                result = (None, None, f"{type(exc).__name__}: {exc}")
            wx.CallAfter(self._finish_library_summary, database, result)

        self._storage_status_thread = threading.Thread(
            target=work, name="settings-library-status", daemon=True
        )
        self._storage_status_thread.start()
        return "Library status check started in the background."

    def _finish_library_summary(self, database, result):
        if getattr(self.frame, "_active_settings_center", None) is not self:
            return
        try:
            if self.IsBeingDeleted():
                return
        except (AttributeError, RuntimeError, wx.wxAssertionError):
            return
        health, metrics, error = result
        self.refresh_library_status_button.Enable(True)
        if error:
            self.database_summary.ChangeValue(f"Library status check failed: {error}")
            self.frame.announce_to_screen_reader(f"Library status check failed: {error}")
            return
        # A location change closes this dialog first. Ignore any late result if
        # an external workflow replaced the active connection meanwhile.
        if database is not self.frame.database:
            self.database_summary.ChangeValue("The active library changed. Refresh this page's status again.")
            return
        self.database_path.ChangeValue(str(database.path))
        self.database_summary.ChangeValue(
            f"Integrity: {health['integrity']}\n"
            f"Saved games: {health['game_count']}\n"
            f"Players: {metrics['players']}\n"
            f"Reviewed games: {metrics['reviewed_games']}\n"
            f"Saved repertoire lines: {metrics['opening_lines']}\n"
            f"Training exercises: {metrics['training_positions']}\n"
            f"Tournament events: {metrics['tournaments']}"
        )
        self.frame.announce_to_screen_reader(
            f"Library status checked. Integrity {health['integrity']}; "
            f"{health['game_count']} saved games."
        )

    def _test_configured_engine(self, _event=None):
        self.frame._test_engine_path(None)

    def _save_current_tab(self, _event=None):
        title = self.notebook.GetPageText(self.notebook.GetSelection())
        selected_analysis_backend = None
        if title == "Engine & analysis":
            selected_analysis_backend = ("lichess_external" if self.analysis_source_choice.GetSelection() == 1
                                         else "local")
            selected_engine = self.engine_path_picker.GetPath().strip()
            configured_engine = (self.frame.database.get_setting("engine.path", "") or "").strip()
            if selected_engine and selected_engine != configured_engine:
                message = "Test and apply the selected engine before saving its settings. The executable is saved only after a successful UCI handshake."
                self.frame.announce_to_screen_reader(message)
                wx.MessageBox(message, "Engine verification required", wx.OK | wx.ICON_INFORMATION, self)
                return
            if selected_analysis_backend == "lichess_external":
                cloud_id = (self.frame.database.get_setting("engine.cloud.id", "") or "").strip()
                try:
                    connected = bool(cloud_id and CredentialStore().get(_cloud_engine_credential_name(cloud_id)))
                except (RuntimeError, ValueError, OSError):
                    connected = False
                if not connected:
                    message = "Refresh the registered cloud engines and connect one before selecting cloud analysis."
                    self.frame.announce_to_screen_reader(message)
                    wx.MessageBox(message, "Cloud engine not connected", wx.OK | wx.ICON_INFORMATION, self)
                    return
        if title == "Lichess & live":
            if (self.spectator_analysis.GetValue()
                    and not _analysis_engine_configured(self.frame.database)):
                wx.MessageBox("Configure a local or cloud analysis engine before enabling live engine analysis.",
                              "Analysis engine required", wx.OK | wx.ICON_INFORMATION, self)
                return
        if title == "On-device intelligence":
            maia_path = self.maia_path_picker.GetPath().strip()
            if self.maia_auto_prediction.GetValue() and not maia_path:
                message = "Select the Maia-3 executable before enabling automatic predictions."
                self.frame.announce_to_screen_reader(message)
                wx.MessageBox(message, "Maia-3 executable required", wx.OK | wx.ICON_INFORMATION, self)
                return
            if maia_path and not Path(maia_path).is_file():
                message = "The selected Maia-3 path is not an existing file. Choose the installed UCI executable."
                self.frame.announce_to_screen_reader(message)
                wx.MessageBox(message, "Maia-3 executable not found", wx.OK | wx.ICON_INFORMATION, self)
                return
        previous_live_settings = None
        if title == "Lichess & live":
            database = self.frame.database
            previous_live_settings = {
                "engine.spectator_analysis": database.get_setting(
                    "engine.spectator_analysis",
                    database.get_setting("lichess.spectator_engine_analysis", "false"),
                ),
                "ai.live_commentary_enabled": database.get_setting("ai.live_commentary_enabled", "false"),
                "live.announcements_enabled": database.get_setting("live.announcements_enabled", "true"),
            }
        start_auto_learning = False
        try:
            with self.frame.database.settings_transaction():
                for form, save_callback in self._forms_by_page.get(title, []):
                    save_callback(form)
                if title == "Engine & analysis":
                    self.frame.database.set_setting("engine.analysis_backend", selected_analysis_backend)
                if title == "Lichess & live":
                    database = self.frame.database
                    database.set_setting("engine.spectator_analysis", str(self.spectator_analysis.GetValue()).lower())
                    database.set_setting("ai.live_commentary_enabled", str(self.live_commentary.GetValue()).lower())
                    database.set_setting("live.announcements_enabled", str(self.live_announcements.GetValue()).lower())
                    announcement_modes = ("every_move", "every_second_move", "status_only")
                    selection = self.live_frequency.GetSelection()
                    database.set_setting(
                        "lichess.live_announcement_mode",
                        announcement_modes[selection] if 0 <= selection < len(announcement_modes) else "every_move",
                    )
                if title == "On-device intelligence":
                    database = self.frame.database
                    previous_learning = database.get_setting("ml.player.auto_learn", "true").casefold() == "true"
                    database.set_setting("ml.maia3.executable", self.maia_path_picker.GetPath().strip())
                    models = ("maia3-5m", "maia3-23m", "maia3-79m")
                    selection = max(0, min(self.maia_model_choice.GetSelection(), len(models) - 1))
                    database.set_setting("ml.maia3.model", models[selection])
                    database.set_setting("ml.maia3.elo", str(self.maia_elo_spin.GetValue()))
                    database.set_setting("ml.maia3.auto_prediction_enabled", str(self.maia_auto_prediction.GetValue()).lower())
                    learning_enabled = self.player_auto_learning.GetValue()
                    database.set_setting("ml.player.auto_learn", str(learning_enabled).lower())
                    start_auto_learning = learning_enabled and not previous_learning
        except (ValueError, RuntimeError, OSError, TypeError, sqlite3.Error) as exc:
            self.frame.announce_to_screen_reader(f"Could not save {title} settings: {exc}")
            wx.MessageBox(str(exc), f"Could not save {title} settings",
                          wx.OK | wx.ICON_ERROR, self)
            return
        if title == "Lichess & live":
            self._save_live_settings(previous_live_settings)
        if title == "General & access":
            self.frame._register_windows_hotkeys()
        if title == "Engine & analysis":
            configured = bool(self.frame.database.get_setting("engine.path", ""))
            self.frame._engine_probe_item.Enable(configured)
            configured = _analysis_engine_configured(self.frame.database)
            self.frame._spectator_analysis_item.Enable(configured)
        if start_auto_learning:
            self.frame._queue_auto_player_learning()
        if title != "Workspace":
            self._saved_tab_states[title] = self._capture_tab_state(title)
        self.frame.status.SetLabel(f"{title} settings saved.")
        self.frame.announce_to_screen_reader(self.frame.status.GetLabel())

    def _probe_selected_engine(self, _event=None):
        path = self.engine_path_picker.GetPath().strip()
        if not path:
            message = "Choose a UCI engine executable first."
            self.frame.announce_to_screen_reader(message)
            wx.MessageBox(message, "No engine selected", wx.OK | wx.ICON_INFORMATION, self)
            return
        self.frame._probe_engine_async(path, save_after_probe=True)

    def _refresh_cloud_engines(self, _event=None):
        worker = getattr(self, "_cloud_engine_refresh_thread", None)
        if worker is not None and worker.is_alive():
            return
        self.refresh_cloud_engines_button.Disable()
        self.frame.status.SetLabel("Loading registered Lichess cloud engines…")

        def work():
            try:
                token = CredentialStore().get("lichess_api_token")
                result = (list_lichess_external_engines(token or ""), None)
            except Exception as exc:  # noqa: BLE001 - API, token, and credential-vault errors vary.
                result = ([], str(exc))
            wx.CallAfter(self._finish_cloud_engine_refresh, result)

        self._cloud_engine_refresh_thread = threading.Thread(
            target=work, name="lichess-cloud-engine-list", daemon=True,
        )
        self._cloud_engine_refresh_thread.start()
        return "Loading registered Lichess cloud engines in the background."

    def _finish_cloud_engine_refresh(self, result):
        try:
            if self.IsBeingDeleted():
                return
        except (AttributeError, RuntimeError, wx.wxAssertionError):
            return
        records, error = result
        self.refresh_cloud_engines_button.Enable(True)
        if error:
            self.frame.status.SetLabel(f"Cloud engine list failed: {error}")
            self.frame.announce_to_screen_reader(self.frame.status.GetLabel())
            return
        selected_id = self.frame.database.get_setting("engine.cloud.id", "")
        self._cloud_engine_records = records
        self.cloud_engine_choice.Clear()
        for record in records:
            self.cloud_engine_choice.Append(f"{record['name']} · {record['id']}")
        selected = next((index for index, record in enumerate(records) if record["id"] == selected_id), 0)
        if records:
            self.cloud_engine_choice.SetSelection(selected)
            message = f"Found {len(records)} registered cloud engine(s). Select one and choose Test and connect cloud engine."
        else:
            message = "No cloud engines are registered to this Lichess account. Register an external engine provider first."
        self.frame.status.SetLabel(message)
        self.frame.announce_to_screen_reader(message)

    def _connect_cloud_engine(self, _event=None):
        selection = self.cloud_engine_choice.GetSelection()
        if not 0 <= selection < len(self._cloud_engine_records):
            message = "Refresh the cloud engine list and select a registered engine first."
            self.frame.announce_to_screen_reader(message)
            wx.MessageBox(message, "No cloud engine selected", wx.OK | wx.ICON_INFORMATION, self)
            return
        record = self._cloud_engine_records[selection]
        engine_id = str(record.get("id", ""))
        secret = str(record.get("clientSecret", ""))
        if not secret:
            message = "Lichess did not return a client secret. Create an API token with engine:read and refresh the list."
            self.frame.announce_to_screen_reader(message)
            wx.MessageBox(message, "Cloud engine credentials unavailable", wx.OK | wx.ICON_INFORMATION, self)
            return
        self.connect_cloud_engine_button.Disable()
        self.frame.status.SetLabel(f"Testing {record.get('name', 'cloud engine')}…")

        def work():
            try:
                remote = LichessExternalEngine(engine_id, secret)
                candidates = remote.analyse(
                    chess.STARTING_FEN, depth=None, time_limit=1.0, multipv=1,
                )
                if not candidates:
                    raise RuntimeError("The remote engine returned no legal analysis line.")
                error = None
            except Exception as exc:  # noqa: BLE001 - remote provider and network errors vary.
                error = str(exc)
            wx.CallAfter(self._finish_cloud_engine_connection, record, secret, error)

        self._cloud_engine_connect_thread = threading.Thread(
            target=work, name="lichess-cloud-engine-connect", daemon=True,
        )
        self._cloud_engine_connect_thread.start()
        return "Testing the selected Lichess cloud engine in the background."

    def _finish_cloud_engine_connection(self, record, secret, error):
        try:
            if self.IsBeingDeleted():
                return
        except (AttributeError, RuntimeError, wx.wxAssertionError):
            return
        self.connect_cloud_engine_button.Enable(True)
        if error:
            message = f"Cloud engine test failed: {error}"
            self.frame.status.SetLabel(message)
            self.frame.announce_to_screen_reader(message)
            wx.MessageBox(message, "Cloud engine test failed", wx.OK | wx.ICON_ERROR, self)
            return
        engine_id = str(record.get("id", ""))
        try:
            credential_name = _cloud_engine_credential_name(engine_id)
            CredentialStore().set(credential_name, secret)
            with self.frame.database.settings_transaction():
                self.frame.database.set_setting("engine.cloud.id", engine_id)
                self.frame.database.set_setting("engine.cloud.name", str(record.get("name", "Lichess cloud engine")))
                self.frame.database.set_setting("engine.analysis_backend", "lichess_external")
            self.analysis_source_choice.SetSelection(1)
        except Exception as exc:  # noqa: BLE001 - settings and OS credential vault failures vary.
            message = f"Cloud engine could not be connected: {exc}"
            self.frame.status.SetLabel(message)
            self.frame.announce_to_screen_reader(message)
            wx.MessageBox(message, "Cloud engine connection failed", wx.OK | wx.ICON_ERROR, self)
            return
        self._saved_tab_states["Engine & analysis"] = self._capture_tab_state("Engine & analysis")
        self.frame._spectator_analysis_item.Enable(True)
        message = f"Connected {record.get('name', 'Lichess cloud engine')} for analysis and local engine play."
        self.frame.status.SetLabel(message)
        self.frame.announce_to_screen_reader(message)
        _play_ui_sound("GenericNotify")

    def _on_page_changed(self, event):
        self._update_save_button()
        event.Skip()

    def _update_save_button(self):
        if hasattr(self, "save_tab_button"):
            title = self.notebook.GetPageText(self.notebook.GetSelection())
            self.save_tab_button.Enable(title not in {"Storage & library", "Workspace"})

    def _destroy_form_owners(self, event):
        if event.GetEventObject() is self:
            if getattr(self.frame, "_active_settings_center", None) is self:
                self.frame._active_settings_center = None
            for form in self._form_owners:
                if not form.IsBeingDeleted():
                    form.Destroy()
            self._form_owners.clear()
        event.Skip()

    def _save_live_settings(self, previous_values=None):
        """Apply already-committed Lichess/live settings to running UI and workers."""
        frame = self.frame
        desired = {
            "engine.spectator_analysis": self.spectator_analysis.GetValue(),
            "ai.live_commentary_enabled": self.live_commentary.GetValue(),
            "live.announcements_enabled": self.live_announcements.GetValue(),
        }
        previous_values = previous_values or {}

        spectator_item = frame._spectator_analysis_item
        spectator_item.Check(desired["engine.spectator_analysis"])
        previous_spectator = previous_values.get("engine.spectator_analysis", "false")
        if str(previous_spectator).casefold() != str(desired["engine.spectator_analysis"]).casefold():
            frame._toggle_spectator_analysis(None, persist=False)

        commentary_item = frame._live_commentary_item
        commentary_item.Check(desired["ai.live_commentary_enabled"])
        if str(previous_values.get("ai.live_commentary_enabled", "false")).casefold() != str(
                desired["ai.live_commentary_enabled"]).casefold():
            frame._toggle_live_commentary(None, persist=False)

        class AnnouncementEvent:
            def IsChecked(_self):
                return self.live_announcements.GetValue()

        if str(previous_values.get("live.announcements_enabled", "true")).casefold() != str(
                desired["live.announcements_enabled"]).casefold():
            frame._toggle_live_announcements(AnnouncementEvent(), persist=False)
        return True

    def _on_key(self, event):
        if _event_shortcut(event) == "ctrl+k":
            _open_command_palette(self)
            return
        if _event_shortcut(event) == "ctrl+s":
            self._save_current_tab()
            return
        if event.GetKeyCode() == wx.WXK_ESCAPE:
            self._request_close()
            return
        event.Skip()


class CommandPaletteDialog(AccessibleDialog):
    """Search and run application or current-board actions without losing board context."""

    _CATEGORY_ORDER = (
        "Current board", "Board and analysis", "Board and navigation", "Live games",
        "Study tools", "Training", "Tournament", "Chess intelligence", "Library",
        "Workspace", "Dashboard quick actions", "Settings", "Form fields",
        "Read-only information", "Window controls", "Application control",
    )

    def __init__(self, parent, commands, *, context_provider=None, command_provider=None):
        super().__init__(parent, title="Chess Assistant command center",
                         size=_fit_dialog_to_work_area(parent, (900, 760)),
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self._commands = [
            item if isinstance(item, CommandPaletteEntry) else CommandPaletteEntry(
                item[0], item[1], item[2], item[0].split(" / ", 1)[0],
                f"Open {item[1]} from {item[0]}.",
            )
            for item in commands
        ]
        self._command_signature = self._commands_signature(self._commands)
        self._visible_commands = []
        self._context_provider = context_provider
        self._command_provider = command_provider
        self._action_status = "Choose an action. Board actions run here and leave this command center open."
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        instructions = wx.StaticText(
            panel,
            label=("Search actions across the application. From a chessboard, board commands run without "
                   "closing this window; use the context panel to read the current position, analysis, and status. "
                   "Press Enter to run the selected action."),
        )
        instructions.SetName("Command center usage instructions")
        root.Add(instructions, 0, wx.ALL | wx.EXPAND, 10)
        search_row = wx.BoxSizer(wx.HORIZONTAL)
        self.search = wx.TextCtrl(panel, style=wx.TE_PROCESS_ENTER)
        self.search.SetName("Search all app, settings, and current-board actions, including currently unavailable commands")
        self.search.SetHint("Search actions, settings, analysis, navigation, or window controls")
        self.search.Bind(wx.EVT_TEXT, self._filter)
        self.search.Bind(wx.EVT_TEXT_ENTER, self._run_selected)
        search_row.Add(self.search, 1, wx.RIGHT, 8)
        self.category = wx.Choice(panel, choices=["All commands"])
        self.category.SetName("Filter command center actions by workflow")
        self.category.Bind(wx.EVT_CHOICE, self._filter)
        search_row.Add(self.category, 0)
        root.Add(search_row, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)
        self.results = wx.ListBox(panel, style=wx.LB_SINGLE)
        self.results.SetName("Matching actions grouped by workspace and workflow")
        self.results.Bind(wx.EVT_LISTBOX, self._selection_changed)
        self.results.Bind(wx.EVT_LISTBOX_DCLICK, self._run_selected)
        root.Add(self.results, 1, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)
        self.info_tabs = wx.Notebook(panel)
        self.info_tabs.SetName("Command center information tabs")
        details_page = wx.Panel(self.info_tabs)
        details_root = wx.BoxSizer(wx.VERTICAL)
        self.details = wx.TextCtrl(
            details_page, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP
        )
        self.details.SetName("Command description or selected read-only workspace output")
        details_root.Add(self.details, 1, wx.ALL | wx.EXPAND, 8)
        details_page.SetSizer(details_root)
        self.info_tabs.AddPage(details_page, "Action details")
        context_page = wx.Panel(self.info_tabs)
        context_root = wx.BoxSizer(wx.VERTICAL)
        self.context = wx.TextCtrl(
            context_page, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP
        )
        self.context.SetName("Read-only current board position, analysis, and application status")
        self.context.SetMinSize((-1, 190))
        context_root.Add(self.context, 1, wx.ALL | wx.EXPAND, 8)
        context_page.SetSizer(context_root)
        self.info_tabs.AddPage(context_page, "Position & status")
        root.Add(self.info_tabs, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)
        self.action_status = wx.StaticText(panel, label=self._action_status)
        self.action_status.SetName("Command center action status")
        root.Add(self.action_status, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)
        buttons = wx.StdDialogButtonSizer()
        self.run_button = wx.Button(panel, wx.ID_OK, "Run command")
        self.run_button.SetName("Run the selected command or current-board action")
        self.run_button.SetDefault()
        self.run_button.Bind(wx.EVT_BUTTON, self._run_selected)
        buttons.AddButton(self.run_button)
        self.refresh_context_button = wx.Button(panel, label="Refresh context")
        self.refresh_context_button.SetName("Refresh the current position, analysis, and status snapshot")
        self.refresh_context_button.Bind(wx.EVT_BUTTON, self._refresh_context)
        buttons.AddButton(self.refresh_context_button)
        cancel = wx.Button(panel, wx.ID_CANCEL, "Cancel")
        buttons.AddButton(cancel)
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        panel.SetSizer(root)
        categories = sorted({item.category for item in self._commands if item.category},
                            key=self._category_sort_key)
        for item_category in categories:
            self.category.Append(item_category)
        self.category.SetSelection(0)
        self._filter(None)
        self._refresh_context()
        self._context_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._refresh_context, self._context_timer)
        self._context_timer.Start(1000)
        self.Bind(wx.EVT_CLOSE, self._stop_context_timer)
        self.search.SetFocus()

    def _filter(self, _event):
        query = self.search.GetValue().strip().casefold()
        previous = self.selected_command_id()
        selected_category = self.category.GetStringSelection() if self.category.GetCount() else "All commands"
        self.results.Clear()
        self._visible_commands = []
        for item in sorted(self._commands, key=self._command_sort_key):
            if selected_category != "All commands" and item.category != selected_category:
                continue
            if query and query not in (
                f"{item.path} {item.label} {item.description} {item.shortcut} {item.keywords}"
            ).casefold():
                continue
            self._visible_commands.append(item)
            unavailable = "   (currently unavailable)" if not item.enabled else ""
            shortcut = f"   [{item.shortcut}]" if item.shortcut else ""
            index = self.results.Append(f"{item.category} · {item.label}{shortcut}{unavailable}   [{item.path}]")
            if item.identifier == previous:
                self.results.SetSelection(index)
        if self.results.GetSelection() == wx.NOT_FOUND and self.results.GetCount():
            self.results.SetSelection(0)
        selected = self.selected_command()
        self.run_button.Enable(selected is not None and selected.enabled)
        self._selection_changed(None)

    @classmethod
    def _category_sort_key(cls, category):
        try:
            rank = cls._CATEGORY_ORDER.index(category)
        except ValueError:
            rank = len(cls._CATEGORY_ORDER)
        return rank, category.casefold()

    @classmethod
    def _command_sort_key(cls, item):
        rank, category = cls._category_sort_key(item.category)
        return rank, category, item.label.casefold(), item.path.casefold(), str(item.identifier)

    def _selection_changed(self, _event):
        index = self.results.GetSelection()
        if 0 <= index < len(self._visible_commands):
            item = self._visible_commands[index]
            availability = "Available now." if item.enabled else "Unavailable now; it cannot be run in the current application state."
            shortcut = f"\nKeyboard shortcut: {item.shortcut}" if item.shortcut else ""
            self.details.ChangeValue(
                f"{item.label}{shortcut}\nWorkflow: {item.path}\n{availability}\n{item.description}"
            )
        else:
            self.details.ChangeValue("No matching action. Clear the search or choose another workflow.")

    def selected_command_id(self):
        item = self.selected_command()
        return item.identifier if item is not None else None

    def selected_command(self):
        index = self.results.GetSelection()
        if 0 <= index < len(self._visible_commands):
            return self._visible_commands[index]
        return None

    def _run_selected(self, _event=None):
        item = self.selected_command()
        if item is None:
            return
        selected_identifier = item.identifier
        if self._command_provider is not None:
            if not self._refresh_commands():
                self.action_status.SetLabel("Could not verify that action is still available. Try again.")
                return
            item = next((command for command in self._visible_commands
                         if command.identifier == selected_identifier), None)
        if item is None:
            self.action_status.SetLabel("That action is no longer available in this view.")
            return
        if not item.enabled:
            self.action_status.SetLabel(f"{item.label} is unavailable in the current application state.")
            return
        if item.callback is not None and item.keep_open:
            try:
                result = item.callback()
                self._refresh_commands()
                if isinstance(result, CommandPaletteOutput):
                    title = result.title.strip() or "Read-only information"
                    value = result.text.strip() or f"{title} is empty or not available yet."
                    self.details.ChangeValue(f"{title}\n\n{value}")
                    self.info_tabs.SetSelection(0)
                    self.action_status.SetLabel(f"Showing {title}. Use the Action details tab to read it.")
                elif isinstance(result, str) and result.strip():
                    self.action_status.SetLabel(result)
                else:
                    self.action_status.SetLabel(f"Ran {item.label}. Command center remains open.")
            except Exception as exc:  # noqa: BLE001 - board callbacks vary by board type.
                self.action_status.SetLabel(_report_command_center_error(self, item, exc))
            self._refresh_context(None)
            return
        self.EndModal(wx.ID_OK)

    def _refresh_commands(self):
        """Re-read dynamic labels and availability while preserving search and selection."""
        if self._command_provider is None:
            return True
        try:
            commands = self._command_provider()
            commands = [
                item if isinstance(item, CommandPaletteEntry) else CommandPaletteEntry(
                    item[0], item[1], item[2], item[0].split(" / ", 1)[0],
                    f"Open {item[1]} from {item[0]}.",
                )
                for item in commands
            ]
            signature = self._commands_signature(commands)
            if signature == self._command_signature:
                return True
            self._command_signature = signature
            self._commands = commands
            selected_category = self.category.GetStringSelection() if self.category.GetCount() else "All commands"
            categories = sorted({item.category for item in self._commands if item.category},
                                key=self._category_sort_key)
            self.category.Clear()
            self.category.Append("All commands")
            for item_category in categories:
                self.category.Append(item_category)
            category_index = self.category.FindString(selected_category)
            self.category.SetSelection(category_index if category_index != wx.NOT_FOUND else 0)
            self._filter(None)
            return True
        except Exception as exc:  # noqa: BLE001 - workspace state can change during async updates.
            log.debug("Could not refresh command-center actions", exc_info=True)
            self.action_status.SetLabel(f"Could not refresh available actions ({type(exc).__name__}).")
            return False

    @staticmethod
    def _commands_signature(commands):
        """Track only user-visible command state so polling does not redraw an unchanged list."""
        return tuple(
            (str(item.identifier), item.path, item.label, item.category, item.description,
             bool(item.enabled), item.shortcut, item.keywords)
            for item in commands if isinstance(item, CommandPaletteEntry)
        )

    def _refresh_context(self, _event=None):
        if self._command_provider is not None:
            self._refresh_commands()
        if self._context_provider is None:
            self.context.ChangeValue("Application commands are available. Open a chessboard to see its live position and analysis here.")
            return
        try:
            self.context.ChangeValue(self._context_provider())
        except Exception as exc:  # noqa: BLE001 - context providers depend on the active board.
            log.debug("Could not refresh command center context", exc_info=True)
            self.context.ChangeValue(f"Context is temporarily unavailable ({type(exc).__name__}).")

    def _stop_context_timer(self, event):
        if self._context_timer.IsRunning():
            self._context_timer.Stop()
        event.Skip()


class TextDisplayDialog(AccessibleDialog):
    """Read-only, selectable long-form text for history and reports."""

    def __init__(self, parent, title, text):
        super().__init__(parent, title=title, size=(700, 500))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        self.content = wx.TextCtrl(panel, value=text, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.content.SetName(title)
        root.Add(self.content, 1, wx.ALL | wx.EXPAND, 10)
        close = wx.Button(panel, wx.ID_OK, "Close")
        close.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK))
        root.Add(close, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)
        self.content.SetFocus()


class GameReportDialog(AccessibleDialog):
    """Selectable text report with a native PDF export action."""

    def __init__(self, parent, report: str):
        super().__init__(parent, title="AI and Stockfish post-game report", size=(900, 700))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        self.content = wx.TextCtrl(panel, value=report,
                                   style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_DONTWRAP)
        self.content.SetName("Detailed AI coaching and Stockfish game report")
        root.Add(self.content, 1, wx.ALL | wx.EXPAND, 10)
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        save = wx.Button(panel, label="Export PDF…")
        save.SetName("Export this game report as a PDF document")
        save.Bind(wx.EVT_BUTTON, self._export_pdf)
        buttons.Add(save, 0, wx.RIGHT, 8)
        close = wx.Button(panel, wx.ID_OK, "Close")
        close.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK))
        buttons.Add(close, 0)
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)
        self.content.SetFocus()

    def _export_pdf(self, _event):
        with wx.FileDialog(
            self, "Save game report as PDF", wildcard="PDF files (*.pdf)|*.pdf",
            style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT,
        ) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            try:
                path = write_text_pdf(self.content.GetValue(), dialog.GetPath())
            except OSError as exc:
                wx.MessageBox(f"Could not export the PDF: {exc}", "PDF export failed",
                              wx.OK | wx.ICON_ERROR, self)
                return
        wx.MessageBox(f"Report saved to {path}.", "PDF exported", wx.OK | wx.ICON_INFORMATION, self)


class MoveAnnotationDialog(AccessibleDialog):
    """Edit a PGN comment and its board-rendered arrows/square marks."""

    def __init__(self, parent, comment="", *, arrow_from="", arrow_to="", mark_square="", color="Green"):
        super().__init__(parent, title="Annotate selected chess position", size=(560, 480))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        self.comment = wx.TextCtrl(panel, value=comment, style=wx.TE_MULTILINE | wx.TE_WORDWRAP)
        self.comment.SetName("PGN text comment for selected position")
        self.arrow_from = wx.TextCtrl(panel, value=arrow_from)
        self.arrow_from.SetName("Arrow starting square, for example e2")
        self.arrow_to = wx.TextCtrl(panel, value=arrow_to)
        self.arrow_to.SetName("Arrow destination square, for example e4")
        self.mark_square = wx.TextCtrl(panel, value=mark_square)
        self.mark_square.SetName("Optional single square to color, for example d5")
        self.color = wx.Choice(panel, choices=["Green", "Red", "Blue", "Yellow"])
        self.color.SetName("Color for arrow and square annotation")
        self.color.SetSelection(max(0, self.color.FindString(color.title())))
        for label, control in (("Comment", self.comment), ("Arrow from square (optional)", self.arrow_from),
                               ("Arrow to square (required with an arrow start)", self.arrow_to),
                               ("Mark one square (optional)", self.mark_square), ("Annotation color", self.color)):
            root.Add(wx.StaticText(panel, label=label), 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
            root.Add(control, 1, wx.ALL | wx.EXPAND, 6)
        buttons = wx.StdDialogButtonSizer()
        save = wx.Button(panel, wx.ID_OK, "Save annotation")
        save.SetDefault()
        buttons.AddButton(save)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)

    @staticmethod
    def _square(value, label):
        text = value.strip().casefold()
        if not text:
            return ""
        if not re.fullmatch(r"[a-h][1-8]", text):
            raise ValueError(f"{label} must be a square such as e4.")
        return text

    def get_values(self):
        source = self._square(self.arrow_from.GetValue(), "Arrow start square")
        destination = self._square(self.arrow_to.GetValue(), "Arrow destination")
        marked = self._square(self.mark_square.GetValue(), "Marked square")
        if bool(source) != bool(destination):
            raise ValueError("Enter both arrow squares or leave both blank.")
        comment = self.comment.GetValue().strip()
        if len(comment) > 4000:
            raise ValueError("PGN position comment cannot exceed 4,000 characters.")
        return {"comment": comment, "arrow_from": source, "arrow_to": destination,
                "mark_square": marked, "color": self.color.GetStringSelection().casefold()}


def _read_board_annotation(database, key):
    try:
        records = json.loads(database.get_setting("board.position_annotations", "{}") or "{}")
    except (TypeError, json.JSONDecodeError):
        return None
    record = records.get(key) if isinstance(records, dict) else None
    return record if isinstance(record, dict) else None


def _write_board_annotation(database, key, record):
    try:
        records = json.loads(database.get_setting("board.position_annotations", "{}") or "{}")
    except (TypeError, json.JSONDecodeError):
        records = {}
    if not isinstance(records, dict):
        records = {}
    if any((record.get("comment"), record.get("arrow_from"), record.get("mark_square"))):
        records[key] = record
        records = dict(list(records.items())[-1000:])
    else:
        records.pop(key, None)
    database.set_setting("board.position_annotations", json.dumps(records, ensure_ascii=False))


def _local_annotation_key(fen):
    return "local:" + fen


def _annotation_as_pgn_comment(record):
    if not record:
        return ""
    color_codes = {"green": "G", "red": "R", "blue": "B", "yellow": "Y"}
    color = color_codes.get(str(record.get("color", "green")).casefold(), "G")
    directives = []
    source = record.get("arrow_from", "")
    target = record.get("arrow_to", "")
    if source and target:
        directives.append(f"[%cal {color}{source}{target}]")
    square = record.get("mark_square", "")
    if square:
        directives.append(f"[%csl {color}{square}]")
    return " ".join(part for part in (str(record.get("comment", "")).strip(), *directives) if part)


def _describe_local_annotation(record):
    parts = [str(record.get("comment", "")).strip()] if record.get("comment") else []
    if record.get("arrow_from") and record.get("arrow_to"):
        parts.append(f"{record.get('color', 'green')} arrow from {record['arrow_from']} to {record['arrow_to']}")
    if record.get("mark_square"):
        parts.append(f"{record.get('color', 'green')} marked square {record['mark_square']}")
    return ". ".join(parts)


def _apply_position_annotation(owner, *, database, board_panel, fen, key, announcer):
    old = _read_board_annotation(database, key) or {}
    code_to_color = {"G": "Green", "R": "Red", "B": "Blue", "Y": "Yellow"}
    default_color = "Green"
    try:
        comment = _annotation_as_pgn_comment(old)
        arrow = re.search(r"\[%cal\s+([GRBY])([a-h][1-8])([a-h][1-8])\]", comment)
        square = re.search(r"\[%csl\s+([GRBY])([a-h][1-8])\]", comment)
        default_color = code_to_color.get(arrow.group(1) if arrow else square.group(1) if square else "G", "Green")
        dialog = MoveAnnotationDialog(
            owner,
            old.get("comment", ""),
            arrow_from=arrow.group(2) if arrow else "",
            arrow_to=arrow.group(3) if arrow else "",
            mark_square=square.group(2) if square else "",
            color=default_color,
        )
        if dialog.ShowModal() != wx.ID_OK:
            return None
        record = dialog.get_values()
    except ValueError as exc:
        wx.MessageBox(str(exc), "Invalid position annotation", wx.OK | wx.ICON_ERROR, owner)
        return None
    finally:
        if "dialog" in locals():
            dialog.Destroy()
    _write_board_annotation(database, key, record)
    color_names = {"green": "green", "red": "red", "blue": "blue", "yellow": "yellow"}
    arrows = []
    squares = []
    if record["arrow_from"] and record["arrow_to"]:
        arrows.append((chess.parse_square(record["arrow_from"]),
                       chess.parse_square(record["arrow_to"]), color_names[record["color"]]))
    if record["mark_square"]:
        squares.append((chess.parse_square(record["mark_square"]), color_names[record["color"]]))
    board_panel.set_annotation_marks(arrows, squares)
    parts = []
    if record["comment"]:
        parts.append(record["comment"])
    if arrows:
        parts.append(f"{record['color']} arrow from {record['arrow_from']} to {record['arrow_to']}")
    if squares:
        parts.append(f"{record['color']} mark on {record['mark_square']}")
    text = "Position annotation saved. " + (". ".join(parts) if parts else "Annotation cleared.")
    display = getattr(owner, "annotation_output", None)
    if display is not None:
        display.ChangeValue(" ".join(parts) if parts else "No local annotation on this position.")
    announcer(text)
    return record


class PGNVariationDialog(AccessibleDialog):
    """Browse PGN branches as selectable SAN lines without changing replay state."""

    def __init__(self, parent, variations: list[PGNVariation], truncated: bool = False):
        super().__init__(parent, title="Saved PGN variations", size=(720, 460))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        note = "Select an alternate branch to read its SAN continuation. Main-line replay and saved analysis are unchanged."
        if truncated:
            note += " Output was truncated at the configured safety limit."
        root.Add(wx.StaticText(panel, label=note), 0, wx.ALL | wx.EXPAND, 8)
        self.lines = variations
        self.list = wx.ListBox(panel, choices=[line.label for line in variations], style=wx.LB_SINGLE)
        self.list.SetName("Alternate PGN variations")
        self.list.Bind(wx.EVT_LISTBOX, self._select)
        root.Add(self.list, 1, wx.ALL | wx.EXPAND, 8)
        self.details = wx.TextCtrl(panel, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.details.SetName("Selected variation SAN continuation")
        self.details.SetMinSize((-1, 100))
        root.Add(self.details, 0, wx.ALL | wx.EXPAND, 8)
        close = wx.Button(panel, wx.ID_OK, "Close")
        close.SetDefault()
        close.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK))
        root.Add(close, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)
        if self.lines:
            self.list.SetSelection(0)
            self._select(None)
        else:
            self.details.SetValue("This game has no alternate PGN branches at the selected position.")
        self.list.SetFocus()

    def _select(self, _event):
        index = self.list.GetSelection()
        if 0 <= index < len(self.lines):
            variation = self.lines[index]
            self.details.SetValue(f"{variation.label}. SAN continuation: {variation.san_line}")


class TrainingPositionSetupDialog(AccessibleDialog):
    """Create an exercise from the selected, legally validated position."""

    def __init__(self, parent, suggested_line=""):
        super().__init__(parent, title="Save training exercise", size=(620, 330))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        self.prompt = wx.TextCtrl(panel, value="Find the best move and explain the idea.")
        self.prompt.SetName("Training exercise prompt")
        self.solution = wx.TextCtrl(panel, value=suggested_line, style=wx.TE_MULTILINE | wx.TE_WORDWRAP)
        self.solution.SetName("Expected solution line in SAN, separated by spaces")
        self.theme = wx.Choice(panel, choices=["Tactics", "Endgame", "Strategy", "Defense", "Calculation", "Other"])
        self.theme.SetName("Training exercise theme")
        self.theme.SetSelection(0)
        for label, control in (("Exercise prompt", self.prompt), ("Theme", self.theme),
                               ("Solution line (SAN moves)", self.solution)):
            root.Add(wx.StaticText(panel, label=label), 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)
            root.Add(control, 1, wx.ALL | wx.EXPAND, 8)
        root.Add(wx.StaticText(panel, label="The first legal move is scored; the remaining line is revealed after a correct answer."),
                 0, wx.ALL | wx.EXPAND, 8)
        buttons = wx.StdDialogButtonSizer()
        save = wx.Button(panel, wx.ID_OK, "Save exercise")
        save.SetDefault()
        buttons.AddButton(save)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)

    def get_values(self):
        prompt = self.prompt.GetValue().strip()
        line = self.solution.GetValue().replace("\n", " ").split()
        return prompt, line, self.theme.GetStringSelection()


class ChessLessonsDialog(AccessibleDialog):
    """Sequential chess course with narrated lessons and persistent board practice."""

    def __init__(self, parent, database):
        super().__init__(parent, title="Teach Me | Chess learning studio", size=(1120, 760))
        self.database = database
        self.progress = database.get_chess_lesson_progress([lesson["id"] for lesson in LESSONS])
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        hero = wx.Panel(panel)
        hero_sizer = wx.BoxSizer(wx.VERTICAL)
        eyebrow = wx.StaticText(hero, label="CHESS ASSISTANT  /  LEARNING STUDIO")
        eyebrow.SetName("Teach Me learning studio section")
        eyebrow.SetForegroundColour(wx.Colour(38, 111, 87))
        hero_sizer.Add(eyebrow, 0, wx.BOTTOM, 4)
        heading = wx.StaticText(hero, label="Learn chess, one idea at a time")
        heading.SetName("Teach Me course heading")
        heading_font = heading.GetFont()
        heading_font.SetPointSize(max(heading_font.GetPointSize() + 5, 18))
        heading_font.SetWeight(wx.FONTWEIGHT_BOLD)
        heading.SetFont(heading_font)
        hero_sizer.Add(heading, 0, wx.BOTTOM, 5)
        intro = wx.StaticText(hero, label=(
            "Start with the selected first lesson under Start here. Read the short task, try it on the board, "
            "and your saved progress will unlock the next lesson."
        ))
        intro.SetName("Teach Me course directions")
        intro.Wrap(1040)
        hero_sizer.Add(intro, 0, wx.EXPAND)
        hero.SetSizer(hero_sizer)
        root.Add(hero, 0, wx.EXPAND | wx.ALL, 18)

        progress_row = wx.BoxSizer(wx.HORIZONTAL)
        self.course_progress_label = wx.StaticText(panel, label="0 lessons completed")
        self.course_progress_label.SetName("Overall chess course completion")
        progress_row.Add(self.course_progress_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 12)
        self.course_progress = wx.Gauge(panel, range=len(LESSONS), style=wx.GA_HORIZONTAL)
        self.course_progress.SetName("Overall chess course progress bar")
        progress_row.Add(self.course_progress, 1, wx.ALIGN_CENTER_VERTICAL)
        root.Add(progress_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 16)

        body = wx.BoxSizer(wx.HORIZONTAL)
        path_panel = wx.Panel(panel)
        path_sizer = wx.BoxSizer(wx.VERTICAL)
        path_heading = wx.StaticText(path_panel, label="YOUR LEARNING PATH")
        path_heading.SetName("Course navigation heading")
        path_sizer.Add(path_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.BOTTOM, 10)
        self.tree = wx.TreeCtrl(path_panel, style=wx.TR_HAS_BUTTONS | wx.TR_SINGLE | wx.TR_DEFAULT_STYLE)
        self.tree.SetName("Chess course lessons and completion status")
        self.tree.SetMinSize((320, 480))
        self._lesson_items = {}
        self._lessons_by_id = {lesson["id"]: lesson for lesson in LESSONS}
        course_root = self.tree.AddRoot("Chess course")
        roots = {}
        for index, lesson in enumerate(LESSONS):
            if lesson["unit"] not in roots:
                unit_label = ("Start here — begin with lesson 1" if lesson["unit"] == "Start here"
                              else lesson["unit"])
                roots[lesson["unit"]] = self.tree.AppendItem(course_root, unit_label)
            status = self.progress[lesson["id"]]
            previous_id = previous_lesson_id(lesson["id"])
            previous_done = previous_id is None or bool(self.progress[previous_id]["completed"])
            prefix = "Completed: " if status["completed"] else ("Available: " if previous_done else "Locked: ")
            item = self.tree.AppendItem(roots[lesson["unit"]], prefix + lesson["title"])
            # Modern wx exposes item data directly (as a string); the legacy
            # wx.TreeItemData wrapper is deprecated and can vary by wx build.
            self.tree.SetItemData(item, lesson["id"])
            self._lesson_items[lesson["id"]] = item
        path_sizer.Add(self.tree, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        path_panel.SetSizer(path_sizer)
        path_panel.SetMinSize((350, -1))
        body.Add(path_panel, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self.tree.ExpandAll()
        self.tree.Bind(wx.EVT_TREE_SEL_CHANGED, self._select_lesson)
        self.tree.Bind(wx.EVT_TREE_ITEM_ACTIVATED, self._activate_tree_item)
        self.tree.Bind(wx.EVT_KEY_DOWN, self._tree_key_down)
        self.Bind(wx.EVT_CHAR_HOOK, self._dialog_char_hook)
        lesson_panel = wx.Panel(panel)
        right = wx.BoxSizer(wx.VERTICAL)
        self.lesson_title = wx.StaticText(lesson_panel, label="Select a lesson")
        self.lesson_title.SetName("Selected lesson title")
        lesson_title_font = self.lesson_title.GetFont()
        lesson_title_font.SetPointSize(max(lesson_title_font.GetPointSize() + 3, 15))
        lesson_title_font.SetWeight(wx.FONTWEIGHT_BOLD)
        self.lesson_title.SetFont(lesson_title_font)
        right.Add(self.lesson_title, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.BOTTOM, 10)
        self.lesson_summary = wx.StaticText(lesson_panel, label="Your current lesson and next step will appear here.")
        self.lesson_summary.SetName("Selected lesson summary and next step")
        self.lesson_summary.Wrap(700)
        right.Add(self.lesson_summary, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)
        self.progress_label = wx.StaticText(lesson_panel, label="")
        self.progress_label.SetName("Chess course completion and answer count")
        right.Add(self.progress_label, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)
        self.article = wx.TextCtrl(lesson_panel, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.article.SetName("Selected chess lesson explanation")
        right.Add(self.article, 1, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)
        actions = wx.BoxSizer(wx.HORIZONTAL)
        self.practice_button = wx.Button(lesson_panel, label="Practice this lesson")
        self.practice_button.SetName("Start the selected lesson's accessible chessboard challenge")
        self.practice_button.Bind(wx.EVT_BUTTON, self._start_selected)
        self.practice_button.SetDefault()
        actions.Add(self.practice_button, 0, wx.RIGHT, 8)
        self.keyboard_hint = wx.StaticText(lesson_panel, label="Practice keys: Shift+T task  ·  H hint")
        self.keyboard_hint.SetName("Teach Me practice keyboard shortcut reminder")
        actions.Add(self.keyboard_hint, 1, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 4)
        close = wx.Button(lesson_panel, wx.ID_OK, "Close")
        close.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK))
        actions.Add(close, 0)
        right.Add(actions, 0, wx.EXPAND | wx.ALL, 10)
        lesson_panel.SetSizer(right)
        body.Add(lesson_panel, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        root.Add(body, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        panel.SetSizer(root)
        first = next((lesson for lesson in LESSONS
                      if not self.progress[lesson["id"]]["completed"]
                      and (previous_lesson_id(lesson["id"]) is None
                           or self.progress[previous_lesson_id(lesson["id"])]["completed"])),
                     LESSONS[-1])
        self.tree.SelectItem(self._lesson_items[first["id"]])
        self._select_lesson(None)
        self.tree.SetFocus()

    def _update_course_progress(self):
        completed = sum(bool(item["completed"]) for item in self.progress.values())
        self.course_progress.SetValue(completed)
        self.course_progress_label.SetLabel(f"{completed} of {len(LESSONS)} lessons completed")

    def _selected_lesson(self):
        return self._lesson_for_item(self.tree.GetSelection())

    def _lesson_for_item(self, item):
        if not item or not item.IsOk():
            return None
        item_data = self.tree.GetItemData(item)
        if isinstance(item_data, str):
            lesson_id = item_data
        else:
            lesson_id = item_data.GetData() if item_data else None
        return self._lessons_by_id.get(lesson_id)

    def _activate_tree_item(self, event):
        item = event.GetItem() if event and hasattr(event, "GetItem") else self.tree.GetSelection()
        lesson = self._lesson_for_item(item)
        if lesson:
            self._start_selected(None, lesson)

    def _tree_key_down(self, event):
        if event.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            self._activate_tree_item(event)
            return
        event.Skip()

    def _dialog_char_hook(self, event):
        if (wx.Window.FindFocus() is self.tree
                and event.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER)):
            self._activate_tree_item(None)
            return
        event.Skip()

    def _select_lesson(self, _event):
        self._update_course_progress()
        lesson = self._selected_lesson()
        if not lesson:
            self.practice_button.Disable()
            self.lesson_title.SetLabel("Choose your next lesson")
            self.lesson_summary.SetLabel("Select an available topic from Your learning path.")
            self.article.ChangeValue("Choose a lesson from the tree.")
            return
        index = LESSONS.index(lesson)
        status = self.progress[lesson["id"]]
        previous_id = previous_lesson_id(lesson["id"])
        unlocked = previous_id is None or bool(self.progress[previous_id]["completed"])
        self.practice_button.Enable(unlocked)
        self.lesson_title.SetLabel(lesson["title"] if unlocked else f"Locked: {lesson['title']}")
        self.lesson_summary.SetLabel(lesson["summary"])
        self.lesson_summary.Wrap(max(420, self.GetClientSize().width - 440))
        if not unlocked:
            self.article.ChangeValue("This lesson is locked. Complete the previous lesson's board challenge to unlock it.")
            self.progress_label.SetLabel(f"Locked lesson {index + 1} of {len(LESSONS)}.")
            return
        state = "Completed" if status["completed"] else "Ready to learn"
        self.progress_label.SetLabel(
            f"{lesson['unit']}  |  Lesson {index + 1} of {len(LESSONS)}  |  {state}  |  "
            f"{status['correct_answers']} correct answers, {status['attempts']} attempts"
        )
        guided_review = TEACHER_CHECKS.get(lesson["id"], "")
        self.article.ChangeValue(
            f"{lesson['title']}\n\n{lesson['summary']}\n\n{lesson['text']}\n\n{guided_review}"
            f"\n\n{INDEPENDENT_REVIEW}\n\n"
            "KEYS FOR THIS LESSON\n"
            "Lesson list: Up/Down selects a topic; Enter opens the selected lesson. Practice board: arrows explore "
            "squares; Enter selects a piece and then its destination. Shift+T repeats the task. H or Shift+H gives "
            "a hint. L lists legal moves, P describes the position, R flips the board, Shift+L speaks the last move, "
            "and Escape returns to the lesson list."
        )

    def _start_selected(self, _event, lesson=None):
        lesson = lesson or self._selected_lesson()
        if not lesson:
            return
        previous_id = previous_lesson_id(lesson["id"])
        if previous_id and not self.progress[previous_id]["completed"]:
            self._announce("Complete the previous lesson first.")
            return
        dialog = LessonPracticeDialog(self, lesson, self.database, previous_id)
        dialog.ShowModal()
        dialog.Destroy()
        self.progress = self.database.get_chess_lesson_progress([item["id"] for item in LESSONS])
        self.tree.SetItemText(self._lesson_items[lesson["id"]],
                              ("Completed: " if self.progress[lesson["id"]]["completed"] else "Available: ") + lesson["title"])
        self._select_lesson(None)
        next_id = next_lesson_id(lesson["id"])
        if next_id and self.progress[lesson["id"]]["completed"]:
            next_lesson = next(item for item in LESSONS if item["id"] == next_id)
            self.tree.SetItemText(self._lesson_items[next_id], "Available: " + next_lesson["title"])
            self.tree.SelectItem(self._lesson_items[next_id])

    def _announce(self, message):
        frame = self.GetParent()
        if hasattr(frame, "announce_to_screen_reader"):
            frame.announce_to_screen_reader(message)


class LessonPracticeDialog(AccessibleDialog):
    """Keyboard accessible, retryable lesson challenge that saves every answer."""

    def __init__(self, parent, lesson, database, previous_lesson_id):
        super().__init__(parent, title=f"Practice lesson | {lesson['title']}", size=(740, 800))
        self.lesson = lesson
        self.database = database
        self.previous_lesson_id = previous_lesson_id
        self.position = chess.Board(lesson["fen"])
        self.solution = list(lesson["solution"])
        self.line_index = 0
        self.source_square = None
        self.completed = False
        self._started = time.monotonic()
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        lesson_heading = wx.StaticText(panel, label=lesson["title"])
        lesson_heading.SetName("Current chess practice lesson")
        lesson_heading_font = lesson_heading.GetFont()
        lesson_heading_font.SetPointSize(max(lesson_heading_font.GetPointSize() + 3, 15))
        lesson_heading_font.SetWeight(wx.FONTWEIGHT_BOLD)
        lesson_heading.SetFont(lesson_heading_font)
        root.Add(lesson_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.BOTTOM, 14)
        self.task_text = wx.StaticText(panel, label=lesson["prompt"])
        self.task_text.SetName("Current lesson task")
        self.task_text.Wrap(700)
        root.Add(self.task_text, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)
        answer_row = wx.BoxSizer(wx.HORIZONTAL)
        self.answer_progress_label = wx.StaticText(
            panel, label=f"Line progress: 0 of {len(self.solution)} moves"
        )
        self.answer_progress_label.SetName("Current lesson line move counter")
        answer_row.Add(self.answer_progress_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 10)
        self.answer_progress = wx.Gauge(panel, range=max(1, len(self.solution)), style=wx.GA_HORIZONTAL)
        self.answer_progress.SetName("Current lesson line completion bar")
        answer_row.Add(self.answer_progress, 1, wx.ALIGN_CENTER_VERTICAL)
        root.Add(answer_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.status = wx.TextCtrl(panel, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.status.SetName("Lesson challenge instructions, answer count, and feedback")
        self.status.SetMinSize((-1, 72))
        root.Add(self.status, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)
        self.board = ChessBoardPanel(
            panel, announce=self._announce, square_selected=self._select_square,
            shortcut_pressed=self._handle_board_shortcut,
        )
        self.board.SetName("Chess lesson practice board; arrows explore squares, Enter selects source and destination")
        self.board.set_position(self.position.fen())
        root.Add(self.board, 1, wx.ALIGN_CENTER | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        help_row = wx.BoxSizer(wx.HORIZONTAL)
        self.repeat_task_button = wx.Button(panel, label="Repeat task  ·  Shift+T")
        self.repeat_task_button.SetName("Repeat the lesson task; keyboard shortcut Shift plus T")
        self.repeat_task_button.Bind(wx.EVT_BUTTON, lambda _event: self._announce_lesson_task())
        help_row.Add(self.repeat_task_button, 0, wx.RIGHT, 8)
        self.hint_button = wx.Button(panel, label="Get a hint  ·  H")
        self.hint_button.SetName("Give a hint for the current lesson move; keyboard shortcut H")
        self.hint_button.Bind(wx.EVT_BUTTON, lambda _event: self._announce_lesson_hint())
        help_row.Add(self.hint_button, 0, wx.RIGHT, 8)
        key_note = wx.StaticText(panel, label="Explore with arrows. Enter selects the piece, then its destination.")
        key_note.SetName("Lesson board movement instructions")
        help_row.Add(key_note, 1, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 4)
        root.Add(help_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        command_row = wx.BoxSizer(wx.HORIZONTAL)
        self.command_finder_button = _add_board_command_finder(panel, self, command_row, border=3)
        root.Add(command_row, 0, wx.ALIGN_CENTER | wx.LEFT | wx.RIGHT | wx.BOTTOM, 4)
        self.close_button = wx.Button(panel, wx.ID_OK, "Finish practice")
        self.close_button.SetName("Close this lesson practice board and return to Teach Me")
        self.close_button.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK))
        root.Add(self.close_button, 0, wx.ALIGN_RIGHT | wx.ALL, 12)
        panel.SetSizer(root)
        self._announce_lesson_task()
        self.board.squares[self.board._cursor_square].SetFocus()

    def _update_lesson_progress(self):
        total = len(self.solution)
        current = min(self.line_index, total)
        self.answer_progress.SetValue(current)
        self.answer_progress_label.SetLabel(f"Line progress: {current} of {total} moves")

    def _announce(self, message):
        self.status.ChangeValue(message)
        frame = self.GetParent()
        if hasattr(frame, "_announce"):
            frame._announce(message)

    def _handle_board_shortcut(self, event):
        return _practice_board_shortcut(self, event)

    def _announce_lesson_task(self):
        self._update_lesson_progress()
        if self.completed:
            self._announce(f"Task complete: {self.lesson['prompt']} Your progress is saved.")
            return
        side = "White" if self.position.turn == chess.WHITE else "Black"
        move_number = min(self.line_index + 1, len(self.solution))
        self._announce(
            f"Task: {self.lesson['prompt']} {side} to move. Your next answer is move "
            f"{move_number} of {len(self.solution)}. Use arrows to explore; press Enter on a piece, "
            "then Enter on its destination."
        )

    def _announce_lesson_hint(self):
        if self.completed or self.line_index >= len(self.solution):
            self._announce("There is no hint needed; this lesson challenge is complete.")
            return
        unit_hints = {
            "Start here": "Look for a simple legal move that follows the task; the board starts with all pieces in place.",
            "Pieces and special rules": "Use the movement or special rule from this lesson, and keep your king safe.",
            "Openings": "Control the center and develop a knight or bishop before starting an attack.",
            "Middlegame": "Identify the target or pawn break in the task, then check the opponent's strongest reply.",
            "Tactics": "Look for forcing moves first: checks, captures, and attacks on undefended pieces.",
            "Endgames": "Activate your king or rook; calculate the route before advancing a pawn.",
        }
        try:
            move = self.position.parse_san(self.solution[self.line_index])
            piece = self.position.piece_at(move.from_square)
            color = "White" if piece and piece.color == chess.WHITE else "Black"
            piece_name = chess.piece_name(piece.piece_type) if piece else "piece"
            origin = chess.square_name(move.from_square)
            location_hint = f" Consider the {color.lower()} {piece_name} on {origin}."
        except (ValueError, IndexError):
            location_hint = " Review the pieces and their legal moves."
        self._announce(unit_hints.get(self.lesson.get("unit"), "Look for a legal move that directly serves the task.")
                        + location_hint + " The hint does not give away the destination square.")

    def _select_square(self, square, description):
        if self.completed:
            self._announce("This lesson is complete. Close practice to continue.")
            return
        piece = self.position.piece_at(square)
        if self.source_square is None:
            if piece is None or piece.color != self.position.turn:
                self._announce("No movable piece on this square.")
                return
            self.source_square = square
            self.board.set_selected_square(square)
            return
        source, self.source_square = self.source_square, None
        self.board.set_selected_square(None)
        candidates = [move for move in self.position.legal_moves
                      if move.from_square == source and move.to_square == square]
        if not candidates:
            _play_ui_sound("Error")
            self._announce("That move is not legal. Select a piece and destination again.")
            return
        move = next((move for move in candidates if move.promotion == chess.QUEEN), candidates[0])
        san = self.position.san(move)
        expected = self.solution[self.line_index]
        try:
            progress = self.database.record_chess_lesson_answer(
                self.lesson["id"], previous_lesson_id=self.previous_lesson_id,
                correct=(san == expected), complete=(san == expected and self.line_index == len(self.solution) - 1),
            )
        except (ValueError, sqlite3.Error) as exc:
            log.exception("Could not save chess lesson progress")
            self._announce(f"Could not save this answer: {exc}")
            return
        if san != expected:
            _play_ui_sound("Error")
            self._announce(f"{san} is legal, but this is not the lesson answer. Try again. "
                           f"Correct answers: {progress['correct_answers']}; attempts: {progress['attempts']}.")
            return
        self.position.push(move)
        self.line_index += 1
        self._last_move_san = san
        self.board.set_position(self.position.fen(), move)
        _play_ui_sound("Move")
        # The opponent's scripted answer is played automatically. The learner
        # must choose each of their own moves, and every answer is stored.
        while self.line_index < len(self.solution) and self.position.turn != chess.WHITE:
            reply_san = self.solution[self.line_index]
            try:
                reply = self.position.parse_san(reply_san)
            except ValueError:
                log.error("Invalid scripted reply %r in lesson %s", reply_san, self.lesson["id"])
                self._announce("This lesson's saved reply is invalid. Please report the lesson title.")
                return
            self.position.push(reply)
            self.line_index += 1
            self._last_move_san = reply_san
            self.board.set_position(self.position.fen(), reply)
            _play_ui_sound("Move")
        self._update_lesson_progress()
        if self.line_index >= len(self.solution):
            self.completed = True
            _play_ui_sound("Victory")
            self._announce(f"Lesson complete: {self.lesson['title']}. Correct answers: {progress['correct_answers']}; "
                           f"attempts: {progress['attempts']}. Your progress is saved. The next lesson is unlocked.")
        else:
            self._announce(f"Correct. The opponent replied {self.solution[self.line_index - 1]}. "
                           f"Your next move is position {self.line_index + 1} of {len(self.solution)}. "
                           f"Correct answers: {progress['correct_answers']}; attempts: {progress['attempts']}.")


class TrainingWorkspaceDialog(AccessibleDialog):
    """Browse saved puzzles and track success rates over practice sessions."""

    def __init__(self, parent, database, *, player=None):
        super().__init__(parent, title="Training workspace", size=(900, 620))
        self.database = database
        self.items = []
        self._generation_active = False
        player_names = [item["name"] for item in database.list_opponent_profiles(1000)]
        if player and not any(name.casefold() == player.casefold() for name in player_names):
            player_names.insert(0, player)
        self._player_filter_names = ["All players", *player_names]
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel,label=(
            "Exercises are generated from Stockfish-reviewed inaccuracies, mistakes, and missed wins. "
            "Analyze a saved game to add more automatically, or generate from reviews already in your library."
        )),0,wx.ALL|wx.EXPAND,8)
        progress_row = wx.BoxSizer(wx.HORIZONTAL)
        self.overall_progress_label = wx.StaticText(panel, label="Practice progress: loading")
        self.overall_progress_label.SetName("Overall training exercise success count")
        progress_row.Add(self.overall_progress_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 10)
        self.overall_progress = wx.Gauge(panel, range=100, style=wx.GA_HORIZONTAL)
        self.overall_progress.SetName("Overall training exercise success rate")
        progress_row.Add(self.overall_progress, 1, wx.ALIGN_CENTER_VERTICAL)
        root.Add(progress_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.list = wx.ListCtrl(panel, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        self.list.SetName("Saved chess training exercises and practice results")
        filter_row = wx.BoxSizer(wx.HORIZONTAL)
        player_label = wx.StaticText(panel, label="Player to move")
        player_label.SetName("Label for training exercise player filter")
        filter_row.Add(player_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.player_filter = wx.Choice(panel, choices=self._player_filter_names)
        self.player_filter.SetName("Filter exercises by player to move")
        self.player_filter.SetSelection(
            next((index for index, name in enumerate(self._player_filter_names)
                  if player and name.casefold() == player.casefold()), 0)
        )
        self.player_filter.Bind(wx.EVT_CHOICE, lambda _event: self._refresh())
        filter_row.Add(self.player_filter, 1, wx.RIGHT, 14)
        theme_label = wx.StaticText(panel, label="Theme")
        theme_label.SetName("Label for training exercise theme filter")
        filter_row.Add(theme_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.theme_filter = wx.Choice(panel, choices=["All themes", "Tactics", "Endgame", "Strategy", "Defense", "Calculation", "Other"])
        self.theme_filter.SetName("Filter training exercises by theme")
        self.theme_filter.SetSelection(0)
        self.theme_filter.Bind(wx.EVT_CHOICE,lambda _event:self._refresh())
        filter_row.Add(self.theme_filter, 1)
        root.Add(filter_row, 0, wx.ALL | wx.EXPAND, 8)
        for col, (title, width) in enumerate((("Exercise", 280), ("Theme", 100), ("Source game", 210),
                                               ("Attempts", 75), ("Solved", 75), ("Rate", 70))):
            self.list.InsertColumn(col, title, width=width)
        self.list.Bind(wx.EVT_LIST_ITEM_SELECTED, self._select)
        self.list.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self._practice)
        root.Add(self.list, 1, wx.ALL | wx.EXPAND, 10)
        self.details = wx.TextCtrl(panel, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.details.SetName("Selected exercise details and progress")
        self.details.SetMinSize((-1, 100))
        root.Add(self.details, 0, wx.ALL | wx.EXPAND, 10)
        row = wx.BoxSizer(wx.HORIZONTAL)
        self.open_source_button = wx.Button(panel, label="Open source game review")
        self.open_source_button.SetName("Open the original saved game at the position this exercise came from")
        self.open_source_button.Disable()
        self.open_source_button.Bind(wx.EVT_BUTTON, self._open_source_game)
        row.Add(self.open_source_button, 0, wx.RIGHT, 8)
        self.generate_button=wx.Button(panel,label="Generate from reviewed games")
        self.generate_button.SetName("Create training exercises from saved Stockfish review positions")
        self.generate_button.Bind(wx.EVT_BUTTON,self._generate_from_reviews)
        row.Add(self.generate_button,0,wx.RIGHT,8)
        self.practice_button = wx.Button(panel, label="Practice selected")
        self.practice_button.SetName("Practice the selected chess exercise; pressing Enter on an exercise also starts practice")
        self.practice_button.Bind(wx.EVT_BUTTON, self._practice)
        self.practice_button.Disable()
        row.Add(self.practice_button, 0, wx.RIGHT, 8)
        self.delete_button = wx.Button(panel, label="Delete exercise")
        self.delete_button.SetName("Delete the selected saved chess exercise")
        self.delete_button.Bind(wx.EVT_BUTTON, self._delete)
        self.delete_button.Disable()
        row.Add(self.delete_button, 0, wx.RIGHT, 8)
        close = wx.Button(panel, wx.ID_OK, "Close")
        close.SetName("Close the training workspace")
        close.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK))
        row.Add(close, 0)
        root.Add(row, 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        panel.SetSizer(root)
        self._refresh()
        self.list.SetFocus()
        wx.CallAfter(self._generate_from_reviews,None)

    def _refresh(self):
        selected_theme=self.theme_filter.GetStringSelection() if hasattr(self,"theme_filter") else "All themes"
        selected_player = self._selected_player_filter()
        self.items = []
        self._invalid_exercise_count = 0
        for item in self.database.get_training_positions():
            if selected_theme != "All themes" and item["theme"] != selected_theme:
                continue
            try:
                board = chess.Board(item["fen"])
                if not board.is_valid():
                    raise ValueError("invalid chess position")
                exercise_color = board.turn
                for san in item["solution_san"]:
                    board.push_san(san)
            except (ValueError, TypeError):
                self._invalid_exercise_count += 1
                log.error("Hiding invalid training exercise %r (position or solution is illegal)", item.get("id"))
                continue
            if selected_player:
                if not item.get("source_game_id"):
                    continue
                mover_name = item.get("white") if exercise_color == chess.WHITE else item.get("black")
                if not mover_name or mover_name.casefold() != selected_player.casefold():
                    continue
            self.items.append(item)
        attempts_total = sum(item["attempts"] for item in self.items)
        successes_total = sum(item["successes"] for item in self.items)
        success_rate = round(100 * successes_total / attempts_total) if attempts_total else 0
        self.overall_progress.SetValue(success_rate)
        self.overall_progress_label.SetLabel(
            f"Practice progress: {successes_total} solved of {attempts_total} attempts · {success_rate}%"
        )
        self.list.DeleteAllItems()
        self.practice_button.Disable()
        self.delete_button.Disable()
        self.open_source_button.Disable()
        for item in self.items:
            row = self.list.InsertItem(self.list.GetItemCount(), item["prompt"])
            source = f"{item.get('white') or '?'} vs {item.get('black') or '?'}" if item.get("source_game_id") else "Standalone position"
            attempts, successes = item["attempts"], item["successes"]
            rate = f"{100*successes//attempts}%" if attempts else "—"
            for col, value in enumerate((item["theme"], source, str(attempts), str(successes), rate), 1):
                self.list.SetItem(row, col, value)
            self.list.SetItemData(row, item["id"])
        if self.items:
            hidden = (f" {self._invalid_exercise_count} invalid saved exercise(s) were hidden."
                      if self._invalid_exercise_count else "")
            filtered_by = f" for {selected_player} to move" if selected_player else ""
            self.details.SetValue(
                f"{len(self.items)} exercise(s){filtered_by} in this view.{hidden} "
                "Select one and press Practice selected."
            )
        else:
            filters = []
            if selected_player:
                filters.append(f"player {selected_player} to move")
            if selected_theme != "All themes":
                filters.append(f"theme {selected_theme}")
            scope = " for " + " and ".join(filters) if filters else ""
            self.details.SetValue(
                f"No exercises match the current filters{scope}. The workspace is generating puzzles from saved Stockfish reviews. "
                "To create source material, open a game, choose Analyze whole game, then return here. "
                "You can also save a position from a game board with Save training exercise. "
                + (f"{self._invalid_exercise_count} invalid saved exercise(s) were hidden."
                   if self._invalid_exercise_count else "")
            )

    def _selected_player_filter(self):
        index = self.player_filter.GetSelection() if hasattr(self, "player_filter") else 0
        if not 0 <= index < len(self._player_filter_names):
            return None
        selected = self._player_filter_names[index]
        return None if selected == "All players" else selected

    def _generate_from_reviews(self,_event):
        if self._generation_active:
            return
        selected_player = self._selected_player_filter()
        self._generation_active=True
        self.generate_button.Disable()
        self.player_filter.Disable()
        self.theme_filter.Disable()
        self.details.SetValue(
            "Looking for reviewed critical positions and building validated exercises"
            + (f" for {selected_player}" if selected_player else "") + "…"
        )

        def work():
            try:
                created=self.database.generate_training_exercises_from_reviews(player=selected_player, limit=250)
                error=None
            except Exception as exc:
                log.exception("Could not generate training exercises from saved reviews")
                created,error=0,str(exc)
            wx.CallAfter(self._finish_generation,created,error,selected_player)

        threading.Thread(target=work,name="training-exercise-generation",daemon=True).start()

    def _finish_generation(self,created,error,player=None):
        self._generation_active=False
        if self.IsBeingDeleted():
            return
        self.generate_button.Enable()
        self.player_filter.Enable()
        self.theme_filter.Enable()
        self._refresh()
        if error:
            self.details.SetValue(f"Exercise generation failed: {error}. You can still save an exercise from a game board.")
            return
        if created:
            player_detail = f" for {player}" if player else ""
            self.details.SetValue(
                f"Created {created} validated exercise(s){player_detail} from saved Stockfish reviews. "
                "Select one and press Practice selected."
            )
        elif not self.items:
            self.details.SetValue(
                "No reviewed critical positions are saved yet. Open a game, choose Analyze whole game, and return here; "
                "the review will create exercises automatically. You can also choose Save training exercise on a game board."
            )
        owner=self.GetParent()
        while owner and not hasattr(owner,"_update_library_metrics"):
            owner=owner.GetParent()
        if owner:
            owner._update_library_metrics()

    def _selected(self):
        index = self.list.GetFirstSelected()
        return self.items[index] if 0 <= index < len(self.items) else None

    def _select(self, event):
        index = event.GetIndex()
        if not 0 <= index < len(self.items):
            return
        item = self.items[index]
        self.practice_button.Enable(True)
        self.delete_button.Enable(True)
        self.open_source_button.Enable(bool(item.get("source_game_id")))
        attempts = item["attempts"]
        rate = f"{100*item['successes']/attempts:.1f}%" if attempts else "not practiced yet"
        history = self.database.get_training_attempt_history(item["id"], 5)
        recent = "; ".join(f"{row['attempted_san']} — {'solved' if row['solved'] else 'try again'}"
                            for row in history) or "none yet"
        self.details.SetValue(f"{item['theme']} exercise: {item['prompt']}\nPosition: {item['fen']}\nSolution: {' '.join(item['solution_san'])}\n"
                              f"Attempts: {attempts}; solved: {item['successes']}; success rate: {rate}.\n"
                              f"Recent attempts: {recent}.")

    def _open_source_game(self, _event):
        item = self._selected()
        if not item or not item.get("source_game_id"):
            self.open_source_button.Disable()
            return
        game = self.database.get_game(item["source_game_id"])
        if not game:
            self.open_source_button.Disable()
            self.details.SetValue(
                "The source game is no longer in the library. This exercise remains available for practice."
            )
            return
        moves = self.database.get_game_moves(item["source_game_id"])
        viewer = GameViewerDialog(self, game, moves, self.database)
        source_ply = max(0, min(int(item.get("source_ply") or 0), len(moves)))
        # Open at the source position after constructing the replay; training and review
        # exercise and game review share the same zero-based ply convention.
        if source_ply:
            viewer._go(source_ply)
        viewer.ShowModal()
        viewer.Destroy()

    def _practice(self, _event):
        item = self._selected()
        if not item:
            wx.MessageBox("Select an exercise first.", "No exercise selected", wx.OK | wx.ICON_INFORMATION, self)
            return
        try:
            dialog = TrainingExerciseDialog(self, item, self.database)
        except (ValueError, TypeError) as exc:
            wx.MessageBox(f"This saved exercise has an invalid position or solution: {exc}",
                          "Invalid training exercise", wx.OK | wx.ICON_ERROR, self)
            self._refresh()
            return
        dialog.ShowModal()
        dialog.Destroy()
        self._refresh()

    def _delete(self, _event):
        item = self._selected()
        if not item:
            wx.MessageBox("Select an exercise first.", "No exercise selected", wx.OK | wx.ICON_INFORMATION, self)
            return
        if wx.MessageBox(f"Delete exercise: {item['prompt']}?", "Delete training exercise",
                         wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self) == wx.YES:
            self.database.delete_training_position(item["id"])
            self._refresh()


class TrainingExerciseDialog(AccessibleDialog):
    """Accessible two-square-at-a-time board exercise; only legal moves are accepted."""

    def __init__(self, parent, item, database, *, lichess_puzzle=False):
        super().__init__(parent, title="Practice chess exercise", size=(740, 760))
        self.item = item
        self.solution_san = list(item.get("solution_san", []))
        self.database = database
        self.lichess_puzzle = bool(lichess_puzzle)
        try:
            self.position = chess.Board(item["fen"])
        except (ValueError, TypeError) as exc:
            raise ValueError("The saved FEN cannot be parsed.") from exc
        if not self.position.is_valid():
            raise ValueError("Both kings and a legal position are required.")
        solution_board = self.position.copy()
        try:
            for san in item["solution_san"]:
                solution_board.push_san(san)
        except (ValueError, TypeError, KeyError) as exc:
            raise ValueError("The saved solution contains an illegal move.") from exc
        self.started = time.monotonic()
        self.source_square = None
        self.finished = False
        self._hint_level = 0
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        self.prompt_label = wx.StaticText(panel, label=item["prompt"])
        self.prompt_label.SetName("Training prompt")
        root.Add(self.prompt_label, 0, wx.ALL | wx.EXPAND, 10)
        progress_row = wx.BoxSizer(wx.HORIZONTAL)
        self.move_progress_label = wx.StaticText(panel, label="Your answer: move 0 of 1")
        self.move_progress_label.SetName("Training answer move counter")
        progress_row.Add(self.move_progress_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 10)
        self.move_progress = wx.Gauge(panel, range=1, style=wx.GA_HORIZONTAL)
        self.move_progress.SetName("Training exercise completion bar")
        progress_row.Add(self.move_progress, 1, wx.ALIGN_CENTER_VERTICAL)
        root.Add(progress_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.board = ChessBoardPanel(
            panel, announce=self._announce, square_selected=self._square_selected,
            shortcut_pressed=self._handle_board_shortcut,
        )
        self.board.set_position(item["fen"])
        root.Add(self.board, 1, wx.ALL | wx.ALIGN_CENTER, 10)
        command_row = wx.BoxSizer(wx.HORIZONTAL)
        self.command_finder_button = _add_board_command_finder(panel, self, command_row)
        root.Add(command_row, 0, wx.ALIGN_CENTER | wx.LEFT | wx.RIGHT | wx.BOTTOM, 4)
        self.status = wx.TextCtrl(panel, style=wx.TE_MULTILINE | wx.TE_READONLY)
        self.status.SetName("Training feedback")
        root.Add(self.status, 0, wx.ALL | wx.EXPAND, 8)
        close = wx.Button(panel, wx.ID_OK, "Finish practice")
        close.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK))
        root.Add(close, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)
        self.board.squares[self.board._cursor_square].SetFocus()

    def _handle_board_shortcut(self, event):
        shortcut = _event_shortcut(event)
        if shortcut == "h":
            self._give_puzzle_hint()
            return True
        if shortcut == "shift+h":
            self._reveal_puzzle_solution()
            return True
        return _practice_board_shortcut(self, event)

    def _give_puzzle_hint(self):
        if self.finished:
            self._announce("This puzzle is complete. Review the solution with Shift+H.")
            return
        try:
            move = self.position.parse_san(self.item["solution_san"][0])
            piece = self.position.piece_at(move.from_square)
            piece_name = chess.piece_name(piece.piece_type) if piece else "piece"
        except (ValueError, IndexError, KeyError, TypeError):
            self._announce("A hint is unavailable because this puzzle solution is invalid.")
            return
        messages = (
            f"Hint 1: Look for a forcing move with your {piece_name}.",
            f"Hint 2: The {piece_name} starts on {chess.square_name(move.from_square)}.",
            f"Hint 3: The destination is {chess.square_name(move.to_square)}.",
        )
        self._announce(messages[min(self._hint_level, len(messages) - 1)])
        self._hint_level = min(self._hint_level + 1, len(messages) - 1)

    def _reveal_puzzle_solution(self):
        try:
            board = self.position.copy()
            san_line = list(self.item["solution_san"])
            first_move = board.parse_san(san_line[0])
            for san in san_line:
                board.push_san(san)
        except (ValueError, IndexError, KeyError, TypeError):
            self._announce("The saved puzzle solution is invalid and cannot be shown.")
            return
        self.board.set_annotation_marks(arrows=[(first_move.from_square, first_move.to_square, "green")])
        self._announce("Solution: " + ", then ".join(san_line) + ". The first move is marked on the board.")

    def _announce(self, text):
        self.status.SetValue(text)
        window=self.GetParent()
        while window and not hasattr(window,"announce_to_screen_reader"):
            window=window.GetParent()
        if window: window.announce_to_screen_reader(text)

    def _square_selected(self, square, description):
        if self.finished:
            self._announce("This exercise is complete. Close it or return to training.")
            return
        piece = self.position.piece_at(square)
        if self.source_square is None:
            if piece is None or piece.color != self.position.turn:
                self._announce("No movable piece on this square.")
                return
            self.source_square = square
            self.board.set_selected_square(square)
            return
        source = self.source_square
        self.source_square = None
        self.board.set_selected_square(None)
        candidates = [move for move in self.position.legal_moves
                      if move.from_square == source and move.to_square == square]
        if not candidates:
            self._announce("That is not a legal move. Select a piece and destination again.")
            return
        move = next((move for move in candidates if move.promotion == chess.QUEEN), candidates[0])
        san = self.position.san(move)
        expected = self.item["solution_san"][0]
        elapsed = int((time.monotonic() - self.started) * 1000)
        correct = san == expected
        self.database.record_training_attempt(self.item["id"], san, correct, elapsed)
        if not correct:
            self._announce(f"{san} is legal but is not the saved solution. Try another move.")
            return
        self.position.push(move)
        line = [san]
        for reply in self.item["solution_san"][1:]:
            try:
                self.position.push_san(reply)
                line.append(reply)
            except ValueError:
                break
        self._last_move_san = line[-1] if line else san
        self.board.set_position(self.position.fen(), move)
        self.move_progress.SetValue(1)
        self.move_progress_label.SetLabel("Your answer: move 1 of 1 · solved")
        self.finished = True
        self._announce(f"Correct. Solution line: {' '.join(line)}. Exercise completed.")
        if self.lichess_puzzle:
            wx.CallAfter(self._ask_continue_puzzle)

    def _ask_continue_puzzle(self):
        choice = PuzzleCompletionDialog(self)
        result = choice.ShowModal()
        choice.Destroy()
        parent = self.GetParent()
        self.EndModal(wx.ID_OK)
        if result == wx.ID_YES and parent and hasattr(parent, "_fetch_next_puzzle"):
            wx.CallAfter(parent._fetch_next_puzzle)


class PuzzleCompletionDialog(AccessibleDialog):
    """Offer a clear, keyboard-accessible next-puzzle or return choice."""

    def __init__(self, parent):
        super().__init__(parent, title="Puzzle complete", size=(520, 190))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        message = wx.StaticText(panel, label="Puzzle solved. What would you like to do next?")
        message.SetName("Puzzle completion choice")
        root.Add(message, 1, wx.ALL | wx.EXPAND, 14)
        row = wx.BoxSizer(wx.HORIZONTAL)
        next_button = wx.Button(panel, wx.ID_YES, "Continue to next Lichess puzzle")
        next_button.SetName("Continue to the next Lichess puzzle")
        next_button.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_YES))
        back_button = wx.Button(panel, wx.ID_NO, "Return to puzzle tools")
        back_button.SetName("Return to Lichess puzzle tools")
        back_button.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_NO))
        row.Add(next_button, 0, wx.RIGHT, 8)
        row.Add(back_button, 0)
        root.Add(row, 0, wx.ALIGN_RIGHT | wx.ALL, 12)
        panel.SetSizer(root)
        next_button.SetDefault()


class CoachJournalEntryDialog(AccessibleDialog):
    """Write a durable coaching note or a measurable training goal."""

    def __init__(self, parent, *, game_id=None, fen=None):
        super().__init__(parent, title="Coach note or improvement goal", size=(600, 480))
        self.game_id, self.fen = game_id, fen
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        self.kind = wx.Choice(panel, choices=["Personal note", "Improvement goal"])
        self.kind.SetName("Journal entry type")
        self.kind.SetSelection(0)
        self.title = wx.TextCtrl(panel)
        self.title.SetName("Note or goal title")
        self.body = wx.TextCtrl(panel, style=wx.TE_MULTILINE | wx.TE_WORDWRAP)
        self.body.SetName("Details, target measure, and next action")
        self.due = wx.TextCtrl(panel)
        self.due.SetName("Optional goal target date YYYY-MM-DD")
        for label, control in (("Type", self.kind), ("Title", self.title), ("Details / measurable target", self.body),
                               ("Due date (goal only, optional)", self.due)):
            root.Add(wx.StaticText(panel, label=label), 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)
            root.Add(control, 1, wx.ALL | wx.EXPAND, 6)
        buttons = wx.StdDialogButtonSizer()
        save = wx.Button(panel, wx.ID_OK, "Save")
        save.SetDefault()
        buttons.AddButton(save)
        buttons.AddButton(wx.Button(panel, wx.ID_CANCEL, "Cancel"))
        buttons.Realize()
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)

    def save(self, database):
        database.save_journal_entry("note" if self.kind.GetSelection() == 0 else "goal",
                                    self.title.GetValue(), self.body.GetValue(),
                                    due_date=self.due.GetValue().strip() or None,
                                    game_id=self.game_id, fen=self.fen)


class CoachJournalDialog(AccessibleDialog):
    """Browse notes and goals, mark progress, and preserve game/FEN links."""

    def __init__(self, parent, database, *, game_id=None, fen=None):
        super().__init__(parent, title="Personal coach notes and goals", size=(820, 560))
        self.database, self.game_id, self.fen = database, game_id, fen
        self.entries = []
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        self.list = wx.ListCtrl(panel, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        self.list.SetName("Personal chess notes and improvement goals")
        for col, (label,width) in enumerate((("Type",90),("Title",360),("Status",90),("Due",120))):
            self.list.InsertColumn(col,label,width=width)
        self.list.Bind(wx.EVT_LIST_ITEM_SELECTED,self._select)
        root.Add(self.list,1,wx.ALL|wx.EXPAND,10)
        self.details=wx.TextCtrl(panel,style=wx.TE_MULTILINE|wx.TE_READONLY|wx.TE_WORDWRAP)
        self.details.SetName("Selected note or goal details and linked position")
        self.details.SetMinSize((-1,110))
        root.Add(self.details,0,wx.ALL|wx.EXPAND,8)
        row=wx.BoxSizer(wx.HORIZONTAL)
        add=wx.Button(panel,label="Add note or goal")
        add.Bind(wx.EVT_BUTTON,self._add)
        row.Add(add,0,wx.RIGHT,8)
        toggle=wx.Button(panel,label="Mark done / reopen")
        toggle.Bind(wx.EVT_BUTTON,self._toggle)
        row.Add(toggle,0,wx.RIGHT,8)
        delete=wx.Button(panel,label="Delete selected")
        delete.Bind(wx.EVT_BUTTON,self._delete)
        row.Add(delete,0,wx.RIGHT,8)
        progress=wx.Button(panel,label="Compare progress across reviewed games")
        progress.Bind(wx.EVT_BUTTON,self._show_progress)
        row.Add(progress,0,wx.RIGHT,8)
        close=wx.Button(panel,wx.ID_OK,"Close")
        close.Bind(wx.EVT_BUTTON,lambda _event:self.EndModal(wx.ID_OK))
        row.Add(close,0)
        root.Add(row,0,wx.ALIGN_RIGHT|wx.ALL,8)
        panel.SetSizer(root)
        self._refresh()

    def _refresh(self):
        self.entries=self.database.get_journal_entries()
        self.list.DeleteAllItems()
        for item in self.entries:
            row=self.list.InsertItem(self.list.GetItemCount(),item["kind"].title())
            for col,value in enumerate((item["title"],item["status"],item.get("due_date") or ""),1):
                self.list.SetItem(row,col,value)
            self.list.SetItemData(row,item["id"])
        self.details.SetValue(f"{len(self.entries)} saved personal note(s) and goal(s).")

    def _selected(self):
        index=self.list.GetFirstSelected()
        return self.entries[index] if 0<=index<len(self.entries) else None

    def _select(self,event):
        item=self.entries[event.GetIndex()]
        self.details.SetValue(f"{item['kind'].title()}: {item['title']} ({item['status']}).\n{item['body']}\n"
                              f"Target date: {item.get('due_date') or 'none'}. Linked game: {item.get('game_id') or 'none'}.\n"
                              f"Linked position: {item.get('fen') or 'none'}")

    def _add(self,_event):
        dialog=CoachJournalEntryDialog(self,game_id=self.game_id,fen=self.fen)
        if dialog.ShowModal()==wx.ID_OK:
            try: dialog.save(self.database)
            except ValueError as exc: wx.MessageBox(str(exc),"Could not save journal entry",wx.OK|wx.ICON_ERROR,self)
        dialog.Destroy()
        self._refresh()

    def _toggle(self,_event):
        item=self._selected()
        if not item: return
        self.database.set_journal_status(item["id"],"done" if item["status"]=="open" else "open")
        self._refresh()

    def _delete(self,_event):
        item=self._selected()
        if not item: return
        if wx.MessageBox(f"Delete {item['kind']} '{item['title']}'?","Delete journal entry",
                         wx.YES_NO|wx.NO_DEFAULT|wx.ICON_WARNING,self)==wx.YES:
            self.database.delete_journal_entry(item["id"])
            self._refresh()

    def _show_progress(self,_event):
        username=(self.database.get_setting("lichess.username","") or "").strip()
        if not username:
            wx.MessageBox("Set the exact player name used in your imported PGNs to compare your own reviewed moves.",
                          "Player name required",wx.OK|wx.ICON_INFORMATION,self); return
        try: report=self.database.historical_summary(username)
        except (sqlite3.Error,ValueError) as exc:
            wx.MessageBox(str(exc),"Progress history unavailable",wx.OK|wx.ICON_ERROR,self); return
        dialog=TextDisplayDialog(self,f"Progress history for {username}",report)
        dialog.ShowModal(); dialog.Destroy()


class GameOrganizationDialog(AccessibleDialog):
    """Apply tags and collections to one or more selected library games."""

    def __init__(self, parent, database, game_ids):
        super().__init__(parent,title="Tag and organize games",size=(600,420))
        self.database,self.game_ids=database,game_ids
        panel=wx.Panel(self); root=wx.BoxSizer(wx.VERTICAL)
        existing=database.get_game_tags(game_ids[0]) if game_ids else []
        self.tags=wx.TextCtrl(panel,value=", ".join(existing))
        self.tags.SetName("Comma-separated tags to apply to every selected game")
        row=wx.BoxSizer(wx.HORIZONTAL); row.Add(wx.StaticText(panel,label="Tags"),1,wx.ALIGN_CENTER_VERTICAL|wx.RIGHT,8); row.Add(self.tags,3)
        root.Add(row,0,wx.ALL|wx.EXPAND,10)
        self.collections=database.get_collections()
        self.collection=wx.Choice(panel,choices=[item["name"] for item in self.collections])
        self.collection.SetName("Choose a collection")
        row=wx.BoxSizer(wx.HORIZONTAL); row.Add(wx.StaticText(panel,label="Collection"),1,wx.ALIGN_CENTER_VERTICAL|wx.RIGHT,8); row.Add(self.collection,3)
        root.Add(row,0,wx.ALL|wx.EXPAND,10)
        self.new_name=wx.TextCtrl(panel)
        self.new_name.SetName("New collection name")
        row=wx.BoxSizer(wx.HORIZONTAL); row.Add(wx.StaticText(panel,label="Create collection"),1,wx.ALIGN_CENTER_VERTICAL|wx.RIGHT,8); row.Add(self.new_name,3)
        root.Add(row,0,wx.ALL|wx.EXPAND,10)
        root.Add(wx.StaticText(panel,label=f"Changes apply to {len(game_ids)} selected game(s). Tag replacement is intentional: enter all tags to retain."),0,wx.ALL|wx.EXPAND,10)
        buttons=wx.BoxSizer(wx.HORIZONTAL)
        apply=wx.Button(panel,label="Apply tags")
        apply.Bind(wx.EVT_BUTTON,self._apply_tags); buttons.Add(apply,0,wx.RIGHT,8)
        add=wx.Button(panel,label="Add to collection")
        add.Bind(wx.EVT_BUTTON,lambda _event:self._assign(True)); buttons.Add(add,0,wx.RIGHT,8)
        remove=wx.Button(panel,label="Remove from collection")
        remove.Bind(wx.EVT_BUTTON,lambda _event:self._assign(False)); buttons.Add(remove,0,wx.RIGHT,8)
        create=wx.Button(panel,label="Create and add")
        create.Bind(wx.EVT_BUTTON,self._create); buttons.Add(create,0,wx.RIGHT,8)
        close=wx.Button(panel,wx.ID_OK,"Close"); close.Bind(wx.EVT_BUTTON,lambda _event:self.EndModal(wx.ID_OK)); buttons.Add(close,0)
        root.Add(buttons,0,wx.ALIGN_RIGHT|wx.ALL,10); panel.SetSizer(root)

    def _apply_tags(self,_event):
        try: self.database.tag_games(self.game_ids,[tag.strip() for tag in self.tags.GetValue().split(",")])
        except ValueError as exc: wx.MessageBox(str(exc),"Could not tag games",wx.OK|wx.ICON_ERROR,self); return
        wx.MessageBox("Tags saved for the selected games.","Tags updated",wx.OK|wx.ICON_INFORMATION,self)

    def _assign(self,add):
        if self.collection.GetSelection()<0:
            wx.MessageBox("Create or select a collection first.","No collection selected",wx.OK|wx.ICON_INFORMATION,self); return
        try: self.database.assign_games_to_collection(self.collections[self.collection.GetSelection()]["id"],self.game_ids,add=add)
        except (ValueError,sqlite3.Error) as exc: wx.MessageBox(str(exc),"Collection update failed",wx.OK|wx.ICON_ERROR,self); return
        wx.MessageBox("Collection membership updated.","Collection updated",wx.OK|wx.ICON_INFORMATION,self)

    def _create(self,_event):
        try:
            collection_id=self.database.create_collection(self.new_name.GetValue())
            self.database.assign_games_to_collection(collection_id,self.game_ids)
        except (ValueError,sqlite3.Error) as exc:
            wx.MessageBox(str(exc),"Could not create collection",wx.OK|wx.ICON_ERROR,self); return
        wx.MessageBox("Collection created and selected games added.","Collection created",wx.OK|wx.ICON_INFORMATION,self)
        self.EndModal(wx.ID_OK)


class DuplicateGamesDialog(AccessibleDialog):
    """Background scan and explicitly confirmed merge for identical game records."""

    def __init__(self,parent,database):
        super().__init__(parent,title="Find duplicate games",size=(800,520))
        self.database,self.groups=database,[]
        panel=wx.Panel(self); root=wx.BoxSizer(wx.VERTICAL)
        self.list=wx.ListCtrl(panel,style=wx.LC_REPORT|wx.LC_SINGLE_SEL)
        self.list.SetName("Likely duplicate games with identical mainlines")
        for col,(label,width) in enumerate((("Keep",100),("Duplicates",100),("Players and date",520))): self.list.InsertColumn(col,label,width=width)
        root.Add(self.list,1,wx.ALL|wx.EXPAND,10)
        self.status=wx.StaticText(panel,label="Scanning the game library in the background…")
        self.status.SetName("Duplicate scan progress")
        root.Add(self.status,0,wx.ALL|wx.EXPAND,10)
        row=wx.BoxSizer(wx.HORIZONTAL)
        merge=wx.Button(panel,label="Merge selected group, keeping oldest")
        merge.Bind(wx.EVT_BUTTON,self._merge); row.Add(merge,0,wx.RIGHT,8)
        close=wx.Button(panel,wx.ID_OK,"Close"); close.Bind(wx.EVT_BUTTON,lambda _event:self.EndModal(wx.ID_OK)); row.Add(close,0)
        root.Add(row,0,wx.ALIGN_RIGHT|wx.ALL,8); panel.SetSizer(root)
        threading.Thread(target=self._scan_worker,name="duplicate-game-scan",daemon=True).start()

    def _scan_worker(self):
        try: groups=self.database.find_duplicate_games(); error=None
        except Exception as exc: log.exception("Duplicate game scan failed"); groups=[]; error=str(exc)
        wx.CallAfter(self._scan_finished,groups,error)

    def _scan_finished(self,groups,error):
        if self.IsBeingDeleted(): return
        self.groups=groups; self.list.DeleteAllItems()
        for index,group in enumerate(groups):
            first=group[0]
            row=self.list.InsertItem(self.list.GetItemCount(),str(first["id"]))
            self.list.SetItem(row,1,str(len(group)-1))
            players=f"{first.get('white') or '?'} vs {first.get('black') or '?'} — {first.get('date') or 'date unknown'}"
            self.list.SetItem(row,2,players); self.list.SetItemData(row,index)
        if error: self.status.SetLabel(f"Duplicate scan failed: {error}")
        elif not groups: self.status.SetLabel("No identical mainline duplicates were found.")
        else: self.status.SetLabel(f"Found {len(groups)} likely duplicate group(s). Each group has matching players, date, starting FEN, and full mainline.")

    def _merge(self,_event):
        index=self.list.GetFirstSelected()
        if not 0<=index<len(self.groups):
            wx.MessageBox("Select a duplicate group first.","No group selected",wx.OK|wx.ICON_INFORMATION,self); return
        group=self.groups[index]
        if wx.MessageBox(f"Keep game {group[0]['id']} and merge {len(group)-1} duplicate record(s)? Their tags and collection links will be preserved.",
                         "Confirm duplicate merge",wx.YES_NO|wx.NO_DEFAULT|wx.ICON_WARNING,self)!=wx.YES: return
        try: count=self.database.merge_duplicate_games(group[0]["id"],[item["id"] for item in group[1:]])
        except sqlite3.Error as exc: wx.MessageBox(str(exc),"Merge failed",wx.OK|wx.ICON_ERROR,self); return
        self.status.SetLabel(f"Merged {count} duplicate game record(s). Rescanning in the background…")
        threading.Thread(target=self._scan_worker,name="duplicate-game-rescan",daemon=True).start()


class TournamentSetupDialog(AccessibleDialog):
    def __init__(self,parent):
        super().__init__(parent,title="Create tournament",size=(620,500))
        panel=wx.Panel(self); root=wx.BoxSizer(wx.VERTICAL)
        self.name=wx.TextCtrl(panel); self.site=wx.TextCtrl(panel)
        self.start=wx.TextCtrl(panel); self.end=wx.TextCtrl(panel)
        self.player=wx.TextCtrl(panel,value="")
        self.notes=wx.TextCtrl(panel,style=wx.TE_MULTILINE|wx.TE_WORDWRAP)
        for label,control in (("Tournament / event name",self.name),("Venue or event link",self.site),
                              ("Start date YYYY-MM-DD (optional)",self.start),("End date YYYY-MM-DD (optional)",self.end),
                              ("Player being prepared",self.player),("Preparation notes",self.notes)):
            control.SetName(label)
            root.Add(wx.StaticText(panel,label=label),0,wx.LEFT|wx.RIGHT|wx.TOP,8)
            root.Add(control,1,wx.ALL|wx.EXPAND,6)
        buttons=wx.StdDialogButtonSizer(); save=wx.Button(panel,wx.ID_OK,"Create event"); save.SetDefault()
        buttons.AddButton(save); buttons.AddButton(wx.Button(panel,wx.ID_CANCEL,"Cancel")); buttons.Realize()
        root.Add(buttons,0,wx.ALIGN_RIGHT|wx.ALL,8); panel.SetSizer(root)

    def get_values(self):
        return {"name":self.name.GetValue(),"site":self.site.GetValue(),"start_date":self.start.GetValue().strip() or None,
                "end_date":self.end.GetValue().strip() or None,"player":self.player.GetValue(),"notes":self.notes.GetValue()}


class TournamentRoundDialog(AccessibleDialog):
    def __init__(self,parent,round_data=None,game_id=None):
        super().__init__(parent,title="Plan or update tournament round",size=(600,560))
        data=round_data or {}; panel=wx.Panel(self); root=wx.BoxSizer(wx.VERTICAL)
        self.round=wx.TextCtrl(panel,value=data.get("round_label",""))
        self.opponent=wx.TextCtrl(panel,value=data.get("opponent", ""))
        self.color=wx.Choice(panel,choices=["Unknown", "White", "Black"])
        self.color.SetSelection({None:0,"white":1,"black":2}.get(data.get("color"),0))
        self.result=wx.Choice(panel,choices=["Unfinished", "White won", "Draw", "Black won"])
        self.result.SetSelection({"*":0,"1-0":1,"1/2-1/2":2,"0-1":3}.get(data.get("result","*"),0))
        self.status=wx.Choice(panel,choices=["Scheduled", "Played", "Reviewed"])
        self.status.SetSelection({"scheduled":0,"played":1,"reviewed":2}.get(data.get("status","scheduled"),0))
        self.game=wx.TextCtrl(panel,value=str(data.get("game_id") or game_id or ""))
        self.notes=wx.TextCtrl(panel,value=data.get("notes", ""),style=wx.TE_MULTILINE|wx.TE_WORDWRAP)
        self.controls=(self.round,self.opponent,self.color,self.result,self.status,self.game,self.notes)
        for label,control in (("Round label (for example Round 4)",self.round),("Opponent",self.opponent),
                              ("Your color",self.color),("Result",self.result),("Round status",self.status),
                              ("Linked saved game ID (optional)",self.game),("Round notes",self.notes)):
            control.SetName(label); root.Add(wx.StaticText(panel,label=label),0,wx.LEFT|wx.RIGHT|wx.TOP,8)
            root.Add(control,1,wx.ALL|wx.EXPAND,6)
        buttons=wx.StdDialogButtonSizer(); save=wx.Button(panel,wx.ID_OK,"Save round"); save.SetDefault()
        buttons.AddButton(save); buttons.AddButton(wx.Button(panel,wx.ID_CANCEL,"Cancel")); buttons.Realize()
        root.Add(buttons,0,wx.ALIGN_RIGHT|wx.ALL,8); panel.SetSizer(root)

    def get_values(self):
        game_text=self.game.GetValue().strip()
        try: game_id=int(game_text) if game_text else None
        except ValueError as exc: raise ValueError("Linked saved game ID must be a whole number.") from exc
        return {"round_label":self.round.GetValue(),"opponent":self.opponent.GetValue(),
                "color":(None,"white","black")[self.color.GetSelection()],
                "result":("*","1-0","1/2-1/2","0-1")[self.result.GetSelection()],
                "status":("scheduled","played","reviewed")[self.status.GetSelection()],
                "game_id":game_id,"notes":self.notes.GetValue()}


def _validated_http_url(value):
    """Accept external HTTP(S) event links, rejecting venue text and unsafe schemes."""
    candidate = str(value or "").strip()
    if not candidate:
        return ""
    if "://" not in candidate:
        first_part = candidate.split("/", 1)[0]
        if "." not in first_part or any(character.isspace() for character in first_part):
            return ""
        candidate = "https://" + candidate
    try:
        parsed = urlsplit(candidate)
        if (parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or any(character.isspace() for character in parsed.netloc)):
            return ""
    except ValueError:
        return ""
    return candidate


class TournamentWorkspaceDialog(AccessibleDialog):
    """Plan events and rounds, link game records, and prepare against opponents."""

    def __init__(self,parent,database,selected_game_id=None):
        super().__init__(parent,title="Tournament preparation and round tracker",size=(980,640))
        self.database,self.selected_game_id=database,selected_game_id
        self.events=[]; self.rounds=[]; panel=wx.Panel(self); root=wx.BoxSizer(wx.VERTICAL)
        body=wx.BoxSizer(wx.HORIZONTAL)
        self.events_list=wx.ListCtrl(panel,style=wx.LC_REPORT|wx.LC_SINGLE_SEL)
        self.events_list.SetName("Tournament events")
        for col,(label,width) in enumerate((("Event",260),("Rounds",70),("Played",70))): self.events_list.InsertColumn(col,label,width=width)
        self.events_list.Bind(wx.EVT_LIST_ITEM_SELECTED,self._select_event)
        body.Add(self.events_list,1,wx.ALL|wx.EXPAND,8)
        self.rounds_list=wx.ListCtrl(panel,style=wx.LC_REPORT|wx.LC_SINGLE_SEL)
        self.rounds_list.SetName("Tournament round plan and review status")
        for col,(label,width) in enumerate((("Round",100),("Opponent",190),("Color",70),("Result",90),("Status",90))): self.rounds_list.InsertColumn(col,label,width=width)
        self.rounds_list.Bind(wx.EVT_LIST_ITEM_SELECTED,self._select_round)
        body.Add(self.rounds_list,2,wx.ALL|wx.EXPAND,8)
        root.Add(body,1,wx.EXPAND)
        self.details=wx.TextCtrl(panel,style=wx.TE_MULTILINE|wx.TE_READONLY|wx.TE_WORDWRAP)
        self.details.SetName("Tournament or round details")
        self.details.SetMinSize((-1,100)); root.Add(self.details,0,wx.ALL|wx.EXPAND,8)
        row=wx.WrapSizer(wx.HORIZONTAL)
        for label,handler in (("Create event",self._create_event),("Add / update round",self._add_round),
                              ("Open selected tournament page",self._open_event_page),
                              ("Import Chess-Results round sheet…",self._import_round_csv),
                              ("Match saved games",self._match_saved_games),
                              ("Open linked game review",self._open_game_review),("Mark round reviewed",self._mark_reviewed),
                              ("Prepare for opponent",self._prepare_opponent),
                              ("Delete event",self._delete_event)):
            button=wx.Button(panel,label=label)
            button.SetName({
                "Create event": "Create a local tournament event and set the player name and event dates",
                "Add / update round": "Add or update a tournament round and optionally link an imported game",
                "Open selected tournament page": "Open the selected tournament or Chess-Results page in the default browser",
                "Import Chess-Results round sheet…": "Import a downloaded Chess-Results or organizer CSV/XLSX pairing sheet",
                "Match saved games": "Link uniquely matching imported games to completed rounds using player, opponent, date, color, and result",
                "Open linked game review": "Open the saved game linked to the selected tournament round",
                "Mark round reviewed": "Mark the selected round complete after reviewing its linked game",
                "Prepare for opponent": "Create preparation from imported games by the selected round opponent",
                "Delete event": "Delete the selected tournament and its round plan",
            }[label])
            button.Bind(wx.EVT_BUTTON,handler); row.Add(button,0,wx.RIGHT|wx.BOTTOM,6)
            if label == "Open selected tournament page":
                self.open_event_page_button = button
                self.open_event_page_button.Disable()
            if label == "Match saved games":
                self.match_games_button = button
                self.match_games_button.Disable()
        close=wx.Button(panel,wx.ID_OK,"Close"); close.Bind(wx.EVT_BUTTON,lambda _event:self.EndModal(wx.ID_OK)); row.Add(close,0)
        root.Add(row,0,wx.ALIGN_RIGHT|wx.ALL,8); panel.SetSizer(root)
        self.Bind(wx.EVT_CHAR_HOOK,self._on_shortcut)
        self._refresh_events()

    def _on_shortcut(self,event):
        if event.ControlDown() and event.GetKeyCode() in (ord("I"),ord("i")):
            self._import_round_csv(None)
        else:
            event.Skip()

    def _match_saved_games(self, _event=None):
        event = self._selected_event()
        if not event:
            wx.MessageBox("Create or select a tournament before matching games.", "No event selected",
                          wx.OK | wx.ICON_INFORMATION, self)
            return
        if getattr(self, "_matching_games", False):
            return
        self._matching_games = True
        self.match_games_button.Disable()
        self.details.SetValue(
            f"Matching imported games to completed rounds in {event['name']}… "
            "Only unique player/opponent/date/color/result matches will be linked."
        )
        tournament_id = int(event["id"])

        def work():
            try:
                result, error = self.database.match_tournament_round_games(tournament_id), None
            except Exception as exc:  # noqa: BLE001 - surface database/match failures in the workspace.
                log.exception("Tournament game matching failed")
                result, error = None, str(exc)
            wx.CallAfter(self._finish_game_matching, tournament_id, result, error)

        threading.Thread(target=work, name="tournament-game-matching", daemon=True).start()

    def _finish_game_matching(self, tournament_id, result, error):
        self._matching_games = False
        if self.IsBeingDeleted():
            return
        self.match_games_button.Enable()
        if error:
            self.details.SetValue(f"Could not match saved games: {error}")
            return
        self._refresh_events(tournament_id)
        self.details.SetValue(
            f"Linked {result['matched']} unambiguous game(s). {result['ambiguous']} round(s) had multiple "
            f"possible matches; {result['unmatched']} completed round(s) had no match; "
            f"{result['scheduled']} scheduled round(s) were left unchanged."
        )

    def _import_round_csv(self,_event):
        event=self._selected_event()
        if not event:
            wx.MessageBox("Create or select an event before importing a round sheet.","No event selected",
                          wx.OK|wx.ICON_INFORMATION,self); return
        with wx.FileDialog(self,"Import Chess-Results or organizer round sheet",wildcard="Round sheets (*.csv;*.xlsx)|*.csv;*.xlsx|All files|*.*",
                           style=wx.FD_OPEN|wx.FD_FILE_MUST_EXIST) as dialog:
            if dialog.ShowModal()!=wx.ID_OK: return
            path=dialog.GetPath()
        try:
            rounds=read_round_sheet(path,player_name=event.get("player") or "")
        except (TournamentImportError,OSError) as exc:
            wx.MessageBox(str(exc),"Tournament sheet import failed",wx.OK|wx.ICON_ERROR,self); return
        preview="\n".join(f"{item['round_label']}: {item['opponent']} ({item['color'] or 'color unknown'}), {item['result']}"
                          for item in rounds[:12])
        if len(rounds)>12: preview+=f"\n…and {len(rounds)-12} more rounds."
        message=(f"Import {len(rounds)} round record(s) into {event['name']}? Existing matching round labels will be updated. "
                 "After importing games, choose Match saved games to link only unique matches by player, opponent, "
                 "event date, color, and result. Ambiguous games remain unlinked for manual review.\n\n"+preview)
        if wx.MessageBox(message,"Confirm tournament round import",wx.YES_NO|wx.NO_DEFAULT|wx.ICON_QUESTION,self)!=wx.YES:
            return
        try:
            self.database.save_tournament_rounds(event["id"],rounds)
        except (ValueError,sqlite3.Error) as exc:
            log.exception("Tournament round sheet import failed")
            wx.MessageBox(f"No round records were changed.\n{exc}",
                          "Tournament round import failed",wx.OK|wx.ICON_ERROR,self); return
        self._refresh_events(event["id"])
        self.details.SetValue(f"Imported {len(rounds)} round records from {Path(path).name}. "
                              "Link saved PGN games to played rounds after import.")

    def _refresh_events(self,select_id=None):
        self.events=self.database.get_tournaments(); self.events_list.DeleteAllItems()
        for item in self.events:
            row=self.events_list.InsertItem(self.events_list.GetItemCount(),item["name"])
            self.events_list.SetItem(row,1,str(item["rounds"])); self.events_list.SetItem(row,2,str(item["played_rounds"] or 0))
            self.events_list.SetItemData(row,item["id"])
        if self.events:
            index=next((i for i,x in enumerate(self.events) if x["id"]==select_id),0)
            self.events_list.SetItemState(index,wx.LIST_STATE_SELECTED,wx.LIST_STATE_SELECTED)
            self._load_rounds(index)
        else:
            self.rounds=[]; self.rounds_list.DeleteAllItems(); self.details.SetValue("No tournament events yet. Create one to plan rounds.")
        self._update_matching_availability()

    def _update_matching_availability(self):
        if hasattr(self, "open_event_page_button"):
            event = self._selected_event()
            self.open_event_page_button.Enable(bool(event and _validated_http_url(event.get("site", ""))))
        if hasattr(self, "match_games_button"):
            event = self._selected_event()
            has_player = bool(event and (event.get("player") or "").strip())
            has_unlinked_played_round = any(
                round_item.get("status") in {"played", "reviewed"}
                and not round_item.get("game_id")
                for round_item in self.rounds
            )
            self.match_games_button.Enable(
                has_player and has_unlinked_played_round
                and not getattr(self, "_matching_games", False)
            )

    def _open_event_page(self, _event=None):
        event = self._selected_event()
        url = _validated_http_url(event.get("site", "") if event else "")
        if not url:
            message = "The selected event has no valid HTTP or HTTPS page link. Add a URL in the event details first."
            self.details.SetValue(message)
            return message
        try:
            opened = wx.LaunchDefaultBrowser(url)
        except Exception as exc:  # noqa: BLE001 - surface shell/browser launch problems in the workspace.
            log.exception("Could not open tournament event page")
            message = f"Could not open the event page: {exc}"
            self.details.SetValue(message)
            return message
        message = (f"Opening event page: {url}" if opened else
                   "Windows could not open the event page in the default browser.")
        self.details.SetValue(message)
        return message

    def _selected_event(self):
        index=self.events_list.GetFirstSelected()
        return self.events[index] if 0<=index<len(self.events) else None

    def _select_event(self,event):
        self._load_rounds(event.GetIndex())
        self._update_matching_availability()

    def _load_rounds(self,index):
        if not 0<=index<len(self.events): return
        event=self.events[index]; self.rounds=self.database.get_tournament_rounds(event["id"])
        self.rounds_list.DeleteAllItems()
        for item in self.rounds:
            row=self.rounds_list.InsertItem(self.rounds_list.GetItemCount(),item["round_label"])
            for col,value in enumerate((item["opponent"],(item.get("color") or "unknown").title(),item["result"],item["status"]),1): self.rounds_list.SetItem(row,col,value)
            self.rounds_list.SetItemData(row,item["id"])
        self.details.SetValue(f"{event['name']}. {event.get('site') or 'Venue not recorded'}. Player: {event.get('player') or 'not set'}. "
                              f"{len(self.rounds)} round(s) tracked. Notes: {event.get('notes') or 'none'}.")

    def _select_round(self,event):
        item=self.rounds[event.GetIndex()]
        self.details.SetValue(f"{item['round_label']} versus {item['opponent'] or 'opponent not set'}. "
                              f"Color {item.get('color') or 'unknown'}; result {item['result']}; status {item['status']}. "
                              f"Linked game ID: {item.get('game_id') or 'none'}. Notes: {item.get('notes') or 'none'}.")

    def _create_event(self,_event):
        dialog=TournamentSetupDialog(self)
        if dialog.ShowModal()==wx.ID_OK:
            try: tournament_id=self.database.create_tournament(**dialog.get_values())
            except (ValueError,sqlite3.Error) as exc: wx.MessageBox(str(exc),"Could not create event",wx.OK|wx.ICON_ERROR,self); dialog.Destroy(); return
            self._refresh_events(tournament_id)
        dialog.Destroy()

    def _add_round(self,_event):
        event=self._selected_event()
        if not event: wx.MessageBox("Create or select a tournament first.","No event selected",wx.OK|wx.ICON_INFORMATION,self); return
        index=self.rounds_list.GetFirstSelected()
        existing=self.rounds[index] if 0<=index<len(self.rounds) else None
        dialog=TournamentRoundDialog(self,existing,self.selected_game_id)
        if dialog.ShowModal()==wx.ID_OK:
            try: self.database.save_tournament_round(event["id"],**dialog.get_values())
            except (ValueError,sqlite3.Error) as exc: wx.MessageBox(str(exc),"Could not save round",wx.OK|wx.ICON_ERROR,self); dialog.Destroy(); return
            self._refresh_events(event["id"])
        dialog.Destroy()

    def _mark_reviewed(self,_event):
        event=self._selected_event(); index=self.rounds_list.GetFirstSelected()
        if not event or not 0<=index<len(self.rounds): return
        item=self.rounds[index]
        try:
            self.database.save_tournament_round(event["id"],item["round_label"],item["opponent"],
                color=item.get("color"),result=item["result"],status="reviewed",game_id=item.get("game_id"),notes=item.get("notes", ""))
            self._refresh_events(event["id"])
        except (ValueError,sqlite3.Error) as exc: wx.MessageBox(str(exc),"Could not update round",wx.OK|wx.ICON_ERROR,self)

    def _open_game_review(self,_event):
        index=self.rounds_list.GetFirstSelected()
        if not 0<=index<len(self.rounds) or not self.rounds[index].get("game_id"):
            wx.MessageBox("Select a round linked to an imported game.","No linked game",wx.OK|wx.ICON_INFORMATION,self); return
        game_id=self.rounds[index]["game_id"]
        game=self.database.get_game(game_id)
        if not game: wx.MessageBox("The linked game no longer exists.","Game not found",wx.OK|wx.ICON_INFORMATION,self); return
        owner=self.GetParent()
        while owner and not isinstance(owner,wx.Frame): owner=owner.GetParent()
        if owner is None: return
        dialog=GameViewerDialog(owner,game,self.database.get_game_moves(game_id),self.database)
        dialog.ShowModal(); dialog.Destroy()

    def _prepare_opponent(self,_event):
        index=self.rounds_list.GetFirstSelected()
        initial=self.rounds[index]["opponent"] if 0<=index<len(self.rounds) else ""
        dialog=wx.TextEntryDialog(self,"Enter the player name from imported games.","Opponent preparation",initial)
        if dialog.ShowModal()!=wx.ID_OK: dialog.Destroy(); return
        name=dialog.GetValue().strip(); dialog.Destroy()
        try: report=self.database.opponent_preparation_summary(name)
        except Exception as exc:
            log.exception("Opponent preparation report failed for %r",name)
            wx.MessageBox(f"Could not prepare for {name}: {exc}","Preparation unavailable",wx.OK|wx.ICON_ERROR,self); return
        view=TextDisplayDialog(self,f"Prepare for {name}",report); view.ShowModal(); view.Destroy()

    def _delete_event(self,_event):
        event=self._selected_event()
        if not event: return
        if wx.MessageBox(f"Delete event '{event['name']}' and its round plan? Imported games will remain.","Delete event",
                         wx.YES_NO|wx.NO_DEFAULT|wx.ICON_WARNING,self)==wx.YES:
            self.database.delete_tournament(event["id"]); self._refresh_events()


class OpeningNotesDialog(AccessibleDialog):
    def __init__(self,parent,name,notes):
        super().__init__(parent,title=f"Preparation notes: {name}",size=(620,430))
        panel=wx.Panel(self); root=wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel,label="Record plans, model lines, transpositions, and opponent-specific ideas."),0,wx.ALL|wx.EXPAND,10)
        self.value=wx.TextCtrl(panel,value=notes,style=wx.TE_MULTILINE|wx.TE_WORDWRAP)
        self.value.SetName(f"Opening preparation notes for {name}")
        root.Add(self.value,1,wx.ALL|wx.EXPAND,10)
        buttons=wx.StdDialogButtonSizer(); save=wx.Button(panel,wx.ID_OK,"Save notes"); save.SetDefault()
        buttons.AddButton(save); buttons.AddButton(wx.Button(panel,wx.ID_CANCEL,"Cancel")); buttons.Realize()
        root.Add(buttons,0,wx.ALIGN_RIGHT|wx.ALL,8); panel.SetSizer(root)


class OpeningPracticeDialog(AccessibleDialog):
    """Rehearse a saved line by entering repertoire moves on the accessible board."""

    def __init__(self, parent, item, database, *, starting_fen=chess.STARTING_FEN,
                 save_progress=True, source_label="saved repertoire"):
        super().__init__(parent,title=f"Practice opening: {item['name']}",size=(660,700))
        self.item,self.database=item,database
        self.player_color=chess.WHITE if item["color"]=="white" else chess.BLACK
        self.save_progress = bool(save_progress)
        self.source_label = source_label
        self.line=list(item["moves_san"]); self.index=0; self.source_square=None
        self.errors=0; self.attempts=0; self.started=time.monotonic(); self.saved=False; self.completed=False
        try:
            self.position=chess.Board(starting_fen)
        except (ValueError, TypeError) as exc:
            raise ValueError("The opening practice starting position is not valid FEN.") from exc
        if not self.position.is_valid():
            raise ValueError("The opening practice starting position is not a legal chess position.")
        panel=wx.Panel(self); root=wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel,label=f"Play the {item['color']} {source_label}. Use arrow keys to a square, Enter to select, then Enter on the destination."),0,wx.ALL|wx.EXPAND,10)
        self.board=ChessBoardPanel(panel,announce=self._announce,square_selected=self._square_selected,
                                   shortcut_pressed=self._handle_board_shortcut)
        self.board.set_position(self.position.fen())
        self.board.set_orientation(self.player_color == chess.BLACK)
        root.Add(self.board,1,wx.ALL|wx.ALIGN_CENTER,10)
        command_row=wx.BoxSizer(wx.HORIZONTAL)
        self.command_finder_button=_add_board_command_finder(panel,self,command_row)
        root.Add(command_row,0,wx.ALIGN_CENTER|wx.LEFT|wx.RIGHT|wx.BOTTOM,4)
        self.status=wx.TextCtrl(panel,style=wx.TE_MULTILINE|wx.TE_READONLY)
        self.status.SetName("Opening practice progress and feedback"); root.Add(self.status,0,wx.ALL|wx.EXPAND,8)
        close=wx.Button(panel,wx.ID_OK,"Finish practice"); close.Bind(wx.EVT_BUTTON,self._finish); root.Add(close,0,wx.ALIGN_RIGHT|wx.ALL,8)
        panel.SetSizer(root); self._advance_line()
        self.Bind(wx.EVT_CLOSE,self._finish)

    def _handle_board_shortcut(self,event):
        return _practice_board_shortcut(self,event)

    def _announce(self,text):
        self.status.SetValue(text)
        window=self.GetParent()
        while window and not hasattr(window,"announce_to_screen_reader"):
            window=window.GetParent()
        if window: window.announce_to_screen_reader(text)

    def _advance_line(self):
        while self.index<len(self.line) and self.position.turn!=self.player_color:
            san=self.line[self.index]
            try: move=self.position.parse_san(san)
            except ValueError:
                self._announce(f"Saved line is invalid at move {self.index+1}: {san}."); return
            self.position.push(move); self.index+=1; self.board.set_position(self.position.fen(),move)
            self._announce(f"Opponent line move: {san}.")
        if self.index>=len(self.line):
            self.completed=True; self._announce("Repertoire line completed. Review the move sequence or finish practice.")
        elif self.position.turn==self.player_color:
            self._announce(f"Your repertoire move {self.position.fullmove_number}{'.' if self.player_color else '...'} is next. Position {self.index+1} of {len(self.line)}.")
        self.board.squares[self.board._cursor_square].SetFocus()

    def _square_selected(self,square,description):
        if self.completed: self._announce("The line is complete. Finish practice when ready."); return
        piece=self.position.piece_at(square)
        if self.source_square is None:
            if piece is None or piece.color!=self.player_color:
                self._announce("No movable piece on this square."); return
            self.source_square=square; return
        source=self.source_square; self.source_square=None
        moves=[m for m in self.position.legal_moves if m.from_square==source and m.to_square==square]
        if not moves: self._announce("Illegal move. Select the piece and destination again."); return
        move=next((m for m in moves if m.promotion==chess.QUEEN),moves[0])
        san=self.position.san(move); expected=self.line[self.index]
        self.attempts+=1
        if san!=expected:
            self.errors+=1; self._announce(f"That is legal, but the repertoire move is {expected}. Try again."); return
        self.position.push(move); self.index+=1; self.board.set_position(self.position.fen(),move)
        self._announce(f"Correct repertoire move: {san}."); self._advance_line()

    def _finish(self,_event):
        if self.save_progress and not self.saved and (self.attempts or self.completed):
            try:
                self.database.record_repertoire_practice(
                    self.item["id"],self.attempts,self.errors,int((time.monotonic()-self.started)*1000),
                    completed=self.completed,
                )
                self.saved=True
            except (ValueError,KeyError,sqlite3.Error) as exc:
                wx.MessageBox(str(exc),"Could not save practice progress",wx.OK|wx.ICON_ERROR,self); return
        self.EndModal(wx.ID_OK)
