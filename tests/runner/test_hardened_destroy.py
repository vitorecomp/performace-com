"""Unit tests for hardened GCP teardown: session isolation, fallback sweep, and audit logging."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from helpers.common.proc import CmdResult
from helpers.runner.gcp.provider import GcpProvider
from helpers.runner.gcp.terraform import TerraformRunner
from helpers.runner.provider import DestroyRequest
from tests.gcp.fakes import FakeCloudClient

REPO_ROOT = Path(__file__).resolve().parents[2]
RUN_ID = "20261204-111554-419ca1b"
OTHER_RUN_ID = "20261204-114957-419ca1b"


def test_terraform_destroy_isolates_process_group_while_apply_and_init_do_not(
    tmp_path: Path,
) -> None:
    seen: list[tuple[str, bool]] = []

    def fake_run(cmd, *, start_new_session: bool = False, **_kwargs: Any) -> CmdResult:
        sub = cmd[2]
        chdir = Path(cmd[1].split("=", 1)[1])
        seen.append((sub, start_new_session))
        if sub == "init":
            (chdir / ".terraform").mkdir(exist_ok=True)
            return CmdResult(args=tuple(cmd), returncode=0, stdout="ok", stderr="", duration_s=0.01)
        if sub == "apply":
            (chdir / "terraform.tfstate").write_text(
                json.dumps({"resources": [{"type": "google_compute_network"}]}),
                encoding="utf-8",
            )
            return CmdResult(
                args=tuple(cmd), returncode=0, stdout="Apply complete!", stderr="", duration_s=0.01
            )
        if sub == "output":
            return CmdResult(args=tuple(cmd), returncode=0, stdout="{}", stderr="", duration_s=0.01)
        if sub == "destroy":
            (chdir / "terraform.tfstate").write_text(
                json.dumps({"resources": []}), encoding="utf-8"
            )
            return CmdResult(
                args=tuple(cmd),
                returncode=0,
                stdout="Destroy complete!",
                stderr="",
                duration_s=0.01,
            )
        raise AssertionError(f"Unexpected terraform subcommand: {cmd}")

    tf = TerraformRunner(run_fn=fake_run)
    staged = tf.stage_workspace(REPO_ROOT, "vm-pair", tmp_path / "tf")
    tf.apply(staged, {"project_id": "demo-proj", "region": "us-central1", "zone": "us-central1-a"})
    assert tf.destroy(staged.root_dir) is True

    by_action = {sub: isolated for sub, isolated in seen}
    assert by_action["init"] is False
    assert by_action["apply"] is False
    assert by_action["output"] is False
    assert by_action["destroy"] is True

    # Backward compatibility: custom run_fn without start_new_session or **kwargs still works
    legacy_calls: list[str] = []

    def legacy_run(cmd, *, timeout_s: float = 300.0, env=None, check: bool = False) -> CmdResult:
        sub = cmd[2]
        chdir = Path(cmd[1].split("=", 1)[1])
        legacy_calls.append(sub)
        if sub == "destroy":
            (chdir / "terraform.tfstate").write_text(
                json.dumps({"resources": []}), encoding="utf-8"
            )
        return CmdResult(args=tuple(cmd), returncode=0, stdout="Destroy complete!", stderr="", duration_s=0.01)

    (staged.root_dir / "terraform.tfstate").write_text(
        json.dumps({"resources": [{"type": "google_compute_network"}]}), encoding="utf-8"
    )
    tf_legacy = TerraformRunner(run_fn=legacy_run)
    assert tf_legacy.destroy(staged.root_dir) is True
    assert legacy_calls == ["destroy"]


def test_gcp_destroy_logs_clean_audit_on_zero_leftovers(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    client = FakeCloudClient()

    def fake_run(cmd, **_kwargs: Any) -> CmdResult:
        sub = cmd[2]
        chdir = Path(cmd[1].split("=", 1)[1])
        if sub == "init":
            (chdir / ".terraform").mkdir(exist_ok=True)
        elif sub == "destroy":
            (chdir / "terraform.tfstate").write_text(json.dumps({"resources": []}), encoding="utf-8")
        return CmdResult(args=tuple(cmd), returncode=0, stdout="Destroy complete!", stderr="", duration_s=0.01)

    tf = TerraformRunner(run_fn=fake_run)
    provider = GcpProvider(client=client, tf_runner=tf)
    work_dir = tmp_path / "work"
    staged = tf.stage_workspace(REPO_ROOT, "vm-pair", work_dir / "tf")
    tf.write_meta(staged, {"project_id": "demo-proj", "topology": "vm-pair"})
    (staged.root_dir / "terraform.tfstate").write_text(
        json.dumps({"resources": [{"type": "google_compute_network"}]}), encoding="utf-8"
    )

    logger = logging.getLogger("perfbench.test.clean_audit")
    with caplog.at_level(logging.INFO, logger=logger.name):
        res = provider.destroy(
            DestroyRequest(
                repo_root=REPO_ROOT,
                run_id=RUN_ID,
                work_dir=work_dir,
                project="demo-proj",
                assume_yes=True,
                log=logger,
            )
        )

    assert res.ok is True
    assert res.leftovers == ()
    assert any(
        rec.levelno == logging.INFO
        and f"Cleanup audit: 0 leftover resource(s) for run {RUN_ID}." in rec.getMessage()
        for rec in caplog.records
    )


def test_gcp_destroy_auto_sweeps_run_scoped_leftovers_and_reaudits(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    client = FakeCloudClient(
        instances=[
            {
                "name": f"perfbench-{RUN_ID}-e1-sut",
                "zone": "us-central1-a",
                "labels": {"perfbench": "true", "perfbench-run": RUN_ID},
            },
            # Unrelated other run — MUST NOT be deleted
            {
                "name": f"perfbench-{OTHER_RUN_ID}-e1-sut",
                "zone": "us-central1-a",
                "labels": {"perfbench": "true", "perfbench-run": OTHER_RUN_ID},
            },
            # Look-alike missing label — MUST NOT be deleted
            {
                "name": "perfbench-prod-db",
                "zone": "us-central1-a",
                "labels": {},
            },
        ],
        networks=[
            {
                "name": f"perfbench-{RUN_ID}-vpc",
                "description": f"perfbench run {RUN_ID} (rust-vs-zig-http) private vpc",
            },
            {
                "name": f"perfbench-{OTHER_RUN_ID}-vpc",
                "description": f"perfbench run {OTHER_RUN_ID} (rust-vs-zig-http) private vpc",
            },
        ],
    )

    def fake_run(cmd, **_kwargs: Any) -> CmdResult:
        sub = cmd[2]
        chdir = Path(cmd[1].split("=", 1)[1])
        if sub == "init":
            (chdir / ".terraform").mkdir(exist_ok=True)
        elif sub == "destroy":
            (chdir / "terraform.tfstate").write_text(json.dumps({"resources": []}), encoding="utf-8")
        return CmdResult(args=tuple(cmd), returncode=0, stdout="Destroy complete!", stderr="", duration_s=0.01)

    tf = TerraformRunner(run_fn=fake_run)
    provider = GcpProvider(client=client, tf_runner=tf)
    work_dir = tmp_path / "work"
    staged = tf.stage_workspace(REPO_ROOT, "vm-pair", work_dir / "tf")
    tf.write_meta(staged, {"project_id": "demo-proj", "topology": "vm-pair"})
    (staged.root_dir / "terraform.tfstate").write_text(
        json.dumps({"resources": [{"type": "google_compute_network"}]}), encoding="utf-8"
    )

    logger = logging.getLogger("perfbench.test.fallback_sweep")
    with caplog.at_level(logging.INFO, logger=logger.name):
        res = provider.destroy(
            DestroyRequest(
                repo_root=REPO_ROOT,
                run_id=RUN_ID,
                work_dir=work_dir,
                project="demo-proj",
                assume_yes=True,
                log=logger,
            )
        )

    assert res.ok is True
    assert res.leftovers == ()
    assert f"sweep:instance:perfbench-{RUN_ID}-e1-sut" in res.destroyed
    assert f"sweep:network:perfbench-{RUN_ID}-vpc" in res.destroyed

    # Other run and look-alike resources MUST remain untouched
    assert {i["name"] for i in client.instances} == {
        f"perfbench-{OTHER_RUN_ID}-e1-sut",
        "perfbench-prod-db",
    }
    assert {n["name"] for n in client.networks} == {f"perfbench-{OTHER_RUN_ID}-vpc"}

    assert any(
        rec.levelno == logging.WARNING and "Fallback sweep" in rec.getMessage()
        for rec in caplog.records
    )
    assert any(
        rec.levelno == logging.INFO
        and f"Cleanup audit: 0 leftover resource(s) for run {RUN_ID}." in rec.getMessage()
        for rec in caplog.records
    )


def test_gcp_destroy_reports_remaining_leftovers_loudly_when_sweep_cannot_delete(
    tmp_path: Path,
) -> None:
    vpc_name = f"perfbench-{RUN_ID}-vpc"
    client = FakeCloudClient(
        networks=[{"name": vpc_name, "description": f"perfbench run {RUN_ID} private vpc"}],
        fail_delete_names={vpc_name},
    )

    def fake_run(cmd, **_kwargs: Any) -> CmdResult:
        sub = cmd[2]
        chdir = Path(cmd[1].split("=", 1)[1])
        if sub == "init":
            (chdir / ".terraform").mkdir(exist_ok=True)
            return CmdResult(args=tuple(cmd), returncode=0, stdout="ok", stderr="", duration_s=0.01)
        if sub == "destroy":
            return CmdResult(args=tuple(cmd), returncode=1, stdout="", stderr="Error: plugin died", duration_s=0.01)
        raise AssertionError(cmd)

    tf = TerraformRunner(run_fn=fake_run)
    provider = GcpProvider(client=client, tf_runner=tf)
    work_dir = tmp_path / "work"
    staged = tf.stage_workspace(REPO_ROOT, "vm-pair", work_dir / "tf")
    tf.write_meta(staged, {"project_id": "demo-proj", "topology": "vm-pair"})
    (staged.root_dir / "terraform.tfstate").write_text(
        json.dumps({"resources": [{"type": "google_compute_network"}]}), encoding="utf-8"
    )

    res = provider.destroy(
        DestroyRequest(
            repo_root=REPO_ROOT,
            run_id=RUN_ID,
            work_dir=work_dir,
            project="demo-proj",
            assume_yes=True,
        )
    )
    assert res.ok is False
    assert len(res.leftovers) == 1
    assert res.leftovers[0].name == vpc_name
    assert "CRITICAL" in (res.error or "")
    assert "Simulated delete failure" in (res.error or "")
    assert "./bench sweep" in (res.hint or "")
