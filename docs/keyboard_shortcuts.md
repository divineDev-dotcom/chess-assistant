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
| T | Browse next moves from matching games in your local library, with sample counts and results |
| Ctrl+Shift+N | Add or edit the selected move's PGN comment, colored arrow, or square mark (saved-game review) |
| Ctrl+Shift+L | Open puzzles, Masters Explorer, and book tools initialized at this position (saved-game review) |
| Shift+C | Toggle AI commentary for a saved review, local Stockfish game, or monitored live game |
| Ctrl+Up | Switch the active game, review, or board-editor window to Board view |
| Ctrl+Down | Switch the active game, review, or board-editor window to Actions view |
| Shift+Left / Shift+Right | Switch to the previous / next PGN branch at the selected position (saved-game review) |
| Alt+I | Open Chess intelligence settings at the current position |
| Alt+M | Predict human-like moves with the configured Maia-3 model |
| Ctrl+Alt+M | Turn automatic Maia-3 predictions on or off after each board position changes |
| Ctrl+Shift+P | Predict the player-to-move's likely moves from their local style model |
| Ctrl+Alt+P | Train or update the player-to-move's model in the background |
| Ctrl+Alt+L | Turn automatic learning for previously trained player models on or off |
| Alt+U | Compare a player's recent reviewed-game trend with their earlier baseline |
| Alt+T | Read that player's review-based training plan |
| Alt+X | Create exercises from that player's reviewed critical moves |
| Alt+Shift+X | Open Training workspace filtered to exercises where the player to move is this player |
| Alt+O | Read opponent preparation from imported games |
| Alt+E | Read the player's saved mistake profile |

**Alt+Shift+X** opens Training workspace filtered to exercises where the side-to-move player is the current player. From the Chess intelligence workspace, **Practice player's exercises** opens the same filtered view.

In a **Proof Game** exercise, reconstruct a position taken from a reviewed game by playing both sides from the standard starting position. The target board is read-only and does not replace your current playable position.

| Shortcut | Action |
| --- | --- |
| Ctrl+Left | Show the proof-game target board |
| Ctrl+Right | Return to the playable proof-game board |
| Shift+S | Restart the attempt from the standard position |
| H | Hear the remaining move count, then progressive clues |
| Shift+H | Hear one recorded-game solution |

Use the arrow keys and Enter on the playable board to make each side's move. The exercise succeeds when the exact target position is reached after the specified number of individual moves. Other legal move orders are accepted when they reach the same position. Ctrl+K also lists the target, playable-board, and restart actions.

These chess-intelligence shortcuts work directly from saved-game review, local Stockfish game, and live-board views. Results are announced and shown in that board's analysis output. The board's **Ctrl+K** command center provides the same intelligence actions by name, shows the configured shortcut, and explains when a player model or Maia executable is missing; the board stays open when an action runs. Player-model training becomes available on the board and in the Chess intelligence workspace when at least 50 imported games with moves are available; the learner then checks which games contain usable legal decisions. Configure Maia-3 first in **Settings → Settings center → On-device intelligence**; its automatic toggle is saved and follows the board as positions update. Player-specific commands use the player whose turn it is and the imported games/reviews in your local library. Automatic learning defaults on and incrementally refreshes models you have already trained after imports; it processes small batches in the background. **Settings → Settings center → On-device intelligence** or **Ctrl+Alt+L** turns it on or off. Use **Settings → Settings center → General & access tab → Chessboard keyboard shortcuts** to view and customize board actions. Conflicting assignments are rejected.

The local position Board editor's **Ctrl+K** also links its current FEN and move history to Chess intelligence and Study tools, and can save the current position as a training exercise or coach note. From the standard starting position, **Save opening line** adds the played sequence to My study lines. These actions keep the board open; the full command list is available from the palette.

Commands that close the current board or study workspace first dismiss Ctrl+K, then close that workspace. Other board actions keep Ctrl+K open so you can continue exploring or run another command.

Boards now include a visible **Find actions (Ctrl+K)** button beside their other controls, so the application command center is discoverable without memorizing the shortcut.

In local games, the selected player color is placed at the bottom when the board opens and when a new game starts. In a monitored Lichess game, the board turns to your side after the account color is identified. Press **R** to flip manually; press it again to restore the normal orientation.

