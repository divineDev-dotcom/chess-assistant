import io
import json
import threading

import chess
import chess.engine
import pytest

from chess_assistant.engine import (
    LichessExternalEngine,
    Maia3Predictor,
    Stockfish,
    bundled_stockfish_path,
    list_lichess_external_engines,
    probe_uci_engine,
)
import chess_assistant.engine as engine_module


def test_bundled_stockfish_path_is_detected_in_application_layout(tmp_path):
    engine_dir = tmp_path / "Stockfish"
    engine_dir.mkdir()
    engine = engine_dir / "stockfish.exe"
    engine.write_bytes(b"portable engine")
    assert bundled_stockfish_path(tmp_path) == engine.resolve()
    engine.unlink()
    assert bundled_stockfish_path(tmp_path) is None


class FakeEngine:
    def __init__(self):
        self.options = []
        self.multipv_values = []
        self.limits = []

    def configure(self, options):
        self.options.append(options)

    def analyse(self, board, limit, multipv):
        self.multipv_values.append(multipv)
        self.limits.append(limit)
        return [{
            "score": chess.engine.PovScore(chess.engine.Cp(35), chess.WHITE),
            "pv": [chess.Move.from_uci("e2e4")],
            "depth": 8,
        }]

    def quit(self):
        pass


def test_analysis_formats_legal_candidate_and_orients_score(monkeypatch, tmp_path):
    binary = tmp_path / "stockfish.exe"
    binary.write_bytes(b"fake executable")
    fake = FakeEngine()
    monkeypatch.setattr(chess.engine.SimpleEngine, "popen_uci", lambda *_args, **_kwargs: fake)
    with Stockfish(binary) as engine:
        candidate = engine.analyse(chess.STARTING_FEN, depth=10, multipv=1, perspective=chess.BLACK)[0]
    assert candidate.san == "e4"
    assert candidate.score == "-0.35 pawns"
    assert candidate.score_cp == -35
    assert candidate.pv == "e4"
    assert fake.options[0] == {"Threads": 1, "Hash": 128}
    assert fake.multipv_values == [1]
    assert fake.limits[0].depth == 10
    assert candidate.depth == 8


def test_configures_only_supported_custom_uci_options_and_clamps_spin_values(monkeypatch, tmp_path):
    binary = tmp_path / "custom-engine.exe"
    binary.write_bytes(b"fake executable")

    class ConfigurableEngine(FakeEngine):
        def __init__(self):
            super().__init__()
            self.configured_options = []
            self.options = {
                "Threads": chess.engine.Option("Threads", "spin", 1, 1, 8, None),
                "Hash": chess.engine.Option("Hash", "spin", 16, 16, 4096, None),
                "MultiPV": chess.engine.Option("MultiPV", "spin", 1, 1, 5, None),
                "Skill Level": chess.engine.Option("Skill Level", "spin", 5, 0, 20, None),
                "UCI_LimitStrength": chess.engine.Option("UCI_LimitStrength", "check", False, None, None, None),
                "Style": chess.engine.Option("Style", "combo", "Normal", None, None, ["Normal", "Aggressive"]),
                "Book File": chess.engine.Option("Book File", "string", "<empty>", None, None, None),
            }

        def configure(self, options):
            self.configured_options.append(options)

    fake = ConfigurableEngine()
    monkeypatch.setattr(chess.engine.SimpleEngine, "popen_uci", lambda *_args, **_kwargs: fake)
    custom = {
        "Skill Level": 30,
        "UCI_LimitStrength": True,
        "Style": "Aggressive",
        "Book File": "openings.bin",
        "Not advertised": True,
    }
    with Stockfish(binary, threads=4, hash_mb=512, options=custom) as engine:
        engine.analyse(chess.STARTING_FEN, depth=8, multipv=3)
    assert fake.configured_options[0] == {
        "Threads": 4,
        "Hash": 512,
        "Skill Level": 20,
        "UCI_LimitStrength": True,
        "Style": "Aggressive",
        "Book File": "openings.bin",
    }
    assert fake.multipv_values == [3]


def test_uci_probe_reports_combo_values_and_always_quits(monkeypatch, tmp_path):
    binary = tmp_path / "uci-engine.exe"
    binary.write_bytes(b"fake executable")

    class ProbeEngine:
        def __init__(self):
            self.id = {"name": "Test Engine", "author": "Example"}
            self.options = {
                "Style": chess.engine.Option("Style", "combo", "Normal", None, None, ["Normal", "Aggressive"]),
            }
            self.closed = False

        def ping(self):
            return None

        def quit(self):
            self.closed = True

    fake = ProbeEngine()
    monkeypatch.setattr(chess.engine.SimpleEngine, "popen_uci", lambda *_args, **_kwargs: fake)
    result = probe_uci_engine(binary)
    assert result["identity"]["name"] == "Test Engine"
    assert result["options"]["Style"]["choices"] == ["Normal", "Aggressive"]
    assert fake.closed


