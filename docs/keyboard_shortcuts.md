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
| Shift+C | Toggle AI commentary for a saved review, local Stockfish game, or monitored live game |
| Alt+I | Open Chess intelligence settings at the current position |
| Alt+M | Predict human-like moves with the configured Maia-3 model |
| Ctrl+Alt+M | Turn automatic Maia-3 predictions on or off after each board position changes |
| Ctrl+Shift+P | Predict the player-to-move's likely moves from their local style model |
| Ctrl+Alt+P | Train or update the player-to-move's model in the background |
| Ctrl+Alt+L | Turn automatic learning for previously trained player models on or off |
| Alt+U | Compare a player's recent reviewed-game trend with their earlier baseline |
| Alt+T | Read that player's review-based training plan |
| Alt+X | Create exercises from that player's reviewed critical moves |
| Alt+O | Read opponent preparation from imported games |
| Alt+E | Read the player's saved mistake profile |

These chess-intelligence shortcuts work directly from saved-game review, local Stockfish game, and live-board views. Results are announced and shown in that board's analysis output. Maia must first be configured with **Alt+I**; its automatic toggle is saved and follows the board as positions update. Player-specific commands use the player whose turn it is and the imported games/reviews in your local library. Automatic learning defaults on and incrementally refreshes models you have already trained after imports; it processes small batches in the background. **File → Automatically update trained player models after imports** or **Ctrl+Alt+L** turns it on or off. Use **File → Board keyboard shortcuts** to view and customize board actions. Conflicting assignments are rejected.

In local games, the selected player color is placed at the bottom when the board opens and when a new game starts. In a monitored Lichess game, the board turns to your side after the account color is identified. Press **R** to flip manually; press it again to restore the normal orientation.

In Teach Me lessons and training exercises, general board actions remain available, including legal moves (L), position description (P), opening (O), status (G), AI coach (Q), board flip (R), and last move (Shift+L). In a lesson challenge, Shift+T repeats the task; H or Shift+H gives a hint for the current move. The same actions are available as visible buttons. Engine actions (A, B, C, E, and Shift+B) are intentionally inactive there; practice positions do not start Stockfish.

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

Press Shift+C to toggle AI commentary for a saved review, a local Stockfish game, or a monitored Lichess game. In a saved review it comments on the selected move using that move's FEN and PGN history. The commentary setting is remembered.

## Game library

- Enter or O: open the selected game.
- Delete: delete the selected game after confirmation.
- F5: start a local Stockfish game.
- Escape: close a board or dialog and return to the previous view.
- Ctrl+T: open the training workspace.
- Ctrl+Shift+T: open tournament preparation and round tracking.
- From the dashboard, select **Teach me** to open the course. The first lesson under **Start here** is selected automatically; read it and press Enter or choose **Practice this lesson**. Use Up/Down to select lessons; lesson boards use arrows and Enter for source/destination moves. Shift+T repeats the task, and H or Shift+H gives a hint.

In the library, use **Next 200 games** and **Previous 200 games** to page through large databases. In training and opening practice, use the same arrow-key square navigation and Enter on source/destination as the game board.
