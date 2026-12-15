"""PGN draft operations for the position editor."""

import re
from io import StringIO

import chess
import chess.pgn

_COLORS = {"G": "green", "R": "red", "B": "blue", "Y": "yellow"}
_DIRECTIVES = re.compile(r"\[%c(?:al|sl)\s+[^\]]+\]")


def editor_draft(starting_board, moves, pgn_text=None):
    """Build a draft tree, retaining imported headers, comments and variations."""
    game = chess.pgn.read_game(StringIO(pgn_text)) if pgn_text else None
    if game is None or game.board().fen() != starting_board.fen():
        game = chess.pgn.Game()
        if starting_board.fen() != chess.STARTING_FEN:
            game.setup(starting_board)
        game.headers["Event"] = "Board Editor study"
    node = game
    for move in moves:
        node = editor_child(node, move)
    return game, node


def editor_export(game, moves):
    """Export through the selected position, retaining earlier alternate branches."""
    text = game.accept(chess.pgn.StringExporter(headers=True, variations=True, comments=True))
    exported = chess.pgn.read_game(StringIO(text))
    original_moves = list(exported.mainline_moves())
    node = exported
    for move in moves:
        node.promote_to_main(move)
        node = node.variation(move)
    # The draft keeps its continuations for further editing. The saved main
    # line ends at the position the user currently has on the board.
    node.variations.clear()
    if list(moves) != original_moves:
        board = node.board()
        exported.headers["Result"] = board.result() if board.is_game_over() else "*"
    return exported.accept(chess.pgn.StringExporter(headers=True, variations=True, comments=True))


def editor_child(node, move):
    """Reuse an existing continuation or add a new variation."""
    child = node.variation(move) if node.has_variation(move) else node.add_variation(move)
    return child


def editor_marks(comment):
    """Read standard PGN colored arrows and square marks from a comment."""
    arrows, squares = [], []
    for kind, values in re.findall(r"\[%c(al|sl)\s+([^\]]+)\]", comment or ""):
        for value in values.split(","):
            value = value.strip()
            if kind == "al" and re.fullmatch(r"[GRBY][a-h][1-8][a-h][1-8]", value):
                arrows.append((chess.parse_square(value[1:3]), chess.parse_square(value[3:5]), _COLORS[value[0]]))
            elif kind == "sl" and re.fullmatch(r"[GRBY][a-h][1-8]", value):
                squares.append((chess.parse_square(value[1:3]), _COLORS[value[0]]))
    return _DIRECTIVES.sub("", comment or "").strip(), arrows, squares


def editor_comment(values, extra_arrows=(), extra_squares=()):
    """Serialize editable marks while retaining additional imported marks."""
    codes = {name: code for code, name in _COLORS.items()}
    color = codes.get(values.get("color", "green").casefold(), "G")
    arrows = []
    if values.get("arrow_from") and values.get("arrow_to"):
        arrows.append(color + values["arrow_from"] + values["arrow_to"])
    arrows.extend(codes[c] + chess.square_name(a) + chess.square_name(b) for a, b, c in extra_arrows)
    squares = [color + values["mark_square"]] if values.get("mark_square") else []
    squares.extend(codes[c] + chess.square_name(s) for s, c in extra_squares)
    parts = [values.get("comment", "").strip()]
    if arrows:
        parts.append("[%cal " + ",".join(arrows) + "]")
    if squares:
        parts.append("[%csl " + ",".join(squares) + "]")
    return " ".join(part for part in parts if part)
