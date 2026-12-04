from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path

from helpers.reporting.site_builder import build_site

SITE_ROOT = Path(__file__).resolve().parent / "site_root"


def test_build_site_from_synthetic_root(tmp_path: Path) -> None:
    out = tmp_path / "_site"
    build_site(SITE_ROOT, out)

    assert (out / ".nojekyll").is_file()
    assert (out / "index.html").is_file()
    assert (out / "methodology.html").is_file()
    assert (out / "b" / "synthetic-http-bench" / "index.html").is_file()
    assert (out / "b" / "synthetic-db-queue" / "index.html").is_file()
    assert (out / "assets" / "logo.png").is_file()
    assert (out / "assets" / "style.css").is_file()
    assert (out / "assets" / "site.js").is_file()

    # Vendored ECharts integrity check
    vendor_dir = out / "assets" / "vendor"
    meta = json.loads((vendor_dir / "VENDOR.json").read_text(encoding="utf-8"))
    actual_sha = hashlib.sha256((vendor_dir / meta["file"]).read_bytes()).hexdigest()
    assert actual_sha == meta["sha256"]
    assert (vendor_dir / meta["license_file"]).is_file()

    # Data copied per run
    assert (out / "data" / "synthetic-http-bench" / "20261203-140000-3333333" / "summary.json").is_file()
    assert (out / "data" / "synthetic-http-bench" / "20261203-140000-3333333" / "timeseries.json").is_file()

    # Relative links only & no CDN references
    for html_file in out.rglob("*.html"):
        content = html_file.read_text(encoding="utf-8")
        assert "cdn.jsdelivr" not in content
        assert "unpkg.com" not in content
        assert "https://" not in content and "http://" not in content, html_file
        for attr_val in re.findall(r'(?:href|src)="([^"]+)"', content):
            assert not attr_val.startswith("/"), f"Non-relative URL {attr_val!r} in {html_file}"

    # Empty state benchmark page explicitly states no runs exist
    empty_html = (out / "b" / "synthetic-db-queue" / "index.html").read_text(encoding="utf-8")
    assert "No registered cloud runs exist yet" in empty_html


def test_site_escapes_untrusted_strings_and_excludes_local_runs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(SITE_ROOT, repo)

    # Inject XSS payloads into benchmark title, spec markdown, and latest run summary
    spec_path = repo / "specs" / "synthetic-http-bench.md"
    spec_path.write_text(
        spec_path.read_text(encoding="utf-8") + '\n\n<script>alert("xss-spec")</script>\n[bad](javascript:alert(1))\n',
        encoding="utf-8",
    )

    sum_path = repo / "benchmarks" / "synthetic-http-bench" / "results" / "20261203-140000-3333333" / "summary.json"
    summary = json.loads(sum_path.read_text(encoding="utf-8"))
    summary["benchmark"]["title"] = '<img src=x onerror="alert(1)">'
    sum_path.write_text(json.dumps(summary), encoding="utf-8")

    # Add a local run in results/index.json and results/ to ensure site_builder blocks it
    idx_path = repo / "results" / "index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    idx["benchmarks"][1]["title"] = '<script>alert("xss-idx")</script>'
    idx["benchmarks"][1]["runs"].insert(
        0,
        {
            "run_id": "20261204-999999-local00",
            "started_at": "2026-12-04T23:59:59Z",
            "path": "benchmarks/synthetic-http-bench/results/20261204-999999-local00",
            "environment": {"provider": "local", "sut_machine_type": "local", "loadgen_machine_type": "local"},
            "trials": 1,
            "valid": True,
            "warnings": 0,
            "headline": [],
        },
    )
    idx_path.write_text(json.dumps(idx), encoding="utf-8")

    local_run_dir = repo / "benchmarks" / "synthetic-http-bench" / "results" / "20261204-999999-local00"
    local_run_dir.mkdir(parents=True)
    local_sum = json.loads(sum_path.read_text(encoding="utf-8"))
    local_sum["run_id"] = "20261204-999999-local00"
    local_sum["environment"]["provider"] = "local"
    (local_run_dir / "summary.json").write_text(json.dumps(local_sum), encoding="utf-8")

    out = tmp_path / "_site"
    build_site(repo, out)

    catalog_html = (out / "index.html").read_text(encoding="utf-8")
    bench_html = (out / "b" / "synthetic-http-bench" / "index.html").read_text(encoding="utf-8")

    assert "<script>alert(" not in catalog_html
    assert "<script>alert(" not in bench_html
    assert "javascript:alert" not in bench_html
    assert '<img src=x onerror="alert(1)">' not in bench_html
    assert "20261204-999999-local00" not in catalog_html
    assert "20261204-999999-local00" not in bench_html
    assert not (out / "data" / "synthetic-http-bench" / "20261204-999999-local00").exists()


