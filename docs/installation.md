# Installation

## Portable Windows app

Download `ChessAssistant-<version>-windows-x64.zip` from the [latest GitHub Release](https://github.com/divineDev-dotcom/chess-assistant/releases/latest) and extract the complete folder. Run `ChessAssistant.exe`; keep the `_internal` directory beside it. The portable package targets 64-bit Windows 10 and 11 and includes Python dependencies, Stockfish, Maia-3's CPU UCI executable, offline Vosk English speech recognition, and the Piper HFC Female English (United States) medium voice. Maia downloads model weights on first use to `%APPDATA%\ChessAssistant\model-cache` (or the existing NVDA profile folder when that profile is selected). A custom `HF_HOME` environment variable is respected. The Piper model is about 63 MB. A `Documentation` folder contains the manual, shortcut guide, installation instructions, and third-party notices. The voice model is licensed CC BY-NC-SA 4.0 for non-commercial use; its model card and attribution notice are included in both `Documentation` and `_internal/VoiceModels`.

The default data directory is `%APPDATA%\ChessAssistant`. If the existing `%APPDATA%\NVDAChessAssistant` profile contains its old database or `application.json`, the app continues using it in place. This preserves existing games, settings, and custom library paths without copying or deleting your files. New installations use the new directory. Set `CHESS_ASSISTANT_DB_PATH` to choose a library path directly, or use **Library → Change game library location**. The previous `NVDA_CHESS_DB_PATH` environment variable remains supported.

## Development install

Install Python 3.11 on Windows, then run:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,standalone]"
chess-assistant
```

Build the Maia-3 CPU UCI executable first with `pwsh -File tools/build_maia3_uci.ps1`, then create the portable package with `python tools/build_standalone.py`. The Maia step installs CPU-only PyTorch in its isolated `build/maia3/venv` environment and freezes the pinned official UCI source into an engine executable. It does not download Maia's model weights; the selected model is cached when Maia is first used. The app build verifies and packages the Maia engine and license, Stockfish, and voice assets. Build on Windows because wxPython and the GUI runtime are platform-specific.

## Configure services

- **Analysis engine:** The portable build bundles Stockfish. Use **Settings → Settings center → Engine & analysis tab** to choose any compatible UCI executable. Select **Play and Analyze → Test configured UCI engine** to verify its handshake and discover its options. **Settings → Settings center → Engine & analysis tab** controls search resources and engine-specific UCI values. F5 opens the local-game setup; the engine runs as a hidden child process.
- **AI:** Configure an OpenAI-compatible Chat Completions base URL, model, and key in **Settings → Settings center → AI coach tab**. Leave the base URL blank to use the SDK default. Choose Coach, Super GM, Move-by-move, or Commentator response style and add custom instructions in this settings window. These settings shape live commentary and saved-game review. Windows Credential Manager stores the key.
- **Speech:** Under **Settings → Settings center → General & access tab**, keep speech enabled. Chess move and interface announcements use NVDA's configured voice while NVDA runs; AI commentary uses bundled Piper HFC Female English (United States) medium speech.

Open **Chess intelligence** to use the bundled Maia-3 executable for human-move predictions or Maia-style play. The 5M checkpoint is the CPU-first choice. The engine handshake works offline without loading a checkpoint; the first prediction downloads and caches the weights. See the [on-device ML guide](on_device_ml.md) for details and prediction limits. Maia's AGPL-3.0 license and pinned source attribution are in the portable package's `Documentation` folder.
- **Voice moves:** Hold Ctrl+Alt+Shift+V, say a move such as “e two to e four,” and release. Or use the accessible Start/Stop voice move button on a local Stockfish board. Voice input works in local games only.
- **AI commentary:** Toggle **Live Games → AI commentary for every live move** or Ctrl+Alt+Shift+J for local Stockfish and monitored Lichess games. In a saved-game replay, press Shift+C or enable **AI commentary while reviewing** to hear commentary for selected moves. Requests include the move's FEN, PGN history, selected AI response style, custom instructions, and Stockfish analysis for that same position when available. Stockfish analyzes positions automatically during saved-game review and local play.
- **Lichess:** Configure a username and optional token in **Settings → Settings center → Lichess & live tab**. Direct imports support games, study chapters, and broadcasts. Authenticated own-game live positions need a token with appropriate scopes.

Lichess traffic uses direct official API endpoints. The app has no browser extension, native messaging host, or browser page handoff.
