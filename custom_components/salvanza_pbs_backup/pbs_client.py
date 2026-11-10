"""A small asyncio client for the Proxmox Backup Server backup and reader protocols.

Pure Python (aiohttp for the plain REST calls, h2 for the HTTP/2 that PBS switches
to after an HTTP/1.1 Upgrade), so it runs on every Home Assistant installation type
and CPU.

It stores one opaque byte stream of known size as a fixed-index image archive in a
snapshot, lists snapshots, reads a stream back and deletes a snapshot.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import ssl
import struct
import time
import zlib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from urllib.parse import quote, urlencode

import aiohttp
import h2.config
import h2.connection
import h2.events
import h2.exceptions
import h2.settings

RECV_WINDOW = 16 * 1024 * 1024
CHUNK_SIZE = 4 * 1024 * 1024
UPLOAD_PARALLEL = 4  # chunks in flight at once (4 x 4 MiB held in memory, twice)
DOWNLOAD_PARALLEL = 4
REQUEST_TIMEOUT = 900  # seconds one request may take (a 4 MiB chunk on a very slow link)
LOCK_RETRY_DELAY = 5  # seconds between tries while another session holds the backup group
LOCK_RETRIES = 12
MAX_CLOCK_BEHIND = 600  # seconds the clock may be behind the newest snapshot before we refuse to guess
IDLE_LIMIT = 120  # seconds of silence from PBS, with requests waiting, before the link is dead
PING_EVERY = 30
BLOB_UNCOMPRESSED = bytes([66, 171, 56, 7, 190, 131, 112, 161])
BLOB_COMPRESSED = bytes([49, 185, 88, 66, 111, 182, 163, 127])
FIDX_MAGIC = bytes([47, 127, 65, 237, 145, 253, 15, 205])
ARCHIVE_NAME = "backup.img.fidx"
META_BLOB = "ha-backup.json.blob"
MANIFEST_BLOB = "index.json.blob"


class PbsError(Exception):
    """Any PBS failure."""


class PbsAuthError(PbsError):
    """Login refused, or no permission."""


class PbsNotFound(PbsError):
    """Snapshot, archive or datastore does not exist."""


class PbsConnectionLost(PbsError):
    """The connection to PBS broke or went silent. A running session cannot be resumed."""


@dataclass(frozen=True)
class PbsConfig:
    host: str
    port: int
    datastore: str
    auth_id: str  # user@realm!tokenname
    secret: str
    fingerprint: str | None = None  # sha256, colon separated or plain hex; None = system CAs
    namespace: str = ""
    backup_id: str = "homeassistant"
    verify_tls: bool = True

    @property
    def base(self) -> str:
        return f"https://{self.host}:{self.port}"

    @property
    def auth_header(self) -> str:
        return f"PBSAPIToken={self.auth_id}:{self.secret}"


def _owner_message(text: str) -> str:
    return (
        "this backup group on the server belongs to a different API token than the one configured "
        f"({text.strip()[:160]}). Use the token that first backed up here, or choose another Backup ID"
    )


def _plain_hex(fp: str) -> str:
    return fp.replace(":", "").strip().lower()


def _ssl_context_sync(cfg: PbsConfig) -> ssl.SSLContext:
    if cfg.fingerprint or not cfg.verify_tls:
        # Pinned by fingerprint (checked after connecting) or explicitly unverified:
        # no CA bundle is needed, so nothing blocks loading one.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context()


async def _ssl_context(cfg: PbsConfig) -> ssl.SSLContext:
    if cfg.fingerprint or not cfg.verify_tls:
        return _ssl_context_sync(cfg)
    return await asyncio.to_thread(_ssl_context_sync, cfg)


def _check_fingerprint(cfg: PbsConfig, writer: asyncio.StreamWriter) -> None:
    if not cfg.fingerprint:
        return
    der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    got = hashlib.sha256(der).hexdigest()
    if got != _plain_hex(cfg.fingerprint):
        raise PbsError(f"the server certificate does not match the pinned fingerprint (it has {got})")


async def fetch_fingerprint(host: str, port: int) -> str:
    """The server certificate's SHA-256 fingerprint, colon separated, as PBS shows it."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=ctx, server_hostname=host), 30
        )
    except TimeoutError as err:
        raise OSError(f"timed out connecting to {host}:{port}") from err
    try:
        der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
        # speak a little HTTP so the server finishes its side of the handshake before we hang up
        writer.write(f"GET / HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
        await writer.drain()
        try:
            await asyncio.wait_for(reader.read(256), 5)
        except (TimeoutError, OSError):
            pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
    h = hashlib.sha256(der).hexdigest()
    return ":".join(h[i : i + 2] for i in range(0, len(h), 2))


def _blob(data: bytes) -> bytes:
    return BLOB_UNCOMPRESSED + struct.pack("<I", zlib.crc32(data) & 0xFFFFFFFF) + data


def _unblob(raw: bytes) -> bytes:
    if len(raw) < 12:
        raise PbsError("short data blob")
    magic, payload = raw[:8], raw[12:]
    if magic == BLOB_UNCOMPRESSED:
        if struct.unpack("<I", raw[8:12])[0] != zlib.crc32(payload) & 0xFFFFFFFF:
            raise PbsError("chunk checksum mismatch")
        return payload
    if magic == BLOB_COMPRESSED:
        # A chunk another client stored (compressed) can be shared with this backup through deduplication.
        try:
            from compression import zstd  # Python 3.14 and later

            return zstd.decompress(payload)
        except ImportError:
            pass
        try:
            import zstandard
        except ImportError as err:
            raise PbsError("the zstandard package is needed to read a compressed chunk") from err
        return zstandard.ZstdDecompressor().decompressobj().decompress(payload)
    raise PbsError("encrypted or unknown chunk format (not written by this integration)")


def _prepare_chunk(data: bytes) -> tuple[str, bytes]:
    """Digest and framed form of one chunk; run off the event loop."""
    return hashlib.sha256(data).hexdigest(), _blob(data)


class H2Session:
    """One PBS protocol session: HTTP/1.1 Upgrade, then HTTP/2 on the same socket.

    Requests may run concurrently on separate streams."""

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
        self._tasks: list[asyncio.Task] = []
        self._wake_evt = asyncio.Event()
        self._closed = False
        self._lost: str | None = None
        self._last_rx = time.monotonic()

    # ---- connection -------------------------------------------------------

    async def open(self) -> None:
        cfg = self._cfg
        ctx = await _ssl_context(cfg)
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(cfg.host, cfg.port, ssl=ctx, server_hostname=cfg.host), 30
            )
        except (OSError, TimeoutError) as err:
            raise PbsConnectionLost(f"cannot connect to {cfg.host}:{cfg.port}: {err}") from err
        try:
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
            head = await asyncio.wait_for(self._reader.readuntil(b"\r\n\r\n"), 60)
            status_line = head.split(b"\r\n", 1)[0].decode(errors="replace")
            parts = status_line.split(" ")
            code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
            if code != 101:
                length = 0
                for line in head.decode(errors="replace").split("\r\n"):
                    if line.lower().startswith("content-length:"):
                        length = int(line.split(":", 1)[1])
                body = b""
                if 0 < length < 8192:
                    body = await asyncio.wait_for(self._reader.readexactly(length), 30)
                text = f"{status_line} {body.decode(errors='replace')}".strip()
                if code in (401, 403):
                    raise PbsAuthError(text)
                if code == 404:
                    raise PbsNotFound(text)
                if code == 400 and "owner check failed" in text:
                    raise PbsAuthError(_owner_message(text))
                raise PbsError(f"the server refused the backup protocol: {text}")
            self._conn.initiate_connection()
            # A bigger receive window (the default is 64 KiB) keeps downloads from waiting on window updates.
            self._conn.update_settings({h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: RECV_WINDOW})
            self._conn.increment_flow_control_window(RECV_WINDOW - 65535)
            await self._flush()
        except (asyncio.IncompleteReadError, ConnectionError, TimeoutError, OSError) as err:
            self._writer.close()
            raise PbsConnectionLost(f"connection to the server failed: {err}") from err
        except PbsError:
            self._writer.close()
            raise
        self._tasks = [
            asyncio.create_task(self._read_loop(), name="pbs-read"),
            asyncio.create_task(self._watchdog(), name="pbs-watchdog"),
        ]

    async def close(self) -> None:
        self._closed = True
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except BaseException:  # noqa: BLE001, S110
                pass
        try:
            self._writer.close()
            await self._writer.wait_closed()
        except Exception:  # noqa: BLE001, S110
            pass

    def _wake(self) -> None:
        old, self._wake_evt = self._wake_evt, asyncio.Event()
        old.set()

    def _lose(self, why: str) -> None:
        if self._lost is None:
            self._lost = why
        for st in self._streams.values():
            st["done"].set()
        self._wake()
        try:
            # A peer that stopped reading leaves writers stuck in drain(); aborting wakes them.
            self._writer.transport.abort()
        except Exception:  # noqa: BLE001, S110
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
                    self._lose("the server closed the connection")
                    return
                self._last_rx = time.monotonic()
                for ev in self._conn.receive_data(data):
                    self._on_event(ev)
                await self._flush()
        except asyncio.CancelledError:
            raise
        except (ConnectionError, OSError, h2.exceptions.ProtocolError) as err:
            self._lose(f"connection error: {err}")

    async def _watchdog(self) -> None:
        """Ping while idle; call the link dead when PBS has been silent too long."""
        while True:
            await asyncio.sleep(PING_EVERY)
            if self._lost:
                return
            # The silence check comes first and the ping is written without drain(): a hung server stops
            # reading, the send buffer fills, and waiting for it to empty would hang this watchdog too.
            if self._streams and time.monotonic() - self._last_rx > IDLE_LIMIT:
                self._lose(f"nothing from the server for {IDLE_LIMIT} seconds")
                return
            try:
                self._conn.ping(b"salvanza")
                data = self._conn.data_to_send()
                if data:
                    self._writer.write(data)
            except (ConnectionError, OSError, h2.exceptions.ProtocolError) as err:
                self._lose(f"connection error: {err}")
                return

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
        elif isinstance(ev, h2.events.StreamEnded):
            st = self._streams.get(ev.stream_id)
            if st:
                st["ended"] = True
                st["done"].set()
        elif isinstance(ev, h2.events.StreamReset):
            st = self._streams.get(ev.stream_id)
            if st:
                st["reset"] = True
                st["done"].set()
            self._wake()
        elif isinstance(ev, (h2.events.WindowUpdated, h2.events.RemoteSettingsChanged)):
            self._wake()
        elif isinstance(ev, h2.events.ConnectionTerminated):
            self._lose(f"the server ended the session (code {ev.error_code})")

    # ---- requests ---------------------------------------------------------

    async def request(
        self,
        method: str,
        path: str,
        query: dict[str, str] | None = None,
        body: bytes | None = None,
        content_type: str = "application/json; charset=UTF-8",
        timeout: float = REQUEST_TIMEOUT,
    ) -> bytes:
        """One request; returns the response body, raises PbsError on a non-200."""
        if self._lost:
            raise PbsConnectionLost(self._lost)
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
        st = {"status": 0, "body": bytearray(), "done": asyncio.Event(), "reset": False, "ended": False}
        self._streams[sid] = st
        try:
            try:
                self._conn.send_headers(sid, headers, end_stream=not body)
                await self._flush()
                if body:
                    await asyncio.wait_for(self._send_body(sid, st, body), timeout)
                await asyncio.wait_for(st["done"].wait(), timeout)
            except TimeoutError as err:
                raise PbsConnectionLost(f"{method} {path} timed out after {timeout:.0f} s") from err
            except (ConnectionError, OSError, h2.exceptions.ProtocolError) as err:
                self._lose(f"connection error: {err}")
                raise PbsConnectionLost(self._lost or str(err)) from err
        finally:
            self._streams.pop(sid, None)
        if not st["ended"]:
            # Woken by a lost link or a reset, not by the end of the answer: whatever arrived is partial.
            raise PbsConnectionLost(self._lost or "the stream was reset before the answer was complete")
        if st["status"] != 200:
            text = bytes(st["body"]).decode(errors="replace")
            if st["status"] in (401, 403):
                raise PbsAuthError(f"HTTP {st['status']}: {text}")
            if st["status"] == 404:
                raise PbsNotFound(text)
            raise PbsError(f"{method} {path} -> HTTP {st['status']}: {text}")
        return bytes(st["body"])

    async def _send_body(self, sid: int, st: dict, body: bytes) -> None:
        view = memoryview(body)
        sent = 0
        while sent < len(body):
            if self._lost or st["done"].is_set():
                raise PbsConnectionLost(self._lost or "the server stopped the upload")
            evt = self._wake_evt  # taken before looking at the window, so no wake-up is missed
            n = min(
                self._conn.local_flow_control_window(sid),
                self._conn.max_outbound_frame_size,
                len(body) - sent,
            )
            if n <= 0:
                await evt.wait()
                continue
            sent += n
            self._conn.send_data(sid, bytes(view[sent - n : sent]), end_stream=sent == len(body))
            await self._flush()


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

    # ---- REST -------------------------------------------------------------

    def _ssl_arg(self) -> ssl.SSLContext | bool | aiohttp.Fingerprint:
        cfg = self.cfg
        if cfg.fingerprint:
            return aiohttp.Fingerprint(bytes.fromhex(_plain_hex(cfg.fingerprint)))
        return cfg.verify_tls

    async def _rest(self, method: str, path: str, params: dict | None = None, form: dict | None = None):
        if self._http is None:
            self._http = aiohttp.ClientSession()
        cfg = self.cfg
        try:
            async with self._http.request(
                method,
                cfg.base + path,
                params=params,
                data=form,
                headers={"Authorization": cfg.auth_header, "Accept": "application/json"},
                ssl=self._ssl_arg(),
                timeout=aiohttp.ClientTimeout(total=120),
            ) as resp:
                text = await resp.text()
                status = resp.status
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            raise PbsConnectionLost(f"cannot reach {cfg.host}:{cfg.port}: {err}") from err
        if status in (401, 403):
            raise PbsAuthError(f"HTTP {status}: {text[:200]}")
        if status == 404:
            raise PbsNotFound(text[:200])
        if status == 400 and "owner check failed" in text:
            raise PbsAuthError(_owner_message(text))
        if status >= 300:
            raise PbsError(f"HTTP {status}: {text[:300]}")
        try:
            return json.loads(text)["data"] if text else None
        except (ValueError, KeyError) as err:
            raise PbsError(f"unexpected answer from the server: {text[:120]}") from err

    async def close(self) -> None:
        if self._own and self._http:
            await self._http.close()

    def _ds(self, tail: str) -> str:
        return f"/api2/json/admin/datastore/{quote(self.cfg.datastore, safe='')}/{tail}"

    def _group(self, extra: dict | None = None) -> dict:
        d = {"backup-type": "host", "backup-id": self.cfg.backup_id}
        if self.cfg.namespace:
            d["ns"] = self.cfg.namespace
        if extra:
            d.update(extra)
        return d

    async def test_connection(self) -> None:
        """Raises PbsAuthError for a refused login or missing rights, PbsNotFound for a
        missing datastore or namespace, PbsConnectionLost when the server cannot be reached."""
        await self._rest("GET", self._ds("status"))
        if self.cfg.namespace:
            # Neither status nor a snapshot listing complains about a namespace that does not exist (the
            # listing is simply empty, and only the first upload would fail), so look it up.
            try:
                found = await self._rest("GET", self._ds("namespace"))
            except PbsAuthError:
                found = None  # may not list namespaces: the listing below still proves the path is readable
            if found is not None and self.cfg.namespace not in {n.get("ns", "") for n in found}:
                raise PbsNotFound(f"namespace '{self.cfg.namespace}' does not exist on the datastore")
            await self._rest("GET", self._ds("snapshots"), self._group())

    async def list_snapshots(self) -> list[dict]:
        data = await self._rest("GET", self._ds("snapshots"), self._group())
        return sorted(data, key=lambda s: s["backup-time"], reverse=True)

    async def delete_snapshot(self, backup_time: int) -> None:
        try:
            await self._rest("DELETE", self._ds("snapshots"), self._group({"backup-time": backup_time}))
        except PbsError as err:
            # the real server says HTTP 400 "... No such file or directory" for a snapshot that is already gone
            if "No such file or directory" in str(err) and not isinstance(err, (PbsAuthError, PbsConnectionLost)):
                raise PbsNotFound(str(err)) from err
            raise

    async def set_notes(self, backup_time: int, notes: str) -> None:
        await self._rest(
            "PUT", self._ds("notes"), form=self._group({"backup-time": str(backup_time), "notes": notes})
        )

    async def can_delete(self) -> bool:
        """Whether the token may prune (Datastore.Modify or Datastore.Prune), asked of PBS."""
        try:
            perms = await self._rest("GET", "/api2/json/access/permissions", {"path": f"/datastore/{self.cfg.datastore}", "auth-id": self.cfg.auth_id})
        except PbsError:
            return True  # cannot tell, so do not nag
        have = (perms or {}).get(f"/datastore/{self.cfg.datastore}", {}) if isinstance(perms, dict) else {}
        return bool(have.get("Datastore.Prune") or have.get("Datastore.Modify"))

    # ---- upload -----------------------------------------------------------

    async def _next_free_time(self, wanted: int) -> int:
        last = max((s["backup-time"] for s in await self.list_snapshots()), default=0)
        if last - wanted > MAX_CLOCK_BEHIND:
            raise PbsError(
                f"this system's clock is {last - wanted} seconds behind the newest backup on the server "
                "(the Proxmox Backup Server only accepts a backup newer than the last one): check the time "
                "on this Home Assistant"
            )
        return max(wanted, last) + 1

    async def upload(
        self,
        stream: AsyncIterator[bytes],
        size: int,
        meta: dict,
        on_progress: Callable[[int], None] | None = None,
        backup_time: int | None = None,
    ) -> int:
        """Store `stream` (exactly `size` bytes) as a new snapshot; returns its time.

        The snapshot only exists once the last step succeeds: a failed or cancelled
        upload leaves nothing behind (PBS drops an unfinished session)."""
        if size <= 0:
            raise PbsError("an empty backup cannot be stored")
        bt = backup_time or int(time.time())
        bumps = waits = 0
        while True:
            sess = H2Session(self.cfg, "proxmox-backup-protocol-v1", "/api2/json/backup", _snapshot_query(self.cfg, bt))
            try:
                await sess.open()
                break
            except PbsError as err:
                text = str(err)
                # PBS wants every snapshot of a group to be newer than the last one. Two backups started in the
                # same second, or a clock a little behind the last backup, are put right by taking the next
                # free second; a clock far behind is reported, never papered over.
                if backup_time is None and bumps < 10 and ("already exists" in text or "older than last backup" in text):
                    bumps += 1
                    bt = await self._next_free_time(bt)
                    continue
                # Only one session may write to a group at a time. The previous one may still be closing (for
                # instance after the link dropped), so wait a little before giving up.
                if "backup group lock" in text:
                    if waits < LOCK_RETRIES:
                        waits += 1
                        await asyncio.sleep(LOCK_RETRY_DELAY)
                        continue
                    raise PbsError(
                        "another backup session is still open for this backup group on the server "
                        "(it may be a dropped connection the server has not noticed yet): try again later"
                    ) from err
                raise
        try:
            res = await sess.request(
                "POST", "/fixed_index", body=json.dumps({"archive-name": ARCHIVE_NAME, "size": size}).encode()
            )
            wid = json.loads(res)["data"]
            count = math.ceil(size / CHUNK_SIZE)
            digests: list[str | None] = [None] * count
            done_bytes = 0

            async def put_chunk(idx: int, data: bytes) -> None:
                nonlocal done_bytes
                digest, framed = await asyncio.to_thread(_prepare_chunk, data)
                await sess.request(
                    "POST",
                    "/fixed_chunk",
                    {"digest": digest, "encoded-size": str(len(framed)), "size": str(len(data)), "wid": str(wid)},
                    framed,
                    "application/octet-stream",
                )
                digests[idx] = digest
                done_bytes += len(data)
                if on_progress:
                    on_progress(done_bytes)

            sem = asyncio.Semaphore(UPLOAD_PARALLEL)

            async def worker(idx: int, data: bytes) -> None:
                try:
                    await put_chunk(idx, data)
                finally:
                    sem.release()

            buf = bytearray()
            idx = 0
            total = 0
            try:
                async with asyncio.TaskGroup() as tg:
                    async for part in stream:
                        total += len(part)
                        if total > size:
                            raise PbsError(f"the backup stream is longer than its size ({size} bytes)")
                        buf.extend(part)
                        while len(buf) >= CHUNK_SIZE:
                            await sem.acquire()
                            tg.create_task(worker(idx, bytes(buf[:CHUNK_SIZE])))
                            idx += 1
                            del buf[:CHUNK_SIZE]
                    if buf:
                        await sem.acquire()
                        tg.create_task(worker(idx, bytes(buf)))
                        idx += 1
            except BaseExceptionGroup as group:
                # One failure (a PBS error, or HA's own stream breaking) is reported as itself, not as a group.
                errs = group.exceptions
                raise next((e for e in errs if isinstance(e, PbsError)), errs[0]) from None
            if total != size:
                raise PbsError(f"the backup stream had {total} bytes, expected {size}")
            if idx != count or any(d is None for d in digests):
                raise PbsError("not every chunk was stored")
            ordered = [d for d in digests if d is not None]
            offsets = [i * CHUNK_SIZE for i in range(count)]
            for i in range(0, count, 128):
                await sess.request(
                    "PUT",
                    "/fixed_index",
                    body=json.dumps(
                        {"wid": wid, "digest-list": ordered[i : i + 128], "offset-list": offsets[i : i + 128]}
                    ).encode(),
                )
            csum = hashlib.sha256(b"".join(bytes.fromhex(d) for d in ordered)).hexdigest()
            await sess.request(
                "POST",
                "/fixed_close",
                body=json.dumps({"wid": wid, "chunk-count": count, "size": size, "csum": csum}).encode(),
            )
            files = [{"filename": ARCHIVE_NAME, "crypt-mode": "none", "csum": csum, "size": size}]
            meta_raw = _blob(json.dumps(meta).encode())
            await sess.request(
                "POST", "/blob", {"encoded-size": str(len(meta_raw)), "file-name": META_BLOB}, meta_raw, "application/octet-stream"
            )
            files.append(
                {"filename": META_BLOB, "crypt-mode": "none", "csum": hashlib.sha256(meta_raw).hexdigest(), "size": len(meta_raw)}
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
                "POST", "/blob", {"encoded-size": str(len(man_raw)), "file-name": MANIFEST_BLOB}, man_raw, "application/octet-stream"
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
        except ValueError as err:
            raise PbsError("the snapshot's Home Assistant metadata is unreadable") from err
        finally:
            await sess.close()

    async def download(self, backup_time: int) -> AsyncIterator[bytes]:
        """Yield the stored stream in order, fetching a few chunks ahead."""
        sess = H2Session(self.cfg, "proxmox-backup-reader-protocol-v1", "/api2/json/reader", _snapshot_query(self.cfg, backup_time))
        await sess.open()
        pending: list[asyncio.Task] = []
        try:
            index = await sess.request("GET", "/download", {"file-name": ARCHIVE_NAME})
            if index[:8] != FIDX_MAGIC or len(index) < 4096:
                raise PbsError("the archive is not a fixed index")
            total = struct.unpack("<Q", index[0x40:0x48])[0]
            count = (len(index) - 4096) // 32
            digests = [index[4096 + i * 32 : 4096 + (i + 1) * 32].hex() for i in range(count)]

            async def fetch(digest: str) -> bytes:
                data = await asyncio.to_thread(_unblob, await sess.request("GET", "/chunk", {"digest": digest}))
                # The frame's CRC only proves the bytes arrived as stored. The index digest proves they are the
                # bytes that were backed up: a damaged chunk must fail the restore, never be restored silently.
                if await asyncio.to_thread(lambda: hashlib.sha256(data).hexdigest()) != digest:
                    raise PbsError(f"chunk {digest[:12]} does not match its digest (damaged on the server?)")
                return data

            nxt = 0
            sent = 0
            for _ in range(count):
                while nxt < count and len(pending) < DOWNLOAD_PARALLEL:
                    pending.append(asyncio.create_task(fetch(digests[nxt])))
                    nxt += 1
                data = await pending.pop(0)
                if sent + len(data) > total:
                    data = data[: total - sent]
                sent += len(data)
                yield data
            if sent != total:
                raise PbsError(f"the archive held {sent} bytes, expected {total}")
        finally:
            for t in pending:
                t.cancel()
            await sess.close()
