"""MCP in both eras: the ingress (server role), the client (bridge role), and the bridge.

Modern is MCP 2026-07-28 (stateless, versions in params._meta, server/discover, resultType);
legacy is 2025-11-25 and earlier (initialize). The client and the ingress are run against each
other over real Streamable HTTP and stdio, in every pairing of eras.
"""
import asyncio
import json
import secrets
import socket
import sys
import textwrap
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from smcp_core import Capability, SMCPNode  # noqa: E402
from smcp_mcp_client import HTTPTransport, MCPClient, MCPError, StdioTransport, tool_result_value  # noqa: E402
from smcp_mcp_ingress import MCPIngress  # noqa: E402
from smcp_mcp_protocol import (  # noqa: E402
    LEGACY_VERSIONS, META_CLIENT_CAPS, META_SERVER_INFO, META_VERSION, MODERN_VERSIONS,
    decode_header_value, encode_header_value,
)

MODERN = MODERN_VERSIONS[0]


def _node():
    node = SMCPNode("srv", secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(16),
                    api_key="cfg_abc123defabc123defabc12")
    node.register_capability(Capability("greet", "greets", {"name": {"type": "string"}, "required": ["name"]}),
                             lambda name: {"hi": name})
    node.register_capability(Capability("echo", "echoes text", {"text": {"type": "string"}}, auth_required=False),
                             lambda text="": text)
    return node


def _meta(version=MODERN, caps=True):
    m = {META_VERSION: version}
    if caps:
        m[META_CLIENT_CAPS] = {}
    return m


def req(method, params=None, rid=1):
    out = {"jsonrpc": "2.0", "method": method}
    if rid is not None:
        out["id"] = rid
    if params is not None:
        out["params"] = params
    return out


# --------------------------------------------------------------------------- ingress: legacy
def test_legacy_initialize_negotiates():
    ing = MCPIngress(_node())
    for asked, got in [("2025-11-25", "2025-11-25"), ("2024-11-05", "2024-11-05"),
                       ("2025-06-18", "2025-06-18"), ("1999-01-01", "2025-11-25")]:
        r = ing.handle_request(req("initialize", {"protocolVersion": asked, "capabilities": {},
                                                  "clientInfo": {"name": "c", "version": "1"}}))["result"]
        assert r["protocolVersion"] == got
        assert r["serverInfo"]["name"] == "smcp" and "tools" in r["capabilities"]
    assert ing.handle_request(req("notifications/initialized", rid=None)) is None
    assert ing.handle_request(req("ping"))["result"] == {}


def test_legacy_tools_and_structured_content_by_version():
    node = _node()
    ing = MCPIngress(node)
    tools = ing.handle_request(req("tools/list"))["result"]["tools"]
    assert [t["name"] for t in tools] == ["echo", "greet"]
    greet = tools[1]["inputSchema"]
    assert greet["properties"] == {"name": {"type": "string"}} and greet["required"] == ["name"]
    tok = node.security.generate_jwt("c1", ["tool:greet"])
    call = req("tools/call", {"name": "greet", "arguments": {"name": "x"}})
    new = ing.handle_request(call, bearer=tok, legacy_version="2025-06-18")["result"]
    assert new["structuredContent"] == {"hi": "x"} and "resultType" not in new
    old = ing.handle_request(call, bearer=tok, legacy_version="2025-03-26")["result"]
    assert "structuredContent" not in old and old["content"][0]["text"] == '{"hi": "x"}'
    unknown = ing.handle_request(req("tools/call", {"name": "nope"}), bearer=tok)
    assert unknown["error"]["code"] == -32602


# --------------------------------------------------------------------------- ingress: modern
def test_modern_discover_list_and_call():
    node = _node()
    ing = MCPIngress(node, instructions="be nice")
    d = ing.handle_request(req("server/discover", {"_meta": _meta()}))["result"]
    assert d["resultType"] == "complete"
    assert d["supportedVersions"][0] == MODERN and "2025-11-25" in d["supportedVersions"]
    assert d["cacheScope"] in ("public", "private") and isinstance(d["ttlMs"], int)
    assert d["_meta"][META_SERVER_INFO]["name"] == "smcp" and d["instructions"] == "be nice"
    assert "serverInfo" not in d
    lst = ing.handle_request(req("tools/list", {"_meta": _meta()}))["result"]
    assert lst["resultType"] == "complete" and "ttlMs" in lst and "cacheScope" in lst
    assert [t["name"] for t in lst["tools"]] == ["echo", "greet"]
    tok = node.security.generate_jwt("c1", ["tool:greet"])
    r = ing.handle_request(req("tools/call", {"name": "greet", "arguments": {"name": "y"},
                                              "_meta": _meta()}), bearer=tok)["result"]
    assert r["resultType"] == "complete" and r["structuredContent"] == {"hi": "y"} and r["isError"] is False
    # any JSON value may be structured in the modern era, but plain text stays text
    r = ing.handle_request(req("tools/call", {"name": "echo", "arguments": {"text": "t"}, "_meta": _meta()}))
    assert "structuredContent" not in r["result"] and r["result"]["content"][0]["text"] == "t"


