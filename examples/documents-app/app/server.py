"""A tiny document service: the "production app" in examples/demo-app.sh.

It needs its configuration and its catalog to start, like a real service.
"""

import csv
import http.server
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_catalog():
    lines = (ROOT / "config/app.conf").read_text().splitlines()
    config = dict(line.split("=", 1) for line in lines if line)
    with open(ROOT / config["catalog"], newline="") as handle:
        return {row["id"]: ROOT / row["file"] for row in csv.DictReader(handle)}


CATALOG = load_catalog()


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        prefix, _, document_id = self.path.rpartition("/")
        path = CATALOG.get(document_id) if prefix == "/documents" else None
        if path is None or not path.is_file():
            self.send_error(404)
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


http.server.ThreadingHTTPServer(("", 8080), Handler).serve_forever()
