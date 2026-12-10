"""Shared fixtures: a Docker host node on the local Docker, nodes wired to it, throwaway busybox containers."""

from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import Callable
from typing import Any

import aiodocker
import pytest
from wirefly.testing import NodeHarness

IMAGE = "busybox:latest"
LABEL = "wirefly.test"


def docker_available() -> bool:
    if os.environ.get("WIREFLY_NO_DOCKER") == "1":
        return False

    async def probe() -> bool:
        try:
            async with aiodocker.Docker() as d:
                await asyncio.wait_for(d.version(), 5)
                return True
        except Exception:  # noqa: BLE001 — whatever fails, there is no usable Docker here
            return False

    return asyncio.run(probe())


DOCKER = docker_available()
needs_docker = pytest.mark.skipif(not DOCKER, reason="no local Docker (or WIREFLY_NO_DOCKER=1)")


async def until(check: Callable[[], Any], timeout: float = 10.0, step: float = 0.05) -> Any:
    """Wait until check() is truthy; its value, or AssertionError after `timeout` seconds."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        value = check()
        if value:
            return value
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"still false after {timeout} s")
        await asyncio.sleep(step)


@pytest.fixture(scope="session")
def run_id() -> str:
    return secrets.token_hex(3)


@pytest.fixture
async def docker():
    async with aiodocker.Docker() as d:
        try:
            await d.images.inspect(IMAGE)
        except aiodocker.DockerError:
            await d.images.pull(IMAGE)
        yield d


@pytest.fixture
async def boxes(docker, run_id):
    """boxes(name, cmd=..., start=True, labels=...) -> a busybox container, removed after the test."""
    made: list[aiodocker.containers.DockerContainer] = []

    async def make(
        suffix: str,
        cmd: list[str] | None = None,
        start: bool = True,
        labels: dict[str, str] | None = None,
        health: list[str] | None = None,
        tty: bool = False,
    ) -> str:
        name = f"wftest-{run_id}-{suffix}"
        config: dict[str, Any] = {
            "Image": IMAGE,
            "Cmd": cmd or ["sleep", "3600"],
            "Labels": {LABEL: run_id, **(labels or {})},
            "Tty": tty,
            "StopSignal": "SIGKILL",  # busybox sleep ignores SIGTERM as PID 1: no 10 s waits in tests
        }
        if health:
            config["Healthcheck"] = {"Test": health, "Interval": 200_000_000, "Retries": 1, "StartPeriod": 0}
        ctr = await docker.containers.create(config, name=name)
        made.append(ctr)
        if start:
            await ctr.start()
        return name

    yield make
    for ctr in made:
        try:
            await ctr.delete(force=True)
        except aiodocker.DockerError:
            pass


@pytest.fixture
async def host():
    """A started Docker host node on the local Docker, connected."""
    from docker_host import DockerHost

    h = NodeHarness(DockerHost, {}, node_id="host")
    await h.node.on_start()
    await until(lambda: h.node.connection.connected, 10)
    yield h
    await h.node.on_stop()


@pytest.fixture
async def wire(host):
    """wire(cls, config) -> a started harness of a Docker node wired to `host`."""
    started: list[NodeHarness] = []

    async def make(cls, config=None, node_id="n1"):
        h = NodeHarness(cls, config or {}, node_id=node_id)
        h.node.servers["host"] = host.node
        await h.node.on_start()
        started.append(h)
        return h

    yield make
    for h in started:
        await h.stop()
