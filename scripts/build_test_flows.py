"""Writes examples/tests: the test flows of the pack, run in a real Wirefly (tests/test_flows.py).

Each check is a small flow: what starts it (an inject, sometimes a delay), the node under test, a Function
gathering what comes out (messages, errors, statuses) and deciding after SETTLE seconds, a Light on the Tests
page, and a link to the Summary tab that counts them. A busybox container, `wirefly-tests-box`, runs during
the tests for the checks to look at: started by a Docker run node, killed at BOX_KILL seconds.

    uv run python scripts/build_test_flows.py
"""

from __future__ import annotations

import re
import shutil
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent / "examples" / "tests"
CHANNEL = "docker-tests-results"
BOX = "wirefly-tests-box"
BOX_KILL = 12  # seconds after the start: the box is killed (the Events check waits for its death)
LOOK = 4  # seconds after the start: the checks that look at the running box


@dataclass
class Check:
    tab: str
    label: str
    verdict: str  # body of verdict(msgs) -> (ok, shown)
    node: dict[str, Any]  # the node under test (id set here)
    payload: Any = None  # the inject's payload (JSON), None: no inject (the node starts by itself)
    delay: float = 0  # seconds between the inject and the node
    outputs: list[int] = field(default_factory=lambda: [0])  # outputs of the node fed to the check
    catch: bool = False  # errors of the node go to the check
    status: bool = False  # statuses of the node go to the check
    settle: float = 1.0

    @property
    def slug(self) -> str:
        return re.sub(r"[^a-z0-9]+", "-", self.label.lower()).strip("-")


TABS = {
    "host": ("Host", "The Docker host node, on this machine's Docker. The other tabs use it through a shortcut."),
    "box": ("Box", f"Runs `{BOX}` (busybox, a tick a second) for the other checks, and kills it at {BOX_KILL} s."),
    "watch": ("Watch", "Events and logs of the box, followed from before it starts until its death."),
    "read": ("Read", f"Lists, inspects and measures the box at {LOOK} s, while it runs."),
    "act": ("Act", "Runs commands in the box, pauses it, and acts on a container that does not exist."),
    "jobs": ("Jobs", "One-shot containers (Docker run) and a pull."),
}

