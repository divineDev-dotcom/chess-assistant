"""Keyboard-first wxPython shell backed by the chess and database services."""

from __future__ import annotations

import ctypes
import logging
import os
import queue
import re
import sqlite3
import threading
import time
from dataclasses import asdict
from io import StringIO
from pathlib import Path
from typing import ClassVar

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
from .engine import Maia3Predictor, Stockfish, bundled_maia3_path, bundled_stockfish_path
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
from .time_management import summarize_clock_usage
from .variations import PGNVariation, read_pgn_variations
from .voice_moves import preload_model

log = logging.getLogger(__name__)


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


class AccessibleDialog(wx.Dialog):
    """Dialog base that exposes descriptive names to Windows screen readers."""

    def ShowModal(self):
        _ensure_accessible_names(self)
        _apply_app_theme(self)
        _bind_key_releases(self)
        _bind_ui_feedback(self)
        return super().ShowModal()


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
    "analyze": "a", "best": "b", "evaluation": "e", "candidates": "c", "legal": "l",
    "position": "p", "opening": "o", "status": "g", "coach": "q", "flip": "r",
    "variations": "v", "previous_branch": "shift+left", "next_branch": "shift+right",
    "play_best": "shift+b", "last_move": "shift+l", "undo": "u", "new_game": "n", "save_game": "s",
    "review_commentary": "shift+c",
    "intelligence": "alt+i", "maia_predict": "alt+m", "maia_auto": "ctrl+alt+m",
    "player_predict": "ctrl+shift+p", "player_train": "ctrl+alt+p",
    "auto_learn": "ctrl+alt+l", "player_progress": "alt+u",
    "training_plan": "alt+t", "targeted_exercises": "alt+x",
    "opponent_prep": "alt+o", "mistake_profile": "alt+e",
}

BOARD_ML_SHORTCUTS = (
    "intelligence", "maia_predict", "maia_auto", "player_predict", "player_train",
    "auto_learn", "player_progress", "training_plan", "targeted_exercises",
    "opponent_prep", "mistake_profile",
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
    if owner is None or (hasattr(owner, "IsBeingDeleted") and owner.IsBeingDeleted()):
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
                      "Open Training workspace after the game to practice them.")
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
    path = Path(__file__).parent / "assets" / "sounds" / f"{name}.wav"
    try:
        import winsound

        winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
    except (ImportError, OSError, RuntimeError):
        log.debug("Could not play chess move sound %s", path, exc_info=True)


def _play_ui_sound(name: str) -> None:
    """Play short packaged UI feedback asynchronously."""
    path = Path(__file__).parent / "assets" / "sounds" / f"{name}.wav"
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
    actions = ("legal", "position", "opening", "status", "coach", "flip", "last_move")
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
            else:
                detail = "Training exercise. " + ("Complete." if dialog.finished else "In progress.")
            dialog._announce(f"{detail} {side} to move.")
        elif action == "last_move":
            last_move = getattr(dialog, "_last_move_san", None)
            dialog._announce(f"Last move: {last_move}." if last_move else "Starting position; there is no last move.")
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


def _spectator_analysis_enabled(database: GameDatabase) -> bool:
    """Read the global preference, preserving the earlier Lichess-only setting."""
    return database.get_setting(
        "engine.spectator_analysis",
        database.get_setting("lichess.spectator_engine_analysis", "false"),
    ) == "true"


