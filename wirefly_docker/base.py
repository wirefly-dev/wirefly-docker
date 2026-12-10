"""What every Docker node shares: the Docker host it is wired to, its status, clear errors."""

from __future__ import annotations

import shlex
from typing import Any, ClassVar

import aiodocker
from aiodocker.containers import DockerContainer
from wirefly.node import Node

from .connection import DockerConnection, NotConnected, describe_error

NO_HOST = "connect a Docker host"


class DockerFailure(RuntimeError):
    """Docker refused or failed: the message says why, a Catch node can handle it."""


class DockerNode(Node):
    category: ClassVar[str] = "docker"
    uses = {"host": "docker"}  # noqa: RUF012 - class-level declaration, never mutated
    _conn: DockerConnection | None = None

    def _attach(self) -> DockerConnection | None:
        """The connection of the Docker host node wired to the service port; None (red status) when none is."""
        host = self.server("host")
        conn = getattr(host, "connection", None)
        if not isinstance(conn, DockerConnection):
            self.status("red", NO_HOST)
            return None
        self._conn = conn
        conn.status_listeners.add(self._on_conn_status)
        self._on_conn_status(conn.connected, "connected" if conn.connected else "connecting…")
        return conn

    def _on_conn_status(self, connected: bool, text: str) -> None:
        """The host's state, shown under the node. Nodes with a state of their own override it."""
        self.status("green" if connected else ("yellow" if "connecting" in text else "red"), text)

    def docker(self) -> aiodocker.Docker:
        if self._conn is None:
            raise DockerFailure(NO_HOST)
        try:
            return self._conn.client()
        except NotConnected as exc:
            raise DockerFailure("the Docker host is not connected") from exc

    async def container(self, name: str) -> DockerContainer:
        """The container named `name` (or with this id), as a clear error when there is none."""
        name = name.strip()
        if not name:
            raise DockerFailure("no container given (set Container, or msg.container)")
        docker = self.docker()
        try:
            return await docker.containers.get(name)
        except aiodocker.DockerError as exc:
            if exc.status == 404:
                raise DockerFailure(f"no container named {name!r}") from exc
            raise DockerFailure(describe_error(exc)) from exc

    async def on_stop(self) -> None:
        if self._conn is not None:
            self._conn.status_listeners.discard(self._on_conn_status)
            self._conn = None


def text_of(msg: dict[str, Any], key: str, default: str) -> str:
    """`msg[key]` when it is a non-empty text, else `default` (the node's setting)."""
    value = msg.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else default


def command_of(command: str, shell: bool, extra: str | None = None) -> list[str]:
    """The command as Docker takes it: split like a shell would, or given to `sh -c`; `extra` appended
    (quoted in a shell command, so it is one argument and never run as code)."""
    if shell:
        line = command if extra is None else f"{command} {shlex.quote(extra)}"
        return ["sh", "-c", line]
    args = shlex.split(command)
    if extra is not None:
        args.append(extra)
    return args


def payload_text(payload: Any) -> str:
    import json

    return payload if isinstance(payload, str) else json.dumps(payload)


async def failing(coro: Any) -> Any:
    """Await a Docker call, its error turned into a DockerFailure with a readable reason."""
    try:
        return await coro
    except aiodocker.DockerError as exc:
        raise DockerFailure(describe_error(exc)) from exc
