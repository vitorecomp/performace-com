"""Static GitHub Pages site builder using vendored Apache ECharts and Markdown."""

from __future__ import annotations

import argparse
import functools
import html
import json
import re
import shutil
import sys
from collections.abc import Mapping
from html.parser import HTMLParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

try:
    import markdown as md_lib
except ImportError:
    md_lib = None

from helpers.reporting._md_fallback import render_markdown_fallback
from helpers.reporting.charts_svg import DEFAULT_PALETTE
from helpers.reporting.derive import _is_registered_run, build_index
from helpers.reporting.markdown import _collect_all_warnings

CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'none';"
)

_SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")

_SAFE_MD_TAGS = {
    "h1", "h2", "h3", "h4", "h5", "h6",
    "p", "br", "hr", "blockquote", "pre", "code",
    "ul", "ol", "li", "dl", "dt", "dd",
    "strong", "em", "b", "i", "del", "s",
    "a", "table", "thead", "tbody", "tr", "th", "td",
}
_VOID_TAGS = {"br", "hr"}
_DROP_CONTENT_TAGS = {"script", "style", "iframe", "object", "embed", "svg"}


def esc(value: Any) -> str:
    """HTML-escape any dynamic value including quotes."""
    if value is None:
        return ""
    return html.escape(str(value), quote=True)


def safe_slug(slug: str) -> str:
    """Validate a benchmark or run identifier before using it in a filesystem path."""
    if not _SLUG_RE.match(slug) or ".." in slug:
        raise ValueError(f"Unsafe benchmark slug: {slug!r}")
    return slug


def safe_run_id(run_id: str) -> str:
    """Validate run_id before using it in a path."""
    if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$", run_id) or ".." in run_id:
        raise ValueError(f"Unsafe run_id: {run_id!r}")
    return run_id


def safe_color(color: Any, index: int) -> str:
    if isinstance(color, str) and _HEX_COLOR_RE.match(color.strip()):
        return color.strip()
    return DEFAULT_PALETTE[index % len(DEFAULT_PALETTE)]


def safe_href(url: Any) -> str | None:
    """Allow only http(s) URLs or safe relative paths."""
    if not isinstance(url, str):
        return None
    stripped = url.strip()
    if not stripped or "\\" in stripped or any(ord(ch) < 32 or ord(ch) == 127 for ch in stripped):
        return None
    lower = stripped.lower()
    if lower.startswith(("javascript:", "data:", "vbscript:", "//")):
        return None
    parsed = urlparse(stripped)
    if parsed.scheme:
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            return None
        return stripped
    if stripped.startswith("/") or ".." in parsed.path.split("/"):
        return None
    return stripped


def safe_json_for_html(data: Any) -> str:
    """Serialize JSON safely for embedding inside <script type='application/json'>."""
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


class _HtmlSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._parts: list[str] = []
        self._drop_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _DROP_CONTENT_TAGS:
            self._drop_depth += 1
            return
        if self._drop_depth > 0 or t not in _SAFE_MD_TAGS:
            return
        kept_attrs: list[str] = []
        for k, v in attrs:
            kl = k.lower()
            if kl.startswith("on") or kl == "style":
                continue
            if t == "a" and kl == "href" and v is not None:
                clean = safe_href(v)
                if clean is not None:
                    kept_attrs.append(f'href="{esc(clean)}" rel="noopener noreferrer"')
            elif t == "code" and kl == "class" and v is not None:
                kept_attrs.append(f'class="{esc(v)}"')
        attr_str = (" " + " ".join(kept_attrs)) if kept_attrs else ""
        self._parts.append(f"<{t}{attr_str}>")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _DROP_CONTENT_TAGS:
            if self._drop_depth > 0:
                self._drop_depth -= 1
            return
        if self._drop_depth > 0 or t not in _SAFE_MD_TAGS or t in _VOID_TAGS:
            return
        self._parts.append(f"</{t}>")

    def handle_data(self, data: str) -> None:
        if self._drop_depth == 0:
            self._parts.append(esc(data))

    def handle_entityref(self, name: str) -> None:
        if self._drop_depth == 0:
            self._parts.append(f"&{esc(name)};")

    def handle_charref(self, name: str) -> None:
        if self._drop_depth == 0:
            self._parts.append(f"&#{esc(name)};")

    def get_html(self) -> str:
        return "".join(self._parts)


