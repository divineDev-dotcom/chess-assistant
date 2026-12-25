# Changelog

Notable changes to Chess Assistant are recorded here.

## 0.4.16 - 2026-12-25

- Add proof-game training generated from critical positions in reviewed standard-start games. Practice both sides from the initial board and reach the saved target in the exact number of individual moves.
- Add Ctrl+Left and Ctrl+Right to switch between the read-only target position and the playable reconstruction board; keep Shift+Left and Shift+Right for PGN variations.
- Add proof-game move-count hints, progressive recorded-line clues, solution reading, restart, and saved success/failure history. Other legal move orders count when they reach the same target position in the required number of moves.
- Skip reviewed source lines that require underpromotion because the training board promotes to a queen, and validate proof attempts before saving them.
- Show proof-game instructions in the training workspace, command palette, keyboard guide, and user manual.

## 0.4.15 - 2026-12-15

- Restore configurable previous and next move shortcuts in Board Editor, including navigation through alternate study branches and command palette actions.
- Keep saved-game navigation responsive by delaying automatic position work until navigation pauses and avoiding competing position analysis during whole-game reviews.
- Make Board Editor a manual two-color study board. Engines analyze without making replies, and annotated PGN studies can be saved repeatedly or exported with their variations.
- Reduce redundant native square updates and cache board shortcut bindings between settings changes.

## 0.4.14 - 2026-12-15

- Keep Shift+V voice capture active through key-repeat events and process moves on release; add correctly spaced spoken square phrases, piece names, source-square disambiguation, promotions, captures, and castling.
- Enable voice moves on every editable board and route recognized moves through each board's legal-move handler.
- Make Ctrl+Up/Down switch between Board and Actions views in Stockfish games and the board editor.
- Import Lichess tournament overview, round, and game broadcast links through the matching official PGN API endpoints; select game-specific exports using both round and game IDs.
- Find Chess-Results pairing tables below title rows and explain when a downloaded Starting rank spreadsheet contains players but no pairings.

## 0.4.13 - 2026-12-14

- Keep SQLite at schema 14 while storing additive aliases and saved searches; safely normalize known schema-15 libraries for Chess Assistant 0.4.9 compatibility and retain restore support for schema-15 backups.
- Route Ctrl+Up/Down view switching through the focused chessboard and fix arrow-key navigation between PGN branches.
- Automatically review and save every move when opening games with missing, incomplete, or lower-depth reviews; reuse complete reviews at the configured depth.
- Weight player progress reports by reviewed moves and exclude mate-only evaluations from centipawn averages.

## 0.4.12 - 2026-12-14

- Update accessibility regression coverage for concise-by-default legal-move announcements and persistence of the selected app voice.

## 0.4.11 - 2026-12-14

- Add a saved app announcement voice choice: Piper by default, NVDA's configured voice, or Windows SAPI; route speech through a background worker and keep AI commentary on Piper.
- Bundle the Windows COM speech dependency in standalone builds and document voice selection, fallbacks, and screen-reader focus behavior.
- Keep board navigation concise by default with an option to speak legal destinations; avoid redundant square-control updates and full layouts on ordinary moves.
- Release the shared Lichess HTTP request lock while live game and broadcast streams wait for updates, so other Lichess integrations remain responsive; add concurrent-request regression coverage.
- Add the integrations and reliability audit with live-service, packaged-runtime, and large-library verification results and remaining validation limits.

## 0.4.10 - 2026-12-14

- Expand the game library with saved and reusable filter sets, explicit player-name aliases and dossiers, local continuation-tree results, and background searches for main-line chess motifs; add a SQLite migration and regression tests.
- Add Board Editor FEN/PGN paste support and load actions to the board and Ctrl+K palette.

## 0.4.9 - 2026-12-13