Arrow-key focus gives a compact square announcement: the square name and its piece when occupied. Empty squares are announced by square name only. To include every legal destination in that focus announcement, enable **Speak legal moves when navigating to a piece** in **Settings → Settings center → General & access**. It is off by default to keep arrow navigation brief. The board relies on the square's native accessibility focus event so a screen reader does not receive a second copy through separate speech output; selecting a source square confirms only that square.

The local move tree (T) searches only games imported in your library and gives move counts and results from the side-to-move perspective. It is read-only and does not play a move into an online or practice game. In Teach Me lessons and training exercises, general board actions remain available, including legal moves (L), position description (P), opening (O), status (G), AI coach (Q), board flip (R), last move (Shift+L), and local library tree (T). In a lesson challenge, Shift+T repeats the task; H or Shift+H gives a hint for the current move. The same actions are available as visible buttons. Engine actions (A, B, C, E, and Shift+B) are intentionally inactive there; practice positions do not start Stockfish.

## Windows global shortcuts

Choose **Settings → Settings center → General & access tab → Windows global shortcuts** to change or clear application-wide shortcuts. Defaults use Ctrl+Alt+Shift plus the key below:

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
| Shift+V (hold) | Push to talk on an editable board; release to submit the legal move |
| J | Toggle live AI commentary for local and monitored games |

Global shortcuts are registered while the app is running. Clear a binding to disable it. Windows may reject shortcuts reserved by another program; conflicts are reported in the app status bar.

Voice input opens the microphone first and announces when it is ready. On any editable chessboard, hold Shift+V, wait for the listening cue, speak a move (for example, “e two to e four,” “knight to c three,” or “knight from b one to c three”), then release to parse and play it. Castling can be spoken as “short castle” or “long castle.” Repeated key-down events while the key is held are ignored; they do not stop capture. The app checks the move against the board’s current legal position and submits it through that board’s normal move handling. This works on the local Stockfish game, board editor, lesson and training boards, manual recording, and editable review variations. Ctrl+Alt+Shift+V remains available as the configurable global shortcut. Voice recognition works offline and does not submit moves to Lichess.

Live AI commentary is off by default. Toggle it with Ctrl+Alt+Shift+J, the local game board checkbox, or **Live Games → AI commentary for local and spectator live moves**. It comments on local Stockfish moves and verified spectator games/broadcasts with the exact FEN, PGN history, selected style, and available Stockfish analysis. It does not generate move advice for a verified active game belonging to the configured username or authenticated API-token account; those games are saved for review after play. Live responses are limited to one or two spoken sentences (up to 35 words), and queued older positions are dropped. Speech uses the bundled Piper HFC Female English (United States) voice, including while NVDA is running. Provider/network latency may still vary.

Local games use one Stockfish line for the reply to reduce move wait time, then analyze the resulting position in the background for evaluation, up to three candidates, and an approximate inaccuracy/mistake/blunder classification. Saved-game review analyzes candidates for the selected position while the full-game classification runs. Automatic candidate searches use a short 0.75-second budget; use A or the analysis buttons for a deeper search.

Press Shift+C to toggle AI commentary for a saved review, a local Stockfish game, or a verified spectator game/broadcast. In a saved review it comments on the selected move using that move's FEN and PGN history. The commentary setting is remembered. Own active online games receive factual move announcements only and are saved for post-game analysis.

## Game library