def render_markdown_safe(
    md_text: str,
    *,
    fallback_notified: list[bool] | None = None,
) -> str:
    """Render Markdown via `markdown` (or stdlib fallback) and sanitize the HTML."""
    if md_lib is None:
        if fallback_notified is None or not fallback_notified[0]:
            print(
                "note: Python 'markdown' package is not installed; using built-in Markdown renderer.",
                file=sys.stderr,
            )
            if fallback_notified is not None:
                fallback_notified[0] = True
        return render_markdown_fallback(md_text, safe_href)

    raw_html = md_lib.markdown(
        md_text,
        extensions=["tables", "fenced_code", "sane_lists"],
        output_format="html",
    )
    sanitizer = _HtmlSanitizer()
    sanitizer.feed(raw_html)
    sanitizer.close()
    return sanitizer.get_html()


def _swatch_svg(color: str) -> str:
    return (
        '<svg class="swatch" viewBox="0 0 10 10" width="10" height="10" aria-hidden="true">'
        f'<rect width="10" height="10" rx="2" fill="{esc(color)}"/></svg>'
    )


def _fmt_num(val: Any, decimals: int = 0) -> str:
    if val is None or isinstance(val, bool):
        return "—"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "—"
    return f"{num:,.{decimals}f}"


def _render_shell(
    *,
    title: str,
    description: str,
    active_nav: str,
    root_prefix: str,
    body_html: str,
    extra_scripts: tuple[str, ...] = (),
) -> str:
    nav_items = (
        ("catalog", "Catalog", f"{root_prefix}/index.html"),
        ("methodology", "Methodology", f"{root_prefix}/methodology.html"),
    )
    nav_links = "\n          ".join(
        f'<a href="{esc(href)}" class="nav-link{" active" if nid == active_nav else ""}"'
        f'{" aria-current=\"page\"" if nid == active_nav else ""}>{esc(label)}</a>'
        for nid, label, href in nav_items
    )
    scripts_html = "\n  ".join(
        f'<script defer src="{esc(root_prefix)}/assets/{esc(s)}"></script>'
        for s in (*extra_scripts, "site.js")
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="description" content="{esc(description)}">
  <meta http-equiv="Content-Security-Policy" content="{esc(CSP_POLICY)}">
  <title>{esc(title)} — performace-com</title>
  <link rel="icon" type="image/png" href="{esc(root_prefix)}/assets/logo.png">
  <link rel="stylesheet" href="{esc(root_prefix)}/assets/style.css">
</head>
<body>
  <a href="#main-content" class="skip-link">Skip to main content</a>
  <header class="site-header">
    <div class="header-inner">
      <a href="{esc(root_prefix)}/index.html" class="brand-lockup">
        <img src="{esc(root_prefix)}/assets/logo.png" alt="" class="brand-logo" width="34" height="34">
        <span class="brand-name">performace-com</span>
      </a>
      <div class="header-controls">
        <nav aria-label="Primary navigation" class="site-nav">
          {nav_links}
        </nav>
        <button type="button" id="theme-toggle" class="theme-toggle" aria-pressed="false">Dark mode</button>
      </div>
    </div>
  </header>

  <main id="main-content" class="main-container">
    {body_html}
  </main>

  <footer class="site-footer">
    <div class="footer-inner">
      <span>Reproducible GCP systems benchmarks &middot; Apache-2.0</span>
      <span>Vendored Apache ECharts &middot; zero CDN requests, zero trackers</span>
    </div>
  </footer>

  {scripts_html}
</body>
</html>
"""


def _render_catalog_page(index_data: Mapping[str, Any]) -> str:
    benchmarks = [b for b in index_data.get("benchmarks", []) if isinstance(b, Mapping)]
    has_any_run = any(bool(b.get("runs")) for b in benchmarks)

    empty_notice = ""
    if not has_any_run:
        empty_notice = (
            '<aside class="banner banner-warn" role="status">'
            "<strong>No registered cloud benchmark runs exist yet.</strong> "
            "Local smoke runs verify the pipeline only and are never published here."
            "</aside>"
        )

    cards_html: list[str] = []
    for bm in benchmarks:
        slug = safe_slug(str(bm["slug"]))
        title = str(bm.get("title") or slug)
        summary_text = str(bm.get("summary") or bm.get("question") or "")
        tags = [str(t) for t in bm.get("tags") or []]
        cands = [c for c in bm.get("candidates") or [] if isinstance(c, Mapping)]
        cand_map = {str(c.get("name", "")): str(c.get("display_name") or c.get("name", "")) for c in cands}
        runs = [r for r in bm.get("runs") or [] if isinstance(r, Mapping)]

        cand_chips = " ".join(
            f'<span class="badge badge-neutral">{_swatch_svg(safe_color(c.get("color"), idx))} '
            f'{esc(c.get("display_name") or c.get("name"))}</span>'
            for idx, c in enumerate(cands)
        )
        tag_chips = " ".join(f'<span class="badge badge-accent">{esc(t)}</span>' for t in tags)

        if not runs:
            body_section = (
                '<div class="banner banner-empty m-0">'
                "<strong>No registered runs yet.</strong> "
                "Waiting for the first full cloud run."
                "</div>"
            )
            meta_strip = (
                '<div class="bm-meta-strip">'
                '<span class="badge badge-neutral">0 runs</span>'
                f'<a href="./b/{esc(slug)}/index.html">View benchmark &amp; spec &rarr;</a>'
                "</div>"
            )
        else:
            latest = runs[0]
            rid = str(latest.get("run_id", ""))
            env = latest.get("environment") if isinstance(latest.get("environment"), Mapping) else {}
            trials = int(latest.get("trials", 1) or 1)
            warn_cnt = int(latest.get("warnings", 0) or 0)
            valid = bool(latest.get("valid", True))
            headline_rows: list[str] = []
            for h in latest.get("headline") or []:
                if not isinstance(h, Mapping):
                    continue
                stitle = str(h.get("title") or h.get("scenario") or "")
                vals = h.get("values") if isinstance(h.get("values"), Mapping) else {}
                vals_text = " · ".join(
                    f"{cand_map.get(str(k), str(k))}: {_fmt_num(v, 0)} req/s"
                    for k, v in vals.items()
                )
                if h.get("conclusive") and h.get("leader"):
                    leader_lbl = cand_map.get(str(h["leader"]), str(h["leader"]))
                    margin_lbl = _fmt_num(h.get("margin_pct"), 1)
                    verdict_badge = f'<span class="badge badge-ok">{esc(leader_lbl)} +{esc(margin_lbl)}%</span>'
                else:
                    verdict_badge = '<span class="badge badge-warn">Inconclusive</span>'
                headline_rows.append(
                    '<div class="mini-scenario-row">'
                    f"<div><strong>{esc(stitle)}</strong> <span class=\"muted\">{esc(vals_text)}</span></div>"
                    f"<div>{verdict_badge}</div>"
                    "</div>"
                )
            body_section = f'<div class="mini-results">{"".join(headline_rows)}</div>'
            status_badges = [f'<span class="badge badge-neutral">{len(runs)} run(s)</span>']
            if not valid:
                status_badges.append('<span class="badge badge-danger">Invalid latest run</span>')
            elif warn_cnt > 0:
                status_badges.append(f'<span class="badge badge-warn">{warn_cnt} warning(s)</span>')
            trial_lbl = "1 trial" if trials == 1 else f"{trials} trials"
            meta_strip = (
                '<div class="bm-meta-strip">'
                + " ".join(status_badges)
                + f'<span class="mono">{esc(rid)}</span>'
                + f'<span>{esc(env.get("sut_machine_type", "—"))} · {esc(trial_lbl)}</span>'
                + f'<a href="./b/{esc(slug)}/index.html">Open charts &rarr;</a>'
                + "</div>"
            )

        search_blob = " ".join(
            [slug, title, summary_text, *tags, *(str(c.get("display_name") or c.get("name", "")) for c in cands)]
        )
        cards_html.append(
            f'<article class="card bm-card" data-search="{esc(search_blob)}">'
            '<div class="bm-card-head">'
            f'<h2 class="bm-card-title"><a href="./b/{esc(slug)}/index.html">{esc(title)}</a></h2>'
            f'<p class="muted m-0">{esc(summary_text)}</p>'
            f'<div class="tag-row">{cand_chips} {tag_chips}</div>'
            "</div>"
            f"{body_section}"
            f"{meta_strip}"
            "</article>"
        )

    if not cards_html:
        grid_html = '<div class="card"><p class="muted m-0">No benchmarks found in repository.</p></div>'
    else:
        grid_html = f'<div id="catalog-grid" class="catalog-grid">{"".join(cards_html)}</div>'

    body = (
        "<section>"
        "<h1>Benchmark Catalog</h1>"
        '<p class="lead">Reproducible cloud systems benchmarks on Google Cloud. '
        "Every headline result reports closed-loop throughput within the configured p99 latency and error SLO; "
        "a candidate is called faster only when the verdict is conclusive.</p>"
        f"{empty_notice}"
        '<div class="catalog-toolbar">'
        '<label for="catalog-search" class="skip-link">Filter benchmarks</label>'
        '<input id="catalog-search" class="search-input" type="search" '
        'placeholder="Filter by name, tag, or candidate..." aria-label="Filter benchmarks">'
        f'<span class="muted">{len(benchmarks)} benchmark(s)</span>'
        "</div>"
        f"{grid_html}"
        '<p id="catalog-no-match" class="muted hidden">No benchmarks match your filter.</p>'
        "</section>"
    )
    return _render_shell(
        title="Catalog",
        description="Reproducible GCP systems benchmarks catalog.",
        active_nav="catalog",
        root_prefix=".",
        body_html=body,
    )


def _render_parity_table(parity: list[Any], candidates: list[Mapping[str, Any]]) -> str:
    if not parity:
        return '<p class="muted m-0">No parity matrix recorded.</p>'
    cand_names = [str(c.get("name", "")) for c in candidates if c.get("name")]
    cand_labels = {str(c.get("name", "")): str(c.get("display_name") or c.get("name", "")) for c in candidates}
    headers = "".join(f"<th>{esc(cand_labels.get(n, n))}</th>" for n in cand_names)
    rows: list[str] = []
    for row in parity:
        if not isinstance(row, Mapping):
            continue
        aspect = str(row.get("aspect") or row.get("id") or "—")
        if "same" in row and row["same"] is not None:
            cells = "".join(f"<td>{esc(row['same'])}</td>" for _ in cand_names)
        else:
            vals = row.get("values") if isinstance(row.get("values"), Mapping) else {}
            cells = "".join(f"<td>{esc(vals.get(n, '—'))}</td>" for n in cand_names)
        rows.append(f"<tr><td><strong>{esc(aspect)}</strong></td>{cells}</tr>")
    return (
        '<div class="table-wrap"><table><thead><tr>'
        f"<th>Aspect</th>{headers}"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
    )


def _render_benchmark_page(
    bm_entry: Mapping[str, Any],
    run_summaries: list[Mapping[str, Any]],
    spec_html: str,
) -> tuple[str, tuple[str, ...]]:
    slug = safe_slug(str(bm_entry["slug"]))
    title = str(bm_entry.get("title") or slug)
    question = str(bm_entry.get("question") or bm_entry.get("summary") or "")
    tags = [str(t) for t in bm_entry.get("tags") or []]
    cands = [c for c in bm_entry.get("candidates") or [] if isinstance(c, Mapping)]
    tag_html = " ".join(f'<span class="badge badge-accent">{esc(t)}</span>' for t in tags)

    breadcrumb = (
        '<nav class="breadcrumb" aria-label="Breadcrumb">'
        '<a href="../../index.html">Catalog</a> / '
        f'<span class="mono">{esc(slug)}</span>'
        "</nav>"
    )

    if not run_summaries:
        cand_list = " ".join(
            f'<span class="badge badge-neutral">{_swatch_svg(safe_color(c.get("color"), idx))} '
            f'{esc(c.get("display_name") or c.get("name"))}</span>'
            for idx, c in enumerate(cands)
        )
        body = (
            f"{breadcrumb}"
            f"<h1>{esc(title)}</h1>"
            f'<p class="lead">{esc(question)}</p>'
            f'<div class="tag-row">{cand_list} {tag_html}</div>'
            '<div class="banner banner-warn mt-sm" role="status">'
            "<strong>No registered cloud runs exist yet for this benchmark.</strong> "
            "Local smoke runs verify functionality only and are never published."
            "</div>"
            '<section class="card">'
            "<h2>Specification</h2>"
            f'<div class="spec-body">{spec_html}</div>'
            "</section>"
        )
        return (
            _render_shell(
                title=title,
                description=question or title,
                active_nav="catalog",
                root_prefix="../..",
                body_html=body,
            ),
            (),
        )

    latest = run_summaries[0]
    run_options = "\n".join(
        f'<option value="{esc(s.get("run_id", ""))}">'
        f'{esc(s.get("run_id", ""))} · {esc(str(s.get("started_at", ""))[:10])} · '
        f'{esc((s.get("config") or {}).get("trials", 1))} trial(s)'
        f'{" · warnings" if _collect_all_warnings(s) else ""}'
        "</option>"
        for s in run_summaries
    )
    parity_html = _render_parity_table(list(latest.get("parity") or []), cands)

    context = {
        "slug": slug,
        "rootPrefix": "../..",
        "runs": [
            {
                "run_id": str(s.get("run_id", "")),
                "started_at": str(s.get("started_at", "")),
                "trials": int((s.get("config") or {}).get("trials", 1) or 1),
            }
            for s in run_summaries
        ],
        "initialSummary": latest,
    }

    body = (
        f"{breadcrumb}"
        f"<h1>{esc(title)}</h1>"
        f'<p class="lead">{esc(question)}</p>'
        f'<div class="tag-row mb-md">{tag_html}</div>'
        '<section class="card">'
        '<div class="toolbar-grid">'
        '<div class="control-group">'
        '<label for="run-picker">Registered Run</label>'
        f'<select id="run-picker" class="control-select">{run_options}</select>'
        "</div>"
        '<div class="control-group">'
        '<span class="control-label">Candidates</span>'
        '<div id="candidate-toggles" class="candidate-toggles"></div>'
        "</div>"
        "</div>"
        "</section>"
        '<div id="warnings-banner" class="banner hidden" role="status"></div>'
        '<section aria-label="Scenario verdicts">'
        '<div id="verdict-cards" class="verdict-grid"></div>'
        "</section>"
        '<section aria-label="Interactive time-series charts">'
        '<div id="scenario-tabs" class="scenario-tabs" role="tablist" aria-label="Scenarios"></div>'
        '<div class="charts-grid">'
        '<div class="card chart-card"><h3 class="chart-title">Throughput (RPS)</h3>'
        '<p class="chart-sub">Successful req/s over closed-loop ramp (synchronized crosshair)</p>'
        '<div id="chart-rps" class="chart-canvas"></div></div>'
        '<div class="card chart-card"><h3 class="chart-title">Latency (p99 &amp; p50)</h3>'
        '<p id="chart-latency-sub" class="chart-sub">Solid: p99 · Dashed: p50 · Red: SLO limit</p>'
        '<div id="chart-latency" class="chart-canvas"></div></div>'
        '<div class="card chart-card"><h3 class="chart-title">SUT Host CPU (%)</h3>'
        '<p class="chart-sub">Whole-host non-idle, non-iowait CPU utilization</p>'
        '<div id="chart-cpu" class="chart-canvas"></div></div>'
        '<div class="card chart-card"><h3 class="chart-title">SUT Working Set Memory (MB)</h3>'
        '<p class="chart-sub">Cgroup working set (1 MB = 1,000,000 bytes)</p>'
        '<div id="chart-memory" class="chart-canvas"></div></div>'
        "</div>"
        "</section>"
        '<section class="card">'
        "<h2>Stage Breakdown (Median Trial)</h2>"
        '<div id="stage-table-wrap"></div>'
        "</section>"
        '<section class="two-col-grid">'
        '<div class="card"><h2>Environment &amp; Cost</h2><div id="env-cost-panel"></div></div>'
        f'<div class="card"><h2>Parity Matrix</h2>{parity_html}</div>'
        "</section>"
        '<section class="card">'
        "<h2>Specification</h2>"
        f'<div class="spec-body">{spec_html}</div>'
        "</section>"
        f'<script id="bench-context" type="application/json">{safe_json_for_html(context)}</script>'
    )
    html_doc = _render_shell(
        title=title,
        description=question or title,
        active_nav="catalog",
        root_prefix="../..",
        body_html=body,
        extra_scripts=("vendor/echarts.min.js",),
    )
    return html_doc, ("vendor/echarts.min.js",)


def build_site(root: Path | str, out: Path | str) -> Path:
    """Build the complete static site into `out` from repository `root`."""
    repo_root = Path(root).resolve()
    out_dir = Path(out).resolve()

    # Read results/index.json if present, else compute in memory without writing to repo_root
    index_path = repo_root / "results" / "index.json"
    index_data: dict[str, Any] = (
        json.loads(index_path.read_text(encoding="utf-8"))
        if index_path.is_file()
        else build_index(repo_root)
    )

    # Filter out any non-registered runs defensively so local/smoke data never reaches the site
    clean_benchmarks: list[dict[str, Any]] = []
    summaries_by_slug: dict[str, list[dict[str, Any]]] = {}

    for bm in index_data.get("benchmarks", []):
        if not isinstance(bm, Mapping) or not bm.get("slug"):
            continue
        slug = safe_slug(str(bm["slug"]))
        valid_runs: list[dict[str, Any]] = []
        valid_summaries: list[dict[str, Any]] = []

        for run_entry in bm.get("runs") or []:
            if not isinstance(run_entry, Mapping) or not run_entry.get("run_id"):
                continue
            rid = safe_run_id(str(run_entry["run_id"]))
            run_dir = repo_root / "benchmarks" / slug / "results" / rid
            sum_path = run_dir / "summary.json"
            if not sum_path.is_file():
                continue
            summary = json.loads(sum_path.read_text(encoding="utf-8"))
            if not isinstance(summary, dict) or not _is_registered_run(summary):
                continue
            valid_runs.append(dict(run_entry))
            valid_summaries.append(summary)

        bm_copy = dict(bm)
        bm_copy["runs"] = valid_runs
        bm_copy["latest_run"] = valid_runs[0]["run_id"] if valid_runs else None
        clean_benchmarks.append(bm_copy)
        summaries_by_slug[slug] = valid_summaries

    clean_index = {"schema_version": 1, "benchmarks": clean_benchmarks}

    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")

    assets_src = Path(__file__).resolve().parent / "assets"
    assets_dst = out_dir / "assets"
    shutil.copytree(assets_src, assets_dst)

    logo_src = repo_root / "docs" / "images" / "repo-image.png"
    if not logo_src.is_file():
        logo_src = Path(__file__).resolve().parents[2] / "docs" / "images" / "repo-image.png"
    if logo_src.is_file():
        shutil.copy2(logo_src, assets_dst / "logo.png")

    fallback_notified = [False]

    # Write catalog page
    (out_dir / "index.html").write_text(_render_catalog_page(clean_index), encoding="utf-8")

    # Write methodology page
    meth_path = repo_root / "specs" / "METHODOLOGY.md"
    if meth_path.is_file():
        meth_html = render_markdown_safe(
            meth_path.read_text(encoding="utf-8"),
            fallback_notified=fallback_notified,
        )
    else:
        meth_html = "<p class=\"muted\"><code>specs/METHODOLOGY.md</code> is not available yet.</p>"
    meth_doc = _render_shell(
        title="Methodology",
        description="Benchmark methodology, closed-loop load model, KPIs, and verdict criteria.",
        active_nav="methodology",
        root_prefix=".",
        body_html=f'<article class="card spec-body">{meth_html}</article>',
    )
    (out_dir / "methodology.html").write_text(meth_doc, encoding="utf-8")

    # Write per-benchmark pages and copy registered run data
    for bm in clean_benchmarks:
        slug = safe_slug(str(bm["slug"]))
        spec_path = repo_root / "specs" / f"{slug}.md"
        if spec_path.is_file():
            spec_html = render_markdown_safe(
                spec_path.read_text(encoding="utf-8"),
                fallback_notified=fallback_notified,
            )
            spec_html = re.sub(r"^\s*<h1>.*?</h1>\s*", "", spec_html, count=1, flags=re.DOTALL)
        else:
            spec_html = "<p class=\"muted\">No specification document found.</p>"

        summaries = summaries_by_slug.get(slug, [])
        for summary in summaries:
            rid = safe_run_id(str(summary["run_id"]))
            src_dir = repo_root / "benchmarks" / slug / "results" / rid
            dst_dir = out_dir / "data" / slug / rid
            dst_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_dir / "summary.json", dst_dir / "summary.json")
            ts_src = src_dir / "timeseries.json"
            if ts_src.is_file():
                shutil.copy2(ts_src, dst_dir / "timeseries.json")

        bm_html, _ = _render_benchmark_page(bm, summaries, spec_html)
        bm_out = out_dir / "b" / slug / "index.html"
        bm_out.parent.mkdir(parents=True, exist_ok=True)
        bm_out.write_text(bm_html, encoding="utf-8")

    return out_dir


def serve_site(out_dir: Path, *, host: str = "127.0.0.1", port: int = 0) -> None:
    """Serve built site directory over HTTP on a free localhost port."""
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(out_dir))
    server = ThreadingHTTPServer((host, port), handler)
    actual_port = server.server_address[1]
    print(f"Serving {out_dir} at http://{host}:{actual_port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the static GitHub Pages benchmark site.")
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root")
    parser.add_argument("--out", type=Path, default=Path("_site"), help="Output directory")
    parser.add_argument("--serve", action="store_true", help="Serve the built site locally")
    parser.add_argument("--port", type=int, default=0, help="Port when --serve is set (0 = free port)")
    args = parser.parse_args(argv)
    out_dir = build_site(args.root, args.out)
    print(f"Built site at {out_dir}", file=sys.stderr)
    if args.serve:
        serve_site(out_dir, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
