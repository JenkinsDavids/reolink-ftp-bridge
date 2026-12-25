#!/usr/bin/env python3
"""Local tests: simulate a camera with ftplib against the bridge on
localhost, capture webhooks with a local HTTP listener.

Run:  python3 tests/test_bridge.py
No third-party packages needed.
"""

import ftplib
import io
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "reolink_ftp_bridge" / "app"))
from server import Bridge, parse_hints, sanitise_filename  # noqa: E402

WEBHOOKS = []


class Capture(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        WEBHOOKS.append(json.loads(body))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


def start_capture():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Capture)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def make_bridge(webhook_port, **overrides):
    options = {
        "ftp_username": "garden-cam",
        "ftp_password": "test-password-not-real",
        "webhook_url": f"http://127.0.0.1:{webhook_port}/api/webhook/test-id",
        "trigger_on": "upload_start",
        "debounce_seconds": 1,
        "passive_port_min": 40100,
        "passive_port_max": 40110,
        "advertised_host": "127.0.0.1",
        "save_uploads": False,
    }
    options.update(overrides)
    bridge = Bridge(options)
    port = bridge.start_in_thread()
    return bridge, port


def upload(port, filename, data=b"\xff\xd8fake-jpeg", password="test-password-not-real"):
    ftp = ftplib.FTP()
    ftp.connect("127.0.0.1", port, timeout=10)
    ftp.login("garden-cam", password)
    ftp.storbinary(f"STOR {filename}", io.BytesIO(data))
    ftp.quit()


PASS = []
FAIL = []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print(f"{'PASS' if condition else 'FAIL'}  {name}" + (f"  {detail}" if detail else ""))


def main():
    capture, wh_port = start_capture()

    # Unit: filename sanitising + hint parsing
    check("traversal filename sanitised",
          sanitise_filename("../../etc/passwd") == "passwd")
    check("windows traversal sanitised",
          sanitise_filename("..\\..\\evil.jpg") == "evil.jpg")
    check("hints parsed (person)", parse_hints("cam_person_20261225.jpg") == ["person"])
    check("hints parsed (pet)", "pet" in parse_hints("/2026/12/cat_0300.jpg"))
    check("no hints in plain name", parse_hints("IMG_0001.jpg") == [])

    # Weak credentials refused at startup
    try:
        Bridge({"ftp_username": "x", "ftp_password": "short"})
        check("weak password refused", False)
    except ValueError:
        check("weak password refused", True)

    bridge, port = make_bridge(wh_port)
    try:
        # Wrong password: rejected, no webhook
        WEBHOOKS.clear()
        try:
            upload(port, "person_1.jpg", password="wrong-password")
            check("wrong password rejected", False)
        except ftplib.error_perm:
            check("wrong password rejected", True)
        time.sleep(1.4)
        check("wrong password fires no webhook", WEBHOOKS == [],
              f"got {len(WEBHOOKS)}")

        # Anonymous login refused
        try:
            ftp = ftplib.FTP()
            ftp.connect("127.0.0.1", port, timeout=10)
            ftp.login("anonymous", "anon@example.com")
            check("anonymous refused", False)
            ftp.quit()
        except ftplib.error_perm:
            check("anonymous refused", True)

        # Correct login + one upload -> exactly one webhook, right payload
        WEBHOOKS.clear()
        upload(port, "Garden_person_20261225114900.jpg")
        time.sleep(1.6)
        check("one upload = one webhook", len(WEBHOOKS) == 1,
              f"got {len(WEBHOOKS)}")
        if WEBHOOKS:
            wh = WEBHOOKS[0]
            check("payload event", wh["event"] == "upload_start")
            check("payload count", wh["count"] == 1)
            check("payload filename raw",
                  wh["filenames"] == ["Garden_person_20261225114900.jpg"])
            check("payload hints", wh["hints"] == ["person"])
            check("payload username", wh["username"] == "garden-cam")
            check("payload remote_ip", wh["remote_ip"] == "127.0.0.1")
            check("payload timestamp", bool(wh["timestamp"]))
            check("password not in payload",
                  "test-password-not-real" not in json.dumps(wh))

        # Burst: 3 uploads inside the debounce window -> one webhook, count 3
        WEBHOOKS.clear()
        ftp = ftplib.FTP()
        ftp.connect("127.0.0.1", port, timeout=10)
        ftp.login("garden-cam", "test-password-not-real")
        for name in ("pet_1.jpg", "pet_2.jpg", "clip.mp4"):
            ftp.storbinary(f"STOR {name}", io.BytesIO(b"x" * 2048))
        ftp.quit()
        time.sleep(1.6)
        check("burst coalesced to one webhook", len(WEBHOOKS) == 1,
              f"got {len(WEBHOOKS)}")
        if WEBHOOKS:
            check("burst count is 3", WEBHOOKS[0]["count"] == 3,
                  f"count={WEBHOOKS[0]['count']}")
            check("burst hints include pet", "pet" in WEBHOOKS[0]["hints"])

        # Traversal upload name does not escape / crash
        WEBHOOKS.clear()
        upload(port, "../../tmp/evil_person.jpg")
        time.sleep(1.6)
        check("traversal upload handled, webhook fired", len(WEBHOOKS) == 1)

        # CWD/MKD dance cameras often do before uploading
        WEBHOOKS.clear()
        ftp = ftplib.FTP()
        ftp.connect("127.0.0.1", port, timeout=10)
        ftp.login("garden-cam", "test-password-not-real")
        ftp.cwd("/2026/12/25")
        try:
            ftp.mkd("Garden")
        except ftplib.error_perm:
            pass
        ftp.storbinary("STOR motion_1.jpg", io.BytesIO(b"y" * 512))
        ftp.quit()
        time.sleep(1.6)
        check("CWD/MKD then upload works", len(WEBHOOKS) == 1)
    finally:
        bridge.stop()

    # trigger_on=login fires on login alone (robertklep-style, lowest latency)
    bridge2, port2 = make_bridge(wh_port, trigger_on="login", debounce_seconds=0)
    try:
        WEBHOOKS.clear()
        ftp = ftplib.FTP()
        ftp.connect("127.0.0.1", port2, timeout=10)
        ftp.login("garden-cam", "test-password-not-real")
        ftp.quit()
        time.sleep(0.5)
        check("login trigger fires once", len(WEBHOOKS) == 1
              and WEBHOOKS[0]["event"] == "login")
    finally:
        bridge2.stop()

    capture.shutdown()
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
