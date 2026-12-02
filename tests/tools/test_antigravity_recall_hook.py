"""The Antigravity prompt hook tells the user when recall failed, in an output that carries nothing else, and
never puts a user line beside the model's candidates."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

INTEGRATION = Path(__file__).resolve().parents[2] / 'integrations' / 'project_scope'
HOOK = INTEGRATION / 'antigravity_hook.py'
LAUNCHER = INTEGRATION / 'launcher.py'

SEED = """
import os, sys
os.umask(0o077)  # as the server does; resolve() refuses a store others can read
sys.path.insert(0, sys.argv[1])
from project_scope import host_project
from nexus_memory.domain.models import MemoryInput, Scope
from nexus_memory.memory import MemoryService
from nexus_memory.storage import SQLiteRepository
project = host_project('antigravity', [sys.argv[2]])
service = MemoryService(SQLiteRepository(project.database), Scope(project.id, 'local'))
for n, text in enumerate(sys.argv[3:]):
    service.record(MemoryInput(content=text, kind='decision'), f'seed-{n}')
print(project.database)
"""


def git(cwd, *args):
    subprocess.run(['git', '-C', cwd, *args], check=True, capture_output=True,
                   env={**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'})


@pytest.fixture
def world(tmp_path):
    home = tmp_path / 'home'
    plugin = home / '.gemini/config/plugins/nexus-memory'
    plugin.mkdir(parents=True)
    root = tmp_path / 'alpha'
    root.mkdir()
    git(root, 'init', '-q')
    env = {'HOME': str(home), 'PATH': os.environ['PATH']}
    subprocess.run([sys.executable, '-I', LAUNCHER, 'enroll', root], cwd=root, env=env, check=True, capture_output=True)

    def seed(*texts):
        done = subprocess.run([sys.executable, '-c', SEED, INTEGRATION, root, *texts], cwd=plugin, env=env,
                              capture_output=True, text=True, check=True)
        return Path(done.stdout.strip())

    def recall(prompt, conversation='conv-1'):
        body = {'workspacePaths': [str(root)], 'conversationId': conversation, 'lastUserInput': prompt}
        done = subprocess.run([sys.executable, '-I', HOOK, 'recall'], cwd=plugin, env=env, input=json.dumps(body),
                              capture_output=True, text=True, check=True)
        return json.loads(done.stdout)['injectSteps']

    return type('W', (), {'seed': staticmethod(seed), 'recall': staticmethod(recall)})


def shown(steps):
    """The user-only lines: system messages that send the model nothing and render markdown to the user."""
    lines = []
    for step in steps:
        message = step.get('systemMessage')
        if isinstance(message, dict) and message.get('metadata', {}).get('user_markdown'):
            assert message['systemMessage'] == ''
            lines.append(message['metadata']['user_markdown'])
    return lines


def test_candidates_never_share_an_output_with_a_user_line(world):
    # Hosts with the metadata.user_markdown panic drop the whole output, so a user line next to the
    # candidates would cost the model the candidates. Delivery comes first.
    world.seed('quasarflux secret-body-0', 'quasarflux secret-body-1', 'lens assembly uses a copper collar')
    steps = world.recall('Explain quasarflux please')
    assert steps == [{'ephemeralMessage': steps[0]['ephemeralMessage']}]
    assert steps[0]['ephemeralMessage'].count('(id: ') == 2
    assert 'user_markdown' not in json.dumps(world.recall('How is the lens assembly secured?'))
    # Nothing new, nothing found, and a prompt too short to search are all silent.
    assert world.recall('Explain quasarflux please') == []
    assert world.recall('zzzxxyynomatch anywhere') == []
    assert world.recall('ok') == []


def test_a_failed_recall_tells_the_user_and_not_the_model(world):
    database = world.seed('quasarflux secret-body-0')
    database.write_bytes(b'not a database' * 512)
    steps = world.recall('Explain quasarflux please')
    assert shown(steps) == ['Nexus recall unavailable; continue without automatic memory context.']
    assert not any('ephemeralMessage' in step for step in steps)


def test_plugin_hooks_import_and_recall_avoid_mcp_and_pydantic(tmp_path):
    repo_root = Path(__file__).resolve().parents[2]
    scripts_dir = repo_root / 'integrations' / 'antigravity-plugin' / 'scripts'
    home = tmp_path / 'home'
    home.mkdir(mode=0o700)
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    repo = repo.resolve()
    env = {'HOME': str(home), 'PATH': os.environ['PATH'], 'PYTHONPATH': str(repo_root / 'src')}
    subprocess.run([sys.executable, '-I', str(scripts_dir / 'launcher.py'), 'enroll', str(repo)],
                   cwd=repo, env=env, check=True, capture_output=True)

    probe = f"""
