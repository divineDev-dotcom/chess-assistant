# Troubleshooting

## Open a diagnostic report

In the desktop window, choose **File → Run diagnostics**. The selectable report includes Python and optional-package versions, whether NVDA and wxPython are detected, the SQLite schema and quick-check result, saved-game count, and whether a configured Stockfish executable exists. It does not include API keys or authentication tokens. Review the report before sharing it because it includes your operating-system version and local game-library health.

## The desktop command does not start

- Confirm that Python 3.10 or newer is active and that the project was installed in that same environment with `python -m pip install -e ".[desktop]"`.
- If Python reports that wxPython is missing, install the desktop extra for the Python version in use.
- Start from a terminal with `nvda-chess` to read startup errors.

## The NVDA menu item does not appear

- Install the `.nvda-addon` through NVDA's Add-on Store or Add-on Manager, then restart NVDA.
- Runtime-test archives deliberately identify themselves as untested (`0.0.0`). Release archives use the manifest's recorded tested version, currently NVDA 2026.3.2, unless `NVDA_CHESS_TESTED_VERSION` overrides it.
- Confirm the add-on is enabled in NVDA's Add-on Manager. Use **NVDA menu → Tools → Chess Assistant**.
- Check NVDA's log viewer for an add-on load error. Optional AI and UI Automation dependencies are only present when the archive is built with `--include-ai` and/or `--include-uia`, targeting the matching NVDA Python ABI and architecture.

## Chess Assistant does not open and the log says `No module named 'sqlite3'`

- NVDA's embedded Python may not include the standard-library SQLite module. Install the current runtime-test add-on built for the exact CPython ABI and architecture reported in the NVDA log. For example, NVDA 2025.3.2 x86 uses `cp311-win32`, even on 64-bit Windows.
- Remove the earlier mismatched add-on in NVDA's Add-on Manager before installing the matching test package. The matching package includes the SQLite extension, the NVIDIA-compatible OpenAI SDK, UI Automation dependencies, and Stockfish.
- Stockfish is bundled under `Stockfish/` and is started as a child process by the add-on when analysis is requested. Do not open the engine executable manually.
- Review the next NVDA log for a new traceback. If startup still fails, share the complete traceback and the NVDA version/architecture lines; omit tokens and API keys.

## Stockfish analysis cannot start

- The bundled NVDA test package should select its Stockfish 19 engine automatically. Use **File → Set Stockfish executable** to switch engines or select a separately installed build.
- Run **File → Run diagnostics** and confirm the configured executable exists.
- If the executable exists but fails to start, verify it is a Windows build matching the computer architecture and that security software has not quarantined it.
- Analysis runs in a background worker. Read the status message or error dialog for the reported engine failure.

## Lichess import fails

- Public game URLs must use `lichess.org` and contain a supported game identifier.
- For user-history import, verify the configured username and reduce the requested maximum if the response is large.
- If Lichess returns HTTP 429, wait at least one minute before making another API request.
- Private games require an authorized token. Tokens are stored in the Windows Credential Manager, not in the SQLite settings table.

## NVIDIA AI coaching fails

- In **File → Configure AI coach**, choose **Use NVIDIA hosted API endpoint**, enter a model ID shown in NVIDIA's API catalog, and save the NVIDIA API key.
- The saved endpoint should be `https://integrate.api.nvidia.com/v1`; select a model available to the API key.
- The test suite covers OpenAI-compatible request formatting with a mock transport. To verify account access, model availability, rate limits, and actual NVIDIA responses, send a coaching request with your own key.

## UI Automation inspection is unavailable

- Install the optional `uia` extra with `python -m pip install -e ".[uia]"`.
- Use **File → Inspect accessible window** and select the target window explicitly.
- Some applications expose little or no useful accessibility information. The snapshot is read-only context and does not verify a chess position or player identity.

## Restore or database errors

- Make a backup before replacing the library. Restore checks SQLite integrity and schema compatibility before it replaces the open database.
- If the library is locked, close other application instances that use the same database and retry.
- Keep a copy of the original database before attempting manual repair. Do not edit the SQLite file while the application is open.
