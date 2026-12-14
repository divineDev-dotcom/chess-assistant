import zipfile

import pytest

from chess_assistant.tournament_data import TournamentImportError, read_round_sheet


def test_pairing_csv_infers_color_and_canonicalizes_result_for_event_player(tmp_path):
    path = tmp_path / "pairings.csv"
    path.write_text(
        "Round,White,Black,Result,Notes\n"
        "1,Alice,Bob,1-0,Won with White\n"
        "2,Carol,Alice,½-½,Draw\n"
        "3,Alice,Dan,*,Not played\n",
        encoding="utf-8",
    )

    rounds = read_round_sheet(path, player_name="Alice")

    assert rounds == [
        {"round_label": "1", "opponent": "Bob", "color": "white", "result": "1-0",
         "status": "played", "notes": "Won with White"},
        {"round_label": "2", "opponent": "Carol", "color": "black", "result": "1/2-1/2",
         "status": "played", "notes": "Draw"},
        {"round_label": "3", "opponent": "Dan", "color": "white", "result": "*",
         "status": "scheduled", "notes": "Not played"},
    ]


def test_csv_player_score_is_converted_to_white_perspective_result(tmp_path):
    path = tmp_path / "scores.csv"
    path.write_text(
        "Round;Opponent;Color;Result\n"
        "Round 1;Bob;White;1\n"
        "Round 2;Carol;Black;0\n"
        "Round 3;Dan;Black;1/2\n",
        encoding="utf-8",
    )

    rounds = read_round_sheet(path)

    assert [(item["result"], item["status"]) for item in rounds] == [
        ("1-0", "played"), ("1-0", "played"), ("1/2-1/2", "played"),
    ]


def test_xlsx_pairing_sheet_reads_shared_strings_and_links_player_by_name(tmp_path):
    path = tmp_path / "chess-results.xlsx"
    shared = ["Round", "White", "Black", "Result", "Round 1", "Alice", "Bob", "1-0"]
    shared_xml = "".join(f"<si><t>{value}</t></si>" for value in shared)
    sheet_xml = """<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
      <sheetData>
        <row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c>
          <c r="C1" t="s"><v>2</v></c><c r="D1" t="s"><v>3</v></c></row>
        <row r="2"><c r="A2" t="s"><v>4</v></c><c r="B2" t="s"><v>5</v></c>
          <c r="C2" t="s"><v>6</v></c><c r="D2" t="s"><v>7</v></c></row>
      </sheetData></worksheet>"""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as book:
        book.writestr("xl/workbook.xml", """<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
          xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
          <sheets><sheet name="Pairings" sheetId="1" r:id="rId1"/></sheets></workbook>""")
        book.writestr("xl/_rels/workbook.xml.rels", """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
          <Relationship Id="rId1" Target="worksheets/sheet1.xml" Type="worksheet"/></Relationships>""")
        book.writestr("xl/sharedStrings.xml", f"""<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">{shared_xml}</sst>""")
        book.writestr("xl/worksheets/sheet1.xml", sheet_xml)

    rounds = read_round_sheet(path, player_name="Alice")

    assert rounds == [{
        "round_label": "Round 1", "opponent": "Bob", "color": "white", "result": "1-0",
        "status": "played", "notes": "",
    }]


def test_pairing_csv_finds_table_after_chess_results_preamble(tmp_path):
    path = tmp_path / "chess-results.csv"
    path.write_text(
        "From the Tournament-Database of Chess-Results\n"
        "Spring Open 2026\n"
        "Last update 12.12.2026\n"
        "Round,White,Black,Result\n"
        "1,Alice,Bob,1-0\n",
        encoding="utf-8",
    )

    assert read_round_sheet(path, player_name="Alice") == [{
        "round_label": "1", "opponent": "Bob", "color": "white", "result": "1-0",
        "status": "played", "notes": "",
    }]


def test_chess_results_starting_rank_export_explains_missing_pairings(tmp_path):
    path = tmp_path / "chessResultsList.csv"
    path.write_text(
        "From Chess-Results\nSpring Open 2026\nStarting rank\n"
        "No.,,Name,FideID,FED,Rtg\n1,,Alice,123,IND,1500\n",
        encoding="utf-8",
    )

    with pytest.raises(TournamentImportError, match="Starting rank/player list"):
        read_round_sheet(path, player_name="Alice")


@pytest.mark.parametrize("contents,player,error", [
    ("Round,White,Black\n1,Alice,Bob\n", "", "Set the event's player name"),
    ("Round,White,Black\n1,Carol,Bob\n", "Alice", "does not contain the event player"),
    ("Round,Opponent,Color,Result\n1,Bob,Unknown,1\n", "", "unsupported result"),
    ("Round,Opponent\n1,Bob\n1,Carol\n", "", "duplicate round labels"),
])
def test_invalid_pairing_rows_are_rejected_without_partial_import(tmp_path, contents, player, error):
    path = tmp_path / "invalid.csv"
    path.write_text(contents, encoding="utf-8")

    with pytest.raises(TournamentImportError, match=error):
        read_round_sheet(path, player_name=player)
