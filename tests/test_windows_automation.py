from types import SimpleNamespace

import chess
import pytest

from chess_assistant.windows_automation import (
    AccessibleBoardTracker,
    AccessibleNode,
    UIAutomationError,
    WindowSnapshot,
    accessible_fen,
    accessible_game_payload,
    accessible_move_list_pgn,
    describe_snapshot_change,
    inspect_lichess_context,
    monitor_window_changes,
    parse_accessible_board_occupancy,
    snapshot_foreground_window,
)


class FakeElement:
    def __init__(self, name, control_type="Text", automation_id="", children=()):
        self.element_info = SimpleNamespace(
            name=name, control_type=control_type, automation_id=automation_id, process_id=4321
        )
        self._children = children

    def window_text(self):
        return self.element_info.name

    def children(self):
        return self._children


class FakeDesktop:
    def __init__(self, active):
        self.active = active

    def get_active(self):
        return self.active


def test_snapshot_reads_names_and_tree_but_never_values():
    window = FakeElement("Lichess analysis", "Window", children=[
        FakeElement("divine-9552 - White"),
        FakeElement("e4", "ListItem", "move-1"),
    ])
    result = snapshot_foreground_window(desktop=FakeDesktop(window))
    assert result.title == "Lichess analysis"
    assert result.process_id == 4321
    assert [node.name for node in result.controls] == ["divine-9552 - White", "e4"]
    assert "Lichess analysis" in result.chess_hints
    assert "verified" in result.text


def test_snapshot_reads_bounded_document_and_edit_text_only_when_requested():
    edit = FakeElement("Address", "Edit")
    edit.element_info.element = SimpleNamespace(CurrentIsPassword=False)
    edit.get_value = lambda: "https://lichess.org/abcd1234"
    document = FakeElement("Web page", "Document")
    document.element_info.element = SimpleNamespace(CurrentIsPassword=False)
    document.iface_text = SimpleNamespace(
        DocumentRange=SimpleNamespace(GetText=lambda limit: "Lichess study PGN and moves"[:limit])
    )
    password = FakeElement("Password", "Edit")
    password.element_info.element = SimpleNamespace(CurrentIsPassword=True)
    password.get_value = lambda: "secret"
    window = FakeElement("Browser", "Window", children=[edit, document, password])

    names_only = snapshot_foreground_window(desktop=FakeDesktop(window))
    assert all(not node.exposed_text for node in names_only.controls)
    result = snapshot_foreground_window(desktop=FakeDesktop(window), include_text=True)
    assert result.controls[0].exposed_text == "https://lichess.org/abcd1234"
    assert result.controls[1].exposed_text == "Lichess study PGN and moves"
    assert result.controls[2].exposed_text == ""
    assert "Lichess study PGN" in result.text
    assert "https://lichess.org/abcd1234" in result.chess_hints
    document_only = snapshot_foreground_window(
        desktop=FakeDesktop(window), include_text=True, include_edit_text=False
    )
    assert document_only.controls[0].exposed_text == ""
    assert document_only.controls[1].exposed_text == "Lichess study PGN and moves"
    assert document_only.controls[2].exposed_text == ""


def test_accessible_game_payload_uses_controls_and_document_text():
    with_url = WindowSnapshot(
        "Chess browser",
        123,
        (AccessibleNode("Address bar", "Edit", "url", 0, "https://lichess.org/abcd1234"),),
        False,
    )
    assert accessible_game_payload(with_url) == {"game_id": "abcd1234", "pgn": None}

    with_pgn = WindowSnapshot(
        "Analysis board",
        123,
        (AccessibleNode("Study moves", "Document", "moves", 0,
                        '[Event "Accessible"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 *'),),
        False,
    )
    assert accessible_game_payload(with_pgn)["game_id"] is None
    assert accessible_game_payload(with_pgn)["pgn"].startswith('[Event "Accessible"]')
    assert accessible_game_payload(WindowSnapshot("Analysis board", 123, with_pgn.controls, True))["pgn"] is None


