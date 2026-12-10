"""Every Docker node against the local Docker, with throwaway busybox containers."""

from __future__ import annotations

import asyncio

import pytest
from conftest import IMAGE, LABEL, needs_docker, until
from pydantic import ValidationError
from wirefly.testing import NodeHarness

from docker_dashboard import DockerContainersWidget
from docker_host import DockerHost
from docker_nodes import (
    DockerContainerNode,
    DockerContainers,
    DockerEvents,
    DockerExec,
    DockerLogs,
    DockerPull,
    DockerRun,
    DockerStats,
)
from wirefly_docker.base import NO_HOST, DockerFailure

pytestmark = needs_docker


def color(h):
    return (h.status or {}).get("color")


def payloads(h, output=0):
    return [m["payload"] for o, m in h.sent if o == output]


# ---------------------------------------------------------------------------------------------- without a host


@pytest.mark.parametrize(
    "cls",
    [
        DockerEvents,
        DockerContainerNode,
        DockerContainers,
        DockerStats,
        DockerLogs,
        DockerExec,
        DockerPull,
        DockerRun,
        DockerContainersWidget,
    ],
)
async def test_without_a_host(cls) -> None:
    config = {"container": "x", "command": "ls", "image": "busybox"}
    h = NodeHarness(cls, {k: v for k, v in config.items() if k in cls.Config.model_fields})
    await h.node.on_start()
    assert h.status == {"color": "red", "text": NO_HOST}
    if cls.inputs:
        with pytest.raises(DockerFailure, match="connect a Docker host"):
            await h.input({"payload": 1})
    await h.stop()


def test_uses_and_category() -> None:
    assert DockerHost.provides == "docker" and DockerHost.category == "servers"
    for cls in (
        DockerEvents,
        DockerContainerNode,
        DockerContainers,
        DockerStats,
        DockerLogs,
        DockerExec,
        DockerPull,
        DockerRun,
        DockerContainersWidget,
    ):
        assert cls.uses == {"host": "docker"} and cls.category == "docker"


@pytest.mark.parametrize(
    ("cls", "config"),
    [
        (DockerHost, {"url": "tcp://1.2.3.4:2375"}),
        (DockerEvents, {"label": "=x"}),
        (DockerContainerNode, {"action": "explode"}),
        (DockerContainerNode, {"action": "kill", "signal": "not a signal"}),
        (DockerContainers, {"mode": "watch"}),
        (DockerStats, {"interval": 1}),
        (DockerLogs, {"container": ""}),
        (DockerExec, {"command": ""}),
        (DockerExec, {"command": "echo 'x"}),
        (DockerRun, {"image": ""}),
        (DockerRun, {"image": "busybox", "env": "NOPE"}),
    ],
)
def test_bad_settings(cls, config) -> None:
    with pytest.raises(ValidationError):
        cls.Config.model_validate(config)


# ---------------------------------------------------------------------------------------------- host


async def test_host_status(host) -> None:
    assert host.status["color"] == "green" and host.status["text"].startswith("connected · Docker ")


async def test_host_unreachable_is_red_and_says_why(tmp_path) -> None:
    h = NodeHarness(DockerHost, {"url": f"unix://{tmp_path}/nothing.sock"})
    await h.node.on_start()
    try:
        await until(lambda: color(h) == "red")
        assert h.status["text"].startswith("disconnected: ")
    finally:
        await h.node.on_stop()


async def test_node_follows_the_host_state(host, wire) -> None:
    h = await wire(DockerContainerNode, {"container": "x"})
    assert color(h) == "green"
    host.node.connection._set(False, "disconnected: gone")
    assert h.status == {"color": "red", "text": "disconnected: gone"}
    with pytest.raises(DockerFailure, match="not connected"):
        await h.input({})
    host.node.connection._set(False, "connecting…")
    assert color(h) == "yellow"


# ---------------------------------------------------------------------------------------------- events