def test_maia_startup_quits_process_when_option_configuration_fails(monkeypatch, tmp_path):
    binary = tmp_path / "maia3"
    binary.write_bytes(b"fake executable")

    class FailingEngine:
        def __init__(self):
            self.options = {"Elo": object()}
            self.closed = False

        def configure(self, _options):
            raise RuntimeError("bad UCI option")

        def quit(self):
            self.closed = True

    fake = FailingEngine()
    monkeypatch.setattr(chess.engine.SimpleEngine, "popen_uci", lambda *_a, **_k: fake)
    predictor = Maia3Predictor(binary)
    with pytest.raises(RuntimeError, match="bad UCI option"):
        predictor.predict(chess.Board())
    assert fake.closed
    assert predictor._engine is None


def test_analysis_rejects_invalid_fen(monkeypatch, tmp_path):
    binary = tmp_path / "stockfish.exe"
    binary.write_bytes(b"fake executable")
    fake = FakeEngine()
    monkeypatch.setattr(chess.engine.SimpleEngine, "popen_uci", lambda *_args, **_kwargs: fake)
    with Stockfish(binary) as engine, pytest.raises(ValueError, match="invalid chess position"):
        engine.analyse("8/8/8/8/8/8/8/8 w - - 0 1")


def test_time_limited_analysis_passes_time_to_uci(monkeypatch, tmp_path):
    binary = tmp_path / "stockfish.exe"
    binary.write_bytes(b"fake executable")
    fake = FakeEngine()
    monkeypatch.setattr(chess.engine.SimpleEngine, "popen_uci", lambda *_args, **_kwargs: fake)
    with Stockfish(binary) as engine:
        candidate = engine.analyse(chess.STARTING_FEN, depth=None, time_limit=1.25, multipv=1)[0]
    assert fake.limits[0].time == 1.25
    assert candidate.san == "e4"
    with Stockfish(binary) as engine, pytest.raises(ValueError, match="exactly one"):
        engine.analyse(chess.STARTING_FEN, depth=12, time_limit=1.0)
    with Stockfish(binary) as engine, pytest.raises(ValueError, match="time"):
        engine.analyse(chess.STARTING_FEN, depth=None, time_limit=0)


def test_engine_error_restarts_stockfish_and_retries_once(monkeypatch, tmp_path):
    binary = tmp_path / "stockfish.exe"
    binary.write_bytes(b"fake executable")

    class CrashedEngine(FakeEngine):
        quit_called = False

        def analyse(self, _board, _limit, multipv):
            raise chess.engine.EngineError("engine process stopped")

        def quit(self):
            self.quit_called = True

    crashed = CrashedEngine()
    recovered = FakeEngine()
    engines = iter((crashed, recovered))
    monkeypatch.setattr(chess.engine.SimpleEngine, "popen_uci", lambda *_args, **_kwargs: next(engines))

    with Stockfish(binary) as engine:
        result = engine.analyse(chess.STARTING_FEN, depth=8, multipv=1)

    assert crashed.quit_called
    assert recovered.options == [{"Threads": 1, "Hash": 128}]
    assert result[0].san == "e4"


class FakeLiveAnalysis:
    def __init__(self):
        self.current = []
        self.stopped = False
        self._updates = [
            [{"score": chess.engine.PovScore(chess.engine.Cp(20), chess.WHITE),
              "pv": [chess.Move.from_uci("e2e4")]}],
            [{"score": chess.engine.PovScore(chess.engine.Cp(35), chess.WHITE),
              "pv": [chess.Move.from_uci("d2d4")]}],
        ]

    @property
    def multipv(self):
        return self.current

    def __iter__(self):
        for infos in self._updates:
            self.current = infos
            yield infos[0]

    def stop(self):
        self.stopped = True

    def wait(self):
        return None


class FakeLiveEngine(FakeEngine):
    def __init__(self):
        super().__init__()
        self.live_analysis = FakeLiveAnalysis()

    def analysis(self, board, limit, multipv):
        assert board.fen() == chess.STARTING_FEN
        assert limit.time is None
        assert multipv == 1
        return self.live_analysis


def test_live_analysis_streams_candidates_and_stops_on_cancel(monkeypatch, tmp_path):
    binary = tmp_path / "stockfish.exe"
    binary.write_bytes(b"fake executable")
    fake = FakeLiveEngine()
    monkeypatch.setattr(chess.engine.SimpleEngine, "popen_uci", lambda *_args, **_kwargs: fake)
    cancel = threading.Event()
    updates = []

    def report(candidates):
        updates.append(candidates)
        cancel.set()

    with Stockfish(binary) as engine:
        final = engine.analyse_live(
            chess.STARTING_FEN, multipv=1, cancel=cancel, update_interval=0.5, progress=report
        )

    assert updates[0][0].san == "e4"
    assert final[0].san == "d4"
    assert fake.live_analysis.stopped


