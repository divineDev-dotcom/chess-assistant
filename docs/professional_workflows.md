# Professional chess workflows

Chess Assistant combines a searchable game library, study repertoire, training exercises, event tracking, and personal coaching in one keyboard-operated desktop app. Main tools are in the **File** menu; game review and position-specific actions are also available on each saved-game board.

## Dashboard and library

The main workspace opens on the game library. Its overview cards show saved games, distinct players, reviewed games, saved repertoire lines, training exercises, and events. **Workspace dashboard** adds live connection and engine state with one-click access to import, repertoire, training, and tournament tools. The library search matches player names, opening names, and ECO codes; **Filters…** adds result, date, rating, time control, player color, tag, collection, tournament, and sort options. Use **Next 200 games** and **Previous 200 games** to move through large result sets. Select one or more rows to export/compare games, organize tags and collections, or open a game with Enter.

Use **Compare players…** to choose or type two PGN player names. The report compares each player's imported results, average recorded rating, most frequent opening labels, and the direct head-to-head record. It reflects the games present in this library.

## Professional game review

1. Import or select a game and open it on the board.
2. Choose **File → Game analysis thresholds** to set the whole-game Stockfish depth and inaccuracy, mistake, and blunder thresholds.
3. Choose **Analyze whole game** or **Create AI + Stockfish report**. Reports reuse a complete saved review at its recorded depth or run a fresh review at the configured depth.
4. Open **Whole-game review** to inspect move classifications and the evaluation timeline. For the combined report, choose **Export PDF** after reviewing the text.

Reports identify the strongest engine moments, missed winning opportunities, and score changes. Each move's loss compares fixed-depth Stockfish evaluations from White's perspective before and after the move, then reverses the direction for Black. Phase labels are practical heuristics: positions with 15 or fewer points of non-pawn material are endgames; otherwise positions through full move 12 are openings, with later positions classed as middlegames. The phase accuracy index is `100 × exp(-centipawn loss / 300)`, averaged over moves with numeric scores. These are navigation aids, not formal ECO/tablebase classifications, official player ratings, or win probabilities. Engine thresholds are estimates at the selected depth, so verify critical lines on the board.

## Opening preparation

- **Opening performance from saved games…** summarizes your results from imported games and recognizes openings from their moves when PGN tags are absent. If no account name is configured, enter the exact player name from your PGN headers. The report shows a clear import/configuration message when that player has no saved games.
- **My saved repertoire** on the main workspace opens lines you have saved. To build one, open a saved game, navigate to the end of your prepared line, and choose **Save opening line** on the board; enter the line name and the side it prepares. Or choose **Add line by SAN…** in My saved repertoire and enter a legal move sequence from the standard starting position. Standard move numbers such as `1. e4 e5 2. Nf3` and attached forms such as `1.e4` are accepted; every move is validated before saving.
- Search by opening name or ECO and filter to **White repertoire** or **Black repertoire**. Select a saved line to read its full SAN sequence, notes, and practice history. Choose **Edit preparation notes** to add plans, then **Practice selected line**. The board follows the opponent's saved moves automatically; play your moves using arrows and Enter on the source and destination squares. Wrong legal moves, completion, attempts, and elapsed time are tracked.
- **Tournament preparation and rounds → Prepare for opponent** summarizes imported games, colors, results, ratings, opening choices, and common early moves. Tendencies describe the imported sample and do not predict an opponent's next move.

## Game library organization

- Search by player/opening/ECO, then use **Filters…** (or **File → Filter saved games**) for result, dates, rating range, time control, player color, tags, collections, tournament, and sort order. Pages show up to 200 games; use **Next 200 games** and **Previous 200 games** to continue through large libraries.
- Select one or more games and choose **Tag and organize selected games**. Tags are searchable filters; collections provide named groups that can be filtered and exported by selecting their games.
- Choose **Find and merge duplicate games** to scan in the background. A match requires the same players, date, result, initial position, and complete mainline. Review a group before merging. The oldest record is kept; tags, collections, engine reviews, annotations, training links, repertoire links, and event links are preserved where possible. This operation removes redundant game rows and asks before each merge.
- Export selected games with **Export selected game(s) as PGN**. Use the normal library backup before large maintenance operations.

## Training workspace

After **Analyze whole game** finishes, Chess Assistant automatically creates up to 25 validated exercises from that game's saved Stockfish inaccuracies, mistakes, blunders, and missed wins. It uses the engine's strongest legal line and labels positions as Tactics, Calculation, or Endgame. Open **Training workspace** to practice them. **Generate from reviewed games** also finds exercises in older saved reviews. If it reports no exercises, analyze a game first or create one manually: on a saved-game board, navigate to a position and choose **Save training exercise**, select a theme, enter a short prompt, and provide a legal SAN solution line. The first move is scored; the remaining line is revealed after a correct move.

Open **File → Training workspace** to filter by theme, practice an exercise, review recent attempts, and compare total attempts, successes, and success rate. The exercise board uses the same accessible square names, arrow-key navigation, and Enter-to-move interaction as game replay.

## Guided chess course

Choose **Teach me** on the dashboard for the 31-lesson course. The lesson tree marks topics completed, available, or locked. Each subject starts with an available lesson; completing a lecture unlocks the next lesson in that subject. Read its explanation in the read-only pane, then start its board challenge. Use arrow keys to explore squares and Enter on a piece followed by its destination. Incorrect legal moves can be retried; correct moves and attempts are saved to the SQLite lesson-progress table. The course covers opening principles and main lines for the Italian, Ruy Lopez, Queen's Gambit, and Sicilian; middlegame plans and calculation; tactical patterns; and pawn, Lucena/Philidor rook, bishop, knight, and mixed-piece endings. The rules lesson links to FIDE's official Laws of Chess.

## Tournament preparation and round tracking

Open **File → Tournament preparation and rounds** and create an event with dates, venue/link, player, and notes. Add or update rounds with an opponent, color, result, status, notes, and optional linked game ID. Select a linked round to open its saved game board and post-game review; mark it reviewed when finished. Delete an event only after confirming; imported games remain in the library.

## Personal coaching and progress

**File → Personal coach notes and goals** stores notes and measurable improvement goals with optional due dates and links to a selected game/position. On a saved-game board, **Coach note or goal** automatically attaches the current game and FEN. Mark entries open/done, review their details, or delete them. **Compare progress across reviewed games** summarizes saved classifications and repeated patterns for the exact Lichess username configured in the imported PGN headers.

Under **File → Configure AI coach**, select a coaching preset and default detail (Concise, Standard, or Detailed), then enter custom instructions if desired. The provider sees the current FEN and a square-by-square piece map, available PGN history, and matching Stockfish evidence when available. AI explanations are coaching suggestions; legal moves and engine results remain separately verifiable.

For offline personalized study, open **Chess intelligence** from the dashboard or a saved-game board. It ranks Maia-3 human-like moves, incrementally learns from newly imported games for trained profiles, compares recent engine-reviewed performance with an earlier baseline, derives training themes and exercises from saved game reviews, and summarizes opponent and mistake patterns. Updates use a bounded pure-Python learner; see the [on-device ML guide](on_device_ml.md) for keyboard controls, privacy, and prediction limits.

## Accessibility and responsiveness

All new workflows use standard wxPython controls with accessible names. The game, training, and repertoire boards expose each square and piece, legal destinations, and keyboard operation. Long duplicate scans and PGN imports run outside the UI thread; status text reports progress or failures. Use **File → Board keyboard shortcuts** for board controls and see the [shortcut guide](keyboard_shortcuts.md) for application-wide commands.
