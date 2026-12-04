"""Dockerfile base image pinning checker."""

from __future__ import annotations

import re
from pathlib import Path

_FROM_RE = re.compile(r"^\s*FROM\s+(.+?)\s*$", re.IGNORECASE)
_ARG_RE = re.compile(r"^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)(?:=(.*))?\s*$", re.IGNORECASE)
_DIGEST_PIN_RE = re.compile(r"^.+@sha256:[0-9a-f]{64}$")
_VAR_RE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")


def _logical_lines(raw_lines: list[str]) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    buf = ""
    start_ln = 1
    for idx, line in enumerate(raw_lines, start=1):
        stripped = line.rstrip()
        if not buf:
            start_ln = idx
        if stripped.endswith("\\") and not stripped.lstrip().startswith("#"):
            buf += stripped[:-1] + " "
        else:
            out.append((start_ln, buf + line))
            buf = ""
    if buf:
        out.append((start_ln, buf))
    return out


def check_dockerfile_base_images(dockerfile: Path) -> list[str]:
    """Return error strings for unpinned or `:latest` FROM lines in dockerfile."""
    errors: list[str] = []
    aliases: set[str] = set()
    arg_defaults: dict[str, str] = {}
    from_count = 0

    for lineno, line in _logical_lines(
        dockerfile.read_text(encoding="utf-8", errors="replace").splitlines()
    ):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        arg_m = _ARG_RE.match(stripped)
        if arg_m:
            name, default = arg_m.group(1), arg_m.group(2)
            if default is not None:
                arg_defaults[name] = default.strip().strip("\"'")
            continue

        from_m = _FROM_RE.match(stripped)
        if not from_m:
            continue
        from_count += 1
        tokens = from_m.group(1).split()
        idx = 0
        while idx < len(tokens) and tokens[idx].startswith("--"):
            idx += 1
        if idx >= len(tokens):
            errors.append(f"line {lineno}: missing base image in FROM")
            continue
        image_raw = _VAR_RE.sub(lambda m: arg_defaults.get(m.group(1), m.group(0)), tokens[idx])
        alias: str | None = None
        if idx + 2 < len(tokens) and tokens[idx + 1].lower() == "as":
            alias = tokens[idx + 2].lower()

        low = image_raw.lower()
        if low == "scratch" or low in aliases:
            if alias:
                aliases.add(alias)
            continue

        if "$" in image_raw:
            errors.append(f"line {lineno}: unresolved variable in base image {image_raw!r}")
        elif "@" in image_raw:
            name_part = image_raw.split("@", 1)[0]
            if not _DIGEST_PIN_RE.match(image_raw):
                errors.append(f"line {lineno}: digest pin in {image_raw!r} must use @sha256:<64 hex>")
            last_seg = name_part.rsplit("/", 1)[-1]
            if ":" in last_seg and last_seg.split(":", 1)[1].lower() == "latest":
                errors.append(f"line {lineno}: base image {image_raw!r} must not use ':latest'")
        else:
            last_seg = image_raw.rsplit("/", 1)[-1]
            if ":" not in last_seg:
                errors.append(f"line {lineno}: base image {image_raw!r} is missing a tag or digest")
            else:
                tag = last_seg.split(":", 1)[1]
                if not tag or tag.lower() == "latest":
                    errors.append(f"line {lineno}: base image {image_raw!r} must not use ':latest'")

        if alias:
            aliases.add(alias)

    if from_count == 0:
        errors.append("no FROM instruction found")
    return errors
