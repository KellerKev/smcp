"""Asking the user through a bridged MCP server (elicitation), in both eras.

Modern (2026-07-28): the server answers ``input_required`` (multi round-trip requests) and the
client retries the original request with ``inputResponses`` and the ``requestState`` echoed;
an ``input_required`` with only a ``requestState`` is retried as it is. Legacy (2025-11-25 and
earlier): the server sends ``elicitation/create`` as a request on the open request, over stdio
or on the HTTP response stream, and the client answers it.
"""
import asyncio
import json
import secrets
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from smcp_core import SMCPNode  # noqa: E402
from smcp_mcp_client import HTTPTransport, MCPClient, MCPError, StdioTransport, tool_result_value  # noqa: E402
from smcp_mcp_protocol import META_CLIENT_CAPS, META_VERSION, MODERN_VERSIONS  # noqa: E402
from test_mcp_dual_era import _HTTPServer  # noqa: E402

MODERN = MODERN_VERSIONS[0]
ASK_NAME = {"method": "elicitation/create",
            "params": {"message": "Your GitHub username?",
                       "requestedSchema": {"type": "object", "properties": {"name": {"type": "string"}},
                                           "required": ["name"]}}}


@pytest.fixture
def http_server():
    servers = []

    def make(**kw):
        s = _HTTPServer(**kw)
        servers.append(s)
        return s
    yield make
    for s in servers:
        s.stop()


def _text(text):
    return {"resultType": "complete", "content": [{"type": "text", "text": text}]}


