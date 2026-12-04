"""State-machine tests for `sut` and `loadgen` agents on a FileBus with fakes."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import threading

import pytest

from helpers.agent.common import AgentServices
from helpers.agent.loadgen import LoadgenConfig, run_loadgen
from helpers.agent.sut import SutConfig, run_sut
from tests.agent.fakes import FakeClock, FakeRuntime, FileBus, make_fake_services, make_test_job


def _seed_bus(bus: FileBus, job: dict, epoch: int = 1, reason: str = "initial") -> None:
    bus.put_json("job.json", job)
    bus.put_json("control/epoch.json", {"epoch": epoch, "reason": reason, "at": "2026-12-04T00:00:00Z"})


def _run_pair(
    bus: FileBus,
    job: dict,
    epoch_doc: dict,
    tmp_path: Path,
    *,
    sut_rt: FakeRuntime,
    lg_rt: FakeRuntime,
    sut_svc: AgentServices | None = None,
    lg_svc: AgentServices | None = None,
    sut_cfg: SutConfig | None = None,
    lg_cfg: LoadgenConfig | None = None,
) -> tuple[int, int]:
    sut_work = tmp_path / "sut_work"
    lg_work = tmp_path / "lg_work"
    sut_work.mkdir(parents=True, exist_ok=True)
    lg_work.mkdir(parents=True, exist_ok=True)

    s_svc = sut_svc or make_fake_services(bus)
    l_svc = lg_svc or make_fake_services(bus)
    s_cfg = sut_cfg or SutConfig(idle_poll_s=0.01, running_poll_s=0.02, readiness_poll_s=0.005, heartbeat_s=0.05)
    l_cfg = lg_cfg or LoadgenConfig(
        poll_s=0.01,
        heartbeat_s=0.05,
        scrape_settle_s=0.01,
        ready_timeout_s=5.0,
        ack_timeout_s=5.0,
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_sut = pool.submit(
            run_sut,
            bus,
            job=job,
            epoch_doc=epoch_doc,
            work_dir=sut_work,
            bundle_root=tmp_path,
            runtime=sut_rt,
            services=s_svc,
            config=s_cfg,
        )
        f_lg = pool.submit(
            run_loadgen,
            bus,
            job=job,
            epoch_doc=epoch_doc,
            work_dir=lg_work,
            runtime=lg_rt,
            services=l_svc,
            config=l_cfg,
        )
        return f_sut.result(timeout=15), f_lg.result(timeout=15)


def test_full_unit_sequence_cmd_ack_order_and_unit_json_last(tmp_path: Path) -> None:
    ctx = tmp_path / "cand_ctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")

    bus = FileBus(tmp_path / "bus")
    job = make_test_job(ctx, trials=1, provider="local", candidates=["cand-a", "cand-b"])
    job["scenarios"][0]["idle_sample_s"] = 0.01
    job["scenarios"][0]["cooldown_s"] = 0.01
    _seed_bus(bus, job, epoch=1)

    sut_rt = FakeRuntime(job["run_id"])
    lg_rt = FakeRuntime(job["run_id"])
    sut_rc, lg_rc = _run_pair(bus, job, {"epoch": 1}, tmp_path, sut_rt=sut_rt, lg_rt=lg_rt)
    assert sut_rc == 0
    assert lg_rc == 0

    # Command and ack sequence: 000001 start, 000002 stop, 000003 start, 000004 stop, 000005 shutdown
    expected_verbs = [
        (1, "start", "cand-a", "t1-plaintext-cand-a"),
        (2, "stop", "cand-a", "t1-plaintext-cand-a"),
        (3, "start", "cand-b", "t1-plaintext-cand-b"),
        (4, "stop", "cand-b", "t1-plaintext-cand-b"),
        (5, "shutdown", None, None),
    ]
    for seq, verb, cand, uid in expected_verbs:
        cmd = bus.get_json(f"cmd/e1/{seq:06d}.json")
        ack = bus.get_json(f"ack/e1/{seq:06d}.json")
        assert cmd == {"seq": seq, "verb": verb, "candidate": cand, "unit_id": uid}
        assert ack is not None and ack["ok"] is True and ack["seq"] == seq

    # Fresh container per unit + cleanup
    assert len(sut_rt.started_containers) == 2
    assert len(sut_rt.stopped_containers) == 2
    assert sut_rt.cleanup_calls >= 1

    # unit.json written LAST after driver/* and host_raw.json
    for uid in ("t1-plaintext-cand-a", "t1-plaintext-cand-b"):
        idx_summary = bus.write_log.index(f"units/e1/{uid}/driver/summary.json")
        idx_intervals = bus.write_log.index(f"units/e1/{uid}/driver/intervals.jsonl")
        idx_host_raw = bus.write_log.index(f"units/e1/{uid}/host_raw.json")
        idx_unit = bus.write_log.index(f"units/e1/{uid}/unit.json")
        assert max(idx_summary, idx_intervals, idx_host_raw) < idx_unit

        unit_doc = bus.get_json(f"units/e1/{uid}/unit.json")
        assert unit_doc["status"] == "ok"
        assert unit_doc["conformance"]["ok"] is True
        assert unit_doc["response_sample"]["status"] == 200
        assert isinstance(unit_doc["idle_started_ts"], float)
        assert isinstance(unit_doc["idle_finished_ts"], float)
        assert unit_doc["idle_started_ts"] <= unit_doc["idle_finished_ts"]
        assert unit_doc["start"]["startup_ms"] >= 0
        assert unit_doc["stop"]["exit_code"] == 0

    # Hosts, heartbeats, ready, logs, trial marker, complete marker
    assert bus.exists("hosts/e1/sut.json")
    assert bus.exists("hosts/e1/loadgen.json")
    assert bus.exists("heartbeat/sut.json")
    assert bus.exists("heartbeat/loadgen.json")
    ready = bus.get_json("sut/ready-e1.json")
    assert set(ready["candidates"].keys()) == {"cand-a", "cand-b"}
    assert "node_exporter" in ready["ports"] and "cgroup_exporter" in ready["ports"]
    assert bus.exists("logs/sut-e1.log")
    assert bus.exists("logs/loadgen-e1.log")
    trial_doc = bus.get_json("trials/t1.json")
    assert trial_doc["units"] == ["t1-plaintext-cand-a", "t1-plaintext-cand-b"]
    assert bus.exists("status/complete.json")
    assert not bus.exists("status/failed.json")


def test_sut_does_only_one_5s_poll_and_no_subprocess_while_measuring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = tmp_path / "cand_ctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")

    bus = FileBus(tmp_path / "bus")
    job = make_test_job(ctx, trials=1, provider="local", candidates=["cand-a"])
    _seed_bus(bus, job, epoch=1)

    clock = FakeClock(real_sleep_s=0.001)
    sut_rt = FakeRuntime(job["run_id"])

    measuring = threading.Event()
    stop_measuring = threading.Event()
    sut_thread = threading.current_thread()
    reads_during_measure: list[str] = []
    writes_during_measure: list[str] = []
    sleeps_during_measure: list[float] = []

    orig_get = bus.get_bytes
    orig_put = bus.put_bytes

    def tracked_get(key: str) -> bytes | None:
        if threading.current_thread() is sut_thread and measuring.is_set() and not stop_measuring.is_set():
            reads_during_measure.append(key)
        return orig_get(key)

    def tracked_put(key: str, data: bytes, *, if_absent: bool = False) -> bool:
        res = orig_put(key, data, if_absent=if_absent)
        if key == "ack/e1/000001.json":
            measuring.set()
        elif threading.current_thread() is sut_thread and measuring.is_set() and not stop_measuring.is_set():
            writes_during_measure.append(key)
        return res

    bus.get_bytes = tracked_get  # type: ignore[method-assign]
    bus.put_bytes = tracked_put  # type: ignore[method-assign]

    def tracked_sleep(sec: float) -> None:
        if measuring.is_set() and not stop_measuring.is_set():
            sleeps_during_measure.append(sec)
        clock.sleep(sec)

    def forbid_subprocess(*args, **kwargs):
        raise AssertionError("Subprocess called while SUT candidate is running!")

    def driver_thread() -> None:
        bus.wait_json("sut/ready-e1.json", timeout_s=5.0, poll_s=0.005)
        bus.put_json("cmd/e1/000001.json", {"seq": 1, "verb": "start", "candidate": "cand-a", "unit_id": "t1-plaintext-cand-a"})
        bus.wait_json("ack/e1/000001.json", timeout_s=5.0, poll_s=0.005)
        monkeypatch.setattr(subprocess, "run", forbid_subprocess)
        # Let SUT perform ~3 running poll cycles (15 virtual seconds)
        while len(sleeps_during_measure) < 3:
            import time
            time.sleep(0.002)
        stop_measuring.set()
        bus.put_json("cmd/e1/000002.json", {"seq": 2, "verb": "stop", "candidate": "cand-a", "unit_id": "t1-plaintext-cand-a"})
        bus.wait_json("ack/e1/000002.json", timeout_s=5.0, poll_s=0.005)
        bus.put_json("cmd/e1/000003.json", {"seq": 3, "verb": "shutdown", "candidate": None, "unit_id": None})
        bus.wait_json("ack/e1/000003.json", timeout_s=5.0, poll_s=0.005)

    t = threading.Thread(target=driver_thread, daemon=True)
    t.start()
    rc = run_sut(
        bus,
        job=job,
        epoch_doc={"epoch": 1},
        work_dir=tmp_path / "sut_work",
        bundle_root=tmp_path,
        runtime=sut_rt,
        services=make_fake_services(bus),
        config=SutConfig(
            idle_poll_s=1.0,
            running_poll_s=5.0,
            readiness_poll_s=0.05,
            heartbeat_s=10.0,
            sleep_fn=tracked_sleep,
            monotonic_fn=clock.monotonic,
        ),
    )
    t.join(timeout=5.0)
    assert rc == 0
    assert len(sleeps_during_measure) >= 3
    assert all(s == 5.0 for s in sleeps_during_measure)
    assert all(k == "cmd/e1/000002.json" for k in reads_during_measure)
    # Only heartbeats (no log uploads, no extra bus writes) during measurement
    assert all(k == "heartbeat/sut.json" for k in writes_during_measure)


def test_epoch_recovery_keeps_finished_trials_and_discards_partial_trial(tmp_path: Path) -> None:
    ctx = tmp_path / "cand_ctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")

    bus = FileBus(tmp_path / "bus")
    job = make_test_job(ctx, trials=2, provider="local", candidates=["cand-a", "cand-b"])
    job["scenarios"][0]["idle_sample_s"] = 0.01
    job["scenarios"][0]["cooldown_s"] = 0.01

    # Simulate completed trial 1 and partial trial 2 from epoch 1 before machine loss
    bus.put_json("job.json", job)
    bus.put_json("trials/t1.json", {"trial": 1, "epoch": 1, "sut_instance_id": "lost-vm", "units": ["t1-plaintext-cand-a", "t1-plaintext-cand-b"]})
    bus.put_json("units/e1/t2-plaintext-cand-b/unit.json", {"unit_id": "t2-plaintext-cand-b", "epoch": 1, "status": "ok"})
    bus.put_json("control/epoch.json", {"epoch": 2, "reason": "preemption", "at": "2026-12-04T00:05:00Z"})

    sut_rt = FakeRuntime(job["run_id"])
    lg_rt = FakeRuntime(job["run_id"])
    sut_rc, lg_rc = _run_pair(bus, job, {"epoch": 2}, tmp_path, sut_rt=sut_rt, lg_rt=lg_rt)
    assert sut_rc == 0
    assert lg_rc == 0

    # Trial 1 MUST NOT be re-run; Trial 2 runs from its FIRST unit (rotated order: cand-b then cand-a)
    assert bus.get_json("cmd/e2/000001.json") == {"seq": 1, "verb": "start", "candidate": "cand-b", "unit_id": "t2-plaintext-cand-b"}
    assert bus.get_json("cmd/e2/000002.json") == {"seq": 2, "verb": "stop", "candidate": "cand-b", "unit_id": "t2-plaintext-cand-b"}
    assert bus.get_json("cmd/e2/000003.json") == {"seq": 3, "verb": "start", "candidate": "cand-a", "unit_id": "t2-plaintext-cand-a"}
    assert bus.get_json("cmd/e2/000004.json") == {"seq": 4, "verb": "stop", "candidate": "cand-a", "unit_id": "t2-plaintext-cand-a"}
    assert bus.get_json("cmd/e2/000005.json") == {"seq": 5, "verb": "shutdown", "candidate": None, "unit_id": None}

    assert not bus.exists("units/e2/t1-plaintext-cand-a/unit.json")
    assert bus.exists("units/e2/t2-plaintext-cand-b/unit.json")
    assert bus.exists("units/e2/t2-plaintext-cand-a/unit.json")
    # Partial e1 unit stays untouched under e1/
    assert bus.exists("units/e1/t2-plaintext-cand-b/unit.json")
    t1 = bus.get_json("trials/t1.json")
    t2 = bus.get_json("trials/t2.json")
    assert t1["epoch"] == 1
    assert t2["epoch"] == 2
    assert t2["units"] == ["t2-plaintext-cand-b", "t2-plaintext-cand-a"]


def test_failed_conformance_fails_run_and_stops_sut_cleanly(tmp_path: Path) -> None:
    ctx = tmp_path / "cand_ctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")

    bus = FileBus(tmp_path / "bus")
    job = make_test_job(ctx, trials=1, provider="local", candidates=["cand-a", "cand-b"])
    _seed_bus(bus, job, epoch=1)

    # /hello passes SUT readiness (status 200), but fails conformance body ("Wrong!" != "Hello, world!")
    sut_rt = FakeRuntime(job["run_id"], responses={"/hello": (200, "text/plain", b"Wrong!")})
    lg_rt = FakeRuntime(job["run_id"])
    sut_rc, lg_rc = _run_pair(bus, job, {"epoch": 1}, tmp_path, sut_rt=sut_rt, lg_rt=lg_rt)
    assert sut_rc == 0
    assert lg_rc == 1

    failed = bus.get_json("status/failed.json")
    assert failed is not None
    assert failed["role"] == "loadgen"
    assert failed["phase"] == "conformance"
    assert not bus.exists("status/complete.json")
    assert not bus.exists("units/e1/t1-plaintext-cand-a/unit.json")
    assert len(sut_rt.stopped_containers) == 1


def test_loadgen_bus_timeout_writes_failed_status(tmp_path: Path) -> None:
    ctx = tmp_path / "cand_ctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")

    bus = FileBus(tmp_path / "bus")
    job = make_test_job(ctx, trials=1, provider="local", candidates=["cand-a"])
    _seed_bus(bus, job, epoch=1)

    clock = FakeClock(real_sleep_s=0.0)
    lg_rc = run_loadgen(
        bus,
        job=job,
        epoch_doc={"epoch": 1},
        work_dir=tmp_path / "lg_work",
        runtime=FakeRuntime(job["run_id"]),
        services=make_fake_services(bus),
        config=LoadgenConfig(
            poll_s=1.0,
            heartbeat_s=10.0,
            ready_timeout_s=3.0,
            ack_timeout_s=3.0,
            sleep_fn=clock.sleep,
            monotonic_fn=clock.monotonic,
        ),
    )
    assert lg_rc == 1
    failed = bus.get_json("status/failed.json")
    assert failed is not None
    assert failed["role"] == "loadgen"
    assert "Timed out" in failed["error"]


def test_sut_readiness_timeout_and_crash_write_ack_and_failed(tmp_path: Path) -> None:
    ctx = tmp_path / "cand_ctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")

    bus = FileBus(tmp_path / "bus")
    job = make_test_job(ctx, trials=1, provider="local", candidates=["cand-a"])
    job["sut"]["readiness"]["timeout_s"] = 0.2
    _seed_bus(bus, job, epoch=1)

    sut_rt = FakeRuntime(job["run_id"], never_ready_candidates={"cand-a"})
    lg_rt = FakeRuntime(job["run_id"])
    sut_rc, lg_rc = _run_pair(bus, job, {"epoch": 1}, tmp_path, sut_rt=sut_rt, lg_rt=lg_rt)
    assert sut_rc == 1
    assert lg_rc == 1

    ack = bus.get_json("ack/e1/000001.json")
    assert ack is not None and ack["ok"] is False
    failed = bus.get_json("status/failed.json")
    assert failed is not None and failed["role"] == "sut"
    assert len(sut_rt.stopped_containers) == 1

    # Also verify early container crash fails fast
    bus2 = FileBus(tmp_path / "bus2")
    _seed_bus(bus2, job, epoch=1)
    sut_rt2 = FakeRuntime(job["run_id"], crash_candidates={"cand-a"})
    sut_rc2, lg_rc2 = _run_pair(bus2, job, {"epoch": 1}, tmp_path / "run2", sut_rt=sut_rt2, lg_rt=FakeRuntime(job["run_id"]))
    assert sut_rc2 == 1
    assert lg_rc2 == 1
    assert bus2.get_json("ack/e1/000001.json")["ok"] is False


def test_sut_run_timeout_and_epoch_superseded(tmp_path: Path) -> None:
    ctx = tmp_path / "cand_ctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")

    # 1. Run timeout on SUT
    bus = FileBus(tmp_path / "bus_to")
    job = make_test_job(ctx, trials=1, provider="local", candidates=["cand-a"])
    job["limits"]["run_timeout_s"] = 5.0
    _seed_bus(bus, job, epoch=1)
    clock = FakeClock(real_sleep_s=0.0)
    rc = run_sut(
        bus,
        job=job,
        epoch_doc={"epoch": 1},
        work_dir=tmp_path / "sut_to",
        bundle_root=tmp_path,
        runtime=FakeRuntime(job["run_id"]),
        services=make_fake_services(bus),
        config=SutConfig(idle_poll_s=2.0, sleep_fn=clock.sleep, monotonic_fn=clock.monotonic),
    )
    assert rc == 1
    assert bus.get_json("status/failed.json")["role"] == "sut"

    # 2. Epoch superseded while idle on SUT does NOT write status/failed.json
    bus2 = FileBus(tmp_path / "bus_ep")
    _seed_bus(bus2, job, epoch=1)
    clock2 = FakeClock(real_sleep_s=0.0)

    def advance_epoch_sleep(sec: float) -> None:
        clock2.sleep(sec)
        if not bus2.exists("cmd/e1/000001.json") and bus2.exists("sut/ready-e1.json"):
            bus2.put_json("control/epoch.json", {"epoch": 2, "reason": "preemption", "at": "2026-12-04T00:02:00Z"})

    rc2 = run_sut(
        bus2,
        job=job,
        epoch_doc={"epoch": 1},
        work_dir=tmp_path / "sut_ep",
        bundle_root=tmp_path,
        runtime=FakeRuntime(job["run_id"]),
        services=make_fake_services(bus2),
        config=SutConfig(idle_poll_s=1.0, sleep_fn=advance_epoch_sleep, monotonic_fn=clock2.monotonic),
    )
    assert rc2 == 0
    assert not bus2.exists("status/failed.json")


def test_cli_entrypoint_dependency_and_invalid_job(tmp_path: Path) -> None:
    from helpers.agent.__main__ import main
    from helpers.common.bus import open_bus

    assert main(["sut", "--bus", "invalid://bus-scheme"]) == 1

    bus = open_bus(f"file://{tmp_path / 'badbus'}")
    bus.put_json("job.json", ["not", "a", "dict"])
    bus.put_json("control/epoch.json", {"epoch": 1})
    assert main(["sut", "--bus", f"file://{tmp_path / 'badbus'}", "--work-dir", str(tmp_path / "ws")]) == 1
    assert main(["dependency", "--bus", f"file://{tmp_path / 'badbus'}", "--work-dir", str(tmp_path / "wd")]) == 1


def test_loadgen_conformance_tcp_timeout_names_firewall_rule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = tmp_path / "cand_ctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")

    bus = FileBus(tmp_path / "bus")
    job = make_test_job(ctx, trials=1, provider="local", candidates=["cand-a"])
    _seed_bus(bus, job, epoch=1)

    def raise_tcp_timeout(*args, **kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr("helpers.agent.conformance._send_http", raise_tcp_timeout)
    sut_rt = FakeRuntime(job["run_id"])
    lg_rt = FakeRuntime(job["run_id"])
    sut_rc, lg_rc = _run_pair(bus, job, {"epoch": 1}, tmp_path, sut_rt=sut_rt, lg_rt=lg_rt)
    assert sut_rc == 0
    assert lg_rc == 1
    failed = bus.get_json("status/failed.json")
    assert failed is not None and failed["phase"] == "conformance"
    assert "network path is blocked" in failed["error"]
    assert f"perfbench-{job['run_id']}-loadgen-to-sut" in failed["error"]


def test_background_heartbeat_keeps_beating_during_blocking_build(tmp_path: Path) -> None:
    import time
    from helpers.agent.containers import BuildResult

    ctx = tmp_path / "cand_ctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")

    bus = FileBus(tmp_path / "bus")
    job = make_test_job(ctx, trials=1, provider="local", candidates=["cand-a"])
    job["scenarios"][0]["idle_sample_s"] = 0.01
    job["scenarios"][0]["cooldown_s"] = 0.01
    _seed_bus(bus, job, epoch=1)

    build_beats: list[dict] = []
    orig_put = bus.put_bytes

    def capture_hb(key: str, data: bytes, *, if_absent: bool = False) -> bool:
        res = orig_put(key, data, if_absent=if_absent)
        if key == "heartbeat/sut.json":
            import json

            doc = json.loads(data.decode("utf-8"))
            if doc.get("phase") == "build":
                build_beats.append(doc)
        return res

    bus.put_bytes = capture_hb  # type: ignore[method-assign]

    class SlowBuildRuntime(FakeRuntime):
        def build(self, context_dir: Path, *, slug: str | None = None, name: str | None = None, **kw) -> BuildResult:
            time.sleep(0.28)
            return super().build(context_dir, slug=slug, name=name, **kw)

    sut_rt = SlowBuildRuntime(job["run_id"])
    lg_rt = FakeRuntime(job["run_id"])
    sut_rc, lg_rc = _run_pair(
        bus,
        job,
        {"epoch": 1},
        tmp_path,
        sut_rt=sut_rt,
        lg_rt=lg_rt,
        sut_cfg=SutConfig(idle_poll_s=0.01, running_poll_s=0.02, readiness_poll_s=0.005, heartbeat_s=0.04),
    )
    assert sut_rc == 0
    assert lg_rc == 0
    # 1 initial force beat on entering cand-a build + multiple background beats during 0.28s blocking build
    cand_beats = [b for b in build_beats if b.get("detail") == "cand-a"]
    assert len(cand_beats) >= 4
