#!/usr/bin/env python3
"""Thin shim delegating to ``nexus_memory.launcher``."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent


def _prepare_sys_path() -> None:
    for parent in _HERE.parents[:4]:
        src = parent / "src"
        if (src / "nexus_memory" / "launcher.py").is_file():
            src_str = str(src)
            if src_str not in sys.path:
                sys.path.insert(0, src_str)
            pkg = sys.modules.get("nexus_memory")
            pkg_dir = str(src / "nexus_memory")
            if pkg is not None and hasattr(pkg, "__path__") and pkg_dir not in pkg.__path__:
                pkg.__path__.insert(0, pkg_dir)
            here_str = str(_HERE)
            if here_str not in sys.path:
                sys.path.append(here_str)
            return
    here_str = str(_HERE)
    if here_str not in sys.path:
        sys.path.insert(0, here_str)


_prepare_sys_path()

try:
    from nexus_memory.launcher import capture_policy, main, run_atlas  # noqa: E402
except ImportError:
    if __name__ != "__main__":
        raise
    if sys.argv[1:2] == ["atlas"]:
        has_pkg = importlib.util.find_spec("nexus_memory") is not None
        has_atlas = has_pkg and importlib.util.find_spec("nexus_memory.atlas") is not None
        if has_pkg and not has_atlas:
            print("This Nexus runtime does not include Atlas; install a newer Nexus wheel.", file=sys.stderr)
        else:
            print("Atlas needs the installed Nexus interpreter (run this launcher with its python).", file=sys.stderr)
        raise SystemExit(1)
    raise

if __name__ == "__main__":
    raise SystemExit(main(script_dir=_HERE))
