# Chess Assistant

Chess Assistant is a keyboard-first Windows desktop app for accessible chess study, local Stockfish play, game recording, Lichess import/live feeds, and AI coaching. It runs independently of NVDA. Standard Windows controls expose the interface through MSAA/UI Automation, Windows global hotkeys provide direct actions, and Windows speech handles announcements.

## Features

- Accessible chessboards with arrow-key navigation, Enter-to-move, spoken squares/pieces/moves, and configurable shortcuts.
- Local Stockfish play, background analysis, candidate lines, game review, and live position evaluation.
- Direct Lichess API imports for games, studies, broadcasts, and authorized game history/live feeds.
- Optional live analysis for spectator games and a separate opt-in for your own games.
- SQLite library with bulk PGN import, search, filters, backups, opening explorer, repertoire, and statistics.
- OpenAI-compatible coaching, NVIDIA endpoints, and prompt presets.
- Configurable Windows-wide shortcuts while the app is running.

## Install

Download `ChessAssistant-<version>-windows-x64.zip` from Releases, extract the complete folder, then run `ChessAssistant.exe`. The portable build includes Python dependencies and Stockfish. Do not separate the executable from its `_internal` directory.

Settings and the default game library remain in `%APPDATA%\NVDAChessAssistant` to preserve earlier add-on libraries and credentials. Use **File → Change game library location** to select another database.

## First run

- **Stockfish:** The app selects its bundled engine automatically. Configure searches in **File → Stockfish analysis settings** and start a local game with **F5**.
- **AI:** In **File → Configure AI coach**, choose NVIDIA or another OpenAI-compatible endpoint, enter the model ID and API key, then select a prompt preset. Windows Credential Manager stores the key.
- **Lichess:** Configure a username and optional API token under **File → Configure Lichess account**. Import a game, study chapter, or broadcast with **File → Import Lichess game by URL**. Authenticated own-game positions require the appropriate Lichess scopes.

Lichess integration uses official API endpoints directly. There is no browser extension, native messaging, browser page import, or browser monitor.

## Keyboard use

Use arrows to explore a board and Enter on a source square followed by Enter on a legal destination to move. Shift+A/Shift+D navigate positions, Ctrl+Home/Ctrl+End jump to the ends, A analyzes, B announces the best move, Shift+B plays Stockfish's move where allowed, E announces evaluation, C candidates, P position, Q AI coach, and R flips the board. **File → Board keyboard shortcuts** lists and changes board bindings.

Set global shortcuts in **File → Windows global shortcuts**. Defaults use Ctrl+Alt+Shift with C (focus app), A (analyze), M (best move), E (evaluation), P (position), O (opening), G (status), Q (coach), and H (history). They work while the app is running and can be cleared individually. See [keyboard shortcuts](docs/keyboard_shortcuts.md).

## Development

Requires Python 3.11 on Windows:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,standalone]"
chess-assistant
```

Build the portable folder with `python tools/build_standalone.py`. See [installation](docs/installation.md), [user manual](docs/user_manual.md), [architecture](docs/architecture.md), and [contributing](CONTRIBUTING.md). CI runs the source suite and standalone build; release workflows attach the Windows ZIP.

## Data and safety

- Local games/settings are stored under `%APPDATA%\NVDAChessAssistant`.
- API credentials stay outside the database in Windows Credential Manager.
- Lichess features use read endpoints and never submit moves.
- Stockfish runs as a hidden child process. Bundled engine licensing and source notices are shipped with the package.