CHECKS = [
    Check(
        "host",
        "Connects",
        "texts = [m['status']['text'] for m in msgs]\n"
        "return any(t.startswith('connected · Docker ') for t in texts), texts",
        {"type": "docker-host", "config": {"name": "This machine"}},
        status=True,
        settle=3,
    ),
    # ---- the box
    Check(
        "box",
        "Run: the box until it is killed",
        "out = {m.get('_out'): m['payload'] for m in msgs}\n"
        "return out.get(0, '').startswith('ready\\ntick 0') and out.get(2) == 137, out",
        {
            "type": "docker-run",
            "config": {
                "name": "the box",
                "image": "busybox",
                "container_name": BOX,
                "timeout": 60,
                "command": "sh -c 'echo ready; i=0; while true; do echo tick $i; i=$((i+1)); sleep 1; done'",
            },
        },
        payload="go",
        delay=0.5,
        outputs=[0, 1, 2],
        settle=1,
    ),
    Check(
        "box",
        "Container: kill",
        "p = msgs[0]['payload']\nreturn p['state'] == 'exited' and p['exitCode'] == 137 and msgs[0]['action'] == 'kill', "
        "{k: p.get(k) for k in ('state', 'exitCode')}",
        {"type": "docker-container", "config": {"name": "kill the box", "container": BOX, "action": "kill"}},
        payload="go",
        delay=BOX_KILL,
    ),
    # ---- events and logs
    Check(
        "watch",
        "Events: start, then die",
        "acts = [(m['payload']['action'], m['payload'].get('exitCode')) for m in msgs]\n"
        "names = {m['topic'] for m in msgs}\n"
        "return ('start', None) in acts and ('die', 137) in acts and names == {'" + BOX + "'}, acts",
        {"type": "docker-events", "config": {"label": "wirefly.node=box-run-the-box-until-it-is-killed-node"}},
        settle=BOX_KILL + 2,
    ),
    Check(
        "watch",
        "Logs: one message per line",
        "lines = [(m['stream'], m['payload']) for m in msgs]\n"
        "return lines[:3] == [('stdout', 'ready'), ('stdout', 'tick 0'), ('stdout', 'tick 1')] "
        "and all(m['topic'] == '" + BOX + "' for m in msgs), lines[:4]",
        {"type": "docker-logs", "config": {"container": BOX}},
        settle=3,
    ),
    # ---- read
    Check(
        "read",
        "Containers: list",
        "p = msgs[0]['payload']\nreturn [(c['name'], c['state'], c['image']) for c in p] == "
        "[('" + BOX + "', 'running', 'busybox:latest')], p",
        {"type": "docker-containers", "config": {"container": "wirefly-tests-*"}},
        payload="go",
        delay=LOOK,
    ),
    Check(
        "read",
        "Containers: inspect",
        "p = msgs[0]['payload']\nreturn p['running'] and p['name'] == '" + BOX + "' and p['startedAt'] "
        "and p['labels'].get('wirefly.node', '').startswith('box-run'), p",
        {"type": "docker-containers", "config": {"mode": "inspect", "container": BOX}},
        payload="go",
        delay=LOOK,
    ),
    Check(
        "read",
        "Stats: measures the box",
        "p = msgs[0]['payload']\nreturn len(msgs) == 1 and msgs[0]['topic'] == '" + BOX + "' and p['memory'] > 0 "
        "and p['pids'] >= 1 and p['cpu'] >= 0, p",
        {"type": "docker-stats", "config": {"container": BOX}},
        payload="go",
        delay=LOOK,
        settle=2,
    ),
    # ---- act
    Check(
        "act",
        "Exec: a shell command",
        "out = {m.get('_out'): m['payload'] for m in msgs}\nreturn out == {0: '42\\n', 2: 0}, out",
        {"type": "docker-exec", "config": {"container": BOX, "command": "echo $((6*7))", "shell": True}},
        payload="go",
        delay=LOOK,
        outputs=[0, 1, 2],
    ),
    Check(
        "act",
        "Exec: a missing program",
        "out = {m.get('_out'): m['payload'] for m in msgs}\nreturn out.get(2) in (126, 127), out",
        {"type": "docker-exec", "config": {"container": BOX, "command": "no-such-program"}},
        payload="go",
        delay=LOOK,
        outputs=[0, 1, 2],
    ),
    Check(
        "act",
        "Container: pause",
        "p = msgs[0]['payload']\nreturn p['state'] == 'paused', p['state']",
        {"type": "docker-container", "config": {"container": BOX, "action": "pause"}},
        payload="go",
        delay=LOOK + 2,
    ),
    Check(
        "act",
        "Container: unpause",
        "p = msgs[0]['payload']\nreturn p['state'] == 'running', p['state']",
        {"type": "docker-container", "config": {"container": BOX, "action": "unpause"}},
        payload="go",
        delay=LOOK + 3,
    ),
    Check(
        "act",
        "Container: one that does not exist",
        "shown = [m.get('error', {}).get('message', 'no error') for m in msgs]\n"
        "return len(msgs) == 1 and 'no container named' in shown[0], shown",
        {"type": "docker-container", "config": {"container": "wirefly-tests-nobody", "action": "restart"}},
        payload="go",
        outputs=[],
        catch=True,
    ),
    # ---- jobs
    Check(
        "jobs",
        "Run: output and exit code",
        "out = {m.get('_out'): m['payload'] for m in msgs}\nreturn out == {0: 'hi\\n', 1: 'oops\\n', 2: 3}, out",
        {"type": "docker-run", "config": {"image": "busybox", "command": "sh -c 'echo hi; echo oops >&2; exit 3'"}},
        payload="go",
        outputs=[0, 1, 2],
    ),
    Check(
        "jobs",
        "Run: timeout",
        "last = msgs[-1]\nreturn last['payload'] == 137 and last['timedOut'] is True, (last['payload'], last['timedOut'])",
        {"type": "docker-run", "config": {"image": "busybox", "command": "sleep 30", "timeout": 1}},
        payload="go",
        outputs=[2],
        settle=0.5,
    ),
    Check(
        "jobs",
        "Pull: busybox",
        "p = msgs[0]['payload']\nreturn p['image'] == 'busybox:latest' and len(p['id'] or '') == 12, p",
        {"type": "docker-pull", "config": {"image": "busybox"}},
        payload="go",
    ),
]

