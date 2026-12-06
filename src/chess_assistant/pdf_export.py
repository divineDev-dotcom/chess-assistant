"""Small dependency-free text-to-PDF exporter for accessible reports."""

from __future__ import annotations

import textwrap
from pathlib import Path


def write_text_pdf(text: str, destination: str | Path) -> Path:
    """Write plain text as paginated A4/Letter-compatible Helvetica PDF."""
    target = Path(destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for source in str(text).splitlines() or [""]:
        if not source:
            lines.append("")
        else:
            lines.extend(textwrap.wrap(source, width=92, replace_whitespace=True,
                                       drop_whitespace=True, break_long_words=True) or [""])
    page_lines = [lines[index:index + 48] for index in range(0, len(lines), 48)] or [[]]

    def pdf_string(value: str) -> bytes:
        encoded = value.encode("cp1252", errors="replace")
        escaped = encoded.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
        return b"(" + escaped + b")"

    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",  # pages object is filled after page references are known
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    page_ids = []
    for number, page in enumerate(page_lines, 1):
        page_id = len(objects) + 1
        stream_id = page_id + 1
        page_ids.append(page_id)
        commands = ["BT", "/F1 10 Tf", "48 756 Td", "13 TL"]
        for line in page:
            commands.extend([f"{pdf_string(line).decode('latin-1')} Tj", "T*"])
        commands.extend([f"0 -8 Td", f"/F1 8 Tf", f"(Page {number} of {len(page_lines)}) Tj", "ET"])
        stream = "\n".join(commands).encode("latin-1")
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {stream_id} 0 R >>".encode("ascii")
        )
        objects.append(b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream")
    kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    objects[1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")
    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for index, content in enumerate(objects, 1):
        offsets.append(len(output))
        output.extend(f"{index} 0 obj\n".encode("ascii"))
        output.extend(content)
        output.extend(b"\nendobj\n")
    xref = len(output)
    output.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii")
    )
    target.write_bytes(output)
    return target
