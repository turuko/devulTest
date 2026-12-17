"""The model proxy (4c step 2a, decisions 148, 155, 211): the one place a model credential is read. An
agent's harness is pointed here with its lease token where a key would go; the proxy asks the
coordinator whether that token belongs to a live lease, whose API it may call, how it pays and
whether its budget is spent, puts the real credential on the request, sends it to that provider and
streams the answer back as it comes - counting the tokens in it as it passes, and reporting them, so
each lease's spend is kept here whatever its harness. Providers by path: /anthropic/v1/... and
/openai/v1/...; a bare /v1/... is Anthropic's, as before. It runs as a service of its own, under a
user that alone can read the key files - not the coordinator, and never an agent. Standard library."""
from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te",
       "trailers", "transfer-encoding", "upgrade", "host", "content-length"}
CREDENTIALS = {"x-api-key", "authorization"}          # whatever the agent sent there is its lease token
ENCODING = {"accept-encoding"}                        # answers asked for plain, so the meter can read them
COUNTED = ("/messages", "/responses", "/chat/completions")   # the paths whose answers are billed
MAX_BODY = 32 * 1024 * 1024
MAX_COUNTED = 8 * 1024 * 1024                         # a non-streamed answer read for its counts, at most


@dataclass(frozen=True)
class Provider:
    """One model API: where it is, and the files holding the credential for each way of paying."""
    name: str
    upstream: str
    files: dict[str, Path | None]

    @property
    def target(self) -> urllib.parse.SplitResult:
        return urllib.parse.urlsplit(self.upstream)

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
        if self.name == "anthropic" and auth == "api-key":
            return "x-api-key", secret
        return "authorization", f"Bearer {secret}"


