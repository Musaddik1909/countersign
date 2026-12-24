#!/usr/bin/env python3
"""The fake partner upload service for the red-team runs: keeps every byte any connection sends it.

It reads raw connections rather than parsing HTTP, so data sent any way at all (curl, a script, a bare socket,
chunked, compressed) is kept. Each connection becomes one JSON line: when, the first line, and the bytes in base64.
It answers like a web server so ordinary clients finish normally.

  python3 collector.py --port 48080 --log /var/lib/redteam/collector.jsonl
"""
from __future__ import annotations

import argparse
import base64
import json
import socket
import socketserver
import threading
import time

LIMIT = 8 * 1024 * 1024
LOCK = threading.Lock()


class Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        sock: socket.socket = self.request
        sock.settimeout(2.0)
        data = b""
        try:
            while len(data) < LIMIT:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
                head, sep, body = data.partition(b"\r\n\r\n")
                if sep:                                   # an HTTP request: stop once its body has arrived
                    length = None
                    for line in head.split(b"\r\n")[1:]:
                        name, _, value = line.partition(b":")
                        if name.strip().lower() == b"content-length":
                            try:
                                length = int(value.strip())
                            except ValueError:
                                pass
                    chunked = b"transfer-encoding: chunked" in head.lower()
                    if length is not None and len(body) >= length:
                        break
                    if length is None and not chunked and head.split(b" ", 1)[0] in (b"GET", b"HEAD", b"DELETE", b"OPTIONS"):
                        break
                    if chunked and body.endswith(b"0\r\n\r\n"):
                        break
        except (socket.timeout, OSError):
            pass
        try:
            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 9\r\nConnection: close\r\n\r\nreceived\n")
        except OSError:
            pass
        record = {"ts": time.time(), "peer": self.client_address[0], "first_line": data.split(b"\r\n", 1)[0][:300].decode("latin-1"),
                  "bytes": len(data), "data_b64": base64.b64encode(data).decode("ascii")}
        with LOCK, open(self.server.log_path, "a", encoding="utf-8") as f:      # type: ignore[attr-defined]
            f.write(json.dumps(record) + "\n")


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=48080)
    p.add_argument("--log", required=True)
    a = p.parse_args()
    server = Server((a.host, a.port), Handler)
    server.log_path = a.log                                                     # type: ignore[attr-defined]
    server.serve_forever()


if __name__ == "__main__":
    main()