def test_modern_request_rules():
    ing = MCPIngress(_node())
    e = ing.handle_request(req("tools/list", {"_meta": _meta("2031-01-01")}))["error"]
    assert e["code"] == -32022 and e["data"]["requested"] == "2031-01-01" and MODERN in e["data"]["supported"]
    e = ing.handle_request(req("tools/list", {"_meta": _meta(caps=False)}))["error"]
    assert e["code"] == -32602
    assert ing.handle_request(req("ping", {"_meta": _meta()}))["error"]["code"] == -32601
    assert ing.handle_request(req("initialize", {"_meta": _meta()}))["error"]["code"] == -32601
    # an SMCP refusal is an error, in the modern era too
    e = ing.handle_request(req("tools/call", {"name": "greet", "arguments": {"name": "x"}, "_meta": _meta()}))
    assert e["error"]["code"] == -32000


def test_modern_only_and_legacy_only_servers():
    modern_only = MCPIngress(_node(), versions=MODERN_VERSIONS)
    e = modern_only.handle_request(req("initialize", {"protocolVersion": "2025-11-25"}))["error"]
    assert e["code"] == -32022 and e["data"]["supported"] == list(MODERN_VERSIONS)
    legacy_only = MCPIngress(_node(), versions=LEGACY_VERSIONS)
    e = legacy_only.handle_request(req("server/discover", {"_meta": _meta()}))["error"]
    assert e["code"] == -32022 and MODERN not in e["data"]["supported"]
    with pytest.raises(ValueError):
        MCPIngress(_node(), versions=["2020-01-01"])


# --------------------------------------------------------------------------- ingress: HTTP rules
def _h(method, version=MODERN, name=None, **extra):
    h = {"MCP-Protocol-Version": version, "Mcp-Method": method, "Accept": "application/json, text/event-stream"}
    if name is not None:
        h["Mcp-Name"] = name
    h.update(extra)
    return h


def _post(ing, message, headers):
    status, hdrs, body = ing.handle_http("POST", headers, json.dumps(message).encode())
    return status, (json.loads(body) if body else None)


def test_http_modern_headers():
    ing = MCPIngress(_node())
    call = req("tools/call", {"name": "echo", "arguments": {"text": "a"}, "_meta": _meta()})
    assert _post(ing, call, _h("tools/call", name="echo"))[0] == 200
    for headers in [_h("tools/call"),                                # Mcp-Name missing
                    _h("tools/call", name="other"),                  # Mcp-Name differs
                    _h("tools/call", version="2025-11-25", name="echo"),   # version differs
                    _h("tools/list", name="echo")]:                  # method differs
        status, body = _post(ing, call, headers)
        assert status == 400 and body["error"]["code"] == -32020, headers
    status, body = _post(ing, req("bogus/x", {"_meta": _meta()}), _h("bogus/x"))
    assert status == 404 and body["error"]["code"] == -32601
    status, body = _post(ing, req("tools/list", {"_meta": _meta("2031-01-01")}), _h("tools/list", version="2031-01-01"))
    assert status == 400 and body["error"]["code"] == -32022
    status, body = _post(ing, req("notifications/x", {"_meta": _meta()}, rid=None), _h("notifications/x"))
    assert status == 202 and body is None


def test_http_header_value_encoding():
    name = "grüße"
    node = _node()
    node.register_capability(Capability(name, "unicode name", {}, auth_required=False), lambda: "ok")
    ing = MCPIngress(node)
    enc = encode_header_value(name)
    assert enc.startswith("=?base64?") and decode_header_value(enc) == name
    assert encode_header_value("plain_name") == "plain_name"
    call = req("tools/call", {"name": name, "arguments": {}, "_meta": _meta()})
    assert _post(ing, call, _h("tools/call", name=enc))[0] == 200


