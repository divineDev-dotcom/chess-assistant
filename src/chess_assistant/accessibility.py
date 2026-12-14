"""Windows accessibility output for the standalone Chess Assistant."""

from __future__ import annotations

import ctypes
import logging
import os
import queue
import sys
import threading
import tempfile
import time
import wave
from pathlib import Path
from collections.abc import Callable

log = logging.getLogger(__name__)


def bundled_voice_asset(name: str, *, directory: bool = False) -> Path:
    """Find a voice/model staged beside or inside the frozen app."""
    roots = []
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        roots.append(Path(bundle_root) / "VoiceModels")
    roots.append(Path(sys.executable).resolve().parent / "VoiceModels")
    roots.append(Path(__file__).resolve().parent / "assets" / "voices")
    for root in roots:
        candidate = root / name
        if candidate.is_dir() if directory else candidate.is_file():
            return candidate
    return roots[0] / name


class WindowsAccessibilityOutput:
    """Speak app announcements with NVDA, SAPI, or Piper on a worker thread."""

    def __init__(self) -> None:
        # Defer process enumeration and DLL loading until speech is requested;
        # application startup must not wait on accessibility discovery.
        self._nvda_process_root = None
        self._nvda_probe_at = 0.0
        self._client = None
        self._speech_queue: queue.Queue[tuple[str, str, str, str | None, str] | None] = queue.Queue()
        self._speech_thread: threading.Thread | None = None
        self.on_speech_error: Callable[[str, str, str], None] | None = None
        self._latest_piper_text: str | None = None
        self._sapi_voice = None
        self._pythoncom = None

    @staticmethod
    def _load_controller_client(process_root: Path | None = None):
        if os.name != "nt":
            return None
        roots = []
        if process_root is not None:
            roots.append(process_root)
        bundle_root = getattr(sys, "_MEIPASS", None)
        if bundle_root:
            roots.append(Path(bundle_root) / "Accessibility")
        roots.append(Path(__file__).resolve().parents[2] / "vendor" / "nvda-controller-client" / "x64")
        roots.extend((Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "NVDA",
                      Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "NVDA",
                      Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Programs" / "NVDA",
                      Path(sys.executable).resolve().parent))
        for root in roots:
            path = root / "nvdaControllerClient.dll"
            if not path.is_file():
                continue
            try:
                client = ctypes.WinDLL(str(path))
                for name in ("nvdaController_testIfRunning", "nvdaController_speakText",
                             "nvdaController_brailleMessage", "nvdaController_cancelSpeech"):
                    if not hasattr(client, name):
                        raise AttributeError(f"NVDA Controller Client is missing {name}")
                client.nvdaController_testIfRunning.restype = ctypes.c_int
                client.nvdaController_speakText.argtypes = [ctypes.c_wchar_p]
                client.nvdaController_speakText.restype = ctypes.c_int
                client.nvdaController_brailleMessage.argtypes = [ctypes.c_wchar_p]
                client.nvdaController_brailleMessage.restype = ctypes.c_int
                client.nvdaController_cancelSpeech.restype = ctypes.c_int
                return client
            except (OSError, AttributeError):
                log.debug("Could not load NVDA Controller Client from %s", path, exc_info=True)
        return None

    @staticmethod
    def _running_nvda_directory() -> Path | None:
        """Find portable/custom NVDA installs from the running NVDA process path."""
        try:
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            psapi.EnumProcesses.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD,
                                            ctypes.POINTER(wintypes.DWORD)]
            psapi.EnumProcesses.restype = wintypes.BOOL
            process_ids = (wintypes.DWORD * 4096)()
            bytes_needed = wintypes.DWORD()
            if not psapi.EnumProcesses(process_ids, ctypes.sizeof(process_ids), ctypes.byref(bytes_needed)):
                return None
            process_count = min(bytes_needed.value // ctypes.sizeof(wintypes.DWORD), len(process_ids))
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, wintypes.DWORD,
                                                              wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
            kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            for pid in process_ids[:process_count]:
                handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
                if not handle:
                    continue
                try:
                    image_path = ctypes.create_unicode_buffer(32768)
                    length = wintypes.DWORD(len(image_path))
                    if kernel32.QueryFullProcessImageNameW(handle, 0, image_path, ctypes.byref(length)):
                        executable = Path(image_path.value)
                        if executable.name.casefold() == "nvda.exe":
                            return executable.parent
                finally:
                    kernel32.CloseHandle(handle)
        except (AttributeError, OSError, TypeError, ValueError):
            log.debug("Could not locate a running NVDA process", exc_info=True)
        return None

    def announce(self, text: str, *, mode: str = "both", priority: str = "normal",
                 engine: str = "piper", voice_model: str | None = None) -> bool:
        """Send one short announcement without blocking the UI thread."""
        text = str(text or "").strip()
        if not text or mode == "none":
            return False
        selected = engine if engine in {"nvda", "sapi", "piper"} else "piper"
        if os.name != "nt":
            return False
        self._enqueue_speech(text, priority, selected, voice_model, mode)
        return True

    def announce_with_piper(self, text: str, *, priority: str = "normal",
                            voice_model: str | None = None) -> bool:
        """Speak an explicitly requested utterance with the bundled Piper voice.

        AI commentary remains on Piper regardless of the selected app voice.
        """
        text = str(text or "").strip()
        if not text or os.name != "nt" or not voice_model or not Path(voice_model).is_file():
            return False
        self._enqueue_speech(text, priority, "piper", voice_model, "speech")
        return True

    def _enqueue_speech(self, text: str, priority: str, engine: str,
                        voice_model: str | None, mode: str) -> None:
        if engine == "piper" and priority == "now":
            self._latest_piper_text = text
            # Keep move commentary current when the provider is faster than TTS.
            # Older Piper items waiting in the queue are replaced here. Avoid
            # SND_PURGE: it is obsolete on current Windows and raises in winsound.
            pending = []
            while True:
                try:
                    item = self._speech_queue.get_nowait()
                except queue.Empty:
                    break
                if item is None or item[2] != "piper":
                    pending.append(item)
            for item in pending:
                self._speech_queue.put_nowait(item)
        if self._speech_thread is None or not self._speech_thread.is_alive():
            self._speech_thread = threading.Thread(
                target=self._speech_worker, name="chess-assistant-speech-output", daemon=True
            )
            self._speech_thread.start()
        self._speech_queue.put((text, priority, engine, voice_model, mode))

    def _speak_piper(self, text: str, priority: str, voice_model: str | None) -> bool:
        if not voice_model or not Path(voice_model).is_file():
            raise RuntimeError("The bundled Piper voice model is missing.")
        try:
            from piper_tts.voice import PiperVoice
            from piper_tts.config import SynthesisConfig
        except ImportError:
            from piper.voice import PiperVoice
            from piper.config import SynthesisConfig
        # The worker owns the cached voice and therefore performs model load
        # and synthesis outside wx's UI thread.
        if getattr(self, "_piper_voice", None) is None:
            self._piper_voice = PiperVoice.load(voice_model)
            self._piper_synthesis_config = SynthesisConfig()
        import winsound
        with tempfile.NamedTemporaryFile(prefix="chess-voice-", suffix=".wav", delete=False) as temp:
            wav_path = temp.name
        try:
            with wave.open(wav_path, "wb") as wav_file:
                self._piper_voice.synthesize_wav(
                    text, wav_file, syn_config=self._piper_synthesis_config,
                )
            if priority == "now" and text != self._latest_piper_text:
                return True
            winsound.PlaySound(wav_path, winsound.SND_FILENAME)
        finally:
            Path(wav_path).unlink(missing_ok=True)
        return True

    def _speak_sapi(self, text: str, priority: str) -> bool:
        if self._sapi_voice is None:
            import pythoncom
            import win32com.client
            if self._pythoncom is None:
                pythoncom.CoInitialize()
                self._pythoncom = pythoncom
            self._sapi_voice = win32com.client.Dispatch("SAPI.SpVoice")
        if priority == "now":
            # SVSFPurgeBeforeSpeak (2) cancels any speech still queued in SAPI.
            self._sapi_voice.Speak(text, 2)
        else:
            # SAPI runs synchronously here, but this method is called only on
            # the dedicated speech worker, never the wx event thread.
            self._sapi_voice.Speak(text, 0)
        return True

    def _speak_nvda(self, text: str, priority: str) -> bool:
        client = self._ensure_nvda_client()
        if client is not None and client.nvdaController_testIfRunning() == 0:
            if priority == "now":
                client.nvdaController_cancelSpeech()
            return client.nvdaController_speakText(text) == 0
        return False

    def _ensure_nvda_client(self):
        if self._client is None and time.monotonic() >= self._nvda_probe_at:
            self._nvda_process_root = self._running_nvda_directory()
            self._nvda_probe_at = time.monotonic() + 2.0
            if self._nvda_process_root is not None:
                self._client = self._load_controller_client(self._nvda_process_root)
        return self._client

    def _speech_worker(self) -> None:
        try:
            while True:
                item = self._speech_queue.get()
                if item is None:
                    return
                text, priority, engine, voice_model, mode = item
                try:
                    if mode in {"speech", "both"}:
                        if engine == "nvda":
                            delivered = self._speak_nvda(text, priority)
                            if not delivered:
                                log.warning("NVDA was selected for speech but is unavailable; falling back to SAPI, then Piper.")
                                try:
                                    delivered = self._speak_sapi(text, priority)
                                except Exception:
                                    delivered = self._speak_piper(text, priority, voice_model)
                        elif engine == "sapi":
                            try:
                                delivered = self._speak_sapi(text, priority)
                            except Exception:
                                log.warning("SAPI speech failed; falling back to the bundled Piper voice.", exc_info=True)
                                try:
                                    delivered = self._speak_piper(text, priority, voice_model)
                                except Exception:
                                    delivered = self._speak_nvda(text, priority)
                        else:
                            try:
                                delivered = self._speak_piper(text, priority, voice_model)
                            except Exception:
                                log.warning("Piper speech failed; falling back to SAPI, then NVDA.", exc_info=True)
                                try:
                                    delivered = self._speak_sapi(text, priority)
                                except Exception:
                                    delivered = self._speak_nvda(text, priority)
                        if not delivered:
                            raise RuntimeError(f"The selected {engine.upper()} speech engine did not accept the announcement.")
                    if mode in {"braille", "both"}:
                        client = self._ensure_nvda_client()
                        if client is not None and client.nvdaController_testIfRunning() == 0:
                            client.nvdaController_brailleMessage(text)
                except Exception as exc:
                    log.warning("Speech output failed using %s", engine, exc_info=True)
                    callback = self.on_speech_error
                    if callback is not None:
                        try:
                            callback(engine, text, str(exc))
                        except Exception:
                            log.debug("Speech error callback failed", exc_info=True)
        except Exception:
            log.debug("Piper speech output is unavailable", exc_info=True)
