"""Docker nodes: follow, drive, measure and maintain the containers of a Docker host."""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Any, Literal

import aiodocker
from aiodocker.containers import DockerContainer
from pydantic import field_validator
from wirefly.node import Field, Msg, SendFn, show_if, text_field

from wirefly_docker.base import DockerFailure, DockerNode, command_of, failing, payload_text, text_of
from wirefly_docker.connection import describe_error
from wirefly_docker.logs import Lines
from wirefly_docker.logs import follow as follow_logs
from wirefly_docker.model import (
    STATE_ACTIONS,
    label_matches,
    name_matches,
    stats_of,
    summary_of_inspected,
)
from wirefly_docker.ops import (
    ACTIONS,
    MAX_OUTPUT,
    act,
    check_command,
    check_env,
    check_label,
    env_of,
    image_id,
    listed,
    read_exec,
    remove,
    with_tag,
)

# ---------------------------------------------------------------------------------------------- events


class DockerEvents(DockerNode):
    """Sends what happens to the containers of a Docker host: started, stopped, died, unhealthy…

    ### Outputs
    - **Output** — one message per event: `topic` is the container's name, `payload` the event:
      - `action` — `start`, `stop`, `die`, `restart`, `pause`, `unpause`, `kill`, `oom`, `create`,
        `destroy`, `rename` or `health_status` (and many more with **Events** `all`);
      - `container`, `id` (12 characters), `image`, `labels`, `time` (ISO 8601, UTC);
      - `exitCode` on `die`, `signal` on `kill`, `health` (`healthy`, `unhealthy`, `starting`) on `health_status`.

    ### Configuration
    - **Events** — `state` (default): the container's state changed (the actions above); `all`: also
      `exec_start`, `attach`, `top`, `resize`…, sent by commands such as `docker exec`.
    - **Container** — only the containers whose name matches, with `*` and `?` (e.g. `media-*`).
      Empty (default): every container.
    - **Label** — only the containers with this label: `key`, or `key=value`
      (e.g. `com.docker.compose.project=media`). Empty (default): every container.

    ### Details
    - Only events that happen while the host is connected are sent: after a reconnection, read the
      current state with a **Docker containers** node.
    - A container that stops sends `kill`, `die` then `stop` (or `die` alone when it ends by itself):
      filter on `die` to catch every end, with its `exitCode`.
    """

    type = "docker-events"
    label = "Docker events"
    icon = "activity"
    inputs = 0
    outputs = 1

    class Config(DockerNode.Config):
        events: Literal["state", "all"] = Field(default="state", title="Events")
        container: str = Field(
            default="", title="Container", max_length=200, hint="* and ? match; empty: every container"
        )
        label: str = Field(default="", title="Label", max_length=500, hint="key or key=value; empty: every container")

        _label = field_validator("label")(check_label)

    _queue: asyncio.Queue[dict[str, Any]] | None = None

    async def on_start(self) -> None:
        conn = self._attach()
        if conn is None:
            return
        self._queue = asyncio.Queue()
        conn.event_listeners.add(self._on_event)
        self.create_task(self._pump())

    def _on_event(self, event: dict[str, Any]) -> None:
        c = self.config
        if c.events == "state" and event["action"] not in STATE_ACTIONS:
            return
        if not name_matches(event["container"], c.container) or not label_matches(event["labels"], c.label):
            return
        if self._queue is not None:
            self._queue.put_nowait(event)

    async def _pump(self) -> None:
        assert self._queue is not None
        while True:
            event = await self._queue.get()
            await self.send(self.new_message(event, event["container"]))

    async def on_stop(self) -> None:
        if self._conn is not None:
            self._conn.event_listeners.discard(self._on_event)
        await super().on_stop()


# ---------------------------------------------------------------------------------------------- control


