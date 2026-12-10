"""What Docker answers, turned into what the nodes send: no Docker needed."""

from __future__ import annotations

import aiodocker
import pytest

from wirefly_docker.base import command_of, payload_text, text_of
from wirefly_docker.connection import check_url, describe_error
from wirefly_docker.model import (
    event_of,
    iso_from_nanos,
    label_matches,
    name_matches,
    stats_of,
    summary_of_inspected,
    summary_of_listed,
)
from wirefly_docker.ops import check_command, check_env, check_label, env_of, with_tag

RAW_DIE = {
    "Type": "container",
    "Action": "die",
    "Actor": {
        "ID": "0123456789abcdef0123",
        "Attributes": {"name": "web", "image": "nginx:1.27", "exitCode": "137", "com.example.role": "front"},
    },
    "scope": "local",
    "time": 1700000000,
    "timeNano": 1700000000123456789,
}


# ---------------------------------------------------------------------------------------------- events


def test_event_die() -> None:
    e = event_of(RAW_DIE)
    assert e == {
        "action": "die",
        "container": "web",
        "id": "0123456789ab",
        "image": "nginx:1.27",
        "labels": {"com.example.role": "front"},
        "time": "2023-11-14T22:13:20.123457Z",
        "exitCode": 137,
    }


def test_event_health_status_splits_its_detail() -> None:
    raw = {**RAW_DIE, "Action": "health_status: unhealthy", "Actor": {"ID": "x", "Attributes": {"name": "db"}}}
    e = event_of(raw)
    assert e["action"] == "health_status" and e["health"] == "unhealthy" and "exitCode" not in e


def test_event_exec_keeps_its_base_action() -> None:
    raw = {
        **RAW_DIE,
        "Action": "exec_start: sh -c ls",
        "Actor": {"ID": "x", "Attributes": {"name": "db", "execID": "e1"}},
    }
    e = event_of(raw)
    assert e["action"] == "exec_start" and e["labels"] == {}


def test_event_kill_has_its_signal() -> None:
    raw = {**RAW_DIE, "Action": "kill", "Actor": {"ID": "x", "Attributes": {"name": "db", "signal": "15"}}}
    assert event_of(raw)["signal"] == "15"


@pytest.mark.parametrize("raw", [None, "x", [], {"Type": "image", "Action": "pull"}, {"Type": "network"}])
def test_not_a_container_event(raw) -> None:
    assert event_of(raw) is None


def test_event_with_missing_parts() -> None:
    e = event_of({"Type": "container", "Action": "start", "Actor": "broken", "timeNano": "nope"})
    assert e == {"action": "start", "container": "", "id": "", "image": "", "labels": {}, "time": None}


def test_event_bad_exit_code() -> None:
    raw = {**RAW_DIE, "Actor": {"ID": "x", "Attributes": {"name": "a", "exitCode": "?"}}}
    assert event_of(raw)["exitCode"] is None


def test_iso_from_nanos() -> None:
    assert iso_from_nanos(0) == "1970-01-01T00:00:00Z"
    assert iso_from_nanos(None) is None and iso_from_nanos("x") is None


# ---------------------------------------------------------------------------------------------- filters


@pytest.mark.parametrize(
    ("labels", "wanted", "ok"),
    [
        ({}, "", True),
        ({"a": "1"}, "a", True),
        ({"a": "1"}, "a=1", True),
        ({"a": "1"}, " a = 1 ", True),
        ({"a": "1"}, "a=2", False),
        ({"a": "1"}, "b", False),
        ({"a": ""}, "a=", True),
        ({"a": "x=y"}, "a=x=y", True),
    ],
)
def test_label_matches(labels, wanted, ok) -> None:
    assert label_matches(labels, wanted) is ok


@pytest.mark.parametrize(
    ("name", "pattern", "ok"),
    [
        ("web", "", True),
        ("web", "web", True),
        ("web", "we", False),
        ("media-sonarr", "media-*", True),
        ("web1", "web?", True),
        ("Web", "web", False),
    ],
)
def test_name_matches(name, pattern, ok) -> None:
    assert name_matches(name, pattern) is ok


# ---------------------------------------------------------------------------------------------- summaries


def test_summary_of_listed() -> None:
    s = summary_of_listed(
        {
            "Id": "abcdef0123456789",
            "Names": ["/web"],
            "Image": "nginx",
            "State": "running",
            "Status": "Up 3 hours (healthy)",
            "Created": 1700000000,
            "Ports": [
                {"PrivatePort": 80, "PublicPort": 8080, "Type": "tcp", "IP": "0.0.0.0"},
                {"PrivatePort": 80, "PublicPort": 8080, "Type": "tcp", "IP": "::"},
                {"PrivatePort": 443, "Type": "tcp"},
            ],
            "Labels": {"a": "1"},
        }
    )
    assert s == {
        "name": "web",
        "id": "abcdef012345",
        "image": "nginx",
        "state": "running",
        "status": "Up 3 hours (healthy)",
        "health": "healthy",
        "created": "2023-11-14T22:13:20Z",
        "ports": ["0.0.0.0:8080->80/tcp", "443/tcp", ":::8080->80/tcp"],
        "labels": {"a": "1"},
    }