def _modern_server(seen):
    """A modern-only MCP server whose tools ask for input in each way MRTR allows."""
    from aiohttp import web

    async def handler(request, body):
        msg = json.loads(body)
        seen.append(msg)
        rid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if META_VERSION not in (params.get("_meta") or {}):
            return web.json_response({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "modern only"}})
        if method == "server/discover":
            result = {"resultType": "complete", "supportedVersions": [MODERN], "capabilities": {"tools": {}},
                      "ttlMs": 0, "cacheScope": "private",
                      "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "asker", "version": "1"}}}
        elif method == "tools/list":
            result = {"resultType": "complete", "ttlMs": 0, "cacheScope": "private",
                      "tools": [{"name": n, "inputSchema": {"type": "object"}}
                                for n in ("login", "steps", "slow", "forever", "roots", "url")]}
        elif method == "tools/call":
            name, answers, state = params.get("name"), params.get("inputResponses"), params.get("requestState")
            if name == "login":
                if not answers:
                    result = {"resultType": "input_required", "inputRequests": {"who": ASK_NAME},
                              "requestState": "opaque+/=state"}
                elif state != "opaque+/=state":
                    result = _text("bad state")
                elif answers["who"]["action"] == "accept":
                    result = _text("hello " + answers["who"]["content"]["name"])
                else:
                    result = _text(answers["who"]["action"])
            elif name == "steps":            # ask, then state only, then ask again without state
                if state == "b":
                    result = (_text("stale input") if answers else
                              {"resultType": "input_required", "inputRequests": {"who": ASK_NAME}})
                elif not answers:
                    result = {"resultType": "input_required", "inputRequests": {"who": ASK_NAME},
                              "requestState": "a"}
                elif state == "a":
                    result = {"resultType": "input_required", "requestState": "b"}
                else:
                    result = _text("steps done")
            elif name == "slow":             # load shedding: state only, until n=2
                n = int((state or "n=0").split("=")[1])
                result = (_text("done after state-only retries") if n >= 2
                          else {"resultType": "input_required", "requestState": f"n={n + 1}"})
            elif name == "forever":
                result = {"resultType": "input_required", "requestState": "again"}
            elif name == "roots":
                result = {"resultType": "input_required", "inputRequests": {"r": {"method": "roots/list"}}}
            else:                            # url mode
                result = (_text("url " + answers["go"]["action"]) if answers else
                          {"resultType": "input_required", "inputRequests": {"go": {
                              "method": "elicitation/create",
                              "params": {"mode": "url", "message": "Sign in", "url": "https://example.org/x"}}}})
        else:
            result = {"resultType": "input_required", "requestState": "not allowed here"}
        return web.json_response({"jsonrpc": "2.0", "id": rid, "result": result})
    return handler


def _client(url, **kw):
    return MCPClient(HTTPTransport(url, allow_insecure=True, timeout=10), **kw)


def test_modern_server_asks_and_the_client_retries_with_the_answer(http_server):
    seen, asked = [], []
    srv = http_server(handler=_modern_server(seen))

    async def ask(params, server):                       # an async handler
        asked.append((params["message"], server.get("name")))
        return {"action": "accept", "content": {"name": "octocat"}}

    async def run():
        c = _client(srv.url, elicit=ask)
        assert await c.connect() == MODERN
        r = await c.call_tool("login", {"x": 1})
        assert tool_result_value(r) == "hello octocat"
    asyncio.run(run())
    assert asked == [("Your GitHub username?", "asker")]
    first, retry = [m for m in seen if m.get("method") == "tools/call"]
    assert first["params"]["_meta"][META_CLIENT_CAPS] == {"elicitation": {"form": {}}}
    assert "inputResponses" not in first["params"] and "requestState" not in first["params"]
    assert retry["id"] != first["id"]                    # an independent request
    assert retry["params"]["requestState"] == "opaque+/=state"     # echoed exactly
    assert retry["params"]["inputResponses"] == {"who": {"action": "accept", "content": {"name": "octocat"}}}
    assert retry["params"]["arguments"] == {"x": 1}


def test_each_retry_carries_only_its_own_round(http_server):
    seen = []
    srv = http_server(handler=_modern_server(seen))

    async def run():
        c = _client(srv.url, elicit=lambda p, s: {"action": "accept", "content": {"name": "n"}})
        assert tool_result_value(await c.call_tool("steps", {})) == "steps done"
    asyncio.run(run())
    rounds = [(sorted(k for k in m["params"] if k in ("inputResponses", "requestState")),
               m["params"].get("requestState")) for m in seen if m.get("method") == "tools/call"]
    assert rounds == [([], None), (["inputResponses", "requestState"], "a"), (["requestState"], "b"),
                      (["inputResponses"], None)]


def test_decline_and_cancel_reach_the_server(http_server):
    srv = http_server(handler=_modern_server([]))

    async def run():
        for action in ("decline", "cancel"):
            c = _client(srv.url, elicit=lambda p, s, a=action: {"action": a, "content": {"ignored": True}})
            assert tool_result_value(await c.call_tool("login", {})) == action
    asyncio.run(run())


def test_state_only_is_retried_without_a_handler(http_server):
    seen = []
    srv = http_server(handler=_modern_server(seen))

    async def run():
        c = _client(srv.url)
        assert tool_result_value(await c.call_tool("slow", {})) == "done after state-only retries"
    asyncio.run(run())
    calls = [m["params"] for m in seen if m.get("method") == "tools/call"]
    assert [p.get("requestState") for p in calls] == [None, "n=1", "n=2"]
    assert all("inputResponses" not in p and p["_meta"][META_CLIENT_CAPS] == {} for p in calls)


def test_what_the_client_cannot_or_will_not_give(http_server):
    srv = http_server(handler=_modern_server([]))

    async def run():
        bare = _client(srv.url)
        with pytest.raises(MCPError, match="elicitation/create"):
            await bare.call_tool("login", {})            # asked without being declared
        c = _client(srv.url, elicit=lambda p, s: {"action": "accept", "content": {"name": "x"}},
                    max_input_rounds=3)
        with pytest.raises(MCPError, match="roots/list"):
            await c.call_tool("roots", {})               # deprecated; never offered
        with pytest.raises(MCPError, match="mode 'url'"):
            await c.call_tool("url", {})                 # only form was declared
        with pytest.raises(MCPError, match="after 3 rounds"):
            await c.call_tool("forever", {})
        with pytest.raises(MCPError, match="not allowed on prompts/list"):
            await c.request("prompts/list", {})
        bad = _client(srv.url, elicit=lambda p, s: {"action": "accept"})
        with pytest.raises(MCPError, match="needs content"):
            await bad.call_tool("login", {})
        worse = _client(srv.url, elicit=lambda p, s: "yes")
        with pytest.raises(MCPError, match="no valid action"):
            await worse.call_tool("login", {})
    asyncio.run(run())


def test_url_mode_when_declared(http_server):
    seen = []
    srv = http_server(handler=_modern_server(seen))

    async def run():
        c = _client(srv.url, elicit=lambda p, s: {"action": "accept", "content": {"dropped": 1}},
                    elicitation_modes=["form", "url"])
        assert tool_result_value(await c.call_tool("url", {})) == "url accept"
    asyncio.run(run())
    retry = [m for m in seen if m.get("method") == "tools/call"][-1]["params"]
    assert retry["_meta"][META_CLIENT_CAPS] == {"elicitation": {"form": {}, "url": {}}}
    assert retry["inputResponses"] == {"go": {"action": "accept"}}     # url mode carries no content


def test_handler_settings_are_checked():
    t = HTTPTransport("http://127.0.0.1:1/mcp", allow_insecure=True)
    with pytest.raises(ValueError):
        MCPClient(t, elicit=lambda p, s: {}, elicitation_modes=["voice"])
    with pytest.raises(ValueError):
        MCPClient(t, elicit=lambda p, s: {}, elicitation_modes=[])
    with pytest.raises(ValueError):
        MCPClient(t, max_input_rounds=0)
    assert MCPClient(t, elicitation_modes=["voice"]).capabilities() == {}   # no handler: nothing declared


# --------------------------------------------------------------------------- legacy
LEGACY_STDIO = textwrap.dedent("""
    import json, sys
    caps = None
    def send(m):
        sys.stdout.write(json.dumps(m) + "\\n"); sys.stdout.flush()
    for line in sys.stdin:
        m = json.loads(line)
        rid, method = m.get("id"), m.get("method")
        if method == "initialize":
            caps = m["params"]["capabilities"]
            send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2025-11-25",
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "old", "version": "1"}}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": rid, "result": {"tools": [{"name": "login",
                  "inputSchema": {"type": "object"}}]}})
        elif method == "tools/call":
            send({"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}})
            send({"jsonrpc": "2.0", "id": "srv-1", "method": "ping"})
            assert json.loads(sys.stdin.readline()) == {"jsonrpc": "2.0", "id": "srv-1", "result": {}}
            send({"jsonrpc": "2.0", "id": "srv-2", "method": "elicitation/create",
                  "params": {"message": "Your GitHub username?", "requestedSchema": {"type": "object"}}})
            answer = json.loads(sys.stdin.readline())
            send({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text",
                  "text": json.dumps({"caps": caps, "answer": answer})}]}})
        elif rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "no " + method}})
""")


def test_legacy_stdio_server_asks_mid_call(tmp_path):
    script = tmp_path / "old_server.py"
    script.write_text(LEGACY_STDIO)

    async def run(**kw):
        c = MCPClient(StdioTransport([sys.executable, str(script)], timeout=20), **kw)
        assert await c.connect() == "2025-11-25" and c.modern is False
        try:
            return tool_result_value(await c.call_tool("login", {}))
        finally:
            await c.close()

    got = asyncio.run(run(elicit=lambda p, s: {"action": "accept", "content": {"name": p["message"][:4]}}))
    assert got["caps"] == {"elicitation": {"form": {}}}
    assert got["answer"] == {"jsonrpc": "2.0", "id": "srv-2", "result": {"action": "accept", "content": {"name": "Your"}}}
    got = asyncio.run(run())                             # no handler: refused, nothing declared
    assert got["caps"] == {} and got["answer"]["error"]["code"] == -32601


def test_legacy_http_server_asks_on_the_response_stream(http_server):
    from aiohttp import web
    seen, answered = [], asyncio.Event()
    box = {}

    async def handler(request, body):
        msg = json.loads(body)
        seen.append((msg, request.headers.get("Mcp-Session-Id")))
        if msg.get("method") == "server/discover":
            return web.Response(status=404)
        if "method" not in msg:                          # our client's answer
            box["answer"] = msg
            answered.set()
            return web.Response(status=202)
        if "id" not in msg:
            return web.Response(status=202)
        if msg["method"] == "initialize":
            return web.json_response({"jsonrpc": "2.0", "id": msg["id"], "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "old-http", "version": "1"}}}, headers={"Mcp-Session-Id": "s-9"})
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        ask = {"jsonrpc": "2.0", "id": 77, "method": "elicitation/create",
               "params": {"message": "Which region?", "requestedSchema": {"type": "object"}}}
        await resp.write(f"data: {json.dumps(ask)}\n\n".encode())
        await asyncio.wait_for(answered.wait(), 10)
        result = {"content": [{"type": "text", "text": json.dumps(box["answer"]["result"])}]}
        await resp.write(f"data: {json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': result})}\n\n".encode())
        await resp.write_eof()
        return resp

    srv = http_server(handler=handler)

    async def run():
        c = _client(srv.url, elicit=lambda p, s: {"action": "accept", "content": {"region": s["name"]}})
        assert await c.connect() == "2025-06-18"
        return tool_result_value(await c.call_tool("where", {}))
    assert asyncio.run(run()) == {"action": "accept", "content": {"region": "old-http"}}
    init = next(m for m, _ in seen if m.get("method") == "initialize")
    assert init["params"]["capabilities"] == {"elicitation": {"form": {}}}
    answer, session = next((m, s) for m, s in seen if "method" not in m)
    assert answer["id"] == 77 and session == "s-9"


# --------------------------------------------------------------------------- bridge
def test_the_bridge_passes_its_handler_on(http_server):
    from smcp_mcp_bridge import MCPBridge, MCPServerConfig, MCPServerType

    srv = http_server(handler=_modern_server([]))
    local = SMCPNode("local", secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(16),
                     api_key="cfg_abc123defabc123defabc13")
    bridge = MCPBridge(node=local)
    cfg = MCPServerConfig(server_id="asker", server_type=MCPServerType.CUSTOM, name="asking MCP",
                          url=srv.url, protocol="mcp", allow_insecure=True,
                          elicit=lambda p, s: {"action": "accept", "content": {"name": "via-bridge"}})
    assert asyncio.run(bridge.register_server(cfg))
    tok = local.security.generate_jwt("c1", ["tool:mcp:asker:login"])
    ok, value = local.authorize_and_invoke("mcp:asker:login", {}, tok)
    assert ok and value == "hello via-bridge"
    assert "elicit" not in cfg.to_dict()
    asyncio.run(bridge.close())
