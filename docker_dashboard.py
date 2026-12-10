"""Docker containers widget: the containers of a host on the dashboard, with start, stop and restart buttons."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from pydantic import field_validator
from wirefly.node import Field, SendFn
from wirefly.nodes.dashboard import page_field

from wirefly_docker.base import DockerFailure, DockerNode
from wirefly_docker.connection import NotConnected
from wirefly_docker.ops import act, check_label, listed

BUTTONS = ("start", "stop", "restart")


class DockerContainersWidget(DockerNode):
    """Shows the containers of a Docker host on the dashboard, with their state and health, and buttons
    to start, stop and restart them.

    ### Outputs
    - **Output** — one message per button pressed, once the action is done: `payload` is
      `{action, container}`, `topic` the container's name. To log who did what, or to notify.

    ### Configuration
    - **Dashboard page** — the page it shows on. **Label** — its title there. Default `Containers`.
    - **Container** — only the containers whose name matches, with `*` and `?`. Empty (default): all.
    - **With label** — only the containers with this Docker label, `key` or `key=value`
      (e.g. `com.docker.compose.project=media`).
    - **Stopped too** — also show the containers that are not running. On by default.
    - **Buttons** — show the start, stop and restart buttons. On by default; off: a read-only list.

    ### Details
    - The list follows Docker's events as they come, and is read again every 30 seconds (for the
      uptimes).
    - Only the containers shown can be acted on. On a dashboard, the viewer role sees the list but
      cannot press the buttons.
    - Stop and restart give the container 10 seconds to stop by itself.
    """

    type = "docker-containers-widget"
    label = "Containers"
    icon = "layout-list"
    inputs = 0
    outputs = 1
    widget = "html:docker/containers"

    REFRESH = 30.0
    SETTLE = 0.3  # events come in bursts (kill, die, stop): read the list once after them

    class Config(DockerNode.Config):
        group: str = page_field()
        label: str = Field(default="Containers", title="Label")
        container: str = Field(default="", title="Container", max_length=200, hint="* and ? match; empty: all")
        # not `label`: that is the card's title, as for every widget
        with_label: str = Field(default="", title="With label", max_length=500, hint="key or key=value")
        every: bool = Field(default=True, title="Stopped too")
        buttons: bool = Field(default=True, title="Buttons")

        _label = field_validator("with_label")(check_label)

    _dirty: asyncio.Event | None = None
    _busy: dict[str, str]

    async def on_start(self) -> None:
        self._busy = {}
        self._show([], connected=False, error=None)
        conn = self._attach()
        if conn is None:
            self._show([], connected=False, error="connect a Docker host")
            return
        self._dirty = asyncio.Event()
        self._dirty.set()
        conn.event_listeners.add(self._on_event)
        self.create_task(self._refresh())

    def _on_event(self, event: dict[str, Any]) -> None:
        if self._dirty is not None:
            self._dirty.set()

    def _on_conn_status(self, connected: bool, text: str) -> None:
        super()._on_conn_status(connected, text)
        if self._dirty is not None:
            self._dirty.set()
        if not connected:
            current = self.ui.value if isinstance(self.ui.value, dict) else {}
            self._show(current.get("containers") or [], connected=False, error=text)

    async def _refresh(self) -> None:
        assert self._dirty is not None
        while True:
            try:
                await asyncio.wait_for(self._dirty.wait(), self.REFRESH)
                await asyncio.sleep(self.SETTLE)
            except TimeoutError:
                pass
            self._dirty.clear()
            await self._read()

    async def _read(self) -> None:
        c = self.config
        try:
            found = await listed(self.docker(), c.every, c.container, c.with_label)
        except (DockerFailure, NotConnected) as exc:
            current = self.ui.value if isinstance(self.ui.value, dict) else {}
            self._show(current.get("containers") or [], connected=False, error=str(exc))
            return
        self._containers = found
        self._show(found, connected=True, error=None)

    def _show(self, containers: list[dict[str, Any]], *, connected: bool, error: str | None) -> None:
        self.ui.set(
            {
                "containers": [
                    {k: c.get(k) for k in ("name", "id", "image", "state", "status", "health", "ports")}
                    | {"busy": self._busy.get(c["name"])}
                    for c in containers
                ],
                "buttons": self.config.buttons,
                "connected": connected,
                "error": error,
                "at": time.time(),
            }
        )

    async def on_widget(self, value: Any, send: SendFn) -> None:
        if not self.config.buttons or not isinstance(value, dict):
            return
        action, name = value.get("action"), value.get("container")
        if action not in BUTTONS or not isinstance(name, str):
            return
        shown = {c["name"] for c in getattr(self, "_containers", [])}
        if name not in shown:  # only what this widget shows can be acted on
            raise DockerFailure(f"{name!r} is not one of the containers of this widget")
        if name in self._busy:
            return
        self._busy[name] = action
        self._show(self._containers, connected=True, error=None)
        try:
            await act(await self.container(name), action)
        finally:
            self._busy.pop(name, None)
            await self._read()
        await send(self.new_message({"action": action, "container": name}, name))
