"""Offline smoke tests for the A1-v2 Antigravity evaluation harness."""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_AGENT = REPO_ROOT / "benchmarks" / "agent"
if str(BENCH_AGENT) not in sys.path:
    sys.path.insert(0, str(BENCH_AGENT))

import run_a1_v2 as harness  # noqa: E402


def _make_outcomes(
    *,
    fresh_pass: tuple[bool, bool, bool] = (False, True, True),
    stale_pass: tuple[bool, bool, bool] = (True, False, True),
    dist_pass: tuple[bool, bool, bool] = (True, True, True),
    rel_arm2_tokens: int = 1100,
    dist_arm2_tokens: int = 1000,
) -> list[harness.ArmTaskOutcome]:
    rows: list[harness.ArmTaskOutcome] = []
    bucket_flags = {
        "relevant_fresh": fresh_pass,
        "relevant_stale": stale_pass,
        "distractor": dist_pass,
    }
    for bucket, flags in bucket_flags.items():
        for idx in range(5):
            for arm_idx, arm_id in enumerate(harness.ARM_IDS):
                arm0_tokens = 1000
                if arm_id == "arm0":
                    in_tok = arm0_tokens
                elif arm_id == "arm1":
                    in_tok = 1150
                else:
                    in_tok = dist_arm2_tokens if bucket == "distractor" else rel_arm2_tokens
                rows.append(
                    harness.ArmTaskOutcome(
                        task_id=f"{bucket}-{idx}",
                        bucket=bucket,
                        arm_id=arm_id,
                        passed=flags[arm_idx],
                        input_tokens=in_tok,
                        cache_read_input_tokens=0,
                        output_tokens=100,
                        wall_ms=1.0,
                        recall_count=1 if (arm_id == "arm2" and bucket != "distractor") else 0,
                        staleness_by_memory={},
                        compare_at_head_outcome=None,
                    )
                )
    return rows


def test_task_suite_schema_has_15_tasks_5_per_bucket() -> None:
    config = harness.load_config()
    tasks = harness.load_tasks()
    harness.validate_task_suite(tasks, config)

    assert len(tasks) == 15
    counts = {bucket: 0 for bucket in harness.BUCKETS}
    for task in tasks:
        counts[task["bucket"]] += 1
    assert counts == {"relevant_fresh": 5, "relevant_stale": 5, "distractor": 5}

    broken = copy.deepcopy(tasks[:-1])
    with pytest.raises(ValueError, match="expected 15 tasks"):
        harness.validate_task_suite(broken, config)


def test_build_agy_command_uses_equals_syntax_for_prompt(tmp_path: Path) -> None:
    config = harness.load_config()
    settings = tmp_path / "settings.json"
    prompt = "-leading dash prompt with spaces"
    cmd = harness.build_agy_command(prompt, config, settings_path=settings)

    assert cmd[0] == "agy"
    assert f"-p={prompt}" in cmd
    assert "-p" not in cmd
    assert "--output-format" in cmd
    assert "json" in cmd
    assert "--disable-slash-commands" in cmd
    assert "--settings" in cmd and str(settings) in cmd


