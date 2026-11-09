"""A small asyncio client for the Proxmox Backup Server backup/reader protocols.

Pure Python (aiohttp for the plain REST calls, h2 for the HTTP/2 protocol that
PBS switches to after an HTTP/1.1 Upgrade), so it runs on every Home Assistant
installation type and CPU.

What it does: store one opaque byte stream as a fixed-index image archive in a
snapshot, list snapshots, read a stream back, delete a snapshot.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import ssl
import struct
import time
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import quote, urlencode, urlsplit

import aiohttp
import h2.config
import h2.connection
import h2.events
import h2.exceptions

CHUNK_SIZE = 4 * 1024 * 1024
BLOB_UNCOMPRESSED = bytes([66, 171, 56, 7, 190, 131, 112, 161])
BLOB_COMPRESSED = bytes([49, 185, 88, 66, 111, 182, 163, 127])
ARCHIVE_NAME = "backup.img.fidx"
META_BLOB = "ha-backup.json.blob"
MANIFEST_BLOB = "index.json.blob"


class PbsError(Exception):
    """Any PBS failure."""


class PbsAuthError(PbsError):
    """Login refused."""


class PbsNotFound(PbsError):
    """Snapshot or archive does not exist."""


@dataclass(frozen=True)
class PbsConfig:
    host: str
    port: int
    datastore: str
    auth_id: str  # user@realm!tokenname
    secret: str
    fingerprint: str | None = None  # sha256, colon or plain hex; None = system CAs
    namespace: str = ""
    backup_id: str = "homeassistant"
    verify_tls: bool = True

    @property
    def base(self) -> str:
        return f"https://{self.host}:{self.port}"

    @property
    def auth_header(self) -> str:
        return f"PBSAPIToken={self.auth_id}:{self.secret}"


def _ssl_context(cfg: PbsConfig) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if cfg.fingerprint:
        # Pinned: the certificate is checked by fingerprint, not by CA chain.
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    elif not cfg.verify_tls:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _check_fingerprint(cfg: PbsConfig, writer: asyncio.StreamWriter) -> None:
    if not cfg.fingerprint:
        return
    der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    got = hashlib.sha256(der).hexdigest()
    want = cfg.fingerprint.replace(":", "").lower()
    if got != want:
        raise PbsError(f"certificate fingerprint mismatch (server has {got})")


async def fetch_fingerprint(host: str, port: int) -> str:
    """The server certificate's SHA-256 fingerprint, colon separated, as PBS shows it."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    _, writer = await asyncio.open_connection(host, port, ssl=ctx, server_hostname=host)
    try:
        der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    finally:
        writer.close()
    h = hashlib.sha256(der).hexdigest()
    return ":".join(h[i : i + 2] for i in range(0, len(h), 2))


def _blob(data: bytes) -> bytes:
    return BLOB_UNCOMPRESSED + struct.pack("<I", zlib.crc32(data) & 0xFFFFFFFF) + data


def _unblob(raw: bytes) -> bytes:
    if len(raw) < 12:
        raise PbsError("short blob")
    magic, payload = raw[:8], raw[12:]
    if magic == BLOB_UNCOMPRESSED:
        if struct.unpack("<I", raw[8:12])[0] != zlib.crc32(payload) & 0xFFFFFFFF:
            raise PbsError("chunk checksum mismatch")
        return payload
    if magic == BLOB_COMPRESSED:
        try:
            import zstandard  # noqa: PLC0415
        except ImportError as err:  # pragma: no cover
            raise PbsError("zstandard needed to read a compressed chunk") from err
        return zstandard.ZstdDecompressor().decompressobj().decompress(payload)
    raise PbsError("encrypted or unknown chunk format (not written by this integration)")


