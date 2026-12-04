"""An in-process fake Proxmox Backup Server: HTTPS REST plus the HTTP/2 backup and reader
protocols, enough for the integration's client. Faults can be switched on per test."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import json
import ssl
import struct
import tempfile
import uuid
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import h2.config
import h2.connection
import h2.events
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

FIDX_MAGIC = bytes([47, 127, 65, 237, 145, 253, 15, 205])
BLOB_UNCOMPRESSED = bytes([66, 171, 56, 7, 190, 131, 112, 161])


def make_cert(directory: Path) -> tuple[str, str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fake-pbs")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    crt = directory / "cert.pem"
    k = directory / "key.pem"
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    k.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
        )
    )
    fp = cert.fingerprint(hashes.SHA256()).hex()
    return str(crt), str(k), ":".join(fp[i : i + 2] for i in range(0, len(fp), 2))


@dataclass
class Snapshot:
    backup_id: str
    time: int
    files: dict[str, bytes] = field(default_factory=dict)
    notes: str = ""
    owner: str = ""


class FakePbs:
    def __init__(self, token: str = "ha@pbs!agent", secret: str = "s3cret", datastore: str = "store"):
        self.token = token
        self.secret = secret
        self.datastore = datastore
        self.namespaces: set[str] = {""}
        self.snapshots: list[Snapshot] = []
        self.chunks: dict[str, bytes] = {}
        self.allow_delete = True
        self.drop_after_chunks: int | None = None  # kill the connection after n chunk uploads
        self.silent_after_chunks: int | None = None  # stop answering after n chunk uploads
        self.chunk_uploads = 0
        self.in_progress: set[tuple[str, int]] = set()
        self.zstd_chunks: dict[str, bytes] = {}  # digest -> plain data, served zstd-compressed (as another client stored it)
        self.owner_check_fails = False  # answer as the real server does to a token that does not own the group
        self.group_lock = True  # one writing session per backup group at a time, as on the real server
        self.strict_time = True  # the real PBS refuses a snapshot that is not newer than the group's last one
        self.corrupt_chunk_downloads = False  # serve chunks whose content is wrong but whose framing and CRC are valid
        self.meta_reads = 0  # reader sessions that fetched the Home Assistant metadata blob
        self.sessions_open = 0
        self.sessions_max = 0
        self.host = "127.0.0.1"
        self.port = 0
        self._tmp = tempfile.TemporaryDirectory()
        crt, key, self.fingerprint = make_cert(Path(self._tmp.name))
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.load_cert_chain(crt, key)
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.host, 0, ssl=self._ctx)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
        self._tmp.cleanup()

    # ---- plain HTTP -------------------------------------------------------

    def _auth_ok(self, headers: dict[str, str]) -> bool:
        return headers.get("authorization") == f"PBSAPIToken={self.token}:{self.secret}"

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode().split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {k.lower(): v for k, v in (ln.split(": ", 1) for ln in lines[1:] if ": " in ln)}
            body = b""
            if "content-length" in headers:
                body = await reader.readexactly(int(headers["content-length"]))
            if not self._auth_ok(headers):
                await self._http(writer, 401, {"message": "authentication failed"})
                return
            url = urlsplit(target)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            if headers.get("upgrade", "").startswith("proxmox-backup"):
                await self._upgrade(reader, writer, url.path, q, headers["upgrade"])
                return
            await self._rest(writer, method, url.path, q, body, headers)
        except (asyncio.IncompleteReadError, ConnectionError, TimeoutError, OSError):
            pass
        finally:
            writer.close()

    async def _http(self, writer: asyncio.StreamWriter, code: int, data, raw: bool = False) -> None:
        payload = json.dumps(data if raw else {"data": data} if code == 200 else data).encode()
        writer.write(
            f"HTTP/1.1 {code} X\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
            + payload
        )
        await writer.drain()

    def _ns_ok(self, q: dict[str, str]) -> bool:
        return q.get("ns", "") in self.namespaces

    async def _rest(self, writer, method: str, path: str, q: dict[str, str], body: bytes, headers) -> None:
        base = f"/api2/json/admin/datastore/{self.datastore}/"
        if path == f"{base}status":
            await self._http(writer, 200, {"total": 100, "used": 1, "avail": 99})
        elif path == "/api2/json/access/permissions":
            privs = {"Datastore.Audit": 1, "Datastore.Backup": 1, "Datastore.Read": 1}
            if self.allow_delete:
                privs["Datastore.Prune"] = 1
            await self._http(writer, 200, {f"/datastore/{self.datastore}": privs})
        elif path == f"{base}namespace":
            await self._http(writer, 200, [{"ns": n} for n in sorted(self.namespaces)])
        elif path == f"{base}snapshots":
            if not self._ns_ok(q) and method == "GET":
                await self._http(writer, 200, [])  # the real server lists a missing namespace as empty
            elif not self._ns_ok(q):
                await self._http(writer, 404, {"message": "namespace not found"}, raw=True)
            elif method == "GET":
                # As PBS lists them: every file with its size, and a total size only once the
                # manifest (index.json.blob) is there, i.e. once the backup has finished.
                out = [
                    {"backup-type": "host", "backup-id": s.backup_id, "backup-time": s.time,
                     "files": [{"filename": n, "size": len(v), "crypt-mode": "none"} for n, v in s.files.items()],
                     **({"size": sum(len(v) for v in s.files.values())} if "index.json.blob" in s.files else {})}
                    for s in self.snapshots
                    if s.backup_id == q.get("backup-id")
                ]
                await self._http(writer, 200, out)
            elif method == "DELETE":
                if self.owner_check_fails:
                    await self._http(writer, 400, {"message": f"backup owner check failed ({self.token} != other@pbs!tok)"}, raw=True)
                    return
                if not self.allow_delete:
                    await self._http(writer, 403, {"message": "permission check failed - missing Datastore.Modify|Datastore.Prune"}, raw=True)
                    return
                t = int(q["backup-time"])
                before = len(self.snapshots)
                self.snapshots = [s for s in self.snapshots if not (s.time == t and s.backup_id == q["backup-id"])]
                if len(self.snapshots) < before:
                    await self._http(writer, 200, None)
                else:  # as the real server: a 400, not a 404
                    await self._http(
                        writer, 400,
                        {"message": f'failed to delete snapshot - removing backup snapshot "/x/{t}" failed - No such file or directory (os error 2)'},
                        raw=True,
                    )
        elif path == f"{base}notes" and method == "PUT":
            form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
            for s in self.snapshots:
                if s.time == int(form["backup-time"]) and s.backup_id == form["backup-id"]:
                    s.notes = form["notes"]
            await self._http(writer, 200, None)
        else:
            await self._http(writer, 404, {"message": f"no route {path}"}, raw=True)

    # ---- HTTP/2 protocols -------------------------------------------------

    async def _upgrade(self, reader, writer, path: str, q: dict[str, str], proto: str) -> None:
        if q.get("store") != self.datastore or q.get("ns", "") not in self.namespaces:
            await self._http(writer, 404, {"message": "datastore or namespace not found"}, raw=True)
            return
        writing = proto.startswith("proxmox-backup-protocol")
        backup_id, bt = q["backup-id"], int(q["backup-time"])
        slot = (backup_id, bt)
        if writing and self.owner_check_fails:
            await self._http(writer, 400, {"message": f"backup owner check failed ({self.token} != other@pbs!tok)"}, raw=True)
            return
        if writing:
            # like PBS, the snapshot directory is claimed when the session opens, not when it finishes
            # and, as the real server does, a new snapshot must be strictly newer than the group's last one
            newest = max(
                [s.time for s in self.snapshots if s.backup_id == backup_id]
                + [t for (b, t) in self.in_progress if b == backup_id],
                default=0,
            )
            if self.strict_time and bt <= newest:
                await self._http(writer, 400, {"message": "backup timestamp is older than last backup."}, raw=True)
                return
            if self.group_lock and any(b == backup_id for (b, _) in self.in_progress):
                await self._http(
                    writer, 400,
                    {"message": f'unable to acquire backup group lock "/run/x/host-{backup_id}" while creating locked backup group'},
                    raw=True,
                )
                return
            if slot in self.in_progress or any(s.backup_id == backup_id and s.time == bt for s in self.snapshots):
                await self._http(writer, 400, {"message": "backup already exists"}, raw=True)
                return
            self.in_progress.add(slot)
        snap = None
        if not writing:
            snap = next((s for s in self.snapshots if s.backup_id == backup_id and s.time == bt), None)
            if snap is None:
                await self._http(writer, 404, {"message": "snapshot not found"}, raw=True)
                return
        writer.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: " + proto.encode() + b"\r\nConnection: Upgrade\r\n\r\n")
        await writer.drain()
        self.sessions_open += 1
        self.sessions_max = max(self.sessions_max, self.sessions_open)
        conn = h2.connection.H2Connection(config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8"))
        conn.initiate_connection()
        state = {"writers": {}, "pending": {}, "new": Snapshot(backup_id, bt, owner=self.token), "chunks_here": 0, "stalled": False}
        wake = [asyncio.Event()]
        responders: list[asyncio.Task] = []

        def wake_all() -> None:
            old, wake[0] = wake[0], asyncio.Event()
            old.set()

        async def flush() -> None:
            data = conn.data_to_send()
            if data:
                writer.write(data)
                await writer.drain()

        async def respond(sid: int, code: int, payload: bytes) -> None:
            conn.send_headers(sid, [(":status", str(code)), ("content-type", "application/json")], end_stream=not payload)
            await flush()
            sent = 0
            while sent < len(payload):
                evt = wake[0]
                n = min(conn.local_flow_control_window(sid), conn.max_outbound_frame_size, len(payload) - sent)
                if n <= 0:
                    await evt.wait()
                    continue
                sent += n
                conn.send_data(sid, payload[sent - n : sent], end_stream=sent == len(payload))
                await flush()

        try:
            await flush()
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                for ev in conn.receive_data(data):
                    if isinstance(ev, h2.events.RequestReceived):
                        state["pending"][ev.stream_id] = {"headers": dict(ev.headers), "body": bytearray()}
                    elif isinstance(ev, h2.events.DataReceived):
                        state["pending"][ev.stream_id]["body"].extend(ev.data)
                        conn.acknowledge_received_data(ev.flow_controlled_length, ev.stream_id)
                    elif isinstance(ev, h2.events.StreamEnded):
                        req = state["pending"].pop(ev.stream_id)
                        action = await self._dispatch(writing, snap, state, req, conn)
                        if action == "drop":
                            writer.close()
                            return
                        if action == "silent":
                            # a hung server: stops reading (so even pings go unanswered) until the client gives up
                            # (the bytes are drained but never given to HTTP/2)
                            while await reader.read(65536):
                                pass
                            return
                        if not state["stalled"]:
                            # a task, so this loop keeps reading the client's window updates
                            responders.append(asyncio.create_task(respond(ev.stream_id, *action)))
                    elif isinstance(ev, (h2.events.WindowUpdated, h2.events.RemoteSettingsChanged)):
                        wake_all()
                await flush()
        except (ConnectionError, asyncio.IncompleteReadError, TimeoutError, OSError):
            pass
        finally:
            for t in responders:
                t.cancel()
            for t in responders:
                try:
                    await t
                except BaseException:  # noqa: BLE001, S110
                    pass
            with contextlib.suppress(Exception):
                writer.transport.abort()
            if writing:
                self.in_progress.discard(slot)
            self.sessions_open -= 1

    async def _dispatch(self, writing: bool, snap: Snapshot | None, state: dict, req: dict, conn):
        method, target = req["headers"][":method"], req["headers"][":path"]
        url = urlsplit(target)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        body = bytes(req["body"])
        ok = lambda data: (200, json.dumps({"data": data}).encode())  # noqa: E731
        bad = lambda code, msg: (code, json.dumps({"message": msg}).encode())  # noqa: E731
        p = url.path
        if writing:
            if p == "/fixed_index" and method == "POST":
                j = json.loads(body)
                wid = len(state["writers"]) + 1
                state["writers"][wid] = {"name": j["archive-name"], "size": j["size"], "digests": {}}
                return ok(wid)
            if p == "/fixed_chunk" and method == "POST":
                self.chunk_uploads += 1
                if self.drop_after_chunks is not None and self.chunk_uploads > self.drop_after_chunks:
                    return "drop"
                if self.silent_after_chunks is not None and self.chunk_uploads > self.silent_after_chunks:
                    return "silent"
                raw = body
                if raw[:8] != BLOB_UNCOMPRESSED or struct.unpack("<I", raw[8:12])[0] != zlib.crc32(raw[12:]) & 0xFFFFFFFF:
                    return bad(400, "bad chunk framing")
                if hashlib.sha256(raw[12:]).hexdigest() != q["digest"] or int(q["size"]) != len(raw[12:]):
                    return bad(400, "chunk digest or size mismatch")
                self.chunks[q["digest"]] = raw
                return ok(None)
            if p == "/fixed_index" and method == "PUT":
                j = json.loads(body)
                w = state["writers"][j["wid"]]
                for d, off in zip(j["digest-list"], j["offset-list"], strict=True):
                    if d not in self.chunks:
                        return bad(400, "unknown chunk")
                    w["digests"][off] = d
                return ok(None)
            if p == "/fixed_close" and method == "POST":
                j = json.loads(body)
                w = state["writers"][j["wid"]]
                ordered = [w["digests"][o] for o in sorted(w["digests"])]
                if j["chunk-count"] != len(ordered):
                    return bad(400, "chunk count mismatch")
                if hashlib.sha256(b"".join(bytes.fromhex(d) for d in ordered)).hexdigest() != j["csum"]:
                    return bad(400, "csum mismatch")
                index = bytearray(4096)
                index[:8] = FIDX_MAGIC
                index[0x40:0x48] = struct.pack("<Q", j["size"])
                index[0x48:0x50] = struct.pack("<Q", 4 * 1024 * 1024)
                index = bytes(index) + b"".join(bytes.fromhex(d) for d in ordered)
                state["new"].files[w["name"]] = index
                return ok(None)
            if p == "/blob" and method == "POST":
                state["new"].files[q["file-name"]] = body
                return ok(None)
            if p == "/finish" and method == "POST":
                if "index.json.blob" not in state["new"].files:
                    return bad(400, "no manifest")
                self.snapshots.append(state["new"])
                return ok(None)
            return bad(404, f"no route {p}")
        assert snap is not None
        if p == "/download" and method == "GET":
            f = snap.files.get(q["file-name"])
            if f is None:
                return bad(404, "no such file")
            if q["file-name"] == "ha-backup.json.blob":
                self.meta_reads += 1
            return 200, f
        if p == "/chunk" and method == "GET":
            c = self.chunks.get(q["digest"])
            if c is None:
                return bad(404, "no such chunk")
            if q["digest"] in self.zstd_chunks:
                from compression import zstd

                z = zstd.compress(self.zstd_chunks[q["digest"]])
                return 200, bytes([49, 185, 88, 66, 111, 182, 163, 127]) + struct.pack("<I", zlib.crc32(z) & 0xFFFFFFFF) + z
            if self.corrupt_chunk_downloads:
                payload = bytearray(c[12:])
                payload[len(payload) // 2] ^= 0xFF
                c = BLOB_UNCOMPRESSED + struct.pack("<I", zlib.crc32(bytes(payload)) & 0xFFFFFFFF) + bytes(payload)
            return 200, c
        return bad(404, f"no route {p}")