- Add selectable local UCI and Lichess registered cloud-engine analysis. The app tests remote engines before connecting and stores their client secret in Windows Credential Manager.
- Build three Windows release packages in CI and tagged releases: Stockfish plus Maia-3, Stockfish without Maia-3, and neither bundled engine.
- Add an accessible React project website with direct latest-release downloads, the Markdown user guide and changelog, a Formspree-ready contact form, and GitHub Pages deployment.
- Connect the shared local board editor to the current-position workflows: open Chess intelligence, save an exercise or standard-start repertoire line, attach a coach note, and launch Study tools at the exact FEN through Ctrl+K.
- Prevent delayed Chess intelligence reports from touching a destroyed game window, and wrap live engine status inside the dashboard viewport.
- Add a CI check for unused and undefined Python names, clean its existing findings, and fix the nested My study lines analysis route.
- Make the main library and dashboard reflow their metric cards and workspace actions for compact displays; keep long status/errors readable in a wrapping output and Ctrl+K, and audit main-window control labels and command coverage.
- Synchronize Chess intelligence's player-specific buttons with the profile/model readiness shown in Ctrl+K, and run targeted exercise generation asynchronously with matching busy state.
- Run player-specific preparation, review, training-plan, and progress reports in the background while showing matching busy and disabled states in the workspace and Ctrl+K.
- Make dashboard library metrics actionable: browse games, compare players, inspect engine-reviewed games, open repertoire and training, and reach events or lessons directly from their cards.
- Add a non-blocking, library-aware next-step action to the main window and reuse the cached recent-game/recording summary in the dashboard.
- Group the main library's launch buttons under **Learn and study** and **Play and preparation**, add direct Lichess monitoring access, and keep every button reachable through Ctrl+K's main-window route.
- Add data-aware dashboard next steps that connect an empty library to PGN import, saved reviews to generated training, and imported games to repertoire building; expose the same suggestions in Ctrl+K.
- List Maia, player-style, learning, progress, training-plan, exercise, opponent-preparation, and mistake-profile actions directly in saved-game, local-game, and monitored live-board command centers; show readiness reasons and configured shortcuts while keeping the board open.
- Disable board-level player-style training until at least 50 imported games with moves are available for the side to move, and show the available count and remaining import requirement.
- Share player-model training eligibility and game-count feedback between board shortcuts, the Chess intelligence workspace, and its Ctrl+K actions.
- Connect opponent review exercises to practice: filter Training workspace by player-to-move, generate reviewed exercises only for that player, and open the filtered workspace directly from a board or Chess intelligence.
- Run board and study-workspace close actions after dismissing Ctrl+K, so a child command window cannot outlive the board it closes.
- Keep repertoire practice, note editing, and deletion unavailable until a saved line is selected, including after filters change.
- Keep training practice, deletion, and source-game review actions synchronized with the filtered exercise selection.
- Keep Study tools actions synchronized with their loaded puzzle, Masters moves, book positions/lines, and bookmarks; failed lookups no longer leave stale actions enabled.
- Disable empty Study tools result selectors and inputs while background requests run, then restore only selectors backed by valid results.
- Speed up board navigation by accepting repeated arrow keydown events, updating only changed square highlights, and caching legal destinations; keep square focus speech to the square, piece, and legal destinations without repeating selection announcements on Space.
- Mark **Ask AI coach** unavailable in Ctrl+K until both the configured model and saved credential are present; the command explains the missing setup without displaying secret values.
- Keep board command availability synchronized with the underlying action buttons during active analysis, coach requests, and study selection changes.
- Explain why Ctrl+K library actions are disabled, including the exact number of saved games required and whether filters can be cleared.
- Group Ctrl+K results by workflow in a stable order, with actions alphabetized inside each group and matching workflow filters.
- Correct the Lichess puzzle handoff: apply the API's initial opponent move before displaying the position, and save only the learner's answer line for hints and training.
- Add searchable **Read:** commands in Ctrl+K for named read-only outputs across workspaces and settings, displaying the current report, analysis, status, or storage text without closing the current board or dialog.
- Organize Ctrl+K command details and the live read-only board/application snapshot into named, screen-reader accessible tabs, keeping both available inside the same command center while the board remains open.
- Add a Storage & library page to the tabbed Settings Center with a read-only active database path, integrity and record counts, plus direct library-location, backup, restore, and maintenance workflows.
- Run the Storage & library health summary in a worker thread and exclude read-only outputs from unsaved-settings detection. Masked credentials use presence-only snapshots, so entered keys trigger the unsaved warning without retaining their text.
- Validate saved study-bookmark FENs before listing or opening them; skip malformed records without rewriting the user's saved data, and keep the Open action disabled when no legal bookmarks remain.
- Accept common tournament score-sheet draw values (`1/2` and `½`) and enable game matching only when an unlinked played or reviewed round exists.

