# Troubleshooting

## The app does not open

- Extract the full ZIP before starting `ChessAssistant.exe`; keep the `_internal` folder beside it.
- For development, use 64-bit Python 3.11, install `.[standalone]`, and run `chess-assistant` from the activated environment to see startup errors.
- Confirm the release ZIP came from the project's GitHub Releases page if Windows security software blocks it.

## Board keys or speech do not work

- Review assignments in **File → Board keyboard shortcuts**.
- Standard wx controls expose names and roles through Windows accessibility APIs. The app finds the controller library beside the running NVDA process, including portable installations.
- If a global shortcut cannot be registered, another application may own it. Change or clear the binding under **File → Windows global shortcuts**.
- If announcements are not routed to NVDA, confirm `nvdaControllerClient.dll` is beside `nvda.exe`. If NVDA is not running, the app uses Piper; inspect the log if Piper reports a model error.
- Voice input needs a microphone and Windows microphone permission. Hold Ctrl+Alt+Shift+V while speaking a legal move such as “e two to e four”; release to process it.

## Stockfish is unavailable

- The portable package includes `Stockfish/stockfish.exe` inside `_internal` and launches it as a hidden child process. Do not open it separately.
- Use **File → Set Stockfish executable** to select another compatible UCI engine. Check whether Windows security software quarantined the bundled file.

## Lichess import or live feed fails

- Use a complete `https://lichess.org/` game, study chapter, or broadcast URL and check network availability.
- Public feeds need no token. Real-time own-game positions require a token with the correct Lichess scopes.
- Retry after a short delay if Lichess rate-limits repeated requests. Imports use direct Lichess APIs rather than browser tabs.

## AI coaching fails

- Check that an API key, model ID, and OpenAI-compatible endpoint are configured. NVIDIA hosted endpoints are supported.
- On Windows the key is stored in Credential Manager; re-enter it if that credential was removed.
- Model capabilities and request parameters vary by provider. Use the provider's documented model ID and endpoint.
- Live commentary is disabled by default. Enable **File → AI commentary for every live move**; each local or monitored move request sends its FEN and PGN history to the selected provider.

## Library issues

- Use **File → Check and maintain game library** to inspect database health. Back up before restoration or repair.
- Confirm the selected path is writable and has disk space for large PGN imports.