def test_fixed_limit_analysis_stops_when_cancelled(monkeypatch, tmp_path):
    binary = tmp_path / "stockfish.exe"
    binary.write_bytes(b"fake executable")
    cancel = threading.Event()

    class CancellingAnalysis(FakeLiveAnalysis):
        def __iter__(self):
            self.current = self._updates[0]
            cancel.set()
            yield self.current[0]

    class CancellableEngine(FakeEngine):
        def __init__(self):
            super().__init__()
            self.analysis_result = CancellingAnalysis()

        def analysis(self, board, limit, multipv):
            assert board.fen() == chess.STARTING_FEN
            assert limit.depth == 8
            assert multipv == 1
            return self.analysis_result

    fake = CancellableEngine()
    monkeypatch.setattr(chess.engine.SimpleEngine, "popen_uci", lambda *_args, **_kwargs: fake)
    with Stockfish(binary) as engine:
        result = engine.analyse(chess.STARTING_FEN, depth=8, multipv=1, cancel=cancel)

    assert fake.analysis_result.stopped
    assert result[0].san == "e4"


def test_live_analysis_validates_settings_and_fen(monkeypatch, tmp_path):
    binary = tmp_path / "stockfish.exe"
    binary.write_bytes(b"fake executable")
    fake = FakeLiveEngine()
    monkeypatch.setattr(chess.engine.SimpleEngine, "popen_uci", lambda *_args, **_kwargs: fake)
    with Stockfish(binary) as engine:
        with pytest.raises(ValueError, match="update interval"):
            engine.analyse_live(chess.STARTING_FEN, cancel=threading.Event(), update_interval=0)
        with pytest.raises(ValueError, match="invalid chess position"):
            engine.analyse_live("8/8/8/8/8/8/8/8 w - - 0 1", cancel=threading.Event())


def test_lichess_cloud_engine_converts_streamed_uci_variations(monkeypatch):
    packet = {"time": 100, "depth": 15, "nodes": 1000, "pvs": [
        {"depth": 15, "cp": 35, "moves": ["e2e4", "e7e5"]},
        {"depth": 15, "cp": 21, "moves": ["d2d4", "d7d5"]},
    ]}
    response = io.BytesIO((json.dumps(packet) + "\n").encode())
    seen = {}

    def fake_urlopen(request, timeout):
        seen["request"] = request
        seen["timeout"] = timeout
        return response

    monkeypatch.setattr(engine_module, "urlopen", fake_urlopen)
    remote = LichessExternalEngine("eei_example", "client-secret")
    candidates = remote.analyse(chess.STARTING_FEN, depth=15, multipv=2, perspective=chess.BLACK)
    assert [(item.san, item.score_cp, item.pv) for item in candidates] == [
        ("e4", -35, "e4 e5"), ("d4", -21, "d4 d5"),
    ]
    body = json.loads(seen["request"].data)
    assert body["clientSecret"] == "client-secret"
    assert body["work"]["initialFen"] == chess.STARTING_FEN
    assert body["work"]["moves"] == []
    assert body["work"]["depth"] == 15


def test_lichess_cloud_engine_rejects_unsupported_root_moves_and_checks_limits(monkeypatch):
    monkeypatch.setattr(engine_module, "urlopen", lambda *_args, **_kwargs: pytest.fail("must validate before requesting"))
    remote = LichessExternalEngine("eei_example", "secret")
    only_d4 = [chess.Move.from_uci("d2d4")]
    with pytest.raises(ValueError, match="does not accept root-move restrictions"):
        remote.analyse(chess.STARTING_FEN, depth=8, multipv=2, root_moves=only_d4)
    with pytest.raises(ValueError, match="one to five"):
        remote.analyse(chess.STARTING_FEN, depth=8, multipv=6)


def test_lichess_cloud_engine_list_requires_token_and_parses_registry(monkeypatch):
    with pytest.raises(ValueError, match="engine:read"):
        list_lichess_external_engines("")
    response = io.BytesIO(json.dumps([{
        "id": "eei_example", "name": "Remote Stockfish", "clientSecret": "secret",
    }]).encode())
    requests = []

    def fake_urlopen(request, timeout):
        requests.append(request)
        return response

    monkeypatch.setattr(engine_module, "urlopen", fake_urlopen)
    result = list_lichess_external_engines("account-token")
    assert result[0]["name"] == "Remote Stockfish"
    assert requests[0].get_header("Authorization") == "Bearer account-token"
