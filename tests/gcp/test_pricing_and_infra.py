"""Tests for pricing snapshot/parser, Terraform security invariants, and bootstrap.sh."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from helpers.runner.gcp.pricing import (
    estimate_run_cost,
    find_latest_snapshot,
    load_pricing_snapshot,
    update_pricing_snapshot,
)
from helpers.runner.schema_utils import find_latest_pricing, lookup_hourly_price, pricing_has_machine

REPO_ROOT = Path(__file__).resolve().parents[2]
INFRA_DIR = REPO_ROOT / "helpers" / "infra"


def test_committed_pricing_snapshot_has_required_c4_rates_and_matches_core_schema() -> None:
    snap_path = find_latest_snapshot(repo_root=REPO_ROOT)
    assert snap_path is not None and snap_path.is_file()
    assert find_latest_pricing(REPO_ROOT) == snap_path

    snap = load_pricing_snapshot(snap_path)
    assert snap is not None
    assert snap.currency == "USD"
    assert snap.effective_date
    assert snap.captured_at.endswith("Z")
    assert len(snap.sources) >= 2
    assert all(u.startswith("https://cloud.google.com/") for u in snap.sources)

    raw = json.loads(snap_path.read_text(encoding="utf-8"))
    for mt in ("c4-standard-4", "c4-standard-16"):
        rates = snap.machine_rates("us-central1", mt)
        assert rates is not None
        assert rates["on_demand"] is not None and rates["on_demand"] > 0
        assert rates["spot"] is not None and 0 < rates["spot"] < rates["on_demand"]
        # Compatibility with core's schema_utils helpers
        assert pricing_has_machine(raw, mt, "us-central1")
        assert lookup_hourly_price(raw, mt, "on_demand", "us-central1") == rates["on_demand"]
        assert lookup_hourly_price(raw, mt, "spot", "us-central1") == rates["spot"]

    # Unknown machine type must return None + warning, never a guess (contract 14.4)
    cost, warnings = estimate_run_cost(
        snap,
        region="us-central1",
        machine_types={"sut": "unknown-machine-99"},
        duration_s=3600,
        provisioning="spot",
    )
    assert cost is None
    assert len(warnings) == 1
    assert "unknown-machine-99" in warnings[0]


def test_pricing_capture_offline_html_fixture(tmp_path: Path) -> None:
    gp_payload = [
        [
            [[["Machine type", "Virtual CPUs", "Memory", "Price (USD)"]]],
            [
                [["c4-standard-4", "4", "15 GB", "$0.19767 / 1 hour"]],
                [["c4-standard-16", "16", "60 GB", "$0.79068 / 1 hour"]],
            ],
            "Iowa (us-central1)",
        ]
    ]
    spot_payload = [
        [
            [[["Machine type", "Current Spot pricing"]]],
            [
                [["c4-standard-4", "$0.118315 / 1 hour"]],
                [["c4-standard-16", "$0.47326 / 1 hour"]],
            ],
            "Iowa (us-central1)",
        ]
    ]
    html_dir = tmp_path / "html"
    html_dir.mkdir()
    (html_dir / "general_purpose.html").write_text(
        f"<script>AF_initDataCallback({{key: 'ds:1', hash: '1', data:{json.dumps(gp_payload)}, sideChannel: {{}}}});</script>",
        encoding="utf-8",
    )
    (html_dir / "spot.html").write_text(
        f"<script>AF_initDataCallback({{key: 'ds:2', hash: '2', data:{json.dumps(spot_payload)}, sideChannel: {{}}}});</script>",
        encoding="utf-8",
    )

    out = update_pricing_snapshot(
        repo_root=tmp_path,
        html_dir=html_dir,
        effective_date="2026-12-04",
        captured_at="2026-12-04T00:00:00Z",
    )
    assert out == tmp_path / "helpers" / "infra" / "pricing" / "gcp-2026-12-04.json"
    snap = load_pricing_snapshot(out)
    assert snap is not None
    assert snap.hourly_rate("us-central1", "c4-standard-4", "on_demand") == 0.19767
    assert snap.hourly_rate("us-central1", "c4-standard-4", "spot") == 0.118315
    assert snap.hourly_rate("us-central1", "c4-standard-16", "on_demand") == 0.79068
    assert snap.hourly_rate("us-central1", "c4-standard-16", "spot") == 0.47326


def test_terraform_security_and_contract_invariants() -> None:
    tf_files = sorted(INFRA_DIR.glob("*/*.tf"))
    assert len(tf_files) >= 16

    all_tf = "\n".join(
        ln
        for p in tf_files
        for ln in p.read_text(encoding="utf-8").splitlines()
        if not ln.lstrip().startswith("#")
    )
    # No external IPs, no project-wide IAM, no SSH/IAP external ingress
    assert "access_config" not in all_tf
    assert "google_project_iam_" not in all_tf
    assert "35.235.240.0/20" not in all_tf
    assert "source_ranges" not in all_tf  # all ingress rules use VPC-internal source_tags only!

    # No default values for project_id or bucket_name in any variables.tf
    for var_file in sorted(INFRA_DIR.glob("*/variables.tf")):
        text = var_file.read_text(encoding="utf-8")
        for var_name in ("project_id", "bucket_name"):
            m = re.search(rf'variable\s+"{var_name}"\s*\{{(.*?)\n\}}', text, re.S)
            if m:
                assert not re.search(
                    r"^\s*default\s*=", m.group(1), re.M
                ), f"{var_file} must not set default for {var_name}"

    # Storage: least-privilege bucket IAM only, 2-day lifecycle, public access prevention, IAM wait
    storage_tf = (INFRA_DIR / "storage" / "main.tf").read_text(encoding="utf-8")
    assert "google_storage_bucket_iam_member" in storage_tf
    assert 'public_access_prevention    = "enforced"' in storage_tf
    assert "uniform_bucket_level_access = true" in storage_tf
    assert 'account_id   = "pb-${var.run_id}"' in storage_tf
    assert 'description  = "perfbench run ${var.run_id}' in storage_tf
    assert 'resource "time_sleep" "wait_iam_propagation"' in storage_tf
    storage_out_tf = (INFRA_DIR / "storage" / "outputs.tf").read_text(encoding="utf-8")
    assert "time_sleep.wait_iam_propagation" in storage_out_tf

    # Both roots: lock file committed (google + time), OS Login, Shielded VM, GVNIC, max_run_duration, DELETE
    for root_name in ("vm-pair", "vm-tier"):
        root_dir = INFRA_DIR / root_name
        lock_file = root_dir / ".terraform.lock.hcl"
        assert lock_file.is_file()
        lock_text = lock_file.read_text(encoding="utf-8")
        assert 'provider "registry.terraform.io/hashicorp/google"' in lock_text
        assert 'provider "registry.terraform.io/hashicorp/time"' in lock_text
        main_tf = (root_dir / "main.tf").read_text(encoding="utf-8")
        assert 'enable-oslogin         = "TRUE"' in main_tf
        assert 'nic_type   = "GVNIC"' in main_tf
        assert 'instance_termination_action = "DELETE"' in main_tf
        assert "max_run_duration" in main_tf
        assert "hyperdisk-balanced" in main_tf
        assert "devstorage.read_write" in main_tf

    # No workstation paths or real email identifiers in any tracked infra/gcp file
    bad_markers = (
        "/" + "usr/local/" + "google/home/",
        "@" + "google.com",
    )
    for path in list(INFRA_DIR.rglob("*")) + list((REPO_ROOT / "helpers" / "runner" / "gcp").rglob("*.py")):
        if path.is_dir() or ".terraform" in path.parts or "__pycache__" in path.parts:
            continue
        content = path.read_text(encoding="utf-8", errors="ignore")
        for marker in bad_markers:
            assert marker not in content, f"Identifier leaked in {path}"


def test_bootstrap_script_contract() -> None:
    script = INFRA_DIR / "bootstrap.sh"
    assert script.is_file()
    assert os.access(script, os.X_OK)
    text = script.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    assert 'export HOME="/root"' in text
    assert "metadata.google.internal" in text
    assert "python3 -m helpers.agent" in text
    # Must NOT execute gcloud or gsutil anywhere outside comments/usage heredoc
    in_usage = False
    code_lines: list[str] = []
    for ln in text.splitlines():
        stripped = ln.strip()
        if stripped.startswith("cat <<'EOF'"):
            in_usage = True
            continue
        if in_usage:
            if stripped == "EOF":
                in_usage = False
            continue
        if not stripped.startswith("#"):
            code_lines.append(ln)
    code_body = "\n".join(code_lines)
    assert "gcloud" not in code_body
    assert "gsutil" not in code_body

    res_n = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
    assert res_n.returncode == 0, res_n.stderr

    res_h = subprocess.run([str(script), "--help"], capture_output=True, text=True, check=False)
    assert res_h.returncode == 0
    assert "Usage:" in res_h.stdout


def test_terraform_fmt_check_when_installed() -> None:
    tf_bin = shutil.which("terraform")
    if not tf_bin:
        pytest.skip("terraform not installed")
    res = subprocess.run(
        [tf_bin, "fmt", "-check", "-recursive", str(INFRA_DIR)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"terraform fmt drift:\n{res.stdout}\n{res.stderr}"