@pytest.mark.parametrize(
    ("status", "health"),
    [
        ("Up 1 second (health: starting)", "starting"),
        ("Up 2 hours (unhealthy)", "unhealthy"),
        ("Up 2 hours", None),
        ("Exited (0) 1 minute ago", None),
    ],
)
def test_listed_health_from_status_text(status, health) -> None:
    assert summary_of_listed({"Id": "x", "Names": ["/a"], "Status": status})["health"] == health


def test_listed_health_field_wins() -> None:
    s = summary_of_listed({"Id": "x", "Names": ["/a"], "Status": "Up", "Health": {"Status": "unhealthy"}})
    assert s["health"] == "unhealthy"


def test_listed_without_name_or_anything() -> None:
    s = summary_of_listed({"Id": "0123456789abcdef"})
    assert s["name"] == "0123456789ab" and s["ports"] == [] and s["labels"] == {} and s["created"] is None


INSPECTED = {
    "Id": "abcdef0123456789",
    "Name": "/db",
    "Created": "2024-05-01T10:00:00.5Z",
    "RestartCount": 2,
    "State": {
        "Status": "exited",
        "Running": False,
        "ExitCode": 1,
        "StartedAt": "2024-05-01T10:00:01Z",
        "FinishedAt": "0001-01-01T00:00:00Z",
        "Health": {"Status": "unhealthy"},
    },
    "Config": {"Image": "postgres:16", "Labels": {"x": "y"}, "Env": ["POSTGRES_PASSWORD=secret"]},
    "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
    "NetworkSettings": {
        "Networks": {"bridge": {"IPAddress": "172.17.0.2"}, "none": {"IPAddress": ""}},
        "Ports": {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "5432"}], "9000/tcp": None},
    },
    "Mounts": [
        {
            "Type": "volume",
            "Name": "pg",
            "Source": "/var/lib/docker/volumes/pg/_data",
            "Destination": "/var/lib/postgresql/data",
            "RW": True,
        },
        {"Type": "bind", "Source": "/etc/x", "Destination": "/x", "RW": False},
    ],
}


def test_summary_of_inspected() -> None:
    s = summary_of_inspected(INSPECTED)
    assert s == {
        "name": "db",
        "id": "abcdef012345",
        "image": "postgres:16",
        "state": "exited",
        "running": False,
        "health": "unhealthy",
        "exitCode": 1,
        "startedAt": "2024-05-01T10:00:01Z",
        "finishedAt": None,
        "restartCount": 2,
        "restartPolicy": "unless-stopped",
        "created": "2024-05-01T10:00:00.5Z",
        "ports": ["127.0.0.1:5432->5432/tcp", "9000/tcp"],
        "networks": {"bridge": "172.17.0.2", "none": None},
        "mounts": [
            {"source": "/var/lib/docker/volumes/pg/_data", "target": "/var/lib/postgresql/data", "readOnly": False},
            {"source": "/etc/x", "target": "/x", "readOnly": True},
        ],
        "labels": {"x": "y"},
    }


def test_inspected_never_holds_the_environment() -> None:
    assert "secret" not in repr(summary_of_inspected(INSPECTED))


def test_inspected_of_almost_nothing() -> None:
    s = summary_of_inspected({})
    assert s["name"] == "" and s["running"] is False and s["restartPolicy"] == "no" and s["mounts"] == []


# ---------------------------------------------------------------------------------------------- stats


def stats_sample(**over):
    raw = {
        "cpu_stats": {"cpu_usage": {"total_usage": 400_000_000}, "system_cpu_usage": 10_000_000_000, "online_cpus": 4},
        "precpu_stats": {"cpu_usage": {"total_usage": 200_000_000}, "system_cpu_usage": 9_000_000_000},
        "memory_stats": {"usage": 300 * 2**20, "limit": 1024 * 2**20, "stats": {"inactive_file": 100 * 2**20}},
        "networks": {"eth0": {"rx_bytes": 1000, "tx_bytes": 200}, "eth1": {"rx_bytes": 1, "tx_bytes": 2}},
        "blkio_stats": {
            "io_service_bytes_recursive": [
                {"op": "read", "value": 4096},
                {"op": "write", "value": 8192},
                {"op": "Read", "value": 1},
            ]
        },
        "pids_stats": {"current": 7},
    }
    raw.update(over)
    return raw