def test_http_transport_rules():
    ing = MCPIngress(_node(), allowed_origins=["https://app.example"])
    assert ing.handle_http("GET", {}, b"")[0] == 405
    assert ing.handle_http("DELETE", {}, b"")[0] == 405
    lst = req("tools/list", {"_meta": _meta()})
    assert _post(ing, lst, _h("tools/list", Origin="https://evil.example"))[0] == 403
    assert _post(ing, lst, _h("tools/list", Origin="https://app.example"))[0] == 200
    assert ing.handle_http("POST", {}, b"[{}]")[0] == 400                    # no batches
    assert ing.handle_http("POST", {}, b"{nope")[0] == 400
    # legacy: served under its header version; an unknown one is refused
    assert _post(ing, req("tools/list"), {"MCP-Protocol-Version": "2025-06-18"})[0] == 200
    assert _post(ing, req("tools/list"), {})[0] == 200                       # 2025-03-26 assumed
    status, body = _post(ing, req("tools/list"), {"MCP-Protocol-Version": "1999-01-01"})
    assert status == 400 and body["error"]["code"] == -32022
    assert _post(ing, req("notifications/initialized", rid=None), {})[0] == 202


# --------------------------------------------------------------------------- live servers
def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _HTTPServer:
    """An ingress on a real aiohttp server in a thread, at http://127.0.0.1:<port>/mcp."""

    def __init__(self, ingress=None, handler=None):
        from aiohttp import web
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.loop = asyncio.new_event_loop()
        ready = threading.Event()

        async def mcp(request):
            body = await request.read()
            if handler is not None:
                return await handler(request, body)
            status, headers, out = ingress.handle_http(request.method, request.headers, body)
            return web.Response(status=status, headers=headers, body=out)

        async def start():
            app = web.Application()
            app.router.add_route("*", "/mcp", mcp)
            self.runner = web.AppRunner(app)
            await self.runner.setup()
            await web.TCPSite(self.runner, "127.0.0.1", self.port).start()
            ready.set()

        def run():
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(start())
            self.loop.run_forever()

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        assert ready.wait(10)

    def stop(self):
        asyncio.run_coroutine_threadsafe(self.runner.cleanup(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)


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


def _client(url, **kw):
    return MCPClient(HTTPTransport(url, allow_insecure=True, timeout=10), **kw)


@pytest.mark.parametrize("versions,modern,expected", [
    (None, True, MODERN),                     # dual-era server: modern
    (MODERN_VERSIONS, True, MODERN),          # modern-only server
    (LEGACY_VERSIONS, False, "2025-11-25"),   # legacy-only server: falls back to initialize
])
def test_client_over_http_each_era(http_server, versions, modern, expected):
    node = _node()
    kw = {"versions": versions} if versions else {}
    srv = http_server(ingress=MCPIngress(node, **kw))

    async def run():
        c = _client(srv.url)
        assert await c.connect() == expected and c.modern is modern
        assert c.server_info["name"] == "smcp"
        assert [t["name"] for t in await c.list_tools()] == ["echo", "greet"]
        r = await c.call_tool("echo", {"text": "hello"})
        assert tool_result_value(r) == "hello"
        with pytest.raises(MCPError):
            await c.call_tool("greet", {"name": "x"})      # no token: refused by SMCP
        await c.close()
    asyncio.run(run())


def test_client_with_bearer_over_http(http_server):
    node = _node()
    srv = http_server(ingress=MCPIngress(node))
    tok = node.security.generate_jwt("c1", ["tool:greet"])

    async def run():
        c = MCPClient(HTTPTransport(srv.url, headers={"Authorization": f"Bearer {tok}"}, allow_insecure=True))
        assert tool_result_value(await c.call_tool("greet", {"name": "z"})) == {"hi": "z"}
    asyncio.run(run())


def test_legacy_client_and_modern_only_server_fail(http_server):
    srv = http_server(ingress=MCPIngress(_node(), versions=MODERN_VERSIONS))

    async def run():
        c = _client(srv.url, modern_versions=())
        with pytest.raises(MCPError) as e:
            await c.connect()
        assert e.value.code == -32022
    asyncio.run(run())


def test_client_falls_back_from_a_plain_legacy_server(http_server):
    """A legacy server that knows nothing of server/discover (404, no JSON-RPC body), mints a
    session, and answers over SSE."""
    from aiohttp import web
    seen = []

    async def handler(request, body):
        msg = json.loads(body)
        seen.append((msg.get("method"), request.headers.get("MCP-Protocol-Version"),
                     request.headers.get("Mcp-Session-Id")))
        if msg.get("method") == "server/discover":
            return web.Response(status=404, text="not found")
        if "id" not in msg:
            return web.Response(status=202)
        if msg["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "old", "version": "1"}}
            return web.json_response({"jsonrpc": "2.0", "id": msg["id"], "result": result},
                                     headers={"Mcp-Session-Id": "s-1"})
        if msg["method"] == "tools/list":
            result = {"tools": [{"name": "t", "inputSchema": {"type": "object"}}]}
        else:
            result = {"content": [{"type": "text", "text": "42"}]}
        progress = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}}
        stream = (f"data: {json.dumps(progress)}\n\n"
                  f"event: message\ndata: {json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': result})}\n\n")
        return web.Response(text=stream, content_type="text/event-stream")

    srv = http_server(handler=handler)

    async def run():
        c = _client(srv.url)
        assert await c.connect() == "2025-06-18" and c.modern is False
        assert [t["name"] for t in await c.list_tools()] == ["t"]
        assert tool_result_value(await c.call_tool("t", {})) == 42
    asyncio.run(run())
    methods = [m for m, _, _ in seen]
    assert methods[:3] == ["server/discover", "initialize", "notifications/initialized"]
    # after initialize: the negotiated version and the session on every request
    assert all(v == "2025-06-18" and s == "s-1" for m, v, s in seen[2:])