- **Ctrl+K** from the main window, an application dialog, or a supported chessboard: open the command center. It searches every application menu command, main-library button action, and remaining labeled button in the active workspace, including actions currently unavailable because the required game selection, engine, or other context is missing. It finds named editable fields and read-only output boxes, including reports, analysis, status, and storage information. Selecting a **Read:** command displays that output in the command center's **Action details** tab without leaving the current workspace. Password, credential, and secret controls are excluded. Unavailable actions remain discoverable with their status shown and cannot be run until available. When a Lichess monitor is active, live analysis, best move, candidates, evaluation, position, status, opening, AI coaching, last move, local move tree, and commentary actions remain available from Ctrl+K even while the library is in front. On the dashboard live board, Ctrl+K keeps the board in context and also offers its board actions and configured shortcuts. Search matches displayed shortcuts and common chess terms; board actions show their configured shortcut in the result and details. The palette filters by workflow and shows live read-only position, analysis, selected-game metadata, and app status in its **Position & status** tab. On local engine boards, the context also includes whose turn it is, game progress, current clocks, engine state, game configuration, evaluation, and formatted candidate lines. In review/training/lesson boards, board actions run in place; menu actions open their workflow. Manual recording additionally exposes navigation, legal moves, pause/resume, finish/save, and close. Window controls restore or minimize the app; application controls include guarded restart. Settings commands open the tabbed center directly at General & access, Lichess & live, Engine & analysis, AI coach, On-device intelligence, Storage & library, or Workspace. If Settings Center is already open, these commands switch its current tab and preserve pending edits instead of opening a second settings window. Use **Refresh context** to update the snapshot immediately; it otherwise refreshes automatically. On the dashboard, **Resume recording** is available only while at least one unfinished manual recording exists. Change the binding with **Settings → Settings center → General & access tab → Chessboard keyboard shortcuts**.

When a board action changes state while the command center is open, its action label and availability refresh after the action and along with the live context snapshot. The result list redraws only when visible command state changes, preserving the current search and selection. The selected action is checked again before it runs, so a toggle that is already on or a workflow that became unavailable cannot be triggered using stale information.

The read-only context lists each populated engine, AI commentary, and workspace output box with its own label; it also discovers additional read-only text boxes in the active workspace automatically. Combined excerpts are capped to keep automatic updates responsive; use the workspace's read-only report for the complete text.

On the local Stockfish play board, Ctrl+K directly starts analysis, requests the best move, candidate lines, or evaluation, and plays the best move when it is your turn. AI commentary and the game clock appear as state-aware on/off actions, so you can change either without leaving the board. On a saved-game review board, it also opens the saved whole-game review and starts/stops live position analysis. The three live refresh intervals (0.5, 1, or 2 seconds) can be changed from the palette while remaining on the board.

In **Study tools**, Ctrl+K searches puzzle fetch/practice/hints, Masters and local-library lookups, book import/position/line actions, and study bookmarks. The read-only context pane includes the current FEN field. Actions that require a loaded puzzle, parsed book position, line, or bookmark stay visible but are marked unavailable until that content is ready.

On the active Lichess puzzle practice board, **H** gives progressively clearer hints and **Shift+H** reveals the full solution line while marking its first move on the current board. Neither command exits practice or plays a move. Both actions are also listed in that board's **Ctrl+K** command palette.

On the dashboard, Ctrl+K also lists its quick actions (Teach me, Study tools, import, repertoire, opening performance, training, Chess intelligence, engine play, Lichess monitoring, and tournament desk). Choosing one closes the dashboard and opens that workspace.

Within modal workspaces, Ctrl+K adds their direct actions: Teach me starts the selected lesson; Training generates, practices, opens source games, or deletes exercises; repertoire adds, practices, edits notes, or deletes lines; Tournament manages events, rounds, matches, reviews, and opponent preparation. Opening Explorer, the theoretical opening browser, opponent-style training, and position search also expose their main actions. Selection-dependent commands are marked unavailable until an item is selected. Actions that close the current workspace, such as finishing practice or leaving a recording, close the command center first so focus returns cleanly to the parent window.

The command center also exposes the current coach journal, game tagging/collections, duplicate merge, library filter apply, and post-game report PDF export actions. It copies the selected workspace's read-only report, notes, or article into its context pane so that these actions and their current content can be reached together.

From Settings Center, Ctrl+K shows the active settings category and a read-only snapshot of its populated controls, while excluding password-style and credential fields. Search the palette for an editable setting by its accessible name to jump to that field in its tab; this preserves unsaved edits. Password and credential fields are excluded from these jump commands. The palette also lets you save the current tab, test and apply a selected engine, verify the configured engine, or open the dashboard and diagnostics. Engine checks are unavailable until the relevant executable exists. “Keyboard shortcuts…” buttons on boards open the General & access tab, so shortcut edits use the same settings workflow as the rest of the application.

In Chess intelligence, Ctrl+K includes Maia predictions, selected-player predictions and model training, review-based plans and exercises, opponent preparation, mistake profiles, and progress trends. Actions that need a selected player, a current player model, the player's turn, or an installed Maia executable are listed as unavailable until those conditions are met. The context pane shows live commentary, live announcements, and spectator-analysis preference states; commentary commands state whether they will turn commentary on or off.