async def test_events_of_a_container(wire, boxes, run_id) -> None:
    h = await wire(DockerEvents, {"container": f"wftest-{run_id}-ev*"})
    name = await boxes("ev1", start=False)
    await boxes("other", start=False)
    from aiodocker import Docker

    async with Docker() as d:
        ctr = await d.containers.get(name)
        await ctr.start()
        await ctr.kill()
    await until(lambda: "die" in [p["action"] for p in payloads(h)])
    actions = [p["action"] for p in payloads(h)]
    assert actions[:4] == ["create", "start", "kill", "die"]
    die = next(p for p in payloads(h) if p["action"] == "die")
    assert die["container"] == name and die["exitCode"] == 137 and die["image"] == IMAGE
    assert die["labels"][LABEL] == run_id and len(die["id"]) == 12 and die["time"].endswith("Z")
    assert all(m["topic"] == name for _, m in h.sent)  # "other" does not match the pattern


async def test_events_filtered_by_label_and_state(wire, boxes, run_id, docker) -> None:
    every = await wire(DockerEvents, {"label": f"{LABEL}={run_id}", "events": "all"}, node_id="all")
    state = await wire(DockerEvents, {"label": f"{LABEL}={run_id}"}, node_id="state")
    other = await wire(DockerEvents, {"label": f"{LABEL}=someone-else"}, node_id="other")
    name = await boxes("lbl")
    ctr = await docker.containers.get(name)
    ex = await ctr.exec(["true"])
    async with ex.start(detach=False) as s:
        while await s.read_out() is not None:
            pass
    await until(lambda: "exec_die" in [p["action"] for p in payloads(every)])
    assert {"create", "start"} <= {p["action"] for p in payloads(state)}
    assert not {"exec_create", "exec_start", "exec_die"} & {p["action"] for p in payloads(state)}
    assert payloads(other) == []


async def test_health_events(wire, boxes, run_id) -> None:
    h = await wire(DockerEvents, {"container": f"wftest-{run_id}-sick"})
    await boxes("sick", health=["CMD", "false"])
    await until(lambda: any(p.get("health") == "unhealthy" for p in payloads(h)), 15)


async def test_events_stop_on_stop(wire, host, boxes) -> None:
    h = await wire(DockerEvents)
    await h.stop()
    assert h.node._on_event not in host.node.connection.event_listeners
    await boxes("after")
    await asyncio.sleep(0.3)
    assert h.sent == []


# ---------------------------------------------------------------------------------------------- container


async def test_container_actions(wire, boxes) -> None:
    name = await boxes("ctl")
    h = await wire(DockerContainerNode, {"container": name, "action": "stop", "timeout": 1})
    await h.input({"payload": 1, "topic": "keep"})
    msg = h.sent[-1][1]
    assert msg["action"] == "stop" and msg["topic"] == "keep"
    assert msg["payload"]["state"] == "exited" and msg["payload"]["running"] is False and msg["payload"]["name"] == name
    assert color(h) == "grey"
    await h.input({"action": "stop"})  # already stopped: not an error
    for action, state in [
        ("start", "running"),
        ("start", "running"),
        ("pause", "paused"),
        ("unpause", "running"),
        ("restart", "running"),
        ("kill", "exited"),
    ]:
        await h.input({"action": action})
        assert h.sent[-1][1]["payload"]["state"] == state, action
    assert h.sent[-1][1]["payload"]["exitCode"] == 137


async def test_container_override_and_errors(wire, boxes) -> None:
    name = await boxes("ovr")
    h = await wire(DockerContainerNode, {"container": "does-not-exist", "action": "pause"})
    with pytest.raises(DockerFailure, match="no container named 'does-not-exist'"):
        await h.input({})
    await h.input({"container": name})
    assert h.sent[-1][1]["payload"]["state"] == "paused"
    with pytest.raises(DockerFailure, match=r"pause: .*paused"):
        await h.input({"container": name})
    with pytest.raises(DockerFailure, match="unknown action 'explode'"):
        await h.input({"container": name, "action": "explode"})
    with pytest.raises(DockerFailure, match="no container given"):
        await (await wire(DockerContainerNode, node_id="empty")).input({})
    await h.input({"container": name, "action": "unpause"})


async def test_kill_with_a_signal(wire, boxes) -> None:
    name = await boxes("sig", cmd=["sh", "-c", "trap 'exit 3' HUP; while true; do sleep 0.1; done"])
    h = await wire(DockerContainerNode, {"container": name, "action": "kill", "signal": "SIGHUP"})
    await h.input({})
    from aiodocker import Docker

    async with Docker() as d:
        info = await (await d.containers.get(name)).wait(timeout=10)
    assert info["StatusCode"] == 3


