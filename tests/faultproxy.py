"""A TCP proxy that sits between the client and a PBS (the fake one, or a real one) and breaks the
connection in controlled ways. TLS passes through untouched, so the pinned fingerprint still matches.

Faults (set any, call heal() to clear them all):
  cut_up_after / cut_down_after   close both sockets once that many bytes went that way (total, all connections)
  stall_up_after / stall_down_after  stop forwarding after that many bytes but keep the sockets open (a hung link)
  rate                            bytes per second limit per direction (a slow link)
  latency                         seconds added before every forwarded block
  refuse                          close new connections at once
  blackhole                       accept new connections and never answer
  reset                           abort() instead of a clean close when a cut fires (sends RST)
"""

from __future__ import annotations

import asyncio
import contextlib


class FaultProxy:
    def __init__(self, upstream_host: str, upstream_port: int, listen: str = "127.0.0.1"):
        self.upstream = (upstream_host, upstream_port)
        self.listen = listen
        self.host = "127.0.0.1"
        self.port = 0
        self._server: asyncio.AbstractServer | None = None
        self._pairs: list[tuple[asyncio.StreamWriter, asyncio.StreamWriter]] = []
        self.up_bytes = 0
        self.down_bytes = 0
        self.connections = 0
        self.heal()

    def heal(self) -> None:
        self.cut_up_after: int | None = None
        self.cut_down_after: int | None = None
        self.stall_up_after: int | None = None
        self.stall_down_after: int | None = None
        self.rate: int | None = None
        self.latency = 0.0
        self.refuse = False
        self.blackhole = False
        self.reset = False

    def reset_counters(self) -> None:
        self.up_bytes = 0
        self.down_bytes = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._accept, self.listen, getattr(self, "fixed_port", 0))
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self.kill_all()
        if self._server:
            self._server.close()
            await self._server.wait_closed()

    def kill_all(self) -> None:
        for a, b in self._pairs:
            for w in (a, b):
                with contextlib.suppress(Exception):
                    w.transport.abort()
        self._pairs.clear()

    async def _accept(self, creader: asyncio.StreamReader, cwriter: asyncio.StreamWriter) -> None:
        self.connections += 1
        if self.refuse:
            cwriter.transport.abort()
            return
        if self.blackhole:
            try:
                await creader.read()  # never answers; ends when the client gives up
            finally:
                cwriter.close()
            return
        try:
            sreader, swriter = await asyncio.open_connection(*self.upstream)
        except OSError:
            cwriter.transport.abort()
            return
        pair = (cwriter, swriter)
        self._pairs.append(pair)
        up = asyncio.create_task(self._pipe(creader, swriter, "up"))
        down = asyncio.create_task(self._pipe(sreader, cwriter, "down"))
        try:
            await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (up, down):
                t.cancel()
            for w in pair:
                with contextlib.suppress(Exception):
                    w.close()
            if pair in self._pairs:
                self._pairs.remove(pair)

    async def _pipe(self, r: asyncio.StreamReader, w: asyncio.StreamWriter, way: str) -> None:
        try:
            while True:
                data = await r.read(16384)
                if not data:
                    return
                if self.latency:
                    await asyncio.sleep(self.latency)
                if self.rate:
                    await asyncio.sleep(len(data) / self.rate)
                cut = self.cut_up_after if way == "up" else self.cut_down_after
                stall = self.stall_up_after if way == "up" else self.stall_down_after
                have = self.up_bytes if way == "up" else self.down_bytes
                if stall is not None and have + len(data) > stall:
                    keep = max(0, stall - have)
                    if keep:
                        w.write(data[:keep])
                        await w.drain()
                    await asyncio.Event().wait()  # hung: nothing more goes through, sockets stay open
                if cut is not None and have + len(data) > cut:
                    keep = max(0, cut - have)
                    if keep:
                        w.write(data[:keep])
                        with contextlib.suppress(Exception):
                            await w.drain()
                    if self.reset:
                        for pw in self._pairs:
                            for x in pw:
                                with contextlib.suppress(Exception):
                                    x.transport.abort()
                    return
                if way == "up":
                    self.up_bytes += len(data)
                else:
                    self.down_bytes += len(data)
                w.write(data)
                await w.drain()
        except (ConnectionError, OSError, asyncio.CancelledError):
            return
