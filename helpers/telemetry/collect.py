"""Collect raw host and cgroup telemetry samples from Prometheus HTTP API."""

from __future__ import annotations

from collections import Counter, defaultdict
import json
import math
from typing import Any
from urllib.parse import urlencode
from urllib.request import urlopen

CPU_MODES: tuple[str, ...] = (
    "user",
    "system",
    "softirq",
    "irq",
    "iowait",
    "steal",
    "nice",
    "idle",
)
CONTAINER_CPU_MODES: tuple[str, ...] = ("total", "user", "system")
CONTAINER_MEM_KINDS: tuple[str, ...] = ("current", "anon", "working_set", "peak")


def _query_range_vector(
    prom_url: str,
    expr: str,
    end_ts: float,
    *,
    timeout_s: float = 15.0,
) -> list[dict[str, Any]]:
    params = urlencode({"query": expr, "time": f"{end_ts:.6f}"})
    url = f"{prom_url.rstrip('/')}/api/v1/query?{params}"
    with urlopen(url, timeout=timeout_s) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if payload.get("status") != "success":
        raise RuntimeError(f"Prometheus query failed for {expr!r}: {payload}")
    data = payload.get("data") or {}
    if data.get("resultType") not in ("matrix", None) and data.get("result"):
        raise RuntimeError(
            f"Expected matrix result for {expr!r}, got {data.get('resultType')!r}"
        )
    return list(data.get("result") or [])


def _iter_samples(
    series: dict[str, Any],
    start_ts: float,
    end_ts: float,
) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for raw_pair in series.get("values") or []:
        if len(raw_pair) != 2:
            continue
        ts = float(raw_pair[0])
        if ts < start_ts or ts > end_ts:
            continue
        try:
            val = float(raw_pair[1])
        except (TypeError, ValueError):
            continue
        if math.isnan(val) or math.isinf(val):
            continue
        out.append((ts, val))
    return out


