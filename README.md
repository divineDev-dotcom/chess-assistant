# NVDA Chess Assistant

An accessible, keyboard-first chess assistant for Windows and NVDA users. Version 0.2.0 includes keyboard chessboards, configurable board shortcuts, local Stockfish play and analysis, progress-aware bulk PGN imports, a SQLite game library, Lichess import, whole-game review, and position-aware AI coaching. Live monitoring supports delayed public games, authenticated real-time positions, and broadcast streams. Live own-game Stockfish advice is a separate user-controlled option that starts off; spectator analysis has its own switch.

## Current milestone

- Import one or more PGNs or a public Lichess game URL and persist headers, moves, and positions.
- Stream large PGN files one game at a time in a worker thread; clipboard imports retain a 50 MB limit so large libraries do not stall the wx interface.
- Import copied PGN text from the clipboard with the same legal-move checks as file imports.
- Use **File → Install browser extension** to choose Chrome or Edge, select the extension folder, and register the bundled native host; the browser still requires one **Load unpacked** confirmation. The extension sends a Lichess analysis/study URL or explicitly selected chess-page text through the extension-ID-restricted host.
- Import a bounded number of finished games from the configured Lichess username through the documented user-games API; optional tokens are held in Credential Manager.
- Monitor standard Lichess games through the delayed public stream or authenticated real-time Board API stream; monitor individual broadcast games through the official broadcast PGN stream.
- Toggle Stockfish announcements for verified spectator games and separately for verified own live games; hear both-side evaluations, best move, and candidate lines. The own-game setting starts off and can be switched off manually.
- Optionally save a selected broadcast game only after its exact PGN is complete and every move validates legally.
- For monitored Lichess games, show the current board, game status, clocks, and current analysis on the updating dashboard. The monitor remains read-only and never submits moves.
- Optionally record a verified completed Lichess game and run a cancellable fixed-depth Stockfish summary after terminal status only.
- Include earlier saved same-opening, same-color results in the automatic post-game report when matching history is available.
- Start and pause/resume manual game recordings using validated SAN moves, then save the completed game to the library.
- Search the saved library by player, opening, or ECO code.
- Open the Dashboard for verified connection, selected-game position/opening, saved Stockfish result, recording, AI setup, and database health status.
- Filter the library by result, date, player rating range, time control, and your color as White or Black; export or delete multiple selected games.
- Back up and restore the SQLite library with schema and integrity validation.
- Select an existing game library or move to a consistent backup copy; the chosen path persists across desktop and NVDA add-on launches.
- Replay saved games on a visual board with spoken square names, piece speech, move navigation, and direct keyboard analysis commands.
- Play local games against the bundled Stockfish subprocess; Shift+B plays Stockfish’s best move, and the original PGN is preserved when best moves are explored in replay.
- Configure one shared set of board shortcuts for replay, local play, opening lines, and live dashboards. Live Lichess boards stay read-only.
- Play downloaded Lichess UI sounds for moves, errors, completion, confirmation clicks, and board edges.
- Analyze a selected position with Stockfish and reopen saved candidate lines.
- Analyze every move in an imported game with Stockfish, compare the played position to the engine's best line, and review saved per-move results.
- Ask the AI coach about a selected position with verified FEN, game PGN, matching engine output, and database history when available.
- Configure NVIDIA-hosted chat by choosing the NVIDIA endpoint preset, entering a catalog model ID, and storing the API key in Windows Credential Manager; the NVIDIA-compatible request format is handled automatically.
- Stream AI coaching response text into an accessible response window when provider streaming is enabled.
- Review saved coaching conversations and historical win/draw/loss totals.
- Historical statistics include your saved engine-review classifications by opening and repeated own-move mistakes from identical positions; opponent mistakes are excluded.
- Historical statistics also summarize annotated remaining clock time from saved PGNs, estimating move time only for supported simple base-plus-increment controls; games without clock annotations provide no time-usage estimate.
- Search an opening explorer built from saved-game opening/ECO headers, grouped by your color and results.
- Save validated SAN prefixes from saved games as personal White or Black repertoire lines, then search, review, and delete them.
- Use the chess and database APIs without launching NVDA.
- NVDA add-on menu entry and remappable `NVDA+Shift+Alt+C` gesture open the keyboard-operable desktop window.
- Optional Microsoft UI Automation inspection captures a bounded, read-only snapshot of a user-selected open window.
- Explicit UI Automation game import can use an exposed Lichess URL, PGN, or a contiguous legal numbered move list; inferred player names and results are never added.
- Stockfish runs only when the user selects an executable and starts analysis.
- The NVDA test package can include an official portable Stockfish 19 Windows x86-64 universal engine, with its GPL license and exact source-release pointer; bundled engines are selected automatically.
- Whole-game review uses fixed-depth evaluation loss estimates; the user can configure thresholds and cancel between position evaluations.

