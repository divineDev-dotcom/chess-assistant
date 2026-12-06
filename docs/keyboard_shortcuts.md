# Keyboard shortcuts

## Board shortcuts

Arrow keys explore squares. Press Enter on a source square, then on a legal destination to move when the board is editable. Live Lichess boards are read-only.

On every chessboard, use **Alt+K/Q/R/B/N/P** to jump to a king, queen, rook, bishop, knight, or pawn. The side to move is searched first; repeated presses cycle through matching pieces. **Alt+1** through **Alt+8** moves focus to files a through h on the current rank. These are navigation keys and do not make a move.

| Shortcut | Action |
| --- | --- |
| Shift+A / Shift+D | Previous / next position or move |
| Ctrl+Home / Ctrl+End | First / last position |
| A | Analyze current position |
| B | Speak only the best move and its numeric evaluation |
| Shift+B | Play Stockfish's best move on editable boards |
| E | Speak the numeric evaluation only |
| C | Speak up to three candidate moves and numeric evaluations |
| P | Announce current position |
| Q | Ask AI coach about the position |
| R | Flip board orientation |
| Escape | Close the board or return to the library |
| Shift+L | Speak the last move at the selected/current position |
| Shift+C | Toggle AI commentary while reviewing a saved game; responses use the bundled Piper voice |

Use **File → Board keyboard shortcuts** to view and customize board actions. Conflicting assignments are rejected.

In Teach Me lessons and training exercises, general board actions remain available, including legal moves (L), position description (P), opening (O), status (G), AI coach (Q), board flip (R), and last move (Shift+L). Engine actions (A, B, C, E, and Shift+B) are intentionally inactive there; practice positions do not start Stockfish.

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

Voice input opens the microphone first and announces when it is ready. Hold Ctrl+Alt+Shift+V, wait for the listening cue, say source and destination squares (for example, “e two to e four”), then release. The app validates and plays the legal move. The local Stockfish board also provides a Start/Stop voice move button. Voice input is local-board-only, works offline, and never submits online moves.

Live AI commentary is off by default. Toggle it with Ctrl+Alt+Shift+J, the local game board checkbox, or **File → AI commentary for every live move**. It comments on local Stockfish moves and monitored Lichess moves with the exact FEN, PGN history, selected style, and available Stockfish analysis. Live responses are limited to one or two spoken sentences (up to 35 words), and queued older positions are dropped. Speech uses the bundled Piper HFC Female English (United States) voice, including while NVDA is running. Provider/network latency may still vary.

Local games use one Stockfish line for the reply to reduce move wait time, then analyze the resulting position in the background for evaluation, up to three candidates, and an approximate inaccuracy/mistake/blunder classification. Saved-game review analyzes candidates for the selected position while the full-game classification runs. Automatic candidate searches use a short 0.75-second budget; use A or the analysis buttons for a deeper search.

While reviewing a saved game, toggle **AI commentary while reviewing** or press Shift+C. The app comments on each selected move using that move's FEN and the PGN history up to it. Only the selected move is spoken if you move on before the AI responds. This review toggle is remembered in settings.

## Game library

- Enter or O: open the selected game.
- Delete: delete the selected game after confirmation.
- F5: start a local Stockfish game.
- Escape: close a board or dialog and return to the previous view.
- Ctrl+T: open the training workspace.
- Ctrl+Shift+T: open tournament preparation and round tracking.
- From the dashboard, select **Teach me** to open the course. Use Up/Down to select a lesson and Enter to start its challenge; lesson boards use arrows and Enter for source/destination moves.

In the library, use **Next 200 games** and **Previous 200 games** to page through large databases. In training and opening practice, use the same arrow-key square navigation and Enter on source/destination as the game board.
