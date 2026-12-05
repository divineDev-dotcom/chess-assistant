"""Package the user-triggered browser extension as a ZIP for unpacking."""

from __future__ import annotations

import zipfile
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXTENSION = ROOT / "browser" / "extension"


def main() -> None:
    manifest_path = EXTENSION / "manifest.json"
    if not manifest_path.is_file():
        raise SystemExit("The browser extension manifest is missing.")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    version = str(manifest.get("version", ""))
    if not version or any(not part.isdigit() for part in version.split(".")):
        raise SystemExit("The browser extension manifest must contain a numeric dotted version.")
    output = ROOT / "dist" / f"NVDAChessBrowserExtension-{version}.zip"
    output.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(EXTENSION.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(EXTENSION).as_posix())
    print(output)


if __name__ == "__main__":
    main()
