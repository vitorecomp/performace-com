"""Subprocess runner enforcing finite timeouts and captured log output."""

from __future__ import annotations

import logging
import os
import shlex
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from helpers.common.errors import SubprocessError


@dataclass(frozen=True)
class CmdResult:
    """Captured result of a completed subprocess invocation."""

    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool = False


def _redact_text(text: str, redact: Sequence[str]) -> str:
    out = text
    for secret in redact:
        if secret:
            out = out.replace(secret, "***")
    return out


def _as_text(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def _append_run_log(
    log_file: Path | None,
    cmd_display: str,
    returncode: int,
    duration_s: float,
    stdout: str,
    stderr: str,
    *,
    timed_out: bool = False,
) -> None:
    if log_file is None:
        return
    log_file.parent.mkdir(parents=True, exist_ok=True)
    status = "TIMEOUT" if timed_out else f"exit={returncode}"
    lines = [
        f"=== $ {cmd_display} ({status}, {duration_s:.3f}s) ===",
    ]
    if stdout:
        lines.append("--- stdout ---")
        lines.append(stdout.rstrip("\n"))
    if stderr:
        lines.append("--- stderr ---")
        lines.append(stderr.rstrip("\n"))
    lines.append("")
    with log_file.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines))


def run(
    cmd: Sequence[str],
    *,
    timeout_s: float = 300.0,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    inherit_env: bool = True,
    check: bool = True,
    input_text: str | None = None,
    log: logging.Logger | None = None,
    log_file: Path | None = None,
    redact: Sequence[str] = (),
    start_new_session: bool = False,
) -> CmdResult:
    """Run cmd with a mandatory finite timeout and capture stdout/stderr."""
    args = tuple(str(part) for part in cmd)
    if not args:
        raise ValueError("cmd must not be empty")
    if isinstance(timeout_s, bool) or timeout_s is None or timeout_s <= 0:
        raise ValueError(f"timeout_s must be a positive number, got {timeout_s!r}")

    proc_env: dict[str, str] | None = None
    if env is not None:
        proc_env = {**os.environ, **env} if inherit_env else dict(env)

    cmd_display = _redact_text(shlex.join(args), redact)
    if log is not None:
        log.debug("exec: %s (timeout=%.1fs)", cmd_display, timeout_s)

    start = time.monotonic()
    try:
        completed = subprocess.run(
            args,
            cwd=str(cwd) if cwd is not None else None,
            env=proc_env,
            input=input_text,
            text=True,
            capture_output=True,
            timeout=timeout_s,
            errors="replace",
            start_new_session=start_new_session,
        )
    except subprocess.TimeoutExpired as exc:
        duration_s = time.monotonic() - start
        stdout = _redact_text(_as_text(exc.stdout), redact)
        stderr = _redact_text(_as_text(exc.stderr), redact)
        _append_run_log(
            log_file, cmd_display, -1, duration_s, stdout, stderr, timed_out=True
        )
        if log is not None:
            log.warning("timeout after %.2fs: %s", duration_s, cmd_display)
        if check:
            raise SubprocessError(
                f"Command timed out after {timeout_s:g}s: {cmd_display}",
                hint="Increase timeout or inspect the run log for where it hung.",
                returncode=-1,
                stdout=stdout,
                stderr=stderr,
                timed_out=True,
            ) from exc
        return CmdResult(
            args=args,
            returncode=-1,
            stdout=stdout,
            stderr=stderr,
            duration_s=duration_s,
            timed_out=True,
        )
    except OSError as exc:
        duration_s = time.monotonic() - start
        if log is not None:
            log.error("failed to start %s: %s", cmd_display, exc)
        raise SubprocessError(
            f"Failed to execute {args[0]!r}: {exc}",
            hint=f"Ensure {args[0]!r} is installed and available on PATH.",
        ) from exc

    duration_s = time.monotonic() - start
    stdout = _redact_text(completed.stdout or "", redact)
    stderr = _redact_text(completed.stderr or "", redact)
    _append_run_log(log_file, cmd_display, completed.returncode, duration_s, stdout, stderr)
    if log is not None:
        log.debug("done (exit=%d, %.3fs): %s", completed.returncode, duration_s, cmd_display)

    result = CmdResult(
        args=args,
        returncode=completed.returncode,
        stdout=stdout,
        stderr=stderr,
        duration_s=duration_s,
        timed_out=False,
    )
    if check and completed.returncode != 0:
        detail = (stderr.strip() or stdout.strip()).splitlines()
        tail = detail[-1] if detail else f"exit code {completed.returncode}"
        raise SubprocessError(
            f"Command failed ({completed.returncode}): {cmd_display}: {tail}",
            returncode=completed.returncode,
            stdout=stdout,
            stderr=stderr,
        )
    return result
