"""What Docker answers, turned into the plain values the nodes send: summaries, events, stats."""

from __future__ import annotations

import fnmatch
from datetime import UTC, datetime
from typing import Any

# container actions sent by "Docker events" in its default mode: the container's state changed
STATE_ACTIONS = frozenset(
    {
        "create",
        "start",
        "restart",
        "stop",
        "die",
        "kill",
        "pause",
        "unpause",
        "oom",
        "health_status",
        "destroy",
        "rename",
    }
)
# attributes of a container event that are not its labels
_NOT_LABELS = frozenset({"name", "image", "exitCode", "signal", "execID", "execDuration", "oldName"})


def short_id(value: Any) -> str:
    return str(value or "")[:12]


def iso_from_nanos(nanos: Any) -> str | None:
    try:
        return datetime.fromtimestamp(int(nanos) / 1e9, UTC).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def event_of(raw: Any) -> dict[str, Any] | None:
    """A container event from the daemon's stream, as nodes send it (None: not a container event)."""
    if not isinstance(raw, dict) or raw.get("Type") != "container":
        return None
    actor = raw.get("Actor") if isinstance(raw.get("Actor"), dict) else {}
    attrs = actor.get("Attributes") if isinstance(actor.get("Attributes"), dict) else {}
    full = str(raw.get("Action") or raw.get("status") or "")
    action, _, detail = full.partition(":")
    event: dict[str, Any] = {
        "action": action.strip(),
        "container": str(attrs.get("name") or ""),
        "id": short_id(actor.get("ID") or raw.get("id")),
        "image": str(attrs.get("image") or raw.get("from") or ""),
        "labels": {str(k): str(v) for k, v in attrs.items() if k not in _NOT_LABELS},
        "time": iso_from_nanos(raw.get("timeNano")),
    }
    if "exitCode" in attrs:
        try:
            event["exitCode"] = int(attrs["exitCode"])
        except (TypeError, ValueError):
            event["exitCode"] = None
    if event["action"] == "health_status":
        event["health"] = detail.strip() or None
    if "signal" in attrs:
        event["signal"] = str(attrs["signal"])
    return event


def label_matches(labels: dict[str, Any], wanted: str) -> bool:
    """`key` (any value) or `key=value`; empty: everything matches."""
    wanted = wanted.strip()
    if not wanted:
        return True
    key, sep, value = wanted.partition("=")
    key = key.strip()
    if key not in labels:
        return False
    return not sep or str(labels[key]) == value.strip()


def name_matches(name: str, pattern: str) -> bool:
    """A container name against a pattern with * and ? (empty: everything)."""
    pattern = pattern.strip()
    return not pattern or fnmatch.fnmatchcase(name, pattern)


def _ports(raw: Any) -> list[str]:
    out = []
    for p in raw if isinstance(raw, list) else []:
        if not isinstance(p, dict):
            continue
        inside = f"{p.get('PrivatePort')}/{p.get('Type', 'tcp')}"
        if p.get("PublicPort"):
            host = p.get("IP") or "0.0.0.0"
            out.append(f"{host}:{p['PublicPort']}->{inside}")
        else:
            out.append(inside)
    return sorted(set(out))


def summary_of_listed(c: dict[str, Any]) -> dict[str, Any]:
    """A container as `GET /containers/json` lists it."""
    names = c.get("Names") or []
    name = str(names[0]).lstrip("/") if names else short_id(c.get("Id"))
    health = c.get("Health") if isinstance(c.get("Health"), dict) else {}
    created = c.get("Created")
    return {
        "name": name,
        "id": short_id(c.get("Id")),
        "image": str(c.get("Image") or ""),
        "state": str(c.get("State") or ""),
        "status": str(c.get("Status") or ""),
        "health": (health.get("Status") or None) if health else _health_from_status(str(c.get("Status") or "")),
        "created": datetime.fromtimestamp(created, UTC).isoformat().replace("+00:00", "Z")
        if isinstance(created, int | float)
        else None,
        "ports": _ports(c.get("Ports")),
        "labels": dict(c.get("Labels") or {}),
    }


def _health_from_status(status: str) -> str | None:
    # older daemons give the health in the status text only: "Up 3 minutes (healthy)"
    for word in ("unhealthy", "healthy", "health: starting"):
        if f"({word})" in status:
            return "starting" if word == "health: starting" else word
    return None


