# Installation

## Portable Windows app

Download one of the three Windows x64 ZIPs from the [latest GitHub Release](https://github.com/divineDev-dotcom/chess-assistant/releases/latest), then extract the complete folder and run `ChessAssistant.exe`. Keep `_internal` beside the executable. The packages differ only in bundled chess engines:

| Release ZIP suffix | Bundled engines | Use this when |
| --- | --- | --- |
| `full` | Stockfish and Maia-3 | You want the complete offline engine set. |
| `without-maia` | Stockfish | You want local Stockfish without Maia-3. |
| `without-maia-stockfish` | None | You plan to connect a remote cloud engine or install your own UCI engine. |

All variants include the Windows app, offline Vosk English speech recognition, Piper HFC Female English (United States) medium voice, and the same documentation. Maia weights are downloaded on first use in the variants that include Maia-3. A custom `HF_HOME` environment variable is respected. The voice model is licensed CC BY-NC-SA 4.0 for non-commercial use; its model card and attribution notice are included in `Documentation` and `_internal/VoiceModels`.

## Connect a cloud engine

Chess Assistant connects to engines registered through Lichess's external-engine API. The engine provider itself must already be registered and running. Create a Lichess API token with the `engine:read` scope, save it in **Settings → Lichess & live**, then open **Settings → Engine & analysis**, choose **Refresh cloud engines**, select one, and choose **Test and connect cloud engine**. The app runs a short analysis request and stores the returned client secret in Windows Credential Manager after a successful response. Select **Lichess registered cloud engine** as the analysis source and save the tab. Your local UCI path remains configured and can be selected again at any time. Lichess documents this external-engine interface as alpha and subject to change.

The default data directory is `%APPDATA%\ChessAssistant`. If the existing `%APPDATA%\NVDAChessAssistant` profile contains its old database or `application.json`, the app continues using it in place. This preserves existing games, settings, and custom library paths without copying or deleting your files. New installations use the new directory. Set `CHESS_ASSISTANT_DB_PATH` to choose a library path directly, or use **Library → Change game library location**. The previous `NVDA_CHESS_DB_PATH` environment variable remains supported.

The player-alias and saved-search tables are additive and keep the schema-14 compatibility marker so older app versions can ignore them. If an earlier development build already marked your library schema 15, open it once with this compatibility update; it verifies those tables and safely restores the schema-14 marker without deleting their data. You can then open the same library with older schema-14 clients.

## Development install

Install Python 3.11 on Windows, then run:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,standalone]"
chess-assistant
```

Build on Windows because wxPython and the GUI runtime are platform-specific. Build the `full` variant after `pwsh -File tools/build_maia3_uci.ps1`; build the other variants directly. Each writes a ZIP into its selected output directory:

```powershell
pwsh -File tools/build_maia3_uci.ps1
python tools/build_standalone.py --variant full --output-dir dist/full
python tools/build_standalone.py --variant without-maia --output-dir dist/without-maia
python tools/build_standalone.py --variant without-maia-stockfish --output-dir dist/without-maia-stockfish
```

The Maia build uses CPU-only PyTorch in its isolated `build/maia3/venv` environment, freezes the pinned official UCI source, and does not download model weights. Voice assets are verified and included in all variants.

## Configure services

- **Analysis engine:** The portable build bundles Stockfish. Use **Settings → Settings center → Engine & analysis tab** to choose any compatible UCI executable. Select **Play and Analyze → Test configured UCI engine** to verify its handshake and discover its options. **Settings → Settings center → Engine & analysis tab** controls search resources and engine-specific UCI values. F5 opens the local-game setup; the engine runs as a hidden child process.
- **AI:** Configure an OpenAI-compatible Chat Completions base URL, model, and key in **Settings → Settings center → AI coach tab**. Leave the base URL blank to use the SDK default. Choose Coach, Super GM, Move-by-move, or Commentator response style and add custom instructions in this settings window. These settings shape live commentary and saved-game review. Windows Credential Manager stores the key.
- **Speech:** Under **Settings → Settings center → General & access tab → Speech and accessibility**, keep speech enabled and choose Piper, NVDA, or the Windows system default (SAPI) for app interface, board, and action announcements. Fresh installs default to bundled Piper HFC Female English (United States), medium. AI commentary always uses Piper. App speech runs on a background worker. Native control-focus speech remains under your screen reader's voice settings.

Open **Chess intelligence** to use the bundled Maia-3 executable for human-move predictions or Maia-style play. The 5M checkpoint is the CPU-first choice. The engine handshake works offline without loading a checkpoint; the first prediction downloads and caches the weights. See the [on-device ML guide](on_device_ml.md) for details and prediction limits. Maia's AGPL-3.0 license and pinned source attribution are in the portable package's `Documentation` folder.
- **Voice moves:** On any editable board, hold Shift+V until the Listening cue, say a move such as “e two to e four” or “knight from b one to c three,” then release to parse and play it. You can also say “short castle” or “long castle.” Ctrl+Alt+Shift+V remains available as the configurable global shortcut. Speech recognition is offline and does not submit moves online.
- **AI commentary:** Toggle **Live Games → AI commentary for local and spectator live moves** or Ctrl+Alt+Shift+J for local Stockfish games and verified spectator Lichess feeds or broadcasts. In a saved-game replay, press Shift+C or enable **AI commentary while reviewing** to hear commentary for selected moves. Requests include the move's FEN, PGN history, selected AI response style, custom instructions, and Stockfish analysis for that same position when available. Stockfish analyzes positions automatically during saved-game review and local play.
- **Lichess:** Configure a username and optional token in **Settings → Settings center → Lichess & live tab**. Direct imports support games, study chapters, and broadcasts. The token owner and configured username are checked to identify your active games. Those games are saved for post-game review; live engine and AI move advice is reserved for verified spectator games and broadcasts.

Lichess traffic uses direct official API endpoints. The app has no browser extension, native messaging host, or browser page handoff.