class DockerContainerNode(DockerNode):
    """Starts, stops, restarts, pauses or kills a container.

    ### Inputs
    - **Input** — does the action once per message. `msg.container` (a name or an id) and `msg.action`
      replace the node's settings.

    ### Outputs
    - **Output** — the incoming message once the action is done, with `payload` the container as it is
      now (`name`, `id`, `image`, `state`, `running`, `health`, `exitCode`, `startedAt`, `restartCount`,
      `ports`, `networks`, `mounts`, `labels`…) and `action` the action done.

    ### Configuration
    - **Container** — the container's name or id.
    - **Action** — `start`, `stop`, `restart`, `pause`, `unpause` or `kill`. Default `restart`.
    - **Timeout** — for `stop` and `restart`: seconds the container has to stop by itself before it is
      killed. Default `10`.
    - **Signal** — for `kill`: the signal sent. Default `SIGKILL`; e.g. `SIGHUP` to make some programs
      reload their configuration.

    ### Details
    - Starting a running container, or stopping a stopped one, does nothing and is not an error.
    - No such container, or an action Docker refuses (unpausing a container that is not paused…), is
      an error that a Catch node can handle.
    """

    type = "docker-container"
    label = "Docker container"
    icon = "box"
    inputs = 1
    outputs = 1

    class Config(DockerNode.Config):
        container: str = Field(
            default="", title="Container", max_length=200, hint="name or id; msg.container replaces it"
        )
        action: Literal["start", "stop", "restart", "pause", "unpause", "kill"] = Field(
            default="restart", title="Action"
        )
        timeout: int = Field(
            default=10, ge=0, le=3600, title="Timeout", json_schema_extra=show_if(action=["stop", "restart"])
        )
        signal: str = Field(
            default="SIGKILL",
            title="Signal",
            regex=r"(SIG)?[A-Z0-9+]+|\d+",
            hint="e.g. SIGKILL, SIGHUP, 9",
            json_schema_extra=show_if(action="kill"),
        )

    async def on_start(self) -> None:
        self._attach()

    async def on_message(self, msg: Msg, send: SendFn) -> None:
        c = self.config
        action = text_of(msg, "action", c.action)
        if action not in ACTIONS:
            raise DockerFailure(f"unknown action {action!r}: {', '.join(ACTIONS)}")
        ctr = await self.container(text_of(msg, "container", c.container))
        await act(ctr, action, c.timeout, c.signal)
        state = summary_of_inspected(await failing(ctr.show()))
        self.status("green" if state["running"] else "grey", f"{action}: {state['name']} {state['state']}")
        msg["payload"] = state
        msg["action"] = action
        await send(msg)


# ---------------------------------------------------------------------------------------------- read


class DockerContainers(DockerNode):
    """Lists the containers of a Docker host, or describes one in detail.

    ### Inputs
    - **Input** — reads once per message. In `inspect` mode, `msg.container` replaces **Container**.

    ### Outputs
    - **Output** — the incoming message with `payload`:
      - `list`: the containers, sorted by name, each `{name, id, image, state, status, health, created,
        ports, labels}`. `state` is `running`, `exited`, `paused`, `restarting`, `created` or `dead`;
        `status` the text `docker ps` shows (`Up 3 hours (healthy)`).
      - `inspect`: the container: `{name, id, image, state, running, health, exitCode, startedAt,
        finishedAt, restartCount, restartPolicy, created, ports, networks, mounts, labels}`.

    ### Configuration
    - **Mode** — `list` (default) or `inspect`.
    - **Container** — `list`: only the names that match, with `*` and `?`; empty (default): all.
      `inspect`: the container's name or id.
    - **Label** — `list`: only the containers with this label, `key` or `key=value`.
    - **Stopped too** — `list`: include the containers that are not running. On by default.

    ### Details
    - The environment of the containers is never read: it often holds passwords.
    """

    type = "docker-containers"
    label = "Docker containers"
    icon = "list"
    inputs = 1
    outputs = 1

    class Config(DockerNode.Config):
        mode: Literal["list", "inspect"] = Field(default="list", title="Mode")
        container: str = Field(
            default="", title="Container", max_length=200, hint="list: * and ? match; inspect: name or id"
        )
        label: str = Field(
            default="", title="Label", max_length=500, hint="key or key=value", json_schema_extra=show_if(mode="list")
        )
        every: bool = Field(default=True, title="Stopped too", json_schema_extra=show_if(mode="list"))

        _label = field_validator("label")(check_label)

    async def on_start(self) -> None:
        self._attach()

    async def on_message(self, msg: Msg, send: SendFn) -> None:
        c = self.config
        if c.mode == "inspect":
            ctr = await self.container(text_of(msg, "container", c.container))
            msg["payload"] = summary_of_inspected(await failing(ctr.show()))
        else:
            msg["payload"] = await listed(self.docker(), c.every, c.container, c.label)
        await send(msg)


# ---------------------------------------------------------------------------------------------- stats


