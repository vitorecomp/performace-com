"""Quiet-by-default Terraform wrapper using Application Default Credentials (ADC).

Stages a per-run copy of the Terraform modules under
``.bench_work/runs/<run_id>/tf/``, writes ``terraform.tfvars.json`` for
idempotent later ``./bench destroy <run_id>``, and saves full logs under
``.bench_work/runs/<run_id>/logs/``. Never injects ``GOOGLE_OAUTH_ACCESS_TOKEN``:
Terraform discovers ADC (including any caller ``GOOGLE_APPLICATION_CREDENTIALS``)
through the Google provider itself.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from helpers.common.errors import BenchError
from helpers.common.proc import CmdResult, run as proc_run

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SUMMARY_PREFIXES = ("Apply complete!", "Destroy complete!", "No changes.", "Plan:")
_VALID_TOPOLOGIES = frozenset({"vm-pair", "vm-tier"})


class TerraformError(BenchError):
    """Raised when a Terraform command fails; preserves full cleaned output."""

    def __init__(
        self,
        message: str,
        *,
        hint: str | None = None,
        action: str = "",
        output: str = "",
        log_path: Path | None = None,
    ) -> None:
        super().__init__(message, hint=hint)
        self.action = action
        self.output = output
        self.log_path = log_path


@dataclass(frozen=True)
class StagedTerraform:
    """Paths for a per-run staged Terraform workspace."""

    tf_dir: Path
    root_dir: Path
    topology: str
    tfvars_path: Path
    meta_path: Path


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def summarize_terraform_output(output_text: str, fallback: str) -> str:
    cleaned = strip_ansi(output_text)
    for line in reversed(cleaned.splitlines()):
        stripped = line.strip()
        if stripped.startswith(_SUMMARY_PREFIXES):
            return stripped
    return fallback


def _ignore_tf_runtime(_src: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        if name == ".terraform" or name.endswith(".tfstate") or ".tfstate." in name:
            ignored.add(name)
    return ignored


def _supports_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


class TerraformRunner:
    """Runs Terraform with provider-discovered ADC, local state, and run-folder logs."""

    def __init__(
        self,
        *,
        run_fn: Callable[..., CmdResult] | None = None,
        emit: Callable[[str], None] | None = None,
        timeout_s: float = 900.0,
    ) -> None:
        self._run = run_fn or proc_run
        self._emit = emit
        self._timeout_s = timeout_s

    def _say(self, msg: str) -> None:
        if self._emit is not None:
            self._emit(msg)

    def stage_workspace(
        self,
        repo_root: Path,
        topology: str,
        tf_dir: Path,
    ) -> StagedTerraform:
        """Copy network, storage, bootstrap.sh, and <topology> into tf_dir."""
        if topology not in _VALID_TOPOLOGIES:
            raise BenchError(
                f"Unsupported Terraform topology {topology!r}.",
                hint=f"Expected one of: {', '.join(sorted(_VALID_TOPOLOGIES))}.",
            )
        src_infra = repo_root / "helpers" / "infra"
        for sub in ("network", "storage", topology):
            if not (src_infra / sub).is_dir():
                raise BenchError(f"Missing Terraform module directory: {src_infra / sub}")
        bootstrap_src = src_infra / "bootstrap.sh"
        if not bootstrap_src.is_file():
            raise BenchError(f"Missing bootstrap script: {bootstrap_src}")

        tf_dir.mkdir(parents=True, exist_ok=True)
        for sub in ("network", "storage", topology):
            dst = tf_dir / sub
            if not dst.exists():
                shutil.copytree(src_infra / sub, dst, ignore=_ignore_tf_runtime)
        bootstrap_dst = tf_dir / "bootstrap.sh"
        if not bootstrap_dst.exists():
            shutil.copy2(bootstrap_src, bootstrap_dst)

        root_dir = tf_dir / topology
        return StagedTerraform(
            tf_dir=tf_dir,
            root_dir=root_dir,
            topology=topology,
            tfvars_path=root_dir / "terraform.tfvars.json",
            meta_path=tf_dir / "run_meta.json",
        )

    def write_vars(self, staged: StagedTerraform, tf_vars: Mapping[str, Any]) -> None:
        staged.tfvars_path.write_text(
            json.dumps(dict(sorted(tf_vars.items())), indent=2) + "\n",
            encoding="utf-8",
        )

    def write_meta(self, staged: StagedTerraform, meta: Mapping[str, Any]) -> None:
        staged.meta_path.write_text(
            json.dumps(dict(sorted(meta.items())), indent=2) + "\n",
            encoding="utf-8",
        )

    def _build_env(self) -> dict[str, str]:
        env: dict[str, str] = {
            "TF_IN_AUTOMATION": "1",
            "TF_INPUT": "0",
        }
        cache_dir = os.environ.get("TF_PLUGIN_CACHE_DIR")
        if cache_dir:
            env["TF_PLUGIN_CACHE_DIR"] = cache_dir
        return env

    def _run_tf(
        self,
        root_dir: Path,
        args: list[str],
        *,
        action: str,
        log_dir: Path | None = None,
        tag: str = "",
        verbose: bool = False,
        fallback_summary: str = "",
    ) -> CmdResult:
        env = self._build_env()
        cmd = ["terraform", f"-chdir={root_dir}", *args]
        run_kwargs: dict[str, Any] = {
            "timeout_s": self._timeout_s,
            "env": env,
            "check": False,
        }
        if action == "destroy" and _supports_kwarg(self._run, "start_new_session"):
            run_kwargs["start_new_session"] = True
        res = self._run(cmd, **run_kwargs)
        combined = strip_ansi(
            "\n".join(part for part in (res.stdout.rstrip(), res.stderr.rstrip()) if part)
        )

        log_path: Path | None = None
        if log_dir is not None:
            log_dir.mkdir(parents=True, exist_ok=True)
            suffix = f"-{tag}" if tag else ""
            log_path = log_dir / f"terraform-{action}{suffix}.log"
            log_path.write_text(combined + ("\n" if combined else ""), encoding="utf-8")

        if res.timed_out or res.returncode != 0:
            tail_lines = [ln for ln in combined.splitlines() if ln.strip()][-12:]
            tail = "\n".join(tail_lines) if tail_lines else f"exit {res.returncode}"
            note = f" (full log: {log_path})" if log_path is not None else ""
            raise TerraformError(
                f"Terraform {action} failed{note}:\n{tail}",
                hint=(
                    f"Inspect {log_path} or rerun with -v for full Terraform output."
                    if log_path is not None
                    else "Rerun with -v for full Terraform output."
                ),
                action=action,
                output=combined,
                log_path=log_path,
            )

        if verbose:
            if combined:
                self._say(combined)
        elif fallback_summary:
            summary = summarize_terraform_output(combined, fallback_summary)
            log_note = f" (log: {log_path})" if log_path is not None else ""
            self._say(f"Terraform {action}: {summary}{log_note}")

        return res

    def init(
        self,
        root_dir: Path,
        *,
        log_dir: Path | None = None,
        verbose: bool = False,
        backend: bool = True,
    ) -> None:
        args = ["init", "-input=false", "-no-color"]
        if not backend:
            args.append("-backend=false")
        self._run_tf(
            root_dir,
            args,
            action="init",
            log_dir=log_dir,
            verbose=verbose,
            fallback_summary="Initialized.",
        )

    def apply(
        self,
        staged: StagedTerraform,
        tf_vars: Mapping[str, Any],
        *,
        log_dir: Path | None = None,
        tag: str = "e1",
        verbose: bool = False,
    ) -> dict[str, Any]:
        self.write_vars(staged, tf_vars)
        if not (staged.root_dir / ".terraform").is_dir():
            self.init(staged.root_dir, log_dir=log_dir, verbose=verbose)
        self._run_tf(
            staged.root_dir,
            [
                "apply",
                "-input=false",
                "-auto-approve",
                "-no-color",
                f"-var-file={staged.tfvars_path}",
            ],
            action="apply",
            log_dir=log_dir,
            tag=tag,
            verbose=verbose,
            fallback_summary="Apply complete.",
        )
        return self.output(staged.root_dir)

    def output(self, root_dir: Path) -> dict[str, Any]:
        res = self._run_tf(
            root_dir,
            ["output", "-json", "-no-color"],
            action="output",
        )
        raw = json.loads(res.stdout or "{}")
        if not isinstance(raw, dict):
            return {}
        return {
            str(k): (v["value"] if isinstance(v, dict) and "value" in v else v)
            for k, v in raw.items()
        }

    def destroy(
        self,
        root_dir: Path,
        *,
        tfvars_path: Path | None = None,
        log_dir: Path | None = None,
        tag: str = "destroy",
        verbose: bool = False,
        project_id: str | None = None,
    ) -> bool:
        """Idempotently destroy Terraform-managed resources.

        Returns True if destroy ran, False if no state existed (already clean).
        Raises a loud BenchError if destroy fails.
        """
        state_path = root_dir / "terraform.tfstate"
        if not root_dir.is_dir() or not state_path.is_file():
            return False

        try:
            state_raw = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            state_raw = None
        if isinstance(state_raw, dict) and not state_raw.get("resources"):
            return False

        if not (root_dir / ".terraform").is_dir():
            self.init(root_dir, log_dir=log_dir, verbose=verbose)

        args = ["destroy", "-input=false", "-auto-approve", "-no-color"]
        vf = tfvars_path or (root_dir / "terraform.tfvars.json")
        if vf.is_file():
            args.append(f"-var-file={vf}")

        try:
            self._run_tf(
                root_dir,
                args,
                action="destroy",
                log_dir=log_dir,
                tag=tag,
                verbose=verbose,
                fallback_summary="Destroy complete.",
            )
        except TerraformError as exc:
            sweep_cmd = (
                f"./bench sweep --project {project_id} --yes"
                if project_id
                else "./bench sweep --yes"
            )
            raise TerraformError(
                f"CRITICAL: Terraform destroy FAILED — cloud resources may still be running!\n"
                f"{exc.message}",
                hint=f"Run `{sweep_cmd}` to inspect and delete remaining perfbench resources.",
                action="destroy",
                output=exc.output,
                log_path=exc.log_path,
            ) from exc
        return True

    def validate(self, module_dir: Path) -> tuple[bool, str]:
        """Run offline `terraform init -backend=false` + `terraform validate`."""
        try:
            if not (module_dir / ".terraform").is_dir():
                self.init(module_dir, backend=False)
            self._run_tf(
                module_dir,
                ["validate", "-no-color"],
                action="validate",
            )
        except TerraformError as exc:
            return False, exc.output or exc.message
        return True, "valid"