def test_accessible_fen_requires_one_valid_unambiguous_full_fen():
    board = chess.Board()
    board.push_san("e4")
    fen = board.fen(en_passant="fen")
    snapshot = WindowSnapshot("Chess", 1, (AccessibleNode(f"Position: {fen}", "Document", "", 0),), False)
    assert accessible_fen(snapshot) == fen
    assert accessible_fen(WindowSnapshot("Chess", 1, snapshot.controls, True)) is None

    other = chess.Board()
    other.push_san("d4")
    ambiguous = WindowSnapshot("Chess", 1, (
        AccessibleNode(fen, "Text", "one", 0),
        AccessibleNode(other.fen(), "Text", "two", 1),
    ), False)
    assert accessible_fen(ambiguous) is None

    invalid = WindowSnapshot("Chess", 1, (AccessibleNode("8/8/8/8/8/8/8/8 w - - 0 1", "Text", "", 0),), False)
    assert accessible_fen(invalid) is None


def test_accessible_move_list_requires_one_contiguous_legal_numbered_line():
    snapshot = WindowSnapshot(
        "Chess analysis",
        1,
        (
            AccessibleNode("1. e4", "ListItem", "move1", 3),
            AccessibleNode("1... e5", "ListItem", "move2", 3),
            AccessibleNode("2. Nf3", "ListItem", "move3", 3),
        ),
        False,
    )
    pgn = accessible_move_list_pgn(snapshot)
    assert pgn is not None
    from chess_assistant.chess_data import parse_pgn
    parsed = parse_pgn(pgn)
    assert parsed.sans == ("e4", "e5", "Nf3")
    assert parsed.headers["White"] == "?"
    assert parsed.headers["Black"] == "?"
    assert parsed.headers["Result"] == "*"

    illegal = WindowSnapshot("Chess", 1, (AccessibleNode("1. e5", "ListItem", "move1", 3),), False)
    assert accessible_move_list_pgn(illegal) is None
    skipped_ply = WindowSnapshot("Chess", 1, (
        AccessibleNode("1. e4", "ListItem", "move1", 3),
        AccessibleNode("2. Nf3", "ListItem", "move2", 3),
    ), False)
    assert accessible_move_list_pgn(skipped_ply) is None
    conflicting = WindowSnapshot("Chess", 1, (
        AccessibleNode("1. e4", "ListItem", "move1", 3),
        AccessibleNode("1. d4", "ListItem", "move1-alt", 3),
    ), False)
    assert accessible_move_list_pgn(conflicting) is None
    assert accessible_move_list_pgn(WindowSnapshot("Chess", 1, snapshot.controls, True)) is None


def test_lichess_adapter_reconciles_url_pgn_and_exact_account_identity():
    snapshot = WindowSnapshot(
        "Lichess analysis - divine-9552",
        123,
        (
            AccessibleNode("Address bar", "Edit", "url", 0, "https://lichess.org/abcd1234/analysis"),
            AccessibleNode("Moves", "Document", "moves", 0,
                           '[Event "Casual"]\n[White "Opponent"]\n[Black "divine-9552"]\n'
                           '[Opening "Sicilian Defense"]\n[ECO "B20"]\n[Result "*"]\n\n1. e4 c5 *'),
        ),
        False,
    )
    context = inspect_lichess_context(snapshot, "divine-9552")
    assert context.game_id == "abcd1234"
    assert context.game.headers["Opening"] == "Sicilian Defense"
    assert context.player_color == "black"
    assert context.account_name_hint
    assert any("exact PGN header match" in signal for signal in context.signals)
    payload = accessible_game_payload(snapshot)
    assert payload["game_id"] == "abcd1234"
    assert payload["pgn"].startswith('[Event "Casual"]')


def test_lichess_adapter_never_assigns_color_from_title_or_accessible_name():
    snapshot = WindowSnapshot(
        "Lichess - divine-9552 playing White",
        123,
        (AccessibleNode("Account divine-9552", "Text", "", 0),
         AccessibleNode("Move list", "Document", "", 0,
                        '[Event "Casual"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 *')),
        False,
    )
    context = inspect_lichess_context(snapshot, "divine-9552")
    assert context.account_name_hint
    assert context.player_color is None
    assert "title" in context.report.casefold()


