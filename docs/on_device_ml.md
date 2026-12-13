# On-device chess intelligence

Chess Assistant combines local move prediction, player-specific learning, review-based training suggestions, opponent preparation, and saved mistake-pattern reports. These tools run against games and positions in the local SQLite library. The portable Windows package includes Maia-3's CPU UCI executable. The model checkpoint is downloaded the first time a model is used and cached locally.

## Open the intelligence workspace

Choose **Chess intelligence** on the main workspace dashboard, or **Chess intelligence…** on a saved-game board. The game-board entry opens at the selected position and preserves its move history for Maia-3. The window uses standard keyboard navigation and named controls; its results area is a read-only multiline text control. Use Tab and Shift+Tab to move between the player picker, model controls, actions, and report. Every action also has a descriptive accessible name. Player-specific buttons stay disabled until an imported player is selected; **Predict from player model** also requires a current model and that player to move, and model training stays disabled until at least 50 games with moves are available. The same readiness appears in Ctrl+K. Targeted exercise creation and the player preparation, review, training-plan, and progress reports run in the background. While a report is running, the player picker and report buttons are disabled, and Ctrl+K shows the same unavailable state; completion or errors appear in the read-only report area.

## 1. Predict human-like moves with Maia-3

Maia-3 is an optional UCI engine that predicts human moves. It is different from Stockfish: its ranked moves represent human-like choices, not the strongest engine continuation. To enable it:

1. Open **Chess intelligence**. The portable build selects its bundled Maia-3 UCI executable automatically. Source builds can use the executable built with `tools/build_maia3_uci.ps1`, or an existing Maia-3 UCI launcher.
2. Choose a model and player rating. The **5M CPU model** is the recommended starting point. The 23M and 79M models use more memory and can be slower on a CPU.
3. Choose **Predict with Maia-3** on a saved-game position to list its human-like candidate moves. Or choose Maia-3 as the opponent in **F5 → Local game configuration**. During a local Maia-3 game, Stockfish evaluates Maia's legal candidates and the configured centipawn safety window can replace a candidate that is too far below the best engine line.

