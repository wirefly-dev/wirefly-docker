import asyncio

LABEL = 'Watch · Logs: one message per line'
SETTLE = 3.0  # seconds to wait after the first message, for the ones that follow


def verdict(msgs):
    lines = [(m['stream'], m['payload']) for m in msgs]
    return lines[:3] == [('stdout', 'ready'), ('stdout', 'tick 0'), ('stdout', 'tick 1')] and all(m['topic'] == 'wirefly-tests-box' for m in msgs), lines[:4]


MSGS = []  # not in the context, which is kept: the code runs afresh at each start, so a restart runs the check again
RUN = {}  # the pending verdict


async def decide(send):
    await asyncio.sleep(SETTLE)
    msgs = MSGS[:]
    try:
        ok, shown = verdict(msgs)
    except Exception as exc:  # a message of the wrong shape fails the check
        ok, shown = False, f"{type(exc).__name__}: {exc}"
    ok = bool(ok)
    node.status("green" if ok else "red", "as expected" if ok else f"got {shown!r}"[:120])
    await send({"payload": shown, "ok": ok, "topic": LABEL})


def on_message(msg, send):
    MSGS.append(msg)
    if len(MSGS) == 1:
        RUN["task"] = asyncio.ensure_future(decide(send))
