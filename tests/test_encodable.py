"""A backend's half character (a lone surrogate) never makes an answer impossible to send (mcpproxy/encodable.py).

On 2026-11-30 a browser_read result held half an emoji; the MCP library failed to encode it while streaming it to
Claude Code, closed the stream without an error, and the agent waited for an answer that never came. These tests
run the real thing: a FastMCP server over streamable HTTP, with this app's middleware, and a real MCP client.
"""

from __future__ import annotations

import asyncio
import socket
from contextlib import asynccontextmanager

import pytest
import uvicorn
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.prompts.prompt import PromptResult
from fastmcp.tools.tool import ToolResult
from mcp.types import ImageContent, TextContent

from mcpproxy.encodable import EncodableOutput, encodable

HALF = "\ud83d"            # the first half of 🚀's UTF-16 pair, alone


def _server(with_middleware: bool) -> FastMCP:
    mcp = FastMCP("t", middleware=[EncodableOutput()] if with_middleware else [])

    @mcp.tool
    def post() -> ToolResult:
        return ToolResult(content=[TextContent(type="text", text=f"Nice post 🚀 {HALF}"),
                                   ImageContent(type="image", data="aGk=", mimeType="image/png")],
                          structured_content={"rows": [f"a{HALF}", "🚀"]})

    @mcp.tool
    def fine() -> str:
        return "all whole 🚀🇺🇦"

    @mcp.resource("note://half")
    def note() -> str:
        return f"note {HALF}"

    @mcp.prompt
    def ask() -> str:
        return f"prompt {HALF}"

    return mcp


@asynccontextmanager
async def _serve(mcp: FastMCP):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(mcp.http_app(), log_level="critical", lifespan="on"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.02)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)
        sock.close()


async def test_every_kind_of_answer_arrives_with_the_half_replaced(caplog):
    async with _serve(_server(with_middleware=True)) as url:
        async with Client(StreamableHttpTransport(url), timeout=10) as c:
            r = await c.call_tool("post")
            assert r.content[0].text == "Nice post 🚀 �"
            assert r.content[1].data == "aGk="                       # images untouched
            assert r.structured_content == {"rows": ["a�", "🚀"]}
            assert (await c.call_tool("fine")).content[0].text == "all whole 🚀🇺🇦"
            assert (await c.read_resource("note://half"))[0].text == "note �"
            assert (await c.get_prompt("ask")).messages[0].content.text == "prompt �"
    warned = [r.getMessage() for r in caplog.records if "half character" in r.getMessage()]
    assert any(w.startswith("tool post returned 2 half") for w in warned), warned
    assert any(w.startswith("resource note://half") for w in warned) and any(w.startswith("prompt ask") for w in warned)


async def test_without_it_the_answer_never_arrives():
    """What happened on 2026-11-30, so the test above means something: the library drops the answer."""
    async with _serve(_server(with_middleware=False)) as url:
        async with Client(StreamableHttpTransport(url), timeout=3) as c:
            with pytest.raises(Exception):
                await c.call_tool("post")


def test_nothing_to_replace_returns_the_same_objects():
    r = ToolResult(content=[TextContent(type="text", text="🚀 whole")], structured_content={"a": ["b"]})
    out, n = encodable(r)
    assert n == 0 and out is r
    p = PromptResult(messages="fine 🚀")
    assert encodable(p)[0] is p


def test_keys_tuples_and_nesting():
    out, n = encodable({f"k{HALF}": (f"x{HALF}", [{"y": HALF}]), "ok": 1})
    assert n == 3 and out == {"k�": ("x�", [{"y": "�"}]), "ok": 1}


def test_the_proxy_server_uses_it():
    import inspect

    import mcpproxy.server as server
    assert "middleware=[EncodableOutput(), gate]" in inspect.getsource(server)
