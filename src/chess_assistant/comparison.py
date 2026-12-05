"""Evidence-based comparison reports for selected games in the local library."""

from __future__ import annotations

from collections import Counter, defaultdict

import chess


def build_game_comparison_report(database, game_ids: list[int], username: str = "") -> str:
    """Compare outcomes, opening sequences, and saved own-move reviews for 2-20 games."""
    ids = list(dict.fromkeys(int(game_id) for game_id in game_ids))
    if not 2 <= len(ids) <= 20:
        raise ValueError("Select between 2 and 20 games to compare.")

    account = username.strip().casefold()
    games = []
    for game_id in ids:
        game = database.get_game(game_id)
        if game is None:
            raise KeyError(f"Saved game {game_id} no longer exists.")
        board = chess.Board(game["initial_fen"])
        if not board.is_valid():
            raise ValueError(f"Saved game {game_id} has an invalid starting position.")
        moves = database.get_game_moves(game_id)
        sans = [str(move["san"]) for move in moves]
        white = (game.get("white") or "").strip()
        black = (game.get("black") or "").strip()
        if account and white.casefold() == account and black.casefold() != account:
            color = "white"
        elif account and black.casefold() == account and white.casefold() != account:
            color = "black"
        else:
            color = None
        result = game.get("result") or "*"
        outcome = _outcome_for_player(result, color)
        reviews = database.get_game_review(game_id)
        own_reviews = [review for review in reviews if color and review["mover"].casefold() == color]
        counts = Counter(review["classification"] for review in own_reviews)
        games.append({
            "id": game_id,
            "row": game,
            "sans": sans,
            "color": color,
            "outcome": outcome,
            "review_count": len(own_reviews),
            "review_counts": counts,
        })

    lines = [
        f"Comparison of {len(games)} selected saved games.",
        f"Configured account: {username.strip() or 'not configured'}. Outcomes and engine-review counts use that account only when an exact player-name match is present in the saved PGN headers.",
        "",
    ]
    opening_results: dict[tuple[str, str], Counter] = defaultdict(Counter)
    for item in games:
        game = item["row"]
        result = game.get("result") or "*"
        opening = (game.get("opening") or "").strip()
        eco = (game.get("eco") or "").strip()
        opening_label = opening if opening not in {"-", "?"} else "opening unknown"
        eco_label = eco if eco not in {"-", "?"} else "ECO unknown"
        color_label = item["color"] or "color unknown"
        losses = ", ".join(
            f"{label}: {item['review_counts'][label]}"
            for label in ("Inaccuracy threshold", "Mistake threshold", "Blunder threshold")
            if item["review_counts"][label]
        ) or "no saved threshold losses"
        review_summary = f"{item['review_count']} of your moves reviewed; {losses}" if item["color"] else "your color is unverified; no personal review counts included"
        lines.append(
            f"Game {item['id']}: {game.get('white') or 'Unknown'} ({game.get('white_elo') or 'rating unknown'}) "
            f"versus {game.get('black') or 'Unknown'} ({game.get('black_elo') or 'rating unknown'}); "
            f"date {game.get('date') or 'unknown'}; result {result}; your result {item['outcome']}; "
            f"your color {color_label}; {opening_label} ({eco_label}); {len(item['sans'])} plies; "
            f"time control {game.get('time_control') or 'unknown'}. {review_summary}."
        )
        key = (eco_label, opening_label)
        opening_results[key][item["outcome"]] += 1

    if len({item["row"]["initial_fen"] for item in games}) == 1:
        common = []
        for move_group in zip(*(item["sans"] for item in games)):
            if len(set(move_group)) != 1:
                break
            common.append(move_group[0])
        if common:
            turns = []
            for index in range(0, len(common), 2):
                turn = f"{index // 2 + 1}. {common[index]}"
                if index + 1 < len(common):
                    turn += f" {index // 2 + 1}... {common[index + 1]}"
                turns.append(turn)
            lines.extend(["", "Shared opening move prefix: " + " ".join(turns) + "."])
        else:
            lines.extend(["", "Shared opening move prefix: none."])
    else:
        lines.extend(["", "Shared opening move prefix: not compared because starting positions differ."])

    lines.extend(["", "Results by recorded opening:"])
    for (eco, opening), results in sorted(opening_results.items()):
        unfinished = results["unfinished"] + results["color unknown"]
        lines.append(
            f"{opening} ({eco}): {results['win']} wins, {results['draw']} draws, "
            f"{results['loss']} losses, {unfinished} unfinished or color unknown."
        )
    lines.extend(["", "Report uses saved PGN headers, moves, and saved engine reviews only; no missing history or tactics were inferred."])
    return "\n".join(lines)


def build_postgame_history_comparison(database, game_id: int, username: str) -> str:
    """Compare a completed game with earlier saved games in the same opening/color."""
    game = database.get_game(game_id)
    if game is None:
        raise KeyError(f"Saved game {game_id} no longer exists.")
    account = username.strip().casefold()
    white = (game.get("white") or "").strip().casefold()
    black = (game.get("black") or "").strip().casefold()
    color = "white" if account and white == account and black != account else (
        "black" if account and black == account and white != account else None
    )
    if color is None:
        return "Historical comparison unavailable: this game does not have a unique exact player-header match."

    eco = (game.get("eco") or "").strip().casefold()
    opening = (game.get("opening") or "").strip().casefold()
    candidates = database.search_games(query=username, limit=2000, player_color=color)
    previous = []
    for candidate in candidates:
        if candidate["id"] == game_id:
            continue
        same_opening = (eco and (candidate.get("eco") or "").strip().casefold() == eco) or (
            not eco and opening and (candidate.get("opening") or "").strip().casefold() == opening
        )
        if not same_opening:
            continue
        current_date = (game.get("date") or "").replace(".", "-")
        candidate_date = (candidate.get("date") or "").replace(".", "-")
        if current_date and candidate_date and candidate_date > current_date:
            continue
        previous.append(candidate)

    wins = draws = losses = unfinished = 0
    for candidate in previous:
        outcome = _outcome_for_player(candidate.get("result") or "*", color)
        if outcome == "win":
            wins += 1
        elif outcome == "draw":
            draws += 1
        elif outcome == "loss":
            losses += 1
        else:
            unfinished += 1
    current_outcome = _outcome_for_player(game.get("result") or "*", color)
    opening_label = game.get("opening") or game.get("eco") or "opening not recorded"
    if not previous:
        return (f"Historical comparison for {opening_label} as {color}: no earlier matching games are saved. "
                f"This game's result for you: {current_outcome}.")
    return (f"Historical comparison for {opening_label} as {color}: before this game, "
            f"{len(previous)} earlier saved game(s): {wins} wins, {draws} draws, {losses} losses, "
            f"{unfinished} unfinished. This game's result for you: {current_outcome}.")


def _outcome_for_player(result: str, color: str | None) -> str:
    if color not in {"white", "black"}:
        return "color unknown"
    if result == "1/2-1/2":
        return "draw"
    if result == "*":
        return "unfinished"
    won = result == "1-0" if color == "white" else result == "0-1"
    return "win" if won else "loss"