class DockerStats(DockerNode):
    """Measures the containers: CPU, memory, network, disk, processes — for charts and alerts.

    ### Inputs
    - **Input** — measures once per message (with or without an interval).

    ### Outputs
    - **Output** — one message per running container measured: `topic` is its name (a chart draws one
      line per container), `payload` the measure:
      - `cpu` — percent of one CPU (`200` = two CPUs fully used), as `docker stats` shows it;
      - `memory`, `memoryLimit` (bytes), `memoryPercent`;
      - `netRx`, `netTx` — bytes received and sent since the container started;
      - `blockRead`, `blockWrite` — bytes read and written on disk since it started;
      - `pids` — processes running.

    ### Configuration
    - **Container** — the containers measured: a name, or a pattern with `*` and `?`. Empty (default):
      every running container.
    - **Label** — only the containers with this label, `key` or `key=value`.
    - **Interval** — seconds between two measures, from 2. `0` (default): only when a message comes in.

    ### Details
    - A measure takes about a second (Docker samples the CPU twice); the containers are measured
      together.
    - Memory does not count the page cache, as in `docker stats`.
    - To chart a single value, change `payload` first, e.g. with a Change node to `payload.cpu`.
    """

    type = "docker-stats"
    label = "Docker stats"
    icon = "gauge"
    inputs = 1
    outputs = 1

    class Config(DockerNode.Config):
        container: str = Field(
            default="", title="Container", max_length=200, hint="name, * and ? match; empty: every running container"
        )
        label: str = Field(default="", title="Label", max_length=500, hint="key or key=value")
        interval: float = Field(default=0, ge=0, le=86400, title="Interval", description="seconds; 0: on input only")

        _label = field_validator("label")(check_label)

        @field_validator("interval")
        @classmethod
        def _interval(cls, value: float) -> float:
            if 0 < value < 2:
                raise ValueError("0 (on input only), or 2 seconds or more")
            return value

    async def on_start(self) -> None:
        if self._attach() is not None and self.config.interval:
            self.create_task(self._every())

    async def _every(self) -> None:
        while True:
            started = time.monotonic()
            if self._conn is not None and self._conn.connected:
                try:
                    for m in await self._measure():
                        await self.send(m)
                except DockerFailure as exc:
                    self.status("red", str(exc))
            await asyncio.sleep(max(0.0, self.config.interval - (time.monotonic() - started)))

    async def on_message(self, msg: Msg, send: SendFn) -> None:
        for i, m in enumerate(await self._measure()):
            out = dict(msg) if i else msg
            out.update(payload=m["payload"], topic=m["topic"], container=m["container"])
            await send(out)

    async def _measure(self) -> list[Msg]:
        c = self.config
        docker = self.docker()
        running = await listed(docker, False, c.container, c.label)
        samples = await asyncio.gather(*(self._sample(docker, s["id"]) for s in running), return_exceptions=True)
        out = []
        for s, sample in zip(running, samples, strict=True):
            if isinstance(sample, dict):  # a container that stopped meanwhile is skipped
                out.append(self.new_message(stats_of(sample), s["name"], container=s["name"]))
        self.status("green" if out else "grey", f"{len(out)} container{'s' if len(out) != 1 else ''} measured")
        return out

    @staticmethod
    async def _sample(docker: aiodocker.Docker, cid: str) -> dict[str, Any]:
        raw = await docker.containers.container(cid).stats(stream=False)
        return raw[0] if isinstance(raw, list) else raw


# ---------------------------------------------------------------------------------------------- logs


