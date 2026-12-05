"""Package the user-triggered browser extension as a ZIP for unpacking."""

from __future__ import annotations

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXTENSION = ROOT / "browser" / "extension"
OUTPUT = ROOT / "dist" / "NVDAChessBrowserExtension.zip"


def main() -> None:
    if not (EXTENSION / "manifest.json").is_file():
        raise SystemExit("The browser extension manifest is missing.")
    OUTPUT.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(OUTPUT, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(EXTENSION.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(EXTENSION).as_posix())
    print(OUTPUT)


if __name__ == "__main__":
    main()
