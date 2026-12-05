# User manual

Chess Assistant is a standalone Windows desktop app for keyboard-first chess play and analysis. Standard wxPython controls expose names and roles through Windows accessibility APIs, allowing NVDA and other screen readers to read and operate the interface without an add-on.

## Chessboards

Open a saved game or start a Stockfish game. Arrow keys move the active square and announce its square and piece. To move a piece, press Enter on its source square, navigate to a legal destination, and press Enter again. Shift+A and Shift+D step through positions; Ctrl+Home and Ctrl+End jump to the first and last position. Escape closes the board.

Board shortcuts include analysis, candidate lines, evaluation, best move, position, opening, AI coach, flip, and move navigation. Configure them with **File → Board keyboard shortcuts**. Local games can make engine moves; replay boards preserve the original game and add explored variations. Live Lichess boards are read-only.

## Library and PGN

Import PGN files or clipboard text. Bulk imports process games in a worker thread and report progress. The SQLite library stores headers, legal moves, positions, and analysis. Search by player, opening, or ECO and filter by result, date, ratings, time control, and color. Back up before restoring or moving a library.

## Lichess

Use **File → Import Lichess game by URL** for an individual game, study chapter, or broadcast game. Direct API import validates the host and game/chapter reference. Configure a username and optional token for history and live feeds. Public feeds need no token; authenticated real-time own-game positions require the appropriate scopes.

Live monitoring can announce moves and status. Settings independently control live announcements, spectator Stockfish, and own-game Stockfish advice. Own-game analysis starts disabled and can be switched off in the File menu. The app never submits moves. There is no browser extension, native messaging, or browser-tab reader.

## Stockfish and AI coaching

The portable build includes Stockfish and runs it invisibly as a child process. Configure search depth/time, threads, hash, candidate count, and live update interval in **File → Stockfish analysis settings**. Press F5 to start a local game.

Configure an OpenAI-compatible provider, model, and key under **File → Configure AI coach**. NVIDIA endpoints are supported. Windows Credential Manager stores API keys. Prompt presets include Coach, Super GM, move-by-move review, and commentator. Engine claims are included only when verified engine output is available.

## Settings

- **General settings:** startup view, position speech, live announcements, and announcement priority.
- **Speech and accessibility:** announcement output and accessible status text.
- **Board keyboard shortcuts:** actions active on a chessboard.
- **Windows global shortcuts:** app-wide keys while Chess Assistant is running.
- **Dashboard and diagnostics:** connection, engine, AI, database, and app state.

See [keyboard shortcuts](keyboard_shortcuts.md) and [installation](installation.md).
