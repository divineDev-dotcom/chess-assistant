# Installation

## Portable Windows app

Download `ChessAssistant-<version>-windows-x64.zip` from the GitHub Release and extract the complete folder. Run `ChessAssistant.exe`; keep the `_internal` directory beside it. The package includes Python dependencies, Stockfish, offline Vosk English speech recognition, and the Piper English female voice. Voice models add roughly 150 MB to the download.

Settings and the default game library use the existing `%APPDATA%\NVDAChessAssistant` profile for compatibility. Existing databases are opened in place. Use **File → Change game library location** to select another database. Back up before manually moving a library.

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

- **Stockfish:** Bundled and selected automatically. Use **File → Set Stockfish executable** to choose another UCI engine.
- **AI:** Configure an OpenAI-compatible endpoint, model, and key in **File → Configure AI coach**. Windows Credential Manager stores the key. NVIDIA hosted endpoints are supported.
- **Speech:** Under **File → Speech and accessibility settings**, keep Piper English female (offline) selected. When NVDA is running, announcements use NVDA's configured voice. Piper speaks locally when NVDA is not available.
- **Voice moves:** Hold Ctrl+Alt+Shift+V, say a move such as “e two to e four,” and release. This works in local Stockfish games only.
- **Live AI commentary:** Toggle **File → AI commentary for every live move** or Ctrl+Alt+Shift+J. It is off by default and sends local Stockfish or monitored Lichess move/FEN/PGN context to the configured AI provider.
- **Lichess:** Configure a username and optional token in **File → Configure Lichess account**. Direct imports support games, study chapters, and broadcasts. Authenticated own-game live positions need a token with appropriate scopes.

Lichess traffic uses direct official API endpoints. The app has no browser extension, native messaging host, or browser page handoff.
