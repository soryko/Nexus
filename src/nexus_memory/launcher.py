"""Start Nexus in an enrolled checkout. Enrollment is an explicit owner command."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys

if __name__ == '__main__' and __package__ is None:
    _src_dir = str(Path(__file__).resolve().parents[1])
    if _src_dir not in sys.path:
        sys.path.insert(0, _src_dir)

import json

from nexus_memory.project_scope import (CATALOG, ScopeError, approve_folder, catalog_admin, checked_database, enroll,
                           host_project, inspect_scope, mint_grant, private_base, recover, registry_entry, resolve,
                           revoke_folder, set_denied, uncovered_catalog_projects)

# Owner commands reach the catalog through this interpreter's Nexus build. A host launch uses the
# admin command installed beside the server it starts, so the grant and the server share one build.
OWNER_ADMIN = [sys.executable, '-I', '-c', 'import sys; from nexus_memory.spaces.admin import main; sys.exit(main())']
MODES = {'recall': 'Recall only', 'maintain': 'Recall + maintain', 'off': 'Off'}


def owner_catalog() -> Path | None:
    """The owner catalog if one exists. It is created by a repo's first host launch, not here."""
    catalog = checked_database(private_base(), CATALOG)
    return catalog if catalog.exists() else None


def open_session(runtime: Path, project, host: str, role: str = 'root') -> Path:
    return mint_grant([str(runtime.with_name('nexus-memory-admin'))], project, host, role=role)


def set_ceiling(project_id: str, ceiling: str) -> dict:
    catalog = owner_catalog()
    if catalog is None:
        return {'space_id': None}
    return catalog_admin(OWNER_ADMIN, catalog, 'ceiling', {'project_id': project_id, 'ceiling': ceiling})


def disable(checkout: Path) -> int:
    """Stop the catalog first, so open sessions lose their grants before the registry says off.
    If the catalog cannot be reached the registry denial still stops new launches, and the owner is told."""
    entry = registry_entry(checkout) or {}
    failure = None
    if entry.get('store') == 'catalog':
        try:
            set_ceiling(entry['id'], 'off')
        except (ScopeError, OSError, subprocess.SubprocessError) as error:
            failure = error
    print(set_denied(checkout, True))
    if failure:
        print(f'Nexus: new sessions are refused, but open sessions were not stopped ({failure}). '
              'Run disable again.', file=sys.stderr)
        return 1
    return 0


def enable(checkout: Path) -> int:
    """Remove the registry denial, then reopen the space at recall only: a new generation, never maintain."""
    print(set_denied(checkout, False))
    entry = registry_entry(checkout) or {}
    if entry.get('store') == 'catalog':
        try:
            set_ceiling(entry['id'], 'recall')
        except (ScopeError, OSError, subprocess.SubprocessError) as error:
            print(f'Nexus: the repo is still off in the catalog ({error}). Run enable again.', file=sys.stderr)
            return 1
    return 0


def withdraw_folder(folder: Path) -> int:
    """Revoke the approval, then end open sessions of every catalog repo it no longer covers. The sweep
    also runs when the folder was already revoked, so a retry finishes an interrupted revocation."""
    refused = None
    try:
        print(revoke_folder(folder))
    except ScopeError as error:
        refused = error
    catalog = owner_catalog()
    failed = []
    for project_id in (uncovered_catalog_projects() if catalog else []):
        try:
            catalog_admin(OWNER_ADMIN, catalog, 'revoke', {'project_id': project_id})
        except (ScopeError, OSError, subprocess.SubprocessError):
            failed.append(project_id)
    if failed:
        print(f'Nexus: new sessions are refused, but open sessions of {len(failed)} repo(s) were not stopped. '
              'Run revoke-folder again.', file=sys.stderr)
        return 1
    if refused:
        raise refused
    return 0


def set_mode(checkout: Path, mode: str) -> int:
    d = inspect_scope(checkout)
    if d.state != 'bound' or d.store != 'catalog':
        raise ScopeError('mode applies to a catalog repo that is enrolled and enabled')
    if set_ceiling(d.project_id, mode)['space_id'] is None:
        raise ScopeError('open this repo in a host first; its project space does not exist yet')
    print(MODES[mode])
    return 0


def status(checkout: Path) -> int:
    d = inspect_scope(checkout)
    report = {'state': d.state, 'project_id': d.project_id, 'message': d.message,
              'checkout': d.checkout and str(d.checkout), 'store': d.store, 'mode': None}
    if d.state == 'disabled':
        report['mode'] = MODES['off']
    elif d.state == 'eligible':
        report['mode'] = MODES['recall'] + ' (on first open)'
    elif d.state == 'bound' and d.store == 'legacy':
        report['mode'] = 'Legacy store (no ceiling)'
    elif d.state == 'bound':
        try:
            catalog = owner_catalog()
            space = catalog_admin(OWNER_ADMIN, catalog, 'status', {'project_id': d.project_id}) if catalog else {}
            report['mode'] = MODES[space.get('ceiling') or 'recall']
            report['generation'] = space.get('generation')
        except (ScopeError, OSError, subprocess.SubprocessError) as error:
            report['mode'], report['message'] = 'Unknown', str(error)
    print(json.dumps(report, sort_keys=True))
    return 0 if d.state == 'bound' and report['mode'] in (MODES['recall'], MODES['maintain'], 'Legacy store (no ceiling)') else 3



def capture_policy():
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


# Owner commands print the reason they refused; host launches never echo scope details.
OWNER_COMMANDS = ('enroll', 'recover', 'approve-folder', 'revoke-folder', 'disable', 'enable', 'mode', 'status')


