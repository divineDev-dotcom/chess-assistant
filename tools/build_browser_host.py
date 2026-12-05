"""Build the browser Native Messaging host executable for Windows."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    try:
        import PyInstaller  # noqa: F401
    except ImportError as exc:
        raise SystemExit("Install the browser-host extra first: python -m pip install -e '.[browser-host]'") from exc
    output_dir = ROOT / "dist"
    output_dir.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="nvda-chess-browser-host-") as temp:
        work = Path(temp)
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", "--onefile", "--console",
            "--name", "NVDAChessBrowserHost", "--distpath", str(output_dir),
            "--workpath", str(work / "work"), "--specpath", str(work),
            "--paths", str(ROOT / "src"), str(ROOT / "tools" / "browser_native_host.py"),
        ], check=True, cwd=ROOT)
    print(output_dir / "NVDAChessBrowserHost.exe")


if __name__ == "__main__":
    main()