CHECK_CODE = """\
import asyncio

LABEL = {label!r}
SETTLE = {settle!r}  # seconds to wait after the first message, for the ones that follow


def verdict(msgs):
{verdict}


MSGS = []  # not in the context, which is kept: the code runs afresh at each start, so a restart runs the check again
RUN = {{}}  # the pending verdict


async def decide(send):
    await asyncio.sleep(SETTLE)
    msgs = MSGS[:]
    try:
        ok, shown = verdict(msgs)
    except Exception as exc:  # a message of the wrong shape fails the check
        ok, shown = False, f"{{type(exc).__name__}}: {{exc}}"
    ok = bool(ok)
    node.status("green" if ok else "red", "as expected" if ok else f"got {{shown!r}}"[:120])
    await send({{"payload": shown, "ok": ok, "topic": LABEL}})


def on_message(msg, send):
    MSGS.append(msg)
    if len(MSGS) == 1:
        RUN["task"] = asyncio.ensure_future(decide(send))
"""

TAG_CODE = '''\
def on_message(msg, send):
    """Marks which output of the node under test the message came from."""
    msg["_out"] = {out}
    return msg
'''

SUMMARY_CODE = '''\
TOTAL = {total}


def on_message(msg, send):
    """Counts the results of the checks (one per Light of the Tests page)."""
    results = context.get("results", {{}})
    results[msg["topic"]] = bool(msg.get("ok"))
    context.set("results", results)
    failed = sorted(k for k, ok in results.items() if not ok)
    passed = sum(results.values())
    ok = passed == TOTAL
    text = f"{{passed}}/{{TOTAL}} passed"
    if failed:
        text += " — failed: " + ", ".join(failed)
    elif len(results) < TOTAL:
        text += f" — {{TOTAL - len(results)}} waiting"
    node.status("green" if ok else ("red" if failed else "blue"), text[:120])
    return {{"payload": text, "ok": ok, "topic": "All tests"}}
'''


def node(id_: str, type_: str, x: int, y: int, config: dict[str, Any] | None = None, wires=None, **extra) -> dict:
    n = {"id": id_, "type": type_, "x": x, "y": y, "config": config or {}, "wires": wires if wires is not None else []}
    n.update(extra)
    return n


