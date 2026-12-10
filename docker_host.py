"""Docker host: one connection to a Docker daemon, on this machine or another one over SSH."""

from __future__ import annotations

from pydantic import field_validator
from wirefly.node import Field, Server

from wirefly_docker.connection import DockerConnection, check_url


class DockerHost(Server):
    """A Docker daemon, on this machine or another one over SSH: one connection, shared by the Docker nodes
    wired to it.

    Wire its service port to the **host** port of the Docker nodes (Events, Container, Stats…).

    ### Configuration
    - **Address** — where Docker runs:
      - empty (default): this machine, through its socket (`/var/run/docker.sock`, or `DOCKER_HOST`);
      - `ssh://user@host` (or `ssh://user@host:2222`): another machine, over SSH. That machine needs the
        `docker` command, and its user must be allowed to use Docker. Wirefly signs in with the SSH keys
        of the user it runs as (`~/.ssh/`, or the SSH agent) and checks the host in `~/.ssh/known_hosts`:
        connect once with `ssh user@host` first;
      - `unix:///path/to/docker.sock`: another socket (rootless Docker, Podman);
      - `npipe:////./pipe/docker_engine`: Docker Desktop on Windows.

    ### Details
    - Status under the node: yellow `connecting…`, green `connected · Docker 27.3.1`, red with the reason
      while waiting to reconnect (every 5 seconds).
    - **Access to Docker is access to the whole machine** (a container can mount `/`): anyone who can edit
      the flows can run anything there. Give the editor role only to people you trust that much.
    - In Wirefly's Docker image, mount the socket to manage the machine's containers:
      `-v /var/run/docker.sock:/var/run/docker.sock` (and run as a user of its `docker` group).
    """

    type = "docker-host"
    label = "Docker host"
    icon = "container"
    provides = "docker"

    class Config(Server.Config):
        url: str = Field(
            default="",
            title="Address",
            max_length=500,
            hint="empty: this machine; ssh://user@host for another one",
            json_schema_extra={"examples": ["", "ssh://pi@raspberrypi.local", "unix:///run/user/1000/docker.sock"]},
        )

        _url = field_validator("url")(check_url)

    connection: DockerConnection | None = None

    async def on_start(self) -> None:
        self.connection = DockerConnection(self.config.url)
        self.connection.status_listeners.add(self._on_status)
        self.connection.start()

    def _on_status(self, connected: bool, text: str) -> None:
        self.status("green" if connected else ("yellow" if "connecting" in text else "red"), text)

    async def on_stop(self) -> None:
        if self.connection is not None:
            await self.connection.close()
            self.connection = None
