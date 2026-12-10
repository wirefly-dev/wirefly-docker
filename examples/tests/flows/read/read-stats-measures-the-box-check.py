import asyncio

LABEL = 'Read · Stats: measures the box'
SETTLE = 2.0  # seconds to wait after the first message, for the ones that follow


def verdict(msgs):
    p = msgs[0]['payload']
    return len(msgs) == 1 and msgs[0]['topic'] == 'wirefly-tests-box' and p['memory'] > 0 and p['pids'] >= 1 and p['cpu'] >= 0, p


async def decide(send):
    await asyncio.sleep(SETTLE)
    msgs = context.get("msgs")
    try:
        ok, shown = verdict(msgs)
    except Exception as exc:  # a message of the wrong shape fails the check
        ok, shown = False, f"{type(exc).__name__}: {exc}"
    ok = bool(ok)
    node.status("green" if ok else "red", "as expected" if ok else f"got {shown!r}"[:120])
    await send({"payload": shown, "ok": ok, "topic": LABEL})


def on_message(msg, send):
    msgs = context.get("msgs", []) + [msg]
    context.set("msgs", msgs)
    if len(msgs) == 1:
        context.set("task", asyncio.ensure_future(decide(send)))