- Scale chessboard squares and piece glyphs to the available workspace size, so boards remain usable in compact windows and return to full size when space is available.
- Cap all fixed-size accessible dialogs to the active display's work area, including learning, study, training, game review, and tournament workspaces.
- Mark disabled Settings Center fields as unavailable in Ctrl+K, matching field-command availability to the control's actual enabled state.
- Refresh command labels and availability with the live context snapshot, redrawing the result list only when visible command state changes.
- Include local-game configuration, both clocks, current evaluation, move history, and formatted engine candidate lines in the Ctrl+K context; compute last-move SAN from the position before that move.
- Link saved tournament URLs directly from the tournament desk and Ctrl+K to the official event page, with URL validation and readiness-aware availability.
- Use identical command labels for the tournament desk's direct actions and its visible buttons, preventing duplicate Ctrl+K entries.
- Make Ctrl+K search and focus named editable fields in the main library window, including game search and filters, as well as fields in dialogs and settings.
- Let Maia complete UCI readiness probes without loading or downloading its checkpoint; weights are resolved lazily on the first prediction, and the CI build verifies this offline handshake.
- Import Chess-Results and organizer pairing exports into tournament rounds, then match imported PGNs using player, opponent, event dates, color, and result; ambiguous matches remain unlinked for review.
- Keep all menu actions discoverable in Ctrl+K, show unavailable states without running them, and synchronize selection-dependent library menu actions with contextual buttons.
- Close the nested command center before commands that dismiss their owning settings, lesson-practice, or recording workspace, preventing stale modal focus and window ownership.
- Deduplicate the local-engine board's AI-commentary command and show its configured Shift+C shortcut with the current on/off action label.
- Consolidate manual-recording controls in the board's command-center section, eliminating repeated pause/finish/close actions and marking move entry unavailable while recording is paused.
- Add an accessibility-name regression audit for primary workspaces and use direct wx tree item data for lesson selection.
- Extend the primary accessibility audit to file/directory pickers, notebook pages, gauges, and list boxes in addition to form fields and buttons.
- Catch command-center callback and stale-menu failures, safely redact credentials, and report the failure in app status and screen-reader speech instead of opening an unhandled UI error.
- Give workflow actions unique stable command IDs even when they share a handler with different arguments, preventing selection restoration from choosing another action.
- Save each Settings Center tab's SQLite preferences atomically, so one invalid form rolls back earlier writes instead of leaving a partially applied tab.
- Warn before closing the Settings Center or navigating to another workspace with unsaved tab edits; successful per-tab saves reset only that tab's dirty state.
- Make Ctrl+K settings-tab commands switch the existing Settings Center when already open, preserving pending edits and avoiding nested copies.
- Refresh Ctrl+K action labels and availability after board actions, and revalidate the selected action immediately before it runs so live state changes cannot leave stale toggle choices.
- Include all Lichess/live switches and announcement frequency in the same atomic tab save as account settings; apply runtime effects only after the database commit succeeds.
- Apply Lichess/live runtime actions only for switches that changed, so saving announcement frequency does not restart live engine requests or repeat status speech.
- Fit the workspace dashboard to the active display's usable area and make dashboard sections scrollable on smaller screens, including the live-board view.
- Handle Page Up and Page Down explicitly to scroll dashboard sections while preserving the report text field's own paging behavior.
- Remove the duplicate dashboard launcher from the library quick actions and remove a redundant, misleading duplicate connection-status sentence from the dashboard report.
- Include all populated board analysis, AI commentary, and workspace status boxes in the Ctrl+K read-only context, with clear labels and a size cap for responsive refreshes.
- Discover additional read-only workspace text boxes automatically, so new feature panels appear in Ctrl+K context without adding per-panel field mappings.
- Make the accessibility/command-center UI audit instantiate every concrete AccessibleDialog subclass, including saved-game review, opening explorer, and read-only report dialogs.
- Exclude password-style read-only controls from automatically collected command-center context and add a regression test for masked values.
- Reorganize the main navigation into File, Library, Play and Analyze, Study and Train, Live Games, Settings, and Help workflows; add direct home-screen actions for lessons, study tools, engine play, training, analysis, and the dashboard.
- Add a Ctrl+K command finder for searching all menu commands by action or workflow, showing unavailable requirements, and running available results from the keyboard.
- Make the same configurable command finder available from game, live, training, lesson, recording, repertoire-practice, and opening-reference boards.
- Group Chess intelligence actions by prediction, training/practice, and player preparation/report workflows.
- Group Study tools into Lichess puzzles, position exploration, chess books, and bookmarks while keeping its keyboard-first actions and accessible board handoffs.
- Add a command finder action to the dashboard and wrap its quick actions for narrower windows, so app workflows can be launched from the workspace overview.
- Add selection-aware actions directly below the game library for opening/reviewing, AI and engine reports, multi-game comparison, tagging/organization, PGN export, and opponent preparation; actions update with single or multiple selections.
- Upgrade Ctrl+K into a searchable command center with workflow filters, selected-action descriptions, a live read-only board/analysis/status pane, direct current-board commands, and main-window controls.
- Expose saved-game report/coaching-history/close actions and manual-recording move, legal-move, pause, finish, and save-close actions from the same contextual command center.
- Expose every Settings Center action in Ctrl+K, including configured-engine verification, dashboard, and diagnostics navigation.
- Add all on-device Chess Intelligence actions to its contextual command finder with selected-player, model, turn, and Maia executable readiness checks.
- Show the current live commentary, announcements, and live Stockfish preference states in the command center context; label board commentary actions with the state they will switch to.
- Add a Close current workspace command to modal dialogs that do not have their own safe close action, while preserving recording, study, and board-specific cleanup handlers.
- Expand the live command-center context with verified feed type, player color, update count, clocks, candidate lines, and commentary; verify batching and pagination with a 1,050-game database regression.
- Show configured shortcuts in Ctrl+K results and details, allow searching by shortcuts and common chess terms, and include saved game headers and match details in the read-only context panel.
- Include main-library button-only workflows in Ctrl+K, such as opening the selected game, comparing players, focusing search, and paging results, with availability based on the current selection/page.
- Expand interactive-control accessibility checks across settings, tournament, recording, training, opening, and coach forms; handle PGN variation views with no alternate branches without a wx assertion.
- Keep the dashboard live board open while launching Ctrl+K and expose live-game analysis/navigation commands there; expose the monitored game's keyboard actions from Ctrl+K in the main library as well.
- Complete board-local Ctrl+K parity for local Stockfish play and saved-game review: expose analyze/best/candidates/evaluation/play-best, saved review, live analysis start/stop, and live refresh intervals without leaving the board.
- Route every legacy settings menu entry into the matching tab of the Settings Center, including speech, move/position announcements, keyboard shortcuts, engine, Lichess, and AI configuration.
- Make the command center available from Study tools and expose puzzle, Masters/local database, book, and bookmark actions with current-FEN context and readiness-aware availability.
- Add all dashboard quick actions to its Ctrl+K command center, honoring each button's enabled state and preserving the dashboard-to-workspace navigation flow.
- Bind the configured Ctrl+K command-center shortcut across modal application workspaces so users can leave to another feature or setting from any dialog; guard against recursively opening the palette from itself.
- Add direct Ctrl+K actions for Teach me, Training, repertoire, opening explorer, local opponent-model training, position search, and tournament workflows, with selection and task-state availability.
- Extend workflow commands to coach journal, tag/collection organization, duplicate merging, opening theory navigation, game filters, and PDF report export; include the active report/notes text in the read-only context pane.
- Route board shortcut buttons into the unified General & access settings tab; expose save-current-tab and engine probe actions directly when Ctrl+K is opened from Settings Center.
- Add local-game setup controls to Ctrl+K, including start with the current settings and train/configure the selected Maia or player-style bot; include the selected opponent/model status in context.
- Add direct command-center access to board analysis, evaluation, candidates, move navigation, local-game clock/commentary, study handoffs, annotations, training saves, position search, and coach actions when those actions are supported by the current board.
- Add a tabbed Settings center that embeds the actual General/accessibility/shortcut, Lichess/live, engine/analysis, and AI controls, with per-tab validation and save support.
- Route the older engine, AI, Lichess, speech, and shortcut menu entry points into the matching Settings-center tab, so those workflows share one editable settings interface.
- Keep the live-announcement switch only in Lichess & live settings, removing its duplicate from General & access to avoid conflicting values.
- Add an On-device intelligence settings tab for Maia-3 model/executable/rating and automatic prediction/learning preferences; replace the separate auto-learning menu toggle and Maia form with direct links to the shared controls.
- Add a guarded app restart command to the command center; it refuses to interrupt active boards or long-running library work and asks before restarting.
- Add direct Ctrl+Shift+R/C/G/E/T library shortcuts for selected-game reports, comparisons, organizing, export, and opponent preparation; retain Enter for opening a selected game.
- Group saved-game board actions into named analysis, review, study/improvement, and navigation sections; label position-navigation controls for screen readers.
- Connect training exercises back to their originating game and position, and let Enter on a selected exercise or repertoire line launch practice.
- Add a direct transition from a fetched Lichess puzzle to its saved exercise on the shared training board.
- Add accessible menu assertions covering the new workflow grouping and document where users can find each feature.
- Add a keyboard-first study center for Lichess daily/ID puzzles with verified solution lines, progressive hints, duplicate-safe saves to the training workspace, and integrated Masters Explorer/local-library position and next-move trees.
- Add accessible EPUB, HTML, UTF-8 text, and PGN book reading with PGN variation/comment extraction, image alt text, validated playable positions, direct board opening, and persistent FEN bookmarks.
- Parse legal numbered SAN and Unicode figurine lines from text, HTML, and EPUB; review PGN branches or practice a selected line as White or Black directly on the accessible board.
- Preserve HTML book image alt text and parse numbered move lines from validated printed FEN positions.
- Keep first-use Maia checkpoints under the selected Chess Assistant/NVDA profile by default while honoring a custom `HF_HOME` cache.
- Upgrade the SQLite library with FTS5 prefix search and insert/update/delete synchronization, indexed date/rating/result filters, and per-game deduplication in local next-move statistics. Older SQLite builds fall back to parameterized text search.
- Support configurable UCI engines across analysis, live monitoring, review, and local play. Probe engine identity/options, configure validated engine-specific UCI settings, clamp resource options, and handle engines without MultiPV.
- Add the configurable T board shortcut for an accessible, side-to-move local-library move tree across review, local play, recording, monitored games, and practice boards.
- Match position searches and player-style lookups across equivalent FEN en-passant fields when no legal en-passant capture exists, while preserving distinctions when the right is actually legal.
- Add saved PGN text comments and colored arrow/square annotations with visible board marks, square-level spoken descriptions, and a configurable board shortcut; add validated organizer CSV/XLSX round-sheet imports with preview and player-side inference.
- Document study-center shortcuts, engine setup, local book formats, remote lookup behavior, and current scanned-diagram/PDF limitations.