class DockerLogs(DockerNode):
    """Follows what a container prints: one message per line, as it comes.

    ### Outputs
    - **Output** — one message per line: `payload` the line (text), `topic` the container's name,
      `stream` `stdout` or `stderr`.

    ### Configuration
    - **Container** — the container's name (or id). Required; the default `my-app` is a placeholder to replace.
    - **Streams** — `both` (default), `stdout` or `stderr`.
    - **Last lines** — when the flow starts, send also the last lines the container had printed before
      (counted on both streams, then the streams chosen are kept). Default `0`: only new lines.

    ### Details
    - When the container stops, the node waits for it to start again and follows it on, without
      sending its old lines again. It also waits for a container that does not exist yet.
    - Lines printed while the Docker host was disconnected are not sent.
    - A line longer than 64 KB is cut in pieces.
    - Status: green `following`, grey while the container is stopped, red when it does not exist.
    """

    type = "docker-logs"
    label = "Docker logs"
    icon = "scroll-text"
    inputs = 0
    outputs = 1

    MAX_LINE = 64 * 1024

    class Config(DockerNode.Config):
        container: str = Field(default="my-app", title="Container", check="required", max_length=200, hint="name or id")
        streams: Literal["both", "stdout", "stderr"] = Field(default="both", title="Streams")
        tail: int = Field(default=0, ge=0, le=10000, title="Last lines")

    _wake: asyncio.Event | None = None

    async def on_start(self) -> None:
        conn = self._attach()
        if conn is None:
            return
        self._wake = asyncio.Event()
        conn.event_listeners.add(self._on_event)
        self.create_task(self._follow())

    def _on_event(self, event: dict[str, Any]) -> None:
        name = self.config.container.strip()
        if event["action"] == "start" and name in (event["container"], event["id"]) and self._wake is not None:
            self._wake.set()

    def _on_conn_status(self, connected: bool, text: str) -> None:
        if not connected:
            super()._on_conn_status(connected, text)
        elif self._wake is not None:
            self._wake.set()

    async def _follow(self) -> None:
        assert self._wake is not None
        name = self.config.container.strip()
        since: str | None = None
        while True:
            self._wake.clear()
            if self._conn is not None and self._conn.connected:
                try:
                    ctr = await self.container(name)
                    info = await failing(ctr.show())
                    if (info.get("State") or {}).get("Running"):
                        self.status("green", f"following {name}")
                        await self._stream(ctr, info, since)
                        since = f"{time.time():.9f}"  # after a restart, only what is new
                        if self._conn is None or not self._conn.connected:
                            continue
                    elif since is None:
                        since = f"{time.time():.9f}"
                    self.status("grey", f"{name} stopped: waiting for it to start")
                except DockerFailure as exc:
                    self.status("red", str(exc))
                    if since is None:
                        since = f"{time.time():.9f}"
            await self._wake.wait()

    async def _stream(self, ctr: DockerContainer, info: dict[str, Any], since: str | None) -> None:
        name = self.config.container.strip()
        wanted = {"both": ("stdout", "stderr")}.get(self.config.streams, (self.config.streams,))
        lines = Lines(self.MAX_LINE)
        tty = bool((info.get("Config") or {}).get("Tty"))
        try:
            async for stream, text in follow_logs(self.docker(), ctr.id, tty=tty, tail=self.config.tail, since=since):
                if stream in wanted:
                    for line in lines.feed(stream, text):
                        await self.send(self.new_message(line, name, stream=stream))
        except (aiodocker.DockerError, DockerFailure, OSError):
            pass  # the container went away, or the connection: the loop above finds out
        for stream, line in lines.flush():
            await self.send(self.new_message(line, name, stream=stream))

    async def on_stop(self) -> None:
        if self._conn is not None:
            self._conn.event_listeners.discard(self._on_event)
        await super().on_stop()


# ---------------------------------------------------------------------------------------------- exec


