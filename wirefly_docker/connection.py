"""One connection to a Docker daemon, shared by every node wired to a Docker host node.

It connects (the local socket, or `ssh://user@host` through the host's own `docker system dial-stdio`),
follows the daemon's event stream and hands each event to the nodes listening, and reconnects after a
failure. Nodes call Docker through `client()`, which raises a clear error while disconnected.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
from typing import Any

import aiodocker

from .model import event_of

log = logging.getLogger("wirefly.docker")

StatusFn = Callable[[bool, str], None]
EventFn = Callable[[dict[str, Any]], None]

SCHEMES = ("unix://", "ssh://", "npipe://")
RETRY = 5.0  # seconds between two connection attempts
CONNECT_TIMEOUT = 20.0  # seconds to reach the daemon (SSH included)


def check_url(url: str) -> str:
    """The daemon's address: empty (this machine), unix://…, ssh://user@host[:port] or npipe://…."""
    url = url.strip()
    if url and not url.startswith(SCHEMES):
        raise ValueError("empty for this machine, ssh://user@host for another one (or unix://, npipe://)")
    if url.startswith("ssh://") and len(url) <= len("ssh://"):
        raise ValueError("ssh:// needs a host, e.g. ssh://pi@raspberrypi.local")
    return url


class NotConnected(ConnectionError):
    """The Docker host is not connected (yet, or any more)."""


class DockerConnection:
    def __init__(self, url: str = "") -> None:
        self.url = check_url(url)
        self.docker: aiodocker.Docker | None = None
        self.connected = False
        self.version = ""
        self.status_listeners: set[StatusFn] = set()
        self.event_listeners: set[EventFn] = set()
        self._task: asyncio.Task[None] | None = None
        self.retry = RETRY

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        self._set(False, "connecting…")
        self._task = asyncio.get_running_loop().create_task(self._run(), name=f"docker {self.url or 'local'}")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        await self._drop()
        self.connected = False

    def client(self) -> aiodocker.Docker:
        """The Docker client, or NotConnected (a node turns it into a clear error)."""
        if not self.connected or self.docker is None:
            raise NotConnected("Docker host not connected")
        return self.docker

    # ------------------------------------------------------------ the loop

    async def _run(self) -> None:
        while True:
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — any failure is a lost connection: shown, then retried
                reason = describe_error(exc)
                if self.connected:
                    log.warning("Docker %s: connection lost: %s", self.url or "local", reason)
                self._set(False, f"disconnected: {reason}")
            finally:
                await self._drop()
            await asyncio.sleep(self.retry)
            self._set(False, "connecting…")

    async def _session(self) -> None:
        self.docker = aiodocker.Docker(url=self.url or None)
        info = await asyncio.wait_for(self.docker.version(), CONNECT_TIMEOUT)
        self.version = str(info.get("Version") or "")
        events = self.docker.events
        sub = events.subscribe(create_task=False)
        reader = asyncio.create_task(events.run(filters=json.dumps({"type": ["container"]})))
        self._set(True, f"connected · Docker {self.version}" if self.version else "connected")
        try:
            while (raw := await sub.get()) is not None:
                event = event_of(raw)
                if event is not None:
                    for listener in list(self.event_listeners):
                        try:
                            listener(event)
                        except Exception:  # a listener's bug must not cut the stream for the others
                            log.exception("Docker event listener failed")
            await reader  # raises what ended the stream
            raise ConnectionError("the event stream ended")
        finally:
            if not reader.done():
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await reader

    async def _drop(self) -> None:
        docker, self.docker = self.docker, None
        if docker is not None:
            with contextlib.suppress(Exception):
                await docker.close()

    def _set(self, connected: bool, text: str) -> None:
        self.connected = connected
        for listener in list(self.status_listeners):
            try:
                listener(connected, text)
            except Exception:
                log.exception("Docker status listener failed")


def describe_error(exc: BaseException) -> str:
    """A short, readable reason for a failure to reach or use Docker."""
    if isinstance(exc, aiodocker.DockerError):
        message = exc.message
        if isinstance(message, dict):  # older aiodocker: the daemon's JSON answer
            message = message.get("message") or ""
        message = message if isinstance(message, str) else json.dumps(message)
        return message.strip() or f"error {exc.status}"
    if isinstance(exc, TimeoutError):
        return "no answer (timeout)"
    if isinstance(exc, FileNotFoundError):
        return "no Docker socket here (is Docker installed and running?)"
    if isinstance(exc, PermissionError):
        return "permission denied on the Docker socket (add this user to the docker group)"
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__
