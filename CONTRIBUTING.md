# Contributing

Thanks for helping improve NVDA Chess Assistant. Keep changes keyboard-operable, screen-reader accessible, non-blocking, and safe for the user's chess data.

## Development

1. Install Python 3.11 and create a virtual environment.
2. Install `python -m pip install -e ".[dev,desktop,browser-host]"`.
3. Run `python -m pytest` and `python -m ruff check src addon tools` before submitting.
4. For the NVDA add-on, build the browser host first with `python tools/build_browser_host.py`, then use `tools/build_addon.py --runtime-test` with the selected Python ABI and architecture.

Do not put API keys, Lichess tokens, personal game data, or local database files in commits. Add new bundled assets' source and license to their attribution file. Preserve the official Stockfish checksum and license notices.

## NVDA compatibility

The manifest declares NVDA 2024.1 as the minimum supported version. The packaging matrix covers:

| NVDA range | Python ABI | Add-on architecture targets |
| --- | --- | --- |
| 2024.1 through 2025.x | CPython 3.11 | 32-bit and 64-bit |
| 2026.1 through 2026.3.2 (latest stable on 2026-12-05) | CPython 3.13 | 64-bit |

NVDA 2026.1 introduced the CPython 3.13 64-bit runtime. NV Access's latest stable release at the time this matrix was updated is [NVDA 2026.3.2](https://download.nvaccess.org/releases/). CI checks source and target-specific packaging; it does not count as testing the add-on inside NVDA. The manifest records NVDA 2026.3.2 as the last-tested version. Run the keyboard-only validation checklist in that version before changing or extending the compatibility claim. The release workflow uses the manifest version by default; set the repository variable `NVDA_CHESS_TESTED_VERSION` to override it after a later validation.

## Pull requests

- Describe the user-visible behavior and any accessibility impact.
- Include documentation and keyboard shortcut changes with feature changes.
- Keep network and engine work off the wx/NVDA UI thread.
- Add or update focused tests for changed behavior; CI runs the suite.
- Use a release tag matching `pyproject.toml` version, such as `v0.2.0`.

## Releases

1. Update the project version in `pyproject.toml` and `addon/manifest.ini` together.
2. Confirm CI is green and run the NVDA validation checklist in the version to be recorded.
3. Set `NVDA_CHESS_TESTED_VERSION` in repository Actions variables only when overriding the manifest's recorded version.
4. Create and publish a GitHub Release with a matching `vMAJOR.MINOR.PATCH` tag. The release workflow builds ABI/architecture packages and attaches them to the release.

Release builds carry the explicit minimum version from the manifest and set the last-tested version from `NVDA_CHESS_TESTED_VERSION`, defaulting to the manifest's current recorded version (2026.3.2).
