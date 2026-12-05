"""Historical clock-usage summaries from saved PGN clock annotations."""

from __future__ import annotations

import re
from collections.abc import Iterable
from io import StringIO
from statistics import fmean

import chess
import chess.pgn

_SIMPLE_TIME_CONTROL = re.compile(r"^\s*(\d+(?:\.\d+)?)(?:\+(\d+(?:\.\d+)?))?\s*$")


def summarize_clock_usage(pgns: Iterable[str], username: str, *, truncated: bool = False) -> str:
    """Report only clock evidence from games with an exact player-header match.

    Estimated move durations assume simple PGN ``base+increment`` controls and
    that the increment is applied after each move. Other time-control formats
    contribute clock-presence counts but are excluded from duration estimates.
    """
    account = username.strip().casefold()
    if not account:
        return "Time-management summary: unavailable; no player username is configured."

    own_games = 0
    games_with_clock = 0
    unsupported_controls = 0
    own_clock_samples = 0
    supported_clock_samples = 0
    low_clock_moves = 0
    elapsed_seconds: list[float] = []
    malformed_games = 0
    for pgn in pgns:
        try:
            game = chess.pgn.read_game(StringIO(pgn))
            if game is None or game.errors:
                malformed_games += 1
                continue
            white_match = (game.headers.get("White") or "").strip().casefold() == account
            black_match = (game.headers.get("Black") or "").strip().casefold() == account
            if white_match == black_match:
                continue
            own_games += 1
            own_color = chess.WHITE if white_match else chess.BLACK
            match = _SIMPLE_TIME_CONTROL.fullmatch(game.headers.get("TimeControl", ""))
            base_time = float(match.group(1)) if match else None
            increment = float(match.group(2) or 0) if match else None
            if base_time is None:
                unsupported_controls += 1
            board = game.board()
            if not board.is_valid():
                malformed_games += 1
                continue
            previous_clock = {
                chess.WHITE: base_time,
                chess.BLACK: base_time,
            }
            game_has_clock = False
            for node in game.mainline():
                mover = board.turn
                try:
                    clock = node.clock()
                except (ValueError, TypeError):
                    clock = None
                if clock is None or clock < 0:
                    if base_time is not None:
                        previous_clock[mover] = None
                else:
                    game_has_clock = True
                    if mover == own_color:
                        own_clock_samples += 1
                        if base_time is not None:
                            supported_clock_samples += 1
                            if clock < base_time * 0.2:
                                low_clock_moves += 1
                    if base_time is not None and increment is not None:
                        previous = previous_clock[mover]
                        if previous is not None:
                            spent = previous + increment - clock
                            if 0 <= spent <= base_time + increment + 60 and mover == own_color:
                                elapsed_seconds.append(spent)
                        previous_clock[mover] = clock
                try:
                    board.push(node.move)
                except (ValueError, AssertionError):
                    malformed_games += 1
                    break
            if game_has_clock:
                games_with_clock += 1
        except (ValueError, UnicodeError, TypeError):
            malformed_games += 1

    if own_games == 0:
        return "Time-management summary: no readable saved PGNs matched this player." + (
            " The scan reached its data limit." if truncated else ""
        )
    if own_clock_samples == 0:
        detail = "no clock comments were found on this player's moves"
        if unsupported_controls:
            detail += f"; {unsupported_controls} game(s) use a time-control format not used for duration estimates"
        return (f"Time-management summary: checked {own_games} matching saved game(s); {detail}. "
                "PGN files without clock annotations cannot support time-usage estimates." +
                (" Scan was bounded by the report limit." if truncated else ""))

    lines = [
        f"Time-management summary: clock annotations found in {games_with_clock} of {own_games} matching saved game(s).",
        f"Your moves with recorded remaining time: {own_clock_samples}.",
    ]
    if elapsed_seconds:
        lines.append(
            f"Estimated move time from simple base-plus-increment controls: "
            f"{fmean(elapsed_seconds):.1f} seconds average across {len(elapsed_seconds)} moves."
        )
    else:
        lines.append("Estimated time spent per move is unavailable because no supported time-control deltas were present.")
    if supported_clock_samples:
        percentage = 100 * low_clock_moves / supported_clock_samples
        lines.append(
            f"Moves with less than 20% of the starting clock remaining: {low_clock_moves} of "
            f"{supported_clock_samples} ({percentage:.1f}%)."
        )
    if unsupported_controls:
        lines.append(f"Excluded {unsupported_controls} game(s) with unsupported or missing time-control headers from time-spent estimates.")
    if malformed_games:
        lines.append(f"Skipped {malformed_games} malformed or invalid PGN game(s).")
    if truncated:
        lines.append("The clock scan stopped at its configured game or data-size limit; this summary may not include all saved games.")
    lines.append("Clock conclusions use annotated remaining time only and do not infer why a move took longer.")
    return " ".join(lines)
