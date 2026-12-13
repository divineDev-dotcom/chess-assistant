# Reliability audit

Audit date: 2026-12-13  
Source baseline: `v0.4.9` (`034e50b`), with the reliability changes in the Unreleased changelog section.

## Results

| Area | Checks performed | Result |
| --- | --- | --- |
| Chess rules, evaluation, move classification, and variations | `test_game_analysis.py`, `test_chess_data.py`, `test_variations.py`, and full suite | Passed |
| Local engines and Maia integration | `test_engine.py`, `test_player_style.py`, engine UI tests, packaged Stockfish and Maia runtime smoke checks | Passed; Stockfish returned legal lines and Maia downloaded its first-run 5M weights and returned ranked legal moves |
| Cloud engine and AI coach adapters | Engine, AI coach, credential, and UI tests, loopback HTTP protocol check, and one live provider request | AI provider and engine-context commentary passed live; cloud engine protocol and score orientation passed loopback checks; no external cloud engine is configured in this profile |
| Lichess imports, studies, broadcasts, live feeds, and recording | Unit suite plus live public game, broadcast, TV feed, Masters, puzzle, authenticated account, and own-game stream checks | Public and authenticated live-position feeds passed; a live stream lock defect was fixed and covered |
| PGN, SQLite library, training, lessons, and player models | Database, chess-data, player-style, and UI tests | Passed |
| Desktop UI and accessibility behavior | `test_wx_ui.py`, application and diagnostics tests | Passed in the current test environment; physical screen-reader/audio behavior was not tested |
| Website and release workflows | Production website build, workflow review, packaging tests, and public GitHub Actions/release APIs | Published `v0.4.9` CI, all three packaging jobs, release publication, and Pages deployment succeeded; current local site build passed |

## Live-service and packaged-runtime smoke checks

These checks were performed on 2026-12-13 using public/read-only endpoints and the local `v0.4.9` beta package:

- Lichess exported the previously supplied public game URL as PGN; the app parsed one game.
- The previously supplied FIDE World Championship broadcast URL now returns HTTP 404 from Lichess. A currently active round discovered from Lichess' public broadcast API exported **23 games**, and exporting one of those games by its `GameURL` returned one valid PGN. The active round stream itself requires an authenticated `study:read` token in this app and was not exercised without one.
- The public Lichess TV/game stream connected and supplied a valid live FEN.
- The saved Lichess token authenticated the active-game check and opened the active own-game Board stream. The event normalizer produced three position updates. This check only read board state; it did not submit a move or request analysis.
- Lichess Masters Explorer returned live opening counts and legal top moves for the starting position. The daily puzzle endpoint returned a puzzle whose setup and solution moves validated.
- Packaged Stockfish 19 started as a subprocess and returned three legal candidates at depth 8.
- The packaged Maia-3 5M UCI binary downloaded its official checkpoint into a disposable cache and returned three legal ranked moves. First startup, checkpoint download, and prediction took about 25 seconds on this audit machine; later use should reuse the cached weights.
- One live AI call using the saved OpenAI-compatible provider settings received the actual Stockfish candidate lines and returned a 13-word commentary. That response synthesized successfully through the configured Piper HFC female voice into a 22.05 kHz WAV; audio playback was not triggered.
- The packaged desktop executable remained running through startup and created a fresh SQLite database under an isolated temporary profile; it was then closed.
- A streaming import stress check parsed and saved **10,000 PGN games / 40,000 plies** through 100 bounded SQLite batches in about 14 seconds, reopened the database, and found all 10,000 matching positions. Temporary test data was removed.
- GitHub's public Actions API reports the `v0.4.9` release workflow, the three Windows packaging jobs, the CI verification job, and Pages deployment as successful. The release contains all three expected ZIP variants. The configured production site and its six routes plus sitemap returned HTTP 200; its built JavaScript contains a configured Formspree endpoint. The form was not submitted.

## Defect fixed

Both Lichess live stream readers held the process-wide HTTP request lock while waiting for the next stream line. A long-running game or broadcast stream could therefore block unrelated Lichess requests from other application features. The lock now covers connection setup only; the stream response still has its own close/cancel guard. A regression test blocks a stream read and verifies another Lichess request can acquire the global lock. The test covers both NDJSON game streams and broadcast PGN streams.

## Local verification

- `python -m pytest -q`: **254 passed**
- `python -m ruff check --select F src tests tools`: **passed**
- `python -m compileall -q src tools`: **passed**
- `npm run build` in `website/`: **passed**, including static page prerendering
- `git diff --check`: **passed**

## Remaining validation limits

- A live external cloud-engine provider was not exercised because no cloud engine is registered or selected in this profile. Its real HTTP request/NDJSON response path, move parsing, score orientation, and candidate creation passed against a local loopback HTTP server, in addition to the mocked cancellation and provider tests. Live AI coaching was tested once with saved provider settings and Stockfish context; broader presets, error handling, and sustained scheduling rely on the passing mocked/UI regression tests.
- Maia's first-run download and 5M inference path succeeded. Larger 23M/79M variants were not separately downloaded or benchmarked; startup time and CPU load vary by machine. The official model instructions state that first use fetches and locally caches weights; this audit reproduced that path.
- Piper synthesis completed locally as the final AI-commentary stage, but playback and screen-reader announcement routing still need an interactive Windows check with the intended screen reader running. Passing UI tests cannot establish that audio sounds correct on the user's system.
- The hosted CI verification and all three Windows package jobs succeeded for audit commit `de5f75f` ([workflow run](https://github.com/divineDev-dotcom/chess-assistant/actions/runs/49139273188)). The `v0.4.9` release and Pages deployment had also succeeded; this audit did not change website source.

The automated suite is green after the fix. These limits mean the integrations are regression-tested, but a public beta should still receive a short end-to-end smoke test on a clean Windows machine before being described as fully verified.
