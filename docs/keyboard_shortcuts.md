# Keyboard access in this milestone

## NVDA

- Open the NVDA menu with the NVDA key, then use **Tools → Chess Assistant…**.
- `NVDA+Shift+Alt+C`: Open the Chess Assistant. This default uses an extra modifier to reduce conflicts with NVDA's built-in `NVDA+Shift+C` table-header command.
- `NVDA+Shift+Alt+A`: Analyze the selected saved-game position with Stockfish.
- `NVDA+Shift+Alt+M`: Announce the top saved Stockfish candidate.
- `NVDA+Shift+Alt+E`: Announce the selected position's saved Stockfish evaluation.
- `NVDA+Shift+Alt+P`: Announce the selected saved-game position, or the current verified live position while monitoring.
- `NVDA+Shift+Alt+O`: Announce the game's opening header.
- `NVDA+Shift+Alt+G`: Announce saved-game status, or live-game players, verified color, status, and side to move.
- `NVDA+Shift+Alt+Q`: Ask the AI coach about the selected position.
- `NVDA+Shift+Alt+H`: Open historical game statistics.
- Reassign or remove each gesture in **NVDA menu → Preferences → Input Gestures → Chess Assistant**. Live engine output uses the separate File-menu setting and applies only to verified positions. The Open shortcut remains available when the app is closed.

## Desktop window

- `Ctrl+O`: Import PGN.
- `Alt+F4`: Close the window.
- Use `Tab` and `Shift+Tab` to move among controls; use arrow keys in the saved-game list.
- Press `Enter` on the search box to run the search.
- Select a game and press **Enter** or **O** to open its board directly.
- Press **F5** to play a local game against Stockfish.

## Game replay

- The game opens with keyboard focus on the visual board. **Up/Down/Left/Right** moves the square cursor; NVDA reads each square and piece without selecting it. Press **Enter** on a source piece, then **Enter** on a legal destination to add and save an alternate PGN line. The original main line is preserved; choose **Return to original main line** to restore it.
- **Shift+A / Shift+D** moves to the previous/next ply. **Ctrl+Home / Ctrl+End** jump to the first/last position.
- **Shift+Left / Shift+Right** switch to the previous/next PGN branch at the current position; if there is no branch there, they switch a sibling line from the preceding move. The board and move list update to the selected line.
- **A** analyze position; **B** announce best move; **C/E** announce candidates and evaluation; **L** list legal moves; **P** describe the position; **O** announce opening; **G** announce game status; **Q** ask the AI coach; **R** flip the board; **V** browse PGN variations.
- The move list stays available for direct position selection. The spoken position and board update together; no read-only text field needs to be focused to explore moves.
- Change or restore these replay bindings in **File → Board keyboard shortcuts**. Every command requires a unique combination. NVDA-level gestures are customized separately in **Preferences → Input Gestures → Chess Assistant**.
- **File → Position announcement style** selects full, compact, rank-by-rank, file-by-file, or attacked-piece, attacked-empty-square, and king-safety speech.
- **File → Move announcement style** selects standard SAN, spoken piece names (for example, “bishop to c4” and “short castling”), or notation followed by spoken names. This applies to replay navigation, live updates, and Stockfish analysis announcements.
- **Theoretical opening database** includes the bundled Lichess opening lines, a navigable board preview, and **First/Previous/Next/Last** controls. The shared configurable first/previous/next/last shortcuts navigate its selected line.
- **File → Board keyboard shortcuts** shows current key assignments and lets you configure them once for replay, local Stockfish, opening, live dashboard, and manual recording boards.
- PGN file imports run in the background, validate games incrementally, and write SQLite batches of 100 games with a running imported-game count in the status line.
- **Ask AI coach** offers Coach, Super GM analysis, move-by-move review, and live commentator presets. The move-by-move preset reviews the available PGN; live commentary is generated for the current position and can be requested again after new moves. AI replies are displayed as readable plain text with Markdown formatting converted.
- **File → Speech and accessibility settings** selects speech and Braille output independently; status text remains available in silent mode.
- Use **First**, **Previous**, **Next**, and **Last** buttons to navigate directly.
- Activate **Analyze position** to run Stockfish on the selected position.
- **Whole-game review** includes an accessible, text-based evaluation timeline after a saved engine review is available.
- **Browse PGN variations** opens a selectable list of saved alternate lines without changing the replay main line.
- Press **Escape** from the game board or replay controls to close the game and return to the game library.

The live dashboard shows an updating navigable board while a Lichess game is being monitored. It uses the shared configurable analyze, best move, evaluation, candidate, position, status, opening, coach, and flip bindings. Live boards remain read-only. Live own-game Stockfish advice is controlled separately from spectator analysis in **File → Stockfish advice in my verified live games**; it starts off and can be switched off at any time. When enabled, it also compares a move's evaluation before and after it and announces its quality using the configured thresholds.

## Local Stockfish game

- Press **F5** in the game library. A one-time configuration screen lets you choose White or Black and Stockfish search depth. Starting the game opens a separate non-modal game window; it does not open a dialog after each move.
- On the board, use arrow keys to explore and Enter on a source square then a destination square to move. Arrow navigation does not select a piece.
- The default **A** analyzes, **B** announces the best move, **Shift+B** plays Stockfish's best move, **E** reads both-side evaluation, and **C** reads candidate lines. **U** undoes a turn, **N** starts a new game, and **S** saves the PGN. **Escape** closes the window. Change or view assignments with the board's **Keyboard shortcuts** button; analysis runs in the background and is discarded if the position changes.

## Manual game recording

- The recording dialog includes a board. Use arrow keys to explore; each square announces its name and piece. Press Enter on a piece of the side to move, then a legal destination, to record the move without typing SAN.
- **Shift+A / Shift+D** browse the previous/next recorded position; **Ctrl+Home / Ctrl+End** jump to the starting/current position. **P** describes the selected position, **L** reads legal moves, **G** reads recording status, and **R** flips the board.
- Return to the current position before recording the next move. SAN entry and the **Record move** button remain available.

## Browser extension setup

- Choose **File → Install browser extension**, select Chrome or Edge and the extension folder, then finish the browser's one-time **Developer mode → Load unpacked** step in the page the assistant opens.
