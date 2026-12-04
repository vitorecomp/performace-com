"""Atomic file writes and deterministic JSON/JSONL serialization helpers."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from helpers.common.errors import BenchError


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write bytes to path via a same-directory temporary file and rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="._perfbench_tmp_", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """Atomically write UTF-8 text to path."""
    atomic_write_bytes(path, text.encode(encoding))


def dumps_json(
    obj: Any,
    *,
    indent: int | None = 2,
    sort_keys: bool = True,
    compact: bool = False,
) -> str:
    """Serialize obj deterministically to JSON, rejecting NaN/Infinity."""
    if compact:
        return json.dumps(
            obj,
            sort_keys=sort_keys,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    return json.dumps(
        obj,
        indent=indent,
        sort_keys=sort_keys,
        ensure_ascii=False,
        allow_nan=False,
    )


def write_json(
    path: Path,
    obj: Any,
    *,
    indent: int | None = 2,
    sort_keys: bool = True,
    compact: bool = False,
    atomic: bool = True,
) -> None:
    """Write obj as JSON to path."""
    text = dumps_json(obj, indent=indent, sort_keys=sort_keys, compact=compact) + "\n"
    if atomic:
        atomic_write_text(path, text)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def read_json(path: Path) -> Any:
    """Read and parse a JSON file, raising BenchError on I/O or decode failure."""
    try:
        raw = path.read_text(encoding="utf-8")
        return json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BenchError(f"Failed to read JSON file {path}: {exc}") from exc


def write_jsonl(path: Path, rows: Iterable[Any], *, atomic: bool = True) -> None:
    """Write an iterable of objects as deterministic JSON Lines."""
    lines = [dumps_json(row, compact=True) for row in rows]
    payload = ("\n".join(lines) + "\n") if lines else ""
    if atomic:
        atomic_write_text(path, payload)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload, encoding="utf-8")


def read_jsonl(path: Path) -> list[Any]:
    """Read a JSON Lines file, ignoring blank lines."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BenchError(f"Failed to read JSONL file {path}: {exc}") from exc
    items: list[Any] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            items.append(json.loads(stripped))
        except json.JSONDecodeError as exc:
            raise BenchError(f"Invalid JSON on line {lineno} of {path}: {exc}") from exc
    return items
