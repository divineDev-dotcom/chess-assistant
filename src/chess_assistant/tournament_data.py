"""Safe import of organizer-supplied round sheets in a simple CSV format."""

from __future__ import annotations

import csv
import io
import re
import unicodedata
from collections import Counter
from pathlib import Path
import posixpath
import zipfile
from xml.etree import ElementTree


class TournamentImportError(ValueError):
    pass


def _xlsx_to_csv(path: Path) -> str:
    """Read the first worksheet from a bounded, macro-free OOXML workbook."""
    ns = {"r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}
    try:
        with zipfile.ZipFile(path) as book:
            entries = book.infolist()
            if sum(item.file_size for item in entries) > 100_000_000:
                raise TournamentImportError("The workbook expands beyond the 100 MB safety limit.")
            workbook = ElementTree.fromstring(book.read("xl/workbook.xml"))
            rels = ElementTree.fromstring(book.read("xl/_rels/workbook.xml.rels"))
            relation_map = {item.attrib["Id"]: item.attrib["Target"] for item in rels}
            first_sheet = next(iter(workbook.findall(".//{*}sheet")), None)
            if first_sheet is None:
                raise TournamentImportError("The workbook has no worksheet.")
            target = relation_map.get(first_sheet.attrib.get(f"{{{ns['r']}}}id"))
            if not target:
                raise TournamentImportError("The workbook's first worksheet could not be located.")
            sheet_path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join("xl", target))
            shared: list[str] = []
            if "xl/sharedStrings.xml" in book.namelist():
                shared_root = ElementTree.fromstring(book.read("xl/sharedStrings.xml"))
                shared = ["".join(node.text or "" for node in item.iter() if node.tag.rsplit("}", 1)[-1] == "t")
                          for item in shared_root if item.tag.rsplit("}", 1)[-1] == "si"]
            sheet_info = book.getinfo(sheet_path)
            if sheet_info.file_size > 30_000_000:
                raise TournamentImportError("The first worksheet exceeds the 30 MB sheet limit.")
            sheet = ElementTree.fromstring(book.read(sheet_path))
    except TournamentImportError:
        raise
    except (OSError, KeyError, StopIteration, zipfile.BadZipFile, ElementTree.ParseError) as exc:
        raise TournamentImportError(f"Could not parse the XLSX workbook: {exc}") from exc

    def col_index(reference: str) -> int:
        value = 0
        for character in re.match(r"[A-Z]+", reference.upper()).group(0):
            value = value * 26 + ord(character) - 64
        return value - 1

    output = io.StringIO()
    writer = csv.writer(output)
    rows = sheet.findall(".//{*}sheetData/{*}row")
    if len(rows) > 5001:
        raise TournamentImportError("The workbook exceeds the 5,000-row import limit.")
    for row in rows:
        cells: dict[int, str] = {}
        for cell in row.findall("{*}c"):
            reference = cell.attrib.get("r", "")
            match = re.match(r"[A-Z]+", reference.upper())
            if not match:
                continue
            index = col_index(reference)
            kind = cell.attrib.get("t")
            if kind == "inlineStr":
                value = "".join(node.text or "" for node in cell.iter() if node.tag.rsplit("}", 1)[-1] == "t")
            else:
                value_node = cell.find("{*}v")
                value = value_node.text if value_node is not None and value_node.text else ""
                if kind == "s" and value:
                    try:
                        value = shared[int(value)]
                    except (ValueError, IndexError) as exc:
                        raise TournamentImportError("The workbook contains a broken shared-string reference.") from exc
            cells[index] = value
        writer.writerow([cells.get(index, "") for index in range(max(cells, default=-1) + 1)])
    return output.getvalue()


def _key(value: str) -> str:
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode().casefold()
    return re.sub(r"[^a-z0-9]+", "", value)


