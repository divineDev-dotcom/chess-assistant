"""Stockfish UCI process wrapper. Call from a worker thread, never a GUI callback."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Event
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


class Stockfish:
    def __init__(self, executable: str | Path, threads: int = 1, hash_mb: int = 128):
        self.executable = Path(executable)
        self.threads = max(1, threads)
        self.hash_mb = max(16, hash_mb)
        self._engine: chess.engine.SimpleEngine | None = None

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
        self._engine.configure({"Threads": self.threads, "Hash": self.hash_mb})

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
        limit = chess.engine.Limit(depth=depth) if depth is not None else chess.engine.Limit(time=time_limit)
        try:
            if cancel is None and progress is None:
                infos = self._engine.analyse(board, limit, multipv=multipv)
            else:
                analysis = self._engine.analysis(board, limit, multipv=multipv)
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
                infos = self._engine.analyse(board, limit, multipv=multipv)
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
        analysis = self._engine.analysis(board, chess.engine.Limit(), multipv=multipv)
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
                board.san(pv[0]), score_text, cp, mate, " ".join(san_line), info.get("depth")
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