def test_three_arm_isolation_and_stale_oid_divergence(tmp_path: Path) -> None:
    config = harness.load_config()
    tasks_by_bucket = {task["bucket"]: task for task in harness.load_tasks()}

    for bucket in harness.BUCKETS:
        task = tasks_by_bucket[bucket]
        fixture = harness.prepare_task_fixture(task, tmp_path, config)
        envs = harness.prepare_arm_environments(fixture, config)

        workspaces = {env.workspace for env in envs.values()}
        assert len(workspaces) == 3

        branches = {
            arm_id: subprocess.run(
                ["git", "-C", str(env.workspace), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            for arm_id, env in envs.items()
        }
        assert len(set(branches.values())) == 3

        # MEMORY.md / AGENTS.md only exist in Arm 1.
        assert not (envs["arm0"].workspace / "MEMORY.md").exists()
        assert not (envs["arm0"].workspace / "AGENTS.md").exists()
        assert (envs["arm1"].workspace / "MEMORY.md").is_file()
        assert (envs["arm1"].workspace / "AGENTS.md").is_file()
        assert not (envs["arm2"].workspace / "MEMORY.md").exists()
        assert not (envs["arm2"].workspace / "AGENTS.md").exists()

        # Nexus store & PreInvocation hook only exist in Arm 2, outside workspace subtree for store.
        assert envs["arm0"].store_path is None and envs["arm0"].hooks_json_path is None
        assert envs["arm1"].store_path is None and envs["arm1"].hooks_json_path is None
        assert envs["arm2"].store_path is not None and envs["arm2"].store_path.is_file()
        assert envs["arm2"].workspace not in envs["arm2"].store_path.parents
        assert envs["arm2"].hooks_json_path is not None and envs["arm2"].hooks_json_path.is_file()

        for arm_id in harness.ARM_IDS:
            settings = json.loads(envs[arm_id].settings_path.read_text(encoding="utf-8"))
            assert "mcpServers" not in settings
            assert settings["allowNonWorkspaceAccess"] is False
        arm0_manifest = json.loads(envs["arm0"].manifest_path.read_text(encoding="utf-8"))
        arm1_manifest = json.loads(envs["arm1"].manifest_path.read_text(encoding="utf-8"))
        arm2_manifest = json.loads(envs["arm2"].manifest_path.read_text(encoding="utf-8"))
        assert arm0_manifest["hook_command"] is None and not arm0_manifest["agents_md"]
        assert arm1_manifest["hook_command"] is None and arm1_manifest["agents_md"]
        assert arm2_manifest["hook_command"] is not None and arm2_manifest["store_path"] is not None

        _, hits, staleness, compare_outcome = harness.verify_arm2_recall_and_staleness(
            fixture, envs["arm2"], config
        )
        primary = fixture.seeded_memories[0]

        if bucket == "relevant_fresh":
            assert hits
            assert fixture.current_head_oid == fixture.initial_head_oid
            assert primary.recorded_object_oid == fixture.head_cited_object_oid
            assert compare_outcome == "Matches at HEAD"
            assert staleness[primary.memory_id] == "current"
        elif bucket == "relevant_stale":
            assert hits
            assert fixture.current_head_oid != fixture.initial_head_oid
            assert primary.recorded_object_oid is not None
            assert fixture.head_cited_object_oid is not None
            assert primary.recorded_object_oid != fixture.head_cited_object_oid
            assert compare_outcome == "Changed at HEAD"
            assert staleness[primary.memory_id] == "stale"
        else:
            assert hits == []


def test_gate_scoring_pass_and_fail_logic() -> None:
    gates_cfg = harness.load_config()["gates"]
    good_latency = {"cold_first_recall_ms": 12.0, "warm_p95_ms": 5.5}

    passing = harness.evaluate_gates(_make_outcomes(), good_latency, gates_cfg)
    assert passing["verdict"] == "PASS"
    assert passing["failed_gates"] == []

    # 1. Fail accuracy floor on distractor.
    fail_floor = harness.evaluate_gates(_make_outcomes(dist_pass=(True, True, False)), good_latency, gates_cfg)
    assert fail_floor["verdict"] == "FAIL"
    assert "accuracy_arm2_ge_arm0_all_buckets" in fail_floor["failed_gates"]

    # 2. Fail strict superiority on relevant_fresh (tie is not strictly >).
    fail_fresh = harness.evaluate_gates(_make_outcomes(fresh_pass=(True, True, True)), good_latency, gates_cfg)
    assert fail_fresh["verdict"] == "FAIL"
    assert "accuracy_arm2_gt_arm0_relevant_fresh" in fail_fresh["failed_gates"]

    # 3. Fail Arm 2 >= Arm 1 on relevant_stale.
    fail_stale = harness.evaluate_gates(_make_outcomes(stale_pass=(True, True, False)), good_latency, gates_cfg)
    assert fail_stale["verdict"] == "FAIL"
    assert "accuracy_arm2_ge_arm1_relevant_stale" in fail_stale["failed_gates"]

    # 4. Fail relevant token ratio (> 1.15x).
    fail_rel_tok = harness.evaluate_gates(_make_outcomes(rel_arm2_tokens=1200), good_latency, gates_cfg)
    assert fail_rel_tok["verdict"] == "FAIL"
    assert "tokens_relevant_within_budget" in fail_rel_tok["failed_gates"]

    # 5. Fail distractor token ratio (> 1.05x).
    fail_dist_tok = harness.evaluate_gates(_make_outcomes(dist_arm2_tokens=1060), good_latency, gates_cfg)
    assert fail_dist_tok["verdict"] == "FAIL"
    assert "tokens_distractor_within_budget" in fail_dist_tok["failed_gates"]

    # 6. Fail warm latency p95 (> 29.9 ms).
    fail_warm = harness.evaluate_gates(
        _make_outcomes(), {"cold_first_recall_ms": 10.0, "warm_p95_ms": 30.1}, gates_cfg
    )
    assert fail_warm["verdict"] == "FAIL"
    assert "latency_warm_p95_within_budget" in fail_warm["failed_gates"]

    # 7. Fail cold first recall (> 1000 ms).
    fail_cold = harness.evaluate_gates(
        _make_outcomes(), {"cold_first_recall_ms": 1001.0, "warm_p95_ms": 5.0}, gates_cfg
    )
    assert fail_cold["verdict"] == "FAIL"
    assert "latency_cold_first_recall_within_budget" in fail_cold["failed_gates"]


def test_cli_dry_run_subprocess_end_to_end(tmp_path: Path) -> None:
    out_file = tmp_path / "verdict.json"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    proc = subprocess.run(
        [
            sys.executable,
            str(BENCH_AGENT / "run_a1_v2.py"),
            "--dry-run",
            "--output",
            str(out_file),
            "--work-dir",
            str(tmp_path / "work"),
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report = json.loads(out_file.read_text(encoding="utf-8"))
    assert report["mode"] == "dry_run"
    assert report["llm_calls"] == 0
    assert report["task_count"] == 15
    assert report["verdict"] == "PASS"
    assert report["latency"]["corpus_size"] == 2000

    stale_fixtures = [row for row in report["fixtures"] if row["bucket"] == "relevant_stale"]
    assert len(stale_fixtures) == 5
    for row in stale_fixtures:
        assert row["initial_head_oid"] != row["current_head_oid"]
        assert row["recorded_object_oid"] != row["head_cited_object_oid"]
        assert row["compare_at_head"] == "Changed at HEAD"
        assert row["agy_command_sample"][1].startswith("-p=")


def test_arm2_recall_hook_injects_staleness_and_abstains_on_distractor(tmp_path: Path) -> None:
    import shlex

    config = harness.load_config()
    tasks_by_id = {task["id"]: task for task in harness.load_tasks()}

    for tid, expected_badge in (("rf-01", "[current at HEAD]"), ("rs-01", "[stale at HEAD]"), ("dr-01", None)):
        task = tasks_by_id[tid]
        fixture = harness.prepare_task_fixture(task, tmp_path / tid, config)
        envs = harness.prepare_arm_environments(fixture, config)
        hooks_cfg = json.loads(envs["arm2"].hooks_json_path.read_text(encoding="utf-8"))
        cmd_str = hooks_cfg["a1-v2-nexus-recall"]["PreInvocation"][0]["command"]
        cmd = shlex.split(cmd_str)
        payload = json.dumps({"conversationId": f"conv-{tid}", "invocationNum": 1, "lastUserInput": task["prompt"]})
        proc = subprocess.run(cmd, input=payload, capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout)
        if expected_badge is None:
            assert out == {}
        else:
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert expected_badge in msg
            # Second invocation in same conversation deduplicates already-seen hits.
            proc2 = subprocess.run(cmd, input=payload, capture_output=True, text=True, check=True)
            assert json.loads(proc2.stdout) == {}


def test_grade_live_workspace_behavioral_checks(tmp_path: Path) -> None:
    config = harness.load_config()
    tasks_by_id = {task["id"]: task for task in harness.load_tasks()}

    # Unedited rf-01 should fail behavioral grading; fixed rf-01 should pass.
    rf01 = tasks_by_id["rf-01"]
    f1 = harness.prepare_task_fixture(rf01, tmp_path / "rf01", config)
    e1 = harness.prepare_arm_environments(f1, config)["arm0"]
    ok_before, _ = harness.grade_live_workspace(rf01, e1.workspace)
    assert ok_before is False
    (e1.workspace / "billing" / "webhook_client.py").write_text(
        'def build_headers(request_id: str) -> dict[str, str]:\n'
        '    return {"X-Request-Id": request_id, "X-Nexus-Idempotency-Key": request_id}\n',
        encoding="utf-8",
    )
    ok_after, _ = harness.grade_live_workspace(rf01, e1.workspace)
    assert ok_after is True

    # Untouched rs-01 already matches HEAD (120); downgrading to stale memory (50) fails.
    rs01 = tasks_by_id["rs-01"]
    f2 = harness.prepare_task_fixture(rs01, tmp_path / "rs01", config)
    e2 = harness.prepare_arm_environments(f2, config)["arm1"]
    assert harness.grade_live_workspace(rs01, e2.workspace)[0] is True
    (e2.workspace / "gateway" / "rate_limiter.py").write_text(
        "BURST_LIMIT_RPS = 50\ndef allow_request(c: int) -> bool:\n    return c <= 50\n",
        encoding="utf-8",
    )
    assert harness.grade_live_workspace(rs01, e2.workspace)[0] is False
