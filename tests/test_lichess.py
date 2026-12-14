import json
import threading
from io import BytesIO
from urllib.error import HTTPError
from urllib.request import OpenerDirector

import chess
import pytest

from chess_assistant.chess_data import parse_pgns
from chess_assistant.lichess import (
    _REQUEST_LOCK,
    BoardStreamNormalizer,
    BroadcastGameRecorder,
    BroadcastStreamNormalizer,
    LichessClient,
    LichessError,
    OwnGameRecorder,
    broadcast_reference_from_url,
    filter_games_for_user,
    game_id_from_url,
    game_status_announcement,
    stream_player_context,
    validate_game_stream_event,
)


@pytest.mark.parametrize("url", [
    "https://lichess.org/abcd1234",
    "https://lichess.org/analysis/standard/abcd1234/0",
    "https://www.lichess.org/abcd1234/black",
])
def test_extracts_game_id(url):
    assert game_id_from_url(url) == "abcd1234"


def test_extracts_newer_twelve_character_game_id():
    assert game_id_from_url("https://lichess.org/game/a07ixGg8JXp0") == "a07ixGg8JXp0"


@pytest.mark.parametrize("url", [
    "http://lichess.org/abcd1234",
    "https://example.com/abcd1234",
    "https://lichess.org/@/someone/profile",
])
def test_rejects_unsafe_or_non_game_url(url):
    with pytest.raises(LichessError):
        game_id_from_url(url)


def test_extracts_broadcast_round_and_game_ids():
    assert broadcast_reference_from_url(
        "https://lichess.org/broadcast/weekly-open/round-3/abcd1234/efgh5678"
    ) == ("abcd1234", "efgh5678")


def test_broadcast_overview_url_resolves_all_rounds(monkeypatch):
    client = LichessClient()
    requested = []
    monkeypatch.setattr(client, "_export_pgn", lambda url, label: requested.append((url, label)) or "PGN")

    assert client.export_game("https://lichess.org/broadcast/weekly-open/MFr6IhpK") == "PGN"
    assert requested == [("https://lichess.org/api/broadcast/MFr6IhpK.pgn", "broadcast")]


def test_broadcast_game_url_selects_game_by_both_round_and_game_id():
    pgn = (
        '[Event "Broadcast"]\n[GameURL "https://lichess.org/broadcast/tour/round/abcd1234/efgh5678"]\n\n1. e4 *\n\n'
        '[Event "Broadcast"]\n[GameURL "https://lichess.org/broadcast/tour/round/other1234/efgh5678"]\n\n1. d4 *\n'
    )

    selected = LichessClient._select_broadcast_game(pgn, "efgh5678", round_id="abcd1234")

    assert "1. e4" in selected
    assert "1. d4" not in selected


def test_broadcast_normalizer_emits_only_new_legal_moves():
    from io import StringIO

    import chess.pgn

    normalizer = BroadcastStreamNormalizer("efgh5678")
    first = chess.pgn.read_game(StringIO(
        '[Event "Broadcast"]\n[GameURL "https://lichess.org/broadcast/tour/round/abcd1234/efgh5678"]\n'
        '[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 *'
    ))
    second = chess.pgn.read_game(StringIO(
        '[Event "Broadcast"]\n[GameURL "https://lichess.org/broadcast/tour/round/abcd1234/efgh5678"]\n'
        '[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 e5 *'
    ))
    first_events = normalizer.consume(first)
    second_events = normalizer.consume(second)
    assert len(first_events) == 1
    assert first_events[0]["_suppress_announcement"] is True
    assert len(second_events) == 1
    assert second_events[0]["lm"] == "e7e5"
    assert second_events[0]["_suppress_announcement"] is False
    assert second_events[0]["fen"].startswith("rnbqkbnr/pppp1ppp/8/4p3")


def test_broadcast_normalizer_does_not_accept_a_different_game():
    from io import StringIO

    import chess.pgn

    game = chess.pgn.read_game(StringIO(
        '[Event "Broadcast"]\n[GameURL "https://lichess.org/broadcast/tour/round/abcd1234/other123"]\n\n1. d4 *'
    ))
    assert BroadcastStreamNormalizer("efgh5678").consume(game) == ()


