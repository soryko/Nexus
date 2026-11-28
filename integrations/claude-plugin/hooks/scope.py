"""Read-only enrolment check shared by the plugin's command hooks.

It asks the installed project-scope resolver whether `cwd` is an enrolled checkout. It never
enrols anything and never opens a store. Anything it cannot determine is "unknown", and the
callers treat unknown like not enrolled: say nothing about memory.

A catalog repo also has an owner mode. `mode()` reads it from the catalog's own row for the repo,
read-only, without opening any memory. A catalog repo whose mode cannot be read counts as recall
only, so no hook ever invites a write the grant would refuse.
"""
import inspect
import os
import sqlite3
import sys
from urllib.parse import quote
from contextlib import contextmanager
from pathlib import Path


def capture_policy():
    """"autonomous" unless NEXUS_CAPTURE_POLICY=explicit; the launcher applies the same rule.

    An unrecognised value is treated as explicit, the more conservative mode.
    """
    value = os.environ.get("NEXUS_CAPTURE_POLICY", "").strip().lower()
    return "autonomous" if value in ("", "autonomous") else "explicit"


@contextmanager
def _resolver(cwd):
    """Yield the installed project_scope module, or None when it or an absolute cwd is missing."""
    # NEXUS_SCOPE_BIN / NEXUS_SCOPE_HOME are test knobs for disposable profiles; unset in normal use.
    if os.environ.get("NEXUS_SCOPE_HOME"):
        os.environ["HOME"] = os.environ["NEXUS_SCOPE_HOME"]
    bin_dir = Path(os.environ.get("NEXUS_SCOPE_BIN") or Path("~/.local/share/nexus-memory/project-scopes-v1/bin").expanduser())
    if not (bin_dir / "project_scope.py").is_file() or not cwd or not os.path.isabs(cwd):
        yield None
        return
    sys.path.insert(0, str(bin_dir))
    try:
        import project_scope
        yield project_scope
    finally:
        sys.path.remove(str(bin_dir))


def _corroborated(project_scope, cwd):
    """Resolve `cwd`; None when unenrolled or when CLAUDE_PROJECT_DIR names another checkout.

    Raises project_scope.ScopeError as resolve() does.
    """
    resolved = _resolve(project_scope, Path(cwd))
    if resolved is None:
        return None
    declared = os.environ.get("CLAUDE_PROJECT_DIR")
    if declared and Path(declared) != Path(cwd):
        # A subdirectory may corroborate the same checkout; another enrolled
        # project (or another worktree) must not enable this hook.
        if _resolve(project_scope, Path(declared)).checkout != resolved.checkout:
            return None
    return resolved


def _resolve(project_scope, workspace):
    """Resolve, admitting catalog repos when the installed resolver knows them. These hooks reach
    no memory, so they may see a catalog repo; an older resolver only knows legacy stores."""
    try:
        catalog_aware = "allow_catalog" in inspect.signature(project_scope.resolve).parameters
    except (TypeError, ValueError):
        catalog_aware = False
    if catalog_aware:
        return project_scope.resolve(workspace, allow_catalog=True)
    return project_scope.resolve(workspace)


PROJECT_CEILING = ("SELECT ceiling FROM admin_projects JOIN spaces USING(space_id) JOIN stores USING(store_id) "
                   "WHERE project_id=? AND title=? AND kind='project' AND state='active'")


def ceiling(resolved):
    """The owner mode of a resolved project: "legacy" for a per-project store; for a catalog repo
    "maintain", "off" or "recall". A catalog that cannot be read, or that has no space for the
    repo yet, gives "recall"."""
    catalog = getattr(resolved, "catalog", None)
    if catalog is None:
        return "legacy"
    try:
        db = sqlite3.connect(f"file:{quote(str(catalog))}?mode=ro", uri=True, timeout=1)
        try:
            db.execute("PRAGMA query_only=1")
            row = db.execute(PROJECT_CEILING, (resolved.id, resolved.id)).fetchone()
        finally:
            db.close()
    except (sqlite3.Error, OSError, AttributeError):
        return "recall"
    return row[0] if row and row[0] in ("maintain", "off") else "recall"


def mode(cwd):
    """None when not enrolled or undeterminable (say nothing), else what ceiling() reports."""
    resolved = project(cwd)
    if resolved is None:
        return None
    return ceiling(resolved)


def project(cwd):
    """The resolved enrolled project for `cwd`, or None when not enrolled or undeterminable."""
    try:
        with _resolver(cwd) as project_scope:
            return _corroborated(project_scope, cwd) if project_scope is not None else None
    except Exception:
        return None


def enrollment(cwd):
    """Return "enrolled", "not-enrolled" or "unknown"."""
    try:
        with _resolver(cwd) as project_scope:
            if project_scope is None:
                return "unknown"
            try:
                if _corroborated(project_scope, cwd) is None:
                    return "not-enrolled"
            except project_scope.ScopeError:
                return "not-enrolled"
            return "enrolled"
    except Exception:
        return "unknown"
