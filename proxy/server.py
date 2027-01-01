"""Reverse proxy for Anthropic API with middleware pipeline and SSE streaming."""

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from urllib.parse import urlparse
from aiohttp import web, ClientSession, ClientTimeout, TCPConnector

from middleware import Middleware, ProxyRequest, ProxyResponse
from middleware.base import decompress

# Regex to normalize volatile cch= hash in billing header so caching works
_CCH_RE = re.compile(r'cch=[0-9a-f]+')

logger = logging.getLogger("voitta-desktop.proxy")

# Headers to NOT forward between client and upstream
HOP_BY_HOP = frozenset({
    "transfer-encoding", "connection", "keep-alive",
    "proxy-authenticate", "proxy-authorization", "te",
    "trailers", "upgrade", "host", "content-length",
})

DEFAULT_UPSTREAM_URL = "https://api.anthropic.com"


class AnthropicProxy:
    """Reverse proxy that forwards requests to an Anthropic-compatible upstream."""

    def __init__(
        self,
        middlewares: list[Middleware] | None = None,
        port: int = 18900,
        upstream_url: str = DEFAULT_UPSTREAM_URL,
        llm=None,
    ):
        self.middlewares = middlewares or []
        # llmgw.web.LlmAccounts: picks the account each request goes to. None,
        # or its "As is", leaves every request on the path below unchanged.
        self.llm = llm
        self.port = port
        self.set_upstream(upstream_url)
        self._session: ClientSession | None = None
        self._app: web.Application | None = None
        self._runner: web.AppRunner | None = None

    def set_upstream(self, upstream_url: str | None) -> None:
        """Where "as is" requests go. Safe while running: each request reads it afresh."""
        self.upstream_url = (upstream_url or DEFAULT_UPSTREAM_URL).rstrip("/")
        self._upstream_host = urlparse(self.upstream_url).netloc

    async def start(self):
        """Start the proxy server."""
        self._session = ClientSession(
            connector=TCPConnector(limit=20),
            timeout=ClientTimeout(
                total=None,       # no overall deadline — streams can run for minutes
                sock_read=600,    # 10 min between chunks — thinking can go silent for a while
                sock_connect=30,  # 30s to establish connection
            ),
            auto_decompress=False,
        )
        self._app = web.Application(client_max_size=0)
        if self.llm:
            await self.llm.start()
            self.llm.add_routes(self._app.router)  # before the catch-all below
        self._app.router.add_route("*", "/{path:.*}", self._handle)
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", self.port)
        try:
            await site.start()
        except BaseException:
            # The port is taken (or the bind failed otherwise): release what was
            # opened above, so a failed start leaves nothing behind.
            await self.stop()
            raise
        logger.info("LLM proxy listening on http://127.0.0.1:%d", self.port)

    async def stop(self):
        """Shut down the proxy server."""
        if self._session:
            await self._session.close()
        if self.llm:
            await self.llm.stop()
        if self._runner:
            await self._runner.cleanup()

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        """Handle an incoming request: run middleware, forward, stream back."""
        try:
            return await self._handle_inner(request)
        except Exception as e:
            logger.error("Unhandled error in proxy handler: %s", e, exc_info=True)
            return web.Response(status=502, text=f"Proxy error: {e}")

    async def _handle_inner(self, request: web.Request) -> web.StreamResponse:
        started_at = time.monotonic()
        body = await request.read()

        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP}
        proxy_req = ProxyRequest(
            method=request.method,
            path=request.path_qs,
            headers=headers,
            body=body,
        )

        recv_kb = len(body) / 1024
        logger.debug("VOL recv %s %.1f KB", request.path.split("?")[0], recv_kb)

        # Every middleware that completes on_request MUST get a matching
        # on_response_done — otherwise the request leaks into RequestLogger's
        # _pending dict and the watchdog reports it forever (we've seen a 49h
        # leak from upstream-failure and middleware-failure exit paths).
        started_mws: list[Middleware] = []
        proxy_resp: ProxyResponse | None = None
        routed = None  # an llm account's answer, when the request isn't "As is"
        decision = None
        try:
            # Run request middleware
            for mw in self.middlewares:
                mw_started_at = time.monotonic()
                try:
                    proxy_req = await mw.on_request(proxy_req)
                except Exception as e:
                    logger.error("Middleware %s.on_request failed: %s", type(mw).__name__, e, exc_info=True)
                    return web.Response(status=502, text=f"Middleware error: {e}")
                started_mws.append(mw)
                mw_duration_ms = int((time.monotonic() - mw_started_at) * 1000)
                if mw_duration_ms >= 250:
                    logger.info("Middleware %s.on_request took %d ms for %s",
                                type(mw).__name__, mw_duration_ms, proxy_req.path)

            if self.llm and self.llm.router:
                decision = await self.llm.router.route(
                    proxy_req.method, proxy_req.path, proxy_req.headers, proxy_req.body)
                routed = decision.routed

            if routed is not None:
                upstream_resp = routed
                proxy_req.answered_by = ((decision.entry.get("upstream") or {}).get("host")
                                         or decision.entry.get("provider") or "router")
                logger.debug("LLM %s -> %s via %s (%d)", proxy_req.path.split("?")[0],
                             decision.entry.get("account"), decision.entry.get("route"), routed.status)
            else:
                # Forward to upstream ("As is")
                upstream_url = f"{self.upstream_url}{proxy_req.path}"
                upstream_headers = dict(proxy_req.headers)
                upstream_headers["Host"] = self._upstream_host
                if proxy_req.body:
                    upstream_headers["Content-Length"] = str(len(proxy_req.body))

                sent_kb = len(proxy_req.body or b"") / 1024
                logger.debug("VOL send %s %.1f KB (delta %+.1f KB)",
                             proxy_req.path.split("?")[0], sent_kb, sent_kb - recv_kb)

                try:
                    upstream_resp = await self._session.request(
                        method=proxy_req.method,
                        url=upstream_url,
                        headers=upstream_headers,
                        data=proxy_req.body,
                    )
                    logger.debug("VOL resp %s -> %d (%s)",
                                 proxy_req.path.split("?")[0], upstream_resp.status,
                                 upstream_resp.headers.get("Content-Type", "unknown"))
                except Exception as e:
                    logger.error("Upstream request failed: %s", e)
                    if decision:
                        decision.as_is_done(502, self._upstream_host)
                    return web.Response(status=502, text=f"Upstream error: {e}")
                if decision:
                    decision.as_is_done(upstream_resp.status, self._upstream_host)
                proxy_req.answered_by = self._upstream_host
                proxy_req.as_is = True

            resp_headers = {k: v for k, v in upstream_resp.headers.items() if k.lower() not in HOP_BY_HOP}
            proxy_resp = ProxyResponse(status=upstream_resp.status, headers=resp_headers)

            # Run response-started middleware
            for mw in self.middlewares:
                mw_started_at = time.monotonic()
                proxy_resp = await mw.on_response_started(proxy_req, proxy_resp)
                mw_duration_ms = int((time.monotonic() - mw_started_at) * 1000)
                if mw_duration_ms >= 250:
                    logger.info("Middleware %s.on_response_started took %d ms for %s",
                                type(mw).__name__, mw_duration_ms, proxy_req.path)

            content_type = upstream_resp.headers.get("Content-Type", "")
            is_streaming = "text/event-stream" in content_type

            if is_streaming:
                return await self._stream_response(request, proxy_req, proxy_resp, upstream_resp, started_at)
            else:
                return await self._buffered_response(proxy_req, proxy_resp, upstream_resp, started_at)
        finally:
            if routed is not None:
                # Ends the router's upstream stream; if the client went away
                # mid-answer, the router records that (499) rather than an error.
                await routed.aclose()
            if decision is not None:
                decision.done()
            # Synthetic 502 for paths that bailed before we built proxy_resp;
            # keeps downstream middlewares' contract intact (always paired).
            resp_for_done = proxy_resp if proxy_resp is not None else ProxyResponse(status=502, headers={})
            for mw in started_mws:
                try:
                    await mw.on_response_done(proxy_req, resp_for_done)
                except Exception as e:
                    logger.error("Middleware %s.on_response_done failed for %s: %s",
                                 type(mw).__name__, proxy_req.path, e, exc_info=True)

    def _dump_failure(self, proxy_req: ProxyRequest, status: int, resp_body: bytes,
                      encoding: str) -> None:
        """Best-effort dump of a rejected /v1/messages request + upstream error.

        Writes the post-optimization request body (what we actually sent
        upstream) alongside the upstream error JSON, so a tool-use 400 can be
        diagnosed against the exact messages array that triggered it. Never
        raises — diagnostics must not take down the proxy path.
        """
        try:
            import paths
            logs_dir = paths.LOG_DIR      # ~/.voitta-desktop/logs, or the test run's throwaway folder
            logs_dir.mkdir(parents=True, exist_ok=True)

            try:
                req_json = json.loads(proxy_req.body) if proxy_req.body else None
            except Exception:
                req_json = None

            # The body is still Content-Encoded (auto_decompress=False), and
            # Anthropic serves errors brotli-compressed. Decoding the raw
            # bytes as UTF-8 turns them into noise.
            try:
                err_text = decompress(resp_body, encoding) if resp_body else None
            except Exception as e:
                err_text = f"<undecodable {encoding!r} body, {len(resp_body)} bytes: {e}>"
            try:
                err_json = json.loads(err_text) if err_text else None
            except Exception:
                err_json = err_text[:4096]

            # Strip credentials from the captured headers.
            safe_headers = {
                k: v for k, v in proxy_req.headers.items()
                if k.lower() not in ("x-api-key", "authorization")
            }

            record = {
                "status": status,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "path": proxy_req.path,
                "upstream_error": err_json,
                "request_headers": safe_headers,
                "request_body": req_json,
                "request_body_raw": (
                    None if req_json is not None
                    else (proxy_req.body[:8192].decode("utf-8", "replace")
                          if proxy_req.body else None)
                ),
            }

            # Exclusive create: Claude Code retries a 400 immediately, and
            # with a per-second name the retry's dump overwrote the original.
            stem = f"fail_{status}_{time.strftime('%Y%m%d_%H%M%S')}"
            n = 0
            while True:
                path = logs_dir / (f"{stem}.json" if n == 0 else f"{stem}_{n}.json")
                try:
                    with path.open("x") as f:
                        f.write(json.dumps(record, indent=2))
                    break
                except FileExistsError:
                    n += 1
            logger.error("Upstream %d on %s — dumped rejected request to %s",
                         status, proxy_req.path.split("?")[0], path)
        except Exception as e:
            logger.error("Failed to dump rejected request: %s", e, exc_info=True)

    async def _stream_response(
        self, request: web.Request, proxy_req: ProxyRequest,
        proxy_resp: ProxyResponse, upstream_resp, started_at: float
    ) -> web.StreamResponse:
        """Stream SSE response chunk by chunk."""
        response = web.StreamResponse(
            status=proxy_resp.status,
            headers=proxy_resp.headers,
        )
        await response.prepare(request)
        logger.info("Streaming response started for %s", proxy_req.path)

        chunk_count = 0
        byte_count = 0
        try:
            async for chunk in upstream_resp.content.iter_any():
                chunk_count += 1
                byte_count += len(chunk)
                for mw in self.middlewares:
                    chunk = await mw.on_response_chunk(proxy_req, chunk)
                await response.write(chunk)
        except ConnectionResetError:
            logger.debug("Client disconnected during streaming")
        except (TimeoutError, asyncio.TimeoutError) as e:
            logger.warning("Upstream timeout during streaming for %s after %d chunks (%.1f KB): %s",
                           proxy_req.path, chunk_count, byte_count / 1024, e)
        except Exception as e:
            logger.error("Streaming failed for %s: %s", proxy_req.path, e, exc_info=True)
        finally:
            try:
                await response.write_eof()
            except ConnectionResetError:
                logger.debug("Client disconnected before write_eof for %s", proxy_req.path)
            duration_ms = int((time.monotonic() - started_at) * 1000)
            logger.debug("VOL done %s %.1f KB in %d ms (stream, %d chunks)",
                         proxy_req.path.split("?")[0], byte_count / 1024, duration_ms, chunk_count)

        return response

    async def _buffered_response(
        self, proxy_req: ProxyRequest, proxy_resp: ProxyResponse, upstream_resp, started_at: float
    ) -> web.Response:
        """Read full response body then return."""
        body = await upstream_resp.read()

        # Capture the exact post-optimization request that upstream rejected.
        # Errors come back buffered (JSON), not as SSE, so this is the only
        # path a 4xx/5xx on /v1/messages takes. Dump BEFORE response
        # middleware so we record the raw upstream error, not a rewritten one.
        if proxy_resp.status >= 400 and "/v1/messages" in proxy_req.path:
            self._dump_failure(proxy_req, proxy_resp.status, body,
                               upstream_resp.headers.get("Content-Encoding", ""))

        for mw in self.middlewares:
            mw_started_at = time.monotonic()
            body = await mw.on_response_chunk(proxy_req, body)
            mw_duration_ms = int((time.monotonic() - mw_started_at) * 1000)
            if mw_duration_ms >= 250:
                logger.info("Middleware %s.on_response_chunk took %d ms for %s",
                            type(mw).__name__, mw_duration_ms, proxy_req.path)

        duration_ms = int((time.monotonic() - started_at) * 1000)
        logger.debug("VOL done %s %.1f KB in %d ms (buffered)",
                     proxy_req.path.split("?")[0], len(body) / 1024, duration_ms)

        return web.Response(
            status=proxy_resp.status,
            headers=proxy_resp.headers,
            body=body,
        )