The first prediction downloads and caches the selected Maia checkpoint; later requests use the local cache. The UCI engine handshake and settings probe do not download or load model weights, so Maia can be configured while offline. An internet connection is needed for the first prediction unless the checkpoint is already cached. The UCI executable is built from the [official Maia-3 source](https://github.com/CSSLab/maia3) and is covered by AGPL-3.0; its license and pinned source commit ship in the package's Documentation folder. Model checkpoint files are not bundled. The official inference code retrieves them from Hugging Face on demand.

## 2. Train a player-specific bot

Import PGN games, then press **F5** and select a named player in the local-game setup. At least 50 usable games are required by the built-in lightweight player model. Choose **Create/update or configure selected bot…** to train or refresh it. The model learns from all imported main-line games for that player, and reports tendencies such as tactical/forcing play, central play, or piece activity. During a local game, Stockfish supplies legal candidate moves and evaluates their safety; the player model ranks only candidates inside the configured safety window.

The first model is created after you select **Create/update player model** (or press **Ctrl+Alt+P**) and have at least 50 usable games. On a board or in the Chess intelligence workspace, the training action stays disabled until 50 imported games with moves are available, and reports the current count; the background learner then verifies that at least 50 contain legal decisions for the player. After that, **automatic player learning** updates it as new games are imported. It uses a pure-Python online pairwise ranker, carries learned weights forward, and processes at most 100 games per background batch; large libraries are spread across batches so one import does not monopolize the CPU. Toggle this with **Ctrl+Alt+L** on a board or **Settings → Settings center → On-device intelligence**. If the imported history changes old games rather than appending new ones, use **Ctrl+Alt+P** for a full refresh. This is a compact preference model, not a neural recreation of a named grandmaster; the 50-game minimum is a usability threshold, not a guarantee of statistical confidence. Maia-3 predictions can be used alongside it to add a broader human-move prior.

## 3. Compare review progress over time

From a game board, press **Alt+U** to compare the selected player's recent reviewed games with their earlier baseline. The report summarizes average centipawn loss and the rate of critical moves from saved Stockfish reviews. It runs as a small SQLite aggregation; it does not start a new engine search or fit another model. It needs at least four reviewed games and is a descriptive trend, not a rating forecast. Opponent strength, time control, review depth, and sample size can affect the comparison. Since games can have different lengths, the report averages per-game loss summaries rather than treating the result as a controlled performance rating.

## 4. Get a personal training plan

Analyze the selected player's saved games with **Analyze whole game**. Then open Chess intelligence, choose that player, and select **Personal training plan**. The report summarizes available engine classifications, review counts, and openings. Choose **Create targeted exercises** to save exercises from that player's reviewed critical positions. Open **Training workspace** to practice them. Reports only use positions that have a saved Stockfish review; unreviewed games do not contribute.

## 5. Prepare against an opponent

Choose a player and select **Prepare against player**. The report summarizes the imported sample, colors, results, recorded ratings, common openings, and early move frequencies. These are descriptive historical statistics. A small sample, changing repertoire, or incomplete imports can make them less representative of future games.

## 6. Review mistake patterns

Select **Mistake pattern profile** to summarize saved inaccuracies, mistakes, blunders, missed wins, and evaluation losses. It reports only analyzed positions. From a saved-game board, it also compares the selected player's top style-model moves against saved Stockfish candidates at the current position and flags large evaluation gaps. This is a fixed-depth caution signal—not a probability that the player will make a mistake in a particular future position. Use the targeted-exercise action to practice reviewed critical positions.

## Accessible output and model limits

Every report is plain, selectable text in a read-only field; game boards announce the square, piece, and whose turn it is. Controls are reachable with normal Tab/Shift+Tab navigation and have accessible names. Maia's candidate list and the built-in model's relative percentages are predictions, not centipawn evaluations. Built-in percentages are normalized preference scores over the legal moves in that position and are not calibrated real-world probabilities. Use Stockfish's separate evaluation and principal variations to judge chess strength.

The portable package includes Maia's CPU UCI executable. Maia's first model download requires internet access; Chess Assistant's built-in player model, saved reports, and training recommendations do not require Maia, a GPU, a cloud account, or hosted AI service.

## Run these tools from a game board

You can request intelligence while the saved-game review, local Stockfish game, or live board has focus. The shortcuts speak the result and place it in that board's analysis output, so you do not have to leave the board to run each report:

- **Alt+I** opens the Chess intelligence tools and reports at the current position. Configure Maia-3 and automatic model updates in **Settings → Settings center → On-device intelligence**.
- **Alt+M** predicts the current side's human-like moves with the saved Maia-3 settings.
- **Ctrl+Alt+M** toggles automatic Maia predictions when the board position changes. The setting is remembered. Turn it off with the same shortcut.
- **Ctrl+Shift+P** predicts the current player's likely moves from their trained local model.
- **Ctrl+Alt+P** trains or updates the current player's model in the background. At least 50 usable imported games are required; completion or errors are announced on the board.
- **Ctrl+Alt+L** turns automatic updates of trained player models on or off; updates run after imports in bounded background batches.
- **Alt+U** compares recent and earlier saved-review performance for the player whose turn it is.
- **Alt+T** reads that player's review-based training plan; **Alt+X** creates targeted exercises from their reviewed critical positions.
- **Alt+Shift+X** opens Training workspace filtered to exercises where the current player-to-move is to move; **Practice player's exercises** in the Chess intelligence workspace opens the same view for the selected player.
- **Alt+O** reads opponent-preparation statistics; **Alt+E** reads their saved mistake profile.

The player-specific shortcuts identify the player whose turn it is from the saved game or live game. They use only games and engine reviews already in your local library. If a matching player model is missing or stale, train it with **Ctrl+Alt+P**. You can change all bindings in **Settings → Settings center → General & access tab → Chessboard keyboard shortcuts**. The training workspace and Teach Me lesson boards continue to disable engine and live-game analysis commands.

Press **Shift+C** from the board to toggle AI move commentary for a saved review, local Stockfish game, or monitored Lichess game. This is separate from Maia move predictions; use **Ctrl+Alt+M** to toggle Maia's automatic move ranking.
