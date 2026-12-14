# Troubleshooting

## The app does not open

- Extract the full ZIP before starting `ChessAssistant.exe`; keep the `_internal` folder beside it.
- For development, use 64-bit Python 3.11, install `.[standalone]`, and run `chess-assistant` from the activated environment to see startup errors.
- Confirm the release ZIP came from [Chess Assistant's GitHub Releases](https://github.com/divineDev-dotcom/chess-assistant/releases) if Windows security software blocks it.

## Board keys or speech do not work

- Review assignments in **Settings → Settings center → General & access tab → Chessboard keyboard shortcuts**.
- Every chess square exposes its current square, piece, and legal-move information through the Windows accessibility API. The portable app includes the x64 NVDA speech client for direct announcements.
- If a global shortcut cannot be registered, another application may own it. Change or clear the binding under **Settings → Settings center → General & access tab → Windows global shortcuts**.
- Choose Piper, NVDA, or System default (SAPI) for app-generated speech in **Settings → Settings center → General & access → Speech and accessibility**. New installs default to Piper. If the chosen voice is unavailable, the app falls back to an available engine; inspect the log if speech still fails. AI commentary always uses Piper.
- On each chessboard, arrow keys announce the square and piece color/type. Legal destinations can be included with **Speak legal moves when navigating to a piece** under **Settings → Settings center → General & access**; it is off by default for faster, shorter navigation. Enter selects a source or destination square. If a screen reader does not announce focused square names, update the app to a build with the chessboard accessibility fix.
- AI commentary requires an API endpoint, model, and key saved in **Settings → Settings center → AI coach tab**. Live/local commentary is toggled with **Live Games → AI commentary for local and spectator live moves** or Ctrl+Alt+Shift+J. Saved-game review commentary is toggled with Shift+C. Responses are spoken with the bundled Piper voice and shown in the live dashboard or commentary text field. Provider errors are written to the status line and spoken.
- Voice input needs a microphone and Windows microphone permission. Focus an editable board, hold Shift+V until you hear “Listening,” say a legal move, then release. The app ignores key-repeat events while held. You can say “knight to c three,” “knight from b one to c three,” or “short castle.”

## Stockfish is unavailable

- The portable package includes `Stockfish/stockfish.exe` inside `_internal` and launches it as a hidden child process. Do not open it separately.
- Use **Settings → Settings center → Engine & analysis tab**, then **Play and Analyze → Test configured UCI engine**. The test checks the UCI handshake and records the engine's advertised options. **Settings → Settings center → Engine & analysis tab** shows supported engine-specific options and accepts a JSON object for custom values; unsupported option names and invalid value types are rejected. Check whether Windows security software quarantined the bundled engine if the bundled path is missing.

## Lichess import or live feed fails

- Use a complete `https://lichess.org/` game, study chapter, or broadcast URL and check network availability.
- Public spectator feeds need no token. The authenticated real-time stream uses the saved token only to read positions. Games matched to the configured username or token owner are not analyzed live and are saved for post-game review.
- Retry after a short delay if Lichess rate-limits repeated requests. Imports use direct Lichess APIs rather than browser tabs.

## AI coaching fails

- Check that an API key, model ID, and OpenAI-compatible Chat Completions base URL are configured. Leave the URL blank only when your provider uses the SDK default.
- On Windows the key is stored in Credential Manager; re-enter it if that credential was removed.
- Model capabilities and request parameters vary by provider. Use the provider's documented model ID and endpoint.
- Live commentary is disabled by default. Enable **Live Games → AI commentary for local and spectator live moves**; each local or verified spectator move request sends its FEN and PGN history to the selected provider.

## Library issues

- Use **Library → Check and maintain game library** to inspect database health. Back up before restoration or repair.
- Confirm the selected path is writable and has disk space for large PGN imports.
