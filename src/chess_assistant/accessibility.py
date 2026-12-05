"""Windows accessibility output for the standalone Chess Assistant."""

from __future__ import annotations

import ctypes
import logging
import os
import queue
import sys
import threading
from pathlib import Path

log = logging.getLogger(__name__)


class WindowsAccessibilityOutput:
    """Use NVDA's optional Controller Client API and Windows SAPI fallback."""

    def __init__(self) -> None:
        self._client = self._load_controller_client()
        self._speech_queue: queue.Queue[tuple[str, str] | None] = queue.Queue()
        self._speech_thread: threading.Thread | None = None

    @staticmethod
    def _load_controller_client():
        if os.name != "nt":
            return None
        roots = []
        bundle_root = getattr(sys, "_MEIPASS", None)
        if bundle_root:
            roots.append(Path(bundle_root) / "Accessibility")
        roots.append(Path(__file__).resolve().parents[2] / "Accessibility")
        for root in roots:
            path = root / "nvdaControllerClient.dll"
            if path.is_file():
                try:
                    client = ctypes.WinDLL(str(path))
                    return WindowsAccessibilityOutput._configure_client(client)
                except (OSError, AttributeError):
                    log.debug("Could not load NVDA Controller Client from %s", path, exc_info=True)
        return None

    @staticmethod
    def _configure_client(client):
        for name in ("nvdaController_testIfRunning", "nvdaController_speakText",
                     "nvdaController_brailleMessage", "nvdaController_cancelSpeech"):
            if not hasattr(client, name):
                raise AttributeError(f"Controller Client is missing {name}")
        client.nvdaController_testIfRunning.restype = ctypes.c_int
        client.nvdaController_speakText.argtypes = [ctypes.c_wchar_p]
        client.nvdaController_speakText.restype = ctypes.c_int
        client.nvdaController_brailleMessage.argtypes = [ctypes.c_wchar_p]
        client.nvdaController_brailleMessage.restype = ctypes.c_int
        client.nvdaController_cancelSpeech.restype = ctypes.c_int
        return client

    def announce(self, text: str, *, mode: str = "both", priority: str = "normal") -> bool:
        """Send one short announcement without blocking the UI thread."""
        text = str(text or "").strip()
        if not text or mode == "none":
            return False
        delivered = False
        if self._client is not None and self._client.nvdaController_testIfRunning() == 0:
            if priority == "now":
                self._client.nvdaController_cancelSpeech()
            if mode in {"speech", "both"}:
                delivered = self._client.nvdaController_speakText(text) == 0 or delivered
            if mode in {"braille", "both"}:
                delivered = self._client.nvdaController_brailleMessage(text) == 0 or delivered
            return delivered
        if mode in {"speech", "both"} and os.name == "nt":
            self._enqueue_sapi(text, priority)
            return True
        return False

    def _enqueue_sapi(self, text: str, priority: str) -> None:
        if self._speech_thread is None or not self._speech_thread.is_alive():
            self._speech_thread = threading.Thread(
                target=self._sapi_worker, name="windows-speech-output", daemon=True
            )
            self._speech_thread.start()
        self._speech_queue.put((text, priority))

    def _sapi_worker(self) -> None:
        try:
            import pythoncom
            import win32com.client

            pythoncom.CoInitialize()
            voice = win32com.client.Dispatch("SAPI.SpVoice")
            while True:
                item = self._speech_queue.get()
                if item is None:
                    return
                text, priority = item
                flags = 1  # SVSFlagsAsync: return without blocking this worker.
                if priority == "now":
                    flags |= 2  # SVSFPurgeBeforeSpeak.
                voice.Speak(text, flags)
        except Exception:
            log.debug("Windows SAPI speech output is unavailable", exc_info=True)
