"""Stdlib-only Markdown fallback renderer when the `markdown` package is absent."""

from __future__ import annotations

import html
import re
from collections.abc import Callable

_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*([^*\n]+?)\*(?!\*)")
_ITALIC_UNDER_RE = re.compile(r"(?<![A-Za-z0-9_])_([^_\n]+?)_(?![A-Za-z0-9_])")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_UL_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_OL_RE = re.compile(r"^(\s*)\d+\.\s+(.*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*(?::?-{3,}:?\s*\|?)?\s*$")


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def _render_inline(text: str, safe_href: Callable[[str], str | None]) -> str:
    """Render inline code, links, bold, and italics with full HTML escaping."""
    tokens: list[str] = []

    def _stash(html_frag: str) -> str:
        idx = len(tokens)
        tokens.append(html_frag)
        return f"\x00T{idx}\x00"

    def _repl_code(m: re.Match[str]) -> str:
        return _stash(f"<code>{_esc(m.group(1))}</code>")

    def _repl_link(m: re.Match[str]) -> str:
        label = _esc(m.group(1))
        href = safe_href(m.group(2))
        if href is None:
            return _stash(label)
        return _stash(f'<a href="{_esc(href)}" rel="noopener noreferrer">{label}</a>')

    work = _INLINE_CODE_RE.sub(_repl_code, text)
    work = _LINK_RE.sub(_repl_link, work)
    escaped = _esc(work)
    escaped = _BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    escaped = _ITALIC_STAR_RE.sub(r"<em>\1</em>", escaped)
    escaped = _ITALIC_UNDER_RE.sub(r"<em>\1</em>", escaped)

    for idx, frag in enumerate(tokens):
        escaped = escaped.replace(f"\x00T{idx}\x00", frag)
    return escaped


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_block_boundary(line: str, next_line: str | None) -> bool:
    s = line.strip()
    if not s:
        return True
    if s.startswith("```") or s.startswith(">"):
        return True
    if _HEADING_RE.match(line) or _UL_RE.match(line) or _OL_RE.match(line):
        return True
    if "|" in line and next_line is not None and _TABLE_SEP_RE.match(next_line):
        return True
    return False


def render_markdown_fallback(md_text: str, safe_href: Callable[[str], str | None]) -> str:
    """Render common Markdown blocks and inline syntax safely without third-party packages."""
    lines = md_text.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # Fenced code block
        if stripped.startswith("```"):
            lang = stripped[3:].strip()
            i += 1
            code_lines: list[str] = []
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            cls = f' class="language-{_esc(lang)}"' if lang else ""
            code_body = _esc("\n".join(code_lines))
            out.append(f"<pre><code{cls}>{code_body}</code></pre>")
            continue

        # Heading
        hm = _HEADING_RE.match(line)
        if hm:
            lvl = len(hm.group(1))
            inner = _render_inline(hm.group(2).strip(), safe_href)
            out.append(f"<h{lvl}>{inner}</h{lvl}>")
            i += 1
            continue

        # Block quote
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            inner = _render_inline(" ".join(q.strip() for q in q_lines if q.strip()), safe_href)
            out.append(f"<blockquote><p>{inner}</p></blockquote>")
            continue

        # Table (header + separator + body)
        if "|" in line and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
            headers = _split_table_row(line)
            i += 2
            body_rows: list[list[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                body_rows.append(_split_table_row(lines[i]))
                i += 1
            ths = "".join(f"<th>{_render_inline(h, safe_href)}</th>" for h in headers)
            trs = "".join(
                "<tr>"
                + "".join(
                    f"<td>{_render_inline(row[c] if c < len(row) else '', safe_href)}</td>"
                    for c in range(len(headers))
                )
                + "</tr>"
                for row in body_rows
            )
            out.append(f"<table><thead><tr>{ths}</tr></thead><tbody>{trs}</tbody></table>")
            continue

        # Lists (ul / ol)
        if _UL_RE.match(line) or _OL_RE.match(line):
            is_ol = bool(_OL_RE.match(line))
            tag = "ol" if is_ol else "ul"
            pat = _OL_RE if is_ol else _UL_RE
            items: list[str] = []
            while i < n:
                m = pat.match(lines[i])
                if not m:
                    break
                item_parts = [m.group(2).strip()]
                i += 1
                while i < n and lines[i].strip() and not _UL_RE.match(lines[i]) and not _OL_RE.match(lines[i]) and not _HEADING_RE.match(lines[i]) and not lines[i].strip().startswith(("```", ">")):
                    item_parts.append(lines[i].strip())
                    i += 1
                items.append(f"<li>{_render_inline(' '.join(item_parts), safe_href)}</li>")
            out.append(f"<{tag}>{''.join(items)}</{tag}>")
            continue

        # Paragraph
        para_lines = [stripped]
        i += 1
        while i < n:
            nxt = lines[i + 1] if i + 1 < n else None
            if _is_block_boundary(lines[i], nxt):
                break
            para_lines.append(lines[i].strip())
            i += 1
        out.append(f"<p>{_render_inline(' '.join(para_lines), safe_href)}</p>")

    return "\n".join(out)