class H2Session:
    """One PBS protocol session: HTTP/1.1 Upgrade, then HTTP/2 on the same socket."""

    def __init__(self, cfg: PbsConfig, protocol: str, path: str, query: dict[str, str]):
        self._cfg = cfg
        self._protocol = protocol
        self._path = path
        self._query = query
        self._reader: asyncio.StreamReader
        self._writer: asyncio.StreamWriter
        self._conn = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
        )
        self._streams: dict[int, dict] = {}
        self._pump: asyncio.Task | None = None
        self._window = asyncio.Event()
        self._lock = asyncio.Lock()  # one request at a time keeps ordering simple
        self._closed = False

    async def open(self) -> None:
        cfg = self._cfg
        self._reader, self._writer = await asyncio.open_connection(
            cfg.host, cfg.port, ssl=_ssl_context(cfg), server_hostname=cfg.host
        )
        _check_fingerprint(cfg, self._writer)
        req = (
            f"GET {self._path}?{urlencode(self._query)} HTTP/1.1\r\n"
            f"Host: {cfg.host}:{cfg.port}\r\n"
            f"Authorization: {cfg.auth_header}\r\n"
            f"Upgrade: {self._protocol}\r\n"
            "Connection: Upgrade\r\n\r\n"
        )
        self._writer.write(req.encode())
        await self._writer.drain()
        head = await self._reader.readuntil(b"\r\n\r\n")
        status_line = head.split(b"\r\n", 1)[0].decode(errors="replace")
        code = int(status_line.split(" ")[1]) if " " in status_line else 0
        if code != 101:
            length = 0
            for line in head.decode(errors="replace").split("\r\n"):
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":", 1)[1])
            body = await self._reader.readexactly(length) if 0 < length < 8192 else b""
            if code in (401, 403):
                raise PbsAuthError(f"{status_line} {body.decode(errors='replace')}")
            if code == 404:
                raise PbsNotFound(f"{status_line} {body.decode(errors='replace')}")
            raise PbsError(f"upgrade refused: {status_line} {body.decode(errors='replace')}")
        self._conn.initiate_connection()
        await self._flush()
        self._pump = asyncio.create_task(self._read_loop())

    async def close(self) -> None:
        self._closed = True
        if self._pump:
            self._pump.cancel()
        try:
            self._writer.close()
            await self._writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass

    async def _flush(self) -> None:
        data = self._conn.data_to_send()
        if data:
            self._writer.write(data)
            await self._writer.drain()

    async def _read_loop(self) -> None:
        try:
            while True:
                data = await self._reader.read(65536)
                if not data:
                    break
                events = self._conn.receive_data(data)
                for ev in events:
                    self._on_event(ev)
                await self._flush()
        except (asyncio.CancelledError, ConnectionError, h2.exceptions.ProtocolError):
            pass
        finally:
            for st in self._streams.values():
                st["done"].set()
            self._window.set()

    def _on_event(self, ev: h2.events.Event) -> None:
        if isinstance(ev, h2.events.ResponseReceived):
            st = self._streams.get(ev.stream_id)
            if st:
                st["status"] = int(dict(ev.headers).get(":status", "0"))
        elif isinstance(ev, h2.events.DataReceived):
            st = self._streams.get(ev.stream_id)
            if st:
                st["body"].extend(ev.data)
            self._conn.acknowledge_received_data(ev.flow_controlled_length, ev.stream_id)
        elif isinstance(ev, (h2.events.StreamEnded, h2.events.StreamReset)):
            st = self._streams.get(ev.stream_id)
            if st:
                st["done"].set()
        elif isinstance(ev, (h2.events.WindowUpdated, h2.events.RemoteSettingsChanged)):
            self._window.set()
        elif isinstance(ev, h2.events.ConnectionTerminated):
            for st in self._streams.values():
                st["done"].set()
            self._window.set()

    async def request(
        self,
        method: str,
        path: str,
        query: dict[str, str] | None = None,
        body: bytes | None = None,
        content_type: str = "application/json; charset=UTF-8",
    ) -> bytes:
        """One request; returns the response body, raises PbsError on a non-200."""
        async with self._lock:
            target = path + (f"?{urlencode(query)}" if query else "")
            headers = [
                (":method", method),
                (":scheme", "https"),
                (":authority", f"{self._cfg.host}:{self._cfg.port}"),
                (":path", target),
            ]
            if body is not None:
                headers += [("content-type", content_type), ("content-length", str(len(body)))]
            sid = self._conn.get_next_available_stream_id()
            st = {"status": 0, "body": bytearray(), "done": asyncio.Event()}
            self._streams[sid] = st
            self._conn.send_headers(sid, headers, end_stream=body is None)
            await self._flush()
            if body is not None:
                view = memoryview(body)
                sent = 0
                while sent < len(body):
                    window = self._conn.local_flow_control_window(sid)
                    n = min(window, self._conn.max_outbound_frame_size, len(body) - sent)
                    if n <= 0:
                        self._window.clear()
                        await asyncio.wait_for(self._window.wait(), 120)
                        if self._closed or st["done"].is_set():
                            raise PbsError("connection lost during upload")
                        continue
                    sent += n
                    self._conn.send_data(sid, bytes(view[sent - n : sent]), end_stream=sent == len(body))
                    await self._flush()
                if not body:
                    self._conn.send_data(sid, b"", end_stream=True)
                    await self._flush()
            await asyncio.wait_for(st["done"].wait(), 300)
            del self._streams[sid]
            if st["status"] != 200:
                text = bytes(st["body"]).decode(errors="replace")
                if st["status"] == 404:
                    raise PbsNotFound(text)
                raise PbsError(f"{method} {path} -> HTTP {st['status']}: {text}")
            return bytes(st["body"])


