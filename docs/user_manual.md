# User manual

Chess Assistant is a standalone Windows desktop app for keyboard-first chess play and analysis. Text fields, selectors, and numeric controls expose explicit names, roles, and field descriptions through Windows MSAA/UI Automation. Form labels are used as field descriptions, and read-only analysis and report fields have descriptive names. When NVDA is running, spoken announcements go directly to NVDA and use its configured voice. New installs keep game data under `%APPDATA%\ChessAssistant`; if the older `%APPDATA%\NVDAChessAssistant` profile has data, the app continues using that profile.

## Chessboards

Open a saved game or start a Stockfish game. Arrow keys move the active square and announce its square and piece. To move a piece, press Enter on its source square, navigate to a legal destination, and press Enter again. Shift+A and Shift+D step through positions; Ctrl+Home and Ctrl+End jump to the first and last position. Escape closes the board.

Board shortcuts include analysis, candidate lines, evaluation, best move, position, opening, AI coach, flip, and move navigation. B speaks the best move with its number, E speaks only the evaluation, and C speaks up to three candidate moves with their numbers. Configure them with **File → Board keyboard shortcuts**. Local games can make engine moves; replay boards preserve the original game and add explored variations. Live Lichess boards are read-only.

## Library and PGN

Import PGN files or clipboard text. Bulk imports process games in a worker thread and report progress. The SQLite library stores headers, legal moves, positions, and analysis. Search by player, opening, or ECO and filter by result, date, ratings, time control, and color. Back up before restoring or moving a library.

Use **File → Opening performance from saved games** to view your results grouped by opening and color. If your Lichess account name is not configured, enter the exact name used in your PGN headers. The app identifies openings from actual moves, even when PGN Opening/ECO tags are missing. Select an opening to hear its win/draw/loss record, score, average opponent rating, and matching theory line. Import your PGNs or Lichess history to build the report. **My saved repertoire lines and practice** keeps manually saved lines separate; **Browse theoretical opening database** opens the bundled reference tree.

For a combined report, select a game in the library and choose **File → Create AI + Stockfish report for selected game**, or open its board and choose **Create AI + Stockfish report**. The app reuses a complete saved Stockfish review or analyzes the whole game at the configured game-review depth, then asks the configured AI provider for a detailed report. It uses your configured account name only when that exact name uniquely matches a White or Black PGN header; otherwise it assesses both players. The report separates engine evidence from coaching interpretation and includes key moments, supported praise, improvements, and a practical training plan. If AI is not configured or unavailable, the Stockfish report still opens and explains the AI status. Choose **Export PDF** in the report window to save it.

## Lichess

Use **File → Import Lichess game by URL** for an individual game, study chapter, or broadcast game. Game links with 12 characters are accepted; the app converts a private link to its 8-character public game ID for API requests. Direct API import validates the host and game/chapter reference. Configure a username and optional token for history and live feeds. Public feeds need no token; authenticated real-time own-game positions require the appropriate scopes.

Live monitoring can announce moves and status. Settings independently control live announcements, spectator Stockfish, and own-game Stockfish advice. Own-game analysis starts disabled and can be switched off in the File menu. The app never submits moves. There is no browser extension, native messaging, or browser-tab reader.

## Stockfish and AI coaching

The portable build includes Stockfish and runs it invisibly as a child process. Local games default to a quicker depth 12 search and a single engine line for each reply. After each move the app automatically checks the position in the background, shows evaluation and up to three candidate moves, and classifies the last move when both position evaluations are available. Saved-game review starts candidate analysis as soon as you select a position, while the complete move-by-move classification runs separately. Automatic candidate analysis uses a 0.75-second budget; A or the analysis buttons start a deeper search. Configure search depth/time, threads, hash, candidate count, and live update interval in **File → Stockfish analysis settings**. Press F5 to start a local game. Before the board opens, choose whether to use a clock and set the starting minutes and increment. The board shows both clocks and has a **Clock enabled** checkbox to pause or resume the time control; enabling it mid-game resets both sides to the configured starting time.