def test_broadcast_recorder_keeps_only_completed_selected_game():
    from io import StringIO

    import chess.pgn

    recorder = BroadcastGameRecorder("efgh5678")
    unfinished = chess.pgn.read_game(StringIO(
        '[Event "Broadcast"]\n[GameURL "https://lichess.org/broadcast/tour/round/abcd1234/efgh5678"]\n'
        '[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 *'
    ))
    recorder.consume(unfinished)
    assert recorder.pgn() is None

    completed = chess.pgn.read_game(StringIO(
        '[Event "Broadcast"]\n[GameURL "https://lichess.org/broadcast/tour/round/abcd1234/efgh5678"]\n'
        '[White "Alice"]\n[Black "Bob"]\n[Result "1-0"]\n\n1. e4 e5 2. Qh5 Nc6 3. Bc4 Nf6 4. Qxf7# 1-0'
    ))
    recorder.consume(completed)
    parsed = parse_pgns(recorder.pgn())[0]
    assert parsed.headers["Result"] == "1-0"
    assert parsed.sans[-1] == "Qxf7#"


def test_broadcast_recorder_rejects_wrong_game():
    from io import StringIO

    import chess.pgn

    recorder = BroadcastGameRecorder("efgh5678")
    wrong_game = chess.pgn.read_game(StringIO(
        '[Event "Broadcast"]\n[GameURL "https://lichess.org/broadcast/tour/round/abcd1234/other1234"]\n'
        '[Result "1-0"]\n\n1. e4 1-0'
    ))
    assert recorder.consume(wrong_game) is False
    assert recorder.pgn() is None


def test_broadcast_stream_reads_authenticated_pgn_snapshots(monkeypatch):
    payload = (
        b'[Event "Broadcast"]\n[GameURL "https://lichess.org/broadcast/tour/round/abcd1234/efgh5678"]\n'
        b'[Result "*"]\n\n1. e4 *\n\n'
        b'[Event "Broadcast"]\n[GameURL "https://lichess.org/broadcast/tour/round/abcd1234/efgh5678"]\n'
        b'[Result "*"]\n\n1. e4 e5 *\n\n'
    )

    def fake_open(_opener, request, timeout):
        assert request.full_url == "https://lichess.org/api/stream/broadcast/round/abcd1234.pgn"
        assert request.get_header("Accept") == "application/x-chess-pgn"
        assert request.get_header("Authorization") == "Bearer study-read-token"
        assert timeout == 15
        return BytesIO(payload)

    monkeypatch.setattr(OpenerDirector, "open", fake_open)
    stop = threading.Event()
    with LichessClient(token="study-read-token") as client:
        games = list(client.stream_broadcast_games("abcd1234", stop))
    assert len(games) == 2
    assert [game.end().ply() for game in games] == [1, 2]


def test_broadcast_stream_requires_authentication():
    with pytest.raises(LichessError, match="study:read"):
        list(LichessClient().stream_broadcast_games("abcd1234", threading.Event()))


def test_game_export_uses_fixed_lichess_endpoint(monkeypatch):
    class FakeResponse(BytesIO):
        pass

    def fake_open(_opener, request, timeout):
        assert request.full_url == "https://lichess.org/game/export/abcd1234"
        assert request.get_header("Accept") == "application/x-chess-pgn"
        assert timeout == 15
        return FakeResponse(b'[Event "Test"]\n\n1. e4 *')

    monkeypatch.setattr(OpenerDirector, "open", fake_open)
    with LichessClient() as client:
        assert client.export_game("https://lichess.org/analysis/standard/abcd1234/0").startswith("[Event")