def build() -> None:
    if ROOT.exists():
        shutil.rmtree(ROOT)
    flows_dir = ROOT / "flows"
    flows_dir.mkdir(parents=True)
    host_id = "host-connects-node"
    layouts = [
        {"id": "docker-summary-light", "x": 0, "y": 0, "w": 3, "h": 1},
        {"id": "docker-summary-text", "x": 3, "y": 0, "w": 9, "h": 1},
    ]
    order = ["docker-summary"]

    for tab, (title, about) in TABS.items():
        (flows_dir / tab).mkdir()
        nodes = [
            node(f"{tab}-about", "comment", 0, -90, {"name": title, "text": about}),
            node(f"{tab}-report", "link-out", 1380, -90, {"name": "to the summary", "channel": CHANNEL}),
        ]
        if tab != "host":
            nodes.append(node(f"{tab}-host", "server-ref", 0, -200, {"server": host_id}))
        y = 0
        for c in [c for c in CHECKS if c.tab == tab]:
            base = f"{tab}-{c.slug}"
            label = f"{title} · {c.label}"
            check_id, light_id, nut = f"{base}-check", f"{base}-light", f"{base}-node"
            (flows_dir / tab / f"{base}-check.py").write_text(
                CHECK_CODE.format(label=label, settle=float(c.settle), verdict=textwrap.indent(c.verdict, "    "))
            )
            nodes.append(
                node(
                    check_id,
                    "function",
                    920,
                    y,
                    {"name": f"check: {c.label}", "code": {"$file": f"{tab}/{base}-check.py"}},
                    [[light_id, f"{tab}-report"]],
                )
            )
            nodes.append(
                node(
                    light_id, "ui-light", 1150, y, {"name": c.label, "group": "Tests", "label": label, "property": "ok"}
                )
            )
            layouts.append(
                {"id": light_id, "x": 3 * (len(layouts) - 2) % 12, "y": 1 + (len(layouts) - 2) // 4, "w": 3, "h": 1}
            )

            node_wires: list[list[str]] = []
            n_outputs = {"docker-run": 3, "docker-exec": 3}.get(
                c.node["type"], 0 if c.node["type"] == "docker-host" else 1
            )
            for out in range(n_outputs):
                if out not in c.outputs:
                    node_wires.append([])
                elif len(c.outputs) == 1:
                    node_wires.append([check_id])
                else:  # several outputs: tag each one, the check tells them apart
                    tag = f"{base}-out{out}"
                    (flows_dir / tab / f"{tag}.py").write_text(TAG_CODE.format(out=out))
                    nodes.append(
                        node(
                            tag,
                            "function",
                            690,
                            y + 50 * out,
                            {"name": f"output {out + 1}", "code": {"$file": f"{tab}/{tag}.py"}},
                            [[check_id]],
                        )
                    )
                    node_wires.append([tag])
            under_test = node(nut, c.node["type"], 460, y, {"name": c.label, **c.node.get("config", {})}, node_wires)
            if c.node["type"] != "docker-host":
                under_test["uses"] = {"host": f"{tab}-host"}
            nodes.append(under_test)

            if c.payload is not None:
                inject_to = nut
                if c.delay:
                    delay_id = f"{base}-wait"
                    nodes.append(
                        node(delay_id, "delay", 230, y, {"name": f"{c.delay:g} s", "seconds": c.delay}, [[nut]])
                    )
                    inject_to = delay_id
                nodes.append(
                    node(
                        f"{base}-in",
                        "inject",
                        0,
                        y,
                        {"name": c.label, "once": True, "payload": f'"{c.payload}"'},
                        [[inject_to]],
                    )
                )
            if c.catch:
                nodes.append(
                    node(
                        f"{base}-error", "catch", 690, y + 60, {"scope": "selected nodes", "nodes": [nut]}, [[check_id]]
                    )
                )
            if c.status:
                nodes.append(
                    node(
                        f"{base}-status",
                        "status",
                        690,
                        y + 60,
                        {"scope": "selected nodes", "nodes": [nut]},
                        [[check_id]],
                    )
                )
            y += 160 if len(c.outputs) > 1 else 140

        if tab == "read":  # the widget, on the Tests page beside the lights
            nodes.append(
                node(
                    "read-widget",
                    "docker-containers-widget",
                    0,
                    y,
                    {
                        "name": "the test containers",
                        "group": "Tests",
                        "label": "Test containers",
                        "container": "wirefly-tests-*",
                    },
                    [[]],
                    uses={"host": "read-host"},
                )
            )
        flow = {"id": tab, "label": title, "nodes": nodes}
        (flows_dir / f"{tab}.yaml").write_text(yaml.safe_dump(flow, sort_keys=False, allow_unicode=True, width=110))
        order.append(tab)

    total = len(CHECKS)
    (flows_dir / "docker-summary").mkdir()
    (flows_dir / "docker-summary" / "docker-summary-count.py").write_text(SUMMARY_CODE.format(total=total))
    summary = {
        "id": "docker-summary",
        "label": "Summary",
        "nodes": [
            node(
                "docker-summary-about",
                "comment",
                0,
                -90,
                {"name": "Summary", "text": f"Every check reports here through the link channel `{CHANNEL}`."},
            ),
            node(
                "docker-summary-in",
                "link-in",
                0,
                0,
                {"name": "results", "channel": CHANNEL},
                [["docker-summary-count"]],
            ),
            node(
                "docker-summary-count",
                "function",
                230,
                0,
                {"name": "count the results", "code": {"$file": "docker-summary/docker-summary-count.py"}},
                [["docker-summary-light", "docker-summary-text"]],
            ),
            node(
                "docker-summary-light",
                "ui-light",
                460,
                0,
                {"name": "All tests", "group": "Tests", "label": "All tests", "property": "ok"},
            ),
            node("docker-summary-text", "ui-text", 460, 90, {"name": "Results", "group": "Tests", "label": "Results"}),
        ],
    }
    (flows_dir / "docker-summary.yaml").write_text(
        yaml.safe_dump(summary, sort_keys=False, allow_unicode=True, width=110)
    )

    rows = 1 + (total + 3) // 4
    layouts.append({"id": "read-widget", "x": 0, "y": rows, "w": 12, "h": 4})
    (ROOT / "dashboard.yaml").write_text(
        yaml.safe_dump({"pages": ["Tests"], "layouts": {"Tests": layouts}}, sort_keys=False)
    )
    (ROOT / "wirefly.yaml").write_text(yaml.safe_dump({"name": "docker-tests", "flows": order}, sort_keys=False))
    print(f"{total} checks in {len(order)} tabs → {ROOT}")


if __name__ == "__main__":
    build()
