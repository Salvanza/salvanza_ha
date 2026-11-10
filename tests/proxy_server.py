"""A fault proxy in front of the test PBS, for the real-Home-Assistant tests. Run on the Mint VM:
    python tests/proxy_server.py <pbs-host> <pbs-port> <listen-port> <control-port>
The proxy listens on every interface (the HA test VM connects to it); the control API only on 127.0.0.1:
    curl -s -XPOST localhost:<control>/set -d '{"cut_up_after": 1000000}'     set faults (any FaultProxy attribute)
    curl -s -XPOST localhost:<control>/heal                                   clear the faults
    curl -s -XPOST localhost:<control>/kill                                   abort every open connection
    curl -s localhost:<control>/stats                                         bytes and connections seen so far"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from faultproxy import FaultProxy  # noqa: E402


async def main() -> None:
    up_host, up_port, listen_port, control_port = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
    proxy = FaultProxy(up_host, up_port, listen="0.0.0.0")
    proxy.fixed_port = listen_port
    await proxy.start()

    async def control(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode().split("\r\n")
            method, path, _ = lines[0].split(" ", 2)
            hdr = {k.lower(): v for k, v in (ln.split(": ", 1) for ln in lines[1:] if ": " in ln)}
            body = b""
            if "content-length" in hdr:
                body = await reader.readexactly(int(hdr["content-length"]))
            out: object = {"ok": True}
            if path == "/set":
                for k, v in json.loads(body or b"{}").items():
                    setattr(proxy, k, v)
                proxy.reset_counters()
            elif path == "/heal":
                proxy.heal()
                proxy.reset_counters()
            elif path == "/kill":
                proxy.kill_all()
            elif path == "/stats":
                out = {"up": proxy.up_bytes, "down": proxy.down_bytes, "connections": proxy.connections}
            payload = json.dumps(out).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(payload) + payload)
            await writer.drain()
        except Exception:  # noqa: BLE001
            pass
        finally:
            writer.close()

    srv = await asyncio.start_server(control, "127.0.0.1", control_port)
    print(f"proxy :{listen_port} -> {up_host}:{up_port}, control 127.0.0.1:{control_port}", flush=True)
    async with srv:
        await asyncio.Event().wait()


asyncio.run(main())