def read_round_sheet(path: str | Path, *, player_name: str = "", max_bytes: int = 5_000_000,
                     max_rows: int = 5000) -> list[dict[str, str | None]]:
    """Read normalized CSV/XLSX Round/Opponent/Color/Result data; infer pairing color when possible."""
    file = Path(path)
    if file.stat().st_size > max_bytes:
        raise TournamentImportError("Tournament CSV exceeds the 5 MB import limit.")
    if file.suffix.casefold() == ".xlsx":
        text = _xlsx_to_csv(file)
    else:
        try:
            text = file.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise TournamentImportError(f"Could not read tournament CSV as UTF-8: {exc}") from exc
    if not text.strip():
        raise TournamentImportError("Tournament CSV is empty.")
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    raw_rows = list(csv.reader(io.StringIO(text), dialect=dialect))
    if not raw_rows:
        raise TournamentImportError("Tournament CSV needs a header row.")
    aliases = {
        "round": {"round", "rd", "roundnumber", "roundno", "runde"},
        "opponent": {"opponent", "against", "opponentname"},
        "color": {"color", "colour", "side"},
        "result": {"result", "score", "points", "point", "outcome"},
        "white": {"white", "whiteplayer", "whiteplayername"},
        "black": {"black", "blackplayer", "blackplayername"},
        "notes": {"notes", "comment", "remarks"},
    }
    mapped: dict[str, str] = {}
    header_index = None
    # Chess-Results exports commonly put the event title and export timestamp
    # above the actual table headings. Search a small bounded preamble instead
    # of assuming that the first row is the header.
    for index, candidate in enumerate(raw_rows[:30]):
        candidate_map: dict[str, str] = {}
        for column in candidate:
            normalized = _key(column or "")
            for target, names in aliases.items():
                if normalized in names and target not in candidate_map:
                    candidate_map[target] = column
        if "round" in candidate_map and ("opponent" in candidate_map or {"white", "black"} <= candidate_map.keys()):
            mapped, header_index = candidate_map, index
            break
    if "round" not in mapped or not ("opponent" in mapped or {"white", "black"} <= mapped.keys()):
        flattened = " ".join(_key(cell) for row in raw_rows[:30] for cell in row)
        if "startingrank" in flattened and ("fideid" in flattened or "federation" in flattened):
            raise TournamentImportError(
                "This Chess-Results file is a Starting rank/player list. It contains the tournament roster, "
                "but no round pairings or results to import. On Chess-Results, open the tournament's "
                "pairings/rounds page and export the round pairings sheet instead."
            )
        raise TournamentImportError(
            "Could not find a round-pairings table in the first 30 rows. The table needs Round and Opponent "
            "columns, or Round, White, and Black columns. Optional columns are Color, Result, and Notes."
        )
    data_rows = raw_rows[header_index + 1:]
    username = player_name.strip().casefold()
    imported: list[dict[str, str | None]] = []
    for line, values in enumerate(data_rows, header_index + 2):
        if line - header_index - 1 > max_rows:
            raise TournamentImportError(f"Tournament CSV exceeds the {max_rows:,}-row import limit.")
        source = {column: values[index] if index < len(values) else ""
                  for index, column in enumerate(raw_rows[header_index])}
        row = {name: (source.get(column) or "").strip() for name, column in mapped.items()}
        round_label = row.get("round", "")
        if not round_label:
            continue
        color_text = row.get("color", "").casefold()
        color = "white" if color_text in {"white", "w", "1"} else "black" if color_text in {"black", "b", "2"} else None
        opponent = row.get("opponent", "")
        if not opponent and "white" in row and "black" in row:
            white, black = row["white"], row["black"]
            if username and white.casefold() == username:
                color, opponent = "white", black
            elif username and black.casefold() == username:
                color, opponent = "black", white
            else:
                if not username:
                    raise TournamentImportError(
                        "Set the event's player name before importing White/Black pairings so the app can identify your opponent."
                    )
                raise TournamentImportError(
                    f"CSV row {line} does not contain the event player {player_name!r} in either pairing column."
                )
        if not opponent:
            raise TournamentImportError(f"CSV row {line} has a round but no opponent.")
        if len(round_label) > 40 or len(opponent) > 100:
            raise TournamentImportError(f"CSV row {line} exceeds the round-label or opponent-name length limit.")
        raw_result = row.get("result", "").strip().casefold().replace(" ", "")
        result_map = {"1-0": "1-0", "10": "1-0", "whitewin": "1-0", "0-1": "0-1",
                      "01": "0-1", "blackwin": "0-1", "1/2-1/2": "1/2-1/2", "½-½": "1/2-1/2",
                      "draw": "1/2-1/2", "½": "1/2-1/2", "1/2": "1/2-1/2",
                      "0.5": "1/2-1/2", "=": "1/2-1/2", "*": "*", "": "*"}
        result = result_map.get(raw_result)
        if result is None and raw_result in {"1", "+"}:
            result = ("1-0" if color == "white" else "0-1") if color else None
        elif result is None and raw_result in {"0", "-"}:
            result = ("0-1" if color == "white" else "1-0") if color else None
        if result is None:
            raise TournamentImportError(f"CSV row {line} has an unsupported result {row.get('result')!r}.")
        imported.append({"round_label": round_label, "opponent": opponent, "color": color,
                         "result": result, "status": "scheduled" if result == "*" else "played",
                         "notes": row.get("notes", "")[:12000]})
    if not imported:
        raise TournamentImportError("No tournament round records were found in this CSV.")
    labels = [row["round_label"] for row in imported]
    duplicates = sorted(label for label, count in Counter(labels).items() if count > 1)
    if duplicates:
        raise TournamentImportError("CSV contains duplicate round labels: " + ", ".join(duplicates[:10]))
    return imported
