# Contributing

Thanks for helping improve Chess Assistant. Keep changes keyboard-operable, screen-reader accessible, responsive, and safe for user chess data.

## Development

1. Install Python 3.11 on Windows and create a virtual environment.
2. Install `python -m pip install -e ".[dev,standalone]"`.
3. Run `python -m pytest` and `python -m ruff check --select F src tests` before submitting.
4. Build the Maia-3 UCI executable with `pwsh -File tools/build_maia3_uci.ps1`, then build the portable app with `python tools/build_standalone.py`.

Do not commit API keys, Lichess tokens, game data, engine binaries, voice model binaries, or local databases. The Windows build downloads pinned Piper HFC Female and Vosk voice assets into an ignored cache and includes their model cards and license notices. The HFC Female voice is CC BY-NC-SA 4.0 for non-commercial use; keep its attribution intact. Record sources and licenses for bundled assets. Preserve the Stockfish checksum and GPL notices. The Maia-3 UCI executable is built from the pinned AGPL-3.0 source in `vendor/maia3`; retain its source, license, and attribution notices.

## Pull requests

- Describe user-visible behavior and accessibility impact.
- Update help and shortcut documentation with interface changes.
- Keep engine, networking, import, and AI work off the wx UI thread.
- Add focused coverage for changed behavior; CI runs the source suite and portable build.
- Use semantic versions in `pyproject.toml`, `src/chess_assistant/__init__.py`, and matching release tags, for example `v0.4.5`.
- Add user-visible changes to `CHANGELOG.md` under **Unreleased**.

## Releases

1. Update the semantic project version in `pyproject.toml` and `src/chess_assistant/__init__.py`; add release notes to `CHANGELOG.md`.
2. Confirm CI passes and the Windows x64 portable build succeeds.
3. Push a matching `vMAJOR.MINOR.PATCH` tag. The release workflow builds the Windows app and creates the GitHub Release automatically.
4. Confirm the release includes `ChessAssistant-<version>-windows-x64.zip`.

The canonical repository is [divineDev-dotcom/chess-assistant](https://github.com/divineDev-dotcom/chess-assistant). Open bugs in [Issues](https://github.com/divineDev-dotcom/chess-assistant/issues) and download releases from [Releases](https://github.com/divineDev-dotcom/chess-assistant/releases).

## Repository naming and data compatibility

The public project name is **Chess Assistant** and the Python distribution name is `chess-assistant`. User-visible names, package metadata, and release files should use this spelling consistently. Existing `%APPDATA%/NVDAChessAssistant` data and credentials are retained for compatibility; new profiles use `%APPDATA%/ChessAssistant`.
