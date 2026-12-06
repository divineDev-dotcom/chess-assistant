"""Early crash reporting for the windowed Windows application."""

from __future__ import annotations

import os
import sys
import threading
import traceback
from pathlib import Path


def error_log_path() -> Path:
    root = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ChessAssistant" / "logs"
    try:
        root.mkdir(parents=True, exist_ok=True)
        return root / "chess-assistant.log"
    except OSError:
        return Path(os.environ.get("TEMP", Path.cwd())) / "chess-assistant.log"


def report_exception(exc_type, exc, tb, *, context="Application error", show_dialog=True) -> None:
    details = "".join(traceback.format_exception(exc_type, exc, tb))
    message = f"{context}\n\n{details}"
    try:
        path = error_log_path()
        with path.open("a", encoding="utf-8", errors="replace") as stream:
            stream.write("\n" + "=" * 72 + "\n")
            stream.write(message)
            stream.write(f"\nFull error log: {path}\n")
            stream.flush()
    except OSError:
        pass
    if show_dialog and os.name == "nt":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                None,
                f"{message[:24000]}\n\nError log: {error_log_path()}",
                "Chess Assistant error",
                0x10,
            )
        except (AttributeError, OSError):
            pass


def install_global_exception_handlers() -> None:
    """Log uncaught main-thread, UI-loop, and worker-thread errors."""
    if getattr(install_global_exception_handlers, "_installed", False):
        return
    install_global_exception_handlers._installed = True

    def main_hook(exc_type, exc, tb):
        report_exception(exc_type, exc, tb, context="Uncaught application error")

    def thread_hook(args):
        report_exception(
            args.exc_type, args.exc_value, args.exc_traceback,
            context=f"Uncaught error in worker thread {args.thread.name}",
        )

    sys.excepthook = main_hook
    threading.excepthook = thread_hook
