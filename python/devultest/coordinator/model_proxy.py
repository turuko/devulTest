"""The model proxy (4c step 2a, decisions 148, 155): the one place a model credential is read. An
agent's harness is pointed here with its lease token where a key would go; the proxy asks the
coordinator whether that token belongs to a live lease and how that lease pays, puts the real
credential on the request, sends it to the provider and streams the answer back as it comes. It runs
as a service of its own, under a user that alone can read the key files - not the coordinator, and
never an agent. Standard library only."""
from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te",
       "trailers", "transfer-encoding", "upgrade", "host", "content-length"}
CREDENTIALS = {"x-api-key", "authorization"}          # whatever the agent sent there is its lease token
MAX_BODY = 32 * 1024 * 1024


class Proxy:
    def __init__(self, port: int, upstream: str, coordinator: str, api_key_file: Path | None,
                 oauth_token_file: Path | None):
        target = urllib.parse.urlsplit(upstream)
        if target.scheme not in ("https", "http") or not target.hostname:
            raise ValueError(f"'{upstream}' is not an http(s) address")
        self.target, self.coordinator = target, coordinator.rstrip("/")
        self.files = {"api-key": api_key_file, "subscription": oauth_token_file}
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"             # keep-alive, and chunked answers for streams

            def log_message(self, format: str, *args) -> None:
                pass

            def do_GET(self):
                proxy.forward(self)

            def do_POST(self):
                proxy.forward(self)

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True

    def serve(self) -> None:
        print(f"model proxy on 127.0.0.1:{self.server.server_address[1]} -> {self.target.geturl()}", flush=True)
        self.server.serve_forever()

    # --- one request -------------------------------------------------------------------------------

    def forward(self, h: BaseHTTPRequestHandler) -> None:
        started = time.monotonic()
        path = h.path
        if not path.startswith("/v1/"):
            return _error(h, 404, "not_found_error", "only the model API's /v1/ paths pass here")
        token = (h.headers.get("x-api-key") or "").strip()
        if not token and (h.headers.get("authorization") or "").lower().startswith("bearer "):
            token = h.headers["authorization"][7:].strip()
        lease = self.lease(token) if token else None
        if lease is None:
            return _error(h, 401, "authentication_error", "not the token of a live devulTest lease")
        credential = self.credential(lease["auth"])
        if credential is None:
            return _error(h, 500, "api_error", f"the proxy holds no credential for {lease['auth']}")
        if h.headers.get("transfer-encoding"):
            return _error(h, 411, "invalid_request_error", "send a Content-Length")
        length = int(h.headers.get("content-length") or 0)
        if length > MAX_BODY:
            return _error(h, 413, "request_too_large", "request too large")
        body = h.rfile.read(length) if length else None
        headers = {k: v for k, v in h.headers.items() if k.lower() not in HOP | CREDENTIALS}
        headers[credential[0]] = credential[1]
        connection_type = http.client.HTTPSConnection if self.target.scheme == "https" else http.client.HTTPConnection
        upstream = connection_type(self.target.hostname or "", self.target.port, timeout=600)
        try:
            upstream.request(h.command, self.target.path.rstrip("/") + path, body=body, headers=headers)
            answer = upstream.getresponse()
        except OSError as e:
            upstream.close()
            return _error(h, 502, "api_error", f"the provider could not be reached: {e}")
        try:
            h.send_response(answer.status)
            for name, value in answer.getheaders():
                if name.lower() not in HOP:
                    h.send_header(name, value)
            h.send_header("Transfer-Encoding", "chunked")
            h.end_headers()
            while chunk := answer.read1(65536):        # as it comes - a streamed answer stays a stream
                h.wfile.write(b"%X\r\n%s\r\n" % (len(chunk), chunk))
                h.wfile.flush()
            h.wfile.write(b"0\r\n\r\n")
            h.wfile.flush()
        except OSError:
            h.close_connection = True                  # the agent went away mid-answer
        finally:
            upstream.close()
        print(f"lease {lease['lease']} {h.command} {path} -> {answer.status} in {time.monotonic() - started:.1f} s",
              flush=True)

    # --- who may, and with what --------------------------------------------------------------------

    def lease(self, token: str) -> dict | None:
        """{'lease': id, 'auth': 'api-key' | 'subscription'} for a live lease's token, asked of the
        coordinator on every request - a lease that has ended loses the model at once; None otherwise."""
        request = urllib.request.Request(f"{self.coordinator}/lease/model", data=b"{}", method="POST",
                                         headers={"Authorization": f"Bearer {token}",
                                                  "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                found = json.loads(response.read())
        except (urllib.error.URLError, OSError, ValueError):
            return None
        if not isinstance(found, dict) or found.get("auth") not in self.files:
            return None
        return found

    def credential(self, auth: str) -> tuple[str, str] | None:
        """The header the provider wants, read from its file each time - a rotated key needs no restart."""
        path = self.files.get(auth)
        if path is None:
            return None
        try:
            secret = path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not secret:
            return None
        return ("x-api-key", secret) if auth == "api-key" else ("authorization", f"Bearer {secret}")


def _error(h: BaseHTTPRequestHandler, status: int, kind: str, message: str) -> None:
    """An answer shaped like the provider's own errors, so the harness reports it plainly."""
    data = json.dumps({"type": "error", "error": {"type": kind, "message": message}}).encode()
    h.close_connection = True                       # a body left unread must not become the next request
    h.send_response(status)
    h.send_header("Connection", "close")
    h.send_header("Content-Type", "application/json")
    h.send_header("Content-Length", str(len(data)))
    h.end_headers()
    h.wfile.write(data)
    print(f"refused {h.command} {h.path.split('?')[0]}: {status} {message}", flush=True)