def _collect_cpu_seconds(
    prom_url: str,
    job: str,
    window_s: int,
    start_ts: float,
    end_ts: float,
    *,
    timeout_s: float,
    read_ts_map: dict[float, float] | None = None,
) -> tuple[int, dict[str, list[float]]]:
    expr = f'node_cpu_seconds_total{{job="{job}"}}[{window_s}s]'
    result = _query_range_vector(prom_url, expr, end_ts, timeout_s=timeout_s)

    cpus: set[str] = set()
    by_ts: dict[float, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for item in result:
        metric = item.get("metric") or {}
        cpu = metric.get("cpu")
        mode = metric.get("mode")
        if cpu is not None:
            cpus.add(str(cpu))
        if mode not in CPU_MODES:
            continue
        for ts, val in _iter_samples(item, start_ts, end_ts):
            by_ts[ts][mode] += val

    sorted_ts = sorted(by_ts)
    cpu_seconds: dict[str, list[float]] = {"ts": sorted_ts}
    if read_ts_map:
        cpu_seconds["read_ts"] = [read_ts_map.get(ts, ts) for ts in sorted_ts]
    for mode in CPU_MODES:
        cpu_seconds[mode] = [by_ts[ts].get(mode, 0.0) for ts in sorted_ts]
    return len(cpus), cpu_seconds


def _collect_sum_by_ts(
    prom_url: str,
    expr: str,
    start_ts: float,
    end_ts: float,
    *,
    timeout_s: float,
) -> dict[float, float]:
    result = _query_range_vector(prom_url, expr, end_ts, timeout_s=timeout_s)
    by_ts: dict[float, float] = defaultdict(float)
    for item in result:
        for ts, val in _iter_samples(item, start_ts, end_ts):
            by_ts[ts] += val
    return dict(by_ts)


def _select_active_cgroup_window(
    prom_url: str,
    window_s: int,
    start_ts: float,
    end_ts: float,
    *,
    timeout_s: float,
) -> tuple[str | None, set[float] | None]:
    expr = f'perfbench_sut_up{{job="sut_cgroup"}}[{window_s}s]'
    result = _query_range_vector(prom_url, expr, end_ts, timeout_s=timeout_s)
    if not result:
        return None, None

    up_by_cand: dict[str, set[float]] = defaultdict(set)
    counts: Counter[str] = Counter()
    for item in result:
        cand = str((item.get("metric") or {}).get("candidate", ""))
        if not cand:
            continue
        for ts, val in _iter_samples(item, start_ts, end_ts):
            if val >= 0.5:
                up_by_cand[cand].add(ts)
                counts[cand] += 1

    if not counts:
        return None, set()
    active_cand = counts.most_common(1)[0][0]
    return active_cand, up_by_cand[active_cand]


def _filter_cgroup_item(
    item: dict[str, Any],
    active_cand: str | None,
    active_ts: set[float] | None,
    start_ts: float,
    end_ts: float,
) -> list[tuple[float, float]]:
    cand = str((item.get("metric") or {}).get("candidate", ""))
    if not cand:
        return []
    if active_cand is not None and cand != active_cand:
        return []
    samples = _iter_samples(item, start_ts, end_ts)
    if active_ts is not None:
        samples = [(ts, val) for ts, val in samples if ts in active_ts]
    return samples


def _collect_cgroup_metrics(
    prom_url: str,
    window_s: int,
    start_ts: float,
    end_ts: float,
    *,
    timeout_s: float,
) -> dict[str, Any]:
    active_cand, active_ts = _select_active_cgroup_window(
        prom_url, window_s, start_ts, end_ts, timeout_s=timeout_s
    )

    cpu_by_ts: dict[float, dict[str, float]] = defaultdict(dict)
    cpu_res = _query_range_vector(
        prom_url,
        f'perfbench_sut_cpu_usage_seconds_total{{job="sut_cgroup"}}[{window_s}s]',
        end_ts,
        timeout_s=timeout_s,
    )
    for item in cpu_res:
        mode = str((item.get("metric") or {}).get("mode", ""))
        if mode not in CONTAINER_CPU_MODES:
            continue
        for ts, val in _filter_cgroup_item(item, active_cand, active_ts, start_ts, end_ts):
            cpu_by_ts[ts][mode] = val

    cpu_ts = [
        ts
        for ts in sorted(cpu_by_ts)
        if all(mode in cpu_by_ts[ts] for mode in CONTAINER_CPU_MODES)
    ]
    container_cpu_seconds: dict[str, list[float]] = {"ts": cpu_ts}
    for mode in CONTAINER_CPU_MODES:
        container_cpu_seconds[mode] = [cpu_by_ts[ts][mode] for ts in cpu_ts]

    mem_by_ts: dict[float, dict[str, float]] = defaultdict(dict)
    mem_res = _query_range_vector(
        prom_url,
        f'perfbench_sut_memory_bytes{{job="sut_cgroup"}}[{window_s}s]',
        end_ts,
        timeout_s=timeout_s,
    )
    for item in mem_res:
        kind = str((item.get("metric") or {}).get("kind", ""))
        if kind not in CONTAINER_MEM_KINDS:
            continue
        for ts, val in _filter_cgroup_item(item, active_cand, active_ts, start_ts, end_ts):
            mem_by_ts[ts][kind] = val

    required_mem = ("current", "anon", "working_set")
    mem_ts = [
        ts
        for ts in sorted(mem_by_ts)
        if all(kind in mem_by_ts[ts] for kind in required_mem)
    ]
    container_memory_bytes: dict[str, list[float | None]] = {"ts": list(mem_ts)}
    for kind in CONTAINER_MEM_KINDS:
        container_memory_bytes[kind] = [mem_by_ts[ts].get(kind) for ts in mem_ts]

    pids_by_ts: dict[float, float] = {}
    pids_res = _query_range_vector(
        prom_url,
        f'perfbench_sut_pids{{job="sut_cgroup"}}[{window_s}s]',
        end_ts,
        timeout_s=timeout_s,
    )
    for item in pids_res:
        for ts, val in _filter_cgroup_item(item, active_cand, active_ts, start_ts, end_ts):
            pids_by_ts[ts] = val
    pids_ts = sorted(pids_by_ts)

    throt_by_ts: dict[float, float] = {}
    throt_res = _query_range_vector(
        prom_url,
        f'perfbench_sut_cpu_throttled_seconds_total{{job="sut_cgroup"}}[{window_s}s]',
        end_ts,
        timeout_s=timeout_s,
    )
    for item in throt_res:
        for ts, val in _filter_cgroup_item(item, active_cand, active_ts, start_ts, end_ts):
            throt_by_ts[ts] = val
    throt_ts = sorted(throt_by_ts)

    cg_read_ts_map: dict[float, float] = {}
    cg_rt_res = _query_range_vector(
        prom_url,
        f'perfbench_sut_read_time_seconds{{job="sut_cgroup"}}[{window_s}s]',
        end_ts,
        timeout_s=timeout_s,
    )
    for item in cg_rt_res:
        for ts, val in _filter_cgroup_item(item, active_cand, active_ts, start_ts, end_ts):
            cg_read_ts_map[ts] = val

    if cg_read_ts_map:
        container_cpu_seconds["read_ts"] = [cg_read_ts_map.get(ts, ts) for ts in cpu_ts]
    container_throttled: dict[str, list[float]] = {
        "ts": throt_ts,
        "value": [throt_by_ts[ts] for ts in throt_ts],
    }
    if cg_read_ts_map:
        container_throttled["read_ts"] = [cg_read_ts_map.get(ts, ts) for ts in throt_ts]

    return {
        "container_cpu_seconds": container_cpu_seconds,
        "container_memory_bytes": container_memory_bytes,
        "container_pids": {"ts": pids_ts, "value": [pids_by_ts[ts] for ts in pids_ts]},
        "container_throttled_seconds": container_throttled,
    }


def _collect_node_read_times(
    prom_url: str,
    job: str,
    window_s: int,
    start_ts: float,
    end_ts: float,
    *,
    timeout_s: float,
) -> dict[float, float]:
    result = _query_range_vector(
        prom_url,
        f'node_time_seconds{{job="{job}"}}[{window_s}s]',
        end_ts,
        timeout_s=timeout_s,
    )
    by_ts: dict[float, float] = {}
    for item in result:
        for ts, val in _iter_samples(item, start_ts, end_ts):
            by_ts[ts] = val
    return by_ts


def collect_host_samples(
    prom_url: str,
    start_ts: float,
    end_ts: float,
    *,
    scrape_interval_s: int = 2,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Fetch raw Prometheus samples with their own timestamps (no PromQL rate())."""
    if end_ts < start_ts:
        raise ValueError(f"end_ts ({end_ts}) must be >= start_ts ({start_ts})")

    window_s = max(1, math.ceil(end_ts - start_ts) + 2)

    sut_read_ts = _collect_node_read_times(
        prom_url, "sut_node", window_s, start_ts, end_ts, timeout_s=timeout_s
    )
    lg_read_ts = _collect_node_read_times(
        prom_url, "loadgen_node", window_s, start_ts, end_ts, timeout_s=timeout_s
    )

    sut_vcpus, sut_cpu = _collect_cpu_seconds(
        prom_url,
        "sut_node",
        window_s,
        start_ts,
        end_ts,
        timeout_s=timeout_s,
        read_ts_map=sut_read_ts,
    )
    loadgen_vcpus, loadgen_cpu = _collect_cpu_seconds(
        prom_url,
        "loadgen_node",
        window_s,
        start_ts,
        end_ts,
        timeout_s=timeout_s,
        read_ts_map=lg_read_ts,
    )

    rx_by_ts = _collect_sum_by_ts(
        prom_url,
        f'node_network_receive_bytes_total{{job="sut_node",device!="lo"}}[{window_s}s]',
        start_ts,
        end_ts,
        timeout_s=timeout_s,
    )
    tx_by_ts = _collect_sum_by_ts(
        prom_url,
        f'node_network_transmit_bytes_total{{job="sut_node",device!="lo"}}[{window_s}s]',
        start_ts,
        end_ts,
        timeout_s=timeout_s,
    )
    net_ts = sorted(set(rx_by_ts) & set(tx_by_ts))

    retrans_by_ts = _collect_sum_by_ts(
        prom_url,
        f'node_netstat_Tcp_RetransSegs{{job="sut_node"}}[{window_s}s]',
        start_ts,
        end_ts,
        timeout_s=timeout_s,
    )
    retrans_ts = sorted(retrans_by_ts)

    cgroup_metrics = _collect_cgroup_metrics(
        prom_url, window_s, start_ts, end_ts, timeout_s=timeout_s
    )

    net_bytes: dict[str, list[float]] = {
        "ts": net_ts,
        "rx": [rx_by_ts[ts] for ts in net_ts],
        "tx": [tx_by_ts[ts] for ts in net_ts],
    }
    if sut_read_ts:
        net_bytes["read_ts"] = [sut_read_ts.get(ts, ts) for ts in net_ts]

    retrans_dict: dict[str, list[float]] = {
        "ts": retrans_ts,
        "value": [retrans_by_ts[ts] for ts in retrans_ts],
    }
    if sut_read_ts:
        retrans_dict["read_ts"] = [sut_read_ts.get(ts, ts) for ts in retrans_ts]

    return {
        "schema_version": 1,
        "start_ts": float(start_ts),
        "end_ts": float(end_ts),
        "scrape_interval_s": int(scrape_interval_s),
        "sut": {
            "vcpus": sut_vcpus,
            "cpu_seconds": sut_cpu,
            **cgroup_metrics,
            "net_bytes": net_bytes,
            "tcp_retrans_segs": retrans_dict,
        },
        "loadgen": {
            "vcpus": loadgen_vcpus,
            "cpu_seconds": loadgen_cpu,
        },
    }