def _snapshot_query(cfg: PbsConfig, backup_time: int) -> dict[str, str]:
    q = {
        "store": cfg.datastore,
        "backup-type": "host",
        "backup-id": cfg.backup_id,
        "backup-time": str(backup_time),
    }
    if cfg.namespace:
        q["ns"] = cfg.namespace
    return q


class PbsClient:
    def __init__(self, cfg: PbsConfig, session: aiohttp.ClientSession | None = None):
        self.cfg = cfg
        self._own = session is None
        self._http = session

    async def _rest(self, method: str, path: str, params: dict | None = None):
        if self._http is None:
            self._http = aiohttp.ClientSession()
        cfg = self.cfg
        ssl_arg: ssl.SSLContext | bool | aiohttp.Fingerprint
        if cfg.fingerprint:
            ssl_arg = aiohttp.Fingerprint(bytes.fromhex(cfg.fingerprint.replace(":", "")))
        else:
            ssl_arg = cfg.verify_tls
        async with self._http.request(
            method,
            cfg.base + path,
            params=params,
            headers={"Authorization": cfg.auth_header, "Accept": "application/json"},
            ssl=ssl_arg,
            timeout=aiohttp.ClientTimeout(total=120),
        ) as resp:
            text = await resp.text()
            if resp.status in (401, 403):
                raise PbsAuthError(f"HTTP {resp.status}: {text[:200]}")
            if resp.status == 404:
                raise PbsNotFound(text[:200])
            if resp.status >= 300:
                raise PbsError(f"HTTP {resp.status}: {text[:300]}")
            return json.loads(text)["data"] if text else None

    async def close(self) -> None:
        if self._own and self._http:
            await self._http.close()

    def _ds(self, tail: str) -> str:
        return f"/api2/json/admin/datastore/{quote(self.cfg.datastore)}/{tail}"

    def _ns(self, d: dict) -> dict:
        if self.cfg.namespace:
            d["ns"] = self.cfg.namespace
        return d

    async def test_connection(self) -> None:
        await self._rest("GET", self._ds("status"))

    async def list_snapshots(self) -> list[dict]:
        data = await self._rest(
            "GET",
            self._ds("snapshots"),
            self._ns({"backup-type": "host", "backup-id": self.cfg.backup_id}),
        )
        return sorted(data, key=lambda s: s["backup-time"], reverse=True)

    async def get_notes(self, backup_time: int) -> str:
        return await self._rest(
            "GET",
            self._ds("notes"),
            self._ns(
                {"backup-type": "host", "backup-id": self.cfg.backup_id, "backup-time": backup_time}
            ),
        )

    async def delete_snapshot(self, backup_time: int) -> None:
        await self._rest(
            "DELETE",
            self._ds("snapshots"),
            self._ns(
                {"backup-type": "host", "backup-id": self.cfg.backup_id, "backup-time": backup_time}
            ),
        )

    async def set_notes(self, backup_time: int, notes: str) -> None:
        if self._http is None:
            self._http = aiohttp.ClientSession()
        cfg = self.cfg
        form = self._ns(
            {
                "backup-type": "host",
                "backup-id": cfg.backup_id,
                "backup-time": str(backup_time),
                "notes": notes,
            }
        )
        ssl_arg = (
            aiohttp.Fingerprint(bytes.fromhex(cfg.fingerprint.replace(":", "")))
            if cfg.fingerprint
            else cfg.verify_tls
        )
        async with self._http.put(
            cfg.base + self._ds("notes"),
            data=form,
            headers={"Authorization": cfg.auth_header},
            ssl=ssl_arg,
        ) as resp:
            if resp.status >= 300:
                raise PbsError(f"notes: HTTP {resp.status} {await resp.text()}")

    # ---- upload -----------------------------------------------------------

    async def upload(
        self,
        stream: AsyncIterator[bytes],
        size: int,
        meta: dict,
        on_progress: Callable[[int], None] | None = None,
        backup_time: int | None = None,
    ) -> int:
        """Store `stream` (exactly `size` bytes) as a new snapshot; returns its time."""
        bt = backup_time or int(time.time())
        sess = H2Session(self.cfg, "proxmox-backup-protocol-v1", "/api2/json/backup", _snapshot_query(self.cfg, bt))
        await sess.open()
        try:
            res = await sess.request("POST", "/fixed_index", body=json.dumps({"archive-name": ARCHIVE_NAME, "size": size}).encode())
            wid = json.loads(res)["data"]
            digests: list[str] = []
            offsets: list[int] = []
            raw_digests = hashlib.sha256()
            buf = bytearray()
            offset = 0
            sent = 0

            async def put_chunk(data: bytes) -> None:
                nonlocal offset
                digest = hashlib.sha256(data).hexdigest()
                framed = _blob(data)
                await sess.request(
                    "POST",
                    "/fixed_chunk",
                    {"digest": digest, "encoded-size": str(len(framed)), "size": str(len(data)), "wid": str(wid)},
                    framed,
                    "application/octet-stream",
                )
                digests.append(digest)
                offsets.append(offset)
                raw_digests.update(bytes.fromhex(digest))
                offset += len(data)

            async for part in stream:
                buf.extend(part)
                while len(buf) >= CHUNK_SIZE:
                    await put_chunk(bytes(buf[:CHUNK_SIZE]))
                    del buf[:CHUNK_SIZE]
                    sent = offset
                    if on_progress:
                        on_progress(sent)
            if buf:
                await put_chunk(bytes(buf))
                if on_progress:
                    on_progress(offset)
            if offset != size:
                raise PbsError(f"stream had {offset} bytes, expected {size}")
            for i in range(0, len(digests), 128):
                await sess.request(
                    "PUT",
                    "/fixed_index",
                    body=json.dumps(
                        {"wid": wid, "digest-list": digests[i : i + 128], "offset-list": offsets[i : i + 128]}
                    ).encode(),
                )
            csum = raw_digests.hexdigest()
            await sess.request(
                "POST",
                "/fixed_close",
                body=json.dumps({"wid": wid, "chunk-count": len(digests), "size": size, "csum": csum}).encode(),
            )
            files = [{"filename": ARCHIVE_NAME, "crypt-mode": "none", "csum": csum, "size": size}]
            meta_raw = _blob(json.dumps(meta).encode())
            await sess.request(
                "POST",
                "/blob",
                {"encoded-size": str(len(meta_raw)), "file-name": META_BLOB},
                meta_raw,
                "application/octet-stream",
            )
            files.append(
                {
                    "filename": META_BLOB,
                    "crypt-mode": "none",
                    "csum": hashlib.sha256(meta_raw).hexdigest(),
                    "size": len(meta_raw),
                }
            )
            manifest = {
                "backup-id": self.cfg.backup_id,
                "backup-time": bt,
                "backup-type": "host",
                "files": files,
                "signature": None,
                "unprotected": {},
            }
            man_raw = _blob(json.dumps(manifest).encode())
            await sess.request(
                "POST",
                "/blob",
                {"encoded-size": str(len(man_raw)), "file-name": MANIFEST_BLOB},
                man_raw,
                "application/octet-stream",
            )
            await sess.request("POST", "/finish")
            return bt
        finally:
            await sess.close()

    # ---- download ---------------------------------------------------------

    async def read_meta(self, backup_time: int) -> dict:
        sess = H2Session(self.cfg, "proxmox-backup-reader-protocol-v1", "/api2/json/reader", _snapshot_query(self.cfg, backup_time))
        await sess.open()
        try:
            raw = await sess.request("GET", "/download", {"file-name": META_BLOB})
            return json.loads(_unblob(raw))
        finally:
            await sess.close()

    async def download(self, backup_time: int) -> AsyncIterator[bytes]:
        """Yield the stored stream, one chunk at a time."""
        sess = H2Session(self.cfg, "proxmox-backup-reader-protocol-v1", "/api2/json/reader", _snapshot_query(self.cfg, backup_time))
        await sess.open()
        try:
            index = await sess.request("GET", "/download", {"file-name": ARCHIVE_NAME})
            # fixed index: 4096 byte header, then 32 byte digests; size at 0x40 (u64 LE)
            if index[:8] != bytes([47, 127, 65, 237, 145, 253, 15, 205]):
                raise PbsError("not a fixed index")
            total = struct.unpack("<Q", index[0x40:0x48])[0]
            count = (len(index) - 4096) // 32
            done = 0
            for i in range(count):
                digest = index[4096 + i * 32 : 4096 + (i + 1) * 32].hex()
                raw = await sess.request("GET", "/chunk", {"digest": digest})
                data = _unblob(raw)
                done += len(data)
                yield data[: total - (done - len(data))] if done > total else data
        finally:
            await sess.close()