The add-on manifest declares minimum NVDA 2024.1 and last-tested NVDA 2026.3.2. CI builds CPython 3.11 packages for 32- and 64-bit NVDA and CPython 3.13 packages for 64-bit NVDA. The CI runtime-test packages deliberately mark their manifest as untested; release packages carry the declared last-tested version.

## Install and configure

### Install the NVDA add-on

Download the `.nvda-addon` file from the GitHub release that matches NVDA's Python runtime and architecture:

- NVDA 2024.x–2025.x: CPython 3.11 (`cp311`), 32-bit or 64-bit.
- NVDA 2026.1–2026.3.2: CPython 3.13 (`cp313`), 64-bit.

In NVDA, open **NVDA menu → Tools → Manage add-ons → Install from external source**, choose the downloaded file, confirm, and restart NVDA. Open Chess Assistant with **NVDA+Shift+Alt+C** or **NVDA menu → Tools → Chess Assistant**. The add-on includes the Stockfish engine and starts it as a background subprocess when needed.

### Install the Chrome or Edge extension

1. Install and restart the NVDA add-on first.
2. Download the `NVDAChessBrowserExtension-<version>.zip` release asset and extract it to a permanent folder. The `manifest.json` file must be at the root of that folder.
3. In Chess Assistant choose **File → Install browser extension**, select Chrome or Edge, then select the extracted extension folder. The assistant installs and registers the Native Messaging host for the selected browser and opens its extension page.
4. On that page enable **Developer mode**, choose **Load unpacked**, and select the same extracted folder. Restart the browser after loading.
5. Open a Lichess analysis/study page or a chess page. Activate the extension from the browser toolbar and choose **Send selected chess page**. In Chess Assistant choose **File → Import browser chess page**, then select the queued page to import it.

The extension asks only for `activeTab`, `scripting`, and `nativeMessaging`. It reads page text only after you activate it; it does not watch tabs or interact with the game board. Lichess analysis/study pages use the official export. Other pages are accepted only when their visible text contains a valid PGN, a contiguous legal move list, or one unique FEN.

### First run: engine, AI, and Lichess

- **Stockfish:** The release add-on bundles Stockfish 19 and selects it automatically. Use **File → Set Stockfish executable** to select a different binary. **File → Stockfish analysis settings** configures fixed depth or time limit, threads, hash size, candidate count, and live update interval. **File → Game analysis thresholds** configures whole-game review depth and inaccuracy, mistake, and blunder thresholds. Press **F5** in the library to start a local game; choose your color and search depth at the start.
- **NVIDIA AI:** Choose **File → Configure AI coach**, press **Use NVIDIA hosted API endpoint**, enter a model ID from NVIDIA's API catalog, and enter your API key. Save the form; Windows stores the key in Credential Manager. Optional settings include temperature, maximum output tokens, timeout, coaching instructions, and streamed responses. Ask AI from a selected position and choose a prompt preset such as Coach, Super GM, move-by-move, or commentator.
- **Lichess:** Choose **File → Configure Lichess account** and enter your username. A token is optional for public game imports. Add `board:play` to read authenticated real-time positions in your own game, or `study:read` to monitor broadcast games. The assistant makes read requests only and never submits moves. Use **File → Import Lichess game by URL** for one game or broadcast, **Import Lichess game history** for account history, and **Monitor Lichess public game moves** for a live feed. In the monitor options choose the game URL/ID (or blank for one active game), announcement frequency, real-time positions, spectator Stockfish, completed-game recording, broadcast recording, and optional automatic post-game review. Own-game Stockfish advice is a separate File-menu switch and starts off.

### File menu options

The main window's **File** menu contains these workflows:

