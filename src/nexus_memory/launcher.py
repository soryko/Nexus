"""Start Nexus in an enrolled checkout. Enrollment is an explicit owner command."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys

if __name__ == '__main__' and __package__ is None:
    _src_dir = str(Path(__file__).resolve().parents[1])
    if _src_dir not in sys.path:
        sys.path.insert(0, _src_dir)

from nexus_memory.domain.errors import NexusError
from nexus_memory.domain.models import Scope
from nexus_memory.memory import MemoryService
from nexus_memory.project_scope import ScopeError, enroll, host_project, recover, resolve
from nexus_memory.storage import SQLiteRepository


def capture_policy() -> str:
    """The Claude hooks launch's capture policy: autonomous unless NEXUS_CAPTURE_POLICY=explicit.

    The plugin's command hooks read the same variable, so the cue, the guard and the Stop check
    agree. An unrecognised value falls back to explicit, the more conservative mode, and says so.
    """
    value = os.environ.get('NEXUS_CAPTURE_POLICY', '').strip().lower()
    if value in ('', 'autonomous'):
        return 'autonomous'
    if value != 'explicit':
        print('Nexus: unrecognised NEXUS_CAPTURE_POLICY; using explicit.', file=sys.stderr)
    return 'explicit'


def run_atlas(checkout: Path, open_browser: bool) -> int:
    """Serve the viewer. Needs the installed Nexus interpreter; never enrolls or writes."""
    if not checkout.is_absolute():
        print('Atlas needs an absolute checkout path.', file=sys.stderr)
        return 1
    try:
        from nexus_memory.atlas.binding import open_binding
        from nexus_memory.atlas.server import serve
        from nexus_memory.domain.errors import NexusError
    except ImportError as error:
        if (error.name or '').startswith('nexus_memory.atlas'):
            print('This Nexus runtime does not include Atlas; install a newer Nexus wheel.', file=sys.stderr)
        else:
            print('Atlas needs the installed Nexus interpreter (run this launcher with its python).', file=sys.stderr)
        return 1
    try:
        serve(open_binding(checkout, resolve), open_browser)
    except NexusError as error:
        print(f'Atlas unavailable: {error}', file=sys.stderr)
        return 1
    except OSError:
        print('Atlas could not start its local server.', file=sys.stderr)
        return 1
    return 0


def run_purge(args: argparse.Namespace) -> int:
    """Physically erase one memory or all tombstoned memories from an owner store."""
    if args.checkout is not None:
        if args.db is not None or args.namespace is not None:
            print('Nexus purge: do not combine checkout with --db or --namespace.', file=sys.stderr)
            return 2
        if not args.checkout.is_absolute():
            print('Nexus purge: checkout path must be absolute.', file=sys.stderr)
            return 2
        try:
            project = resolve(args.checkout)
        except (ScopeError, OSError, subprocess.SubprocessError) as error:
            print(f'Nexus purge failed: {error}', file=sys.stderr)
            return 1
        db_path = project.database
        namespace = project.id
    else:
        if args.db is None or not args.namespace:
            print('Nexus purge: provide either <checkout> or both --db and --namespace.', file=sys.stderr)
            return 2
        db_path = args.db
        namespace = args.namespace

    if not db_path.exists():
        print('Nexus purge failed: database file does not exist.', file=sys.stderr)
        return 1

    try:
        store = SQLiteRepository(db_path)
        service = MemoryService(store, Scope(namespace, args.actor))
        report = service.purge(
            memory_id=args.memory_id,
            all_forgotten=args.all_forgotten,
            vacuum=not args.no_vacuum,
        )
    except (NexusError, OSError) as error:
        print(f'Nexus purge failed: {error}', file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(asdict(report)))
    else:
        print(
            f'Purged {report.purged_memories} memories, {report.purged_revisions} revisions, '
            f'{report.purged_blobs} blobs (vacuumed={report.vacuumed}).'
        )
    return 0


def main(argv: list[str] | None = None, *, script_dir: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('enroll').add_argument('checkout', type=Path)
    recovery = commands.add_parser('recover', help='confirm a device-only change for an enrolled main checkout')
    recovery.add_argument('checkout', type=Path)
    recovery.add_argument('--expected-project-id', metavar='UUID', required=True)
    atlas = commands.add_parser('atlas', help='open the read-only Memory Atlas viewer for an enrolled checkout')
    atlas.add_argument('checkout', type=Path)
    atlas.add_argument('--no-browser', action='store_true')
    purge_cmd = commands.add_parser('purge', help='physically erase a memory or all forgotten memories from disk')
    purge_cmd.add_argument('checkout', nargs='?', type=Path, default=None)
    purge_cmd.add_argument('--db', type=Path, default=None)
    purge_cmd.add_argument('--namespace', default=None)
    purge_cmd.add_argument('--actor', default='local')
    purge_target = purge_cmd.add_mutually_exclusive_group(required=True)
    purge_target.add_argument('--memory-id', default=None)
    purge_target.add_argument('--all-forgotten', action='store_true')
    purge_cmd.add_argument('--no-vacuum', action='store_true')
    purge_cmd.add_argument('--json', action='store_true')
    for name in ('codex', 'claude', 'claude-hooks', 'antigravity'):
        host = commands.add_parser(name)
        host.add_argument('runtime', type=Path)
        host.add_argument('--expected-project', type=Path)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        if args.command == 'enroll':
            print(enroll(args.checkout))
            return 0
        if args.command == 'recover':
            print(recover(args.checkout, args.expected_project_id))
            return 0
        if args.command == 'atlas':
            return run_atlas(args.checkout, not args.no_browser)
        if args.command == 'purge':
            return run_purge(args)
        if not args.runtime.is_absolute():
            raise ScopeError('runtime path must be absolute')
        plugin = Path.home().resolve(strict=True) / '.gemini/config/plugins/nexus-memory'
        is_plugin_launch = Path.cwd() == plugin or os.environ.get('PLUGIN_ROOT') == str(plugin)
        if args.command == 'antigravity' and is_plugin_launch:
            # The host starts plugin servers here without an active checkout. Its MCP
            # roots response is the authority; project hints can only corroborate it.
            python = args.runtime.with_name('python')
            gateway_dir = script_dir if script_dir is not None else Path(__file__).resolve().parent
            gateway = gateway_dir / 'antigravity_mcp.py'
            command = [str(python), '-I', str(gateway)]
            if args.expected_project is not None:
                command.append(str(args.expected_project))
            os.execv(python, command)
        hooks = args.command == 'claude-hooks'
        try:
            project = host_project('claude' if hooks else args.command)
            if args.expected_project is not None and resolve(args.expected_project).id != project.id:
                raise ScopeError('host entry is bound to a different enrolled project')
        except (ScopeError, OSError):      # OSError: no registry yet, the first-run case
            if not hooks:
                raise
            # Unenrolled or ambiguous. Stay connected with only no-op hook tools (no store, no memory
            # tools) so the plugin's hooks say one line per session instead of failing on every prompt.
            # The reason goes to stderr so misconfiguration is not mistaken for "not enrolled".
            print('Nexus hooks: project not verified; serving no-op hooks only.', file=sys.stderr)
            os.chdir(Path.home())
            os.execv(args.runtime, [str(args.runtime), '--namespace', 'unenrolled', '--hook-unenrolled'])
        options = ['--db', str(project.database), '--namespace', project.id, '--actor', 'local']
        if args.command == 'codex':
            options.extend(['--codex-project-root', str(project.common.parent)])
        elif hooks:
            options.extend(['--hook-project-root', str(project.common.parent),
                            '--capture-policy', capture_policy()])
        else:
            options.extend(['--repo', str(project.checkout)])
        os.chdir(project.checkout)
        os.environ['PWD'] = str(project.checkout)
        os.execv(args.runtime, [str(args.runtime), *options])
    except (OSError, ValueError, subprocess.SubprocessError, RuntimeError):
        print('Nexus unavailable: project scope could not be verified.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
