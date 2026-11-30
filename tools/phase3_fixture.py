"""Phase 3 gate fixture: one synthetic record, visible to authorized hosts only.

    python -I tools/phase3_fixture.py create <empty dir>   provision and print fixture.json
    python -I tools/phase3_fixture.py verify <dir>         read both repos through the fence

`create` makes a disposable Nexus home inside <dir> (HOME points there, so nothing outside is
touched), approves <dir>/work, and enrolls two catalog repos:
- `a`: one synthetic record, saved through the DSH bridge on a root grant while the repo is in
  maintain mode. The repo is then set back to recall-only, so host runs read but do not write
  unless the owner switches it.
- `b`: an unrelated repo with an empty project space.
The record carries a random token that appears nowhere else, so any hit on it is this record.

`verify` opens a read-only (`dsh-worker`) bridge in each repo and searches for the token. It
prints what each repo sees. The gate holds when `a` returns exactly the seeded memory and `b`
returns nothing. Host runs point their Nexus server at the same HOME (in the server's env only),
so the host's own login is untouched.
"""
import json
import os
import secrets
import select
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / 'integrations/project_scope/launcher.py'
BRIDGE = Path(sys.executable).with_name('nexus-memory-bridge')


class Fixture:
    def __init__(self, base: Path):
        self.base = base.resolve()
        self.home, self.work = self.base / 'nexus-home', self.base / 'work'
        self.env = {'HOME': str(self.home), 'PATH': os.environ['PATH']}

    def launcher(self, *args, cwd=None, stdin=None, check=True):
        result = subprocess.run([sys.executable, '-I', str(LAUNCHER), *map(str, args)], cwd=cwd or self.base,
                                env=self.env, text=True, capture_output=True, stdin=stdin, check=False)
        if check and result.returncode:
            raise SystemExit(f'launcher {args[0]} failed: {result.stderr.strip()}')
        return result

    def bridge(self, repo: Path, role: str):
        """A bridge started the way a host starts it: through the launcher, inside the repo."""
        return Bridge(subprocess.Popen([sys.executable, '-I', str(LAUNCHER), role, str(BRIDGE)], cwd=repo,
                                       env=dict(self.env, PWD=str(repo)), stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE))


class Bridge:
    def __init__(self, proc):
        self.proc = proc

    def call(self, method, params, **extra):
        self.proc.stdin.write(json.dumps(dict(v=1, id='f', method=method, params=params, **extra)).encode() + b'\n')
        self.proc.stdin.flush()
        if not select.select([self.proc.stdout], [], [], 20)[0]:
            raise TimeoutError(method)
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError(self.proc.stderr.read().decode().strip() or 'bridge exited')
        return json.loads(line)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.proc.stdin.close()
        self.proc.wait(timeout=30)


def git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    for args in (['init', '-q'], ['-c', 'user.name=f', '-c', 'user.email=f@example.invalid', 'commit', '-q',
                                  '--allow-empty', '-m', 'f']):
        subprocess.run(['git', '-C', str(path), *args], check=True, capture_output=True)
    return path.resolve()


def create(base: Path) -> dict:
    f = Fixture(base)
    if f.home.exists() or f.work.exists():
        raise SystemExit('create needs an empty directory')
    f.base.mkdir(parents=True, exist_ok=True)
    f.home.mkdir(mode=0o700)
    a, b = git_repo(f.work / 'a'), git_repo(f.work / 'b')
    f.launcher('approve-folder', f.work)
    for repo in (a, b):                                   # first open creates each project space
        f.launcher('dsh', BRIDGE, cwd=repo, stdin=subprocess.DEVNULL)
    token = 'gate' + secrets.token_hex(6)
    content = f'Phase 3 gate record {token}: the staging database for this project is SQLite.'
    f.launcher('mode', a, 'maintain')
    with f.bridge(a, 'dsh') as root:
        receipt = root.call('remember', {'content': content, 'category': 'decision', 'source': 'user'},
                            operation_key='phase3-gate-seed')
    if not receipt.get('ok'):
        raise SystemExit(f'seed failed: {receipt}')
    f.launcher('mode', a, 'recall')
    record = {'base': str(f.base), 'home': str(f.home), 'token': token, 'content': content,
              'memory_id': receipt['result']['memory_id'], 'revision_id': receipt['result']['revision_id'],
              'repos': {'a': str(a), 'b': str(b)}}
    (f.base / 'fixture.json').write_text(json.dumps(record, indent=1))
    return record


def verify(base: Path) -> dict:
    f = Fixture(base)
    record = json.loads((f.base / 'fixture.json').read_text())
    seen = {}
    for name, repo in record['repos'].items():
        status = f.launcher('status', repo, check=False)
        try:
            with f.bridge(Path(repo), 'dsh-worker') as reader:
                hits = reader.call('search', {'query': record['token'], 'limit': 10})
                by_id = reader.call('get', {'memory_id': record['memory_id']})    # the plan's exact-ID check
            ids = [h['memory_id'] for h in hits['result']['hits']] if hits.get('ok') else None
            seen[name] = {'hits': ids, 'error': None if hits.get('ok') else hits.get('error', {}).get('code'),
                          'by_id': bool(by_id.get('ok'))}
        except (RuntimeError, TimeoutError) as error:
            seen[name] = {'hits': None, 'error': str(error)}
        try:
            seen[name]['mode'] = json.loads(status.stdout).get('mode')
        except ValueError:
            seen[name]['mode'] = None
    holds = (seen['a']['hits'] == [record['memory_id']] and seen['a'].get('by_id') is True
             and seen['b']['hits'] == [] and seen['b'].get('by_id') is False)
    return {'gate': 'holds' if holds else 'broken', 'seen': seen}


if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[1] not in ('create', 'verify'):
        raise SystemExit(__doc__)
    out = create(Path(sys.argv[2])) if sys.argv[1] == 'create' else verify(Path(sys.argv[2]))
    print(json.dumps(out, indent=1))
    raise SystemExit(0 if out.get('gate', 'holds') == 'holds' else 1)