# ---------------------------------------------------------------------------------------------- containers


async def test_list_and_inspect(wire, boxes, run_id) -> None:
    up = await boxes("la", labels={"role": "web"})
    down = await boxes("lb", start=False)
    h = await wire(DockerContainers, {"label": f"{LABEL}={run_id}"})
    await h.input({"payload": None})
    found = payloads(h)[-1]
    assert [c["name"] for c in found] == [up, down]
    assert found[0]["state"] == "running" and found[0]["status"].startswith("Up")
    assert found[1]["state"] == "created" and found[0]["labels"]["role"] == "web"
    running = await wire(DockerContainers, {"label": f"{LABEL}={run_id}", "every": False}, node_id="r")
    await running.input({})
    assert [c["name"] for c in payloads(running)[-1]] == [up]
    pattern = await wire(DockerContainers, {"container": f"wftest-{run_id}-lb"}, node_id="p")
    await pattern.input({})
    assert [c["name"] for c in payloads(pattern)[-1]] == [down]
    nothing = await wire(DockerContainers, {"container": "no-such-*"}, node_id="z")
    await nothing.input({})
    assert payloads(nothing)[-1] == []

    one = await wire(DockerContainers, {"mode": "inspect", "container": up}, node_id="i")
    await one.input({})
    d = payloads(one)[-1]
    assert d["name"] == up and d["running"] is True and d["image"] == IMAGE and d["startedAt"]
    await one.input({"container": down})
    assert payloads(one)[-1]["running"] is False and payloads(one)[-1]["startedAt"] is None
    with pytest.raises(DockerFailure, match="no container named"):
        await one.input({"container": "nope-nope"})


async def test_inspect_hides_the_environment(wire, docker, run_id) -> None:
    ctr = await docker.containers.create(
        {"Image": IMAGE, "Cmd": ["true"], "Env": ["PASSWORD=hunter2"], "Labels": {LABEL: run_id}},
        name=f"wftest-{run_id}-env",
    )
    try:
        h = await wire(DockerContainers, {"mode": "inspect", "container": f"wftest-{run_id}-env"})
        await h.input({})
        assert "hunter2" not in repr(h.sent)
    finally:
        await ctr.delete(force=True)


# ---------------------------------------------------------------------------------------------- stats


async def test_stats_on_input(wire, boxes, run_id) -> None:
    a = await boxes("sa")
    b = await boxes("sb")
    await boxes("sc", start=False)  # not running: not measured
    h = await wire(DockerStats, {"label": f"{LABEL}={run_id}"})
    await h.input({"_msgid": "m1", "payload": "go", "topic": "x", "keep": 1})
    assert sorted(m["topic"] for _, m in h.sent) == [a, b]
    for _, m in h.sent:
        p = m["payload"]
        assert m["container"] == m["topic"] and m["keep"] == 1
        assert p["memory"] > 0 and p["pids"] >= 1 and p["memoryLimit"] > 0 and p["cpu"] >= 0
    assert {m["_msgid"] for _, m in h.sent} == {"m1"}  # parts of the same incoming message
    assert h.status == {"color": "green", "text": "2 containers measured"}


async def test_stats_nothing_matches(wire) -> None:
    h = await wire(DockerStats, {"container": "no-such-container-*"})
    await h.input({})
    assert h.sent == [] and h.status == {"color": "grey", "text": "0 containers measured"}


async def test_stats_every_interval(wire, boxes, run_id) -> None:
    await boxes("si")
    h = await wire(DockerStats, {"container": f"wftest-{run_id}-si", "interval": 2})
    await until(lambda: len(h.sent) >= 2, 8)
    await h.stop()
    n = len(h.sent)
    await asyncio.sleep(2.5)
    assert len(h.sent) == n


# ---------------------------------------------------------------------------------------------- logs


