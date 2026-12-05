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

Voice input listens while the shortcut is held. Say source and destination squares (for example, “e two to e four”). The app validates and confirms the legal move before playing it. Voice input is local-board-only and never submits online moves. Recognition works offline.

Live AI commentary is off by default. Toggle it with Ctrl+Alt+Shift+J or **File → AI commentary for every live move**. It comments on local Stockfish moves and monitored Lichess moves. Each request includes the current FEN and PGN history. Responses use the configured AI provider and speech voice; provider latency and costs may apply.

## Game library

- Enter or O: open the selected game.
- Delete: delete the selected game after confirmation.
- F5: start a local Stockfish game.
- Escape: close a board or dialog and return to the previous view.
