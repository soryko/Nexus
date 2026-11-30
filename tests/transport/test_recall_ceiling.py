"""Plan §3: automatic recall has a hard 4 s ceiling; past it the turn continues without Nexus.

These tests time the real hook runners against a hook that never answers, and check that each
host's configured limit is within the ceiling.
"""
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
AGY = ROOT / 'integrations/antigravity-plugin'
CEILING = 4


def test_antigravity_hook_limits_are_within_the_ceiling():
    hooks = json.loads((AGY / 'hooks.json').read_text())['nexus-memory-recall']
    limits = [h['timeout'] for entries in hooks.values() for e in entries for h in (e.get('hooks') or [e])]
    assert limits and max(limits) <= CEILING, limits


@pytest.mark.skipif(shutil.which('node') is None, reason='needs node')
def test_a_stalled_antigravity_recall_returns_the_fallback_inside_the_ceiling(tmp_path):
    plugin = tmp_path / 'plugin'
    shutil.copytree(AGY / 'scripts', plugin / 'scripts')
    (plugin / 'scripts/hooks.py').write_text('import time\ntime.sleep(30)\n')     # a hook that never answers
    started = time.monotonic()
    done = subprocess.run(['node', str(plugin / 'scripts/hook.mjs'), 'recall'], input='{}', text=True,
                          capture_output=True, timeout=30, env={'PATH': '/usr/bin:/bin:' + str(Path(shutil.which('node')).parent),
                                                                'HOME': str(tmp_path), 'PLUGIN_ROOT': str(plugin),
                                                                'NEXUS_PYTHON': sys.executable})
    elapsed = time.monotonic() - started
    assert done.returncode == 0 and json.loads(done.stdout) == {'injectSteps': []}, done
    assert elapsed < CEILING, f'{elapsed:.2f} s'


def test_the_antigravity_recall_hook_does_not_load_the_mcp_sdk():
    """Importing the MCP SDK and pydantic took about 0.6 s of a ~1.0 s recall (27 Nov, macOS)."""
    probe = ('import sys; sys.path.insert(0, %r); import hooks; '
             'from nexus_memory.transport.codex import FencedSearch; '
             'print(sorted(m for m in ("mcp", "pydantic") if m in sys.modules))') % str(AGY / 'scripts')
    done = subprocess.run([sys.executable, '-I', '-c', probe], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == '[]', done.stdout
