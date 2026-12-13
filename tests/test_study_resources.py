import zipfile
from io import StringIO

import chess
import chess.pgn

from chess_assistant import study_resources
from chess_assistant.study_resources import read_chess_book


def test_lichess_puzzle_advances_setup_move_before_presenting_position(monkeypatch):
    monkeypatch.setattr(study_resources, "_request_json", lambda *_args, **_kwargs: {
        "puzzle": {
            "id": "tactic123",
            "fen": "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1",
            "solution": ["e7e5", "g1f3", "b8c6"],
            "rating": 1500,
            "themes": ["fork"],
        },
        "game": {"url": "https://lichess.org/abcdefgh/black#4"},
    })

    puzzle = study_resources.fetch_puzzle("tactic123")

    board = chess.Board(puzzle.fen)
    assert board.turn == chess.WHITE
    assert puzzle.solution_san == ("Nf3", "Nc6")
    assert puzzle.rating == 1500
    assert puzzle.source_url == "https://lichess.org/abcdefgh/black#4"
    assert board.fen() == chess.Board(
        "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2"
    ).fen()


def test_lichess_next_puzzle_uses_next_endpoint(monkeypatch):
    requested = []
    def request(url, *_args, **_kwargs):
        requested.append(url)
        return {"puzzle": {"id": "fresh1", "fen": chess.STARTING_FEN,
                           "solution": ["e2e4", "e7e5"]}, "game": {}}
    monkeypatch.setattr(study_resources, "_request_json", request)
    puzzle = study_resources.fetch_puzzle("next")
    assert requested == ["https://lichess.org/api/puzzle/next"]
    assert puzzle.puzzle_id == "fresh1"
    assert puzzle.solution_san == ("e5",)


def test_text_book_parses_move_numbered_and_unicode_figurine_lines(tmp_path):
    book_path = tmp_path / "openings.txt"
    book_path.write_text(
        "The Ruy Lopez begins with classical central play.\n\n"
        "1. e4 e5 2. Nf3 Nc6 3. Bb5 a6 4. Ba4 Nf6.\n\n"
        "A separate knight line: 1. e4 ♞c6 2. d4 d5.\n\n"
        "1. This prose should not produce a legal move line.\n",
        encoding="utf-8",
    )

    content = read_chess_book(book_path)

    assert len(content.lines) == 2
    first = chess.pgn.read_game(StringIO(content.lines[0][1]))
    board = first.board()
    first_sans = []
    for move in first.mainline_moves():
        first_sans.append(board.san(move))
        board.push(move)
    assert first_sans == [
        "e4", "e5", "Nf3", "Nc6", "Bb5", "a6", "Ba4", "Nf6",
    ]
    second = chess.pgn.read_game(StringIO(content.lines[1][1]))
    board = second.board()
    second_sans = []
    for move in second.mainline_moves():
        second_sans.append(board.san(move))
        board.push(move)
    assert second_sans == ["e4", "Nc6", "d4", "d5"]
    assert len(content.positions) >= 12
    assert chess.Board(content.positions[0][1]).is_valid()


def test_pgn_book_preserves_branches_and_extracts_playable_positions(tmp_path):
    book_path = tmp_path / "annotated.pgn"
    book_path.write_text(
        '[Event "Ruy Lopez study"]\n[Result "*"]\n\n'
        "1. e4 e5 (1... c5) 2. Nf3 Nc6 3. Bb5 *\n",
        encoding="utf-8",
    )

    content = read_chess_book(book_path)

    assert len(content.lines) == 1
    game = chess.pgn.read_game(StringIO(content.lines[0][1]))
    assert not game.errors
    assert len(game.variations[0].variations) == 2
    assert len(content.positions) == 5


def test_epub_reader_preserves_inline_move_tokens_and_diagram_alt_text(tmp_path):
    book_path = tmp_path / "study.epub"
    container = (
        '<?xml version="1.0"?>'
        '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OPS/book.opf"/></rootfiles></container>'
    )
    package = (
        '<?xml version="1.0"?>'
        '<package xmlns="http://www.idpf.org/2007/opf"><manifest>'
        '<item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/>'
        '</manifest><spine><itemref idref="chapter"/></spine></package>'
    )
    chapter = (
        '<html xmlns="http://www.w3.org/1999/xhtml"><body><h1>Lesson</h1>'
        '<p>Diagram: <img alt="White bishop on c4" src="board.png"/></p>'
        '<p>1. <span>e4</span> e5 2. Nf3 Nc6</p></body></html>'
    )
    with zipfile.ZipFile(book_path, "w") as archive:
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OPS/book.opf", package)
        archive.writestr("OPS/chapter.xhtml", chapter)

    content = read_chess_book(book_path)

    assert "Diagram: White bishop on c4" in content.text
    assert len(content.lines) == 1
    game = chess.pgn.read_game(StringIO(content.lines[0][1]))
    board = game.board()
    sans = []
    for move in game.mainline_moves():
        sans.append(board.san(move))
        board.push(move)
    assert sans == ["e4", "e5", "Nf3", "Nc6"]


def test_html_book_keeps_figure_alt_text_and_moves_inside_inline_tags(tmp_path):
    book_path = tmp_path / "annotated.html"
    book_path.write_text(
        "<html><head><title>Hidden title</title></head><body>"
        "<h1>Central play</h1><p>Diagram: <img alt='White bishop on c4' src='board.png'></p>"
        "<p>1. <span>e4</span> e5 2. <b>Nf3</b> Nc6</p>"
        "<script>1. d4 d5 2. c4 c6</script></body></html>",
        encoding="utf-8",
    )

    content = read_chess_book(book_path)

    assert "Diagram: White bishop on c4" in content.text
    assert "Hidden title" not in content.text
    assert len(content.lines) == 1
    game = chess.pgn.read_game(StringIO(content.lines[0][1]))
    board = game.board()
    sans = []
    for move in game.mainline_moves():
        sans.append(board.san(move))
        board.push(move)
    assert sans == ["e4", "e5", "Nf3", "Nc6"]


def test_text_book_parses_a_move_line_from_its_printed_fen(tmp_path):
    book_path = tmp_path / "position-study.txt"
    fen = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1"
    book_path.write_text(
        f"Position after White's first move. [FEN \"{fen}\"] 1... e5 2. Nf3 Nc6\n",
        encoding="utf-8",
    )

    content = read_chess_book(book_path)

    assert len(content.lines) == 1
    game = chess.pgn.read_game(StringIO(content.lines[0][1]))
    assert game.headers["FEN"] == fen
    board = game.board()
    sans = []
    for move in game.mainline_moves():
        sans.append(board.san(move))
        board.push(move)
    assert sans == ["e5", "Nf3", "Nc6"]
