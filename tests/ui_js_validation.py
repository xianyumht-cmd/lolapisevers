"""Shared syntax-check policy for CI and offline deployment preflight."""

import shutil
import subprocess
from pathlib import Path
from typing import Iterable


def check_javascript(paths: Iterable[Path], *, allow_missing_node: bool = False) -> None:
    scripts = tuple(paths)
    for path in scripts:
        if not path.is_file():
            raise FileNotFoundError(f"Required JavaScript asset missing: {path}")
    node = shutil.which("node") or shutil.which("node.exe")
    if node is None:
        if not allow_missing_node:
            raise SystemExit("Node.js is required for CI JavaScript syntax validation.")
        print("WARNING: Node.js not found; local JavaScript syntax recheck skipped. "
              "Verified package CI validation remains required.")
        return
    for path in scripts:
        subprocess.run([node, "--check", str(path)], check=True)
