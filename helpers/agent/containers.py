"""Unified Docker/Podman container runtime wrapper for host agents and drivers."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import re
import time
from typing import Sequence

from helpers.agent._container_meta import (
    BuildResult,
    ContainerError,
    ContainerHandle,
    ContainerInspect,
    ContainerStopResult,
    ForegroundResult,
    PullResult,
    cgroup_for_pid,
    context_hash,
    detect_runtime,
    effective_nofile,
    parse_ports,
)
from helpers.common.errors import SubprocessError
from helpers.common.proc import run as proc_run

__all__ = [
    "BuildResult",
    "ContainerError",
    "ContainerHandle",
    "ContainerInspect",
    "ContainerRuntime",
    "ContainerStopResult",
    "ForegroundResult",
    "PullResult",
    "cgroup_for_pid",
    "context_hash",
    "detect_runtime",
    "effective_nofile",
]

_RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_NAME_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9_.-]+")


class ContainerRuntime:
    """Docker/Podman CLI wrapper scoped strictly to a single `run_id` (and optional `role`)."""

    def __init__(
        self,
        run_id: str,
        binary: str | None = None,
        *,
        role: str | None = None,
        log: logging.Logger | None = None,
    ) -> None:
        if not _RUN_ID_RE.match(run_id):
            raise ContainerError(f"Invalid run_id {run_id!r}; expected lowercase alphanumeric and hyphens.")
        self.run_id = run_id
        self.role = role
        self.binary = binary or detect_runtime()
        self._log = log or logging.getLogger(__name__)
        self._version_cache: str | None = None

    @property
    def runtime_name(self) -> str:
        """Short executable name (`docker` or `podman`)."""
        return Path(self.binary).name

    def version(self) -> str:
        """Return `<runtime> <version>` string from `--version`."""
        if self._version_cache is None:
            res = proc_run([self.binary, "--version"], timeout_s=10.0, check=False, log=self._log)
            output = (res.stdout or res.stderr).strip()
            self._version_cache = output.splitlines()[0] if output else self.runtime_name
        return self._version_cache

    def default_labels(self) -> dict[str, str]:
        """Return mandatory ownership labels for this run (and role if scoped)."""
        labels = {"perfbench": "true", "perfbench.run": self.run_id}
        if self.role is not None:
            labels["perfbench.role"] = self.role
        return labels

    def container_name(self, suffix: str) -> str:
        """Return a safe container name prefixed with `perfbench-<run_id>-`."""
        prefix = f"perfbench-{self.run_id}-"
        cleaned = _NAME_SANITIZE_RE.sub("-", suffix).strip("-.")
        return cleaned if cleaned.startswith(prefix) else f"{prefix}{cleaned or 'container'}"

    def _merge_labels(self, extra: dict[str, str] | None) -> dict[str, str]:
        merged = dict(extra or {})
        merged.update(self.default_labels())
        return merged

    def _run(self, args: Sequence[str], *, timeout_s: float = 120.0, check: bool = True):
        try:
            return proc_run([self.binary, *args], timeout_s=timeout_s, check=check, log=self._log)
        except SubprocessError as exc:
            raise ContainerError(str(exc), hint=exc.hint) from exc

    def image_exists(self, image: str) -> bool:
        """Return True if `image` is present locally."""
        return self._run(["image", "inspect", image], timeout_s=15.0, check=False).returncode == 0

    def image_size(self, image: str) -> int:
        """Return image size in bytes via `image inspect`."""
        res = self._run(["image", "inspect", image], timeout_s=15.0, check=True)
        try:
            data = json.loads(res.stdout)
            if not isinstance(data, list) or not data:
                raise ValueError("empty inspect array")
            return int(data[0].get("Size") or data[0].get("VirtualSize") or 0)
        except (ValueError, KeyError, TypeError) as exc:
            raise ContainerError(f"Failed to parse image size for {image!r}: {exc}") from exc

    def build(
        self,
        context_dir: Path,
        *,
        tag: str | None = None,
        slug: str | None = None,
        name: str | None = None,
        dockerfile: str = "Dockerfile",
        build_args: dict[str, str] | None = None,
        labels: dict[str, str] | None = None,
        timeout_s: float = 1800.0,
    ) -> BuildResult:
        """Build an image from `context_dir`, tagging with context hash if `tag` omitted."""
        ctx = Path(context_dir)
        if not ctx.is_dir():
            raise ContainerError(f"Build context directory not found: {ctx}")
        if tag is None:
            if not slug or not name:
                raise ContainerError("Either `tag` or both `slug` and `name` must be provided to build().")
            tag = f"perfbench-{slug}-{name}:{context_hash(ctx)[:12]}"

        df_path = Path(dockerfile)
        if not df_path.is_absolute():
            df_path = ctx / df_path
        if not df_path.is_file():
            raise ContainerError(f"Dockerfile not found: {df_path}")

        args: list[str] = ["build", "-f", str(df_path), "-t", tag]
        for k, v in sorted(self._merge_labels(labels).items()):
            args.extend(["--label", f"{k}={v}"])
        for k, v in sorted((build_args or {}).items()):
            args.extend(["--build-arg", f"{k}={v}"])
        args.append(str(ctx))

        t0 = time.monotonic()
        self._run(args, timeout_s=timeout_s, check=True)
        return BuildResult(image=tag, image_size_bytes=self.image_size(tag), build_seconds=time.monotonic() - t0)

    def pull(self, image: str, *, if_missing: bool = False, timeout_s: float = 600.0) -> PullResult:
        """Pull an image (optionally skipping if already present locally)."""
        if if_missing and self.image_exists(image):
            return PullResult(image=image, image_size_bytes=self.image_size(image), pull_seconds=0.0)
        t0 = time.monotonic()
        self._run(["pull", image], timeout_s=timeout_s, check=True)
        return PullResult(image=image, image_size_bytes=self.image_size(image), pull_seconds=time.monotonic() - t0)

    def _build_run_args(
        self,
        *,
        detach: bool,
        cname: str,
        image: str,
        command: Sequence[str] | None = None,
        entrypoint: str | None = None,
        env: dict[str, str] | None = None,
        cpus: float | None = None,
        memory_mb: int | None = None,
        nofile: int | None = None,
        network: str = "bridge",
        network_aliases: Sequence[str] | None = None,
        publish: dict[int, int] | None = None,
        mounts: Sequence[tuple[Path | str, str, bool]] | None = None,
        pid_mode: str | None = None,
        user: str | None = None,
        workdir: str | None = None,
        labels: dict[str, str] | None = None,
        extra_args: Sequence[str] | None = None,
    ) -> list[str]:
        args: list[str] = ["run"]
        if detach:
            args.append("-d")
        args.extend(["--name", cname])
        for k, v in sorted(self._merge_labels(labels).items()):
            args.extend(["--label", f"{k}={v}"])
        if cpus is not None:
            args.extend(["--cpus", f"{cpus:g}"])
        if memory_mb is not None:
            args.extend(["--memory", f"{memory_mb}m", "--memory-swap", f"{memory_mb}m"])
        if nofile is not None:
            eff = effective_nofile(nofile, log=self._log)
            args.extend(["--ulimit", f"nofile={eff}:{eff}"])
        if network == "host":
            args.append("--network=host")
        elif network not in ("bridge", "published", "default", ""):
            args.extend(["--network", network])
        for alias in network_aliases or ():
            args.extend(["--network-alias", alias])
        for cport, hport in sorted((publish or {}).items()):
            args.extend(["-p", f"127.0.0.1::{cport}" if hport == 0 else f"127.0.0.1:{hport}:{cport}"])
        for host_path, container_path, read_only in mounts or ():
            args.extend(["-v", f"{Path(host_path)}:{container_path}:{'ro' if read_only else 'rw'}"])
        if pid_mode:
            args.extend(["--pid", pid_mode])
        if user:
            args.extend(["--user", user])
        if workdir:
            args.extend(["--workdir", workdir])
        if entrypoint is not None:
            args.extend(["--entrypoint", entrypoint])
        for k, v in sorted((env or {}).items()):
            args.extend(["-e", f"{k}={v}"])
        if extra_args:
            args.extend(extra_args)
        args.append(image)
        if command:
            args.extend(command)
        return args

    def run_detached(
        self,
        image: str,
        *,
        name: str,
        command: Sequence[str] | None = None,
        entrypoint: str | None = None,
        env: dict[str, str] | None = None,
        cpus: float | None = None,
        memory_mb: int | None = None,
        nofile: int | None = None,
        network: str = "bridge",
        network_aliases: Sequence[str] | None = None,
        publish: dict[int, int] | None = None,
        mounts: Sequence[tuple[Path | str, str, bool]] | None = None,
        pid_mode: str | None = None,
        user: str | None = None,
        workdir: str | None = None,
        labels: dict[str, str] | None = None,
        extra_args: Sequence[str] | None = None,
    ) -> ContainerHandle:
        """Start a detached container with run labels and resolve PID/cgroup/ports."""
        cname = self.container_name(name)
        args = self._build_run_args(
            detach=True, cname=cname, image=image, command=command, entrypoint=entrypoint,
            env=env, cpus=cpus, memory_mb=memory_mb, nofile=nofile, network=network,
            network_aliases=network_aliases, publish=publish, mounts=mounts, pid_mode=pid_mode,
            user=user, workdir=workdir, labels=labels, extra_args=extra_args,
        )
        res = self._run(args, timeout_s=120.0, check=True)
        cid = res.stdout.strip().splitlines()[-1].strip() if res.stdout.strip() else cname
        info = self.inspect(cname)
        cg_path: str | None = None
        if info.pid > 0:
            try:
                cg_path = cgroup_for_pid(info.pid)
            except ContainerError:
                cg_path = None
        return ContainerHandle(
            container_id=info.container_id or cid, name=cname, image=image,
            pid=info.pid, cgroup_path=cg_path, ports=info.ports,
        )

    def run_foreground(
        self,
        image: str,
        *,
        name: str,
        command: Sequence[str] | None = None,
        entrypoint: str | None = None,
        env: dict[str, str] | None = None,
        cpus: float | None = None,
        memory_mb: int | None = None,
        nofile: int | None = None,
        network: str = "host",
        publish: dict[int, int] | None = None,
        mounts: Sequence[tuple[Path | str, str, bool]] | None = None,
        user: str | None = None,
        workdir: str | None = None,
        labels: dict[str, str] | None = None,
        extra_args: Sequence[str] | None = None,
        timeout_s: float = 600.0,
    ) -> ForegroundResult:
        """Run a foreground container with timeout and guaranteed own-run cleanup."""
        cname = self.container_name(name)
        args = self._build_run_args(
            detach=False, cname=cname, image=image, command=command, entrypoint=entrypoint,
            env=env, cpus=cpus, memory_mb=memory_mb, nofile=nofile, network=network,
            publish=publish, mounts=mounts, user=user, workdir=workdir,
            labels=labels, extra_args=extra_args,
        )
        try:
            res = self._run(args, timeout_s=timeout_s, check=False)
            if res.timed_out:
                raise ContainerError(f"Foreground container {cname!r} timed out after {timeout_s}s")
            return ForegroundResult(exit_code=res.returncode, stdout=res.stdout, stderr=res.stderr)
        finally:
            self.stop_and_remove(cname, timeout_s=5, ignore_missing=True)

    def _inspect_or_none(self, container: str) -> ContainerInspect | None:
        res = self._run(["inspect", container], timeout_s=30.0, check=False)
        if res.returncode != 0:
            return None
        try:
            data = json.loads(res.stdout)
            if not isinstance(data, list) or not data:
                return None
            raw = data[0]
            state = raw.get("State") or {}
            config = raw.get("Config") or {}
            net = raw.get("NetworkSettings") or {}
            return ContainerInspect(
                container_id=str(raw.get("Id") or container),
                name=str(raw.get("Name") or container).lstrip("/"),
                running=bool(state.get("Running", False)),
                pid=int(state.get("Pid") or 0),
                exit_code=int(state.get("ExitCode") or 0),
                oom_killed=bool(state.get("OOMKilled", False)),
                restarts=int(raw.get("RestartCount") or 0),
                labels={str(k): str(v) for k, v in (config.get("Labels") or {}).items()},
                ports=parse_ports(net),
            )
        except (ValueError, TypeError) as exc:
            raise ContainerError(f"Failed to parse inspect JSON for {container!r}: {exc}") from exc

    def inspect(self, container: str) -> ContainerInspect:
        """Inspect an existing container."""
        info = self._inspect_or_none(container)
        if info is None:
            raise ContainerError(f"Container not found: {container!r}")
        return info

    def _is_owned(self, info: ContainerInspect) -> bool:
        if not (
            info.labels.get("perfbench") == "true"
            and info.labels.get("perfbench.run") == self.run_id
            and info.name.startswith(f"perfbench-{self.run_id}-")
        ):
            return False
        if self.role is not None and info.labels.get("perfbench.role") != self.role:
            return False
        return True

    def _assert_owned(self, info: ContainerInspect) -> None:
        if not self._is_owned(info):
            raise ContainerError(
                f"Refusing to stop/remove container {info.name!r}: missing own run label perfbench.run={self.run_id}"
            )

    def _read_logs(self, container: str, *, lines: int = 100) -> str:
        res = self._run(["logs", "--tail", str(lines), container], timeout_s=30.0, check=False)
        return "".join(part for part in (res.stdout, res.stderr) if part)

    def log_tail(self, container: str, *, lines: int = 100) -> str:
        """Read the tail of logs for a container belonging to this run."""
        info = self.inspect(container)
        self._assert_owned(info)
        return self._read_logs(info.container_id, lines=lines)

    def stop_and_remove(
        self,
        container: str,
        *,
        timeout_s: int = 10,
        log_lines: int = 100,
        ignore_missing: bool = False,
    ) -> ContainerStopResult | None:
        """Verify run ownership, stop the container, collect exit stats/logs, and remove it."""
        info = self._inspect_or_none(container)
        if info is None:
            if ignore_missing:
                return None
            raise ContainerError(f"Container not found: {container!r}")
        self._assert_owned(info)
        if info.running:
            self._run(["stop", "-t", str(timeout_s), info.container_id], timeout_s=float(timeout_s) + 30.0, check=False)
            info = self._inspect_or_none(info.container_id) or info
        tail = self._read_logs(info.container_id, lines=log_lines)
        self._run(["rm", "-f", info.container_id], timeout_s=30.0, check=False)
        return ContainerStopResult(
            exit_code=info.exit_code, oom_killed=info.oom_killed, restarts=info.restarts, log_tail=tail
        )

    def exec(
        self,
        container: str,
        command: Sequence[str],
        *,
        env: dict[str, str] | None = None,
        timeout_s: float = 60.0,
    ) -> ForegroundResult:
        """Execute `command` inside an owned running container."""
        if not command:
            raise ContainerError("exec() command must not be empty.")
        info = self.inspect(container)
        self._assert_owned(info)
        args: list[str] = ["exec"]
        for k, v in sorted((env or {}).items()):
            args.extend(["-e", f"{k}={v}"])
        args.append(info.container_id)
        args.extend(command)
        res = self._run(args, timeout_s=timeout_s, check=False)
        if res.timed_out:
            raise ContainerError(f"exec inside {info.name!r} timed out after {timeout_s}s")
        return ForegroundResult(exit_code=res.returncode, stdout=res.stdout, stderr=res.stderr)

    def ensure_network(self, name: str = "net") -> str:
        """Ensure an own-run bridge network exists with perfbench ownership labels."""
        net_name = self.container_name(name)
        insp = self._run(["network", "inspect", net_name], timeout_s=15.0, check=False)
        if insp.returncode != 0:
            args = ["network", "create"]
            for k, v in sorted({"perfbench": "true", "perfbench.run": self.run_id}.items()):
                args.extend(["--label", f"{k}={v}"])
            args.append(net_name)
            self._run(args, timeout_s=30.0, check=True)
        return net_name

    def remove_own_networks(self) -> list[str]:
        """Remove ONLY container networks carrying this run's ownership labels and prefix."""
        res = self._run(
            [
                "network",
                "ls",
                "-q",
                "--filter",
                "label=perfbench=true",
                "--filter",
                f"label=perfbench.run={self.run_id}",
            ],
            timeout_s=20.0,
            check=False,
        )
        if res.returncode != 0:
            return []
        prefix = f"perfbench-{self.run_id}-"
        removed: list[str] = []
        for line in res.stdout.splitlines():
            net_ref = line.strip()
            if not net_ref:
                continue
            insp = self._run(["network", "inspect", net_ref], timeout_s=15.0, check=False)
            if insp.returncode != 0:
                continue
            try:
                items = json.loads(insp.stdout)
                raw = items[0] if isinstance(items, list) and items else {}
            except (ValueError, TypeError):
                continue
            name = str(raw.get("Name") or raw.get("name") or "")
            labels = raw.get("Labels") or raw.get("labels") or {}
            if (
                name.startswith(prefix)
                and labels.get("perfbench") == "true"
                and labels.get("perfbench.run") == self.run_id
            ):
                rm_res = self._run(["network", "rm", name], timeout_s=20.0, check=False)
                if rm_res.returncode == 0:
                    removed.append(name)
        return removed

    def cleanup_run(self) -> list[str]:
        """Stop and remove ONLY containers (and, if unscoped, networks) for this run."""
        ps_args = [
            "ps",
            "-a",
            "-q",
            "--filter",
            "label=perfbench=true",
            "--filter",
            f"label=perfbench.run={self.run_id}",
        ]
        if self.role is not None:
            ps_args.extend(["--filter", f"label=perfbench.role={self.role}"])
        res = self._run(ps_args, timeout_s=30.0, check=False)
        removed: list[str] = []
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                cid = line.strip()
                if not cid:
                    continue
                info = self._inspect_or_none(cid)
                if info is None:
                    continue
                if not self._is_owned(info):
                    self._log.warning("Skipping container %r (%s): ownership check failed", info.name, cid)
                    continue
                self.stop_and_remove(info.container_id, timeout_s=5, ignore_missing=True)
                removed.append(info.name)
        if self.role is None:
            self.remove_own_networks()
        return removed
