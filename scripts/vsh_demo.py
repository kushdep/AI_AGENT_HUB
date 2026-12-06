"""Local demo page for the vehicle-service-history workflow: upload files, see the metrics, open the PDF.

    uv run python scripts/vsh_demo.py            # then open http://localhost:8765

Serves scripts/vsh_demo.html and forwards two calls to the Hub API (default http://localhost:8080), adding the
gateway token from .env and a fixed identity, so the browser needs no token and no CORS:
  POST /api/invoke          -> POST /v1/workflows/vehicle-service-history/invoke (the multipart body as is)
  GET  /api/reports/{id}/pdf -> GET /v1/service-history/reports/{id}/pdf
Settings (env): VSH_API, VSH_PORT, VSH_TENANT, VSH_USER, VSH_ROLES.
shortcut: local demo only (binds 127.0.0.1, one fixed identity); a real FE calls the API with its own auth.
"""

from __future__ import annotations

import os
import re
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = Path(__file__).with_name("vsh_demo.html")
API = os.getenv("VSH_API", "http://localhost:8080").rstrip("/")
PORT = int(os.getenv("VSH_PORT", "8765"))
REPORT_PDF = re.compile(r"^/api/reports/(VHP-\d{8}-\d{3,})/pdf$")


def token() -> str:
    if os.getenv("GATEWAY_TOKEN"):
        return os.environ["GATEWAY_TOKEN"]
    for line in (ROOT / ".env").read_text().splitlines():
        if line.startswith("GATEWAY_TOKEN="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("GATEWAY_TOKEN is not set and not in .env")


HEADERS = {
    "Authorization": f"Bearer {token()}",
    "X-Tenant-Id": os.getenv("VSH_TENANT", "acme"),
    "X-User-Id": os.getenv("VSH_USER", "user-1"),
    "X-Roles": os.getenv("VSH_ROLES", "tenant.admin"),
}


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _forward(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        content_type: str | None = None,
        key: str | None = None,
    ) -> None:
        headers = dict(HEADERS) | ({"Content-Type": content_type} if content_type else {})
        headers |= {"Idempotency-Key": key} if key else {}
        request = urllib.request.Request(API + path, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=960) as resp:  # the workflow's own cap is 900 s
                self._send(resp.status, resp.read(), resp.headers.get("Content-Type", "application/json"))
        except urllib.error.HTTPError as exc:
            self._send(exc.code, exc.read(), exc.headers.get("Content-Type", "application/json"))
        except (urllib.error.URLError, TimeoutError) as exc:
            msg = f'{{"error": {{"code": "API_UNREACHABLE", "message": "{API}: {exc}"}}}}'
            self._send(502, msg.encode(), "application/json")

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        elif m := REPORT_PDF.match(self.path):
            self._forward("GET", f"/v1/service-history/reports/{m.group(1)}/pdf")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/api/invoke":
            return self._send(404, b"not found", "text/plain")
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        # The store and report steps write to the database: the Hub runs write tools only with an
        # Idempotency-Key. One fresh key per upload (a real FE keeps it to retry the same upload safely).
        key = self.headers.get("Idempotency-Key") or f"vsh-demo-{uuid.uuid4()}"
        self._forward(
            "POST",
            "/v1/workflows/vehicle-service-history/invoke",
            body,
            self.headers.get("Content-Type"),
            key,
        )


if __name__ == "__main__":
    print(f"VSH demo on http://localhost:{PORT}  ->  {API}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
