#!/usr/bin/env python3
"""Reolink FTP Bridge.

A tiny, dependency-free FTP server that turns camera FTP uploads into
Home Assistant webhook events.

Why this exists: some Reolink battery cameras (e.g. Argus 3 Pro connected
directly, without a Home Hub/NVR) never push motion/person/pet events to
Home Assistant. They *can* upload a snapshot/clip over FTP when they detect
something. The upload itself is the event: this server accepts the login and
the file, then POSTs a JSON webhook to Home Assistant so automations can
react (garden lights, fox-watch notifications, ...).

Security notes:
- FTP is plaintext. LAN only. Never port-forward this.
- Anonymous login is refused; a username/password must be configured.
- Password comparison is constant-time; passwords are never logged.
- Uploaded filenames are sanitised (no directory traversal); uploads are
  discarded by default, optionally saved with a rotation cap.
- Upload size and session time are capped; repeated failed logins from one
  address are temporarily locked out.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import socket
import socketserver
import sys
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

LOG = logging.getLogger("reolink_ftp_bridge")

DEFAULTS = {
    "ftp_username": "reolink",
    "ftp_password": "",
    "ftp_port": 2121,
    "passive_port_min": 40000,
    "passive_port_max": 40010,
    # Address advertised in PASV replies. Inside an HA add-on container the
    # socket's own address is a container IP the camera cannot reach, so set
    # this to the Home Assistant host's LAN IP (e.g. 192.168.1.10).
    "advertised_host": "",
    # Full webhook URL, e.g. http://192.168.1.10:8123/api/webhook/<id>
    # If empty, it is built from webhook_id + ha_base_url.
    "webhook_url": "",
    "webhook_id": "",
    "ha_base_url": "http://172.30.32.1:8123",
    # login | upload_start | upload_complete
    "trigger_on": "upload_start",
    # Events arriving within this window are coalesced into one webhook
    # (with a count). 0 disables coalescing.
    "debounce_seconds": 3,
    "save_uploads": False,
    "save_dir": "/media/reolink-ftp-bridge",
    "max_saved_files": 200,
    "max_upload_mb": 50,
    "log_level": "info",
}

# Detection hints sometimes encoded in camera FTP paths/filenames.
_HINT_PATTERNS = [
    ("person", re.compile(r"(person|people|human)", re.I)),
    ("pet", re.compile(r"(pet|dog|cat|animal)", re.I)),
    ("vehicle", re.compile(r"(vehicle|car)", re.I)),
    ("motion", re.compile(r"(motion|md\b|alarm)", re.I)),
]


def parse_hints(path: str) -> list[str]:
    """Best-effort detection-type hints from an upload path. Raw path is
    always included in the payload too; hints are a convenience, not truth."""
    return [name for name, rx in _HINT_PATTERNS if rx.search(path or "")]


def sanitise_filename(name: str) -> str:
    """Reduce an uploaded path to a safe bare filename."""
    base = os.path.basename((name or "").replace("\\", "/").rstrip("/"))
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base).lstrip(".")
    return base or "upload.bin"


class WebhookDispatcher:
    """Coalesces bursts of events, then POSTs one JSON webhook."""

    def __init__(self, url: str, debounce_seconds: float, headers: dict | None = None,
                 fallbacks: list | None = None):
        self.url = url
        self.headers = headers or {}
        self.fallbacks = fallbacks or []  # list of (url, headers)
        self.debounce = max(0.0, float(debounce_seconds))
        self._lock = threading.Lock()
        self._pending: list[dict] = []
        self._timer: threading.Timer | None = None

    def submit(self, event: dict) -> None:
        if not self.url:
            LOG.warning("No webhook URL configured; dropping event %s", event.get("event"))
            return
        if self.debounce == 0:
            self._send([event])
            return
        with self._lock:
            self._pending.append(event)
            if self._timer is None:
                self._timer = threading.Timer(self.debounce, self._flush)
                self._timer.daemon = True
                self._timer.start()

    def _flush(self) -> None:
        with self._lock:
            events, self._pending = self._pending, []
            self._timer = None
        if events:
            self._send(events)

    def flush_now(self) -> None:
        self._flush()

    def _send(self, events: list[dict]) -> None:
        first = events[0]
        hints: list[str] = []
        for e in events:
            for h in e.get("hints", []):
                if h not in hints:
                    hints.append(h)
        payload = {
            "event": first["event"],
            "count": len(events),
            "username": first.get("username"),
            "remote_ip": first.get("remote_ip"),
            "timestamp": first["timestamp"],
            "filenames": [e["filename"] for e in events if e.get("filename")],
            "hints": hints,
            "events": events,
        }
        body = json.dumps(payload).encode()
        last_exc = None
        for url, extra in [(self.url, self.headers), *self.fallbacks]:
            req = urllib.request.Request(
                url, data=body, method="POST",
                headers={"Content-Type": "application/json", **extra},
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    LOG.info("Webhook sent (%s x%d) via %s -> HTTP %s",
                             payload["event"], payload["count"],
                             url.split("/api/webhook/")[0], resp.status)
                    return
            except Exception as exc:  # never let webhook failure kill FTP
                last_exc = exc
                LOG.warning("Webhook POST to %s failed: %s",
                            url.split("/api/webhook/")[0], exc)
        LOG.error("Webhook POST failed on all routes: %s", last_exc)


class Bridge:
    def __init__(self, options: dict):
        self.options = {**DEFAULTS, **(options or {})}
        o = self.options
        self.username = str(o["ftp_username"])
        self.password = str(o["ftp_password"])
        if not self.username or len(self.password) < 8:
            raise ValueError(
                "ftp_username must be set and ftp_password must be at least "
                "8 characters. Refusing to start an FTP server with weak or "
                "missing credentials."
            )
        webhook_url = str(o["webhook_url"]).strip()
        webhook_id = str(o["webhook_id"]).strip()
        if not webhook_id and "/api/webhook/" in webhook_url:
            webhook_id = webhook_url.split("/api/webhook/", 1)[1].strip("/")
        headers: dict = {}
        fallbacks: list = []
        token = os.environ.get("SUPERVISOR_TOKEN", "")
        configured_url = webhook_url
        if webhook_id:
            # Inside HA, Core may not be reachable on the LAN or gateway IP
            # from an add-on container. Try, in order: Supervisor proxy
            # (needs homeassistant_api: true), Core container hostname,
            # then whatever URL was configured.
            routes = []
            if token:
                # Only inside HA (token injected by Supervisor) do the
                # internal routes exist; outside, use the configured URL.
                routes.append(("http://supervisor/core/api/webhook/" + webhook_id,
                               {"Authorization": "Bearer " + token}))
                routes.append(("http://homeassistant:8123/api/webhook/" + webhook_id, {}))
            if configured_url:
                routes.append((configured_url, {}))
            if not routes:
                routes.append((str(o["ha_base_url"]).rstrip("/")
                               + "/api/webhook/" + webhook_id, {}))
            webhook_url, headers = routes[0]
            fallbacks = routes[1:]
            LOG.info("Webhook routes: %s (supervisor token %s)",
                     ", ".join(u.split("/api/webhook/")[0] for u, _ in routes),
                     "present" if token else "ABSENT")
        elif not webhook_url and webhook_id:
            webhook_url = (
                str(o["ha_base_url"]).rstrip("/")
                + "/api/webhook/"
                + webhook_id
            )
        self.webhook_url = webhook_url
        self.dispatcher = WebhookDispatcher(webhook_url, o["debounce_seconds"],
                                            headers, fallbacks)
        self._failures: dict[str, deque] = {}
        self._fail_lock = threading.Lock()
        self._passive_lock = threading.Lock()
        self._next_passive = int(o["passive_port_min"])
        self.server: socketserver.ThreadingTCPServer | None = None

    # -- auth -------------------------------------------------------------
    def check_credentials(self, username: str, password: str) -> bool:
        user_ok = hmac.compare_digest(username or "", self.username)
        pass_ok = hmac.compare_digest(password or "", self.password)
        return user_ok and pass_ok

    def login_locked_out(self, ip: str) -> bool:
        now = time.time()
        with self._fail_lock:
            dq = self._failures.get(ip, deque())
            while dq and now - dq[0] > 60:
                dq.popleft()
            return len(dq) >= 5

    def record_failure(self, ip: str) -> None:
        with self._fail_lock:
            self._failures.setdefault(ip, deque()).append(time.time())

    # -- passive ports ------------------------------------------------------
    def allocate_passive_port(self) -> int:
        lo, hi = int(self.options["passive_port_min"]), int(self.options["passive_port_max"])
        with self._passive_lock:
            port = self._next_passive
            self._next_passive = lo if port >= hi else port + 1
            return port

    # -- events -------------------------------------------------------------
    def emit(self, event: str, username: str, remote_ip: str,
             filename: str = "", size: int | None = None) -> None:
        if self.options["trigger_on"] != event:
            return
        payload = {
            "event": event,
            "username": username,
            "remote_ip": remote_ip,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "filename": filename,
            "hints": parse_hints(filename),
        }
        if size is not None:
            payload["size_bytes"] = size
        LOG.info("Event %s from %s file=%r hints=%s",
                 event, remote_ip, filename, payload["hints"])
        self.dispatcher.submit(payload)

    # -- lifecycle ------------------------------------------------------------
    def serve(self, host: str = "0.0.0.0", port: int | None = None) -> None:
        handler = _make_handler(self)
        socketserver.ThreadingTCPServer.allow_reuse_address = True
        socketserver.ThreadingTCPServer.daemon_threads = True
        self.server = socketserver.ThreadingTCPServer(
            (host, int(self.options["ftp_port"]) if port is None else port), handler)
        LOG.info("FTP server listening on %s:%d (user %r, trigger %s, webhook %s)",
                 host, self.server.server_address[1], self.username,
                 self.options["trigger_on"],
                 "configured" if self.webhook_url else "NOT configured")
        self.server.serve_forever()

    def start_in_thread(self, host: str = "127.0.0.1", port: int = 0) -> int:
        handler = _make_handler(self)
        socketserver.ThreadingTCPServer.allow_reuse_address = True
        socketserver.ThreadingTCPServer.daemon_threads = True
        self.server = socketserver.ThreadingTCPServer((host, port), handler)
        t = threading.Thread(target=self.server.serve_forever, daemon=True)
        t.start()
        return self.server.server_address[1]

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()


def _make_handler(bridge: Bridge):
    class Handler(socketserver.StreamRequestHandler):
        timeout = 120  # idle session cap (seconds)

        # -- plumbing ---------------------------------------------------
        def reply(self, code: int, text: str) -> None:
            self.wfile.write(f"{code} {text}\r\n".encode())

        def setup(self):
            super().setup()
            self.remote_ip = self.client_address[0]
            self.username = ""
            self.authed = False
            self.cwd = "/"
            self.data_listener: socket.socket | None = None
            self.active_addr: tuple[str, int] | None = None

        def handle(self):
            try:
                self.reply(220, "Reolink FTP Bridge ready")
                while True:
                    line = self.rfile.readline(4096)
                    if not line:
                        break
                    text = line.decode("utf-8", "replace").strip()
                    if not text:
                        continue
                    cmd, _, arg = text.partition(" ")
                    cmd = cmd.upper()
                    arg = arg.strip()
                    method = getattr(self, f"ftp_{cmd}", None)
                    if method is None:
                        self.reply(502, "Command not implemented")
                        continue
                    if cmd not in ("USER", "PASS", "QUIT", "FEAT", "OPTS",
                                   "SYST", "NOOP") and not self.authed:
                        self.reply(530, "Please login with USER and PASS")
                        continue
                    if method(arg) is False:
                        break
            except (ConnectionError, socket.timeout, OSError) as exc:
                LOG.debug("Session from %s ended: %s", self.remote_ip, exc)
            finally:
                self._close_data_listener()

        def _close_data_listener(self):
            if self.data_listener is not None:
                try:
                    self.data_listener.close()
                except OSError:
                    pass
                self.data_listener = None

        def _open_data_conn(self) -> socket.socket | None:
            if self.data_listener is not None:
                self.data_listener.settimeout(30)
                try:
                    conn, _ = self.data_listener.accept()
                except OSError:
                    return None
                finally:
                    self._close_data_listener()
                conn.settimeout(60)
                return conn
            if self.active_addr is not None:
                try:
                    conn = socket.create_connection(self.active_addr, timeout=15)
                    conn.settimeout(60)
                    return conn
                except OSError:
                    return None
            return None

        # -- auth commands ------------------------------------------------
        def ftp_USER(self, arg):
            self.username = arg
            self.authed = False
            self.reply(331, "Password required")

        def ftp_PASS(self, arg):
            if bridge.login_locked_out(self.remote_ip):
                LOG.warning("Login lockout for %s", self.remote_ip)
                self.reply(530, "Too many failed attempts, try later")
                return
            if bridge.check_credentials(self.username, arg):
                self.authed = True
                LOG.info("Login ok user=%r from %s", self.username, self.remote_ip)
                self.reply(230, "Login successful")
                bridge.emit("login", self.username, self.remote_ip)
            else:
                bridge.record_failure(self.remote_ip)
                LOG.warning("Login failed user=%r from %s",
                            self.username, self.remote_ip)
                self.reply(530, "Login incorrect")

        def ftp_QUIT(self, arg):
            self.reply(221, "Goodbye")
            return False

        def ftp_NOOP(self, arg):
            self.reply(200, "OK")

        def ftp_SYST(self, arg):
            self.reply(215, "UNIX Type: L8")

        def ftp_FEAT(self, arg):
            self.wfile.write(b"211-Features:\r\n PASV\r\n EPSV\r\n UTF8\r\n211 End\r\n")

        def ftp_OPTS(self, arg):
            self.reply(200, "OK")

        # -- navigation (virtual, single directory) ------------------------
        def ftp_PWD(self, arg):
            self.reply(257, f'"{self.cwd}" is the current directory')

        ftp_XPWD = ftp_PWD

        def ftp_CWD(self, arg):
            # Accept any directory the camera asks for; everything is flat.
            self.cwd = "/" + arg.strip("/") if arg.strip("/") else "/"
            self.reply(250, "Directory changed")

        def ftp_CDUP(self, arg):
            self.cwd = "/"
            self.reply(250, "Directory changed")

        def ftp_MKD(self, arg):
            self.reply(257, f'"{arg}" created')

        ftp_XMKD = ftp_MKD

        def ftp_RMD(self, arg):
            self.reply(250, "Removed")

        ftp_XRMD = ftp_RMD

        def ftp_TYPE(self, arg):
            self.reply(200, "Type set")

        def ftp_MODE(self, arg):
            self.reply(200, "Mode set")

        def ftp_STRU(self, arg):
            self.reply(200, "Structure set")

        # -- data connection setup -----------------------------------------
        def ftp_PASV(self, arg):
            self._close_data_listener()
            self.active_addr = None
            last_err = None
            for _ in range(20):
                port = bridge.allocate_passive_port()
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    listener.bind(("0.0.0.0", port))
                    listener.listen(1)
                    break
                except OSError as exc:
                    last_err = exc
                    listener.close()
            else:
                LOG.error("No passive port available: %s", last_err)
                self.reply(425, "Cannot open data connection")
                return
            self.data_listener = listener
            advertised = str(bridge.options["advertised_host"]).strip()
            if not advertised:
                advertised = self.connection.getsockname()[0]
            ip_parts = advertised.replace(".", ",")
            self.reply(227, f"Entering Passive Mode ({ip_parts},{port >> 8},{port & 0xFF})")

        def ftp_EPSV(self, arg):
            self.ftp_PASV(arg)
            # ftp_PASV already replied 227; most cameras accept that. If a
            # client strictly needs 229 it will fall back to PASV.

        def ftp_PORT(self, arg):
            parts = arg.split(",")
            if len(parts) != 6:
                self.reply(501, "Bad PORT")
                return
            try:
                ip = ".".join(parts[:4])
                port = (int(parts[4]) << 8) + int(parts[5])
            except ValueError:
                self.reply(501, "Bad PORT")
                return
            # Only connect back to the control-connection peer (no bounce).
            if ip != self.remote_ip:
                self.reply(504, "PORT address must match control connection")
                return
            self._close_data_listener()
            self.active_addr = (ip, port)
            self.reply(200, "PORT command successful")

        def ftp_EPRT(self, arg):
            self.reply(502, "EPRT not implemented, use PASV")

        # -- transfers --------------------------------------------------------
        def ftp_STOR(self, arg):
            self._receive(arg, append=False)

        def ftp_APPE(self, arg):
            self._receive(arg, append=True)

        def _receive(self, arg, append: bool):
            raw_name = arg or "upload.bin"
            safe_name = sanitise_filename(raw_name)
            bridge.emit("upload_start", self.username, self.remote_ip,
                        filename=raw_name)
            conn = self._open_data_conn()
            if conn is None:
                self.reply(425, "Use PASV or PORT first")
                return
            self.reply(150, "Opening data connection")
            max_bytes = int(bridge.options["max_upload_mb"]) * 1024 * 1024
            save = bool(bridge.options["save_uploads"])
            out = None
            digest = hashlib.sha256()
            total = 0
            try:
                if save:
                    save_dir = Path(str(bridge.options["save_dir"]))
                    save_dir.mkdir(parents=True, exist_ok=True)
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
                    out = open(save_dir / f"{stamp}_{safe_name}",
                               "ab" if append else "wb")
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        LOG.warning("Upload %r from %s exceeded %d MB cap; aborting",
                                    raw_name, self.remote_ip,
                                    bridge.options["max_upload_mb"])
                        self.reply(552, "Upload too large")
                        return
                    digest.update(chunk)
                    if out:
                        out.write(chunk)
            except OSError as exc:
                LOG.warning("Upload %r failed: %s", raw_name, exc)
                self.reply(426, "Transfer aborted")
                return
            finally:
                conn.close()
                if out:
                    out.close()
            LOG.info("Upload complete %r (%d bytes, sha256 %s…) saved=%s",
                     raw_name, total, digest.hexdigest()[:12], save)
            if save:
                self._rotate_saved()
            self.reply(226, "Transfer complete")
            bridge.emit("upload_complete", self.username, self.remote_ip,
                        filename=raw_name, size=total)

        def _rotate_saved(self):
            save_dir = Path(str(bridge.options["save_dir"]))
            cap = int(bridge.options["max_saved_files"])
            try:
                files = sorted((p for p in save_dir.iterdir() if p.is_file()),
                               key=lambda p: p.stat().st_mtime)
                for old in files[: max(0, len(files) - cap)]:
                    old.unlink(missing_ok=True)
            except OSError as exc:
                LOG.warning("Saved-upload rotation failed: %s", exc)

        def ftp_LIST(self, arg):
            self._list(arg, detailed=True)

        def ftp_NLST(self, arg):
            self._list(arg, detailed=False)

        def _list(self, arg, detailed: bool):
            conn = self._open_data_conn()
            if conn is None:
                self.reply(425, "Use PASV or PORT first")
                return
            self.reply(150, "Opening data connection")
            lines = []
            if bridge.options["save_uploads"]:
                save_dir = Path(str(bridge.options["save_dir"]))
                if save_dir.is_dir():
                    for p in sorted(save_dir.iterdir()):
                        if not p.is_file():
                            continue
                        if detailed:
                            st = p.stat()
                            when = datetime.fromtimestamp(
                                st.st_mtime).strftime("%b %d %H:%M")
                            lines.append(
                                f"-rw-r--r-- 1 ftp ftp {st.st_size} {when} {p.name}")
                        else:
                            lines.append(p.name)
            try:
                conn.sendall(("\r\n".join(lines) + ("\r\n" if lines else "")).encode())
            finally:
                conn.close()
            self.reply(226, "Directory send OK")

        def ftp_SIZE(self, arg):
            self.reply(550, "Not available")

        def ftp_DELE(self, arg):
            # Uploads are discarded by default; pretend success so camera
            # housekeeping does not error.
            self.reply(250, "Deleted")

        def ftp_MDTM(self, arg):
            self.reply(550, "Not available")

        def ftp_RNFR(self, arg):
            self.reply(350, "Ready for RNTO")

        def ftp_RNTO(self, arg):
            self.reply(250, "Renamed")

    return Handler


def load_options() -> dict:
    path = os.environ.get("OPTIONS_FILE", "/data/options.json")
    try:
        with open(path) as fh:
            return json.load(fh)
    except FileNotFoundError:
        LOG.warning("No options file at %s; using defaults/environment", path)
        return {}
    except json.JSONDecodeError as exc:
        LOG.error("Options file %s is not valid JSON: %s", path, exc)
        return {}


def main() -> int:
    options = load_options()
    level = str(options.get("log_level", DEFAULTS["log_level"])).upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    try:
        bridge = Bridge(options)
    except ValueError as exc:
        LOG.error("%s", exc)
        return 1
    if not bridge.webhook_url:
        LOG.warning("No webhook_url/webhook_id configured — events will be "
                    "logged but no webhook will be sent.")
    try:
        bridge.serve()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
