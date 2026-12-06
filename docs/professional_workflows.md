# Professional chess workflows

Chess Assistant combines a searchable game library, study repertoire, training exercises, event tracking, and personal coaching in one keyboard-operated desktop app. Main tools are in the **File** menu; game review and position-specific actions are also available on each saved-game board.

## Professional game review

1. Import or select a game and open it on the board.
2. Choose **File → Game analysis thresholds** to set the whole-game Stockfish depth and inaccuracy, mistake, and blunder thresholds.
3. Choose **Analyze whole game** or **Create AI + Stockfish report**. Reports reuse a complete saved review at its recorded depth or run a fresh review at the configured depth.
4. Open **Whole-game review** to inspect move classifications and the evaluation timeline. For the combined report, choose **Export PDF** after reviewing the text.

Reports identify the strongest engine moments, missed winning opportunities, and score changes. Phase labels use a practical heuristic: the first 20 plies are opening; later positions are split using queen and remaining piece material. They are useful navigation aids, not formal ECO or tablebase classifications. Engine thresholds are estimates at the selected depth, so verify critical lines on the board.

## Opening preparation

- **File → Opening explorer** summarizes results from the imported games and recognizes openings from their moves when PGN tags are absent.
- **File → Saved opening lines and practice** searches saved repertoire lines, shows the SAN move tree, and exposes White/Black lines separately.
- In a saved-game board, navigate to the position to prepare and choose **Save opening line**. Then add preparation plans with **Edit preparation notes**.
- Select **Practice selected line**. Opponent moves in the saved line are replayed automatically; play your repertoire moves by navigating with arrows and pressing Enter on the source and destination squares. Wrong legal moves are counted. Completed and interrupted sessions, elapsed time, attempted moves, and errors are stored with the line.
- **Tournament preparation and rounds → Prepare for opponent** summarizes imported games, colors, results, ratings, opening choices, and common early moves. Tendencies describe the imported sample and do not predict an opponent's next move.

## Game library organization

- Search by player/opening/ECO, then use **Filter saved games** for result, dates, rating range, time control, player color, tags, collections, tournament, and sort order. Pages show up to 200 games; use **Next 200 games** and **Previous 200 games** to continue through large libraries.
- Select one or more games and choose **Tag and organize selected games**. Tags are searchable filters; collections provide named groups that can be filtered and exported by selecting their games.
- Choose **Find and merge duplicate games** to scan in the background. A match requires the same players, date, result, initial position, and complete mainline. Review a group before merging. The oldest record is kept; tags, collections, engine reviews, annotations, training links, repertoire links, and event links are preserved where possible. This operation removes redundant game rows and asks before each merge.
- Export selected games with **Export selected game(s) as PGN**. Use the normal library backup before large maintenance operations.

## Training workspace

From a saved-game board, navigate to a position and choose **Save training exercise**. Select a theme (Tactics, Endgame, Strategy, Defense, Calculation, or Other), enter a short prompt, and provide a legal SAN solution line. Stockfish's best line is offered as a starting point when analysis is available. The first move is scored; the remaining line is revealed after a correct move.

Open **File → Training workspace** to filter by theme, practice an exercise, review recent attempts, and compare total attempts, successes, and success rate. The exercise board uses the same accessible square names, arrow-key navigation, and Enter-to-move interaction as game replay.

## Tournament preparation and round tracking

Open **File → Tournament preparation and rounds** and create an event with dates, venue/link, player, and notes. Add or update rounds with an opponent, color, result, status, notes, and optional linked game ID. Select a linked round to open its saved game board and post-game review; mark it reviewed when finished. Delete an event only after confirming; imported games remain in the library.

## Personal coaching and progress

**File → Personal coach notes and goals** stores notes and measurable improvement goals with optional due dates and links to a selected game/position. On a saved-game board, **Coach note or goal** automatically attaches the current game and FEN. Mark entries open/done, review their details, or delete them. **Compare progress across reviewed games** summarizes saved classifications and repeated patterns for the exact Lichess username configured in the imported PGN headers.

Under **File → Configure AI coach**, select a coaching preset and default detail (Concise, Standard, or Detailed), then enter custom instructions if desired. The provider sees the current FEN and a square-by-square piece map, available PGN history, and matching Stockfish evidence when available. AI explanations are coaching suggestions; legal moves and engine results remain separately verifiable.

## Accessibility and responsiveness

All new workflows use standard wxPython controls with accessible names. The game, training, and repertoire boards expose each square and piece, legal destinations, and keyboard operation. Long duplicate scans and PGN imports run outside the UI thread; status text reports progress or failures. Use **File → Board keyboard shortcuts** for board controls and see the [shortcut guide](keyboard_shortcuts.md) for application-wide commands.
