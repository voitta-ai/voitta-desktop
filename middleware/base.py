"""Base middleware classes and request/response data objects."""

import gzip
import json
import zlib
from dataclasses import dataclass, field


@dataclass
class ProxyRequest:
    """Mutable request object passed through middleware chain."""
    method: str
    path: str
    headers: dict
    body: bytes
    _json: dict | None = field(default=None, repr=False)
    # Host that answered (set by the proxy once the upstream responds).
    answered_by: str = ""
    # (thread id, when the request came in), set by optimizers/cache_lifetime.py.
    cache_use: tuple[str, float] | None = None
    # Forwarded to the upstream with the client's own login, not to an LLM account.
    as_is: bool = False

    @property
    def json(self) -> dict | None:
        if self._json is None and self.body:
            try:
                self._json = json.loads(self.body)
            except (json.JSONDecodeError, UnicodeDecodeError):
                pass
        return self._json

    def require_json(self) -> dict:
        """Parse request body as JSON or raise a descriptive error."""
        if self._json is not None:
            return self._json
        if not self.body:
            raise ValueError("Expected JSON request body, got empty body")
        try:
            self._json = json.loads(self.body)
        except UnicodeDecodeError as e:
            raise ValueError("Request body is not valid UTF-8 JSON") from e
        except json.JSONDecodeError as e:
            raise ValueError(f"Request body is not valid JSON: {e}") from e
        return self._json

    @json.setter
    def json(self, value: dict):
        self._json = value
        self.body = json.dumps(value, separators=(',', ':')).encode()


@dataclass
class ProxyResponse:
    """Mutable response metadata (headers/status). Body chunks flow separately."""
    status: int
    headers: dict


class Middleware:
    """Base class for request/response middleware."""

    async def on_request(self, request: ProxyRequest) -> ProxyRequest:
        return request

    async def on_response_started(self, request: ProxyRequest, response: ProxyResponse) -> ProxyResponse:
        return response

    async def on_response_chunk(self, request: ProxyRequest, chunk: bytes) -> bytes:
        return chunk

    async def on_response_done(self, request: ProxyRequest, response: ProxyResponse):
        pass


def parse_int_param(val, default: int = 0) -> int:
    """Coerce a tool input parameter to int.

    Handles plain ints, numeric strings, list-valued params
    (e.g. offset='[255, 360]' or offset=[255, 360]), and bare
    comma-separated strings ('170,' or '170, 180') by taking the
    first element. The model occasionally emits these malformed
    values; once they land in conversation history they get
    re-parsed every turn, so we have to be tolerant.
    """
    if val is None:
        return default
    if isinstance(val, list):
        return int(val[0]) if val else default
    s = str(val).strip()
    if not s:
        return default
    if s.startswith('['):
        import ast
        parsed = ast.literal_eval(s)
        return int(parsed[0]) if parsed else default
    if ',' in s:
        s = s.split(',', 1)[0].strip()
        if not s:
            return default
    return int(s)


def decompress(data: bytes, encoding: str) -> str:
    """Decompress response body based on Content-Encoding header.

    Tolerates truncated streams (e.g. upstream timeout mid-gzip) by falling
    back to a incremental decompressor that returns whatever was decoded.
    """
    encoding = encoding.lower().strip()
    if not encoding or encoding == "identity":
        return data.decode("utf-8", errors="replace")
    if encoding == "gzip":
        try:
            return gzip.decompress(data).decode("utf-8", errors="replace")
        except EOFError:
            # Truncated gzip stream — decode what we can
            d = zlib.decompressobj(zlib.MAX_WBITS | 16)
            try:
                return d.decompress(data).decode("utf-8", errors="replace")
            except Exception:
                return data.decode("utf-8", errors="replace")
    if encoding == "deflate":
        try:
            return zlib.decompress(data).decode("utf-8", errors="replace")
        except zlib.error:
            d = zlib.decompressobj(-zlib.MAX_WBITS)
            try:
                return d.decompress(data).decode("utf-8", errors="replace")
            except Exception:
                return data.decode("utf-8", errors="replace")
    if encoding == "br":
        try:
            import brotli
        except ImportError as e:
            raise RuntimeError("brotli support is required for br-encoded responses") from e
        return brotli.decompress(data).decode("utf-8", errors="replace")
    raise ValueError(f"Unsupported Content-Encoding: {encoding}")
