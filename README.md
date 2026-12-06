# Chess Assistant

Chess Assistant is a keyboard-first Windows desktop app for accessible chess study, local Stockfish play, game recording, Lichess import/live feeds, and AI coaching. Standard Windows controls expose the interface through accessibility APIs. Chess move and interface announcements use NVDA's configured voice when NVDA is running; AI move commentary is spoken with the bundled Piper HFC Female English (United States) voice.

## Features

- Accessible chessboards with arrow-key navigation, Enter-to-move, spoken squares/pieces/moves, and configurable shortcuts.
- Local Stockfish play, automatic position analysis while reviewing games and progressing through local games, candidate lines, and move evaluations.
- Direct Lichess API imports for games, studies, broadcasts, and authorized game history/live feeds.
- Optional live analysis for spectator games and a separate opt-in for your own games.
- SQLite library with bulk PGN import, search, filters, backups, opening explorer, repertoire, and statistics.
- Opening repertoire statistics inferred from your actual saved game moves, even when PGN opening tags are missing.
- Detailed selected-game reports combining fixed-depth Stockfish evidence with AI coaching, plus PDF export.
- OpenAI-compatible coaching, NVIDIA endpoints, selectable Coach/Super GM/Move-by-move/Commentator presets, and custom instructions.
- Configurable Windows-wide shortcuts while the app is running.
- Push-to-talk legal move input on the local Stockfish board, using offline English speech recognition. Hold Ctrl+Alt+Shift+V or use the accessible Start/Stop voice move button.
- Optional Stockfish game clocks with configurable starting time and increment; toggle the clock during a game.
- Bundled offline Piper HFC Female English (United States) medium speech, plus optional AI commentary for local Stockfish games, Lichess live streams, and saved-game review.

## Install

Download `ChessAssistant-<version>-windows-x64.zip` from Releases, extract the complete folder, then run `ChessAssistant.exe`. The portable build includes Python dependencies, Stockfish, Piper speech, and Vosk speech recognition. Do not separate the executable from its `_internal` directory. The Piper HFC Female medium voice model is about 63 MB; the complete package is larger because it also includes the app and offline recognition model. This voice model is licensed CC BY-NC-SA 4.0 and is restricted to non-commercial use; its model card and attribution are included in `VoiceModels`.

Settings and the default game library use the existing `%APPDATA%\NVDAChessAssistant` profile so current libraries and credentials remain available. Use **File → Change game library location** to select another database.

## First run

- **Stockfish:** The app selects its bundled engine automatically. Configure searches in **File → Stockfish analysis settings** and start a local game with **F5**. The start screen lets you set a per-side clock and increment, or leave clocks off; the game board also has a clock toggle.
- **AI:** In **File → Configure AI coach**, choose NVIDIA or another OpenAI-compatible endpoint, enter the model ID and API key, then select a prompt preset. Windows Credential Manager stores the key.
- **Lichess:** Configure a username and optional API token under **File → Configure Lichess account**. Import a game, study chapter, or broadcast with **File → Import Lichess game by URL**. Authenticated own-game positions require the appropriate Lichess scopes.

Lichess integration uses official API endpoints directly. There is no browser extension, native messaging, browser page import, or browser monitor.

## Keyboard use

Use arrows to explore a board and Enter on a source square followed by Enter on a legal destination to move. Shift+A/Shift+D navigate positions, Ctrl+Home/Ctrl+End jump to the ends, Shift+L speaks the last move, A analyzes, B announces the best move, Shift+B plays Stockfish's move where allowed, E announces evaluation, C candidates, P position, Q AI coach, and R flips the board. **File → Board keyboard shortcuts** lists and changes board bindings.

Set global shortcuts in **File → Windows global shortcuts**. Defaults use Ctrl+Alt+Shift with C (focus app), A (analyze), M (best move), E (evaluation), P (position), O (opening), G (status), Q (coach), H (history), V (hold-to-talk move), and J (toggle live AI commentary). Voice moves operate only in local Stockfish games. AI commentary is off by default and sends each enabled move's exact FEN, PGN history, selected response style, custom instructions, and matching Stockfish analysis when available. See [keyboard shortcuts](docs/keyboard_shortcuts.md).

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

- Local games/settings are stored under `%APPDATA%\NVDAChessAssistant` for profile compatibility.
- API credentials stay outside the database in Windows Credential Manager.
- Lichess features use read endpoints and never submit moves.
- Stockfish runs as a hidden child process. Bundled engine licensing and source notices are shipped with the package.
- The bundled Piper HFC Female English (United States) medium voice and its model card/attribution ship in `VoiceModels`. The voice asset is CC BY-NC-SA 4.0 and is restricted to non-commercial use; this is separate from the app's GPL-3.0-or-later code license. The Piper engine is GPL-3.0-or-later. Vosk model/license notices are included with the offline speech model.
- NV Access's x64 NVDA Controller Client is bundled under LGPL-2.1, with its license and upstream source information in the app's `Accessibility` folder.
