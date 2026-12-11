# Changelog

Notable changes to Chess Assistant are recorded here.

## 0.4.9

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