async def test_logs_follow_lines_and_streams(wire, boxes, run_id, docker) -> None:
    name = await boxes(
        "log", cmd=["sh", "-c", "echo old; sleep 1; echo one; echo err >&2; printf 'no newline'; sleep 3600"]
    )
    await asyncio.sleep(0.3)
    h = await wire(DockerLogs, {"container": name})
    await until(lambda: len(h.sent) >= 2, 10)
    await asyncio.sleep(0.3)
    got = sorted((m["stream"], m["payload"]) for _, m in h.sent)
    assert got == [("stderr", "err"), ("stdout", "one")]  # "old" was before: tail 0
    assert all(m["topic"] == name for _, m in h.sent)
    assert h.status == {"color": "green", "text": f"following {name}"}

    # stopped: the unfinished line comes out, then it waits; restarted: only the new lines
    ctr = await docker.containers.get(name)
    await ctr.kill()
    await until(lambda: color(h) == "grey")
    assert ("stdout", "no newline") in [(m["stream"], m["payload"]) for _, m in h.sent]
    h.sent.clear()
    await asyncio.sleep(1.1)
    await ctr.start()
    await until(lambda: ("stdout", "one") in [(m["stream"], m["payload"]) for _, m in h.sent], 10)
    assert "old" in [m["payload"] for _, m in h.sent]  # the restart printed it again: it is new
    assert color(h) == "green"


async def test_logs_tail_and_one_stream(wire, boxes) -> None:
    cmd = "for i in 1 2 3 4; do echo $i; sleep 0.05; echo e$i >&2; sleep 0.05; done; sleep 3600"
    name = await boxes("tail", cmd=["sh", "-c", cmd])
    await asyncio.sleep(1)
    both = await wire(DockerLogs, {"container": name, "tail": 3}, node_id="both")
    err = await wire(DockerLogs, {"container": name, "tail": 4, "streams": "stderr"}, node_id="err")
    out = await wire(DockerLogs, {"container": name, "tail": 4, "streams": "stdout"}, node_id="out")
    await until(lambda: len(both.sent) == 3 and len(err.sent) == 2 and len(out.sent) == 2)
    await asyncio.sleep(0.3)
    assert [(m["stream"], m["payload"]) for _, m in both.sent] == [("stderr", "e3"), ("stdout", "4"), ("stderr", "e4")]
    assert [m["payload"] for _, m in err.sent] == ["e3", "e4"]
    assert [m["payload"] for _, m in out.sent] == ["3", "4"]


async def test_logs_of_a_tty_container(wire, boxes) -> None:
    name = await boxes("tty", cmd=["sh", "-c", "sleep 0.5; echo out; echo err >&2; sleep 3600"], tty=True)
    h = await wire(DockerLogs, {"container": name})
    await until(lambda: len(h.sent) >= 2)
    assert [(m["stream"], m["payload"]) for _, m in h.sent] == [("stdout", "out"), ("stdout", "err")]  # one stream


async def test_logs_wait_for_a_container_to_exist(wire, boxes, run_id) -> None:
    h = await wire(DockerLogs, {"container": f"wftest-{run_id}-late"})
    await until(lambda: color(h) == "red")
    assert "no container named" in h.status["text"]
    await boxes("late", cmd=["sh", "-c", "echo hello; sleep 3600"])
    await until(lambda: [m["payload"] for _, m in h.sent] == ["hello"], 10)


async def test_logs_of_a_stopped_container(wire, boxes) -> None:
    name = await boxes("stopped", start=False)
    h = await wire(DockerLogs, {"container": name})
    await until(lambda: color(h) == "grey")
    assert h.status["text"] == f"{name} stopped: waiting for it to start"


async def test_logs_long_lines_are_cut(wire, boxes, monkeypatch) -> None:
    monkeypatch.setattr(DockerLogs, "MAX_LINE", 1000)
    name = await boxes("long", cmd=["sh", "-c", "sleep 0.5; head -c 2500 /dev/zero | tr '\\0' x; echo; sleep 3600"])
    h = await wire(DockerLogs, {"container": name})
    await until(lambda: sum(len(m["payload"]) for _, m in h.sent) >= 2500, 10)
    assert [len(m["payload"]) for _, m in h.sent] == [1000, 1000, 500]


# ---------------------------------------------------------------------------------------------- exec


