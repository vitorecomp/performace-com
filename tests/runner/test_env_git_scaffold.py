"""Tests for env precedence/.env, git_ops strict staging, scaffold, and run_benchmark.sh."""

from __future__ import annotations

import io
import os
import subprocess
from pathlib import Path

import pytest

from helpers.common import proc
from helpers.common.errors import BenchError, ConfigError
from helpers.runner import cli
from helpers.runner.env import parse_dotenv, require_project, resolve_run_settings
from helpers.runner.git_ops import commit_registered_run, get_git_info


def test_env_precedence_and_dotenv_parsing(tmp_path: Path) -> None:
    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        "\n".join(
            [
                "# comment",
                "export GCP_PROJECT='proj-from-dotenv'",
                'GCP_REGION="us-east1" # inline comment',
                "GCP_ZONES=us-east1-b, us-east1-c",
                "BENCH_BUDGET_USD=12.5",
                "BENCH_PROVISIONING=on_demand",
            ]
        ),
        encoding="utf-8",
    )

    # 1. From .env alone
    s1 = resolve_run_settings(tmp_path, environ={})
    assert s1.project == "proj-from-dotenv"
    assert s1.region == "us-east1"
    assert s1.zones == ("us-east1-b", "us-east1-c")
    assert s1.budget_usd == 12.5
    assert s1.provisioning == "on_demand"

    # 2. Environment overrides .env
    env_override = {
        "GCP_PROJECT": "proj-from-env",
        "GCP_REGION": "europe-west4",
        "GCP_ZONES": "europe-west4-a",
        "BENCH_BUDGET_USD": "20",
        "BENCH_PROVISIONING": "spot",
    }
    s2 = resolve_run_settings(tmp_path, environ=env_override)
    assert s2.project == "proj-from-env"
    assert s2.region == "europe-west4"
    assert s2.zones == ("europe-west4-a",)
    assert s2.budget_usd == 20.0
    assert s2.provisioning == "spot"

    # 3. CLI flags override environment and .env
    s3 = resolve_run_settings(
        tmp_path,
        project_flag="proj-from-flag",
        region_flag="us-west1",
        zones_flag="us-west1-a,us-west1-b",
        budget_flag=3.0,
        on_demand_flag=True,
        environ=env_override,
    )
    assert s3.project == "proj-from-flag"
    assert s3.region == "us-west1"
    assert s3.zones == ("us-west1-a", "us-west1-b")
    assert s3.budget_usd == 3.0
    assert s3.provisioning == "on_demand"

    with pytest.raises(ConfigError):
        resolve_run_settings(tmp_path, spot_flag=True, on_demand_flag=True, environ={})
    with pytest.raises(ConfigError):
        parse_dotenv("INVALID LINE WITHOUT EQUALS")

    # Non-TTY missing project fails cleanly
    s_none = resolve_run_settings(tmp_path, environ={"PERFBENCH_ENV_FILE": ""})
    assert s_none.project is None
    with pytest.raises(ConfigError):
        require_project(s_none, stdin=io.StringIO(""))


def test_git_ops_commits_only_listed_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)

    (repo / "README.md").write_text("# Root\n", encoding="utf-8")
    (repo / "other.txt").write_text("base\n", encoding="utf-8")
    (repo / "benchmarks" / "demo" / "README.md").parent.mkdir(parents=True)
    (repo / "benchmarks" / "demo" / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    info_clean = get_git_info(repo)
    assert not info_clean.dirty
    assert info_clean.branch == "main"

    # Unrelated dirty tracked file + unrelated untracked file
    (repo / "other.txt").write_text("dirty-unrelated\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("stray\n", encoding="utf-8")
    assert get_git_info(repo).dirty is True

    run_id = "20261204-031500-abcdef1"
    run_dir = repo / "benchmarks" / "demo" / "results" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "summary.json").write_text("{}\n", encoding="utf-8")
    (run_dir / "timeseries.json").write_text("{}\n", encoding="utf-8")
    (repo / "benchmarks" / "demo" / "results" / "latest.json").write_text('{"run_id":"x"}\n', encoding="utf-8")
    (repo / "results").mkdir()
    (repo / "results" / "index.json").write_text("{}\n", encoding="utf-8")
    (repo / "benchmarks" / "demo" / "README.md").write_text("# Demo updated\n", encoding="utf-8")
    (repo / "README.md").write_text("# Root updated\n", encoding="utf-8")

    sha = commit_registered_run(repo, "demo", run_id, push=False)
    assert len(sha) == 40

    committed = subprocess.run(
        ["git", "show", "--name-only", "--pretty=", sha],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    assert sorted(committed) == sorted(
        [
            "README.md",
            "benchmarks/demo/README.md",
            f"benchmarks/demo/results/{run_id}/summary.json",
            f"benchmarks/demo/results/{run_id}/timeseries.json",
            "benchmarks/demo/results/latest.json",
            "results/index.json",
        ]
    )
    # Unrelated files remained untouched in working tree, never staged/committed
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout
    assert "other.txt" in status
    assert "untracked.txt" in status

    # Pre-staged unrelated file causes refusal without committing
    subprocess.run(["git", "add", "other.txt"], cwd=repo, check=True)
    with pytest.raises(BenchError):
        commit_registered_run(repo, "demo", run_id)


def test_scaffold_new_benchmark_passes_validate(tmp_path: Path) -> None:
    # Copy TEMPLATE.md if desired or rely on scaffold fallback + validate check
    assert cli.main(["new", "fresh-http"], repo_root=tmp_path) == 0
    assert (tmp_path / "benchmarks" / "fresh-http" / "benchmark.yaml").is_file()
    assert (tmp_path / "specs" / "fresh-http.md").is_file()
    assert cli.main(["validate", "fresh-http", "--no-terraform"], repo_root=tmp_path) == 0
    assert cli.main(["plan", "fresh-http"], repo_root=tmp_path) == 0

    # Refuses duplicate
    assert cli.main(["new", "fresh-http"], repo_root=tmp_path) == 1


def test_run_benchmark_shell_help() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    res = proc.run(["bash", str(repo_root / "run_benchmark.sh"), "--help"], timeout_s=10.0)
    assert res.returncode == 0
    assert "Usage: ./run_benchmark.sh" in res.stdout
    assert os.access(repo_root / "run_benchmark.sh", os.X_OK)
