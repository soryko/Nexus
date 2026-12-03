"""Verify PyPI wheel/sdist packaging and standalone uvx execution outside the checkout."""
from __future__ import annotations

import configparser
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC_ATLAS = ROOT / "src" / "nexus_memory" / "atlas" / "static"


def test_wheel_and_sdist_contain_runtime_assets_and_entry_points(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    assert uv, "uv is required to build distributions"

    dist_dir = tmp_path / "dist"
    subprocess.run(
        [uv, "build", "--offline", "--out-dir", str(dist_dir), str(ROOT)],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )

    wheels = list(dist_dir.glob("nexus_memory-*.whl"))
    sdists = list(dist_dir.glob("nexus_memory-*.tar.gz"))
    assert len(wheels) == 1
    assert len(sdists) == 1
    wheel = wheels[0]

    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        ep_candidates = [n for n in names if n.endswith(".dist-info/entry_points.txt")]
        assert len(ep_candidates) == 1
        ep_text = archive.read(ep_candidates[0]).decode("utf-8")

    expected = {
        "nexus_memory/storage/migrations/001_initial.sql",
        "nexus_memory/storage/migrations/002_search.sql",
        "nexus_memory/storage/migrations/003_search_profile.sql",
        "nexus_memory/storage/migrations/004_repositories.sql",
        "nexus_memory/transport/mcp_apps_static/atlas.html",
        "nexus_memory/transport/mcp_apps_static/card.html",
        "nexus_memory/secrets.py",
        "nexus_memory/launcher.py",
        "nexus_memory/project_scope.py",
        "nexus_memory/recall.py",
    }
    expected.update(f"nexus_memory/atlas/static/{p.name}" for p in STATIC_ATLAS.iterdir() if p.is_file())
    missing = sorted(expected - names)
    assert not missing, f"wheel missing required runtime files: {missing}"

    parser = configparser.ConfigParser()
    parser.read_string(ep_text)
    scripts = dict(parser.items("console_scripts"))
    assert scripts.get("nexus-memory") == "nexus_memory.transport.mcp_server:main"
    assert scripts.get("nexus-memory-check") == "nexus_memory.install_check:main"
    assert scripts.get("nexus-memory-ctl") == "nexus_memory.launcher:main"

    uvx = shutil.which("uvx")
    assert uvx, "uvx is required to verify standalone execution"
    run_cwd = tmp_path / "outside-checkout"
    run_cwd.mkdir()
    clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}

    check_res = subprocess.run(
        [uvx, "--offline", "--python", sys.executable, "--from", str(wheel), "nexus-memory-check"],
        cwd=run_cwd,
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert check_res.returncode == 0, check_res.stdout + check_res.stderr

    ctl_res = subprocess.run(
        [uvx, "--offline", "--python", sys.executable, "--from", str(wheel), "nexus-memory-ctl", "purge", "--help"],
        cwd=run_cwd,
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert ctl_res.returncode == 0, ctl_res.stdout + ctl_res.stderr
    assert "--all-forgotten" in ctl_res.stdout
    assert "--memory-id" in ctl_res.stdout
