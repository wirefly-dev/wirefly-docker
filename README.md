# Wirefly — Docker

Docker nodes for Wirefly: follow what happens to your containers, start, stop and restart them, measure
them, run commands in them and keep their images up to date, on this machine or another one over SSH.
A dashboard widget lists the containers, with their state, health and buttons.

> **Access to Docker is access to the whole machine.** A container can mount `/` and run as root, so anyone
> who can edit the flows of a Wirefly wired to a Docker host can do anything on that host. Give the editor
> role only to people you trust that much; the viewer role sees the dashboard widget but cannot press its
> buttons.

## Install

In Wirefly: **Manage palette** › **Install** › *From git*, give this repository's address,
`https://github.com/wirefly-dev/wirefly-docker` (a path to a local clone works too), then **Preview**.
Wirefly reads `wirefly-pack.toml` and shows every check it made: the Wirefly version it needs (0.11 or later),
the node files, the widget and the Python packages it installs (aiodocker, with asyncssh for SSH). Read the
code, then **Install**. The nodes appear in the palette's **Docker** category; the **Docker host** node in
**Servers**.

Where Docker is:
- **this machine**: leave the Docker host's address empty. Wirefly's user must be allowed to use Docker
  (`sudo usermod -aG docker <user>`, then log in again).
- **Wirefly in Docker**: mount the socket, and run as a member of its group:
  ```yaml
  services:
    wirefly:
      image: ghcr.io/wirefly-dev/wirefly:latest
      volumes:
        - /var/run/docker.sock:/var/run/docker.sock
      group_add: ["${DOCKER_GID}"]   # getent group docker | cut -d: -f3
  ```
- **another machine**: `ssh://user@host` (or `ssh://user@host:2222`). That machine needs the `docker`
  command, and its user must be allowed to use Docker. Wirefly signs in with the SSH keys of the user it runs
  as (`~/.ssh/`, or the agent) and checks the host in `~/.ssh/known_hosts`: run `ssh user@host` once first.
- rootless Docker or Podman: `unix:///run/user/1000/docker.sock`; Docker Desktop on Windows:
  `npipe:////./pipe/docker_engine`.

## Nodes

Drop one **Docker host** node, then wire the **host** port (top) of the other nodes to it. The containers can
be picked by name, with `*` and `?` (`media-*`), and by label (`key` or `key=value`, such as
`com.docker.compose.project=media`). The environment of the containers is never read (it often holds
passwords). Errors (no such container, Docker refusing an action, the host disconnected) are node errors that
a Catch node gets.

### Docker host

![Docker host: this machine, connected](docs/nodes/docker-host.png)