### Calculation and model reliability

- Add bundled CPU Maia-3 inference and a lightweight player-style model that can learn incrementally from newly imported games; document its data requirements and confidence limits.
- Add review-based progress trends, player-specific training plans, mistake profiles, targeted exercises, and opponent preparation using the local game library.
- Keep full move history during game review so automatic repetition draws are evaluated correctly; apply position-search Elo ranges to one player's rating and reject invalid numeric filters.
- Fix a diagnostics fallback that could fail when Python could not inspect a module specification; add regression coverage for these calculation and reliability cases.
- Refresh the architecture, workflow, ML, and user documentation for the bundled runtime and clearly describe estimates and model limitations.

## 0.4.8

- Validate the packaged version against GitHub refs only for tag builds, allowing normal branch CI builds to package the application.

## 0.4.7

- Fix AI coaching response handling and SDK loading, preserve PGN opening tags in repertoire reports, and accept full 12-character Lichess game links while using public IDs for API calls.
- Make schema upgrades safe when existing databases already contain later migration objects; update accessibility and library expectations to match the current interface.
- Keep package installation compatible with current setuptools by using the SPDX license declaration without the superseded license classifier.

## 0.4.6

- Remove the obsolete license classifier that caused modern setuptools to reject package installation in GitHub Actions.

