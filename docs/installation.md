# Installation

## Portable Windows app

Download `ChessAssistant-<version>-windows-x64.zip` from the [latest GitHub Release](https://github.com/divineDev-dotcom/chess-assistant/releases/latest) and extract the complete folder. Run `ChessAssistant.exe`; keep the `_internal` directory beside it. The portable package targets 64-bit Windows 10 and 11 and includes Python dependencies, Stockfish, offline Vosk English speech recognition, and the Piper HFC Female English (United States) medium voice. The Piper model is about 63 MB. A `Documentation` folder contains the manual, shortcut guide, installation instructions, and third-party notices. The voice model is licensed CC BY-NC-SA 4.0 for non-commercial use; its model card and attribution notice are included in both `Documentation` and `_internal/VoiceModels`.

The default data directory is `%APPDATA%\ChessAssistant`. If the existing `%APPDATA%\NVDAChessAssistant` profile contains its old database or `application.json`, the app continues using it in place. This preserves existing games, settings, and custom library paths without copying or deleting your files. New installations use the new directory. Set `CHESS_ASSISTANT_DB_PATH` to choose a library path directly, or use **File → Change game library location**. The previous `NVDA_CHESS_DB_PATH` environment variable remains supported.

## Development install

Install Python 3.11 on Windows, then run:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,standalone]"
chess-assistant
```

Build the portable package with `python tools/build_standalone.py`. It verifies the pinned Stockfish archive checksum and includes the official binary, GPL license, authors, and source pointer. Build on Windows because wxPython and the GUI runtime are platform-specific.

## Configure services

- **Stockfish:** Bundled and selected automatically. Use **File → Set Stockfish executable** to choose another UCI engine. F5 opens the game setup, where you can turn on a clock and choose starting minutes and increment; the live board has a clock enable/disable control.
- **AI:** Configure an OpenAI-compatible Chat Completions base URL, model, and key in **File → Configure AI coach**. Leave the base URL blank to use the SDK default. Choose Coach, Super GM, Move-by-move, or Commentator response style and add custom instructions in this settings window. These settings shape live commentary and saved-game review. Windows Credential Manager stores the key.
- **Speech:** Under **File → Speech and accessibility settings**, keep speech enabled. Chess move and interface announcements use NVDA's configured voice while NVDA runs; AI commentary uses bundled Piper HFC Female English (United States) medium speech.
- **Voice moves:** Hold Ctrl+Alt+Shift+V, say a move such as “e two to e four,” and release. Or use the accessible Start/Stop voice move button on a local Stockfish board. Voice input works in local games only.
- **AI commentary:** Toggle **File → AI commentary for every live move** or Ctrl+Alt+Shift+J for local Stockfish and monitored Lichess games. In a saved-game replay, press Shift+C or enable **AI commentary while reviewing** to hear commentary for selected moves. Requests include the move's FEN, PGN history, selected AI response style, custom instructions, and Stockfish analysis for that same position when available. Stockfish analyzes positions automatically during saved-game review and local play.
- **Lichess:** Configure a username and optional token in **File → Configure Lichess account**. Direct imports support games, study chapters, and broadcasts. Authenticated own-game live positions need a token with appropriate scopes.

Lichess traffic uses direct official API endpoints. The app has no browser extension, native messaging host, or browser page handoff.