class DockerExec(DockerNode):
    """Runs a command in a running container (`docker exec`) and sends what it prints and its exit code.

    ### Inputs
    - **Input** — runs the command once per message (several can run at once). `msg.container`
      replaces **Container**. With **Append payload** on, `payload` is added as the last argument.

    ### Outputs
    1. **stdout** — the incoming message with `payload` what the command printed, when it ends.
    2. **stderr** — the same for its error output (nothing when it printed no error).
    3. **Exit code** — `payload` the command's exit code (`0` usually means success).

    ### Configuration
    - **Container** — the container's name or id.
    - **Command** — the program and its arguments, e.g. `pg_dump -U app app`. Quotes group words as in
      a shell. Required. Default `uname -a`.
    - **Append payload** — add `payload` as the last argument (text as is, anything else as JSON). Off by
      default.
    - **Use shell** — run the command with `sh -c` in the container, for pipes, `&&`, `$VAR`… (the image
      must have `sh`). The payload is then quoted: it is one argument, never run as shell code.
    - **User** — the user the command runs as, e.g. `root` or `1000`. Empty (default): the container's.
    - **Working directory** — where the command runs. Empty (default): the container's.
    - **Timeout** — seconds after which the node stops waiting and reports an error. `0` (default): no
      limit. Docker cannot stop a command it runs in a container: it keeps running there.

    ### Details
    - Output is decoded as UTF-8; up to 16 MB per output are kept.
    - The container must be running; a command that does not exist gives exit code `126` or `127`.
    """

    type = "docker-exec"
    label = "Docker exec"
    icon = "terminal"
    inputs = 1
    outputs = 3
    output_labels = ["stdout", "stderr", "exit code"]  # noqa: RUF012

    class Config(DockerNode.Config):
        container: str = Field(
            default="", title="Container", max_length=200, hint="name or id; msg.container replaces it"
        )
        command: str = Field(
            default="uname -a",
            title="Command",
            check="required",
            max_length=10000,
            json_schema_extra={"format": "shell"},
        )
        append_payload: bool = Field(default=False, title="Append payload")
        shell: bool = Field(default=False, title="Use shell")
        user: str = Field(default="", title="User", max_length=100)
        workdir: str = Field(default="", title="Working directory", max_length=1000)
        timeout: float = Field(default=0, ge=0, le=86400, title="Timeout")

        _command = field_validator("command")(check_command)

    _running = 0

    async def on_start(self) -> None:
        self._attach()

    async def on_message(self, msg: Msg, send: SendFn) -> None:
        c = self.config
        ctr = await self.container(text_of(msg, "container", c.container))
        extra = payload_text(msg.get("payload")) if c.append_payload else None
        cmd = command_of(c.command, c.shell, extra)
        self._running += 1
        self.status("blue", f"{self._running} running")
        out: dict[int, list[str]] = {1: [], 2: []}
        try:
            ex = await failing(ctr.exec(cmd, user=c.user, workdir=c.workdir or None))
            try:
                async with asyncio.timeout(c.timeout or None):
                    await read_exec(ex, out)
            except TimeoutError as exc:
                raise DockerFailure(f"still running after {c.timeout:g} s (it keeps running in the container)") from exc
            code = (await failing(ex.inspect())).get("ExitCode")
        finally:
            self._running -= 1
        self.status("green" if code == 0 else "red", f"exit {code}")
        stdout, stderr = "".join(out[1]), "".join(out[2])
        await send(
            [{**msg, "payload": stdout}, {**msg, "payload": stderr} if stderr else None, {**msg, "payload": code}]
        )


# ---------------------------------------------------------------------------------------------- images


class DockerPull(DockerNode):
    """Pulls an image: brings it up to date on the Docker host.

    ### Inputs
    - **Input** — pulls once per message. `msg.image` replaces **Image**.

    ### Outputs
    - **Output** — the incoming message once the image is pulled, with `payload`:
      `{image, id, updated, previous}`. `updated` is `true` when a newer image was downloaded (then
      recreate the containers that use it, e.g. with an Exec node running `docker compose up -d`);
      `previous` is the id it had before (`null` when it was not there).

    ### Configuration
    - **Image** — e.g. `nginx`, `nginx:1.27`, `ghcr.io/owner/app:latest`. Without a tag, `latest`.

    ### Details
    - Only public images, or registries the Docker host is already signed in to, can be pulled.
    - Status: blue while pulling, then green `updated` or `up to date`.
    """

    type = "docker-pull"
    label = "Docker pull"
    icon = "download"
    inputs = 1
    outputs = 1

    class Config(DockerNode.Config):
        image: str = Field(default="", title="Image", max_length=500, hint="e.g. nginx:latest; msg.image replaces it")

    async def on_start(self) -> None:
        self._attach()

    async def on_message(self, msg: Msg, send: SendFn) -> None:
        image = with_tag(text_of(msg, "image", self.config.image))
        if image == ":latest":
            raise DockerFailure("no image given (set Image, or msg.image)")
        docker = self.docker()
        before = await image_id(docker, image)
        self.status("blue", f"pulling {image}")
        try:
            result = await docker.images.pull(image, timeout=None)
        except aiodocker.DockerError as exc:
            self.status("red", f"{image}: {describe_error(exc)}")
            raise DockerFailure(f"pull {image}: {describe_error(exc)}") from exc
        errors = [r["error"] for r in result or [] if isinstance(r, dict) and r.get("error")]
        if errors:
            self.status("red", f"{image}: {errors[-1]}")
            raise DockerFailure(f"pull {image}: {errors[-1]}")
        after = await image_id(docker, image)
        updated = after != before
        self.status("green", f"{image} {'updated' if updated else 'up to date'}")
        msg["payload"] = {"image": image, "id": after, "updated": updated, "previous": before}
        await send(msg)


# ---------------------------------------------------------------------------------------------- run