def test_accessible_board_parser_requires_all_squares_and_explicit_turn_without_making_fen():
    board = chess.Board()
    controls = []
    for square in chess.SQUARES:
        piece = board.piece_at(square)
        name = (f"{chess.COLOR_NAMES[piece.color]} {chess.piece_name(piece.piece_type)} on {chess.square_name(square)}"
                if piece else f"Empty square {chess.square_name(square)}")
        controls.append(AccessibleNode(name, "Button", chess.square_name(square), 4))
    controls.append(AccessibleNode("Black to move", "Text", "turn", 2))
    snapshot = WindowSnapshot("Lichess analysis", 123, tuple(controls), False)

    occupancy = parse_accessible_board_occupancy(snapshot)
    context = inspect_lichess_context(snapshot, "")

    assert occupancy.complete
    assert len(occupancy.pieces) == 64
    assert occupancy.side_to_move == "Black"
    assert "white king on e1" in occupancy.report
    assert "not a complete FEN" in occupancy.report
    assert "complete square occupancy" in context.report.casefold()


def test_accessible_board_parser_rejects_incomplete_duplicate_or_conflicting_labels():
    incomplete = WindowSnapshot(
        "Lichess",
        123,
        (AccessibleNode("White king on e1", "Button", "", 4),
         AccessibleNode("Black king on e8", "Button", "", 4),
         AccessibleNode("White to move", "Text", "", 2)),
        False,
    )
    result = parse_accessible_board_occupancy(incomplete)
    assert not result.complete
    assert "2 of 64" in (result.warning or "")

    duplicated = WindowSnapshot(
        "Lichess",
        123,
        (AccessibleNode("White king on e1", "Button", "a", 4),
         AccessibleNode("White king on e1", "Button", "b", 4)),
        False,
    )
    result = parse_accessible_board_occupancy(duplicated)
    assert not result.complete
    assert "repeated" in (result.warning or "")

    full_labels = duplicated.controls + tuple(
        AccessibleNode(f"Empty square {chess.square_name(square)}", "Button", "", 4)
        for square in chess.SQUARES
        if chess.square_name(square) not in {"e1", "e8"}
    ) + (AccessibleNode("White to move", "Text", "", 2),)
    truncated = parse_accessible_board_occupancy(WindowSnapshot("Lichess", 123, full_labels, True))
    assert not truncated.complete
    assert "truncated" in (truncated.warning or "")


def test_accessible_board_is_reconciled_with_pgn_before_returning_a_full_fen():
    from chess_assistant.chess_data import parse_pgn

    game = parse_pgn(
        '[Event "UIA match"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 e5 *'
    )
    board = chess.Board(game.positions[1])
    controls = []
    for square in chess.SQUARES:
        piece = board.piece_at(square)
        name = (f"{chess.COLOR_NAMES[piece.color]} {chess.piece_name(piece.piece_type)} on {chess.square_name(square)}"
                if piece else f"Empty square {chess.square_name(square)}")
        controls.append(AccessibleNode(name, "Button", chess.square_name(square), 4))
    controls.extend((
        AccessibleNode("Black to move", "Text", "turn", 2),
        AccessibleNode("Moves", "Document", "moves", 1, game.pgn),
    ))

    context = inspect_lichess_context(WindowSnapshot("Lichess analysis", 1, tuple(controls), False), "")

    assert context.matched_position_fen == game.positions[1]
    assert context.matched_position_ply == 1
    assert "full FEN was taken from that PGN" in " ".join(context.signals)

    class StopAfterFirstRead:
        def is_set(self):
            return False

        def wait(self, _interval):
            return True

    def snapshotter(_handle, **_kwargs):
        return WindowSnapshot("Lichess analysis", 1, tuple(controls), False)

    updates = []
    positions = []
    assert monitor_window_changes(
        1, StopAfterFirstRead(), updates.append, known_game=game, snapshotter=snapshotter,
        on_position=lambda ply, fen, move_san: positions.append((ply, fen, move_san)),
    ) is None
    assert len(updates) == 1
    assert "after 1 plies" in updates[0]
    assert "Black to move on move 1" in updates[0]
    assert positions == [(1, game.positions[1], "e4")]


