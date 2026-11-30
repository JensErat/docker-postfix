#!/usr/bin/env python3
"""Minimal authenticated SMTP sink used by the end-to-end tests."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import secrets
import socket
import socketserver
import sys


class Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        banner = "220 e2e-sink %s ESMTP\r\n" % self.server.banner_token  # type: ignore[attr-defined]
        self.wfile.write(banner.encode("ascii"))
        in_data = False
        message: list[bytes] = []

        while True:
            raw = self.rfile.readline()
            if not raw:
                return
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            command = line.upper()

            if in_data:
                if line == ".":
                    record = {
                        "sink_token": self.server.banner_token,  # type: ignore[attr-defined]
                        "message": b"".join(message).decode("utf-8", errors="replace"),
                    }
                    # One append per accepted message keeps concurrent JSONL records intact.
                    with self.server.output.open("a", encoding="utf-8") as handle:  # type: ignore[attr-defined]
                        handle.write(json.dumps(record, sort_keys=True) + "\n")
                    message.clear()
                    in_data = False
                    self.wfile.write(b"250 2.0.0 Queued\r\n")
                else:
                    message.append(raw)
                continue

            if command.startswith("EHLO") or command.startswith("HELO"):
                self.wfile.write(b"250-e2e-sink\r\n250 HELP\r\n")
            elif command.startswith("MAIL FROM"):
                self.wfile.write(b"250 2.1.0 Sender OK\r\n")
            elif command.startswith("RCPT TO"):
                self.wfile.write(b"250 2.1.5 Recipient OK\r\n")
            elif command == "DATA":
                self.wfile.write(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                in_data = True
            elif command == "RSET":
                self.wfile.write(b"250 2.0.0 Reset\r\n")
            elif command == "NOOP":
                self.wfile.write(b"250 2.0.0 OK\r\n")
            elif command == "QUIT":
                self.wfile.write(b"221 2.0.0 Bye\r\n")
                return
            else:
                self.wfile.write(b"250 2.0.0 OK\r\n")


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def process_start_time(pid: int) -> str:
    """Return Linux /proc field 22, which distinguishes a reused PID."""
    stat = pathlib.Path("/proc/%d/stat" % pid).read_text(encoding="ascii")
    return stat.rsplit(")", 1)[1].split()[19]


def write_ready_file(path: pathlib.Path, token: str, host: str, port: int) -> None:
    ready = {
        "pid": os.getpid(),
        "start_time": process_start_time(os.getpid()),
        "banner_token": token,
        "host": host,
        "port": port,
    }
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(ready, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=2525)
    parser.add_argument("--output", type=pathlib.Path, required=True)
    parser.add_argument("--ready-file", type=pathlib.Path)
    parser.add_argument("--banner-token", default=secrets.token_hex(16))
    args = parser.parse_args()

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.touch(exist_ok=True)

    class ConfiguredServer(Server):
        output = args.output
        banner_token = args.banner_token

    with ConfiguredServer((args.host, args.port), Handler) as server:
        if args.ready_file is not None:
            args.ready_file.parent.mkdir(parents=True, exist_ok=True)
            interface = socket.gethostbyname(socket.gethostname())
            write_ready_file(args.ready_file, args.banner_token, interface, args.port)
        server.serve_forever()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        sys.exit(0)