def run_atlas(checkout, open_browser):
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
    # Imported here, not at module level: every host launch imports this module, inside the cold-start budget.
    from dataclasses import asdict

    from nexus_memory.domain.errors import NexusError
    from nexus_memory.domain.models import Scope
    from nexus_memory.memory import MemoryService
    from nexus_memory.storage import SQLiteRepository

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
    commands.add_parser('approve-folder', help='enable recall for repos opened under this folder').add_argument('folder', type=Path)
    commands.add_parser('revoke-folder', help='withdraw a folder approval; records are kept').add_argument('folder', type=Path)
    commands.add_parser('disable', help='turn Nexus off for one repo, overriding folders').add_argument('checkout', type=Path)
    commands.add_parser('enable', help='remove a per-repo disable').add_argument('checkout', type=Path)
    commands.add_parser('status', help='show how Nexus treats a checkout (read-only)').add_argument('checkout', type=Path)
    mode = commands.add_parser('mode', help='recall only, or also let Nexus maintain memory for this repo')
    mode.add_argument('checkout', type=Path)
    mode.add_argument('mode', choices=('recall', 'maintain'))
    atlas = commands.add_parser('atlas', help='open the read-only Memory Atlas viewer for an enrolled checkout')
    atlas.add_argument('checkout', type=Path)
    atlas.add_argument('--no-browser', action='store_true')
    # dsh and dsh-worker take the nexus-memory-bridge executable as their runtime. A worker is a
    # delegated session, so its grant is read-only whatever the repo's mode.
    for name in ('codex', 'claude', 'claude-hooks', 'antigravity', 'dsh', 'dsh-worker'):
        host = commands.add_parser(name)
        host.add_argument('runtime', type=Path)
        host.add_argument('--expected-project', type=Path)
        host.add_argument('--catalog', type=Path)
        host.add_argument('--grant-file', type=Path)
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
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        if args.command == 'enroll':
            print(enroll(args.checkout))
            return 0
        if args.command == 'recover':
            print(recover(args.checkout, args.expected_project_id))
            return 0
        if args.command == 'approve-folder':
            print(approve_folder(args.folder))
            return 0
        if args.command == 'revoke-folder':
            return withdraw_folder(args.folder)
        if args.command in ('disable', 'enable', 'mode', 'status') and not args.checkout.is_absolute():
            raise ScopeError('checkout path must be absolute')
        if args.command == 'disable':
            return disable(args.checkout)
        if args.command == 'enable':
            return enable(args.checkout)
        if args.command == 'mode':
            return set_mode(args.checkout, args.mode)
        if args.command == 'status':
            return status(args.checkout)
        if args.command == 'purge':
            return run_purge(args)
        if args.command == 'atlas':
            return run_atlas(args.checkout, not args.no_browser)
        if not args.runtime.is_absolute():
            raise ScopeError('runtime path must be absolute')
        v2 = args.catalog is not None or args.grant_file is not None
        if v2 and (not args.catalog or not args.grant_file or not args.catalog.is_absolute()
                   or not args.grant_file.is_absolute() or args.command in ('antigravity', 'dsh', 'dsh-worker')):
            raise ScopeError('unsupported or incomplete scoped profile')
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
        grant = None
        try:
            # Antigravity has no catalog session grants yet, so a catalog repo is refused there.
            catalog_ok = args.command != 'antigravity' and not v2
            dsh = args.command in ('dsh', 'dsh-worker')
            project = host_project('claude' if hooks else 'dsh' if dsh else args.command, allow_catalog=catalog_ok)
            if (args.expected_project is not None
                    and resolve(args.expected_project, allow_catalog=catalog_ok).id != project.id):
                raise ScopeError('host entry is bound to a different enrolled project')
            if dsh and project.catalog is None:
                raise ScopeError('DSH memory needs a catalog repo')
            if project.catalog is not None:
                grant = open_session(args.runtime, project, 'dsh' if dsh else args.command,
                                     role='delegated' if args.command == 'dsh-worker' else 'root')
        except (ScopeError, OSError, subprocess.SubprocessError):  # OSError: no registry yet, the first-run case
            if not hooks:
                raise
            # Unenrolled or ambiguous. Stay connected with only no-op hook tools (no store, no memory
            # tools) so the plugin's hooks say one line per session instead of failing on every prompt.
            # The reason goes to stderr so misconfiguration is not mistaken for "not enrolled".
            print('Nexus hooks: project not verified; serving no-op hooks only.', file=sys.stderr)
            os.chdir(Path.home())
            os.execv(args.runtime, [str(args.runtime), '--namespace', 'unenrolled', '--hook-unenrolled'])
        options = ['--db', str(project.database), '--namespace', project.id, '--actor', 'local']
        if grant is not None:
            v2 = True
            options = ['--catalog', str(project.catalog), '--grant-file', str(grant), '--project-id', project.id,
                       '--consume-grant-file']
        elif v2:
            options = ['--catalog', str(args.catalog), '--grant-file', str(args.grant_file), '--project-id',project.id]
        if args.command == 'codex' and (not v2 or grant is not None):
            options.extend(['--codex-project-root', str(project.common.parent)])
        elif hooks:
            options.extend(['--hook-project-root', str(project.common.parent),
                            '--capture-policy', capture_policy()])
        else:
            options.extend(['--repo', str(project.checkout)])
        os.chdir(project.checkout)
        os.environ['PWD'] = str(project.checkout)
        os.execv(args.runtime, [str(args.runtime), *options])
    except ScopeError as error:
        if args.command in OWNER_COMMANDS:
            print(f'Nexus: {error}', file=sys.stderr)
            return 1
        print('Nexus unavailable: project scope could not be verified.', file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.SubprocessError, RuntimeError):
        print('Nexus unavailable: project scope could not be verified.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