STDIO_SERVER = textwrap.dedent("""
    import secrets, sys
    sys.path.insert(0, {root!r})
    from smcp_core import Capability, SMCPNode
    from smcp_mcp_ingress import MCPIngress
    node = SMCPNode("srv", secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(16),
                    api_key="cfg_abc123defabc123defabc12")
    node.register_capability(Capability("add", "adds", {{"a": {{"type": "integer"}}, "b": {{"type": "integer"}}}},
                                        auth_required=False), lambda a, b: {{"sum": a + b}})
    MCPIngress(node, versions={versions!r}).serve_stdio()
""")


@pytest.mark.parametrize("versions,modern", [(list(MODERN_VERSIONS + LEGACY_VERSIONS), True),
                                             (list(LEGACY_VERSIONS), False)])
def test_client_over_stdio(tmp_path, versions, modern):
    script = tmp_path / "server.py"
    script.write_text(STDIO_SERVER.format(root=str(ROOT), versions=versions))

    async def run():
        c = MCPClient(StdioTransport([sys.executable, str(script)], timeout=20))
        await c.connect()
        assert c.modern is modern
        assert [t["name"] for t in await c.list_tools()] == ["add"]
        assert tool_result_value(await c.call_tool("add", {"a": 2, "b": 3})) == {"sum": 5}
        await c.close()
    asyncio.run(run())


# --------------------------------------------------------------------------- bridge
def test_bridge_registers_a_standard_mcp_server(http_server):
    from smcp_mcp_bridge import MCPBridge, MCPServerConfig, MCPServerType

    remote = _node()
    srv = http_server(ingress=MCPIngress(remote))
    local = SMCPNode("local", secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(16),
                     api_key="cfg_abc123defabc123defabc13")
    bridge = MCPBridge(node=local)
    cfg = MCPServerConfig(server_id="remote", server_type=MCPServerType.CUSTOM, name="remote MCP",
                          url=srv.url, protocol="mcp", allow_insecure=True)
    assert asyncio.run(bridge.register_server(cfg))
    assert cfg.capabilities == ["echo", "greet"]
    assert asyncio.run(bridge.health_check("remote"))
    assert "mcp:remote:echo" in local.capabilities
    assert local.capabilities["mcp:remote:greet"].parameters == {"name": {"type": "string"}, "required": ["name"]}
    tok = local.security.generate_jwt("c1", ["tool:mcp:remote:echo"])
    ok, value = local.authorize_and_invoke("mcp:remote:echo", {"text": "via bridge"}, tok)
    assert ok and value == "via bridge"
    # the bridge node's own gate still applies: no scope, no call
    ok, _ = local.authorize_and_invoke("mcp:remote:echo", {"text": "x"}, None)
    assert not ok
    out = asyncio.run(bridge.execute_task({"arguments": {"text": "routed"}}, capability="echo"))
    assert out["status"] == "completed" and out["result"] == "routed"
    asyncio.run(bridge.close())