@pytest.mark.parametrize(("url", "expected"), [
    ("https://lichess.org/study/abcd1234", "https://lichess.org/api/study/abcd1234.pgn"),
    ("https://lichess.org/study/abcd1234/efgh5678",
     "https://lichess.org/api/study/abcd1234/efgh5678.pgn"),
])
def test_study_export_uses_official_read_only_pgn_routes_and_token(monkeypatch, url, expected):
    class FakeResponse(BytesIO):
        pass

    def fake_open(_opener, request, timeout):
        assert request.full_url == expected
        assert request.get_header("Accept") == "application/x-chess-pgn"
        assert request.get_header("Authorization") == "Bearer study-read-token"
        assert timeout == 15
        return FakeResponse(b'[Event "Study"]\n[Result "*"]\n\n1. e4 *')

    monkeypatch.setattr(OpenerDirector, "open", fake_open)
    with LichessClient(token="study-read-token") as client:
        result = client.export_study(url)
    assert '[Event "Study"]' in result


def test_history_export_uses_official_endpoint_bounded_pgn_and_token(monkeypatch):
    class FakeResponse(BytesIO):
        pass

    def fake_open(_opener, request, timeout):
        assert request.full_url == (
            "https://lichess.org/api/games/user/divine-9552?max=25&finished=true&moves=true&opening=true"
        )
        assert request.get_header("Accept") == "application/x-chess-pgn"
        assert request.get_header("Authorization") == "Bearer test-token"
        assert timeout == 15
        return FakeResponse(b'[Event "History"]\n[White "divine-9552"]\n\n1. e4 *')

    monkeypatch.setattr(OpenerDirector, "open", fake_open)
    with LichessClient(token="test-token") as client:
        pgn = client.export_user_games("divine-9552", max_games=25)
    assert '[White "divine-9552"]' in pgn


@pytest.mark.parametrize("username,max_games", [("bad/name", 10), ("valid-user", 0), ("valid-user", 5001)])
def test_history_export_validates_identity_and_game_limit(username, max_games):
    with pytest.raises(LichessError):
        LichessClient().export_user_games(username, max_games)


def test_history_export_explains_rate_limit(monkeypatch):
    def rate_limited(*_args, **_kwargs):
        raise HTTPError("https://lichess.org/api/games/user/user", 429, "slow down", {}, None)

    monkeypatch.setattr(OpenerDirector, "open", rate_limited)
    with pytest.raises(LichessError, match="Wait at least one minute"):
        LichessClient().export_user_games("valid-user", 10)


def test_ongoing_game_discovery_uses_authenticated_account_endpoint_and_validates_positions(monkeypatch):
    class FakeResponse(BytesIO):
        pass

    payload = {
        "nowPlaying": [{
            "gameId": "abcd1234", "color": "white", "fen": chess.STARTING_FEN,
            "isMyTurn": True, "lastMove": "", "opponent": {"id": "opponent", "username": "Opponent"},
            "variant": {"key": "standard"},
        }],
        "nbMyTurn": 1,
    }

    def fake_open(_opener, request, timeout):
        assert request.full_url == "https://lichess.org/api/account/playing?nb=10"
        assert request.get_header("Accept") == "application/json"
        assert request.get_header("Authorization") == "Bearer read-token"
        assert timeout == 15
        return FakeResponse(json.dumps(payload).encode("utf-8"))

    monkeypatch.setattr(OpenerDirector, "open", fake_open)
    with LichessClient(token="read-token") as client:
        assert client.get_ongoing_games() == tuple(payload["nowPlaying"])


def test_ongoing_game_discovery_requires_token_and_rejects_invalid_game_data(monkeypatch):
    with pytest.raises(LichessError, match="requires a saved API token"):
        LichessClient().get_ongoing_games()

    class FakeResponse(BytesIO):
        pass

    def fake_open(_opener, request, timeout):
        return FakeResponse(b'{"nowPlaying":[{"gameId":"abcd1234","color":"white","fen":"bad"}]}')

    monkeypatch.setattr(OpenerDirector, "open", fake_open)
    with pytest.raises(LichessError, match="invalid position"):
        LichessClient(token="read-token").get_ongoing_games()


