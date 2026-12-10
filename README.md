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

| Node | In | Out |
| ---- | -- | --- |
| Docker host | — (server node: the address) | — |
| Docker events | — | one message per event: `start`, `die` (with `exitCode`), `health_status` (with `health`)…, `topic` the container |
| Docker container | a message (`msg.container`, `msg.action` override) | the container after `start`, `stop`, `restart`, `pause`, `unpause` or `kill` |
| Docker containers | a message | `list`: the containers (`name`, `state`, `status`, `health`, `ports`, `labels`…); `inspect`: one in detail |
| Docker stats | a message, or every N seconds | one message per container: `cpu` %, `memory`, `netRx`/`netTx`, `blockRead`/`blockWrite`, `pids` |
| Docker logs | — | one message per line the container prints, `stream` `stdout` or `stderr`; follows it across restarts |
| Docker exec | a message | stdout, stderr, exit code of a command run in the container |
| Docker pull | a message (`msg.image` override) | `{image, id, updated, previous}`: `updated` when a newer image came |
| Docker run | a message | stdout, stderr, exit code of a one-shot container (removed after) |
| Containers | — (a dashboard widget) | one message per button pressed: `{action, container}` |

The containers can be picked by name, with `*` and `?` (`media-*`), and by label (`key` or `key=value`, such as
`com.docker.compose.project=media`). The environment of the containers is never read (it often holds
passwords). Errors (no such container, Docker refusing an action, the host disconnected) are node errors that
a Catch node gets.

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