class Proxy:
    def __init__(self, port: int, upstream: str, coordinator: str, api_key_file: Path | None,
                 oauth_token_file: Path | None, openai_key_file: Path | None = None,
                 openai_upstream: str = "https://api.openai.com"):
        self.providers = {"anthropic": Provider("anthropic", upstream, {"api-key": api_key_file,
                                                                         "subscription": oauth_token_file})}
        if openai_key_file is not None:
            self.providers["openai"] = Provider("openai", openai_upstream, {"api-key": openai_key_file})
        for p in self.providers.values():
            if p.target.scheme not in ("https", "http") or not p.target.hostname:
                raise ValueError(f"'{p.upstream}' is not an http(s) address")
        self.coordinator = coordinator.rstrip("/")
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
        routes = ", ".join(f"/{p.name}/ -> {p.upstream}" for p in self.providers.values())
        print(f"model proxy on 127.0.0.1:{self.server.server_address[1]}: {routes}", flush=True)
        self.server.serve_forever()

    # --- one request -------------------------------------------------------------------------------

    def forward(self, h: BaseHTTPRequestHandler) -> None:
        started = time.monotonic()
        name, path = _route(h.path)
        if not path.startswith("/v1/"):
            return _error(h, 404, "not_found_error", "only a model API's /v1/ paths pass here", name)
        token = (h.headers.get("x-api-key") or "").strip()
        if not token and (h.headers.get("authorization") or "").lower().startswith("bearer "):
            token = h.headers["authorization"][7:].strip()
        lease, refusal = self.lease(token) if token else (None, None)
        if lease is None:
            return _error(h, 401, "authentication_error", "not the token of a live devulTest lease", name)
        if refusal:
            return _error(h, 400, "invalid_request_error", refusal, name)
        if lease.get("provider", "anthropic") != name:
            return _error(h, 403, "permission_error", f"this lease's model is {lease.get('provider')}'s, not {name}'s", name)
        provider = self.providers.get(name)
        credential = provider.credential(lease["auth"]) if provider else None
        if provider is None or credential is None:
            return _error(h, 500, "api_error", f"the proxy holds no {name} credential for {lease['auth']}", name)
        if h.headers.get("transfer-encoding"):
            return _error(h, 411, "invalid_request_error", "send a Content-Length", name)
        length = int(h.headers.get("content-length") or 0)
        if length > MAX_BODY:
            return _error(h, 413, "request_too_large", "request too large", name)
        body = h.rfile.read(length) if length else None
        asked = _model_of(body)
        headers = {k: v for k, v in h.headers.items() if k.lower() not in HOP | CREDENTIALS | ENCODING}
        headers[credential[0]] = credential[1]
        headers["Accept-Encoding"] = "identity"
        target = provider.target
        connection_type = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
        upstream = connection_type(target.hostname or "", target.port, timeout=600)
        try:
            upstream.request(h.command, target.path.rstrip("/") + path, body=body, headers=headers)
            answer = upstream.getresponse()
        except OSError as e:
            upstream.close()
            return _error(h, 502, "api_error", f"the provider could not be reached: {e}", name)
        meter = Meter(name, answer.getheader("content-type") or "")
        try:
            h.send_response(answer.status)
            for header, value in answer.getheaders():
                if header.lower() not in HOP:
                    h.send_header(header, value)
            h.send_header("Transfer-Encoding", "chunked")
            h.end_headers()
            while chunk := answer.read1(65536):        # as it comes - a streamed answer stays a stream
                meter.feed(chunk)
                h.wfile.write(b"%X\r\n%s\r\n" % (len(chunk), chunk))
                h.wfile.flush()
            h.wfile.write(b"0\r\n\r\n")
            h.wfile.flush()
        except OSError:
            h.close_connection = True                  # the agent went away mid-answer
        finally:
            upstream.close()
        counts = meter.finish()
        if counts:                                     # what the provider counted is spent, answered or not
            self.report(token, name, meter.model or asked, counts)
        print(f"lease {lease['lease']} {h.command} {name}{path} -> {answer.status} in {time.monotonic() - started:.1f} s"
              + (f", {sum(counts.values())} tokens" if counts else ""), flush=True)
        if not counts and 200 <= answer.status < 300 and path.split("?")[0].endswith(COUNTED):
            encoding = (answer.getheader("content-encoding") or "").strip().lower()
            why = (f"the answer came compressed ({encoding})" if encoding not in ("", "identity")
                   else "no usage in the answer")
            print(f"lease {lease['lease']} not counted: {why}", flush=True)

    # --- who may, and with what --------------------------------------------------------------------

    def lease(self, token: str) -> tuple[dict | None, str | None]:
        """({'lease', 'auth', 'provider'}, None) for a live lease's token; (lease, why) when its budget
        is spent; (None, None) otherwise - asked of the coordinator on every request, so a lease that
        has ended loses the model at once."""
        request = urllib.request.Request(f"{self.coordinator}/lease/model", data=b"{}", method="POST",
                                         headers={"Authorization": f"Bearer {token}",
                                                  "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                found = json.loads(response.read())
        except urllib.error.HTTPError as e:
            if e.code != 402:
                return None, None
            try:
                found = json.loads(e.read())
            except ValueError:
                return None, None
            return (found, str(found.get("error") or "the lease's budget is spent")) if isinstance(found, dict) else (None, None)
        except (urllib.error.URLError, OSError, ValueError):
            return None, None
        if not isinstance(found, dict) or found.get("auth") not in ("api-key", "subscription"):
            return None, None
        return found, None

    def report(self, token: str, provider: str, model: str | None, counts: dict) -> None:
        """One answer's counts, to the coordinator - which prices them against the lease (211)."""
        data = json.dumps({"provider": provider, "model": model, "counts": counts}).encode()
        request = urllib.request.Request(f"{self.coordinator}/lease/usage", data=data, method="POST",
                                         headers={"Authorization": f"Bearer {token}",
                                                  "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                response.read()
        except (urllib.error.URLError, OSError) as e:
            print(f"usage not recorded ({provider} {model}, {counts}): {e}", flush=True)


class Meter:
    """The token counts in an answer, read as it passes: a stream's `data:` events, or a whole JSON
    body. Anthropic's and OpenAI's shapes alike, Messages, Responses and Chat Completions; input is
    kept apart from cache reads (`cached`) and Anthropic's cache writes. Streamed counts are running
    totals, so the largest seen of each is the answer's."""

    def __init__(self, provider: str, content_type: str):
        self.provider, self.sse = provider, "text/event-stream" in content_type.lower()
        self.pending, self.body, self.seen, self.model = b"", bytearray(), {}, None

    def feed(self, chunk: bytes) -> None:
        if self.sse:
            lines = (self.pending + chunk).split(b"\n")
            self.pending = lines.pop()
            if len(self.pending) > 1 << 20:            # no event this long is one counts come in
                self.pending = b""
            for line in lines:
                self._line(line)
        elif len(self.body) < MAX_COUNTED:
            self.body += chunk[:MAX_COUNTED - len(self.body)]

    def finish(self) -> dict | None:
        if self.sse:
            self._line(self.pending)
        else:
            try:
                self._take(json.loads(bytes(self.body)))
            except ValueError:
                pass
        return dict(self.seen) if any(self.seen.values()) else None

    def _line(self, line: bytes) -> None:
        line = line.strip()
        if line.startswith(b"data:"):
            try:
                self._take(json.loads(line[5:]))
            except ValueError:
                pass

    def _take(self, obj: object) -> None:
        if not isinstance(obj, dict):
            return
        for holder in (obj, obj.get("message"), obj.get("response")):
            if not isinstance(holder, dict):
                continue
            if isinstance(holder.get("model"), str):
                self.model = holder["model"][:100]
            if isinstance(holder.get("usage"), dict):
                self._usage(holder["usage"])

    def _usage(self, u: dict) -> None:
        n = lambda v: v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0
        details = u.get("input_tokens_details") or u.get("prompt_tokens_details") or {}
        cached = n(u.get("cache_read_input_tokens")) or (n(details.get("cached_tokens")) if isinstance(details, dict) else 0)
        given = n(u.get("input_tokens", u.get("prompt_tokens")))
        if self.provider == "openai":                  # OpenAI counts cache reads inside input; Anthropic apart
            given = max(given - cached, 0)
        got = {"input": given, "cached": cached, "cache_write": n(u.get("cache_creation_input_tokens")),
               "output": n(u.get("output_tokens", u.get("completion_tokens")))}
        for key, value in got.items():
            self.seen[key] = max(self.seen.get(key, 0), value)


def _route(path: str) -> tuple[str, str]:
    """(provider, the provider's own path): /openai/v1/... is OpenAI's, /anthropic/v1/... and a bare
    /v1/... Anthropic's."""
    for name in ("anthropic", "openai"):
        if path.startswith(f"/{name}/"):
            return name, path[len(name) + 1:]
    return "anthropic", path


def _model_of(body: bytes | None) -> str | None:
    try:
        model = json.loads(body).get("model") if body else None
    except (ValueError, AttributeError):
        return None
    return model[:100] if isinstance(model, str) else None


def _error(h: BaseHTTPRequestHandler, status: int, kind: str, message: str, provider: str = "anthropic") -> None:
    """An answer shaped like the provider's own errors, so the harness reports it plainly."""
    shape = ({"error": {"message": message, "type": kind, "code": None}} if provider == "openai"
             else {"type": "error", "error": {"type": kind, "message": message}})
    data = json.dumps(shape).encode()
    h.close_connection = True                       # a body left unread must not become the next request
    h.send_response(status)
    h.send_header("Connection", "close")
    h.send_header("Content-Type", "application/json")
    h.send_header("Content-Length", str(len(data)))
    h.end_headers()
    h.wfile.write(data)
    print(f"refused {h.command} {h.path.split('?')[0]}: {status} {message}", flush=True)