def test_build_site_does_not_write_into_root_without_index(tmp_path: Path) -> None:
    repo = tmp_path / "ro_repo"
    shutil.copytree(SITE_ROOT, repo)
    (repo / "results" / "index.json").unlink()
    before = sorted(str(p.relative_to(repo)) for p in repo.rglob("*"))

    out = tmp_path / "_site"
    build_site(repo, out)

    after = sorted(str(p.relative_to(repo)) for p in repo.rglob("*"))
    assert before == after
    assert not (repo / "results" / "index.json").exists()
    assert (out / "b" / "synthetic-http-bench" / "index.html").is_file()
    assert (out / "b" / "synthetic-db-queue" / "index.html").is_file()


def test_benchmark_page_drops_duplicate_spec_h1() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "_site"
        build_site(SITE_ROOT, out)
        bench_html = (out / "b" / "synthetic-http-bench" / "index.html").read_text(encoding="utf-8")
        assert len(re.findall(r"<h1>", bench_html)) == 1


def test_build_site_fallback_markdown_when_package_missing(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    import builtins
    import importlib
    import sys

    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "markdown":
            raise ImportError("No module named 'markdown'")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    sys.modules.pop("markdown", None)
    import helpers.reporting.site_builder as sb

    reloaded = importlib.reload(sb)
    try:
        assert reloaded.md_lib is None
        repo = tmp_path / "repo"
        shutil.copytree(SITE_ROOT, repo)
        (repo / "specs" / "synthetic-http-bench.md").write_text(
            "# Duplicate Title\n\n"
            "> Quote with `inline_code` and **bold** and *italic*.\n\n"
            "## Section\n\n"
            "- item one with `io_uring`\n- item two [ok](https://example.com) and [bad](javascript:alert(1))\n\n"
            "1. step one\n2. step two\n\n"
            "| Col A | Col B |\n|---|---:|\n| x | 42 |\n\n"
            "```bash\necho '<script>xss</script>'\n```\n\n"
            "<script>alert(2)</script>\n",
            encoding="utf-8",
        )
        out = tmp_path / "_site"
        reloaded.build_site(repo, out)

        err = capsys.readouterr().err
        notice_lines = [ln for ln in err.splitlines() if "built-in Markdown renderer" in ln]
        assert len(notice_lines) == 1

        bench_html = (out / "b" / "synthetic-http-bench" / "index.html").read_text(encoding="utf-8")
        assert len(re.findall(r"<h1>", bench_html)) == 1
        assert "Duplicate Title" not in bench_html
        assert "<blockquote>" in bench_html
        assert "<code>inline_code</code>" in bench_html
        assert "<strong>bold</strong>" in bench_html
        assert "<em>italic</em>" in bench_html
        assert "<code>io_uring</code>" in bench_html
        assert "<ul><li>" in bench_html
        assert "<ol><li>" in bench_html
        assert "<table><thead><tr><th>Col A</th>" in bench_html
        assert '<pre><code class="language-bash">' in bench_html
        assert 'href="https://example.com"' in bench_html
        assert "javascript:alert" not in bench_html
        assert "<script>alert(2)</script>" not in bench_html
        assert "&lt;script&gt;alert(2)&lt;/script&gt;" in bench_html
    finally:
        monkeypatch.undo()
        importlib.reload(sb)
