"""Thin shim re-exporting from ``nexus_memory.project_scope``."""
from __future__ import annotations

from pathlib import Path
import sys


def _ensure_src_on_path() -> None:
    here = Path(__file__).resolve()
    for parent in here.parents[:5]:
        src = parent / "src"
        if (src / "nexus_memory" / "project_scope.py").is_file():
            src_str = str(src)
            if src_str not in sys.path:
                sys.path.insert(0, src_str)
            pkg = sys.modules.get("nexus_memory")
            pkg_dir = str(src / "nexus_memory")
            if pkg is not None and hasattr(pkg, "__path__") and pkg_dir not in pkg.__path__:
                pkg.__path__.insert(0, pkg_dir)
            return


_ensure_src_on_path()

from nexus_memory import project_scope as _impl  # noqa: E402
from nexus_memory.project_scope import *  # noqa: E402, F403

__all__ = [name for name in dir(_impl) if not name.startswith("_")]

if __name__ == "project_scope":
    sys.modules[__name__] = _impl
