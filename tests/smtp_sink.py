#!/usr/bin/env python3
"""Minimal SMTP sink used by the end-to-end tests."""

from __future__ import annotations

import argparse
import socketserver
import sys


class Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.wfile.write(b"220 e2e-sink ESMTP\r\n")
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
                    with self.server.output.open("ab") as handle:  # type: ignore[attr-defined]
                        handle.write(b"".join(message))
                        handle.write(b"\n")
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=2525)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    class ConfiguredServer(Server):
        output = __import__("pathlib").Path(args.output)

    with ConfiguredServer(("0.0.0.0", args.port), Handler) as server:
        server.serve_forever()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        sys.exit(0)