Where Docker runs: one connection, shared by the Docker nodes wired to it. **Address** empty is this machine;
`ssh://user@host` another one over SSH; `unix://…` and `npipe://…` another socket (see [Install](#install)).
Its status is green once connected, `connected · Docker 27.3.1`, and red with the reason while it waits to
reconnect (every 5 seconds).

### Docker events

![Docker events: what happens to the demo containers](docs/nodes/docker-events.png)

Sends what happens to the containers, as it happens: one message per event, `topic` the container's name,
`payload` the event (`action`, `container`, `image`, `labels`, `time`). `action` is `start`, `stop`, `die`
(with `exitCode`), `kill` (with `signal`), `health_status` (with `health`: `healthy`, `unhealthy`…), `oom`,
`restart`…

**Events** `state` (default) sends the changes of state; `all` also the commands run in them (`exec_start`…).
**Container** and **Label** keep only some containers. A container that stops sends `kill`, `die` then `stop`:
filter on `die` to catch every end, with its exit code. Events that happen while the host is disconnected are
lost: read the state again with **Docker containers** after a reconnection.

### Docker container

![Docker container: restart the web server every night](docs/nodes/docker-container.png)

Starts, stops, restarts, pauses, unpauses or kills a container, once per message. `msg.container` and
`msg.action` replace the settings. The message goes on once it is done, with `payload` the container as it is
now (`state`, `running`, `health`, `exitCode`, `startedAt`, `restartCount`, `ports`…).

**Timeout** is how long `stop` and `restart` give the container to stop by itself before killing it (`10` s).
**Signal** is what `kill` sends (`SIGKILL`; `SIGHUP` makes some programs reload their settings). Starting a
running container, or stopping a stopped one, does nothing and is not an error.

### Docker containers

![Docker containers: the list of the demo containers](docs/nodes/docker-containers.png)

Reads the containers, once per message. **Mode** `list` sends them all, sorted by name, each `{name, id,
image, state, status, health, created, ports, labels}`, where `status` is what `docker ps` shows (`Up 3 hours
(healthy)`); **Container**, **Label** and **Stopped too** choose which. `inspect` describes one container in
detail (`msg.container` replaces **Container**).

### Docker stats

![Docker stats: the demo containers measured every 10 seconds](docs/nodes/docker-stats.png)

Measures the running containers, when a message comes in or every **Interval** seconds: one message per
container, `topic` its name (a Chart draws one line each), `payload`:

- `cpu`: percent of one CPU (`200` is two CPUs fully used), as `docker stats` shows it;
- `memory`, `memoryLimit` (bytes) and `memoryPercent`;
- `netRx`, `netTx`, `blockRead`, `blockWrite`: bytes since the container started;
- `pids`: processes running.

To chart one value, take it out first (a Change node to `payload.cpu`).

### Docker logs

![Docker logs: following what a container prints](docs/nodes/docker-logs.png)

Follows what a container prints: one message per line, as it comes, `payload` the line, `stream` `stdout` or
`stderr`. **Streams** keeps one of them; **Last lines** also sends the last lines printed before the flow
started. When the container stops, the node waits for it to start again and follows it on; it also waits
for a container that does not exist yet. Status: green `following`, grey while the container is stopped.

### Docker exec

![Docker exec: the disk space seen from a container](docs/nodes/docker-exec.png)

Runs a command in a running container (`docker exec`), once per message, then sends what it printed on
output 1 (**stdout**), its errors on output 2 (**stderr**) and its exit code on output 3.

**Command** is the program and its arguments (`pg_dump -U app app`), with quotes as in a shell. **Use shell**
runs it with `sh -c`, for pipes, `&&` and `$VAR`. **Append payload** adds `payload` as the last argument,
always as one argument, never run as shell code. **User** and **Working directory** change where and as whom
it runs. **Timeout** stops the waiting, not the command: Docker cannot stop it.

### Docker pull

![Docker pull: busybox brought up to date every Sunday](docs/nodes/docker-pull.png)

Pulls an image (`nginx`, `nginx:1.27`, `ghcr.io/owner/app:latest`; `msg.image` replaces it), once per message.
`payload` is `{image, id, updated, previous}`: `updated` is `true` when a newer image came, then recreate the
containers that use it (an Exec node running `docker compose up -d`, say). Only public images, or registries
the host is signed in to. Status: blue while pulling, then `updated` or `up to date`.

### Docker run

![Docker run: a backup job in a throwaway container](docs/nodes/docker-run.png)

Runs a container for one job, then sends what it printed, its errors and its exit code on its three outputs,
as `docker run --rm` (one container per message). The **Image** is pulled if the host does not have it yet.
**Command** is empty for the image's own; **Use shell** and **Append payload** work as for Docker exec.
**Environment** is one `KEY=value` per line. **Timeout** kills the container (`timedOut` is then `true`).
**Remove** off keeps it for `docker logs`. Redeploying kills the containers still running.

### Containers (dashboard widget)

![Containers widget: state, health and buttons on the dashboard](docs/nodes/docker-containers-widget.png)

![Containers widget node: the page, the containers shown, and who pressed what](docs/nodes/docker-containers-widget-node.png)

Shows the containers on a dashboard page, with their state, health and uptime, and buttons to start, stop and
restart them. **Container**, **With label** and **Stopped too** choose which; **Buttons** off makes a read-only
list. The list follows Docker's events. Each button pressed sends `{action, container}` once done, to log who
did what or to notify. The viewer role sees the list but cannot press the buttons.

## Example flows

`examples/docker.yaml` is a flow tab with the Containers widget (dashboard page **Docker**), the containers
that die or turn unhealthy, CPU and memory every 30 seconds, a pull and a one-shot job. After installing the
pack, copy it into the project's `flows/` folder and restart Wirefly:

```bash
cp examples/docker.yaml <project>/flows/
```

## Test flows

`examples/tests` is a Wirefly project that checks the nodes for real, on this machine's Docker. A busybox
container, `wirefly-tests-box`, runs for about 12 seconds for the checks to look at: its events and logs, the
list, an inspect and its stats, commands run in it, a pause; then one-shot containers and a pull. Each check
is a small flow ending on a light of the **Tests** page, beside a Containers widget; **All tests** turns green
when the 16 checks pass (about 15 seconds).

After installing the pack, copy the project's files into yours (they replace its flows: use an empty project)
and restart Wirefly:

```bash
cp -r examples/tests/{flows,dashboard.yaml,wirefly.yaml} <project>/
```

## Troubleshooting

- **`no Docker socket here`**: Docker is not running, or Wirefly runs in a container without the socket.
- **`permission denied on the Docker socket`**: Wirefly's user is not in the `docker` group.
- **SSH: `Host key is not trusted`**: connect once with `ssh user@host`, as the user Wirefly runs as.
- **SSH: `docker: not found`**: the `docker` command is missing on the remote machine (it is needed there:
  Wirefly talks to it through `docker system dial-stdio`).

## Development

```bash
uv sync                 # Wirefly (../wirefly/backend, editable), aiodocker, pytest
uv run wirefly pack check   # the checks Manage palette runs before installing: https://wirefly.dev/nodes/pack-checks/
uv run ruff check . && uv run ruff format --check .   # lint, as the CI
uv run pytest           # WIREFLY_NO_DOCKER=1 skips what needs a local Docker,
                        # WIREFLY_OFFLINE=1 the install-as-a-pack test (it needs PyPI)
uv run python scripts/build_test_flows.py   # writes examples/tests again after a change of its checks
```

CI (`.github/workflows/ci.yml`) runs ruff, `wirefly pack check --head` and the tests against the newest Wirefly
release on every push and every Monday; Actions › CI › Run workflow tests another Wirefly tag or branch.

The tests run throwaway busybox containers (named `wftest-…`, labelled `wirefly.test`) and remove them.

The pack is what `wirefly-pack.toml` names: the node files at the root (`docker_host.py`, `docker_nodes.py`,
`docker_dashboard.py`), the package `wirefly_docker/` (the shared connection and helpers, no node), the
widget in `widgets/` and the Python dependencies. `pyproject.toml`, `scripts/` and `tests/` are for
development only.