async def test_exec(wire, boxes) -> None:
    name = await boxes("exec")
    h = await wire(DockerExec, {"container": name, "command": "sh -c 'echo out; echo err >&2; exit 3'"})
    await h.input({"payload": "x", "topic": "t"})
    assert payloads(h, 0) == ["out\n"] and payloads(h, 1) == ["err\n"] and payloads(h, 2) == [3]
    assert h.sent[0][1]["topic"] == "t" and h.status == {"color": "red", "text": "exit 3"}


async def test_exec_options(wire, boxes) -> None:
    name = await boxes("exopt")
    h = await wire(
        DockerExec,
        {
            "container": "x",
            "command": "echo $PWD $(id -u)",
            "shell": True,
            "append_payload": True,
            "user": "1000",
            "workdir": "/tmp",
        },
    )
    await h.input({"container": name, "payload": "; echo injected"})
    assert payloads(h, 0) == ["/tmp 1000 ; echo injected\n"] and payloads(h, 1) == [] and payloads(h, 2) == [0]
    plain = await wire(DockerExec, {"container": name, "command": "echo", "append_payload": True}, node_id="p")
    await plain.input({"payload": {"a": 1}})
    assert payloads(plain, 0) == ['{"a": 1}\n'] and plain.status == {"color": "green", "text": "exit 0"}


async def test_exec_missing_command_and_timeout(wire, boxes) -> None:
    name = await boxes("exerr")
    h = await wire(DockerExec, {"container": name, "command": "no-such-program"})
    await h.input({})
    assert payloads(h, 2) == [127] or payloads(h, 2) == [126]
    slow = await wire(DockerExec, {"container": name, "command": "sleep 5", "timeout": 0.3}, node_id="s")
    with pytest.raises(DockerFailure, match=r"still running after 0\.3 s"):
        await slow.input({})
    assert slow.node._running == 0


async def test_exec_in_a_stopped_container(wire, boxes) -> None:
    name = await boxes("exstop", start=False)
    h = await wire(DockerExec, {"container": name, "command": "true"})
    with pytest.raises(DockerFailure, match="not running"):
        await h.input({})


# ---------------------------------------------------------------------------------------------- pull


@pytest.mark.network
async def test_pull_up_to_date(wire) -> None:
    h = await wire(DockerPull, {"image": "busybox"})
    await h.input({"topic": "t"})
    p = payloads(h)[-1]
    assert p["image"] == "busybox:latest" and p["updated"] is False and p["id"] == p["previous"] and len(p["id"]) == 12
    assert h.status == {"color": "green", "text": "busybox:latest up to date"}


@pytest.mark.network
async def test_pull_errors(wire) -> None:
    h = await wire(DockerPull)
    with pytest.raises(DockerFailure, match="no image given"):
        await h.input({})
    with pytest.raises(DockerFailure, match="pull wirefly-no-such/image-really:latest"):
        await h.input({"image": "wirefly-no-such/image-really"})
    assert color(h) == "red"


# ---------------------------------------------------------------------------------------------- run


async def test_run_a_job(wire, docker) -> None:
    h = await wire(
        DockerRun,
        {"image": "busybox", "command": "sh -c 'echo $GREETING; echo oops >&2; exit 2'", "env": "GREETING=hello\n"},
    )
    await h.input({"topic": "job"})
    assert payloads(h, 0) == ["hello\n"] and payloads(h, 1) == ["oops\n"] and payloads(h, 2) == [2]
    assert h.sent[-1][1]["timedOut"] is False and h.sent[-1][1]["topic"] == "job"
    left = await docker.containers.list(all=True, filters='{"label": ["wirefly.node=n1"]}')
    assert left == []


async def test_run_payload_shell_keep_and_timeout(wire, docker) -> None:
    h = await wire(
        DockerRun,
        {"image": "busybox", "command": "echo", "shell": True, "append_payload": True, "remove": False},
        node_id="keep",
    )
    try:
        await h.input({"payload": "$(id) ;x"})
        assert payloads(h, 0) == ["$(id) ;x\n"]
        kept = await docker.containers.list(all=True, filters='{"label": ["wirefly.node=keep"]}')
        assert len(kept) == 1
    finally:
        for c in await docker.containers.list(all=True, filters='{"label": ["wirefly.node=keep"]}'):
            await c.delete(force=True)
    slow = await wire(DockerRun, {"image": "busybox", "command": "sleep 30", "timeout": 0.5}, node_id="slow")
    await slow.input({})
    assert slow.sent[-1][1]["timedOut"] is True and payloads(slow, 2) == [137]
    assert await docker.containers.list(all=True, filters='{"label": ["wirefly.node=slow"]}') == []


