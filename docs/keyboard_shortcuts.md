# Keyboard shortcuts

## Board shortcuts

Arrow keys explore squares. Press Enter on a source square, then on a legal destination to move when the board is editable. Live Lichess boards are read-only.

| Shortcut | Action |
| --- | --- |
| Shift+A / Shift+D | Previous / next position or move |
| Ctrl+Home / Ctrl+End | First / last position |
| A | Analyze current position |
| B | Announce best move |
| Shift+B | Play Stockfish's best move on editable boards |
| E | Announce evaluation |
| C | Announce candidate moves |
| P | Announce current position |
| Q | Ask AI coach about the position |
| R | Flip board orientation |
| Escape | Close the board or return to the library |
| Shift+L | Speak the last move at the selected/current position |
| Shift+C | Toggle AI commentary while reviewing a saved game; responses use the bundled Piper voice |

Use **File → Board keyboard shortcuts** to view and customize board actions. Conflicting assignments are rejected.

## Windows global shortcuts

Choose **File → Windows global shortcuts** to change or clear application-wide shortcuts. Defaults use Ctrl+Alt+Shift plus the key below:

| Key | Action |
| --- | --- |
| C | Show or focus Chess Assistant |
| A | Analyze current position |
| M | Announce best move |
| E | Announce evaluation |
| P | Announce position |
| O | Announce opening |
| G | Announce game status |
| Q | Ask AI coach |
| H | Open game history |
| V (hold) | Push to talk: speak a move on the local Stockfish board; release to confirm and play it |
| J | Toggle live AI commentary for local and monitored games |

Global shortcuts are registered while the app is running. Clear a binding to disable it. Windows may reject shortcuts reserved by another program; conflicts are reported in the app status bar.

Voice input listens while the shortcut is held. Say source and destination squares (for example, “e two to e four”). The app validates and confirms the legal move before playing it. The local Stockfish board also provides a Start/Stop voice move button for click-operated push to talk. Voice input is local-board-only and never submits online moves. Recognition works offline.

Live AI commentary is off by default. Toggle it with Ctrl+Alt+Shift+J or **File → AI commentary for every live move**. It comments on local Stockfish moves and monitored Lichess moves. Each request includes the current FEN and PGN history, configured Coach/Super GM/Move-by-move/Commentator preset, custom instructions, and matching Stockfish results when analysis is enabled. The selected Stockfish position is analyzed automatically during saved-game review; local game commentary receives Stockfish analysis for its exact position. AI commentary is always spoken using the bundled Piper LibriTTS high-quality English female voice (reader p3922), even while NVDA is running; ordinary chess announcements continue using NVDA's voice. Provider latency and costs may apply.

While reviewing a saved game, toggle **AI commentary while reviewing** or press Shift+C. The app comments on each selected move using that move's FEN and the PGN history up to it. Only the selected move is spoken if you move on before the AI responds. This review toggle is remembered in settings.

## Game library

- Enter or O: open the selected game.
- Delete: delete the selected game after confirmation.
- F5: start a local Stockfish game.
- Escape: close a board or dialog and return to the previous view.
