import ast
from pathlib import Path


def test_global_plugin_exposes_remappable_chess_assistant_gestures():
    source_path = Path(__file__).parents[1] / "addon" / "globalPlugins" / "chessAssistant.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    plugin = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "GlobalPlugin")
    expected = {
        "script_openChessAssistant": ("kb:NVDA+shift+alt+c", "Open NVDA Chess Assistant"),
        "script_analyzePosition": ("kb:NVDA+shift+alt+a", "Analyze the selected saved-game position with Stockfish"),
        "script_announceBestMove": ("kb:NVDA+shift+alt+m", "Announce the best saved Stockfish candidate"),
        "script_announceEvaluation": ("kb:NVDA+shift+alt+e", "Announce the selected position evaluation"),
        "script_announcePosition": ("kb:NVDA+shift+alt+p", "Announce the selected game position or live game position"),
        "script_announceOpening": ("kb:NVDA+shift+alt+o", "Announce the selected game's opening"),
        "script_announceGameStatus": ("kb:NVDA+shift+alt+g", "Announce the selected game's result and player color"),
        "script_askCoach": ("kb:NVDA+shift+alt+q", "Ask the AI coach about the selected position"),
        "script_openHistory": ("kb:NVDA+shift+alt+h", "Open historical game statistics"),
    }
    actual = {}
    for function in (node for node in plugin.body if isinstance(node, ast.FunctionDef)):
        for decorator in function.decorator_list:
            if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Name) or decorator.func.id != "script":
                continue
            properties = {keyword.arg: ast.literal_eval(keyword.value) for keyword in decorator.keywords}
            actual[function.name] = (properties["gesture"], properties["description"])
            assert properties["category"] == "Chess Assistant"
    assert actual == expected
    assert len({gesture for gesture, _ in actual.values()}) == len(actual)


def test_addon_announcement_bridge_routes_speech_and_braille_independently():
    source_path = Path(__file__).parents[1] / "addon" / "globalPlugins" / "chessAssistant.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    plugin = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "GlobalPlugin")
    method = next(node for node in plugin.body if isinstance(node, ast.FunctionDef) and node.name == "_nvda_announce")
    calls = [node for node in ast.walk(method) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Attribute) and node.func.attr == "message"]
    assert len(calls) == 3
    assert all(any(keyword.arg == "speechPriority" and isinstance(keyword.value, ast.Name)
                   and keyword.value.id == "speech_priority" for keyword in call.keywords) for call in calls)
    assert any(any(keyword.arg == "brailleText" and isinstance(keyword.value, ast.Constant)
                   and keyword.value.value == "" for keyword in call.keywords) for call in calls)
    assert any(call.args and isinstance(call.args[0], ast.Constant) and call.args[0].value == ""
               and any(keyword.arg == "brailleText" for keyword in call.keywords) for call in calls)


def test_addon_initializes_bundled_pywin32_site_paths_when_present():
    source_path = Path(__file__).parents[1] / "addon" / "globalPlugins" / "chessAssistant.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Attribute) and node.func.attr == "addsitedir"]
    assert len(calls) == 1
    assert calls[0].args and isinstance(calls[0].args[0], ast.Call)