class DockerRun(DockerNode):
    """Runs a container for one job, then sends what it printed and its exit code (`docker run --rm`).

    ### Inputs
    - **Input** — runs one container per message (several can run at once). With **Append payload** on,
      `payload` is added as the last argument of the command.

    ### Outputs
    1. **stdout** — the incoming message with `payload` what the container printed, when it ends.
    2. **stderr** — the same for its error output (nothing when it printed no error).
    3. **Exit code** — `payload` the container's exit code; `timedOut` is `true` when **Timeout** stopped it.

    ### Configuration
    - **Image** — e.g. `alpine`, `python:3.13-slim`. Pulled when the host does not have it yet. Required. Default
      `hello-world`, which prints a message and exits.
    - **Command** — the command and its arguments; empty (default): the image's own command.
    - **Append payload** — add `payload` as the last argument (text as is, anything else as JSON). Off by
      default.
    - **Use shell** — run the command with `sh -c`, for pipes, `&&`, `$VAR`… The payload is then quoted:
      one argument, never run as shell code.
    - **Environment** — one `KEY=value` per line.
    - **Timeout** — seconds after which the container is killed. `0` (default): no limit.
    - **Remove** — remove the container when it ends. On by default; off keeps it for `docker logs`.
    - **Container name** — the container's name, for the other Docker nodes to find it while it runs.
      Empty (default): one made up by Docker. A name already in use is an error (one run at a time).

    ### Details
    - The container is labelled `wirefly.node=<this node's id>`.
    - Stopping the flow (redeploy) kills and removes the containers still running.
    - Output is decoded as UTF-8; up to 16 MB per output are kept.
    """

    type = "docker-run"
    label = "Docker run"
    icon = "play"
    inputs = 1
    outputs = 3
    output_labels = ["stdout", "stderr", "exit code"]  # noqa: RUF012

    class Config(DockerNode.Config):
        image: str = Field(default="hello-world", title="Image", check="required", max_length=500)
        command: str = Field(default="", title="Command", max_length=10000, json_schema_extra={"format": "shell"})
        append_payload: bool = Field(default=False, title="Append payload")
        shell: bool = Field(default=False, title="Use shell")
        env: str = text_field("", "Environment")
        timeout: float = Field(default=0, ge=0, le=86400, title="Timeout")
        remove: bool = Field(default=True, title="Remove")
        container_name: str = Field(
            default="",
            title="Container name",
            max_length=200,
            regex=r"([a-zA-Z0-9][a-zA-Z0-9_.-]*)?",
            hint="letters, digits, _ . -; empty: made up by Docker",
        )

        _command = field_validator("command")(check_command)
        _env = field_validator("env")(check_env)

    _running = 0

    async def on_start(self) -> None:
        self._attach()

    async def on_message(self, msg: Msg, send: SendFn) -> None:
        c = self.config
        docker = self.docker()
        extra = payload_text(msg.get("payload")) if c.append_payload else None
        config: dict[str, Any] = {
            "Image": with_tag(c.image),
            "Env": env_of(c.env),
            "Labels": {"wirefly.node": self.id},
            "AttachStdout": False,
            "AttachStderr": False,
        }
        if c.command.strip() or c.shell:
            config["Cmd"] = command_of(c.command, c.shell, extra)
        elif extra is not None:
            config["Cmd"] = [extra]  # arguments of the image's entrypoint
        self._running += 1
        self.status("blue", f"{self._running} running")
        ctr: DockerContainer | None = None
        timed_out = ended = False
        try:
            ctr = await failing(docker.containers.run(config, name=c.container_name or None))
            try:
                result = await asyncio.wait_for(ctr.wait(timeout=None), c.timeout or None)
            except TimeoutError:
                timed_out = True
                with contextlib.suppress(aiodocker.DockerError):
                    await ctr.kill()
                result = await failing(ctr.wait(timeout=60))
            code = result.get("StatusCode")
            stdout = "".join(await failing(ctr.log(stdout=True)))[:MAX_OUTPUT]
            stderr = "".join(await failing(ctr.log(stderr=True)))[:MAX_OUTPUT]
            ended = True
        finally:
            self._running -= 1
            if ctr is not None and (c.remove or not ended):  # a container cut short (redeploy) never stays
                await asyncio.shield(remove(ctr))
        self.status("green" if code == 0 else "red", f"exit {code}" + (" (timeout)" if timed_out else ""))
        await send(
            [
                {**msg, "payload": stdout},
                {**msg, "payload": stderr} if stderr else None,
                {**msg, "payload": code, "timedOut": timed_out},
            ]
        )