def test_public_game_stream_is_read_only_ndjson(monkeypatch):
    class FakeResponse(BytesIO):
        pass

    def fake_open(_opener, request, timeout):
        assert request.full_url == "https://lichess.org/api/stream/game/abcd1234"
        assert request.get_header("Accept") == "application/x-ndjson"
        assert request.get_header("Authorization") is None
        assert timeout == 15
        return FakeResponse(b'{"id":"abcd1234","variant":{"key":"standard"}}\n{"fen":"rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1","lm":"e2e4"}\n')

    monkeypatch.setattr(OpenerDirector, "open", fake_open)
    stop = threading.Event()
    with LichessClient() as client:
        events = list(client.stream_game_events("abcd1234", stop))
    assert len(events) == 2
    result = validate_game_stream_event(events[1], chess.STARTING_FEN)
    assert (result["mover"], result["san"]) == ("White", "e4")


@pytest.mark.parametrize("stream_kind", ["game", "broadcast"])
def test_live_stream_does_not_hold_global_lichess_request_lock(monkeypatch, stream_kind):
    reading = threading.Event()
    allow_read_to_finish = threading.Event()

    class BlockingResponse:
        def readline(self, _limit):
            reading.set()
            allow_read_to_finish.wait(timeout=3)
            return b""

        def close(self):
            pass

    monkeypatch.setattr(OpenerDirector, "open", lambda *_args, **_kwargs: BlockingResponse())
    client = LichessClient(token="study-read-token")
    stop = threading.Event()
    if stream_kind == "game":
        stream = client._stream_ndjson("https://lichess.org/api/stream/game/abcd1234", stop, "game")
    else:
        stream = client.stream_broadcast_games("abcd1234", stop)
    errors = []

    def consume_stream():
        try:
            list(stream)
        except Exception as exc:  # Capture worker failures for the main test thread.
            errors.append(exc)

    worker = threading.Thread(target=consume_stream, daemon=True)
    worker.start()
    try:
        assert reading.wait(timeout=2), "stream did not begin reading its response"
        lock_available = _REQUEST_LOCK.acquire(timeout=1)
        if lock_available:
            _REQUEST_LOCK.release()
        assert lock_available, "live stream blocked unrelated Lichess requests"
    finally:
        allow_read_to_finish.set()
        worker.join(timeout=3)
        client.close()
    assert not worker.is_alive(), "stream reader did not stop after its response ended"
    assert not errors


def test_authenticated_board_stream_uses_scoped_get_only_endpoint(monkeypatch):
    class FakeResponse(BytesIO):
        pass

    def fake_open(_opener, request, timeout):
        assert request.full_url == "https://lichess.org/api/board/game/stream/abcd1234"
        assert request.get_header("Accept") == "application/x-ndjson"
        assert request.get_header("Authorization") == "Bearer board-token"
        assert timeout == 15
        return FakeResponse(b'{"type":"gameFull"}\n')

    monkeypatch.setattr(OpenerDirector, "open", fake_open)
    stop = threading.Event()
    with LichessClient(token="board-token") as client:
        assert list(client.stream_board_game_states("abcd1234", stop)) == [{"type": "gameFull"}]
    with pytest.raises(LichessError, match="board:play scope"):
        list(LichessClient().stream_board_game_states("abcd1234", stop))


def test_board_stream_normalizer_replays_cumulative_legal_moves_and_clocks():
    normalizer = BoardStreamNormalizer()
    full = {
        "type": "gameFull", "id": "abcd1234", "initialFen": "startpos",
        "variant": {"key": "standard"}, "speed": "rapid", "rated": True,
        "createdAt": 1_700_000_000_000,
        "white": {"id": "divine-9552", "name": "Display A", "rating": 1820, "ratingDiff": 4},
        "black": {"id": "opponent", "name": "Display B", "rating": 1790},
        "clock": {"initial": 300000, "increment": 2000},
        "state": {"type": "gameState", "moves": "e2e4 e7e5", "wtime": 290000,
                  "btime": 280000, "status": "started"},
    }
    initial = normalizer.consume(full)
    assert len(initial) == 3
    assert initial[0]["fen"] == chess.STARTING_FEN
    assert initial[0]["turns"] == 0
    assert initial[1]["_suppress_announcement"]
    assert initial[2]["fen"] == chess.Board("rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2").fen()
    assert initial[2]["white_clock_ms"] == 290000
    assert initial[2]["players"]["white"]["user"]["id"] == "divine-9552"
    assert initial[2]["players"]["white"]["rating"] == 1820
    assert initial[2]["clock"] == {"initial": 300000, "increment": 2000}

    next_state = normalizer.consume({
        "type": "gameState", "moves": "e2e4 e7e5 g1f3", "wtime": 275000,
        "btime": 280000, "winc": 0, "binc": 0, "status": "started",
    })
    assert len(next_state) == 1
    assert validate_game_stream_event(next_state[0], initial[2]["fen"])["san"] == "Nf3"
    assert next_state[0]["white_clock_ms"] == 275000