import json, os, sys
from pathlib import Path
os.umask(0o077)
sys.path.insert(0, {str(repo_root / 'src')!r})
sys.path.insert(0, {str(scripts_dir)!r})
import hooks
from nexus_memory.domain.models import MemoryInput, Scope
from nexus_memory.memory import MemoryService
from nexus_memory.storage import SQLiteRepository

bad_after_import = [m for m in sys.modules if m == 'mcp' or m.startswith('mcp.') or m == 'pydantic' or m.startswith('pydantic.')]
assert not bad_after_import, f'unexpected heavy imports on module load: {{bad_after_import}}'

project = hooks.resolve_hook_project([{str(repo)!r}])
svc = MemoryService(SQLiteRepository(project.database), Scope(project.id, 'local'))
svc.record(MemoryInput(content='quasarflux calibration constraint', kind='constraint'), 'lat-1')

steps = hooks.recall(project, {{'workspacePaths': [{str(repo)!r}], 'conversationId': 'conv-lat', 'lastUserInput': 'Explain quasarflux calibration'}})
assert len(steps) == 1 and 'ephemeralMessage' in steps[0]

bad_after_recall = [m for m in sys.modules if m == 'mcp' or m.startswith('mcp.') or m == 'pydantic' or m.startswith('pydantic.')]
assert not bad_after_recall, f'unexpected heavy imports during recall: {{bad_after_recall}}'
print('NO_HEAVY_IMPORTS_OK')
"""
    res = subprocess.run([sys.executable, '-I', '-B', '-c', probe], cwd=tmp_path, env=env,
                         capture_output=True, text=True, check=True)
    assert 'NO_HEAVY_IMPORTS_OK' in res.stdout


def test_plugin_hooks_recall_attaches_head_staleness_badges(tmp_path, monkeypatch):
    repo_root = Path(__file__).resolve().parents[2]
    scripts_dir = repo_root / 'integrations' / 'antigravity-plugin' / 'scripts'
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import hooks
    from nexus_memory.domain.models import MemoryInput, ReferenceInput, Scope, TreeEntry
    from nexus_memory.git.cli import GitCli, GitCliVerifier
    from nexus_memory.git.identity import bind_repository
    from nexus_memory.memory import MemoryService
    from nexus_memory.storage import SQLiteRepository

    home = tmp_path / 'home'
    home.mkdir(mode=0o700)
    monkeypatch.setenv('HOME', str(home))
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    git(repo, 'config', 'user.name', 'Test')
    git(repo, 'config', 'user.email', 'test@example.invalid')
    (repo / 'app.py').write_text('v = 1\n')
    (repo / 'removed.py').write_text('x = 1\n')
    git(repo, 'add', 'app.py', 'removed.py')
    git(repo, 'commit', '-qm', 'init')
    repo = repo.resolve()

    env = {'HOME': str(home), 'PATH': os.environ['PATH']}
    subprocess.run([sys.executable, '-I', str(scripts_dir / 'launcher.py'), 'enroll', str(repo)],
                   cwd=repo, env=env, check=True, capture_output=True)

    prev_umask = os.umask(0o077)
    try:
        project = hooks.resolve_hook_project([str(repo)])
        store = SQLiteRepository(project.database)
        scope = Scope(project.id, 'local')
        binding, verifier = bind_repository(store, scope, repo, None, GitCli())
        svc = MemoryService(store, scope, binding, verifier)
        svc.record(MemoryInput('quasarflux app_setting uses v1', kind='decision',
                               references=(ReferenceInput('app.py'),)), 'stale-1')
        svc.record(MemoryInput('quasarflux removed_setting uses x1', kind='decision',
                               references=(ReferenceInput('removed.py'),)), 'missing-1')
    finally:
        os.umask(prev_umask)

    # Mutate app.py and delete removed.py at HEAD after recording references
    (repo / 'app.py').write_text('v = 2\n')
    git(repo, 'add', 'app.py')
    git(repo, 'rm', '-q', 'removed.py')
    git(repo, 'commit', '-qm', 'drift')

    if not hasattr(GitCliVerifier, 'check_paths_at_head'):
        def _fake_check_paths_at_head(self, paths, *, timeout=0.15):
            return ('b' * 40, {
                'app.py': TreeEntry(mode='100644', entry_type='blob', object_oid='0' * 40, path='app.py'),
                'removed.py': None,
            })
        monkeypatch.setattr(GitCliVerifier, 'check_paths_at_head', _fake_check_paths_at_head, raising=False)

    steps = hooks.recall(
        project,
        {'workspacePaths': [str(repo)], 'conversationId': 'conv-stale', 'lastUserInput': 'Explain quasarflux app_setting removed_setting'},
    )
    assert len(steps) == 1
    msg = steps[0]['ephemeralMessage']
    assert '[stale at HEAD]' in msg
    assert '[missing at HEAD]' in msg
