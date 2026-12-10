"""The shared connection: connects, follows events, reports its state, reconnects — with a fake daemon."""

from __future__ import annotations

import asyncio
import json

import aiodocker
import pytest
from conftest import needs_docker, until

from wirefly_docker import connection as connmod
from wirefly_docker.connection import DockerConnection, NotConnected


class FakeEvents:
    def __init__(self, daemon: FakeDaemon) -> None:
        self.daemon = daemon
        self.queue: asyncio.Queue = asyncio.Queue()
        self.filters = None

    def subscribe(self, create_task: bool = True):
        assert create_task is False
        return self.queue

    async def run(self, **params):
        self.filters = json.loads(params["filters"])
        self.daemon.events_running = self
        try:
            await self.daemon.stream_ended.wait()
        finally:
            self.daemon.events_running = None
        await self.queue.put(None)
        if self.daemon.stream_error:
            raise self.daemon.stream_error


class FakeDaemon:
    """What the next connections do: fail (an exception), or connect."""

    def __init__(self) -> None:
        self.failures: list[BaseException] = []
        self.made: list[FakeDocker] = []
        self.events_running: FakeEvents | None = None
        self.stream_ended = asyncio.Event()
        self.stream_error: BaseException | None = None
        self.urls: list[str | None] = []

    def __call__(self, url=None):
        self.urls.append(url)
        d = FakeDocker(self)
        self.made.append(d)
        return d

    def emit(self, raw) -> None:
        assert self.events_running is not None
        self.events_running.queue.put_nowait(raw)


class FakeDocker:
    def __init__(self, daemon: FakeDaemon) -> None:
        self.daemon = daemon
        self.events = FakeEvents(daemon)
        self.closed = False

    async def version(self):
        if self.daemon.failures:
            raise self.daemon.failures.pop(0)
        return {"Version": "27.3.1"}

    async def close(self):
        self.closed = True


def container_event(name: str, action: str = "start"):
    return {
        "Type": "container",
        "Action": action,
        "Actor": {"ID": f"{name}-id", "Attributes": {"name": name}},
        "timeNano": 1,
    }


@pytest.fixture
def daemon(monkeypatch):
    d = FakeDaemon()
    monkeypatch.setattr(connmod.aiodocker, "Docker", d)
    return d


@pytest.fixture
async def conn(daemon):
    c = DockerConnection("ssh://pi@box")
    c.retry = 0.05
    states: list[tuple[bool, str]] = []
    c.status_listeners.add(lambda ok, text: states.append((ok, text)))
    c.states = states  # type: ignore[attr-defined]
    yield c
    await c.close()


async def test_connects_and_says_so(conn, daemon) -> None:
    conn.start()
    await until(lambda: conn.connected)
    assert daemon.urls == ["ssh://pi@box"]
    assert conn.states == [(False, "connecting…"), (True, "connected · Docker 27.3.1")]
    assert conn.version == "27.3.1" and conn.client() is daemon.made[0]
    await until(lambda: daemon.events_running)
    assert daemon.events_running.filters == {"type": ["container"]}


async def test_local_is_the_default_socket(daemon) -> None:
    c = DockerConnection("")
    c.start()
    try:
        await until(lambda: c.connected)
        assert daemon.urls == [None]
    finally:
        await c.close()


async def test_failure_is_reported_then_retried(conn, daemon) -> None:
    daemon.failures = [FileNotFoundError(2, "no socket"), aiodocker.DockerError(500, "daemon sick")]
    conn.start()
    await until(lambda: conn.connected)
    texts = [t for _, t in conn.states]
    assert texts == [
        "connecting…",
        "disconnected: no Docker socket here (is Docker installed and running?)",
        "connecting…",
        "disconnected: daemon sick",
        "connecting…",
        "connected · Docker 27.3.1",
    ]
    assert all(d.closed for d in daemon.made[:2])  # a failed client is closed, never leaked


async def test_client_while_disconnected(conn, daemon) -> None:
    with pytest.raises(NotConnected):
        conn.client()
    daemon.failures = [ConnectionRefusedError("refused")] * 100
    conn.retry = 10
    conn.start()
    await until(lambda: len(conn.states) >= 2)
    with pytest.raises(NotConnected):
        conn.client()


async def test_events_reach_every_listener(conn, daemon) -> None:
    got_a, got_b = [], []
    conn.event_listeners.add(got_a.append)
    conn.event_listeners.add(got_b.append)
    conn.start()
    await until(lambda: daemon.events_running)
    daemon.emit(container_event("web"))
    daemon.emit({"Type": "image", "Action": "pull"})  # not a container: dropped
    daemon.emit(container_event("db", "die"))
    await until(lambda: len(got_a) == 2 and len(got_b) == 2)
    assert [(e["container"], e["action"]) for e in got_a] == [("web", "start"), ("db", "die")]


async def test_a_failing_listener_does_not_cut_the_others(conn, daemon) -> None:
    got = []

    def broken(_event):
        raise RuntimeError("bug")

    conn.event_listeners.add(broken)
    conn.event_listeners.add(got.append)
    conn.start()
    await until(lambda: daemon.events_running)
    daemon.emit(container_event("a"))
    daemon.emit(container_event("b"))
    await until(lambda: len(got) == 2)
    assert conn.connected


async def test_a_failing_status_listener_does_not_stop_the_connection(daemon) -> None:
    c = DockerConnection()
    c.status_listeners.add(lambda ok, text: 1 / 0)
    c.start()
    try:
        await until(lambda: c.connected)
    finally:
        await c.close()


async def test_stream_end_reconnects(conn, daemon) -> None:
    conn.start()
    await until(lambda: daemon.events_running)
    daemon.stream_error = OSError("connection reset")
    daemon.stream_ended.set()
    await until(lambda: any(t.startswith("disconnected: OSError: connection reset") for _, t in conn.states))
    daemon.stream_ended.clear()
    daemon.stream_error = None
    await until(lambda: len(daemon.made) == 2 and conn.connected)
    assert daemon.made[0].closed


async def test_stream_ending_quietly_is_a_disconnection_too(conn, daemon) -> None:
    conn.start()
    await until(lambda: daemon.events_running)
    daemon.stream_ended.set()
    await until(lambda: any("the event stream ended" in t for _, t in conn.states))


async def test_slow_daemon_times_out(conn, daemon, monkeypatch) -> None:
    monkeypatch.setattr(connmod, "CONNECT_TIMEOUT", 0.05)

    async def hang():
        await asyncio.sleep(10)

    monkeypatch.setattr(FakeDocker, "version", lambda self: hang())
    conn.start()
    await until(lambda: any(t == "disconnected: no answer (timeout)" for _, t in conn.states))


async def test_close_stops_everything(conn, daemon) -> None:
    conn.start()
    await until(lambda: daemon.events_running)
    await conn.close()
    assert not conn.connected and conn.docker is None and daemon.made[0].closed
    await until(lambda: daemon.events_running is None)  # the reader task was cancelled
    await conn.close()  # twice is fine


@needs_docker
async def test_real_local_docker() -> None:
    c = DockerConnection()
    c.start()
    try:
        await until(lambda: c.connected, 10)
        assert c.version and (await c.client().version())["Version"] == c.version
    finally:
        await c.close()