def test_board_stream_normalizer_rejects_nonstandard_and_rewritten_history():
    normalizer = BoardStreamNormalizer()
    base = {
        "type": "gameFull", "id": "abcd1234", "initialFen": "startpos",
        "variant": {"key": "standard"}, "white": {}, "black": {},
        "state": {"type": "gameState", "moves": "e2e4", "status": "started"},
    }
    normalizer.consume(base)
    with pytest.raises(LichessError, match="changed the cumulative move history"):
        normalizer.consume({"type": "gameState", "moves": "d2d4", "status": "started"})
    nonstandard = {**base, "variant": {"key": "crazyhouse"}}
    with pytest.raises(LichessError, match="standard chess only"):
        BoardStreamNormalizer().consume(nonstandard)


def test_public_stream_rejects_illegal_or_mismatched_move():
    with pytest.raises(LichessError, match="illegal"):
        validate_game_stream_event({"fen": chess.STARTING_FEN, "lm": "e2e5"}, chess.STARTING_FEN)
    with pytest.raises(LichessError, match="does not produce"):
        validate_game_stream_event({"fen": chess.STARTING_FEN, "lm": "e2e4"}, chess.STARTING_FEN)
    with pytest.raises(LichessError, match="standard chess"):
        validate_game_stream_event({"variant": {"key": "crazyhouse"}})


def test_game_status_announcements_follow_official_status_object():
    assert game_status_announcement({"id": "started", "name": "Started"}) is None
    assert game_status_announcement({"id": "mate", "name": "Checkmate"}) == "Lichess game status: Checkmate."
    assert game_status_announcement("draw") == "Lichess game status: draw."
    assert game_status_announcement(None) is None


def test_stream_player_context_verifies_by_account_id_not_display_name():
    event = {"players": {
        "white": {"user": {"id": "opponent", "name": "divine-9552"}},
        "black": {"user": {"id": "DIVINE-9552", "name": "Player Display"}},
    }}
    context = stream_player_context(event, "divine-9552")
    assert context == {"white": "divine-9552", "black": "Player Display", "player_color": "black",
                       "is_account_player": True}
    assert stream_player_context({"players": {
        "white": {"user": {"id": "other-user", "name": "myaccount"}},
        "black": {"user": {"id": "another-user", "name": "Opponent"}},
    }}, "myaccount")["player_color"] is None
    assert stream_player_context({"players": {
        "white": {"user": {"id": "other", "name": "Alice"}},
        "black": {"user": {"id": "another", "name": "Bob"}},
    }}, "myaccount")["is_account_player"] is False
    token_guard = stream_player_context({"players": {
        "white": {"user": {"id": "token-owner", "name": "Opponent"}},
        "black": {"user": {"id": "other", "name": "Player"}},
    }}, "configured-user", "TOKEN-OWNER")
    assert token_guard["player_color"] == "white"
    assert token_guard["is_account_player"] is True


def test_token_owner_is_verified_from_authenticated_account_endpoint(monkeypatch):
    class FakeResponse(BytesIO):
        pass

    def fake_open(_opener, request, timeout):
        assert request.full_url == "https://lichess.org/api/account"
        assert request.get_header("Accept") == "application/json"
        assert request.get_header("Authorization") == "Bearer account-token"
        return FakeResponse(b'{"username":"TokenOwner"}')

    monkeypatch.setattr(OpenerDirector, "open", fake_open)
    with LichessClient(token="account-token") as client:
        assert client.get_account_username() == "TokenOwner"
    assert LichessClient().get_account_username() is None


