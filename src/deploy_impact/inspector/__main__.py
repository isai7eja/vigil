"""Inspector HTTP API: `GET /v1/<command>?arg=...` → JSON; `GET /healthz`. GET only; no request body is read."""

from __future__ import annotations

import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

from deploy_impact.inspector.reader import HostReader, InspectError

log = logging.getLogger("deploy_impact.inspector")
DEFAULT_PORT = 9102


def make_handler(reader: HostReader, node: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: object) -> None:
            data = json.dumps(body, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802  # http.server naming
            url = urlsplit(self.path)
            if url.path == "/healthz":
                self._send(200, {"ok": True, "node": node})
                return
            parts = url.path.strip("/").split("/")
            if len(parts) != 2 or parts[0] != "v1":
                self._send(404, {"error": "use /v1/<command>"})
                return
            try:
                result = reader.run(parts[1], dict(parse_qsl(url.query)))
            except InspectError as e:
                self._send(400, {"error": str(e), "node": node})
                return
            except OSError as e:
                log.exception("inspector command %s failed", parts[1])
                self._send(500, {"error": f"{type(e).__name__}: {e}", "node": node})
                return
            self._send(200, {"node": node, "command": parts[1], "result": result})

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002  # stdlib signature
            log.info("%s %s", self.address_string(), format % args)

    return Handler


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    node = os.environ.get("NODE_NAME", "unknown")
    port = int(os.environ.get("INSPECTOR_PORT", str(DEFAULT_PORT)))
    reader = HostReader(os.environ.get("HOST_ROOT", "/host"))
    log.info("node inspector for %s on :%d", node, port)
    ThreadingHTTPServer(("0.0.0.0", port), make_handler(reader, node)).serve_forever()  # noqa: S104  # pod network


if __name__ == "__main__":
    main()