## 0.4.5

- Expose every form field's accessible name, role, and value directly through Windows MSAA/UI Automation, and use nearby labels as field descriptions.
- Keep general board shortcuts available in Teach Me and training while withholding Stockfish-only actions; add Alt+piece and Alt+file board navigation.
- Hide or reject saved training exercises with invalid positions or illegal solution lines.
- Fix lesson activation on Enter and handle wxPython's string-valued tree item data without crashing.
- Explain invalid Lichess broadcast round and game ID lengths instead of showing a generic URL error.
- Add the canonical GitHub repository, issue, and release URLs to project metadata and documentation; publish Windows releases from version-tag pushes.

## 0.4.4

- Expand the chess course to 31 lessons with opening main lines, middlegame planning and calculation, additional tactics, and specialized rook, bishop, knight, and mixed-piece endgames.
- Keep course progression within each subject so completed foundational lessons remain saved and new lecture sections can be started independently.
- Require wxPython in the packaging environment and explicitly collect the wx runtime so a successful release build cannot omit the desktop interface.
- Use `%APPDATA%\ChessAssistant` for new profiles while retaining existing `%APPDATA%\NVDAChessAssistant` data and credentials in place.
- Standardize AI configuration on an OpenAI-compatible Chat Completions API and keep the package version aligned with the Lichess User-Agent.
- Refresh the README and repository guidance with the production project name and accessibility information.