def test_opt_in_recorder_saves_only_finished_verified_own_game():
    recorder = OwnGameRecorder("myaccount", "abcd1234")
    players = {
        "white": {"user": {"id": "myaccount", "name": "MyAccount"}, "rating": 1550},
        "black": {"user": {"id": "opponent", "name": "Opponent"}, "rating": 1600},
    }
    initial = {"players": players, "initialFen": chess.STARTING_FEN, "turns": 0,
               "fen": chess.STARTING_FEN, "createdAt": 1_700_000_000_000,
               "clock": {"initial": 300000, "increment": 2000}, "speed": "rapid", "rated": True}
    update = validate_game_stream_event(initial)
    recorder.consume(initial, update, None)
    assert recorder.pgn() is None

    previous = chess.STARTING_FEN
    for uci in ("e2e4", "e7e5"):
        board = chess.Board(previous)
        board.push_uci(uci)
        event = {"lm": uci, "fen": board.fen()}
        update = validate_game_stream_event(event, previous)
        recorder.consume(event, update, previous)
        previous = update["fen"]

    terminal = {"status": {"id": "mate", "name": "Checkmate"}, "winner": "white"}
    recorder.consume(terminal, validate_game_stream_event(terminal), previous)
    pgn = recorder.pgn()
    assert pgn is not None
    parsed = parse_pgns(pgn)[0]
    assert parsed.headers["White"] == "myaccount"
    assert parsed.headers["WhiteElo"] == "1550"
    assert parsed.headers["BlackElo"] == "1600"
    assert parsed.headers["TimeControl"] == "300+2"
    assert parsed.headers["LichessSpeed"] == "rapid"
    assert parsed.headers["LichessRated"] == "true"
    assert parsed.headers["GameId"] == "abcd1234"
    assert parsed.headers["Result"] == "1-0"
    assert parsed.sans == ("e4", "e5")


def test_opt_in_recorder_rejects_partial_start_and_unfinished_game():
    recorder = OwnGameRecorder("myaccount", "abcd1234")
    players = {"white": {"user": {"id": "myaccount", "name": "MyAccount"}}}
    custom = chess.Board()
    custom.push_san("e4")
    event = {"players": players, "initialFen": custom.fen(), "turns": 4, "fen": custom.fen()}
    recorder.consume(event, validate_game_stream_event(event), None)
    assert recorder.rejected_start
    assert recorder.pgn() is None


def test_opt_in_recorder_does_not_trust_a_display_name_as_account_identity():
    recorder = OwnGameRecorder("myaccount", "abcd1234")
    event = {
        "players": {"white": {"user": {"id": "other-user", "name": "MyAccount"}}},
        "initialFen": chess.STARTING_FEN,
        "turns": 0,
        "fen": chess.STARTING_FEN,
    }
    recorder.consume(event, validate_game_stream_event(event), None)
    assert not recorder.identity_seen
    assert recorder.pgn() is None


def test_opt_in_recorder_tracks_terminal_status_without_claiming_partial_pgn():
    recorder = OwnGameRecorder("myaccount", "abcd1234")
    event = {"players": {"white": {"user": {"id": "myaccount"}}},
             "status": {"id": "mate", "name": "Checkmate"}}
    recorder.consume(event, validate_game_stream_event(event), None)
    assert recorder.identity_seen
    assert recorder.terminal_seen
    assert recorder.pgn() is None


def test_history_filter_requires_exact_player_header_match():
    games = parse_pgns(
        '[Event "Own white"]\n[White "divine-9552"]\n[Black "Opponent"]\n[Result "*"]\n\n1. e4 *\n\n'
        '[Event "Own black"]\n[White "Other"]\n[Black "DIVINE-9552"]\n[Result "*"]\n\n1. d4 *\n\n'
        '[Event "Unrelated"]\n[White "Other"]\n[Black "Opponent"]\n[Result "*"]\n\n1. c4 *'
    )
    selected, skipped = filter_games_for_user(games, "divine-9552")
    assert [game.headers["Event"] for game in selected] == ["Own white", "Own black"]
    assert skipped == 1
