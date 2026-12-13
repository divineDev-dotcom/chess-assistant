# Feature map and connected workflows

Chess Assistant has several specialist workspaces, but work should carry forward between them. Start at the library or dashboard, then use the current board's command palette for position-specific actions.

## Find a feature

| Goal | Start here | Connected next steps |
| --- | --- | --- |
| Import and understand games | **File → Import PGN** or **Import Lichess game, study, or broadcast** | Open a game → review moves with Stockfish → create a report, exercise, repertoire line, coach note, or tournament link. |
| Review more of the library | **Games needing review** on the library or dashboard, or **Library → Show games needing Stockfish review** | Open an unreviewed game → analyze it → use its findings for a report, training exercise, repertoire line, or coach note. **Reviewed games** remains a separate filter for returning to completed analysis. |
| Research your game database | **Library → Search library by chess position**, **Player dossier and name aliases**, or **Search games by move motif** | Explore local next-move results, combine a player's alternate PGN names, inspect yearly/opening/opponent records, find tactical move patterns, and save reusable search/filter sets from the Library menu. |
| Play and follow games | **Library → Open position board editor**, the **Board editor** dashboard action, or **Play → Play a game against the engine**; use **Live Games → Monitor Lichess** for online feeds | The position editor accepts a legal FEN or one PGN game, loads PGN main-line moves, and opens the shared keyboard board with Stockfish, coach, commentary, Maia, voice input, and board shortcuts. Its Ctrl+K actions can open Chess intelligence and Study tools at the current position, save a training exercise or coach note, and save standard-start lines to My study lines. Local engine games can be saved to the library for review. |
| Prepare openings | **Study and Train → My study lines** or **Opening performance** | Save a line from a reviewed game with **Save opening line**. From Opening performance, select an opening and choose **Save selected theory line**. Open **My study lines** to add notes, practice it as either color, or open its final position on the full analysis board, then compare results in opening performance. |
| Study a position | **Study and Train → Study tools** | Fetch a Lichess puzzle, compare Masters and local games, read a book line, or bookmark a FEN; open the position on a board to analyze, annotate, practice, or save it. |
| Build training | **Study and Train → Training workspace** | Practice saved exercises or generate exercises from reviewed games. Each exercise links back to its source game and position when available. |
| Prepare for an event | **Study and Train → Tournament preparation and rounds** | Import pairings → prepare against an opponent from the library → link the saved round game → review it and track the result. |
| Track personal improvement | **Play and Analyze → Chess intelligence** or **Personal coach notes and goals** | Compare imported games, inspect player tendencies, train a local style model, review mistake patterns, and connect notes and goals to games or positions. |

## The current board is the action hub

On a saved-game board, **Ctrl+K** offers review navigation, variations, Stockfish analysis, annotations, reports, coaching history, opening repertoire, training exercises, study tools, position search, and coach notes. Commands that need an engine, selection, or saved data explain why they are unavailable. Imported PGN comments and Lichess arrow/square directives are shown on the board and spoken when their move is selected.

On a local engine game or monitored Lichess board, Ctrl+K exposes the actions available for that board. Live online games remain read-only; the app does not submit moves. Use the palette to discover configured shortcuts or run an action directly without leaving the board. From the dashboard, library, or Ctrl+K, **Board editor** opens the shared local board from the standard position or a validated FEN; moves can be played against the configured Stockfish, Maia, or player-style opponent and saved to the library.

## Navigate without hunting through tabs

- **Ctrl+K** searches commands, current-board actions, settings fields, and workspace actions. Enter runs the selected command; read-only results remain available in the palette.
- **Workspace dashboard** groups learning, play, review/library, improvement, and settings actions. Its recommendations adapt to saved games, reviews, exercises, events, and lesson progress.
- **Settings → Settings center** groups general/accessibility, Lichess/live, engine/analysis, AI coach, on-device intelligence, storage/library, and workspace settings.
- **Escape** returns from a board or modal workspace to its parent. Board-specific navigation and annotation keys are listed in [keyboard shortcuts](keyboard_shortcuts.md).

The main library and dashboard share **Learn and study**, **Play and analyze**, **Review and library**, and **Prepare and improve** group names. The dashboard adds **Settings and app** because it includes library metrics, recommendations, and application controls. Both expose **Games needing review** as a direct route into unreviewed PGNs.