def test_accessible_board_tracker_recovers_fen_from_the_standard_start_and_legal_moves():
    def snapshot(board):
        controls = []
        for square in chess.SQUARES:
            piece = board.piece_at(square)
            name = (f"{chess.COLOR_NAMES[piece.color]} {chess.piece_name(piece.piece_type)} on {chess.square_name(square)}"
                    if piece else f"Empty square {chess.square_name(square)}")
            controls.append(AccessibleNode(name, "Button", chess.square_name(square), 4))
        turn = "White" if board.turn == chess.WHITE else "Black"
        controls.append(AccessibleNode(f"{turn} to move", "Text", "turn", 2))
        return WindowSnapshot("Chess board", 1, tuple(controls), False)

    tracker = AccessibleBoardTracker()
    initial = chess.Board()
    start_update = tracker.update(snapshot(initial))
    assert start_update.initialized
    assert start_update.fen == chess.STARTING_FEN
    assert start_update.ply == 0

    board = initial.copy()
    board.push_san("e4")
    first_move = tracker.update(snapshot(board))
    assert first_move.move_san == "e4"
    assert first_move.ply == 1
    assert first_move.fen == board.fen(en_passant="fen")

    board.push_san("e5")
    second_move = tracker.update(snapshot(board))
    assert second_move.move_san == "e5"
    assert second_move.ply == 2
    assert second_move.fen == board.fen(en_passant="fen")

    class StopAfterTwoReads:
        def __init__(self):
            self.wait_count = 0

        def is_set(self):
            return False

        def wait(self, _interval):
            self.wait_count += 1
            return self.wait_count >= 2

    after_e4 = initial.copy()
    after_e4.push_san("e4")
    snapshots = iter((snapshot(initial), snapshot(after_e4)))
    announced = []
    tracked_positions = []
    assert monitor_window_changes(
        1,
        StopAfterTwoReads(),
        announced.append,
        snapshotter=lambda _handle, **_kwargs: next(snapshots),
        on_position=lambda ply, fen, san: tracked_positions.append((ply, fen, san)),
    ) is None
    assert any("no PGN was needed" in message for message in announced)
    assert any("1. e4" in message for message in announced)
    assert tracked_positions == [
        (0, chess.STARTING_FEN, None), (1, after_e4.fen(en_passant="fen"), "e4")
    ]


def test_accessible_board_tracker_requires_start_and_stops_on_missed_transitions():
    def snapshot(board):
        controls = []
        for square in chess.SQUARES:
            piece = board.piece_at(square)
            name = (f"{chess.COLOR_NAMES[piece.color]} {chess.piece_name(piece.piece_type)} on {chess.square_name(square)}"
                    if piece else f"Empty square {chess.square_name(square)}")
            controls.append(AccessibleNode(name, "Button", chess.square_name(square), 4))
        turn = "White" if board.turn == chess.WHITE else "Black"
        controls.append(AccessibleNode(f"{turn} to move", "Text", "turn", 2))
        return WindowSnapshot("Chess board", 1, tuple(controls), False)

    tracker = AccessibleBoardTracker()
    after_e4 = chess.Board()
    after_e4.push_san("e4")
    assert tracker.update(snapshot(after_e4)) is None
    assert tracker.active
    assert tracker.update(snapshot(chess.Board())).initialized

    after_e5 = after_e4.copy()
    after_e5.push_san("e5")
    lost = tracker.update(snapshot(after_e5))
    assert lost.warning and "exactly one legal move" in lost.warning
    assert lost.fen is None
    assert not tracker.active


