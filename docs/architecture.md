# Architecture

Chess Assistant is a standalone Windows desktop application. `application` creates the wxPython app and opens the SQLite library. `ui` owns accessible standard controls, keyboard chessboards, dialogs, Windows global shortcuts, and worker-thread coordination. The project no longer ships an NVDA add-on, browser extension, or native messaging host.

## Components

- `chess_data`, `variations`, `openings`, and `time_management`: legal chess parsing, SAN/FEN, PGN variations, opening lookup, and clock summaries.
- `database`: SQLite schema, migrations, game/move/position persistence, analysis, settings, history, and backups. Data remains under `%APPDATA%/NVDAChessAssistant` for migration continuity.
- `engine`: Stockfish UCI child process, candidate lines, score orientation, cancellation, and live analysis. Frozen builds locate the engine inside the application directory and suppress its console window.
- `lichess`: direct official API game, study, broadcast, account-history, and live-feed clients. URL validation and legal PGN parsing precede persistence.
- `ai_coach`: OpenAI-compatible Chat Completions client, including NVIDIA endpoints, prompt presets, and verified chess context. `credentials` stores secrets in Windows Credential Manager.
- `accessibility`: optional NVDA Controller Client output when its DLL is deployed and asynchronous Windows SAPI speech otherwise. Standard wx controls expose accessibility roles and names through Windows APIs.
- `sound`: bundled and attributed chess/UI sound effects.

Network calls, engine searches, bulk PGN imports, and AI requests run in worker threads. Results return to wx using `wx.CallAfter`. App-wide hotkeys use the Windows hotkey facility through wx and are unregistered on exit.

## Portable packaging

`tools/build_standalone.py` uses PyInstaller on Windows x64. It verifies the pinned Stockfish archive SHA-256, stages the official executable and GPL/source notices, collects the Python app and dependencies, then writes a versioned ZIP. CI runs the source suite and builds the portable archive. The release workflow attaches the archive to published GitHub releases.