def test_stats_like_docker_stats() -> None:
    s = stats_of(stats_sample())
    assert s == {
        "cpu": 80.0,  # 0.2 s of 1 s of system time, on 4 CPUs
        "memory": 200 * 2**20,
        "memoryLimit": 1024 * 2**20,
        "memoryPercent": 19.53,
        "netRx": 1001,
        "netTx": 202,
        "blockRead": 4097,
        "blockWrite": 8192,
        "pids": 7,
    }


def test_stats_cgroup_v1_cache_and_percpu() -> None:
    s = stats_of(
        stats_sample(
            cpu_stats={"cpu_usage": {"total_usage": 300, "percpu_usage": [1, 2]}, "system_cpu_usage": 2000},
            precpu_stats={"cpu_usage": {"total_usage": 100}, "system_cpu_usage": 1000},
            memory_stats={"usage": 500, "limit": 1000, "stats": {"total_inactive_file": 100}},
        )
    )
    assert s["cpu"] == 40.0 and s["memory"] == 400 and s["memoryPercent"] == 40.0


def test_stats_first_sample_and_stopped_container() -> None:
    s = stats_of({"cpu_stats": {}, "precpu_stats": {}, "memory_stats": {}})
    assert s == {
        "cpu": 0.0,
        "memory": 0,
        "memoryLimit": 0,
        "memoryPercent": 0.0,
        "netRx": 0,
        "netTx": 0,
        "blockRead": 0,
        "blockWrite": 0,
        "pids": 0,
    }


def test_stats_never_negative() -> None:
    s = stats_of(stats_sample(memory_stats={"usage": 10, "limit": 100, "stats": {"inactive_file": 50}}))
    assert s["memory"] == 0


# ---------------------------------------------------------------------------------------------- settings


@pytest.mark.parametrize(
    "url",
    [
        "",
        "  ",
        "unix:///var/run/docker.sock",
        "ssh://pi@raspberrypi.local",
        "ssh://pi@host:2222",
        "npipe:////./pipe/docker_engine",
    ],
)
def test_good_urls(url) -> None:
    assert check_url(url) == url.strip()


@pytest.mark.parametrize("url", ["tcp://1.2.3.4:2375", "http://host", "host", "ssh://", "/var/run/docker.sock"])
def test_bad_urls(url) -> None:
    with pytest.raises(ValueError):
        check_url(url)


@pytest.mark.parametrize(
    ("image", "full"),
    [
        ("nginx", "nginx:latest"),
        ("nginx:1.27", "nginx:1.27"),
        ("ghcr.io/o/app", "ghcr.io/o/app:latest"),
        ("localhost:5000/app", "localhost:5000/app:latest"),
        ("localhost:5000/app:v2", "localhost:5000/app:v2"),
        ("alpine@sha256:abc", "alpine@sha256:abc"),
        (" busybox ", "busybox:latest"),
    ],
)
def test_with_tag(image, full) -> None:
    assert with_tag(image) == full


def test_command_of() -> None:
    assert command_of("ls -l '/my dir'", False) == ["ls", "-l", "/my dir"]
    assert command_of("echo", False, "a b") == ["echo", "a b"]
    assert command_of("echo $HOME | wc", True) == ["sh", "-c", "echo $HOME | wc"]
    assert command_of("echo", True, "; rm -rf /") == ["sh", "-c", "echo '; rm -rf /'"]


def test_payload_text_and_text_of() -> None:
    assert payload_text("x") == "x" and payload_text({"a": 1}) == '{"a": 1}' and payload_text(3) == "3"
    assert text_of({"c": " web "}, "c", "d") == "web"
    assert text_of({"c": ""}, "c", "d") == "d" and text_of({"c": 3}, "c", "d") == "d" and text_of({}, "c", "d") == "d"


def test_setting_checks() -> None:
    assert check_label(" a=b ") == "a=b" and check_label("") == ""
    with pytest.raises(ValueError):
        check_label("=b")
    assert check_command("ls 'a b'") == "ls 'a b'"
    with pytest.raises(ValueError):
        check_command("echo 'unclosed")
    assert check_env("A=1\n\nB=x=y\n") and env_of("A=1\n\n B=x=y \n") == ["A=1", "B=x=y"]
    with pytest.raises(ValueError):
        check_env("A=1\nnot a pair")


def test_describe_error() -> None:
    assert describe_error(aiodocker.DockerError(404, {"message": "No such container: x"})) == "No such container: x"
    assert describe_error(aiodocker.DockerError(409, "is not paused")) == "is not paused"
    assert describe_error(aiodocker.DockerError(500, {"message": ""})) == "error 500"
    assert describe_error(TimeoutError()) == "no answer (timeout)"
    assert "socket" in describe_error(FileNotFoundError(2, "x"))
    assert "docker group" in describe_error(PermissionError(13, "x"))
    assert describe_error(ConnectionError("boom")) == "ConnectionError: boom"
    assert describe_error(RuntimeError()) == "RuntimeError"