Configure an OpenAI-compatible Chat Completions base URL, model, and key under **File → Configure AI coach**. Leave the base URL blank to use the SDK default. Windows Credential Manager stores API keys. Choose Coach, Super GM, move-by-move review, or commentator in AI settings; add custom coaching instructions there to control tone, detail, and focus. The selected preset and instructions apply to live commentary, saved-game review, and direct AI coaching. Engine claims use Stockfish analysis for the exact position when enabled. Enable live commentary with Ctrl+Alt+Shift+J or the File menu; it is off by default and sends local Stockfish or monitored Lichess moves with their FEN, PGN history, selected preset, and available Stockfish analysis to the configured provider. Network access and provider costs may apply.

## Voice input and speech

Keep speech enabled under **File → Speech and accessibility settings**. Chess moves and interface messages use NVDA's configured voice while NVDA is running. AI commentary uses the bundled Piper HFC Female English (United States) voice, including when NVDA is running. The bundled voice model is licensed CC BY-NC-SA 4.0 for non-commercial use; see its attribution notice in `VoiceModels`. For local Stockfish games and monitored Lichess streams, enable **AI commentary for each move** on the local board, **File → AI commentary for every live move**, or press Ctrl+Alt+Shift+J. Live commentary is constrained to one or two short sentences; a newer position replaces commentary waiting in the queue. For a saved game, enable **AI commentary while reviewing** or press Shift+C, then select a move after the starting position. Stockfish automatically analyzes the selected review position and the AI receives its matching engine summary, FEN, and PGN history. Local games also analyze each position as play advances. On a local Stockfish board, hold Ctrl+Alt+Shift+V, wait for the listening cue, say a move by squares (for example, “e two to e four”), then release. You can also click **Start voice move**, speak a move, and click **Stop voice input**. The app validates the move against the current legal position and plays it; voice input does not operate online boards.

## Settings

- **General settings:** startup view, position speech, live announcements, and announcement priority.
- **Speech and accessibility:** announcement output and accessible status text.
- **Board keyboard shortcuts:** actions active on a chessboard.
- **Windows global shortcuts:** app-wide keys while Chess Assistant is running.
- **Dashboard and diagnostics:** connection, engine, AI, database, and app state.

See [keyboard shortcuts](keyboard_shortcuts.md) and [installation](installation.md).

## Teach me chess

Choose **Teach me** on the dashboard to open the guided course. The lesson tree groups 31 ordered lessons into fundamentals, pieces and special rules, openings, middlegame, tactics, and endgames. Select an available lesson to read its teacher-style explanation in a read-only text area. Opening lessons teach the Italian, Ruy Lopez, Queen's Gambit, and Sicilian with main lines. Middlegame lessons cover plans and calculation. Tactics include forks, pins, skewers, discovered checks, deflection, removal of defenders, and zwischenzug. Endgames include pawn races, Lucena and Philidor rook methods, bishop colors, knight routes, and rook-versus-minor-piece play. The first lessons cover files, ranks, square names, and algebraic notation; the rules lesson links to the official [FIDE Laws of Chess](https://handbook.fide.com/chapter/e012023).

Choose **Practice lesson** or press Enter on the selected topic. The board uses the same arrow-key square navigation and Enter on source and destination as other Chess Assistant boards. Scripted opponent replies play automatically. An incorrect legal move gives an error sound and lets you retry; illegal moves are rejected. Correct moves and attempts are counted and saved in the local SQLite library. Completing the full line completes the lesson and unlocks the next topic in that subject. The first lesson in each subject is available independently. Close practice to return to the lesson tree. Dashboard metrics show completed lessons. Progress persists across app restarts and is included in normal SQLite backups.

## Professional study workspace

The main window shows library and study totals and includes quick access to saved repertoire, opening performance, training, and tournament preparation. Use **Compare players…** to compare two exact names from imported PGNs, or select rows and use **File → Compare selected games** for game-by-game comparison. **My saved repertoire** has instructions at the top: save a line from a replay board with **Save opening line**, or create one in the repertoire screen with **Add line by SAN…**. Select the row to read its move sequence and notes, then choose **Practice selected line** to launch its accessible board. Training exercises are generated after whole-game Stockfish reviews; the training screen can find older reviewed errors and missed chances with **Generate from reviewed games**. The workspace also includes tournament round preparation, tags and collections, duplicate merging, and personal coach notes/goals. Detailed operation is in the [professional workflows guide](professional_workflows.md).