def summary_of_inspected(c: dict[str, Any]) -> dict[str, Any]:
    """A container as `GET /containers/{id}/json` describes it (no environment: it may hold secrets)."""
    state = c.get("State") if isinstance(c.get("State"), dict) else {}
    config = c.get("Config") if isinstance(c.get("Config"), dict) else {}
    host = c.get("HostConfig") if isinstance(c.get("HostConfig"), dict) else {}
    health = state.get("Health") if isinstance(state.get("Health"), dict) else {}
    networks = (c.get("NetworkSettings") or {}).get("Networks") or {}
    policy = host.get("RestartPolicy") if isinstance(host.get("RestartPolicy"), dict) else {}
    ports = []
    for inside, bindings in ((c.get("NetworkSettings") or {}).get("Ports") or {}).items():
        for b in bindings or [None]:
            ports.append(f"{b.get('HostIp') or '0.0.0.0'}:{b.get('HostPort')}->{inside}" if b else inside)
    return {
        "name": str(c.get("Name") or "").lstrip("/"),
        "id": short_id(c.get("Id")),
        "image": str(config.get("Image") or ""),
        "state": str(state.get("Status") or ""),
        "running": bool(state.get("Running")),
        "health": health.get("Status") or None,
        "exitCode": state.get("ExitCode"),
        "startedAt": _real_time(state.get("StartedAt")),
        "finishedAt": _real_time(state.get("FinishedAt")),
        "restartCount": c.get("RestartCount", 0),
        "restartPolicy": policy.get("Name") or "no",
        "created": _real_time(c.get("Created")),
        "ports": sorted(set(ports)),
        "networks": {name: (n or {}).get("IPAddress") or None for name, n in networks.items()},
        "mounts": [
            {
                "source": m.get("Source") or m.get("Name"),
                "target": m.get("Destination"),
                "readOnly": not m.get("RW", True),
            }
            for m in c.get("Mounts") or []
            if isinstance(m, dict)
        ],
        "labels": dict(config.get("Labels") or {}),
    }


def _real_time(value: Any) -> str | None:
    # Docker writes "0001-01-01T00:00:00Z" for "never"
    if not isinstance(value, str) or not value or value.startswith("0001-01-01"):
        return None
    return value


def stats_of(raw: dict[str, Any]) -> dict[str, Any]:
    """One `GET /containers/{id}/stats?stream=false` sample: CPU %, memory, network, disk, processes."""
    cpu = raw.get("cpu_stats") or {}
    pre = raw.get("precpu_stats") or {}
    cpu_delta = ((cpu.get("cpu_usage") or {}).get("total_usage") or 0) - (
        (pre.get("cpu_usage") or {}).get("total_usage") or 0
    )
    system_delta = (cpu.get("system_cpu_usage") or 0) - (pre.get("system_cpu_usage") or 0)
    cpus = cpu.get("online_cpus") or len((cpu.get("cpu_usage") or {}).get("percpu_usage") or []) or 1
    cpu_percent = cpu_delta / system_delta * cpus * 100 if cpu_delta > 0 and system_delta > 0 else 0.0

    mem = raw.get("memory_stats") or {}
    usage = mem.get("usage") or 0
    details = mem.get("stats") or {}
    # what `docker stats` shows: the page cache is not counted (cgroup v2: inactive_file, v1: total_inactive_file)
    usage = max(0, usage - (details.get("inactive_file") or details.get("total_inactive_file") or 0))
    limit = mem.get("limit") or 0

    rx = tx = 0
    for net in (raw.get("networks") or {}).values():
        rx += (net or {}).get("rx_bytes") or 0
        tx += (net or {}).get("tx_bytes") or 0
    read = write = 0
    for entry in (raw.get("blkio_stats") or {}).get("io_service_bytes_recursive") or []:
        op = str((entry or {}).get("op", "")).lower()
        if op == "read":
            read += entry.get("value") or 0
        elif op == "write":
            write += entry.get("value") or 0

    return {
        "cpu": round(cpu_percent, 2),
        "memory": usage,
        "memoryLimit": limit,
        "memoryPercent": round(usage / limit * 100, 2) if limit else 0.0,
        "netRx": rx,
        "netTx": tx,
        "blockRead": read,
        "blockWrite": write,
        "pids": (raw.get("pids_stats") or {}).get("current") or 0,
    }
