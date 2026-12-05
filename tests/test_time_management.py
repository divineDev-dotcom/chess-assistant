from chess_assistant.time_management import summarize_clock_usage


def test_clock_summary_estimates_only_exact_players_own_clock_deltas():
    pgn = '''[Event "Clocked"]
[White "Alice"]
[Black "Bob"]
[TimeControl "300+2"]
[Result "*"]

1. e4 {[%clk 0:04:57]} e5 {[%clk 0:04:58]} 2. Nf3 {[%clk 0:00:45]} d6 {[%clk 0:04:50]} *'''

    summary = summarize_clock_usage([pgn], "Alice")

    assert "clock annotations found in 1 of 1" in summary
    assert "Your moves with recorded remaining time: 2" in summary
    assert "129.5 seconds average across 2 moves" in summary
    assert "1 of 2 (50.0%)" in summary
    assert "do not infer why a move took longer" in summary


def test_clock_summary_handles_missing_and_unsupported_clock_data():
    no_clocks = '[Event "No clocks"]\n[White "Alice"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 e5 *'
    unsupported = ('[Event "Unsupported"]\n[White "Alice"]\n[Black "Bob"]\n'
                   '[TimeControl "40/7200:3600"]\n[Result "*"]\n\n1. e4 {[%clk 1:59:00]} *')

    summary = summarize_clock_usage([no_clocks, unsupported], "Alice")

    assert "clock annotations found in 1 of 2 matching saved game(s)" in summary
    assert "Your moves with recorded remaining time: 1" in summary
    assert "unsupported or missing time-control headers from time-spent estimates" in summary
    assert "Estimated time spent per move is unavailable" in summary


def test_clock_summary_requires_exact_player_header_and_reports_scan_bound():
    pgn = '[Event "Other"]\n[White "Alice2"]\n[Black "Bob"]\n[Result "*"]\n\n1. e4 *'

    summary = summarize_clock_usage([pgn], "Alice", truncated=True)

    assert "no readable saved PGNs matched this player" in summary
    assert "scan reached its data limit" in summary
