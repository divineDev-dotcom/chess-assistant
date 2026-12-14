# Architecture

Chess Assistant is a standalone Windows desktop application. `application` creates the wxPython app and opens the SQLite library. `ui` owns accessible standard controls, keyboard chessboards, dialogs, Windows global shortcuts, and worker-thread coordination. The app has no browser bridge or native messaging host.

## Components

- `chess_data`, `variations`, `openings`, and `time_management`: legal chess parsing, SAN/FEN, PGN variations, opening lookup, and clock summaries.
- `database`: SQLite schema, migrations, game/move/position persistence, analysis, tags, collections, saved library searches, explicit player aliases/dossiers, indexed position continuation statistics, tournament rounds, training attempts, coaching notes/goals, repertoire practice, settings, history, and backups. New profiles use `%APPDATA%/ChessAssistant`; existing `%APPDATA%/NVDAChessAssistant` profile data is preferred when detected, preserving older game libraries and settings.
- `engine`: Stockfish UCI child process, bundled Maia-3 CPU UCI predictor, candidate lines, score orientation, cancellation, and live analysis. Frozen builds locate both engines inside the application directory and suppress engine console windows. Maia model checkpoints are downloaded on first use and cached locally.
- `player_style`: CPU-only online pairwise ranker trained from a selected player's imported main lines, legal-move preference scoring, and readable style summaries. Existing models update incrementally after imports in bounded background batches. The separate `ChessIntelligenceDialog` brings Maia predictions, player profiles, training plans, opponent reports, and mistake summaries into one accessible workspace.
- `game_analysis`: fixed-depth White-perspective Stockfish reviews, centipawn-loss classification, mate and automatic-draw handling, phase heuristics, and evaluation timelines. These values are estimates at the requested search depth; the phase accuracy index is not a rating or win-probability measure.
- `lichess`: direct official API game, study, broadcast, account-history, and live-feed clients. URL validation and legal PGN parsing precede persistence.
- `ai_coach`: OpenAI-compatible Chat Completions client, prompt presets, and verified chess context. `credentials` stores secrets in Windows Credential Manager and can read credentials saved under the previous profile service name.
- `accessibility`: routes app-generated interface, board, and action speech through a saved Piper (default), NVDA, or Windows SAPI choice. Speech, including SAPI COM calls and Piper synthesis, runs on a dedicated worker queue. AI commentary always uses the bundled Piper HFC Female English (United States) voice. Standard wx controls expose accessibility roles and names through Windows APIs; native screen-reader focus announcements remain controlled by the screen reader.
- `voice_moves`: offline Vosk microphone recognition, restricted to legal moves from the current local board position.
- `sound`: bundled and attributed chess/UI sound effects.

Network calls, engine searches, bulk PGN imports, and AI requests run in worker threads. Results return to wx using `wx.CallAfter`. App-wide hotkeys use the Windows hotkey facility through wx and are unregistered on exit.

## Portable packaging

`tools/build_standalone.py` uses PyInstaller on Windows x64. Its `full`, `without-maia`, and `without-maia-stockfish` package variants include the shared app and voice assets, with Stockfish and Maia-3 staged only when selected. It verifies SHA-256 hashes for included assets, stages matching licenses and notices, and writes a versioned ZIP. CI runs tests and lint once, then builds all three variants. Tagged releases attach all three ZIPs to the GitHub release.

Analysis uses either the configured local UCI executable or a connected Lichess external engine selected in Settings. The remote provider uses Lichess's external-engine API; the app obtains a user's registered engine list with an `engine:read` token and stores the selected client secret in Windows Credential Manager. This remote analysis adapter implements the same candidate and score interface as local Stockfish; the executable path remains saved so users can switch sources without losing local configuration.
