"""A container's output as it comes, with which stream each piece is from.

aiodocker merges stdout and stderr; asking Docker for each stream on its own is no better: its `tail`
counts lines over both streams before keeping one, and gives nothing at all on some versions. So one
request for both streams, and the frames read here (8-byte header: stream, then length).
"""

from __future__ import annotations

import asyncio
import codecs
import struct
from collections.abc import AsyncIterator

import aiodocker
import aiohttp

STREAMS = {1: "stdout", 2: "stderr"}
FOREVER = aiohttp.ClientTimeout(total=None, sock_read=None, sock_connect=30)


async def follow(
    docker: aiodocker.Docker,
    cid: str,
    *,
    tty: bool,
    tail: int | None = None,
    since: str | None = None,
    follow: bool = True,
) -> AsyncIterator[tuple[str, str]]:
    """(stream, text) pieces of the container's output, decoded as UTF-8, until it stops."""
    params: dict[str, str] = {"stdout": "1", "stderr": "1", "follow": "1" if follow else "0"}
    if since is not None:
        params["since"] = since
    else:
        params["tail"] = "all" if tail is None else str(tail)
    decoders = {name: codecs.getincrementaldecoder("utf-8")("replace") for name in STREAMS.values()}
    async with docker._query(f"containers/{cid}/logs", params=params, timeout=FOREVER) as response:
        content = response.content
        try:
            if tty:  # one raw stream: everything is stdout
                async for chunk in content.iter_any():
                    if text := decoders["stdout"].decode(chunk):
                        yield "stdout", text
            else:
                while True:
                    kind, length = struct.unpack(">BxxxL", await content.readexactly(8))
                    data = await content.readexactly(length) if length else b""
                    name = STREAMS.get(kind)
                    if name is not None and (text := decoders[name].decode(data)):
                        yield name, text
        except (asyncio.IncompleteReadError, aiohttp.ClientConnectionError):
            pass  # the end of the output, or of the connection
    for name, decoder in decoders.items():
        if text := decoder.decode(b"", final=True):
            yield name, text


class Lines:
    """Pieces of text in, whole lines out (one buffer per stream); lines longer than `limit` are cut."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.pending: dict[str, str] = {}

    def feed(self, stream: str, text: str) -> list[str]:
        buf = self.pending.get(stream, "") + text
        *lines, buf = buf.split("\n")
        out = [piece for line in lines for piece in self._cut(line.removesuffix("\r"))]
        while len(buf) > self.limit:
            out.append(buf[: self.limit])
            buf = buf[self.limit :]
        self.pending[stream] = buf
        return out

    def flush(self) -> list[tuple[str, str]]:
        """The unfinished lines (the output ended without a newline)."""
        out = [(s, b.removesuffix("\r")) for s, b in self.pending.items() if b]
        self.pending.clear()
        return out

    def _cut(self, line: str) -> list[str]:
        if len(line) <= self.limit:
            return [line]
        return [line[i : i + self.limit] for i in range(0, len(line), self.limit)]