From the local game setup dialog, Ctrl+K shows the selected opponent/model status and can start the game with the current settings or open setup for the selected player-style/Maia bot.
- Enter or O: open the selected game.
- Ctrl+Shift+R: create an AI and Stockfish report for one selected game.
- Ctrl+Shift+C: compare two or more selected games.
- Ctrl+Shift+G: tag and organize selected games.
- Ctrl+Shift+E: export selected games as PGN.
- Ctrl+Shift+T: open tournament preparation for one selected game's opponent.
- Delete: delete the selected game after confirmation.
- F5: start a local Stockfish game.
- Escape: close a board or dialog and return to the previous view.
- Ctrl+T: open the training workspace.
- Ctrl+Shift+T: open tournament preparation and round tracking.
- From the dashboard, select **Teach me** to open the course. The first lesson under **Start here** is selected automatically; read it and press Enter or choose **Practice this lesson**. Use Up/Down to select lessons; lesson boards use arrows and Enter for source/destination moves. Shift+T repeats the task, and H or Shift+H gives a hint.

In the library, use **Next 200 games** and **Previous 200 games** to page through large databases. In training and opening practice, use the same arrow-key square navigation and Enter on source/destination as the game board.

Open **Settings → Settings center: all categories** to edit settings in tabs for General & access, Lichess & live, Engine & analysis, AI coach, On-device intelligence, Storage & library, and Workspace. Choose **Save this tab** or press **Ctrl+S** to validate and save the current settings tab. Lichess/live analysis, commentary, and announcement switches are on the same tab as the Lichess account controls. Maia-3 configuration and automatic local model updates are under On-device intelligence. Storage & library shows the active database path and can check integrity and record counts in the background; it also exposes direct location-change, backup, restore, and maintenance actions. Those actions close Settings Center and run through the existing safe library workflows. The Workspace tab opens the dashboard and diagnostics. Ctrl+K also has direct commands for each settings tab, main-window restore/minimize, and guarded restart; restart requires the main window with no active board or long-running library task.

In the tournament desk, select an event and press **Ctrl+I** to import an organizer-provided CSV or XLSX round sheet, including downloaded Chess-Results Excel exports. Headers should include `Round` and `Opponent`, or `Round`, `White`, and `Black`; optional columns are `Color`, `Result`, and `Notes`. After importing those games as PGN, choose **Match saved games** to connect only unique exact player/opponent matches that also agree with available event dates, color, and result.

In **Study tools**, press **Ctrl+O** to open a chess book, **Ctrl+Enter** to open the selected extracted position on a board, **Ctrl+Shift+Enter** to practice the selected parsed move line, **Ctrl+P** to fetch a Lichess puzzle, **Ctrl+M** to compare Masters and local-library statistics, and **Ctrl+B** to bookmark the current FEN. Choose whether to practice as White or Black before starting the book line.

## Study tools

Open **Study and Train → Study tools: Lichess puzzles, Masters, and chess books** or press **Ctrl+Shift+L** from the main window.

| Shortcut | Action |
| --- | --- |
| Ctrl+P | Fetch the entered Lichess puzzle ID, daily puzzle (`daily`), or a fresh puzzle (`next`); save it to Training |
| Ctrl+M | Query Lichess Masters statistics and matching games in the local database for the entered FEN |
| Ctrl+O | Open a local EPUB, PGN, UTF-8 text, or HTML chess book |
| Ctrl+B | Bookmark the legal FEN currently in the position field |
| Ctrl+Enter | Open the selected book position on the accessible chessboard |

The **Hint** button reveals a staged clue for the fetched puzzle. **Read bookmarks** loads saved positions into the bookmark selector; choose one and press **Open bookmark** to study it on the board. Lichess Masters lookup may require the configured Lichess API token. Network requests run in the background and report rate-limit errors.

Ctrl+K also offers **Close current workspace** from modal views that do not have a specialized close action. Boards, recordings, study tools, and opening practice keep their own cleanup and save-on-close behavior.

When a Lichess game is monitored, the command-center context also reports the feed type, your verified side, received move updates, streamed clocks, latest candidate lines, and most recent AI commentary. This makes the current live-game state available alongside the actions.