## 0.4.3

- Add a dashboard chess-teaching workspace with 19 sequenced lessons and accessible move challenges.
- Save answer counts and completions in SQLite; completing a lesson unlocks the next topic.
- Add retry, progress feedback, move/error/completion sounds, and course completion on the dashboard.

## 0.4.2

- Fix opponent preparation when imported move histories need frequency counts.
- Fix empty opening-performance views and request the player's exact PGN name when it is not configured.
- Generate validated training exercises automatically from saved Stockfish critical-move reviews and add a manual generation action.
- Skip incomplete Stockfish candidate records that do not include a score instead of failing whole-game review.

## 0.4.1

- Redesign the main workspace with a clearer library header, study tool shortcuts, and asynchronous library overview cards.
- Add whole-library player record comparison alongside selected-game comparison and paged game search.
- Clarify the saved repertoire workflow, support direct SAN line entry, and simplify the line details and practice view.
- Update the professional workflows and user guides to match the dashboard, player comparison, and repertoire controls.

## 0.4.0

- Add professional review controls with configurable engine depth, move-loss thresholds, game-phase summaries, and critical-moment explanations.
- Add repertoire notes and board-based line practice with session statistics and imported opponent tendencies.
- Add large-library tags, collections, tournament filters, and duplicate scanning with related study data preservation.
- Add a themed training workspace with saved positions, legal-move exercises, attempt history, and success tracking.
- Add tournament rounds, linked post-game review, opponent preparation, and a personal coach journal with progress comparisons.
- Add an adjustable AI coaching detail level and document the new workflows and shortcuts.

## 0.3.0

- Deliver the standalone, keyboard-first Windows desktop app and portable x64 package.
- Include accessible chessboards, local Stockfish play and analysis, the SQLite PGN library, and direct Lichess game/study/broadcast integration.
- Add optional AI coaching and commentary, offline voice input, and Piper HFC Female English (US) speech.
- Add opening repertoire summaries, detailed AI and Stockfish game reports, and PDF export.
- Group dashboard quick actions by Learn and study, Play and preparation, Library and events, and Live games so workspace entry points follow the app workflow structure.
- Add direct Settings Center and Diagnostics launchers to the dashboard and expose both through its Ctrl+K quick actions.
- Connect reviewed-game counts to actual library results with a one-step Reviewed games action and all/reviewed/unreviewed engine-review filters.
- Add a direct Game library route from the dashboard and Ctrl+K so the overview can return to saved-game search without an ambiguous close action.
- Show active search and filter criteria above the library results, with a direct clear-filter action that preserves search text; include the summary in Ctrl+K context.
- Size and center the main library window within the active monitor work area so the game list and controls fit on shorter displays.
- Distinguish a first-run empty library from a filtered no-results list, with specific PGN/Lichess import or search/reset guidance.
