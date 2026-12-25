<p align="center">
  <img src="docs/assets/chess-assistant-banner.svg" alt="Chess Assistant — accessible chess study, analysis, and play" width="900">
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: GPL-3.0-or-later" src="https://img.shields.io/badge/license-GPL--3.0--or--later-4969a8"></a>
  <a href="https://github.com/divineDev-dotcom/chess-assistant/actions/workflows/ci.yml"><img alt="CI and Windows build" src="https://github.com/divineDev-dotcom/chess-assistant/actions/workflows/ci.yml/badge.svg?branch=master"></a>
  <img alt="Windows 10 and 11, 64-bit" src="https://img.shields.io/badge/platform-Windows%2010%20%7C%2011%20x64-4969a8">
  <img alt="Python 3.11 or newer" src="https://img.shields.io/badge/Python-3.11%2B-4969a8">
</p>

**Chess Assistant** is a keyboard-first chess desktop application for Windows. It brings accessible chessboards, Stockfish analysis and play, a searchable PGN library, direct Lichess integration, and optional AI coaching into one screen-reader-friendly app.

Visit the [Chess Assistant website](https://chesssk.site/) for the latest downloads, project overview, complete user guide, and changelog.

Chess Assistant is designed for blind and low-vision players. Chess squares and standard controls expose accessible names and roles through Windows accessibility APIs. Choose Piper (the fresh-install default), NVDA's configured voice, or the Windows system SAPI voice for app interface, board, and action announcements. AI commentary always uses the bundled Piper voice.

## Get the app

Download the latest [Windows x64 release](https://github.com/divineDev-dotcom/chess-assistant/releases/latest). Each release offers three portable ZIPs: `full` includes Stockfish and Maia-3, `without-maia` includes Stockfish, and `without-maia-stockfish` includes neither engine. Extract the **entire** ZIP folder and run `ChessAssistant.exe`; keep `_internal` beside the executable. Every ZIP includes the `Documentation` folder and the same app features; Maia and Stockfish features require the corresponding engine package or a configured alternative. The engine source can be switched in Settings. No separate Python installation is required.

To connect a remote chess engine, register and start an external engine provider with Lichess, then save a Lichess API token with the `engine:read` scope under **Settings → Lichess & live**. Under **Settings → Engine & analysis**, refresh the registered cloud engine list, connect the engine, and select it as the analysis source. Its client credential is stored in Windows Credential Manager. The locally configured UCI executable remains available as another selectable source.

The application targets 64-bit Windows 10 and 11. It is not currently packaged for macOS or Linux.

## What you can do

| Area | Features |
| --- | --- |
| **Play and study** | Navigate a real chessboard with arrow keys, hear squares and pieces, make legal moves, explore saved-game variations, annotate PGN moves with comments/arrows/square marks, and play against bundled Stockfish. Open the shared position board editor from the library, dashboard, or Ctrl+K to load a legal FEN and use the same engine, coach, Maia, commentary, and shortcut controls. |
| **Analysis and local ML** | Configure review depth and loss thresholds; compare opening, middlegame, and endgame loss-based accuracy; follow estimated win/draw/loss chances and candidate moves live; inspect critical positions, missed chances, bundled CPU Maia-3 predictions, personalized player bots, review-derived study recommendations, opponent preparation, and mistake-pattern reports. |
| **Lichess** | Import games, studies, and broadcasts; browse authorized game history; and monitor supported live feeds. Online boards are read-only: the app does not submit moves. |
| **Library** | Store games in indexed SQLite, import large PGNs, use FTS5 prefix search when available, search positions and move motifs, explore local continuation trees, build player dossiers with explicit name aliases, save reusable library searches, page through results, compare players and games, filter, deduplicate, organize collections, and export PGNs. SQLite builds without FTS5 use the built-in text-search fallback. |
| **Opening preparation** | Maintain White and Black repertoires, add validated lines from a game or SAN, save preparation notes, review imported opponent tendencies, train a local player-style bot from at least 50 imported games, inspect its learned tendencies, and rehearse lines on the accessible board. |
| **Training** | Practice review-based exercises and proof games that reconstruct a position from the standard starting board. Inspect a read-only target board, try legal move orders, and track attempts and success over time. |
| **Study resources** | Fetch and save Lichess puzzles with staged hints, compare a legal position with the Lichess Masters Explorer and your local library, read EPUB/text/HTML/PGN books, parse legal SAN and figurine lines, review PGN branches, practice a line as either color, open validated positions, and bookmark them. |
| **Learn chess** | Follow 31 detailed lessons covering board coordinates, rules, opening main lines, middlegame plans, tactics, and endgames. Retry accessible board challenges and save lesson progress locally; finishing a lecture unlocks the next in its subject. |
| **Tournament desk** | Create events, plan rounds and opponents, import CSV/XLSX pairing exports (including Chess-Results Excel exports), safely link unique imported games by player/opponent/date/color/result, track review status, open linked game reviews, and prepare from saved opponent games. |
| **Personal coaching** | Save position-linked notes and measurable improvement goals, compare reviewed-game progress, choose response style and detail, and set custom instructions. |
| **Speech** | Choose Piper (default), NVDA, or Windows SAPI for app interface, board, and action announcements. AI commentary always uses Piper HFC Female English (US); local push-to-talk moves use offline speech recognition. |

## First launch

1. Extract the release ZIP and start `ChessAssistant.exe`.
2. Press **F5** to configure and start a local Stockfish game, or import a game from the **File** menu.
3. From the main window, press **Ctrl+K** to search and run a command by name; each result includes its menu location.
4. Use the arrow keys to explore the board. Press **Enter** on a source square, then on a legal destination square to move.
5. To enable AI features, open **Settings → Settings center → AI coach tab** and enter an OpenAI-compatible Chat Completions base URL (or leave it blank for the SDK default), model name, and API key. The key is kept in Windows Credential Manager.
6. Review [installation](docs/installation.md), the [user manual](docs/user_manual.md), and [keyboard shortcuts](docs/keyboard_shortcuts.md) for the complete guide.

### Common board keys

| Key | Action |
| --- | --- |
| Arrow keys, **Enter** | Explore squares; select a piece and then a legal destination |
| **Shift+A / Shift+D** | Previous / next position |
| **A / B / C / E** | Analyze / best move / candidate moves / evaluation |
| **Shift+B** | Play the engine's best move where the board allows it |
| **P / Q / R** | Announce position / ask the coach / flip the board |
| **Shift+L / Shift+C** | Speak the last move / toggle commentary during review |
| **Ctrl+K** | Find and run an app command from the main window or a board |
| **Escape** | Close the board and return to the previous view |

Use **Settings → Settings center → General & access tab → Chessboard keyboard shortcuts** to review or customize board bindings. The [keyboard guide](docs/keyboard_shortcuts.md) covers global shortcuts too.

Open **Study and Train → Study tools** (Ctrl+Shift+L) for puzzles, Masters Explorer, chess books, and position bookmarks. A fetched puzzle is saved as a Tactics exercise in **Study and Train → Training workspace**. Book support extracts EPUB text and image alt text, UTF-8 text/HTML, PGN variations/comments, legal move-numbered SAN/figurine lines, and valid FEN positions. Review a parsed line's branches or practice the line directly on the accessible board. It does not OCR scanned page images; diagrams without FEN or accessible image descriptions need a manually checked position.

The main workspace presents library and study counts in an at-a-glance dashboard, including completed chess lessons. The library home scrolls vertically on compact displays, and **Ctrl+K** can find every workspace action without requiring a long Tab sequence. Its **Recommended next step** updates in the background as the library changes and offers one direct follow-up. **Workspace dashboard** shows up to three next steps from those counts: import a library, review a game, generate exercises from saved reviews, or build a repertoire from a game. Choosing review-derived training opens the workspace and starts generation automatically. Dashboard count cards also have direct actions for the related games, player comparisons, reviews, repertoire, training, events, and lessons; unavailable comparisons and empty review lists say why. Dashboard recommendations and metric actions are available in Ctrl+K. Choose **Teach me** to open the guided course. Choose **Chess intelligence** for local move prediction, automatically updated player models, progress trends, player-specific study recommendations, opponent preparation, and reviewed mistake patterns. See the [on-device ML guide](docs/on_device_ml.md) and [Professional workflows guide](docs/professional_workflows.md) for the full workflows.

## Your games and privacy

The default data directory is `%APPDATA%\ChessAssistant`. On first launch, if the previous `%APPDATA%\NVDAChessAssistant` profile contains a database or configuration file, Chess Assistant continues using that profile so existing games, settings, and saved API/Lichess credentials remain available. Set `CHESS_ASSISTANT_DB_PATH` to override the game-library path; the legacy `NVDA_CHESS_DB_PATH` override is still recognized. You can also choose another library in **Library → Change game library location**.

Local chess analysis runs on your computer. Lichess integration uses its API directly and does not send moves. Live AI commentary is off by default; when enabled, the selected position, game history, and available Stockfish analysis are sent to the configured OpenAI-compatible API. Review the provider's privacy terms and usage charges before enabling it. API keys are stored in Windows Credential Manager, not in the game database.

## Build from source

Use 64-bit Python 3.11 or newer on Windows:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,standalone]"
chess-assistant
```

Build the CPU-only Maia UCI executable and portable ZIP on Windows with:

```powershell
pwsh -File tools/build_maia3_uci.ps1
python tools/build_standalone.py --variant full
python tools/build_standalone.py --variant without-maia
python tools/build_standalone.py --variant without-maia-stockfish
```

The Maia build uses the pinned official source under `vendor/maia3` and CPU-only PyTorch. Its model checkpoint downloads when Maia is used. CI runs the source checks and creates a Windows build artifact. Push a version tag matching `pyproject.toml` to build the portable ZIP and create a GitHub Release automatically. See [Contributing](CONTRIBUTING.md) before opening a pull request.

## Project documentation

- [Installation and setup](docs/installation.md)
- [User manual](docs/user_manual.md)
- [Professional workflows](docs/professional_workflows.md)
- [Feature map and connected workflows](docs/feature_map.md)
- [On-device chess intelligence and ML](docs/on_device_ml.md)
- [Keyboard shortcuts](docs/keyboard_shortcuts.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Architecture](docs/architecture.md)
- [Reliability audit](docs/reliability_audit.md)
- [Project status and roadmap](docs/roadmap.md)
- [Contributing](CONTRIBUTING.md)
- [Security reporting](SECURITY.md)
- [Changelog](CHANGELOG.md)

## Licensing

The application is licensed under [GPL-3.0-or-later](LICENSE). The bundled HFC Female Piper voice model has its own **CC BY-NC-SA 4.0** license and is restricted to non-commercial use; its model card and attribution ship with the app. Stockfish, speech-recognition data, accessibility libraries, and sound assets retain their own licenses and notices in the release package.
