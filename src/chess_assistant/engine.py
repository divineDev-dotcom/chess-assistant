"""Stockfish UCI process wrapper. Call from a worker thread, never a GUI callback."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Event, RLock
from time import monotonic

import chess
import chess.engine


@dataclass(frozen=True)
class Candidate:
    san: str
    score: str
    score_cp: int | None
    mate: int | None
    pv: str
    depth: int | None = None
    win_percent: int | None = None
    draw_percent: int | None = None
    loss_percent: int | None = None


def bundled_stockfish_path(app_root: str | Path | None = None) -> Path | None:
    """Locate the portable Stockfish executable in a source or frozen app build."""
    if app_root is not None:
        root = Path(app_root)
    elif getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None):
        root = Path(sys._MEIPASS)
    else:
        root = Path(__file__).resolve().parent.parent
    candidate = root / "Stockfish" / "stockfish.exe"
    return candidate.resolve() if candidate.is_file() else None


def bundled_maia3_path(app_root: str | Path | None = None) -> Path | None:
    """Locate the separately packaged Maia-3 UCI engine in a frozen app."""
    if app_root is not None:
        roots = [Path(app_root)]
    else:
        roots = []
        bundle_root = getattr(sys, "_MEIPASS", None)
        if bundle_root:
            roots.append(Path(bundle_root))
        if getattr(sys, "frozen", False):
            roots.append(Path(sys.executable).resolve().parent / "_internal")
        roots.append(Path(__file__).resolve().parent.parent)
    for root in roots:
        candidate = root / "Maia3" / "maia3-uci.exe"
        if candidate.is_file():
            return candidate.resolve()
    return None


def probe_uci_engine(executable: str | Path, *, timeout: float = 10.0) -> dict:
    """Start a UCI executable, complete the handshake, and return its advertised options."""
    path = Path(executable).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"UCI engine executable not found: {path}")
    popen_args = {}
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        popen_args["creationflags"] = subprocess.CREATE_NO_WINDOW
    engine = None
    try:
        engine = chess.engine.SimpleEngine.popen_uci(str(path.resolve()), timeout=timeout, **popen_args)
        engine.ping()
        descriptions = {}
        for name, option in engine.options.items():
            descriptions[name] = {
                "type": str(option.type),
                "default": option.default,
                "min": option.min,
                "max": option.max,
                "choices": list(getattr(option, "var", None) or ()),
            }
        return {"path": str(path.resolve()), "identity": dict(engine.id or {}), "options": descriptions}
    except (chess.engine.EngineError, OSError, TimeoutError) as exc:
        raise RuntimeError(f"The selected file did not complete a UCI handshake: {exc}") from exc
    finally:
        if engine is not None:
            with suppress(chess.engine.EngineError, OSError):
                engine.quit()


class Stockfish:
    def __init__(self, executable: str | Path, threads: int = 1, hash_mb: int = 128,
                 options: Mapping[str, object] | None = None):
        self.executable = Path(executable)
        self.threads = max(1, threads)
        self.hash_mb = max(16, hash_mb)
        self._engine: chess.engine.SimpleEngine | None = None
        self.custom_options = dict(options or {})
        self.identity: dict[str, str] = {}
        self.supported_options: frozenset[str] = frozenset()

    @staticmethod
    def _bounded_spin(option, value):
        minimum = getattr(option, "min", None)
        maximum = getattr(option, "max", None)
        if isinstance(minimum, int):
            value = max(minimum, value)
        if isinstance(maximum, int):
            value = min(maximum, value)
        return value

    def _startup_options(self) -> dict[str, object]:
        """Apply compatible saved options and common resource limits only when supported."""
        options = self._engine.options if self._engine is not None else {}
        if not isinstance(options, Mapping):
            # A small compatibility path for older test doubles and wrappers
            # which don't expose UCI option metadata.
            return {"Threads": self.threads, "Hash": self.hash_mb}
        configured: dict[str, object] = {}
        for name, requested in (("Threads", self.threads), ("Hash", self.hash_mb)):
            option = options.get(name)
            if option is None or getattr(option, "type", None) != "spin":
                continue
            configured[name] = self._bounded_spin(option, requested)
        for name, requested in self.custom_options.items():
            option = options.get(name)
            if option is None:
                continue
            kind = getattr(option, "type", None)
            if kind == "spin":
                try:
                    configured[name] = self._bounded_spin(option, int(requested))
                except (TypeError, ValueError, OverflowError):
                    continue
            elif kind == "check":
                if isinstance(requested, bool):
                    configured[name] = requested
                elif str(requested).casefold() in {"true", "false"}:
                    configured[name] = str(requested).casefold() == "true"
            elif kind == "combo":
                choices = getattr(option, "var", ()) or ()
                if requested in choices:
                    configured[name] = requested
            elif kind == "string" and isinstance(requested, str) and len(requested) <= 2048:
                configured[name] = requested
        return configured

    def _multipv(self, requested: int) -> int:
        options = self._engine.options if self._engine is not None else {}
        if not isinstance(options, Mapping):
            return requested
        option = options.get("MultiPV")
        if option is None or getattr(option, "type", None) != "spin":
            return 1
        return self._bounded_spin(option, requested)

    def start(self) -> None:
        if not self.executable.is_file():
            raise FileNotFoundError(f"Stockfish executable not found: {self.executable}")
        # Stockfish is a console executable. Suppress its console window when
        # the assistant is running in its standalone Windows GUI.
        popen_args = {}
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            popen_args["creationflags"] = subprocess.CREATE_NO_WINDOW
        self._engine = chess.engine.SimpleEngine.popen_uci(
            str(self.executable), timeout=10, **popen_args
        )
        try:
            identity = getattr(self._engine, "id", None) or {}
            self.identity = {str(key): str(value) for key, value in identity.items()} if isinstance(identity, Mapping) else {}
            advertised = getattr(self._engine, "options", {})
            self.supported_options = frozenset(advertised) if isinstance(advertised, Mapping) else frozenset()
            options = self._startup_options()
            if options:
                self._engine.configure(options)
        except Exception:
            engine, self._engine = self._engine, None
            with suppress(chess.engine.EngineError, OSError):
                engine.quit()
            raise

    def analyse(
        self,
        fen: str,
        depth: int | None = 16,
        multipv: int = 3,
        perspective: chess.Color = chess.WHITE,
        time_limit: float | None = None,
        cancel: Event | None = None,
        progress: Callable[[list[Candidate]], None] | None = None,
        progress_interval: float = 0.75,
        root_moves: list[chess.Move] | None = None,
    ) -> list[Candidate]:
        if self._engine is None:
            raise RuntimeError("Stockfish is not started.")
        if (depth is None) == (time_limit is None):
            raise ValueError("Choose exactly one of depth or time limit.")
        if depth is not None and not 1 <= depth <= 99:
            raise ValueError("Depth must be 1-99.")
        if time_limit is not None and not 0.05 <= time_limit <= 300:
            raise ValueError("Analysis time must be between 0.05 and 300 seconds.")
        if not 1 <= multipv <= 10:
            raise ValueError("MultiPV must be 1-10.")
        if progress is not None and not 0.1 <= progress_interval <= 30:
            raise ValueError("Progress interval must be between 0.1 and 30 seconds.")
        board = chess.Board(fen)
        if not board.is_valid():
            raise ValueError("Cannot analyze an invalid chess position.")
        if root_moves is not None and any(move not in board.legal_moves for move in root_moves):
            raise ValueError("Root move filter contains an illegal move.")
        limit = chess.engine.Limit(depth=depth) if depth is not None else chess.engine.Limit(time=time_limit)
        engine_options = {"multipv": self._multipv(multipv)}
        if root_moves is not None:
            engine_options["root_moves"] = root_moves
        try:
            if cancel is None and progress is None:
                infos = self._engine.analyse(board, limit, **engine_options)
            else:
                analysis = self._engine.analysis(board, limit, **engine_options)
                last_update = float("-inf")
                try:
                    for _info in analysis:
                        if cancel is not None and cancel.is_set():
                            analysis.stop()
                            break
                        now = monotonic()
                        if progress is not None and now - last_update >= progress_interval:
                            current = self._candidates(board, analysis.multipv, perspective)
                            if current:
                                progress(current)
                            last_update = now
                    infos = analysis.multipv
                    analysis.wait()
                finally:
                    if cancel is not None and cancel.is_set():
                        analysis.stop()
        except (chess.engine.EngineError, OSError):
            if cancel is not None and cancel.is_set():
                return []
            self.restart()
            if cancel is None and progress is None:
                infos = self._engine.analyse(board, limit, **engine_options)
            else:
                raise
        if isinstance(infos, dict):
            infos = [infos]
        candidates = self._candidates(board, infos, perspective)
        if candidates and progress is not None and (cancel is None or not cancel.is_set()):
            progress(candidates)
        return candidates

    def analyse_live(
        self,
        fen: str,
        *,
        multipv: int = 3,
        perspective: chess.Color = chess.WHITE,
        cancel: Event,
        update_interval: float = 1.0,
        progress: Callable[[list[Candidate]], None] | None = None,
        on_started: Callable[[object], None] | None = None,
    ) -> list[Candidate]:
        """Stream cancellable analysis updates for a validated local position."""
        if self._engine is None:
            raise RuntimeError("Stockfish is not started.")
        if not 1 <= multipv <= 10:
            raise ValueError("MultiPV must be 1-10.")
        if not 0.1 <= update_interval <= 10:
            raise ValueError("Live update interval must be between 0.1 and 10 seconds.")
        board = chess.Board(fen)
        if not board.is_valid():
            raise ValueError("Cannot analyze an invalid chess position.")
        analysis = self._engine.analysis(board, chess.engine.Limit(), multipv=self._multipv(multipv))
        if on_started:
            on_started(analysis)
        latest: list[Candidate] = []
        last_update = float("-inf")
        try:
            for _info in analysis:
                if cancel.is_set():
                    analysis.stop()
                    break
                now = monotonic()
                if progress and now - last_update >= update_interval:
                    latest = self._candidates(board, analysis.multipv, perspective)
                    if latest:
                        progress(latest)
                    last_update = now
            if cancel.is_set():
                analysis.stop()
            final_infos = analysis.multipv
            final_candidates = self._candidates(board, final_infos, perspective)
            if final_candidates:
                latest = final_candidates
                if progress and not cancel.is_set():
                    progress(latest)
            analysis.wait()
            return latest
        except (chess.engine.EngineError, OSError):
            self.restart()
            raise
        finally:
            try:
                analysis.stop()
            except (chess.engine.EngineError, OSError):
                pass

    @staticmethod
    def _candidates(board: chess.Board, infos: list[dict], perspective: chess.Color) -> list[Candidate]:
        candidates = []
        for info in infos:
            pv = info.get("pv", [])
            score_info = info.get("score")
            if not pv or score_info is None:
                continue
            score = score_info.pov(perspective)
            cp = score.score()
            mate = score.mate()
            wdl = score.wdl(model="sf", ply=board.ply())
            wdl_total = wdl.total()
            win_percent = round(100 * wdl.wins / wdl_total) if wdl_total else None
            draw_percent = round(100 * wdl.draws / wdl_total) if wdl_total else None
            loss_percent = 100 - win_percent - draw_percent if wdl_total else None
            if mate is not None:
                score_text = "Mate in zero" if mate == 0 else (f"Mate in {mate}" if mate > 0 else f"Getting mated in {abs(mate)}")
            else:
                score_text = f"{cp / 100:+.2f} pawns" if cp is not None else "Evaluation unavailable"
            line_board = board.copy()
            san_line = []
            for move in pv:
                if move not in line_board.legal_moves:
                    break
                san_line.append(line_board.san(move))
                line_board.push(move)
            candidates.append(Candidate(
                board.san(pv[0]), score_text, cp, mate, " ".join(san_line), info.get("depth"),
                win_percent, draw_percent, loss_percent,
            ))
        return candidates

    def close(self) -> None:
        engine, self._engine = self._engine, None
        if engine:
            try:
                engine.quit()
            except (chess.engine.EngineError, OSError):
                pass

    def restart(self) -> None:
        """Close and reconfigure the UCI engine process after a failure."""
        self.close()
        self.start()

    def __enter__(self) -> Stockfish:  # noqa: PYI034 - Self is unavailable on Python 3.10.
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class Maia3Predictor:
    """Optional CPU-only Maia-3 human-move predictor via its standard UCI entry point."""

    def __init__(self, executable: str | Path, *, model: str = "maia3-5m", elo: int = 1500):
        self.executable = Path(executable)
        if model not in {"maia3-5m", "maia3-23m", "maia3-79m"}:
            raise ValueError("Choose the Maia-3 5M, 23M, or 79M model.")
        if not 400 <= int(elo) <= 3000:
            raise ValueError("Maia-3 player rating must be between 400 and 3,000.")
        self.model = model
        self.elo = int(elo)
        self._engine: chess.engine.SimpleEngine | None = None
        self._lock = RLock()

    def _start(self) -> chess.engine.SimpleEngine:
        if not self.executable.is_file():
            raise FileNotFoundError(f"Maia-3 UCI executable not found: {self.executable}")
        if self.executable.stem.casefold() in {"maia3-5m", "maia3-23m", "maia3-79m"}:
            alias_model = self.executable.stem.casefold()
            if alias_model != self.model:
                raise ValueError(f"The selected executable is {alias_model}; choose the matching model size.")
            command = [str(self.executable), "--device", "cpu", "--no-use-amp", "--use-uci-history"]
        else:
            command = [str(self.executable), "--model", self.model, "--device", "cpu",
                       "--no-use-amp", "--use-uci-history"]
        popen_args: dict[str, object] = {}
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            popen_args["creationflags"] = subprocess.CREATE_NO_WINDOW
        engine = chess.engine.SimpleEngine.popen_uci(command, timeout=180, **popen_args)
        try:
            options = {key: self.elo for key in ("Elo", "SelfElo", "OppoElo") if key in engine.options}
            if options:
                engine.configure(options)
        except Exception:
            with suppress(chess.engine.EngineError, OSError):
                engine.quit()
            raise
        self._engine = engine
        return engine

    def predict(self, board: chess.Board, *, count: int = 5) -> list[dict[str, str | int]]:
        """Return Maia's ranked human-like legal moves for a position with its history."""
        if not 1 <= count <= 10:
            raise ValueError("Prediction count must be from 1 through 10.")
        if not board.is_valid():
            raise ValueError("Cannot predict moves for an invalid chess position.")
        with self._lock:
            engine = self._engine or self._start()
            try:
                infos = engine.analyse(board, chess.engine.Limit(nodes=1), multipv=count)
            except Exception:
                self.close()
                raise
            if isinstance(infos, dict):
                infos = [infos]
            predictions = []
            for index, info in enumerate(infos, 1):
                pv = info.get("pv") or []
                move = pv[0] if pv else None
                if move is not None and move in board.legal_moves:
                    predictions.append({"rank": int(info.get("multipv", index)), "san": board.san(move)})
            return sorted(predictions, key=lambda item: int(item["rank"]))

    def close(self) -> None:
        with self._lock:
            engine, self._engine = self._engine, None
        if engine:
            try:
                engine.quit()
            except (chess.engine.EngineError, OSError):
                pass
