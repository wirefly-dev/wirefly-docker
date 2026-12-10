"""Docker calls the nodes share: list, act on a container, read an exec, pull."""

from __future__ import annotations

import contextlib
import json
import shlex
from typing import Any

import aiodocker
from aiodocker.containers import DockerContainer

from .base import DockerFailure, failing
from .connection import describe_error
from .model import name_matches, short_id, summary_of_listed

ACTIONS = ("start", "stop", "restart", "pause", "unpause", "kill")


MAX_OUTPUT = 16 * 1024 * 1024  # characters kept per output of Exec and Run


def check_label(value: str) -> str:
    value = value.strip()
    if value and not value.partition("=")[0].strip():
        raise ValueError("key or key=value, e.g. com.docker.compose.project=media")
    return value


def check_command(value: str) -> str:
    if value.strip():
        try:
            shlex.split(value)
        except ValueError as exc:
            raise ValueError(f"the command does not parse: {exc}") from exc
    return value


def check_env(value: str) -> str:
    for line in value.splitlines():
        if line.strip() and "=" not in line:
            raise ValueError(f"one KEY=value per line: {line.strip()!r}")
    return value


def env_of(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


async def listed(docker: aiodocker.Docker, every: bool, pattern: str, label: str) -> list[dict[str, Any]]:
    """The containers, as summaries sorted by name: stopped ones too with `every`, filtered by name
    pattern and label."""
    filters = json.dumps({"label": [label]}) if label else None
    found = await failing(docker.containers.list(all=every, **({"filters": filters} if filters else {})))
    out = [summary_of_listed(c._container) for c in found]
    return sorted((c for c in out if name_matches(c["name"], pattern)), key=lambda c: c["name"])


async def act(ctr: DockerContainer, action: str, timeout: int = 10, signal: str = "SIGKILL") -> None:
    """Do `action` on the container; "already in that state" (304) is not an error."""
    calls = {
        "start": lambda: ctr.start(),
        "stop": lambda: ctr.stop(t=timeout, timeout=timeout + 30),
        "restart": lambda: ctr.restart(t=timeout, timeout=timeout + 30),
        "pause": lambda: ctr.pause(),
        "unpause": lambda: ctr.unpause(),
        "kill": lambda: ctr.kill(signal=signal),
    }
    try:
        await calls[action]()
    except aiodocker.DockerError as exc:
        if exc.status != 304:
            raise DockerFailure(f"{action}: {describe_error(exc)}") from exc


async def read_exec(ex: Any, out: dict[int, list[str]]) -> None:
    """Read an exec's output into out[1] (stdout) and out[2] (stderr), MAX_OUTPUT characters each."""
    sizes = {1: 0, 2: 0}
    async with ex.start(detach=False) as stream:
        while (m := await stream.read_out()) is not None:
            kind = 2 if m.stream == 2 else 1
            if sizes[kind] < MAX_OUTPUT:
                text = m.data.decode("utf-8", "replace")[: MAX_OUTPUT - sizes[kind]]
                out[kind].append(text)
                sizes[kind] += len(text)


def with_tag(image: str) -> str:
    """`nginx` → `nginx:latest` (Docker would pull every tag otherwise); a tag or digest is kept."""
    image = image.strip()
    last = image.rsplit("/", 1)[-1]
    return image if ":" in last or "@" in image else f"{image}:latest"


async def image_id(docker: aiodocker.Docker, image: str) -> str | None:
    try:
        info = await docker.images.inspect(image)
    except aiodocker.DockerError as exc:
        if exc.status == 404:
            return None
        raise DockerFailure(describe_error(exc)) from exc
    return short_id(str(info.get("Id", "")).removeprefix("sha256:"))


async def remove(ctr: DockerContainer) -> None:
    with contextlib.suppress(aiodocker.DockerError, OSError):
        await ctr.delete(force=True)
