# Project status and roadmap

## Current scope

- Standalone Windows wxPython app with accessible controls and configurable board/global shortcuts.
- Bundled Stockfish subprocess, local play, analysis, candidate lines, and game review.
- Direct Lichess game, study, broadcast, history, and live feed integration.
- SQLite game library, large PGN imports, filters, backups, openings, and historical summaries.
- Lichess study center with puzzle-to-training integration, Masters Explorer versus local position statistics, accessible text/EPUB/PGN book reading, validated board positions, and FEN bookmarks.
- Tournament event/round tracking, opponent preparation, game tags/collections, and duplicate review/merge.
- Searchable White/Black repertoire lines with notes, board-based line rehearsal, and recorded practice progress.
- Themed tactics/endgame training exercises with saved FEN/solution lines and attempt history.
- Persistent personal coaching notes/goals and progress comparison across reviewed games.
- Whole-game reviews with configurable depth/thresholds and opening/middlegame/endgame phase summaries.
- Configurable OpenAI-compatible Chat Completions coaching.
- Portable Windows ZIP built in CI and attached to published releases.

## Migration decisions

The standalone application uses standard Windows-accessible controls and lets users choose Piper, NVDA, or Windows SAPI for app-generated announcements. Fresh installs default to Piper; AI move commentary always uses the bundled Piper voice. Native screen-reader focus announcements remain controlled by the active screen reader. Browser extension, native messaging, browser-page imports, and background window monitoring are outside the standalone architecture. Lichess data comes from direct official API calls.

## Follow-up work

- Validate portable builds and keyboard/screen-reader behavior on supported Windows configurations.
- Extend book support with image-diagram recognition/manual correction tools, PDF extraction, and chapter/page bookmarks; add richer variation editing and visible/screen-reader-equivalent board arrows and square marks.
- Pursue a supported Chess-Results data interface before adding direct fetching; current tournament pairings integrate through downloaded CSV/XLSX exports and conservative game matching.
- Measure launch time, memory, bulk import throughput, and live feed responsiveness in packaged builds.
- Consider signed installer and update delivery after portable distribution is established.
- Continue improving database and engine responsiveness without blocking the UI.
- Validate the new professional study and library workflows with a large real-world PGN collection and screen-reader-only navigation.
