#!/usr/bin/env python3
"""Serve explicitly published self-contained reports over a systemd socket."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import socket
from urllib.parse import urlsplit


class ReportHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_report(include_body=True)

    def do_HEAD(self):
        self.send_report(include_body=False)

    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def send_report(self, include_body):
        try:
            path = urlsplit(self.path).path
        except ValueError:
            self.send_error(400)
            return
        report = self.server.reports.get(path)
        if report is None:
            self.send_error(404)
            return
        try:
            body = report.read_bytes()
        except OSError:
            self.send_error(503, "Report temporarily unavailable")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache, private")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if include_body:
            self.wfile.write(body)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resident", required=True, type=Path)
    parser.add_argument("--newborn", type=Path)
    options = parser.parse_args()

    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        parser.error("Exactly one systemd listening socket is required.")

    with ThreadingHTTPServer(("", 0), ReportHandler, bind_and_activate=False) as server:
        server.socket.close()
        server.socket = socket.socket(fileno=3)
        server.server_address = server.socket.getsockname()
        server.reports = {"/": options.resident}
        if options.newborn:
            server.reports["/newborn/"] = options.newborn
        server.serve_forever()


if __name__ == "__main__":
    main()
