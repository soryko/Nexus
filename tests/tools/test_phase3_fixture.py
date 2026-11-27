"""The Phase 3 gate fixture: one synthetic record visible in its repo only, by search and by ID."""
import json
import subprocess
import sys
from pathlib import Path

TOOL = Path(__file__).resolve().parents[2] / 'tools' / 'phase3_fixture.py'


def run(*args):
    result = subprocess.run([sys.executable, '-I', str(TOOL), *map(str, args)], text=True, capture_output=True,
                            check=False, timeout=300)
    return result.returncode, json.loads(result.stdout) if result.stdout.strip().startswith('{') else result.stderr


def test_the_record_is_visible_in_its_repo_only(tmp_path):
    code, record = run('create', tmp_path / 'f')
    assert code == 0, record
    code, report = run('verify', tmp_path / 'f')
    assert code == 0 and report['gate'] == 'holds', report
    assert report['seen']['a'] == {'hits': [record['memory_id']], 'error': None, 'by_id': True, 'mode': 'Recall only'}
    assert report['seen']['b'] == {'hits': [], 'error': None, 'by_id': False, 'mode': 'Recall only'}


def test_the_gate_reports_broken_once_the_repo_is_disabled(tmp_path):
    """Negative control: the same check must fail when the authorized repo loses access."""
    base = tmp_path / 'f'
    code, record = run('create', base)
    assert code == 0, record
    launcher = Path(__file__).resolve().parents[2] / 'integrations/project_scope/launcher.py'
    subprocess.run([sys.executable, '-I', str(launcher), 'disable', record['repos']['a']], check=True,
                   capture_output=True, env={'HOME': record['home'], 'PATH': '/usr/bin:/bin'})
    code, report = run('verify', base)
    assert code == 1 and report['gate'] == 'broken'
    assert report['seen']['a']['hits'] is None and report['seen']['a']['mode'] == 'Off'
