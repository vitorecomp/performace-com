"""Tests for the Provider protocol and record types."""

from __future__ import annotations

from pathlib import Path

from helpers.common.bus import FileBus
from helpers.runner.provider import (
    DestroyRequest,
    DestroyResult,
    HostInstance,
    LeftoverResource,
    PreflightRequest,
    PreflightResult,
    Provider,
    ProvisionRequest,
    ProvisionResult,
    SuperviseRequest,
    SuperviseResult,
)


class _DummyProvider:
    name = "dummy"

    def preflight(self, req: PreflightRequest) -> PreflightResult:
        return PreflightResult(ok=True, provider=self.name, machine_types={"sut": "local"})

    def provision(self, req: ProvisionRequest) -> ProvisionResult:
        return ProvisionResult(
            run_id=req.run_id,
            provider=self.name,
            bus_url=(req.work_dir / "bus").as_uri(),
            hosts={"sut": HostInstance(role="sut", name="sut-1", instance_id="id-1")},
        )

    def supervise(self, req: SuperviseRequest) -> SuperviseResult:
        return SuperviseResult(ok=True, status="complete", hosts=req.provision.hosts)

    def destroy(self, req: DestroyRequest) -> DestroyResult:
        return DestroyResult(ok=True, destroyed=("sut-1",), leftovers=(LeftoverResource("vm", "none"),))


def test_provider_protocol_records_roundtrip(tmp_path: Path) -> None:
    prov: Provider = _DummyProvider()
    pre = prov.preflight(PreflightRequest(repo_root=tmp_path, run_id="r1", job={}, work_dir=tmp_path))
    assert pre.ok
    res = prov.provision(ProvisionRequest(repo_root=tmp_path, run_id="r1", job={}, preflight=pre, work_dir=tmp_path))
    bus = FileBus(tmp_path / "bus")
    sup = prov.supervise(
        SuperviseRequest(
            repo_root=tmp_path, run_id="r1", job={}, bus=bus, preflight=pre, provision=res, work_dir=tmp_path
        )
    )
    assert sup.status == "complete"
    dest = prov.destroy(DestroyRequest(repo_root=tmp_path, run_id="r1", work_dir=tmp_path, provision=res))
    assert dest.ok