- **Game input and play:** Import PGN, import PGN from clipboard, start or resume manual recording, import a Lichess game by URL, install the browser extension, import a browser page, play Stockfish (**F5**), and import a game from a selected accessible window.
- **Lichess and live play:** Configure the account and token, import game history, start or stop monitoring, toggle spectator Stockfish, toggle own-game Stockfish advice, and toggle live announcements.
- **Engine and coaching:** Set the Stockfish executable, configure engine searches and whole-game thresholds, configure the AI provider/model/key/prompts, read AI coaching history, and cancel automatic post-game review.
- **Library:** Export selected PGNs, compare games, filter or clear filters, delete selected games, change the database location, back up or restore the library, and check or maintain the database.
- **Chess reference:** Open historical statistics, the opening explorer, or your saved opening repertoire.
- **Accessibility and speech:** Set position speech detail (full, summary, ranks, files, or threats), move speech style (SAN, spoken names, or both), speech/Braille output, startup view, English interface, live announcement preference, NVDA speech priority, and shared board shortcuts. **Inspect accessible window** provides a one-time snapshot of a selected window.
- **Status and diagnostics:** Open the dashboard or run diagnostics.

On all supported boards, use the arrow keys to explore squares and Enter on a source square then a legal destination to move. **File → Board keyboard shortcuts** or each board's **Keyboard shortcuts** button lists and configures shared actions. Defaults include **Shift+A/Shift+D** for previous/next position, **Ctrl+Home/Ctrl+End** for first/last, **A** analyze, **B** announce best move, **Shift+B** play Stockfish's best move on local/replay boards, **E** evaluation, **C** candidates, **P** position, **Q** AI coach, and **R** flip. Live Lichess boards remain read-only. See [keyboard shortcuts](docs/keyboard_shortcuts.md) for each board's complete key list.

**General settings** also select the startup view, default position speech detail, live announcement switch, and NVDA announcement priority (Normal, Next, or Now). **Speech and accessibility settings** independently select speech and Braille, either one, or silent status-only output. Chess move, error, completion, button, and board-edge sounds are packaged with the add-on.

## Development setup

Use Python 3.10 or newer for the standalone core. NVDA add-ons execute inside NVDA's bundled Python/wxPython runtime; the add-on and the desktop command should therefore be validated in the actual NVDA version before release.

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,desktop,security,ai]"
python -m pytest
```

For a headless/core install, `python -m pip install -e .` is enough. `wxPython`, `keyring`, `openai`, and `pywinauto` are optional extras (`desktop`, `security`, `ai`, and `uia`). Install `.[uia]` to enable one-time Windows accessibility inspection. The NVDA add-on builder supports `--include-ai`, `--include-uia`, and `--include-stockfish`; the bundled Stockfish source archive is pinned in `vendor/stockfish/README.md`. Use `--target-python cp311` for NVDA 2024.x–2025.x or `cp313` for NVDA 2026.1–2026.3.2, and specify the matching `--target-architecture` when bundling Python binary dependencies. Recheck the ABI matrix when a newer NVDA release changes its Python runtime. See [installation](docs/installation.md) for packaging and required runtime checks.

## Launch

```powershell
nvda-chess
```

The GUI uses standard wxPython controls. The saved-game board is operable with keyboard arrows and Enter; move replay and engine actions also have documented direct keys. Lichess downloads run in a background thread and are saved only after PGN validation.

## Security and data

- The local database defaults to `%APPDATA%\NVDAChessAssistant\games.sqlite3`.
- API credentials are not stored in the database. Credential-shaped setting keys are rejected; Windows uses Credential Manager directly, with optional keyring on other platforms.
- Lichess integration is read-only and validates the host and game ID before requesting the official [Lichess game export](https://lichess.org/api).
- AI coaching first validates the supplied FEN and does not claim Stockfish analysis unless engine output was supplied.
- Engine processes are launched directly through python-chess's UCI API; no shell command string is used.

## Project status

See [docs/user_manual.md](docs/user_manual.md), [docs/architecture.md](docs/architecture.md), [docs/installation.md](docs/installation.md), [docs/keyboard_shortcuts.md](docs/keyboard_shortcuts.md), [docs/troubleshooting.md](docs/troubleshooting.md), and [docs/roadmap.md](docs/roadmap.md). See [CONTRIBUTING.md](CONTRIBUTING.md) for development and release guidance, GitHub Actions build targets, issue templates, and compatibility policy.