def test_accessible_board_tracker_can_start_from_validated_midgame_fen():
    def snapshot(board):
        controls = []
        for square in chess.SQUARES:
            piece = board.piece_at(square)
            name = (f"{chess.COLOR_NAMES[piece.color]} {chess.piece_name(piece.piece_type)} on {chess.square_name(square)}"
                    if piece else f"Empty square {chess.square_name(square)}")
            controls.append(AccessibleNode(name, "Button", chess.square_name(square), 4))
        turn = "White" if board.turn == chess.WHITE else "Black"
        controls.append(AccessibleNode(f"{turn} to move", "Text", "turn", 2))
        return WindowSnapshot("Chess board", 1, tuple(controls), False)

    initial = chess.Board()
    initial.push_san("e4")
    tracker = AccessibleBoardTracker(initial.fen(en_passant="fen"))
    update = tracker.update(snapshot(initial))
    assert update.initialized and update.ply == 0
    assert update.fen == initial.fen(en_passant="fen")
    initial.push_san("e5")
    update = tracker.update(snapshot(initial))
    assert update.move_san == "e5" and update.ply == 1


def test_accessible_window_monitor_tracks_legal_moves_from_exposed_midgame_fen():
    def snapshot(board):
        controls = []
        for square in chess.SQUARES:
            piece = board.piece_at(square)
            name = (f"{chess.COLOR_NAMES[piece.color]} {chess.piece_name(piece.piece_type)} on {chess.square_name(square)}"
                    if piece else f"Empty square {chess.square_name(square)}")
            controls.append(AccessibleNode(name, "Button", chess.square_name(square), 4))
        turn = "White" if board.turn == chess.WHITE else "Black"
        controls.append(AccessibleNode(f"{turn} to move", "Text", "turn", 2))
        return WindowSnapshot("Chess board", 1, tuple(controls), False)

    initial = chess.Board()
    initial.push_san("e4")
    initial_fen = initial.fen(en_passant="fen")
    after_move = initial.copy()
    after_move.push_san("e5")

    class StopAfterTwoReads:
        def __init__(self):
            self.wait_count = 0

        def is_set(self):
            return False

        def wait(self, _interval):
            self.wait_count += 1
            return self.wait_count >= 2

    snapshots = iter((snapshot(initial), snapshot(after_move)))
    announced = []
    tracked = []
    assert monitor_window_changes(
        1,
        StopAfterTwoReads(),
        announced.append,
        snapshotter=lambda _handle, **_kwargs: next(snapshots),
        initial_fen=initial_fen,
        on_position=lambda ply, fen, san: tracked.append((ply, fen, san)),
    ) is None
    assert any("matches the exposed FEN" in message for message in announced)
    assert any("from the exposed FEN: 1... e5" in message for message in announced)
    assert tracked == [(0, initial_fen, None), (1, after_move.fen(en_passant="fen"), "e5")]


def test_accessible_board_does_not_choose_ambiguous_repeated_position():
    from chess_assistant.chess_data import parse_pgn
    from chess_assistant.windows_automation import match_accessible_occupancy_to_game

    game = parse_pgn(
        '[Event "Repeated"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n'
        '1. Nf3 Nf6 2. Ng1 Ng8 *'
    )
    board = chess.Board()
    controls = []
    for square in chess.SQUARES:
        piece = board.piece_at(square)
        name = (f"{chess.COLOR_NAMES[piece.color]} {chess.piece_name(piece.piece_type)} on {chess.square_name(square)}"
                if piece else f"Empty square {chess.square_name(square)}")
        controls.append(AccessibleNode(name, "Button", chess.square_name(square), 4))
    controls.append(AccessibleNode("White to move", "Text", "turn", 2))
    occupancy = parse_accessible_board_occupancy(WindowSnapshot("Game", 1, tuple(controls), False))

    assert match_accessible_occupancy_to_game(occupancy, game) == (None, None)


def test_snapshot_is_bounded_and_rejects_bad_limits():
    window = FakeElement("Game", children=[FakeElement("one"), FakeElement("two")])
    result = snapshot_foreground_window(desktop=FakeDesktop(window), max_controls=1)
    assert len(result.controls) == 1
    assert result.truncated
    with pytest.raises(ValueError):
        snapshot_foreground_window(desktop=FakeDesktop(window), max_controls=0)


