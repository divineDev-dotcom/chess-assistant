# Architecture

Chess Assistant is a standalone Windows desktop application. `application` creates the wxPython app and opens the SQLite library. `ui` owns accessible standard controls, keyboard chessboards, dialogs, Windows global shortcuts, and worker-thread coordination. The app has no browser bridge or native messaging host.

## Components

- `chess_data`, `variations`, `openings`, and `time_management`: legal chess parsing, SAN/FEN, PGN variations, opening lookup, and clock summaries.
- `database`: SQLite schema, migrations, game/move/position persistence, analysis, tags, collections, tournament rounds, training attempts, coaching notes/goals, repertoire practice, settings, history, and backups. New profiles use `%APPDATA%/ChessAssistant`; existing `%APPDATA%/NVDAChessAssistant` profile data is preferred when detected, preserving older game libraries and settings.
- `engine`: Stockfish UCI child process, bundled Maia-3 CPU UCI predictor, candidate lines, score orientation, cancellation, and live analysis. Frozen builds locate both engines inside the application directory and suppress engine console windows. Maia model checkpoints are downloaded on first use and cached locally.
- `player_style`: CPU-only online pairwise ranker trained from a selected player's imported main lines, legal-move preference scoring, and readable style summaries. Existing models update incrementally after imports in bounded background batches. The separate `ChessIntelligenceDialog` brings Maia predictions, player profiles, training plans, opponent reports, and mistake summaries into one accessible workspace.
- `game_analysis`: fixed-depth White-perspective Stockfish reviews, centipawn-loss classification, mate and automatic-draw handling, phase heuristics, and evaluation timelines. These values are estimates at the requested search depth; the phase accuracy index is not a rating or win-probability measure.
- `lichess`: direct official API game, study, broadcast, account-history, and live-feed clients. URL validation and legal PGN parsing precede persistence.
- `ai_coach`: OpenAI-compatible Chat Completions client, prompt presets, and verified chess context. `credentials` stores secrets in Windows Credential Manager and can read credentials saved under the previous profile service name.
- `accessibility`: sends chess and interface announcements directly to the NVDA Controller Client when NVDA is running. AI move commentary is routed to the bundled Piper HFC Female English (United States) voice on its own asynchronous speech queue. Standard wx controls expose accessibility roles and names through Windows APIs.
- `voice_moves`: offline Vosk microphone recognition, restricted to legal moves from the current local board position.
- `sound`: bundled and attributed chess/UI sound effects.

Network calls, engine searches, bulk PGN imports, and AI requests run in worker threads. Results return to wx using `wx.CallAfter`. App-wide hotkeys use the Windows hotkey facility through wx and are unregistered on exit.

## Portable packaging

`tools/build_standalone.py` uses PyInstaller on Windows x64. It verifies SHA-256 hashes for Stockfish, Maia-3's pinned source build, and pinned Piper/Vosk voice assets, stages the required attribution and licenses, collects the app and dependencies, then writes a versioned ZIP. CI runs the source suite and builds the portable archive. The release workflow attaches the archive to published GitHub releases.