def _own_game_analysis_enabled(database: GameDatabase) -> bool:
    """Own-game advice is a separate, explicit user opt-in."""
    return database.get_setting("engine.own_game_analysis", "false") == "true"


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
    def __init__(self, database: GameDatabase):
        super().__init__(None, title="Chess Assistant — Chess Library", size=(1080, 760))
        self.database = database
        self._accessibility_output = WindowsAccessibilityOutput()
        self._accessibility_output.on_speech_error = self._on_piper_speech_error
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
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        title_row = wx.BoxSizer(wx.HORIZONTAL)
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
        title_row.Add(title_stack, 1, wx.ALIGN_CENTER_VERTICAL)
        dashboard_button = wx.Button(panel, label="Workspace dashboard")
        dashboard_button.SetName("Open workspace dashboard and current chess activity")
        dashboard_button.Bind(wx.EVT_BUTTON, self._show_dashboard)
        title_row.Add(dashboard_button, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 10)
        root.Add(title_row, 0, wx.EXPAND | wx.ALL, 14)
        library_heading = wx.StaticText(panel, label="LIBRARY OVERVIEW")
        library_heading.SetName("Library overview section heading")
        root.Add(library_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)
        self.library_metrics = wx.Panel(panel)
        self.library_metrics.SetName("Chess library overview cards")
        metrics_row = wx.FlexGridSizer(rows=2, cols=3, vgap=7, hgap=8)
        for column in range(3):
            metrics_row.AddGrowableCol(column, 1)
        self._library_metric_values = {}
        for key, label in (("games", "Saved games"), ("players", "Players"),
                           ("reviewed_games", "Reviewed"), ("opening_lines", "Saved lines"),
                           ("training_positions", "Exercises"), ("tournaments", "Events")):
            box = wx.StaticBoxSizer(wx.VERTICAL, self.library_metrics, label)
            value = wx.StaticText(self.library_metrics, label="Loading")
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
        find_heading = wx.StaticText(panel, label="FIND AND ORGANIZE GAMES")
        find_heading.SetName("Find and organize games section heading")
        root.Add(find_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
        controls = wx.BoxSizer(wx.HORIZONTAL)
        self.search = wx.TextCtrl(panel, style=wx.TE_PROCESS_ENTER)
        self.search.SetName("Search games by player or opening")
        self.search.SetHint("Search games by player or opening")
        self.search.Bind(wx.EVT_TEXT_ENTER, self._search_games)
        controls.Add(self.search, 1, wx.RIGHT, 8)
        filters_button = wx.Button(panel, label="Filters…")
        filters_button.Bind(wx.EVT_BUTTON, self._configure_game_filters)
        controls.Add(filters_button, 0, wx.RIGHT, 6)
        self.import_button = wx.Button(panel, label="Import PGN…")
        self.import_button.Bind(wx.EVT_BUTTON, self._import_pgn)
        controls.Add(self.import_button, 0)
        compare_players_button = wx.Button(panel, label="Compare players…")
        compare_players_button.SetName("Compare two players across games in the library")
        compare_players_button.Bind(wx.EVT_BUTTON, self._compare_players)
        controls.Add(compare_players_button, 0, wx.LEFT, 8)
        root.Add(controls, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        workspace_heading = wx.StaticText(panel, label="STUDY AND PREPARE")
        workspace_heading.SetName("Study and prepare section heading")
        root.Add(workspace_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
        quick_actions = wx.WrapSizer(wx.HORIZONTAL)
        for label, accessible_name, handler in (
            ("My saved repertoire", "Open saved opening lines and practice them", self._show_saved_repertoire),
            ("Opening performance", "Explore opening performance in imported games", self._show_opening_explorer),
            ("Training workspace", "Practice saved chess exercises", self._show_training_workspace),
            ("Chess intelligence", "Open on-device move prediction, player models, training insights, and opponent preparation", self._show_local_chess_intelligence),
            ("Tournament desk", "Prepare for opponents and track tournament rounds", self._show_tournament_workspace),
        ):
            button = wx.Button(panel, label=label)
            button.SetName(accessible_name)
            button.Bind(wx.EVT_BUTTON, handler)
            quick_actions.Add(button, 0, wx.RIGHT, 8)
        root.Add(quick_actions, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        games_heading = wx.StaticText(panel, label="YOUR GAMES")
        games_heading.SetName("Your saved games section heading")
        root.Add(games_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
        self.games = wx.ListCtrl(panel, style=wx.LC_REPORT)
        self.games.SetName("Saved chess games")
        for index, (label, width) in enumerate((("White", 150), ("Black", 150), ("Date", 100),
                                                 ("Result", 80), ("Opening", 220), ("Tags", 180))):
            self.games.InsertColumn(index, label, width=width)
        self.games.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self._open_game)
        self.games.Bind(wx.EVT_CHAR_HOOK, self._on_game_library_shortcut)
        root.Add(self.games, 1, wx.EXPAND | wx.ALL, 10)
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
        self.status = wx.StaticText(panel, label="Ready. Import a PGN file or search saved games.")
        self.status.SetName("Status")
        root.Add(self.status, 0, wx.EXPAND | wx.ALL, 10)
        panel.SetSizer(root)
        menu_bar = wx.MenuBar()
        file_menu = wx.Menu()
        import_item = file_menu.Append(wx.ID_OPEN, "Import PGN…\tCtrl+O")
        clipboard_import_item = file_menu.Append(wx.ID_ANY, "Import PGN from clipboard…")
        self._pgn_import_items = (import_item, clipboard_import_item)
        start_recording_item = file_menu.Append(wx.ID_ANY, "Start manual game recording…")
        resume_recording_item = file_menu.Append(wx.ID_ANY, "Resume manual game recording…")
        lichess_item = file_menu.Append(wx.ID_ANY, "Import Lichess game, study, or broadcast by URL…")
        engine_item = file_menu.Append(wx.ID_ANY, "Set Stockfish executable…")
        self._play_stockfish_item = file_menu.Append(wx.ID_ANY, "Play a game against Stockfish…\tF5")
        engine_settings_item = file_menu.Append(wx.ID_ANY, "Stockfish analysis settings…")
        username_item = file_menu.Append(wx.ID_ANY, "Configure Lichess account…")
        self._lichess_item = lichess_item
        self._lichess_history_item = file_menu.Append(wx.ID_ANY, "Import Lichess game history…")
        self._lichess_monitor_item = file_menu.Append(wx.ID_ANY, "Monitor Lichess public game moves…")
        self._lichess_monitor_stop_item = file_menu.Append(wx.ID_ANY, "Stop Lichess move monitoring")
        self._lichess_monitor_stop_item.Enable(False)
        self._spectator_analysis_item = file_menu.AppendCheckItem(
            wx.ID_ANY, "Stockfish analysis for verified spectator positions"
        )
        spectator_enabled = _spectator_analysis_enabled(self.database)
        self._spectator_analysis_item.Check(spectator_enabled)
        self._spectator_analysis_item.Enable(bool(self.database.get_setting("engine.path", "")))
        self._own_game_analysis_item = file_menu.AppendCheckItem(
            wx.ID_ANY, "Stockfish advice in my verified live games (off by default)"
        )
        self._own_game_analysis_item.Check(_own_game_analysis_enabled(self.database))
        self._own_game_analysis_item.Enable(bool(self.database.get_setting("engine.path", "")))
        self._live_commentary_item = file_menu.AppendCheckItem(wx.ID_ANY, "AI commentary for every live move")
        self._live_commentary_item.Check(self.database.get_setting("ai.live_commentary_enabled", "false").casefold() == "true")
        self._live_announcements_item = file_menu.AppendCheckItem(wx.ID_ANY, "Announce live game updates")
        self._live_announcements_item.Check(_live_announcements_enabled(self.database))
        self._postgame_review_stop_item = file_menu.Append(wx.ID_ANY, "Cancel automatic post-game review")
        self._postgame_review_stop_item.Enable(False)
        ai_item = file_menu.Append(wx.ID_ANY, "Configure AI coach…")
        coaching_history_item = file_menu.Append(wx.ID_ANY, "AI coaching history…")
        export_item = file_menu.Append(wx.ID_ANY, "Export selected game(s) as PGN…")
        game_report_item = file_menu.Append(wx.ID_ANY, "Create AI + Stockfish report for selected game…")
        train_opponent_item = file_menu.Append(wx.ID_ANY, "Train/update local opponent style model…")
        self._auto_player_learning_item = file_menu.AppendCheckItem(
            wx.ID_ANY, "Automatically update trained player models after imports\tCtrl+Alt+L"
        )
        self._auto_player_learning_item.Check(
            self.database.get_setting("ml.player.auto_learn", "true").casefold() == "true"
        )
        compare_item = file_menu.Append(wx.ID_ANY, "Compare selected games…")
        organize_item = file_menu.Append(wx.ID_ANY, "Tag and organize selected games…")
        deduplicate_item = file_menu.Append(wx.ID_ANY, "Find and merge duplicate games…")
        training_item = file_menu.Append(wx.ID_ANY, "Training workspace…\tCtrl+T")
        tournament_item = file_menu.Append(wx.ID_ANY, "Tournament preparation and rounds…\tCtrl+Shift+T")
        journal_item = file_menu.Append(wx.ID_ANY, "Personal coach notes and goals…")
        filter_item = file_menu.Append(wx.ID_ANY, "Filter saved games…")
        position_search_item = file_menu.Append(wx.ID_ANY, "Search library by chess position…")
        clear_filter_item = file_menu.Append(wx.ID_ANY, "Clear game filters")
        delete_item = file_menu.Append(wx.ID_ANY, "Delete selected game…")
        backup_item = file_menu.Append(wx.ID_ANY, "Back up game library…")
        restore_item = file_menu.Append(wx.ID_ANY, "Restore game library from backup…")
        database_location_item = file_menu.Append(wx.ID_ANY, "Change game library location…")
        self._database_maintenance_item = file_menu.Append(wx.ID_ANY, "Check and maintain game library…")
        history_item = file_menu.Append(wx.ID_ANY, "Historical statistics…")
        opening_item = file_menu.Append(wx.ID_ANY, "Opening performance from saved games…")
        saved_repertoire_item = file_menu.Append(wx.ID_ANY, "My saved repertoire lines and practice…")
        thresholds_item = file_menu.Append(wx.ID_ANY, "Game analysis thresholds…")
        position_style_item = file_menu.Append(wx.ID_ANY, "Position announcement style…")
        move_style_item = file_menu.Append(wx.ID_ANY, "Move announcement style…")
        speech_settings_item = file_menu.Append(wx.ID_ANY, "Speech and accessibility settings…")
        general_settings_item = file_menu.Append(wx.ID_ANY, "General settings…")
        board_shortcuts_item = file_menu.Append(wx.ID_ANY, "Board keyboard shortcuts…")
        windows_shortcuts_item = file_menu.Append(wx.ID_ANY, "Windows global shortcuts…")
        diagnostics_item = file_menu.Append(wx.ID_ANY, "Run diagnostics…")
        dashboard_item = file_menu.Append(wx.ID_ANY, "Dashboard…")
        file_menu.AppendSeparator()
        file_menu.Append(wx.ID_EXIT, "Exit\tAlt+F4")
        self.Bind(wx.EVT_MENU, self._import_pgn, import_item)
        self.Bind(wx.EVT_MENU, self._import_clipboard_pgn, clipboard_import_item)
        self.Bind(wx.EVT_MENU, self._start_manual_recording, start_recording_item)
        self.Bind(wx.EVT_MENU, self._resume_manual_recording, resume_recording_item)
        self.Bind(wx.EVT_MENU, self._import_lichess, lichess_item)
        self.Bind(wx.EVT_MENU, self._set_engine_path, engine_item)
        self.Bind(wx.EVT_MENU, self._play_stockfish_game, self._play_stockfish_item)
        self.Bind(wx.EVT_MENU, self._configure_engine_settings, engine_settings_item)
        self.Bind(wx.EVT_MENU, self._configure_lichess_account, username_item)
        self.Bind(wx.EVT_MENU, self._import_lichess_history, self._lichess_history_item)
        self.Bind(wx.EVT_MENU, self._start_lichess_monitor, self._lichess_monitor_item)
        self.Bind(wx.EVT_MENU, self._stop_lichess_monitor, self._lichess_monitor_stop_item)
        self.Bind(wx.EVT_MENU, self._toggle_spectator_analysis, self._spectator_analysis_item)
        self.Bind(wx.EVT_MENU, self._toggle_own_game_analysis, self._own_game_analysis_item)
        self.Bind(wx.EVT_MENU, self._toggle_live_commentary, self._live_commentary_item)
        self.Bind(wx.EVT_MENU, self._toggle_live_announcements, self._live_announcements_item)
        self.Bind(wx.EVT_MENU, self._cancel_postgame_review, self._postgame_review_stop_item)
        self.Bind(wx.EVT_MENU, self._configure_ai, ai_item)
        self.Bind(wx.EVT_MENU, self._show_all_coaching_history, coaching_history_item)
        self.Bind(wx.EVT_MENU, self._export_selected, export_item)
        self.Bind(wx.EVT_MENU, self._create_selected_game_report, game_report_item)
        self.Bind(wx.EVT_MENU, self._train_opponent_style, train_opponent_item)
        self.Bind(wx.EVT_MENU, self._toggle_auto_player_learning, self._auto_player_learning_item)
        self.Bind(wx.EVT_MENU, self._compare_selected_games, compare_item)
        self.Bind(wx.EVT_MENU, self._organize_selected_games, organize_item)
        self.Bind(wx.EVT_MENU, self._find_duplicate_games, deduplicate_item)
        self.Bind(wx.EVT_MENU, self._show_training_workspace, training_item)
        self.Bind(wx.EVT_MENU, self._show_tournament_workspace, tournament_item)
        self.Bind(wx.EVT_MENU, self._show_coach_journal, journal_item)
        self.Bind(wx.EVT_MENU, self._configure_game_filters, filter_item)
        self.Bind(wx.EVT_MENU, self._search_database_position, position_search_item)
        self.Bind(wx.EVT_MENU, self._clear_game_filters, clear_filter_item)
        self.Bind(wx.EVT_MENU, self._delete_selected, delete_item)
        self.Bind(wx.EVT_MENU, self._backup_database, backup_item)
        self.Bind(wx.EVT_MENU, self._restore_database, restore_item)
        self.Bind(wx.EVT_MENU, self._change_database_location, database_location_item)
        self.Bind(wx.EVT_MENU, self._maintain_database, self._database_maintenance_item)
        self._history_stats_item = history_item
        self.Bind(wx.EVT_MENU, self._show_historical_stats, history_item)
        self.Bind(wx.EVT_MENU, self._show_opening_explorer, opening_item)
        self.Bind(wx.EVT_MENU, self._show_saved_repertoire, saved_repertoire_item)
        self.Bind(wx.EVT_MENU, self._set_analysis_thresholds, thresholds_item)
        self.Bind(wx.EVT_MENU, self._set_position_announcement_style, position_style_item)
        self.Bind(wx.EVT_MENU, self._set_move_announcement_style, move_style_item)
        self.Bind(wx.EVT_MENU, self._set_speech_settings, speech_settings_item)
        self.Bind(wx.EVT_MENU, self._set_general_settings, general_settings_item)
        self.Bind(wx.EVT_MENU, self._set_board_shortcuts, board_shortcuts_item)
        self.Bind(wx.EVT_MENU, self._set_windows_shortcuts, windows_shortcuts_item)
        self.Bind(wx.EVT_MENU, self._show_diagnostics, diagnostics_item)
        self.Bind(wx.EVT_MENU, self._show_dashboard, dashboard_item)
        self.Bind(wx.EVT_MENU, lambda _event: self.Close(), id=wx.ID_EXIT)
        menu_bar.Append(file_menu, "&File")
        self.SetMenuBar(menu_bar)
        self.Bind(wx.EVT_CLOSE, self._close_database)
        self.Bind(wx.EVT_HOTKEY, self._on_windows_hotkey)
        self._refresh_games()
        _ensure_accessible_names(self)
        _bind_key_releases(self)
        self._register_windows_hotkeys()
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
        monitor_active = self._lichess_monitor_stop is not None
        connections = []
        if monitor_active:
            feed_mode = (self._live_game_snapshot or {}).get("feed_mode")
            connections.append("Lichess real-time position stream" if feed_mode == "realtime"
                               else "Lichess public game stream")
        lines.append(f"Connection status: {'Connected to ' + ' and '.join(connections) if connections else 'Not connected to a live game'}.")
        lines.append(f"Current chess application: {' and '.join(connections) if connections else 'No chess application is connected'}.")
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
                own_enabled = _own_game_analysis_enabled(self.database)
                lines.append("Your account is a player in this game. Own-game Stockfish advice is "
                             + ("enabled." if own_enabled else "disabled in File settings."))
                if own_enabled:
                    lines.extend(_dashboard_spectator_analysis(live_game, "Your game"))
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
        sessions = self.database.get_open_recordings()
        record_state = f"{len(sessions)} manual recording session(s) open" if sessions else "No manual recording in progress"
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
                                 metrics=self._workspace_metrics if self._metrics_loaded else None)
        dialog.ShowModal()
        dialog.Destroy()

    def _set_position_announcement_style(self, _event):
        current = self.database.get_setting("chess.position_announcement_style", "full")
        dialog = PositionAnnouncementStyleDialog(self, current)
        if dialog.ShowModal() == wx.ID_OK:
            self.database.set_setting("chess.position_announcement_style", dialog.get_value())
            self.status.SetLabel("Position announcement style saved.")
        dialog.Destroy()

    def _set_move_announcement_style(self, _event):
        current = self.database.get_setting("chess.move_announcement_style", "spoken")
        dialog = MoveAnnouncementStyleDialog(self, current)
        if dialog.ShowModal() == wx.ID_OK:
            self.database.set_setting("chess.move_announcement_style", dialog.get_value())
            self.status.SetLabel("Move announcement style saved.")
        dialog.Destroy()

    def _set_speech_settings(self, _event):
        dialog = SpeechSettingsDialog(self, self.database)
        if dialog.ShowModal() == wx.ID_OK:
            dialog.save(self.database)
            self.status.SetLabel("Speech announcement preference saved.")
        dialog.Destroy()

    def _set_general_settings(self, _event):
        dialog = GeneralSettingsDialog(self, self.database)
        if dialog.ShowModal() == wx.ID_OK:
            dialog.save(self.database)
            self._live_announcements_item.Check(dialog.live_announcements.GetValue())
            self.status.SetLabel("General settings saved. Startup view applies the next time the assistant opens.")
        dialog.Destroy()

    def _set_board_shortcuts(self, _event):
        dialog = BoardShortcutsDialog(self, self.database)
        while dialog.ShowModal() == wx.ID_OK:
            try:
                dialog.save(self.database)
                self.status.SetLabel("Board keyboard shortcuts saved.")
                break
            except ValueError as exc:
                wx.MessageBox(str(exc), "Invalid board shortcuts", wx.OK | wx.ICON_ERROR, self)
        dialog.Destroy()

    def _set_windows_shortcuts(self, _event):
        dialog = WindowsShortcutsDialog(self, self.database)
        if dialog.ShowModal() == wx.ID_OK:
            try:
                dialog.save(self.database)
                self._register_windows_hotkeys()
                self.status.SetLabel("Windows global shortcuts saved.")
                if self._registered_windows_hotkeys:
                    self.announce_to_screen_reader(self.status.GetLabel())
            except ValueError as exc:
                wx.MessageBox(str(exc), "Invalid Windows shortcuts", wx.OK | wx.ICON_ERROR, self)
        dialog.Destroy()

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
            self.status.SetLabel("Windows could not register: " + "; ".join(conflicts))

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

    def _toggle_live_commentary(self, _event):
        enabled = self._live_commentary_item.IsChecked()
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
            "Live AI commentary enabled for monitored and local game moves." if enabled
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
                    raise RuntimeError("Configure the AI model and API key in File → Configure AI coach.")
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
            text, priority=priority, voice_model=str(voice_model) if voice_model.is_file() else None,
        )
        if not queued:
            self.status.SetLabel("AI commentary was generated, but Piper speech could not be queued.")
        return queued

    def _on_piper_speech_error(self, engine, text, error):
        wx.CallAfter(self._finish_piper_speech_error, engine, text, error)

    def _finish_piper_speech_error(self, engine, text, error):
        if self._closing or self.IsBeingDeleted():
            return
        # AI commentary is explicitly assigned to Piper. Do not silently route
        # it through NVDA, which masks Piper failures and defeats that setting.
        failure = f"Piper speech failed ({engine}): {error}"
        self.status.SetLabel(failure)
        local_frame = self._stockfish_game_frame
        if local_frame is not None and not local_frame._closing:
            local_frame.commentary_output.ChangeValue(f"{failure}. Commentary: {text}")
        viewer = getattr(self, "_active_game_viewer", None)
        if viewer is not None and not viewer._closing:
            viewer.ai_commentary_output.ChangeValue(f"{failure}. Commentary: {text}")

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
        tts_engine = "piper"
        return self._accessibility_output.announce(
            text, mode=mode, priority=priority, engine=tts_engine,
            voice_model=str(model_path) if model_path.is_file() else None,
        )

    def _refresh_games(self, _event=None):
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
        self.status.SetLabel(
            f"Showing {self.games.GetItemCount()} games on this page. "
            + ("Use Next 200 games to continue." if has_next else "No further results match this search.")
        )

    def _update_library_metrics(self):
        if self._closing or self.IsBeingDeleted():
            return
        if self._metrics_refreshing:
            self._metrics_refresh_pending = True
            return
        self._metrics_refreshing = True

        def load_metrics():
            try:
                result = self.database.get_workspace_metrics()
                error = None
            except Exception as exc:
                log.exception("Could not refresh chess library overview")
                result, error = None, exc
            wx.CallAfter(self._finish_library_metrics, result, error)

        threading.Thread(target=load_metrics, name="library-overview", daemon=True).start()

    def _finish_library_metrics(self, metrics, error):
        self._metrics_refreshing = False
        if self._closing or self.IsBeingDeleted():
            return
        if metrics is not None:
            self._workspace_metrics = metrics
            self._metrics_loaded = True
            for key, control in self._library_metric_values.items():
                control.SetLabel(f"{metrics[key]:,}")
        elif not self._metrics_loaded:
            for control in self._library_metric_values.values():
                control.SetLabel("Unavailable")
        if self._metrics_refresh_pending:
            self._metrics_refresh_pending = False
            self._update_library_metrics()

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
            "A broadcast round link imports every game in that round; you do not need an individual game link.",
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
        with wx.FileDialog(self, "Select Stockfish", wildcard="Stockfish executable (stockfish*.exe)|stockfish*.exe|Executable files (*.exe)|*.exe|All files|*.*", style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST) as dialog:
            if dialog.ShowModal() != wx.ID_OK:
                return
            self.database.set_setting("engine.path", dialog.GetPath())
            if hasattr(self, "_spectator_analysis_item"):
                self._spectator_analysis_item.Enable(True)
            if hasattr(self, "_own_game_analysis_item"):
                self._own_game_analysis_item.Enable(True)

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
        if not engine_path:
            self.status.SetLabel("Stockfish is not available. Set the engine path in File → Stockfish analysis settings.")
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
        display_opponent = "Maia-3 human-style model" if opponent_name == "__maia3__" else opponent_name or "Stockfish"
        self.status.SetLabel(
            f"Game against {display_opponent} started. The game is in its own window; Escape closes it."
        )
        self.announce_to_screen_reader(self.status.GetLabel())

    def _configure_engine_settings(self, _event):
        dialog = StockfishSettingsDialog(self, self.database)
        if dialog.ShowModal() == wx.ID_OK:
            try:
                dialog.save()
            except ValueError as exc:
                wx.MessageBox(str(exc), "Invalid Stockfish settings", wx.OK | wx.ICON_ERROR, self)
                dialog.Destroy()
                return
            self.status.SetLabel("Stockfish analysis settings saved.")
        dialog.Destroy()

    def _configure_lichess_account(self, _event):
        dialog = LichessAccountSettingsDialog(self, self.database)
        if dialog.ShowModal() == wx.ID_OK:
            try:
                dialog.save()
            except (ValueError, RuntimeError, OSError) as exc:
                wx.MessageBox(str(exc), "Could not save Lichess settings", wx.OK | wx.ICON_ERROR, self)
                dialog.Destroy()
                return
            self.status.SetLabel("Lichess username saved; any API token is held in Windows Credential Manager.")
        dialog.Destroy()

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

    def _toggle_spectator_analysis(self, _event):
        enabled = self._spectator_analysis_item.IsChecked()
        engine_path = self.database.get_setting("engine.path", "") or ""
        if enabled and not engine_path:
            self._spectator_analysis_item.Check(False)
            wx.MessageBox("Set a Stockfish executable before enabling spectator analysis.",
                          "Stockfish required", wx.OK | wx.ICON_INFORMATION, self)
            return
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

    def _toggle_live_announcements(self, event):
        enabled = bool(event.IsChecked())
        self.database.set_setting("live.announcements_enabled", str(enabled).lower())
        self._live_announcements_item.Check(enabled)
        message = ("Live game announcements enabled." if enabled
                   else "Live game announcements disabled. Position fetching continues.")
        self.status.SetLabel(message)
        if enabled:
            self.announce_to_screen_reader(message)

    def _toggle_own_game_analysis(self, _event):
        enabled = self._own_game_analysis_item.IsChecked()
        if enabled and not (self.database.get_setting("engine.path", "") or ""):
            self._own_game_analysis_item.Check(False)
            wx.MessageBox("Set a Stockfish executable before enabling live-game advice.",
                          "Stockfish required", wx.OK | wx.ICON_INFORMATION, self)
            return
        self.database.set_setting("engine.own_game_analysis", str(enabled).lower())
        if not enabled:
            if self._spectator_analysis_active is not None:
                self._spectator_analysis_active[1].set()
            if self._live_game_snapshot is not None and self._live_game_snapshot.get("is_account_player") is True:
                self._live_game_snapshot.pop("spectator_analysis", None)
        message = ("Own-game Stockfish advice enabled for verified live positions. Turn it off in File whenever you like."
                   if enabled else "Own-game Stockfish advice disabled.")
        self._on_lichess_stream_announcement(message)
        snapshot = self._live_game_snapshot
        if snapshot and snapshot.get("is_account_player") is True:
            self._queue_spectator_analysis(snapshot, force=True)

    def _queue_spectator_analysis(self, snapshot, *, source="lichess", force=False):
        own_game = snapshot.get("is_account_player") is True
        enabled = _own_game_analysis_enabled(self.database) if own_game else _spectator_analysis_enabled(self.database)
        allowed = (self._lichess_monitor_stop is not None and not self._lichess_monitor_stop.is_set()
                   and ((own_game and snapshot.get("feed_mode") == "realtime")
                        or (not own_game and snapshot.get("is_account_player") is False
                            and snapshot.get("feed_mode") in {"public_delayed", "broadcast"})))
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
            with Stockfish(engine_path, threads=threads, hash_mb=hash_mb) as engine:
                while not self._spectator_analysis_stop.is_set():
                    try:
                        source, fen, game_id = self._spectator_analysis_queue.get(timeout=0.25)
                    except queue.Empty:
                        continue
                    snapshot = self._live_game_snapshot or {}
                    enabled = (_own_game_analysis_enabled(self.database)
                               if snapshot.get("is_account_player") is True
                               else _spectator_analysis_enabled(self.database))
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
        enabled = _own_game_analysis_enabled(self.database) if own_game else _spectator_analysis_enabled(self.database)
        allowed = (self._lichess_monitor_stop is not None and not self._lichess_monitor_stop.is_set()
                   and ((own_game and snapshot.get("feed_mode") == "realtime")
                        or (not own_game and snapshot.get("is_account_player") is False
                            and snapshot.get("feed_mode") in {"public_delayed", "broadcast"})))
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
        source_label = "Your live game Stockfish" if own_game else "Spectator Stockfish"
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
            self,
            self.database.get_setting("lichess.live_announcement_mode", "every_move"),
            username,
            engine_configured=bool(self.database.get_setting("engine.path", "")),
            board_api_available=bool(token),
            spectator_analysis_enabled=_spectator_analysis_enabled(self.database),
        )
        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            return
        (game_ref, announcement_mode, record_own_game, analyze_after_game,
         realtime, spectator_analysis, record_broadcast_game) = dialog.get_values()
        dialog.Destroy()
        self.database.set_setting("engine.spectator_analysis", str(spectator_analysis).lower())
        self._spectator_analysis_item.Check(spectator_analysis)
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
        if record_broadcast_game and not broadcast_ref:
            wx.MessageBox("Enter an individual Lichess broadcast game URL to record its completed PGN.",
                          "Broadcast recording", wx.OK | wx.ICON_INFORMATION, self)
            return
        if broadcast_ref and record_own_game:
            wx.MessageBox("Choose either recording your own Lichess game or recording this broadcast game, not both.",
                          "Broadcast recording", wx.OK | wx.ICON_INFORMATION, self)
            return
        if not game_id and not token:
            wx.MessageBox("Enter a Lichess game URL or save an API token to detect your active game.",
                          "Lichess game required", wx.OK | wx.ICON_INFORMATION, self)
            return
        self.database.set_setting("lichess.live_announcement_mode", announcement_mode)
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
            "is_account_player": False if broadcast_ref else None,
        }
        self._lichess_monitor_item.Enable(False)
        self._lichess_monitor_stop_item.Enable(True)
        self._lichess_item.Enable(False)
        self._lichess_history_item.Enable(False)
        self._on_lichess_stream_announcement(
            "Connecting to Lichess live broadcast PGN stream. A study:read token is required; no moves are submitted."
            if broadcast_ref else
            "Connecting to Lichess authenticated real-time position stream. It only reads the game state; "
            "it never submits moves. Own-game Stockfish advice is controlled by its separate File setting."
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
            player_context = {"white": None, "black": None, "player_color": None, "is_account_player": None}
            recorder = None
            broadcast_recorder = None
            try:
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
                recorder = OwnGameRecorder(username, active_game_id) if record_own_game else None
                if broadcast_ref:
                    normalizer = BroadcastStreamNormalizer(broadcast_ref[1])
                    broadcast_recorder = BroadcastGameRecorder(broadcast_ref[1]) if record_broadcast_game else None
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
                    received_players = stream_player_context(event, username)
                    if received_players["white"] or received_players["black"]:
                        player_context = received_players
                    if broadcast_ref:
                        broadcast_names = {
                            (received_players.get(color) or "").strip().casefold()
                            for color in ("white", "black")
                        }
                        player_context["is_account_player"] = (
                            True if username.strip().casefold() in broadcast_names
                            else False if received_players.get("white") and received_players.get("black")
                            else None
                        )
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
                if recorder is not None and recorder.terminal_seen and not stop_event.is_set():
                    try:
                        pgn = recorder.pgn()
                        if recorder.identity_seen:
                            # The official completed export carries metadata (ratings,
                            # opening, ECO, and clock annotations) that the live stream
                            # may omit. Keep the verified stream PGN as a fallback.
                            try:
                                exported = client.export_game(active_game_id)
                                own_games, _skipped = filter_games_for_user(parse_pgns(exported), username)
                                completed = [game for game in own_games
                                             if game.headers.get("Result") in {"1-0", "0-1", "1/2-1/2"}]
                                if completed:
                                    pgn = completed[0].pgn
                            except Exception:
                                if pgn is None:
                                    raise
                                log.warning("Full PGN export failed; saving the verified live stream record", exc_info=True)
                        if pgn:
                            parsed = parse_pgns(pgn)[0]
                            if parsed.headers.get("Result") not in {"1-0", "0-1", "1/2-1/2"}:
                                raise LichessError("The finished game export has no final result.")
                            saved_id = self.database.import_game(
                                parsed, source="lichess_live", game_url=f"https://lichess.org/{active_game_id}"
                            )
                            wx.CallAfter(self._on_lichess_stream_announcement,
                                         f"Your complete Lichess game was saved to the library as game {saved_id}.")
                        else:
                            raise LichessError("The finished game could not be verified as a complete PGN for your account.")
                    except Exception as exc:
                        log.exception("Could not save monitored Lichess game")
                        error = f"The game stream ended, but the recording could not be saved: {exc}"
                if broadcast_recorder is not None and not stop_event.is_set():
                    try:
                        pgn = broadcast_recorder.pgn()
                        if pgn:
                            parsed = parse_pgns(pgn)[0]
                            saved_id = self.database.import_game(
                                parsed, source="lichess_broadcast",
                                game_url=f"https://lichess.org/broadcast/{broadcast_ref[0]}/{broadcast_ref[1]}",
                            )
                            wx.CallAfter(self._on_lichess_stream_announcement,
                                         f"The completed broadcast game was saved to the library as game {saved_id}.")
                        else:
                            raise LichessError("The broadcast ended without a verified completed PGN; no partial game was saved.")
                    except Exception as exc:
                        log.exception("Could not save completed broadcast game")
                        error = f"The broadcast ended, but its recording could not be saved: {exc}"
                client.close()
                wx.CallAfter(
                    self._finish_lichess_monitor,
                    error,
                    saved_id,
                    analyze_after_game and saved_id is not None and error is None,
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
            analysis = snapshot.get("spectator_analysis") or {}
            if analysis.get("fen") == snapshot.get("fen"):
                commentary["engine_summary"] = analysis.get("ai_engine_summary")
                if self._queue_ai_commentary(commentary):
                    snapshot["last_ai_commentary"] = "Commentary is being generated with Stockfish analysis."
                return
            own_game = snapshot.get("is_account_player") is True
            analysis_enabled = (_own_game_analysis_enabled(self.database) if own_game
                                else _spectator_analysis_enabled(self.database))
            analysis_allowed = (
                self._lichess_monitor_stop is not None and not self._lichess_monitor_stop.is_set()
                and ((own_game and snapshot.get("feed_mode") == "realtime")
                     or (not own_game and snapshot.get("is_account_player") is False
                         and snapshot.get("feed_mode") in {"public_delayed", "broadcast"}))
            )
            if analysis_enabled and analysis_allowed:
                snapshot["_pending_ai_commentary"] = commentary
                snapshot["last_ai_commentary"] = "Waiting for Stockfish analysis before AI commentary."
                return
            commentary["engine_summary"] = (
                "No Stockfish analysis is available for this live position. Do not claim an engine evaluation. "
                "The user can enable the matching own-game or spectator Stockfish option in File settings."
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
        if not engine_path:
            self._on_lichess_stream_announcement(
                "The game was recorded, but post-game review could not start because Stockfish is not configured."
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
                with Stockfish(engine_path, threads=threads, hash_mb=hash_mb) as engine:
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
        dialog = AICoachSettingsDialog(self, self.database)
        if dialog.ShowModal() == wx.ID_OK:
            try:
                dialog.save()
            except (ValueError, RuntimeError, OSError) as exc:
                wx.MessageBox(str(exc), "Could not save AI settings", wx.OK | wx.ICON_ERROR, self)
                dialog.Destroy()
                return
            self.status.SetLabel("AI coach settings saved. The API key is held in Windows Credential Manager.")
        dialog.Destroy()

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

    def _search_database_position(self, _event):
        current = getattr(self, "_position_search_dialog", None)
        if current is not None and not current.IsBeingDeleted():
            current.Raise()
            current.SetFocus()
            return
        self._position_search_dialog = PositionSearchDialog(self, self.database)
        self._position_search_dialog.Show()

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

    def _toggle_auto_player_learning(self, _event):
        enabled = self._auto_player_learning_item.IsChecked()
        self.database.set_setting("ml.player.auto_learn", str(enabled).lower())
        message = "Automatic player-model updates " + ("enabled." if enabled else "disabled.")
        self.status.SetLabel(message)
        self.announce_to_screen_reader(message)
        if enabled:
            self._queue_auto_player_learning()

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
                except Exception as exc:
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
        self._spectator_analysis_item.Enable(bool(new_database.get_setting("engine.path", "")))
        self._own_game_analysis_item.Check(_own_game_analysis_enabled(new_database))
        self._own_game_analysis_item.Enable(bool(new_database.get_setting("engine.path", "")))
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
        self._spectator_analysis_item.Enable(bool(self.database.get_setting("engine.path", "")))
        self._own_game_analysis_item.Check(_own_game_analysis_enabled(self.database))
        self._own_game_analysis_item.Enable(bool(self.database.get_setting("engine.path", "")))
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
        self._update_library_metrics()

    def _set_analysis_thresholds(self, _event):
        dialog = GameAnalysisSettingsDialog(self, self.database)
        if dialog.ShowModal() == wx.ID_OK:
            try:
                dialog.save()
            except ValueError as exc:
                wx.MessageBox(str(exc), "Invalid analysis thresholds", wx.OK | wx.ICON_ERROR, self)
                dialog.Destroy()
                return
            self.status.SetLabel("Game analysis thresholds saved.")
        dialog.Destroy()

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

    def _open_game(self, event):
        game_id = self.games.GetItemData(event.GetIndex())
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
        if key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER, ord("O"), ord("o")):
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
            wx.MessageBox("Set an AI model in File → Configure AI coach first.",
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
                    raise RuntimeError("Save an API key in File → Configure AI coach first.")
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
        if action == "_ask_coach":
            if board is not None:
                self._ask_ai_about_live_position(live, board)
            else:
                self.announce_to_screen_reader("The live position is not verified yet; AI coaching is unavailable.")
            return True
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
        own_analysis_allowed = (live.get("is_account_player") is True
                                and _own_game_analysis_enabled(self.database))
        spectator_analysis_allowed = (live.get("is_account_player") is False and spectator_source
                                      and _spectator_analysis_enabled(self.database))
        if own_analysis_allowed or spectator_analysis_allowed:
            analysis = live.get("spectator_analysis", {})
            if action == "_analyze_position":
                if board is not None:
                    self._queue_spectator_analysis(live, force=True)
                    label = "Own-game" if own_analysis_allowed else "Spectator"
                    self.announce_to_screen_reader(f"{label} Stockfish analysis queued for the current verified position.")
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
            self.announce_to_screen_reader(
                "Live engine analysis needs a verified position and its matching Stockfish setting enabled in File. "
                "Spectator analysis and own-game advice have separate switches."
            )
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
        self._selected_recording_square = None
        self._position_initialized = False
        self._last_layout_flipped = None
        self._engine_hint_move = None
        self._engine_hint_line = ""
        self._engine_hint_visible = False
        self._held_keys = set()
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
                button.SetMinSize((58, 58))
                button.Bind(wx.EVT_BUTTON, lambda _event, sq=square: self._on_square_button(sq))
                button.Bind(wx.EVT_KEY_DOWN, self._on_key_down)
                button.Bind(wx.EVT_KEY_UP, self._on_key_up)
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
        self.SetMinSize((520, 540))
        self.Bind(wx.EVT_CHAR_HOOK, self._on_key_down)
        self.Bind(wx.EVT_KEY_UP, self._on_key_up)
        self.set_position(self._board.fen())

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
        self._board = chess.Board(fen)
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
                square_name = chess.square_name(square)
                if piece:
                    color = "White" if piece.color == chess.WHITE else "Black"
                    piece_name = f"{color} {chess.piece_name(piece.piece_type)}"
                    glyph = self._GLYPHS[(piece.color, piece.piece_type)]
                    label = glyph
                else:
                    piece_name = "empty"
                    label = ""
                hint_text = self._engine_hint_description(square)
                accessible_name = f"{square_name}, {piece_name}" + (f". {hint_text}" if hint_text else "")
                button.SetName(accessible_name)
                button.SetLabel(label)
                button.SetToolTip(accessible_name)
                button.SetBackgroundColour(self._square_background(square))
                button.SetForegroundColour("#202020")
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
        self._selected_recording_square = square
        self.set_position(self._board.fen(), self._last_move)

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
        square_name = chess.square_name(square)
        piece = self._board.piece_at(square)
        if piece:
            color = "White" if piece.color == chess.WHITE else "Black"
            description = f"{square_name}: {color} {chess.piece_name(piece.piece_type)}."
            legal_moves = [move for move in self._board.legal_moves if move.from_square == square]
            if legal_moves:
                destinations = [chess.square_name(move.to_square) for move in legal_moves]
                description += " Legal destinations: " + ", ".join(destinations) + "."
        else:
            side = "White" if self._board.turn == chess.WHITE else "Black"
            description = f"{square_name}: empty. {side} to move."
        if activate and self._square_selected:
            self._square_selected(square, description)
        elif self._announce:
            self._announce(description)

    def _square_accessible_name(self, square):
        piece = self._board.piece_at(square)
        square_name = chess.square_name(square)
        if piece is None:
            return f"Square {square_name}, empty"
        color = "White" if piece.color == chess.WHITE else "Black"
        return f"Square {square_name}, {color} {chess.piece_name(piece.piece_type)}"

    def _square_accessible_description(self, square):
        piece = self._board.piece_at(square)
        square_name = chess.square_name(square)
        if piece is None:
            side = "White" if self._board.turn == chess.WHITE else "Black"
            return f"Empty square {square_name}. {side} to move."
        destinations = [chess.square_name(move.to_square) for move in self._board.legal_moves
                        if move.from_square == square]
        if destinations:
            return f"Legal destinations: {', '.join(destinations)}."
        return "No legal moves from this square."

    def _on_square_button(self, square):
        self._cursor_square = square
        self.set_position(self._board.fen(), self._last_move)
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
        self.squares[previous].SetBackgroundColour(self._square_background(previous))
        self.squares[previous].Refresh()
        self.squares[self._cursor_square].SetBackgroundColour(self._square_background(self._cursor_square))
        self.squares[self._cursor_square].Refresh()
        self.squares[self._cursor_square].SetFocus()
        # Some wx/MSAA combinations announce a button's accessible name only
        # inconsistently on focus changes. Speak the square contents directly
        # so board navigation remains reliable with Windows screen readers.
        self._announce_square(self._cursor_square)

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
        if key in self._held_keys:
            return
        self._held_keys.add(key)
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

    def _on_key_up(self, event):
        self._held_keys.discard(event.GetKeyCode())
        event.Skip()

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
        controls = wx.WrapSizer(wx.HORIZONTAL)
        self.analyze_button = wx.Button(panel, label="Analyze position")
        self.analyze_button.SetName("Analyze selected chess position")
        self.analyze_button.Bind(wx.EVT_BUTTON, self._analyze_position)
        controls.Add(self.analyze_button, 0, wx.ALL, 4)
        self.search_position_button = wx.Button(panel, label="Search this position in library")
        self.search_position_button.SetName("Find the selected game position in the saved game library")
        self.search_position_button.Bind(wx.EVT_BUTTON, self._search_current_position)
        controls.Add(self.search_position_button, 0, wx.ALL, 4)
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
        controls.Add(self.live_interval, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 4)
        self.live_analysis_button = wx.Button(panel, label="Start live analysis")
        self.live_analysis_button.SetName("Start Stockfish live analysis of selected local position")
        self.live_analysis_button.SetToolTip("Runs Stockfish on this saved position only. It does not connect to or interact with an online game.")
        self.live_analysis_button.Bind(wx.EVT_BUTTON, self._start_live_analysis)
        controls.Add(self.live_analysis_button, 0, wx.ALL, 4)
        self.stop_live_analysis_button = wx.Button(panel, label="Stop live analysis")
        self.stop_live_analysis_button.SetName("Stop Stockfish live analysis")
        self.stop_live_analysis_button.Disable()
        self.stop_live_analysis_button.Bind(wx.EVT_BUTTON, self._stop_live_analysis)
        controls.Add(self.stop_live_analysis_button, 0, wx.ALL, 4)
        self.coach_button = wx.Button(panel, label="Ask AI coach…")
        self.coach_button.SetName("Ask AI coach about selected position")
        self.coach_button.Bind(wx.EVT_BUTTON, self._ask_coach)
        controls.Add(self.coach_button, 0, wx.ALL, 4)
        self.review_commentary = wx.CheckBox(panel, label="AI commentary while reviewing")
        self.review_commentary.SetName("Generate and speak AI commentary while moving through this game")
        self.review_commentary.SetValue(
            self.database.get_setting("ai.review_commentary_enabled", "false").casefold() == "true"
        )
        self.review_commentary.Bind(wx.EVT_CHECKBOX, self._toggle_review_commentary)
        controls.Add(self.review_commentary, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 4)
        self.whole_game_button = wx.Button(panel, label="Analyze whole game")
        self.whole_game_button.SetName("Analyze every position in the saved game")
        self.whole_game_button.Bind(wx.EVT_BUTTON, self._analyze_whole_game)
        controls.Add(self.whole_game_button, 0, wx.ALL, 4)
        self.create_report_button = wx.Button(panel, label="Create AI + Stockfish report")
        self.create_report_button.SetName("Create a detailed AI and Stockfish report for this saved game")
        self.create_report_button.Bind(wx.EVT_BUTTON, self._create_game_report)
        controls.Add(self.create_report_button, 0, wx.ALL, 4)
        self.game_review_button = wx.Button(panel, label="Whole-game review")
        self.game_review_button.SetName("Read the saved whole-game engine review")
        self.game_review_button.Bind(wx.EVT_BUTTON, self._show_game_review)
        controls.Add(self.game_review_button, 0, wx.ALL, 4)
        self.variation_browser_button = wx.Button(panel, label="Browse PGN variations")
        self.variation_browser_button.SetName("Browse alternate PGN move variations")
        self.variation_browser_button.Bind(wx.EVT_BUTTON, self._browse_pgn_variations)
        controls.Add(self.variation_browser_button, 0, wx.ALL, 4)
        shortcuts_button = wx.Button(panel, label="Keyboard shortcuts…")
        shortcuts_button.SetName("View and configure shared chessboard shortcuts")
        shortcuts_button.Bind(wx.EVT_BUTTON, lambda _event: _show_board_shortcuts(
            self, self.database, self._speak_gesture_text
        ))
        controls.Add(shortcuts_button, 0, wx.ALL, 4)
        mainline_button = wx.Button(panel, label="Return to original main line")
        mainline_button.SetName("Switch the chessboard replay back to the original PGN main line")
        mainline_button.Bind(wx.EVT_BUTTON, self._show_original_mainline)
        controls.Add(mainline_button, 0, wx.ALL, 4)
        self.repertoire_button = wx.Button(panel, label="Save opening line…")
        self.repertoire_button.SetName("Save moves through selected position to my repertoire")
        self.repertoire_button.Bind(wx.EVT_BUTTON, self._save_repertoire_line)
        controls.Add(self.repertoire_button, 0, wx.ALL, 4)
        training_button = wx.Button(panel, label="Save training exercise…")
        training_button.SetName("Save the selected game position as a training exercise")
        training_button.Bind(wx.EVT_BUTTON, self._save_training_position)
        controls.Add(training_button, 0, wx.ALL, 4)
        intelligence_button = wx.Button(panel, label="Chess intelligence…")
        intelligence_button.SetName(
            "Open local human-move predictions, personalized player model, review-based training, opponent preparation, and mistake patterns"
        )
        intelligence_button.Bind(wx.EVT_BUTTON, self._show_chess_intelligence)
        controls.Add(intelligence_button, 0, wx.ALL, 4)
        journal_button = wx.Button(panel, label="Coach note or goal…")
        journal_button.SetName("Save a personal coach note or improvement goal for this position")
        journal_button.Bind(wx.EVT_BUTTON, self._add_position_journal_entry)
        controls.Add(journal_button, 0, wx.ALL, 4)
        self.legal_moves_button = wx.Button(panel, label="List legal moves")
        self.legal_moves_button.SetName("Read legal moves for the selected game position")
        self.legal_moves_button.Bind(wx.EVT_BUTTON, self._show_legal_moves)
        controls.Add(self.legal_moves_button, 0, wx.ALL, 4)
        self.cancel_review_button = wx.Button(panel, label="Cancel game analysis")
        self.cancel_review_button.Disable()
        self.cancel_review_button.Bind(wx.EVT_BUTTON, self._cancel_whole_game_analysis)
        controls.Add(self.cancel_review_button, 0, wx.ALL, 4)
        history_button = wx.Button(panel, label="Coaching history")
        history_button.Bind(wx.EVT_BUTTON, self._show_coaching_history)
        controls.Add(history_button, 0, wx.ALL, 4)
        analysis_button = wx.Button(panel, label="Saved engine results")
        analysis_button.Bind(wx.EVT_BUTTON, self._show_saved_analysis)
        controls.Add(analysis_button, 0, wx.ALL, 4)
        for label, target in (("First", 0), ("Previous", -1), ("Next", 1), ("Last", len(self._positions) - 1)):
            button = wx.Button(panel, label=label)
            button.Bind(wx.EVT_BUTTON, lambda _event, value=target: self._go(value))
            controls.Add(button, 0, wx.ALL, 4)
        close_button = wx.Button(panel, wx.ID_OK, "Close")
        close_button.Bind(wx.EVT_BUTTON, self._close_dialog)
        controls.Add(close_button, 0, wx.ALL, 4)
        root.Add(controls, 0, wx.EXPAND | wx.ALL, 6)
        panel.SetSizer(root)
        self.move_list.SetSelection(0)
        self._announce_position(0)
        self.board.squares[self.board._cursor_square].SetFocus()
        self.Bind(wx.EVT_CLOSE, self._mark_closing)
        self.Bind(wx.EVT_CHAR_HOOK, self._on_board_shortcut)
        wx.CallAfter(self._auto_analyze_loaded_game)

    def _auto_analyze_loaded_game(self):
        if self._closing or self._auto_analysis_started:
            return
        self._auto_analysis_started = True
        reviews = self.database.get_game_review(self._game["id"])
        if reviews:
            self._display_game_review(reviews)
            self._speak_gesture_text("Loaded the saved Stockfish game analysis.")
            self._ensure_auto_stockfish_analysis(max(0, self.move_list.GetSelection()))
            if self.review_commentary.GetValue():
                self._queue_review_commentary(max(0, self.move_list.GetSelection()))
            return
        if not self.database.get_setting("engine.path", ""):
            message = "Automatic game analysis is ready, but Stockfish is not configured. Set the engine in the File menu."
            self.live_analysis_output.ChangeValue(message)
            self._speak_gesture_text(message)
            return
        self._speak_gesture_text("Game loaded. Starting automatic Stockfish review.")
        self._analyze_whole_game(None)
        self._ensure_auto_stockfish_analysis(max(0, self.move_list.GetSelection()))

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
                self._speak_gesture_text(description + " Choose a piece belonging to the side to move.")
                return
            self._variation_from_square = square
            self.board.set_selected_square(square)
            self._speak_gesture_text(description + " Selected. Choose a destination and press Enter.")
            return
        moves = [move for move in board.legal_moves
                 if move.from_square == self._variation_from_square and move.to_square == square]
        if not moves:
            if piece is not None and piece.color == board.turn:
                self._variation_from_square = square
                self.board.set_selected_square(square)
                self._speak_gesture_text(description + " Selected as the new source square.")
            else:
                self._variation_from_square = None
                self.board.set_selected_square(None)
                self._speak_gesture_text(description + " That is not a legal destination. Selection cleared.")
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
        if not engine_path:
            wx.MessageBox("Set the Stockfish executable from the File menu first.",
                          "Stockfish not configured", wx.OK | wx.ICON_INFORMATION, self)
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
                with Stockfish(engine_path, threads=threads, hash_mb=hash_mb) as engine:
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
        if not engine_path:
            wx.MessageBox("Set the Stockfish executable from the File menu first.", "Stockfish not configured", wx.OK | wx.ICON_INFORMATION, self)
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
                with Stockfish(engine_path,
                    threads=threads, hash_mb=hash_mb) as engine:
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
        # with a screen reader. Focus the output for immediate keyboard access
        # and send a concise completion message through the accessibility API.
        self.live_analysis_output.SetValue("\n".join(lines))
        self.live_analysis_output.SetInsertionPoint(0)
        self.live_analysis_output.SetFocus()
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
        if not engine_path:
            message = "Set the Stockfish executable from the File menu before analyzing this game."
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
                with Stockfish(engine_path, threads=threads, hash_mb=hash_mb) as engine:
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
        if not engine_path:
            self.live_analysis_output.ChangeValue("Choose a Stockfish engine in File → Stockfish settings before creating a combined report.")
            self._speak_gesture_text("Stockfish is not configured. Choose an engine first.")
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

                    with Stockfish(engine_path, threads=threads, hash_mb=hash_mb) as engine:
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
                    ai_error = "Configure an AI model and API key in File → Configure AI coach, then create the report again to add coaching analysis."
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
            wx.MessageBox("Set an AI model in File → Configure AI coach first.", "AI coach not configured", wx.OK | wx.ICON_INFORMATION, self)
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
                    raise RuntimeError("Save an API key in File → Configure AI coach first.")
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
            self._speak_gesture_text("AI move commentary while reviewing enabled. Select a move after the starting position. Configure the AI model and key in File if commentary fails.")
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
        if not engine_path:
            if self.review_commentary.GetValue():
                self.ai_commentary_output.ChangeValue("AI commentary is waiting for Stockfish. Configure the engine in File → Stockfish analysis settings.")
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
            self.live_analysis_output.ChangeValue(f"Automatic Stockfish analysis settings are invalid: {exc}")
            return
        self._auto_position_analysis_key = key
        cancel = threading.Event()
        self._auto_position_analysis_cancel = cancel
        save_to_mainline = self._position_is_original_mainline(ply)
        if self.move_list.GetSelection() == ply:
            self.current_engine_output.ChangeValue(f"Stockfish is automatically analyzing position {ply}.")

        def work():
            try:
                with Stockfish(engine_path, threads=threads, hash_mb=hash_mb) as engine:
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
                f"Generating AI commentary for move {ply}: {_spoken_move(self.database, san)}. Check File → Configure AI coach for provider, model, and API key."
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
        if not self.database.get_setting("engine.path"):
            message = "Set the Stockfish executable from the File menu before playing the best move."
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
        bindings = {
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

    def _flip_board(self):
        self.board.flip()
        self._speak_gesture_text("Board orientation flipped." if self.board._flipped else "Board orientation reset.")


class StockfishGameConfigurationDialog(AccessibleDialog):
    """Choose the local game's side and search strength before the board opens."""

    def __init__(self, parent, database):
        super().__init__(parent, title="Local game configuration", size=(720, 760))
        self.database = database
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label="Set up this local game before the chessboard opens."),
                 0, wx.ALL | wx.EXPAND, 12)
        self.side_choice = wx.RadioBox(panel, label="Play as", choices=["White", "Black"],
                                       majorDimension=2, style=wx.RA_SPECIFY_COLS)
        self.side_choice.SetName("Choose to play White or Black against Stockfish")
        color = (database.get_setting("engine.game_player_color", "white") or "white").casefold()
        self.side_choice.SetSelection(0 if color != "black" else 1)
        root.Add(self.side_choice, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        self.depth = wx.SpinCtrl(panel, min=1, max=99)
        self.depth.SetName("Stockfish move search depth for this game")
        try:
            self.depth.SetValue(int(database.get_setting("engine.play_depth", "12")))
        except ValueError:
            self.depth.SetValue(12)
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(panel, label="Stockfish search depth"), 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        row.Add(self.depth, 0)
        root.Add(row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        profiles = database.list_opponent_profiles(1000)
        self._profiles = profiles
        self._profile_names = [None, "__maia3__"] + [item["name"] for item in profiles]
        labels = ["Stockfish", "Maia-3 human-like bot (configure engine first)"] + [
            (f"Player model: {item['name']} ({item['games']} games)" if item["model_trained"]
             else f"Player style: {item['name']} ({item['games']} games; needs {MIN_GAMES_FOR_STYLE_MODEL})")
            for item in profiles
        ]
        self.opponent_choice = wx.Choice(panel, choices=labels)
        self.opponent_choice.SetName("Choose Stockfish, Maia-3 human-like play, or a personalized player-style bot")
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
            "move preferences from all imported games. Stockfish supplies candidate moves, and the safety window "
            "prevents choosing candidates far below its best line."
        ))
        self.profile_note.SetName("Explanation of local opponent style model and Stockfish fallback")
        root.Add(self.profile_note, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)
        self.style_safety = wx.SpinCtrl(panel, min=0, max=1000)
        self.style_safety.SetName("Maximum centipawn loss allowed when selecting a player-style move")
        try:
            self.style_safety.SetValue(int(database.get_setting("engine.style_safety_cp", "150")))
        except ValueError:
            self.style_safety.SetValue(150)
        style_safety_row = wx.BoxSizer(wx.HORIZONTAL)
        style_safety_row.Add(wx.StaticText(panel, label="Maximum style deviation from Stockfish (centipawns)"),
                             1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        style_safety_row.Add(self.style_safety, 0)
        root.Add(style_safety_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        self.clock_enabled = wx.CheckBox(panel, label="Use a game clock")
        self.clock_enabled.SetName("Enable or disable the chess clock for this Stockfish game")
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
                   "Change these in File → Stockfish analysis settings.")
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
            self.model_state.SetLabel("Stockfish uses its strongest engine move.")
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
        choices = ["Stockfish", "Maia-3 human-like bot (configure engine first)"] + [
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

    def _toggle_clock_fields(self, _event):
        enabled = self.clock_enabled.GetValue()
        self.clock_minutes.Enable(enabled)
        self.clock_increment.Enable(enabled)


class PlayStockfishFrame(AccessibleFrame):
    """Non-modal keyboard board for a game against the Stockfish subprocess."""

    def __init__(self, parent, database, engine_path, *, human_color=chess.WHITE,
                 clock_enabled=False, clock_seconds=300, clock_increment=0, opponent_name=None,
                 style_safety_cp=150):
        try:
            display_index = wx.Display.GetFromWindow(parent)
            display_area = wx.Display(display_index).GetClientArea()
            frame_size = (min(920, max(760, display_area.GetWidth() - 64)),
                          min(980, max(820, display_area.GetHeight() - 48)))
        except (AttributeError, RuntimeError, TypeError):
            frame_size = (820, 900)
        opponent_title = "Maia-3" if opponent_name == "__maia3__" else opponent_name or "Stockfish"
        super().__init__(parent, title=f"Play against {opponent_title}", size=frame_size)
        self.database = database
        self.engine_path = engine_path
        self.board_state = chess.Board()
        self.human_color = human_color
        self.opponent_name = opponent_name
        self._maia_predictor = None
        self.style_safety_cp = max(0, min(1000, int(style_safety_cp)))
        self.moves = []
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
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        self.config_summary = wx.StaticText(panel, label="")
        self.config_summary.SetName("Current Stockfish game configuration")
        root.Add(self.config_summary, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)
        clock_controls = wx.BoxSizer(wx.HORIZONTAL)
        self.clock_toggle = wx.CheckBox(panel, label="Clock enabled")
        self.clock_toggle.SetName("Turn the Stockfish game clock on or off")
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
        self.board.SetName("Board for local Stockfish game. Use arrows to explore squares; Enter selects squares.")
        self.board.set_orientation(self.human_color == chess.BLACK)
        root.Add(self.board, 0, wx.ALIGN_CENTER | wx.ALL, 8)
        self.evaluation_label = wx.StaticText(panel, label="Stockfish evaluation: waiting for the first position check")
        self.evaluation_label.SetName("Live Stockfish evaluation for the current local-game position")
        root.Add(self.evaluation_label, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 8)
        self.evaluation_bar = EvaluationBar(panel)
        root.Add(self.evaluation_bar, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 4)
        self.evaluation_graph = EvaluationGraph(panel)
        self.evaluation_graph.SetMinSize((-1, 76))
        root.Add(self.evaluation_graph, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        self.status = wx.StaticText(panel, label="Your move. Explore the board with arrows, then press Enter on a source and destination square.")
        self.status.SetName("Stockfish game status and spoken move list")
        root.Add(self.status, 0, wx.EXPAND | wx.ALL, 8)
        self.commentary_output = wx.TextCtrl(
            panel, value="AI commentary is off.",
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP,
        )
        self.commentary_output.SetName("AI move commentary for this Stockfish game")
        self.commentary_output.SetMinSize((-1, 54))
        root.Add(self.commentary_output, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.commentary_toggle = wx.CheckBox(panel, label="AI commentary for each move")
        self.commentary_toggle.SetName("Enable or disable AI commentary during this Stockfish game")
        self.commentary_toggle.SetValue(parent._live_commentary_item.IsChecked())
        self.commentary_toggle.Bind(wx.EVT_CHECKBOX, self._toggle_commentary)
        root.Add(self.commentary_toggle, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        self.engine_output = wx.TextCtrl(
            panel, value="Stockfish will automatically show evaluation and candidate moves.",
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP,
        )
        self.engine_output.SetName("Automatic Stockfish evaluation, candidate moves, and last move classification")
        self.engine_output.SetMinSize((-1, 56))
        root.Add(self.engine_output, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        self.undo_button = wx.Button(panel, label="Undo last turn")
        self.undo_button.SetName("Undo the last Stockfish game turn")
        self.undo_button.Bind(wx.EVT_BUTTON, self._undo)
        buttons.Add(self.undo_button, 0, wx.ALL, 4)
        self.save_button = wx.Button(panel, label="Save game")
        self.save_button.SetName("Save this Stockfish game to the library")
        self.save_button.Bind(wx.EVT_BUTTON, self._save_game)
        buttons.Add(self.save_button, 0, wx.ALL, 4)
        shortcut_button = wx.Button(panel, label="Keyboard shortcuts…")
        shortcut_button.SetName("View and configure shared chessboard shortcuts")
        shortcut_button.Bind(wx.EVT_BUTTON, lambda _event: _show_board_shortcuts(self, self.database, self._announce))
        buttons.Add(shortcut_button, 0, wx.ALL, 4)
        self.new_button = wx.Button(panel, label="New game")
        self.new_button.SetName("Start a new Stockfish game")
        self.new_button.Bind(wx.EVT_BUTTON, self._new_game)
        buttons.Add(self.new_button, 0, wx.ALL, 4)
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
            ("Play best move", "Play Stockfish's best move on this local board", "best_play"),
            ("Evaluation", "Announce evaluation from both sides", "evaluation"),
            ("Candidates", "Announce Stockfish candidate lines", "candidates"),
        ):
            button = wx.Button(panel, label=label)
            button.SetName(name)
            button.Bind(wx.EVT_BUTTON, lambda _event, selected=action: self._request_play_analysis(selected))
            analysis_buttons.Add(button, 0, wx.ALL, 3)
        root.Add(analysis_buttons, 0, wx.ALIGN_CENTER | wx.ALL, 2)
        panel.SetSizer(root)
        self._clock_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._on_clock_timer, self._clock_timer)
        self._thinking_flash_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._toggle_thinking_flash, self._thinking_flash_timer)
        self._announced_thinking_move = None
        self.Bind(wx.EVT_CLOSE, self._mark_closing)
        self.Bind(wx.EVT_CHAR_HOOK, self._on_key)
        self.board.squares[chess.E4].SetFocus()
        self._new_game(None)

    def _announce(self, text):
        parent = self.GetParent()
        announce = getattr(parent, "announce_to_screen_reader", None)
        if callable(announce):
            announce(text)

    def _toggle_voice_move_listening(self, _event=None):
        """Button-operated push-to-talk for keyboard and mouse users."""
        if self._voice_listening:
            self._voice_release_event.set()
            self.voice_move_button.SetLabel("Processing voice move…")
            self.voice_move_button.Disable()
            self._announce("Voice capture stopped. Checking the move.")
            return
        self.start_voice_move(until_key_release=False)

    def start_voice_move(self, *, until_key_release=True):
        """Listen for a legal move; the global shortcut stops on key release."""
        if self._voice_listening:
            self._voice_release_event.set()
            self._announce("Voice capture stopped. Checking the move.")
            return
        if (self._thinking or self.board_state.turn != self.human_color
                or self.board_state.is_game_over(claim_draw=True)):
            self._announce("Voice move input is unavailable while Stockfish is moving or the game has ended.")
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
        try:
            import ctypes
            key_code = self.GetParent()._windows_hotkey_parts(
                self.database.get_setting("keyboard.global.voice_move", WINDOWS_SHORTCUT_DEFAULTS["voice_move"])
            )[1]
        except Exception:
            key_code = ord("V")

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
                result = ("", None, str(exc))
            wx.CallAfter(self._finish_voice_move, starting_fen, result)

        def wait_for_release():
            import ctypes
            user32 = ctypes.windll.user32
            virtual_key = key_code & 0xFF
            # WM_HOTKEY arrives on key-down. Don't treat an initially-up key as
            # a release; wait until the microphone is ready and observe key-down.
            while not released.is_set() and not ready.wait(0.025):
                pass
            if released.is_set():
                return
            while not released.is_set() and not (user32.GetAsyncKeyState(virtual_key) & 0x8000):
                released.wait(0.01)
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
        if move is None:
            self._announce(f"I heard {spoken or 'no move'}, but could not match it to a legal move. Try saying e two to e four.")
            return
        if not self._finish_clock_move(self.board_state.turn):
            return
        if self._local_position_analysis_cancel is not None:
            self._local_position_analysis_cancel.set()
        source = chess.square_name(move.from_square)
        destination = chess.square_name(move.to_square)
        self._selected_square = None
        san = self.board_state.san(move)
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
            self.commentary_output.ChangeValue("Stockfish is analyzing the position before AI commentary.")
            self._request_engine_move()

    def _refresh(self, message):
        self._selected_square = None
        last_move = self.board_state.peek() if self.board_state.move_stack else None
        self.board.set_position(self.board_state.fen(), last_move)
        san_moves = []
        replay = chess.Board()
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
            return f"You play {color}. Stockfish settings need correction in File → Stockfish analysis settings."
        clock = (f" Game clock: {self._clock_initial_seconds // 60} minutes per side, "
                 f"{self._clock_increment_seconds} second increment."
                 if self._clock_enabled else " Game clock disabled.")
        return f"You play {color}. Stockfish search: depth {depth}, {threads} thread(s), {hash_mb} MB hash.{clock}"

    def _new_game(self, _event):
        if self._thinking:
            message = "Stockfish is thinking; the current game will continue."
            self.status.SetLabel(message)
            self._announce(message)
            return
        self.config_summary.SetLabel(self._game_configuration())
        self.board_state = chess.Board()
        self.board.set_orientation(self.human_color == chess.BLACK)
        self.moves.clear()
        self.evaluation_graph.set_reviews([])
        self.evaluation_bar.set_score(None)
        self.evaluation_label.SetLabel("Stockfish evaluation: checking the starting position")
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
        self.engine_output.ChangeValue("Stockfish is checking this position.")
        engine_path = self.engine_path
        try:
            seconds = float(self.database.get_setting("engine.auto_analysis_seconds", "0.75"))
            multipv = min(3, max(1, int(self.database.get_setting("engine.multipv", "3"))))
            threads = max(1, int(self.database.get_setting("engine.threads", "1")))
            hash_mb = max(16, int(self.database.get_setting("engine.hash_mb", "128")))
            if not 0.1 <= seconds <= 10:
                raise ValueError("Automatic analysis time must be between 0.1 and 10 seconds.")
        except ValueError as exc:
            self.engine_output.ChangeValue(f"Automatic Stockfish analysis settings are invalid: {exc}")
            return

        def work():
            try:
                with Stockfish(engine_path, threads=threads, hash_mb=hash_mb) as engine:
                    candidates = engine.analyse(
                        fen, depth=None, time_limit=seconds, multipv=multipv,
                        perspective=chess.WHITE, cancel=cancel,
                    )
                result = (candidates, None)
            except Exception as exc:
                log.exception("Automatic Stockfish game-position analysis failed")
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
            self.engine_output.ChangeValue(f"Automatic Stockfish analysis failed: {error or 'no candidates returned.'}")
            self.evaluation_label.SetLabel("Stockfish evaluation unavailable for this position")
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
                "Stockfish evaluation · White perspective: "
                + _spoken_evaluation(candidates[0].score_cp / 100) + wdl_text
            )
        else:
            self.evaluation_bar.set_score(None)
            self.evaluation_label.SetLabel(f"Stockfish evaluation: mate {candidates[0].mate}")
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
            self._announce("The game is over or Stockfish is moving.")
            return
        if self.board_state.turn != self.human_color:
            self._announce("Wait for Stockfish to move.")
            return
        piece = self.board_state.piece_at(square)
        if self._selected_square is None:
            if piece is None or piece.color != self.human_color:
                self._announce(f"{description} Choose one of your own pieces first.")
                return
            self._selected_square = square
            self._announce(description + " Choose a legal destination square.")
            return
        candidates = [move for move in self.board_state.legal_moves
                      if move.from_square == self._selected_square and move.to_square == square]
        if not candidates:
            if piece is not None and piece.color == self.human_color:
                self._selected_square = square
                self._announce(description + " Selected as the new source square.")
            else:
                self._announce(description + " That is not a legal destination. Selection cleared.")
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
            self.commentary_output.ChangeValue("Stockfish is analyzing the position before AI commentary.")
            self._request_engine_move()

    def _request_engine_move(self):
        if self._closing or self._clock_expired_color is not None or self.board_state.is_game_over(claim_draw=True):
            return
        self._thinking = True
        if self.opponent_name == "__maia3__":
            self.status.SetLabel("Maia-3 is predicting a human-like move; Stockfish will check the safety window…")
        elif self.opponent_name:
            self.status.SetLabel(f"Player model for {self.opponent_name} is checking candidate moves…")
        else:
            self.status.SetLabel("Stockfish is thinking…")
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
            self.status.SetLabel(f"Invalid Stockfish settings: {exc}")
            self._announce(f"Invalid Stockfish settings: {exc}")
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
                    with Stockfish(engine_path, threads=threads, hash_mb=hash_mb) as engine:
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
                    with Stockfish(engine_path, threads=threads, hash_mb=hash_mb) as engine:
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
                        with Stockfish(engine_path, threads=threads, hash_mb=hash_mb) as engine:
                            result = engine.analyse(
                                fen, depth=depth, multipv=1, cancel=cancel,
                                progress=lambda candidates: wx.CallAfter(
                                    self._show_thinking_line, fen, candidates[0]
                                ) if candidates else None,
                            )
                        move = board.parse_san(result[0].san).uci() if result else None
                        payload = (move, result, None, None)
            except Exception as exc:
                log.exception("Stockfish game move failed")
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
            f"Stockfish thinking at depth {depth}. Arrow flashes from "
            f"{chess.square_name(move.from_square)} to {chess.square_name(move.to_square)}. Line: {line}"
        )
        if candidate.san != self._announced_thinking_move:
            self._announced_thinking_move = candidate.san
            self._announce(
                f"Stockfish is considering {_spoken_move(self.database, candidate.san)}. The board arrow shows "
                f"{chess.square_name(move.from_square)} to {chess.square_name(move.to_square)}. {line}"
            )
        if not self._thinking_flash_timer.IsRunning():
            self._thinking_flash_timer.Start(300)

    def _show_maia_status(self, model, elo):
        if self._closing or self.IsBeingDeleted():
            return
        self.status.SetLabel(f"Maia-3 human-move model ({model}, rating {elo}) ranked the move; Stockfish checked candidate safety.")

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
            self._announce(f"Stockfish move failed: {error}")
            return
        if not move_uci:
            _play_ui_sound("Error")
            self._announce("Stockfish did not return a legal move.")
            return
        move = chess.Move.from_uci(move_uci)
        if move not in self.board_state.legal_moves:
            _play_ui_sound("Error")
            self._announce("Stockfish returned an illegal move; the position was not changed.")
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
                  else f"{self.opponent_name} style bot" if style_choice else "Stockfish")
        self._refresh(f"{source} played {spoken_move}.")
        self.board.squares[move.to_square].SetFocus()
        self._start_clock_for_turn()
        if style_choice and style_choice.get("kind") == "trained":
            self._announce(
                f"{self.opponent_name} style model chose {_spoken_move(self.database, san)} among "
                f"{style_choice['candidate_count']} Stockfish candidates, using preferences trained on "
                f"{style_choice['positions']} positions."
            )
        elif style_choice and style_choice.get("kind") == "maia3":
            self._announce(
                f"Maia-3 predicted {_spoken_move(self.database, san)} as its number {style_choice['prediction_rank']} "
                f"human-like choice for rating {style_choice['elo']}; Stockfish kept it inside the safety window."
            )
        elif style_choice and style_choice.get("kind") == "maia3_safety_fallback":
            self._announce(
                f"Maia-3's predicted moves were outside the configured safety window. "
                f"Stockfish chose {_spoken_move(self.database, san)} instead."
            )
        elif style_choice:
            self._announce(
                f"{self.opponent_name} profile played {_spoken_move(self.database, san)} from "
                f"{style_choice['frequency']} matching historical moves across {style_choice['games']} games. "
                "Train a generalized model from the File menu for style choices in new positions."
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
            self._announce("Wait until Stockfish finishes before undoing.")
            return
        if not self.moves:
            self._announce("There are no moves to undo.")
            return
        count = 1 if self.board_state.turn != self.human_color else min(2, len(self.moves))
        for _ in range(count):
            self.board_state.pop()
            self.moves.pop()
        self.evaluation_graph.truncate(len(self.moves) + 1)
        self.evaluation_label.SetLabel("Stockfish evaluation: checking the restored position")
        self.evaluation_bar.set_score(None)
        self._refresh("Last turn undone. Your move.")
        self._start_clock_for_turn()
        self._start_local_position_analysis()

    def _save_game(self, _event):
        game = chess.pgn.Game()
        game.headers["Event"] = "Chess Assistant local game"
        opponent_label = ("Maia-3" if self.opponent_name == "__maia3__" else self.opponent_name or "Stockfish")
        game.headers["White"] = "You" if self.human_color else opponent_label
        game.headers["Black"] = opponent_label if self.human_color else "You"
        if self._clock_enabled:
            game.headers["TimeControl"] = f"{self._clock_initial_seconds}+{self._clock_increment_seconds}"
        if self._clock_expired_color is not None:
            game.headers["Result"] = "0-1" if self._clock_expired_color == chess.WHITE else "1-0"
            game.headers["Termination"] = "Time forfeit"
        for move in self.moves:
            game.add_variation(move)
        if self._clock_expired_color is None and self.board_state.is_game_over(claim_draw=True):
            game.headers["Result"] = self.board_state.result(claim_draw=True)
        try:
            parsed = parse_pgn(game.accept(chess.pgn.StringExporter(headers=True, variations=False, comments=False)))
            self.database.import_game(parsed, source="local_stockfish")
        except (ChessDataError, ValueError, sqlite3.Error) as exc:
            message = f"Could not save Stockfish game: {exc}"
            self.status.SetLabel(message)
            self._announce(message)
            return
        _queue_auto_learning_from_owner(self)
        self._announce("Stockfish game saved to the game library.")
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
        actions = {
            "undo": self._undo, "new_game": self._new_game, "save_game": self._save_game,
            "flip": lambda _event: self._flip_board(),
            "analyze": lambda _event: self._request_play_analysis("analysis"),
            "best": lambda _event: self._announce_cached_play_analysis("best"),
            "play_best": lambda _event: self._request_play_analysis("best_play"),
            "evaluation": lambda _event: self._announce_cached_play_analysis("evaluation"),
            "candidates": lambda _event: self._announce_cached_play_analysis("candidates"),
            "last_move": lambda _event: self._announce_last_move(),
            "review_commentary": lambda _event: self._toggle_commentary_shortcut(),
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
        board = chess.Board()
        for move in self.moves:
            san = board.san(move)
            board.push(move)
        self._announce("Last move: " + _spoken_move(self.database, san) + ".")

    def _queue_ai_commentary_for_local_move(self, san, *, engine_summary=None, position_fen=None):
        parent = self.GetParent()
        queue_commentary = getattr(parent, "_queue_ai_commentary", None)
        live_toggle = getattr(parent, "_live_commentary_item", None)
        if (not callable(queue_commentary) or not self.moves
                or live_toggle is None or not live_toggle.IsChecked()):
            return
        fen = position_fen or self.board_state.fen()
        game = chess.pgn.Game()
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
                with Stockfish(engine_path, threads=threads, hash_mb=hash_mb) as engine:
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
                with Stockfish(self.engine_path) as engine:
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

    def __init__(self, parent, current_mode, username="", *, engine_configured=False, board_api_available=False,
                 spectator_analysis_enabled=False):
        super().__init__(parent, title="Monitor Lichess game", size=(600, 480))
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel, label=(
            "This monitor reads and validates live positions and never submits moves. Verified spectator analysis "
            "and own-game advice use separate settings. The public stream is delayed by three moves."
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
        self.spectator_analysis = wx.CheckBox(
            panel, label="Enable Stockfish for spectator views (never for my own live game)"
        )
        self.spectator_analysis.SetName("Enable Stockfish analysis for verified spectator positions")
        self.spectator_analysis.SetValue(bool(spectator_analysis_enabled))
        self.spectator_analysis.Enable(engine_configured)
        root.Add(self.spectator_analysis, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self.frequency = wx.Choice(panel, choices=["Every verified move", "Every second verified move", "Game status changes only"])
        self.frequency.SetName("Lichess move announcement frequency")
        modes = ("every_move", "every_second_move", "status_only")
        self.frequency.SetSelection(modes.index(current_mode) if current_mode in modes else 0)
        self._add_row(panel, root, "Announcement frequency", self.frequency)
        self.record_game = wx.CheckBox(panel, label="Record my complete game after it finishes")
        self.record_game.SetName("Record my complete game after it finishes")
        self.record_game.SetValue(False)
        self.record_game.Enable(bool(username.strip()))
        root.Add(self.record_game, 0, wx.ALL, 10)
        self.record_broadcast_game = wx.CheckBox(panel, label="Record the selected broadcast game when its PGN is complete")
        self.record_broadcast_game.SetName("Record selected broadcast game after its PGN is complete")
        self.record_broadcast_game.SetValue(False)
        root.Add(self.record_broadcast_game, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self.analyze_after_game = wx.CheckBox(panel, label="Review and summarize my game with Stockfish after it finishes")
        self.analyze_after_game.SetName("Review my completed game with Stockfish after it finishes")
        self.analyze_after_game.SetValue(False)
        self.analyze_after_game.Enable(False)
        self.record_game.Bind(wx.EVT_CHECKBOX, self._update_review_availability)
        root.Add(self.analyze_after_game, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self._engine_configured = engine_configured
        review_note = "Post-game review is available when Stockfish is configured." if engine_configured else (
            "Set a Stockfish executable to enable automatic post-game review."
        )
        root.Add(wx.StaticText(panel, label=review_note), 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self.account = wx.StaticText(panel, label=(f"Matched against configured Lichess account: {username}" if username else
                                                   "Set a Lichess username in Settings to enable recording."))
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
        return (self.game.GetValue().strip(),
                ("every_move", "every_second_move", "status_only")[self.frequency.GetSelection()],
                self.record_game.GetValue(),
                self.record_game.GetValue() and self.analyze_after_game.GetValue(),
                self.realtime.GetValue(), self.spectator_analysis.GetValue(),
                self.record_broadcast_game.GetValue())

    def _update_review_availability(self, _event):
        self.analyze_after_game.Enable(self.record_game.GetValue() and self._engine_configured)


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


class OpeningRepertoireDialog(AccessibleDialog):
    """Manage, study, and practice user-saved opening lines."""

    def __init__(self, parent, database):
        super().__init__(parent, title="My saved opening repertoire", size=(980, 700))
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
        self.practice_button.Bind(wx.EVT_BUTTON, self._practice_selected)
        buttons.Add(self.practice_button, 0, wx.RIGHT, 8)
        self.notes_button = wx.Button(panel, label="Edit preparation notes")
        self.notes_button.Bind(wx.EVT_BUTTON, self._edit_notes)
        buttons.Add(self.notes_button, 0, wx.RIGHT, 8)
        self.delete_button = wx.Button(panel, label="Delete selected line")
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
            "game and use Save opening line on its board."
        )
        self.delete_button.Enable(bool(self._visible))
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
            "when PGN tags are missing. Results and average opponent rating are grouped by color."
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
        saved_lines = wx.Button(panel, label="Saved study lines…")
        saved_lines.SetName("Browse manually saved repertoire study lines")
        saved_lines.Bind(wx.EVT_BUTTON, self._browse_saved_lines)
        buttons.Add(saved_lines, 0, wx.RIGHT, 8)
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

    def _refresh(self, _event=None):
        term = self.search.GetValue().strip().casefold()
        self._visible_records = [record for record in self.records
                                 if not term or term in record["opening"].casefold()
                                 or term in (record["eco"] or "").casefold()]
        self.list.DeleteAllItems()
        if self._visible_records:
            self.details.SetValue(f"{len(self._visible_records)} opening record(s). Select a row for results by outcome, sample size, and the matching theory line.")
        elif not self.username:
            self.details.SetValue("Configure your Lichess username under File → Configure Lichess account, or import PGNs that contain your exact player name. Then reopen this report.")
        else:
            self.details.SetValue(f"No saved games match {self.username} yet. Import your PGN files or Lichess game history; openings will be identified from moves even if the PGN has no Opening or ECO tags.")
        for record in self._visible_records:
            row = self.list.InsertItem(self.list.GetItemCount(), record["opening"])
            score = "No completed games" if record["score_percent"] is None else f"{record['score_percent']:.1f}%"
            values = (record["eco"] or "", record["color"].title(), str(record["games"]), score, record["last_played"] or "Unknown")
            for column, value in enumerate(values, 1):
                self.list.SetItem(row, column, value)
            self.list.SetItemData(row, row)

    def _select(self, event):
        index = event.GetIndex()
        if not 0 <= index < len(self._visible_records):
            return
        item = self._visible_records[index]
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

        self.maia_path = wx.FilePickerCtrl(panel, message="Select Maia-3 UCI executable",
                                           wildcard="Executable (*.exe)|*.exe|All files (*.*)|*.*",
                                           path=_maia3_executable(database))
        self.maia_path.SetName("Path to the optional Maia-3 UCI engine executable used for local human move prediction")
        maia_row = wx.BoxSizer(wx.HORIZONTAL)
        maia_row.Add(wx.StaticText(panel, label="Optional Maia-3 engine"), 0,
                     wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        maia_row.Add(self.maia_path, 1)
        root.Add(maia_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.maia_model = wx.Choice(panel, choices=[
            "5M · fastest CPU model", "23M · larger CPU model", "79M · largest model"
        ])
        self.maia_model.SetName("Choose Maia-3 neural model size; the five-million parameter model is recommended for CPU")
        aliases = ("maia3-5m", "maia3-23m", "maia3-79m")
        saved_model = database.get_setting("ml.maia3.model", "maia3-5m")
        self.maia_model.SetSelection(aliases.index(saved_model) if saved_model in aliases else 0)
        try:
            saved_elo = int(database.get_setting("ml.maia3.elo", "1500"))
        except ValueError:
            saved_elo = 1500
        self.maia_elo = wx.SpinCtrl(panel, min=400, max=3000, initial=max(400, min(3000, saved_elo)))
        self.maia_elo.SetName("Player rating used by Maia-3 to condition its human move predictions")
        maia_options = wx.BoxSizer(wx.HORIZONTAL)
        maia_options.Add(self.maia_model, 1, wx.RIGHT, 8)
        maia_options.Add(wx.StaticText(panel, label="Rating"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 5)
        maia_options.Add(self.maia_elo, 0)
        root.Add(maia_options, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        note = wx.StaticText(panel, label=(
            "Maia-3 is optional and runs on this computer through its UCI executable. Its first prediction may download "
            "and cache the selected model. The 5M option is intended for CPU use. You must install Maia-3 separately; "
            "Chess Assistant does not bundle its AGPL-licensed engine."
        ))
        note.SetName("Maia-3 setup, first-run download, CPU recommendation, and third-party license notice")
        root.Add(note, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 8)

        self.report = wx.TextCtrl(panel, value=(
            "Choose a feature below. Results are shown here as readable text and can be reviewed with normal screen-reader commands."
        ), style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.report.SetName("Read-only results for human move predictions, player style, training plan, opponent preparation, and mistake profile")
        root.Add(self.report, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        actions = wx.WrapSizer(wx.HORIZONTAL)
        for title, accessible, handler in (
            ("Save Maia-3 settings", "Save the selected Maia-3 executable, CPU model size, and player rating", self._save_maia_settings),
            ("Predict with Maia-3", "Ask the optional Maia-3 human move model to rank legal moves for the selected position", self._predict_maia),
            ("Predict from player model", "Rank legal moves using the selected player's locally learned style model", self._predict_player),
            ("Create/update player model", "Train or update the selected player's local move-preference model", self._train_player),
            ("Personal training plan", "Summarize this player's saved review errors and recommend training themes", self._show_training_plan),
            ("Create targeted exercises", "Create chess exercises from the selected player's reviewed critical moves", self._create_targeted_exercises),
            ("Prepare against player", "Show opening and game tendencies from this player's imported games", self._prepare_opponent),
            ("Mistake pattern profile", "Summarize mistake, inaccuracy, blunder, and missed-win patterns in saved reviews", self._show_mistake_profile),
            ("Progress trend", "Compare recent reviewed-game performance with the player's earlier baseline", self._show_player_progress),
        ):
            button = wx.Button(panel, label=title)
            button.SetName(accessible)
            button.Bind(wx.EVT_BUTTON, handler)
            if title == "Predict with Maia-3":
                self.maia_button = button
            actions.Add(button, 0, wx.ALL, 4)
        close = wx.Button(panel, wx.ID_CANCEL, "Close")
        close.SetName("Close on-device chess intelligence")
        actions.Add(close, 0, wx.ALL, 4)
        root.Add(actions, 0, wx.EXPAND | wx.ALL, 6)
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
        if profile is None:
            self.model_status.SetLabel("Import player games to enable personalized models and reports.")
            return
        model = self.database.get_player_style_model(profile["name"])
        if model:
            style = classify_player_style(model)
            state = "Current local model"
            self.model_status.SetLabel(f"{profile['name']} · {profile['games']} games · {state} · {style['title']}: {style['summary']}")
        elif profile["model_stale"]:
            self.model_status.SetLabel(f"{profile['name']} · {profile['games']} games · new imports detected; retrain to refresh the model.")
        elif profile["games"] < MIN_GAMES_FOR_STYLE_MODEL:
            self.model_status.SetLabel(
                f"{profile['name']} · {profile['games']} games · needs {MIN_GAMES_FOR_STYLE_MODEL} usable games for a player bot."
            )
        else:
            self.model_status.SetLabel(f"{profile['name']} · {profile['games']} games · no local model yet; create one when ready.")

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
        path = self.maia_path.GetPath().strip()
        if not path:
            self._show_report("Select the Maia-3 UCI executable first. Install Maia-3 from its official repository; see the user manual's on-device models section.")
            return
        aliases = ("maia3-5m", "maia3-23m", "maia3-79m")
        model = aliases[max(0, self.maia_model.GetSelection())]
        elo = int(self.maia_elo.GetValue())
        self._save_maia_settings(None)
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

    def _save_maia_settings(self, _event):
        path = self.maia_path.GetPath().strip()
        if not path:
            self._show_report("Choose the Maia-3 UCI executable before saving these settings.")
            return
        aliases = ("maia3-5m", "maia3-23m", "maia3-79m")
        self.database.set_setting("ml.maia3.executable", path)
        self.database.set_setting("ml.maia3.model", aliases[max(0, self.maia_model.GetSelection())])
        self.database.set_setting("ml.maia3.elo", str(int(self.maia_elo.GetValue())))
        self._show_report(
            f"Saved Maia-3 settings: {aliases[max(0, self.maia_model.GetSelection())]}, "
            f"rating {self.maia_elo.GetValue()}, CPU inference. The first model request may download and cache weights."
        )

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

    def _show_training_plan(self, _event):
        profile = self._selected_profile()
        if not profile:
            self._show_report("Select a player from your imported games first.")
            return
        summary = self.database.get_player_review_profile(profile["name"])
        if not summary["positions_reviewed"]:
            self._show_report(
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
        self._show_report("\n".join(lines))

    def _create_targeted_exercises(self, _event):
        profile = self._selected_profile()
        if not profile:
            self._show_report("Select a player from your imported games first.")
            return
        try:
            created = self.database.generate_training_exercises_from_reviews(player=profile["name"], limit=100)
        except (ValueError, sqlite3.Error) as exc:
            self._show_report(f"Could not create player-specific exercises: {exc}")
            return
        self._show_report(
            f"Created {created} new exercises from {profile['name']}'s saved critical-move reviews. "
            "Open the Training workspace to practice them. Existing exercises were preserved."
            if created else f"No new exercises created for {profile['name']}. Review some of that player's games first; existing positions are not duplicated."
        )

    def _prepare_opponent(self, _event):
        profile = self._selected_profile()
        if not profile:
            self._show_report("Select a player from your imported games first.")
            return
        self._show_report(self.database.opponent_preparation_summary(profile["name"], limit=5000))

    def _show_mistake_profile(self, _event):
        profile = self._selected_profile()
        if not profile:
            self._show_report("Select a player from your imported games first.")
            return
        summary = self.database.get_player_review_profile(profile["name"])
        counts = summary["classifications"]
        total = summary["positions_reviewed"]
        if not total:
            self._show_report(f"No saved engine reviews for {profile['name']}. Analyze games to build a mistake profile.")
            return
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
        if (self.game and model is not None and self.position_ply is not None
                and self._selected_player_is_to_move(profile)):
            predictions = rank_human_moves(model, self.fen, limit=3)
            saved = self.database.get_analysis_candidates(int(self.game["id"]), int(self.position_ply))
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
        self._show_report("\n".join(lines))

    def _show_player_progress(self, _event):
        profile = self._selected_profile()
        if not profile:
            self._show_report("Select a player from your imported games first.")
            return
        self._show_report(self.database.player_progress_trend_report(profile["name"]))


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
        controls = wx.BoxSizer(wx.HORIZONTAL)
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
        key = event.GetKeyCode()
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
            "previous": lambda: self._go_to_ply(self._view_ply - 1),
            "next": lambda: self._go_to_ply(self._view_ply + 1),
            "first": lambda: self._go_to_ply(0),
            "last": lambda: self._go_to_ply(len(self._session["moves"])),
            "position": lambda: self._announce(self.position.GetValue()),
            "legal": lambda: self._show_legal_moves(None),
            "status": lambda: self._announce(self.status.GetLabel()),
            "flip": self._flip_board,
            "last_move": self._announce_last_move,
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
            self._announce(description + " Return to the last position before recording a move.")
            return
        if self._session["status"] != "recording":
            self._announce("Resume recording before entering a move.")
            return
        board = chess.Board(self._session["current_fen"])
        piece = board.piece_at(square)
        if self.board._selected_recording_square is None:
            if piece is None or piece.color != board.turn:
                self._announce(description + " Choose a piece of the side to move first.")
                return
            self.board.set_selected_square(square)
            self._announce(description + " Choose a legal destination square.")
            return
        source = self.board._selected_recording_square
        choices = [move for move in board.legal_moves if move.from_square == source and move.to_square == square]
        if not choices:
            if piece is not None and piece.color == board.turn:
                self.board.set_selected_square(square)
                self._announce(description + " Selected as the new source square.")
            else:
                self.board.set_selected_square(None)
                self._announce(description + " That is not a legal destination. Selection cleared.")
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
        "analyze": "Analyze position", "best": "Announce best move", "evaluation": "Announce evaluation",
        "candidates": "Announce candidate lines", "legal": "List legal moves", "position": "Describe position",
        "opening": "Announce opening", "status": "Announce game status", "coach": "Ask AI coach",
        "flip": "Flip board", "variations": "Browse PGN variations",
        "previous_branch": "Switch to previous PGN branch", "next_branch": "Switch to next PGN branch",
        "play_best": "Play Stockfish best move (local/review boards only)",
        "undo": "Undo local Stockfish turn", "new_game": "Start local Stockfish game",
        "save_game": "Save local Stockfish game", "last_move": "Speak last move",
        "review_commentary": "Toggle AI commentary while reviewing",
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
        super().__init__(parent, title="General settings", size=(580, 390))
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

        self.live_announcements = wx.CheckBox(panel, label="Announce live game updates")
        self.live_announcements.SetName("Announce live moves, status, and spectator analysis")
        self.live_announcements.SetValue(_live_announcements_enabled(database))
        root.Add(self.live_announcements, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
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
            "English is currently the only interface language. Configure application-wide Windows shortcuts in the File menu."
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
        database.set_setting("general.language", "en")
        database.set_setting("general.startup_view", "dashboard" if self.startup_view.GetSelection() == 1 else "library")
        styles = ("full", "summary", "ranks", "files", "threats")
        selection = self.position_style.GetSelection()
        database.set_setting("chess.position_announcement_style", styles[selection] if 0 <= selection < len(styles) else "full")
        database.set_setting("live.announcements_enabled", str(self.live_announcements.GetValue()).lower())
        priorities = ("normal", "next", "now")
        selection = self.announcement_priority.GetSelection()
        database.set_setting("accessibility.announcement_priority", priorities[selection] if 0 <= selection < len(priorities) else "normal")


class SpeechSettingsDialog(AccessibleDialog):
    """Choose whether Chess Assistant messages use speech, Braille, both, or neither."""

    def __init__(self, parent, database):
        super().__init__(parent, title="Speech and accessibility settings", size=(560, 300))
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
        root.Add(wx.StaticText(panel, label="Speech voice"), 0, wx.LEFT | wx.RIGHT | wx.TOP, 12)
        self.tts_engine = wx.Choice(panel, choices=["Piper HFC Female English (United States), offline"])
        self.tts_engine.SetName("Speech voice engine")
        self.tts_engine.SetSelection(0)
        root.Add(self.tts_engine, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 12)
        root.Add(wx.StaticText(
            panel,
            label="Chess move and interface announcements use NVDA's configured voice while NVDA is running. AI move commentary uses the bundled Piper HFC Female English (United States) voice. Turn speech off here to mute both. Chessboard squares expose names and roles through Windows accessibility APIs.",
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
        database.set_setting("accessibility.tts_engine", "piper")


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
    """Accessible UCI resource and per-position search settings."""

    def __init__(self, parent, database):
        super().__init__(parent, title="Stockfish analysis settings", size=(560, 440))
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
        self.threads.SetName("Stockfish engine threads")
        self.threads.SetValue(int(database.get_setting("engine.threads", "1")))
        self.hash_mb = wx.SpinCtrl(panel, min=16, max=65536)
        self.hash_mb.SetName("Stockfish hash size in megabytes")
        self.hash_mb.SetValue(int(database.get_setting("engine.hash_mb", "128")))
        self.multipv = wx.SpinCtrl(panel, min=1, max=10)
        self.multipv.SetName("Stockfish candidate move count")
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
        self.database.set_setting("engine.limit_mode", "time" if self.mode.GetSelection() == 1 else "depth")
        self.database.set_setting("engine.depth", str(self.depth.GetValue()))
        self.database.set_setting("engine.time_limit", str(seconds))
        self.database.set_setting("engine.threads", str(self.threads.GetValue()))
        self.database.set_setting("engine.hash_mb", str(self.hash_mb.GetValue()))
        self.database.set_setting("engine.multipv", str(self.multipv.GetValue()))
        self.database.set_setting("engine.live_update_interval", ("0.5", "1.0", "2.0")[self.live_interval.GetSelection()])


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
        if secret or self.remove_key.GetValue():
            credentials = CredentialStore()
            if secret:
                credentials.set("openai_api_key", secret)
            else:
                credentials.delete("openai_api_key")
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


class DashboardDialog(AccessibleDialog):
    """Keyboard-first snapshot of known connection, game, engine, and storage state."""

    def __init__(self, parent, title, report, *, fen=None, live_frame=None, metrics=None):
        self._watch_live = bool(fen or (live_frame and live_frame._lichess_monitor_stop is not None))
        super().__init__(parent, title=title, size=(920, 900 if self._watch_live else 700))
        self._live_frame = live_frame
        self._last_live_fen = None
        self._live_orientation_color = None
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        overview = wx.StaticText(panel, label="Your chess workspace")
        overview.SetName("Chess workspace dashboard overview")
        overview_font = overview.GetFont()
        overview_font.SetPointSize(max(overview_font.GetPointSize() + 2, round(overview_font.GetPointSize() * 1.2)))
        overview_font.SetWeight(wx.FONTWEIGHT_BOLD)
        overview.SetFont(overview_font)
        root.Add(overview, 0, wx.LEFT | wx.RIGHT | wx.TOP, 12)
        snapshot_heading = wx.StaticText(panel, label="WORKSPACE AT A GLANCE")
        snapshot_heading.SetName("Workspace metrics section heading")
        root.Add(snapshot_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 14)
        metric_values = metrics or {}
        grid = wx.FlexGridSizer(rows=2, cols=4, vgap=8, hgap=8)
        grid.AddGrowableCol(0, 1); grid.AddGrowableCol(1, 1); grid.AddGrowableCol(2, 1); grid.AddGrowableCol(3, 1)
        for key, label in (("games", "Saved games"), ("players", "Players in library"),
                           ("reviewed_games", "Games reviewed"), ("opening_lines", "Saved repertoire lines"),
                           ("training_positions", "Training exercises"), ("tournaments", "Tournament events"),
                           ("lessons_completed", "Chess lessons completed")):
            card = wx.StaticBoxSizer(wx.VERTICAL, panel, label)
            value_text = f"{int(metric_values[key]):,}" if key in metric_values else "Loading"
            value = wx.StaticText(panel, label=value_text)
            value.SetName(f"Dashboard count: {label}")
            value_font = value.GetFont()
            value_font.SetPointSize(max(value_font.GetPointSize() + 2, round(value_font.GetPointSize() * 1.2)))
            value_font.SetWeight(wx.FONTWEIGHT_BOLD)
            value.SetFont(value_font)
            card.Add(value, 0, wx.ALL, 7)
            grid.Add(card, 1, wx.EXPAND)
        root.Add(grid, 0, wx.EXPAND | wx.ALL, 10)
        actions = wx.BoxSizer(wx.HORIZONTAL)
        actions_heading = wx.StaticText(panel, label="PICK UP WHERE YOU LEFT OFF")
        actions_heading.SetName("Workspace quick actions section heading")
        root.Add(actions_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 12)
        for label, name, handler in (
            ("Teach me", "Learn chess with guided lessons and accessible practice", "_show_teach_me"),
            ("Import games", "Import PGN games", "_import_pgn"),
            ("Saved repertoire", "Open saved opening lines", "_show_saved_repertoire"),
            ("Training", "Open training exercises", "_show_training_workspace"),
            ("Tournament desk", "Open tournament preparation", "_show_tournament_workspace"),
        ):
            button = wx.Button(panel, label=label)
            button.SetName(name)
            button.Bind(wx.EVT_BUTTON, lambda _event, method=handler: self._open_workspace_tool(method))
            actions.Add(button, 0, wx.RIGHT, 8)
        root.Add(actions, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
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
            self._live_status = wx.StaticText(panel, label="Live position is updating…")
            self._live_status.SetName("Live game dashboard status, clocks, and engine analysis")
            root.Add(self._live_status, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
            self._last_live_fen = fen
        else:
            status_heading = wx.StaticText(panel, label="STATUS AND CONNECTIONS")
            status_heading.SetName("Workspace status section heading")
            root.Add(status_heading, 0, wx.LEFT | wx.RIGHT | wx.TOP, 8)
        self.report = wx.TextCtrl(panel, value=report,
                                  style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.report.SetName("Chess assistant dashboard status report")
        root.Add(self.report, 1, wx.ALL | wx.EXPAND, 10)
        close = wx.Button(panel, wx.ID_OK, "Close")
        close.SetDefault()
        close.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK))
        root.Add(close, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)
        self.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)
        if self._watch_live:
            board.squares[board._cursor_square].SetFocus()
            self._timer = wx.Timer(self)
            self.Bind(wx.EVT_TIMER, self._refresh_live_position, self._timer)
            self._timer.Start(500)
            self.Bind(wx.EVT_CHAR_HOOK, self._on_live_shortcut)
            self._refresh_live_position(None)
        else:
            self.report.SetFocus()
        self.Bind(wx.EVT_CLOSE, self._on_dashboard_close)

    def _on_dashboard_close(self, event):
        _close_board_ml_predictor(self)
        if getattr(self, "_timer", None) is not None:
            self._timer.Stop()
        event.Skip()

    def _open_workspace_tool(self, method_name):
        frame = self._live_frame
        self.EndModal(wx.ID_OK)
        if frame is not None:
            wx.CallAfter(getattr(frame, method_name), None)

    def _refresh_live_position(self, _event):
        frame = self._live_frame
        if frame is None or frame.IsBeingDeleted():
            return
        snapshot = frame._live_game_snapshot if frame._lichess_monitor_stop is not None else None
        if not snapshot or not snapshot.get("fen"):
            self._live_status.SetLabel("Waiting for a verified live chess position.")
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
        self._live_status.SetLabel(". ".join(pieces) + ".")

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
        self.list.SetSelection(0)
        self._select(None)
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
            self.tree.SetItemData(item, wx.TreeItemData(lesson["id"]))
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
        index = LESSONS.index(lesson)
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
                self._announce(description)
                return
            self.source_square = square
            self.board.set_selected_square(square)
            self._announce(f"Selected {chess.square_name(square)}. Select a destination square.")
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

    def __init__(self, parent, database):
        super().__init__(parent, title="Training workspace", size=(900, 620))
        self.database = database
        self.items = []
        self._generation_active = False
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
        self.theme_filter = wx.Choice(panel, choices=["All themes", "Tactics", "Endgame", "Strategy", "Defense", "Calculation", "Other"])
        self.theme_filter.SetName("Filter training exercises by theme")
        self.theme_filter.SetSelection(0)
        self.theme_filter.Bind(wx.EVT_CHOICE,lambda _event:self._refresh())
        root.Add(self.theme_filter,0,wx.ALL|wx.EXPAND,8)
        for col, (title, width) in enumerate((("Exercise", 280), ("Theme", 100), ("Source game", 210),
                                               ("Attempts", 75), ("Solved", 75), ("Rate", 70))):
            self.list.InsertColumn(col, title, width=width)
        self.list.Bind(wx.EVT_LIST_ITEM_SELECTED, self._select)
        root.Add(self.list, 1, wx.ALL | wx.EXPAND, 10)
        self.details = wx.TextCtrl(panel, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_WORDWRAP)
        self.details.SetName("Selected exercise details and progress")
        self.details.SetMinSize((-1, 100))
        root.Add(self.details, 0, wx.ALL | wx.EXPAND, 10)
        row = wx.BoxSizer(wx.HORIZONTAL)
        self.generate_button=wx.Button(panel,label="Generate from reviewed games")
        self.generate_button.SetName("Create training exercises from saved Stockfish review positions")
        self.generate_button.Bind(wx.EVT_BUTTON,self._generate_from_reviews)
        row.Add(self.generate_button,0,wx.RIGHT,8)
        practice = wx.Button(panel, label="Practice selected")
        practice.Bind(wx.EVT_BUTTON, self._practice)
        row.Add(practice, 0, wx.RIGHT, 8)
        delete = wx.Button(panel, label="Delete exercise")
        delete.Bind(wx.EVT_BUTTON, self._delete)
        row.Add(delete, 0, wx.RIGHT, 8)
        close = wx.Button(panel, wx.ID_OK, "Close")
        close.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK))
        row.Add(close, 0)
        root.Add(row, 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        panel.SetSizer(root)
        self._refresh()
        self.list.SetFocus()
        wx.CallAfter(self._generate_from_reviews,None)

    def _refresh(self):
        selected_theme=self.theme_filter.GetStringSelection() if hasattr(self,"theme_filter") else "All themes"
        self.items = []
        self._invalid_exercise_count = 0
        for item in self.database.get_training_positions():
            if selected_theme != "All themes" and item["theme"] != selected_theme:
                continue
            try:
                board = chess.Board(item["fen"])
                if not board.is_valid():
                    raise ValueError("invalid chess position")
                for san in item["solution_san"]:
                    board.push_san(san)
            except (ValueError, TypeError):
                self._invalid_exercise_count += 1
                log.error("Hiding invalid training exercise %r (position or solution is illegal)", item.get("id"))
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
            self.details.SetValue(f"{len(self.items)} exercise(s) in this view.{hidden} Select one and press Practice selected.")
        else:
            self.details.SetValue(
                "No exercises for this theme yet. The workspace is generating puzzles from saved Stockfish reviews. "
                "To create source material, open a game, choose Analyze whole game, then return here. "
                "You can also save a position from a game board with Save training exercise. "
                + (f"{self._invalid_exercise_count} invalid saved exercise(s) were hidden."
                   if self._invalid_exercise_count else "")
            )

    def _generate_from_reviews(self,_event):
        if self._generation_active:
            return
        self._generation_active=True
        self.generate_button.Disable()
        self.details.SetValue("Looking for reviewed critical positions and building validated exercises…")

        def work():
            try:
                created=self.database.generate_training_exercises_from_reviews(limit=250)
                error=None
            except Exception as exc:
                log.exception("Could not generate training exercises from saved reviews")
                created,error=0,str(exc)
            wx.CallAfter(self._finish_generation,created,error)

        threading.Thread(target=work,name="training-exercise-generation",daemon=True).start()

    def _finish_generation(self,created,error):
        self._generation_active=False
        if self.IsBeingDeleted():
            return
        self.generate_button.Enable()
        self._refresh()
        if error:
            self.details.SetValue(f"Exercise generation failed: {error}. You can still save an exercise from a game board.")
            return
        if created:
            self.details.SetValue(f"Created {created} validated exercise(s) from saved Stockfish reviews. Select one and press Practice selected.")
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
        item = self.items[event.GetIndex()]
        attempts = item["attempts"]
        rate = f"{100*item['successes']/attempts:.1f}%" if attempts else "not practiced yet"
        history = self.database.get_training_attempt_history(item["id"], 5)
        recent = "; ".join(f"{row['attempted_san']} — {'solved' if row['solved'] else 'try again'}"
                            for row in history) or "none yet"
        self.details.SetValue(f"{item['theme']} exercise: {item['prompt']}\nPosition: {item['fen']}\nSolution: {' '.join(item['solution_san'])}\n"
                              f"Attempts: {attempts}; solved: {item['successes']}; success rate: {rate}.\n"
                              f"Recent attempts: {recent}.")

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

    def __init__(self, parent, item, database):
        super().__init__(parent, title="Practice chess exercise", size=(740, 760))
        self.item = item
        self.database = database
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
        self.status = wx.TextCtrl(panel, style=wx.TE_MULTILINE | wx.TE_READONLY)
        self.status.SetName("Training feedback")
        root.Add(self.status, 0, wx.ALL | wx.EXPAND, 8)
        close = wx.Button(panel, wx.ID_OK, "Finish practice")
        close.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK))
        root.Add(close, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)
        self.board.squares[self.board._cursor_square].SetFocus()

    def _handle_board_shortcut(self, event):
        return _practice_board_shortcut(self, event)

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
                self._announce(description)
                return
            self.source_square = square
            self.board.set_selected_square(square)
            self._announce(f"Selected {chess.square_name(square)}. Choose a destination square.")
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
        row=wx.BoxSizer(wx.HORIZONTAL)
        for label,handler in (("Create event",self._create_event),("Add / update round",self._add_round),
                              ("Open linked game review",self._open_game_review),("Mark round reviewed",self._mark_reviewed),
                              ("Prepare for opponent",self._prepare_opponent),
                              ("Delete event",self._delete_event)):
            button=wx.Button(panel,label=label); button.Bind(wx.EVT_BUTTON,handler); row.Add(button,0,wx.RIGHT,6)
        close=wx.Button(panel,wx.ID_OK,"Close"); close.Bind(wx.EVT_BUTTON,lambda _event:self.EndModal(wx.ID_OK)); row.Add(close,0)
        root.Add(row,0,wx.ALIGN_RIGHT|wx.ALL,8); panel.SetSizer(root)
        self._refresh_events()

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

    def _selected_event(self):
        index=self.events_list.GetFirstSelected()
        return self.events[index] if 0<=index<len(self.events) else None

    def _select_event(self,event): self._load_rounds(event.GetIndex())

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

    def __init__(self,parent,item,database):
        super().__init__(parent,title=f"Practice opening: {item['name']}",size=(660,700))
        self.item,self.database=item,database
        self.player_color=chess.WHITE if item["color"]=="white" else chess.BLACK
        self.line=list(item["moves_san"]); self.index=0; self.source_square=None
        self.errors=0; self.attempts=0; self.started=time.monotonic(); self.saved=False; self.completed=False
        self.position=chess.Board(); panel=wx.Panel(self); root=wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(panel,label=f"Play the {item['color']} repertoire line. Use arrow keys to a square, Enter to select, then Enter on the destination."),0,wx.ALL|wx.EXPAND,10)
        self.board=ChessBoardPanel(panel,announce=self._announce,square_selected=self._square_selected)
        self.board.set_position(self.position.fen()); root.Add(self.board,1,wx.ALL|wx.ALIGN_CENTER,10)
        self.status=wx.TextCtrl(panel,style=wx.TE_MULTILINE|wx.TE_READONLY)
        self.status.SetName("Opening practice progress and feedback"); root.Add(self.status,0,wx.ALL|wx.EXPAND,8)
        close=wx.Button(panel,wx.ID_OK,"Finish practice"); close.Bind(wx.EVT_BUTTON,self._finish); root.Add(close,0,wx.ALIGN_RIGHT|wx.ALL,8)
        panel.SetSizer(root); self._advance_line()
        self.Bind(wx.EVT_CLOSE,self._finish)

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
                self._announce(description); return
            self.source_square=square; self._announce(f"Selected {chess.square_name(square)}. Choose the destination."); return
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
        if not self.saved and (self.attempts or self.completed):
            try:
                self.database.record_repertoire_practice(
                    self.item["id"],self.attempts,self.errors,int((time.monotonic()-self.started)*1000),
                    completed=self.completed,
                )
                self.saved=True
            except (ValueError,KeyError,sqlite3.Error) as exc:
                wx.MessageBox(str(exc),"Could not save practice progress",wx.OK|wx.ICON_ERROR,self); return
        self.EndModal(wx.ID_OK)