def test_snapshot_reports_missing_foreground_window():
    with pytest.raises(UIAutomationError, match="foreground window"):
        snapshot_foreground_window(desktop=FakeDesktop(None))


def test_accessible_window_change_monitor_reports_name_changes_and_can_stop():
    before = WindowSnapshot("Game", 1, (AccessibleNode("White to move", "Text", "turn", 0),), False)
    after = WindowSnapshot("Game", 1, (AccessibleNode("Black to move", "Text", "turn", 0),), False)
    assert "Black to move" in describe_snapshot_change(before, after)

    class StopAfterSecondRead:
        def __init__(self):
            self.waits = 0

        def is_set(self):
            return False

        def wait(self, _interval):
            self.waits += 1
            return self.waits >= 2

    stop = StopAfterSecondRead()
    snapshots = iter((before, after))
    callbacks = []

    def snapshotter(handle, **kwargs):
        assert handle == 123
        assert kwargs["include_text"] is False
        return next(snapshots)

    assert monitor_window_changes(123, stop, callbacks.append, snapshotter=snapshotter) is None
    assert len(callbacks) == 1
    assert "Black to move" in callbacks[0]
    with pytest.raises(ValueError, match="interval"):
        monitor_window_changes(123, stop, callbacks.append, interval=0.1, snapshotter=snapshotter)


def test_accessible_monitor_records_only_valid_completed_pg_and_only_with_opt_in():
    pgn = '[Event "Accessible game"]\n[White "Alice"]\n[Black "Bob"]\n[Result "1-0"]\n\n1. e4 e5 2. Qh5 Nc6 3. Bc4 Nf6 4. Qxf7# 1-0'
    snapshot = WindowSnapshot(
        "Lichess game https://lichess.org/abcd1234",
        1,
        (AccessibleNode("Game moves", "Document", "moves", 1, pgn),),
        False,
    )

    class StopAfterRead:
        def is_set(self):
            return False

        def wait(self, _interval):
            return True

    observed = []

    def snapshotter(_handle, **kwargs):
        assert kwargs["include_text"] is True
        assert kwargs["include_edit_text"] is False
        return snapshot

    monitor_window_changes(
        1, StopAfterRead(), lambda _message: None, snapshotter=snapshotter,
        record_complete_games=True,
        on_completed_game=lambda game, url: observed.append((game, url)),
    )

    assert len(observed) == 1
    assert observed[0][0].headers["Result"] == "1-0"
    assert observed[0][0].sans[-1] == "Qxf7#"
    assert observed[0][1] == "https://lichess.org/abcd1234"


def test_accessible_monitor_can_record_a_complete_numbered_move_list():
    controls = tuple(
        AccessibleNode(label, "Text", str(index), 1)
        for index, label in enumerate((
            "1. e4", "1... e5", "2. Qh5", "2... Nc6", "3. Bc4", "3... Nf6",
            "4. Qxf7#", "Game result 1-0",
        ))
    )
    snapshot = WindowSnapshot("Chess broadcast", 1, controls, False)

    class StopAfterRead:
        def is_set(self):
            return False

        def wait(self, _interval):
            return True

    observed = []
    monitor_window_changes(
        1, StopAfterRead(), lambda _message: None,
        snapshotter=lambda _handle, **_kwargs: snapshot,
        record_complete_games=True,
        on_completed_game=lambda game, url: observed.append((game, url)),
    )

    assert len(observed) == 1
    assert observed[0][0].headers["Event"] == "Accessible move list"
    assert observed[0][0].headers["Result"] == "1-0"
    assert observed[0][0].sans[-1] == "Qxf7#"
    assert observed[0][1] is None


def test_snapshot_hides_provider_exception_details():
    class BrokenDesktop:
        def get_active(self):
            raise RuntimeError("sensitive provider detail")

    with pytest.raises(UIAutomationError, match="RuntimeError") as error:
        snapshot_foreground_window(desktop=BrokenDesktop())
    assert "sensitive provider detail" not in str(error.value)
