# NVDA runtime validation

The automated suite checks application logic and wxPython construction. It cannot verify NVDA speech, focus, Braille, or shutdown behavior. Use this checklist with a `runtime-test` add-on built for the Python ABI and architecture of the NVDA installation. Do not set `NVDA_CHESS_TESTED_VERSION` or distribute a release package until these checks have been completed for that NVDA version.

## Before testing

1. Record the NVDA version and whether it is 32-bit or 64-bit. Use the CPython 3.11 package for NVDA 2024.x–2025.x, or CPython 3.13 for NVDA 2026.1 and newer; Stockfish requires 64-bit Windows.
2. Install the matching `runtime-test` `.nvda-addon` through NVDA's Add-on Manager and restart NVDA.
3. Keep the NVDA log open or know how to open it from **NVDA menu → Tools → View Log**. Note any add-on load or shutdown errors.
4. Use keyboard only for the checks below. If a step needs a mouse, record it as a failure.

## Accessible library and settings

- Open **NVDA menu → Tools → Chess Assistant**. Confirm the window opens, NVDA announces the window, and initial focus lands in the named game search field.
- Tab through search, filters, PGN import, dashboard, the saved-games table, and status text. Confirm each control has a useful spoken name and the table exposes its column headings and selected row.
- Open each menu and dialog with the keyboard. Check that focus begins at a useful control, Tab and Shift+Tab move predictably, Enter activates the default action, and Escape closes without saving.
- In **General settings**, change live announcements off and on, save, close, and reopen the dialog. Confirm the saved state is announced and persists.
- In **Speech and accessibility settings**, try speech, Braille, both, and silent output when the corresponding output device is available. Confirm silent mode leaves status information accessible.
- Repeat a representative dialog and table check with a Braille display. Record missing labels, clipped text, or focus changes that are not announced.

## Chess and engine output

- Import a known PGN and navigate its game list and move list without a mouse. Confirm the selected move and position are announced and the legal-move command reports SAN moves.
- Start and resume a manual recording. Confirm its board is present, arrow keys announce square names and piece names, Enter on a source and destination records a legal move, and Shift+A/Shift+D browses the recorded positions.
- Analyze a saved position with bundled Stockfish. Confirm the spoken candidate is legal in that position, the evaluation perspective is stated, and the displayed analysis belongs to the selected position.
- Play a move against Stockfish. Confirm the engine runs without displaying a separate console window and the board stays responsive.
- Open a completed-game review. Confirm progress and cancellation are accessible, and that mate/terminal evaluations are not announced as ordinary centipawn scores.

## NVIDIA AI coach

- Open **File → Configure AI coach** and activate **Use NVIDIA hosted API endpoint**. Confirm the endpoint field contains `https://integrate.api.nvidia.com/v1` and the model field accepts the model ID available to your NVIDIA account.
- Enter the API key directly in the masked field and save. Do not include the key in notes, screenshots, or a shared NVDA log. Reopen the dialog and confirm the saved key is not displayed, while a new question can still use it.
- Ask a question about a selected saved-game position. Confirm the response appears, its verified position context is correct, and NVDA announces streamed text when streaming is enabled. Repeat with streaming disabled and confirm the completed response remains accessible.
- If the request fails, confirm NVDA announces an actionable error for an invalid key/model or unavailable network. Do not copy credentials into the error report.

## Lichess monitoring and spectator analysis

- With a configured Lichess account, start a read-only monitor for one of your own games. Confirm positions, moves, clocks, and game status update accessibly and no moves are submitted. Confirm the own-game Stockfish setting starts off, then test its opt-in analysis and off switch. Ask AI about the current verified position and confirm the answer appears in AI coaching history.
- Open a separate public game or broadcast as a spectator. Enable **Stockfish analysis for verified spectator positions** in the File menu; confirm White and Black evaluations, best move for the side to move, and candidate lines update for the current verified position.
- Turn spectator analysis off during monitoring and confirm any active search cancels and no further candidate result is announced. Turn it on again and confirm analysis resumes.
- Turn **Announce live game updates** off and on. Confirm announcements stop and resume while position fetching continues.
- Stop each monitor and confirm status is announced and the add-on remains responsive.

## Browser extension setup

- Choose **File → Install browser extension**, select Chrome or Edge, and accept the browser's one-time **Developer mode → Load unpacked** action for the displayed folder. Confirm a Lichess analysis/study page can be sent and imported without a native-host error.

## Close and report

- Close the Chess Assistant window while idle, while monitoring, and while a long task is active. Confirm workers stop or cancel cleanly, NVDA remains responsive, and the log has no add-on shutdown errors.
- Record the NVDA version/architecture, tested add-on filename, each pass/fail, and any relevant NVDA log messages. Do not include API keys or Lichess tokens in the report.

## Current release status

The CPython 3.11 automated suite and static checks pass. The earlier NVDA log showed the previous package failing at startup because `sqlite3` was missing. The rebuilt package includes the matching SQLite runtime, but it still needs a fresh installation and validation in NVDA. Speech quality, keyboard focus and navigation, Braille, real Lichess interaction, own-game opt-in behavior, AI coaching, and add-on shutdown need to be checked with this checklist.
