"""Git inspection and strictly scoped registration commits."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from helpers.common import proc
from helpers.common.errors import BenchError


@dataclass(frozen=True)
class GitInfo:
    """Repository state captured at run start."""

    commit: str
    dirty: bool
    branch: str


def get_git_info(repo_root: Path) -> GitInfo:
    """Return current HEAD commit, working tree dirtiness, and branch name."""
    commit = proc.run(["git", "rev-parse", "HEAD"], cwd=repo_root, timeout_s=15.0).stdout.strip()
    status = proc.run(["git", "status", "--porcelain"], cwd=repo_root, timeout_s=15.0).stdout
    branch = proc.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root, timeout_s=15.0
    ).stdout.strip()
    return GitInfo(commit=commit, dirty=bool(status.strip()), branch=branch)


def _is_allowed_staged_path(rel_path: str, slug: str, run_id: str) -> bool:
    run_prefix = f"benchmarks/{slug}/results/{run_id}/"
    exact = {
        f"benchmarks/{slug}/results/latest.json",
        "results/index.json",
        f"benchmarks/{slug}/README.md",
        "README.md",
    }
    return rel_path in exact or rel_path.startswith(run_prefix)


def _staged_paths(repo_root: Path) -> list[str]:
    out = proc.run(
        ["git", "diff", "--cached", "--name-only"], cwd=repo_root, timeout_s=15.0
    ).stdout
    return [line.strip() for line in out.splitlines() if line.strip()]


def commit_registered_run(
    repo_root: Path,
    slug: str,
    run_id: str,
    *,
    push: bool = False,
) -> str:
    """Stage and commit only the registered run folder, latest.json, index.json, and READMEs."""
    pre_staged = _staged_paths(repo_root)
    disallowed_pre = [p for p in pre_staged if not _is_allowed_staged_path(p, slug, run_id)]
    if disallowed_pre:
        raise BenchError(
            "Refusing to commit: unrelated file(s) are already staged in the git index: "
            + ", ".join(disallowed_pre),
            hint="Unstage unrelated files (git reset) or re-run with --no-commit.",
        )

    candidates = [
        f"benchmarks/{slug}/results/{run_id}",
        f"benchmarks/{slug}/results/latest.json",
        "results/index.json",
        f"benchmarks/{slug}/README.md",
        "README.md",
    ]
    to_add = [rel for rel in candidates if (repo_root / rel).exists()]
    if not to_add:
        raise BenchError(f"No registration files found to commit for {slug}/{run_id}")

    proc.run(["git", "add", "--", *to_add], cwd=repo_root, timeout_s=30.0)

    post_staged = _staged_paths(repo_root)
    disallowed_post = [p for p in post_staged if not _is_allowed_staged_path(p, slug, run_id)]
    if disallowed_post:
        proc.run(["git", "reset", "-q", "HEAD", "--", *disallowed_post], cwd=repo_root, timeout_s=15.0)
        raise BenchError(
            "Unexpected path(s) staged during commit: " + ", ".join(disallowed_post)
        )
    if not post_staged:
        raise BenchError(f"Nothing to commit for registered run {slug}/{run_id}")

    proc.run(
        ["git", "commit", "-m", f"results({slug}): register {run_id}"],
        cwd=repo_root,
        timeout_s=30.0,
    )
    sha = proc.run(["git", "rev-parse", "HEAD"], cwd=repo_root, timeout_s=15.0).stdout.strip()
    if push:
        proc.run(["git", "push"], cwd=repo_root, timeout_s=120.0)
    return sha
