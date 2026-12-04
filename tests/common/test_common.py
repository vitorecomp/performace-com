"""Unit tests for helpers.common errors, ids, jsonio, log, and proc."""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from helpers.common import proc
from helpers.common.errors import (
    BenchError,
    BusError,
    BusTimeout,
    ManifestError,
    SubprocessError,
)
from helpers.common.ids import is_valid_name, run_id, unit_id, validate_name, validate_run_id
from helpers.common.jsonio import atomic_write_bytes, read_json, read_jsonl, write_json, write_jsonl
from helpers.common.log import get_logger, setup_logging


def test_errors_hierarchy_and_formatting() -> None:
    err = BenchError("bad config", hint="fix it")
    assert err.message == "bad config"
    assert err.hint == "fix it"
    assert str(err) == "bad config"
    assert err.format_lines() == ["error: bad config", "hint: fix it"]

    err2 = BenchError("plain")
    assert err2.format_lines() == ["error: plain"]

    timeout_err = BusTimeout("timed out")
    assert isinstance(timeout_err, BusError)
    assert isinstance(timeout_err, BenchError)
    assert ManifestError("bad").exit_code == 2


def test_ids_run_id_and_unit_id() -> None:
    tz_minus3 = timezone(timedelta(hours=-3))
    dt = datetime(2026, 12, 4, 0, 15, 0, tzinfo=tz_minus3)
    rid = run_id("ABCDEF1234567890", now=dt)
    assert rid == "20261204-031500-abcdef1"
    assert len(rid) == 23
    assert validate_run_id(rid) == rid

    uid = unit_id(1, "plaintext", "rust-actix")
    assert uid == "t1-plaintext-rust-actix"

    assert is_valid_name("rust-actix-2")
    assert not is_valid_name("Rust-Actix")
    assert not is_valid_name("a_b")
    assert not is_valid_name("-lead")
    assert not is_valid_name("a--b")

    with pytest.raises(BenchError):
        run_id("xyz1234")
    with pytest.raises(BenchError):
        unit_id(0, "plaintext", "rust-actix")
    with pytest.raises(BenchError):
        unit_id(True, "plaintext", "rust-actix")  # type: ignore[arg-type]
    with pytest.raises(BenchError):
        validate_name("BadName")


def test_jsonio_atomic_writes_and_jsonl(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "data.json"
    atomic_write_bytes(target, b'{"b":1,"a":2}\n')
    assert target.read_bytes() == b'{"b":1,"a":2}\n'
    assert not [p for p in target.parent.iterdir() if p.name.startswith("._perfbench_tmp_")]

    write_json(target, {"b": 1, "a": 2}, compact=True)
    assert target.read_text(encoding="utf-8") == '{"a":2,"b":1}\n'
    assert read_json(target) == {"a": 2, "b": 1}

    with pytest.raises(ValueError):
        write_json(target, {"x": float("nan")})

    jl = tmp_path / "rows.jsonl"
    write_jsonl(jl, [{"t": 1}, {"t": 2}])
    assert read_jsonl(jl) == [{"t": 1}, {"t": 2}]


def test_log_setup_and_file_levels(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log_path = tmp_path / "logs" / "run.log"
    logger = setup_logging(verbose=False, log_file=log_path, name="perfbench")
    try:
        child = get_logger("child")
        child.debug("hidden on stderr")
        child.info("visible on stderr")
        for h in logger.handlers:
            h.flush()

        stderr = capsys.readouterr().err
        assert "visible on stderr" in stderr
        assert "hidden on stderr" not in stderr

        file_text = log_path.read_text(encoding="utf-8")
        assert "hidden on stderr" in file_text
        assert "visible on stderr" in file_text
        assert "Z [DEBUG]" in file_text

        # Re-calling setup_logging replaces handlers cleanly instead of duplicating.
        logger2 = setup_logging(verbose=True, log_file=log_path, name="perfbench")
        assert len(logger2.handlers) == 2
    finally:
        for h in list(logger.handlers):
            logger.removeHandler(h)
            h.close()


def test_proc_run_capture_redaction_and_timeout(tmp_path: Path) -> None:
    log_file = tmp_path / "proc.log"
    res = proc.run(
        [sys.executable, "-c", "import sys; print('tok=SECRET123'); print('err', file=sys.stderr)"],
        timeout_s=10.0,
        log_file=log_file,
        redact=("SECRET123",),
    )
    assert res.returncode == 0
    assert "tok=***" in res.stdout
    assert "SECRET123" not in res.stdout
    assert "err" in res.stderr
    assert "SECRET123" not in log_file.read_text(encoding="utf-8")

    with pytest.raises(SubprocessError) as exc_info:
        proc.run(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            timeout_s=0.1,
            log_file=log_file,
        )
    assert exc_info.value.timed_out is True

    res_no_check = proc.run(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        timeout_s=0.1,
        check=False,
    )
    assert res_no_check.timed_out is True
    assert res_no_check.returncode == -1

    with pytest.raises(SubprocessError):
        proc.run([sys.executable, "-c", "import sys; sys.exit(3)"], timeout_s=5.0)
    with pytest.raises(SubprocessError):
        proc.run(["nonexistent-binary-perfbench-test"], timeout_s=5.0)
    assert "=== $ " in log_file.read_text(encoding="utf-8")


def test_proc_run_start_new_session() -> None:
    parent_sid = os.getsid(0)
    script = "import os; print(os.getpid(), os.getsid(0), os.getpgrp())"

    same = proc.run([sys.executable, "-c", script], timeout_s=10.0, start_new_session=False)
    _, same_sid, _ = (int(tok) for tok in same.stdout.strip().split())
    assert same_sid == parent_sid

    isolated = proc.run([sys.executable, "-c", script], timeout_s=10.0, start_new_session=True)
    iso_pid, iso_sid, iso_pgrp = (int(tok) for tok in isolated.stdout.strip().split())
    assert iso_sid != parent_sid
    assert iso_sid == iso_pid == iso_pgrp