async def test_run_cut_short_is_removed(wire, docker) -> None:
    h = await wire(DockerRun, {"image": "busybox", "command": "sleep 30", "remove": False}, node_id="cut")
    task = asyncio.create_task(h.input({}))
    await until(lambda: h.node._running == 1)
    await asyncio.sleep(1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    left = await docker.containers.list(all=True, filters='{"label": ["wirefly.node=cut"]}')
    assert left == []


async def test_run_with_a_name(wire, docker, run_id) -> None:
    name = f"wftest-{run_id}-named"
    h = await wire(DockerRun, {"image": "busybox", "command": "sleep 2", "container_name": name})
    first = asyncio.create_task(h.input({}))
    await until(lambda: h.node._running == 1)
    await asyncio.sleep(0.5)
    assert (await (await docker.containers.get(name)).show())["State"]["Running"]
    with pytest.raises(DockerFailure, match="already in use"):
        await h.input({})
    await first
    assert payloads(h, 2) == [0] and h.node._running == 0


def test_run_name_rules() -> None:
    with pytest.raises(ValidationError):
        DockerRun.Config.model_validate({"image": "busybox", "container_name": "-bad name"})


async def test_run_image_entrypoint_arguments(wire) -> None:
    h = await wire(DockerRun, {"image": "busybox", "append_payload": True})
    await h.input({"payload": "true"})  # no command: the payload alone becomes the command
    assert payloads(h, 2) == [0]


# ---------------------------------------------------------------------------------------------- widget


async def test_widget_lists_and_acts(wire, boxes, run_id, docker) -> None:
    up = await boxes("wa")
    down = await boxes("wb", start=False)
    h = await wire(DockerContainersWidget, {"with_label": f"{LABEL}={run_id}"})
    await until(lambda: [c["name"] for c in h.node.ui.value["containers"]] == [up, down])
    v = h.node.ui.value
    assert v["connected"] is True and v["buttons"] is True and v["error"] is None
    assert v["containers"][0]["state"] == "running" and set(v["containers"][0]) == {
        "name",
        "id",
        "image",
        "state",
        "status",
        "health",
        "ports",
        "busy",
    }

    await h.widget({"action": "start", "container": down})
    assert h.sent[-1][1]["payload"] == {"action": "start", "container": down} and h.sent[-1][1]["topic"] == down
    assert [c["state"] for c in h.node.ui.value["containers"]] == ["running", "running"]

    # the list follows events from elsewhere
    await (await docker.containers.get(up)).kill()
    await until(lambda: h.node.ui.value["containers"][0]["state"] == "exited")


async def test_widget_refuses_what_it_does_not_show(wire, boxes, run_id) -> None:
    other = await boxes("wother")
    h = await wire(DockerContainersWidget, {"container": f"wftest-{run_id}-wshown"})
    await until(lambda: h.node.ui.value["connected"])
    with pytest.raises(DockerFailure, match="not one of the containers"):
        await h.widget({"action": "stop", "container": other})
    for junk in (None, "stop", {"action": "rm", "container": other}, {"action": "stop", "container": 3}):
        await h.widget(junk)
    assert h.sent == []


async def test_widget_read_only(wire, boxes, run_id, docker) -> None:
    name = await boxes("wro")
    h = await wire(DockerContainersWidget, {"container": name, "buttons": False})
    await until(lambda: h.node.ui.value["containers"])
    assert h.node.ui.value["buttons"] is False
    await h.widget({"action": "stop", "container": name})
    assert h.sent == [] and (await (await docker.containers.get(name)).show())["State"]["Running"]


async def test_widget_shows_a_lost_connection(wire, host) -> None:
    h = await wire(DockerContainersWidget)
    await until(lambda: h.node.ui.value["connected"])
    host.node.connection._set(False, "disconnected: gone")
    assert h.node.ui.value["connected"] is False and h.node.ui.value["error"] == "disconnected: gone"
