"""Local MCP servers over stdio: StdioTransport under MCPClient, and the bridge's
protocol="mcp-stdio" (create_stdio_config), against a plain legacy stdio server
(tests/fake_stdio_mcp_server.py) that misbehaves in the ways real ones do."""
import asyncio
import concurrent.futures as cf
import json
import secrets
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from smcp_core import SMCPNode  # noqa: E402
from smcp_mcp_bridge import MCPBridge, MCPServerConfig, MCPServerType, create_stdio_config  # noqa: E402
from smcp_mcp_client import MCPClient, MCPError, StdioTransport, TransportError  # noqa: E402

FAKE = [sys.executable, str(Path(__file__).with_name("fake_stdio_mcp_server.py"))]


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def client():
    c = MCPClient(StdioTransport(FAKE, timeout=10, name="fake"))
    _run(c.connect())
    yield c
    _run(c.close())


def _text(result):
    return json.loads(result["content"][0]["text"])


# --------------------------------------------------------------------------- the transport
def test_handshake_survives_junk_on_stdout(client):
    assert client.modern is False and client.version == "2025-11-25"   # legacy after the probe
    assert client.server_info["name"] == "fake"


def test_tools_list_follows_pagination(client):
    assert [t["name"] for t in _run(client.list_tools())] == ["echo", "fail", "slow", "whoami"]


def test_call_tool_round_trips(client):
    assert _run(client.call_tool("echo", {"q": 1}))["structuredContent"] == {"q": 1}


def test_a_request_between_calls_gets_an_answer(client):
    """The server asks roots/list right after initialized, outside any call: it is answered at
    once, not when the next call happens to read it (which would reach the server after
    whoami, too late for whoami to report it)."""
    time.sleep(0.5)
    out = _text(_run(client.call_tool("whoami")))
    assert out["roots_reply"][0]["error"]["code"] == -32601


def test_jsonrpc_error_raises(client):
    with pytest.raises(MCPError, match="unknown tool"):
        _run(client.call_tool("nope"))


def test_a_slow_call_times_out_and_the_session_survives():
    c = MCPClient(StdioTransport(FAKE, timeout=0.4, name="fake"))
    try:
        _run(c.connect())
        with pytest.raises(TransportError) as e:
            _run(c.call_tool("slow", {"seconds": 1}))
        assert e.value.timed_out
        time.sleep(1.0)                                    # the late answer arrives and is skipped
        assert _run(c.call_tool("echo", {"after": True}))["structuredContent"] == {"after": True}
    finally:
        _run(c.close())


def test_concurrent_calls_get_their_own_answers(client):
    with cf.ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda i: _run(client.call_tool("echo", {"i": i})), range(20)))
    assert [r["structuredContent"]["i"] for r in results] == list(range(20))


@pytest.mark.parametrize("inherit", [False, True])
def test_the_child_gets_a_minimal_environment(monkeypatch, inherit):
    monkeypatch.setenv("BRIDGE_SECRET", "do-not-leak")
    c = MCPClient(StdioTransport(FAKE, env={"FAKE_TOKEN": "given"}, timeout=10, inherit_env=inherit))
    try:
        out = _text(_run(c.call_tool("whoami")))
    finally:
        _run(c.close())
    assert out["FAKE_TOKEN"] == "given"
    assert out["BRIDGE_SECRET"] == ("do-not-leak" if inherit else None)


def test_a_dead_server_fails_fast_and_is_not_restarted_behind_our_back(client):
    proc = client.transport._proc
    proc.kill()
    proc.wait()
    with pytest.raises(TransportError, match="not running|exited"):
        _run(client.call_tool("echo"))
    with pytest.raises(TransportError, match="not running"):
        _run(client.call_tool("echo"))                     # still the same dead server
    assert client.transport.closed and client.transport._proc is proc


def test_close_stops_the_child_and_a_new_session_can_start(client):
    proc = client.transport._proc
    _run(client.close())
    assert proc.poll() is not None
    again = MCPClient(client.transport)
    _run(again.connect())
    assert _run(again.call_tool("echo", {"n": 2}))["structuredContent"] == {"n": 2}
    _run(again.close())


def test_a_missing_command_is_a_clear_error():
    with pytest.raises(TransportError, match="cannot start"):
        _run(MCPClient(StdioTransport(["/nonexistent/mcp-server"])).connect())
    with pytest.raises(ValueError):
        StdioTransport([])


# --------------------------------------------------------------------------- the bridge
def _node():
    sk, js, salt = secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(16)
    return SMCPNode("srv", sk, js, salt, api_key="cfg_abc123defabc123defabc12")


@pytest.fixture
def bridge():
    b = MCPBridge(node=_node())
    yield b
    _run(b.close())


def test_register_exposes_every_tool_namespaced(bridge):
    assert _run(bridge.register_server(create_stdio_config("fake", FAKE, timeout=10)))
    for tool in ("echo", "fail", "slow", "whoami"):
        assert f"mcp:fake:{tool}" in bridge.node.capabilities
    assert "echo" not in bridge.node.capabilities          # cannot shadow native tools
    assert bridge.mcp_clients["fake"].server_info["name"] == "fake"


def test_stdio_is_another_name_for_mcp_stdio():
    cfg = MCPServerConfig(server_id="x", server_type=MCPServerType.CUSTOM, name="x", protocol="stdio",
                          command=FAKE, env={"TOKEN": "secret-value"})
    assert cfg.protocol == "mcp-stdio"
    assert cfg.to_dict()["env"] == ["TOKEN"] and "secret-value" not in json.dumps(cfg.to_dict())


def test_tools_allowlist_limits_what_is_exposed(bridge):
    assert _run(bridge.register_server(create_stdio_config("fake", FAKE, tools=["echo"], timeout=10)))
    assert "mcp:fake:echo" in bridge.node.capabilities
    assert "mcp:fake:slow" not in bridge.node.capabilities


def test_allowlisting_a_tool_the_server_lacks_fails_registration(bridge):
    assert not _run(bridge.register_server(create_stdio_config("fake", FAKE, tools=["missing"], timeout=10)))
    assert "fake" not in bridge.servers and "fake" not in bridge.mcp_clients


def test_execute_and_error_shapes(bridge):
    _run(bridge.register_server(create_stdio_config("fake", FAKE, timeout=10)))
    ok = _run(bridge.execute_task({"x": 1}, capability="echo"))
    assert ok["status"] == "completed" and ok["result"] == {"x": 1}
    bad = _run(bridge.execute_task({}, capability="fail"))
    assert bad["status"] == "error" and "it broke" in bad["error"]
    assert _run(bridge.health_check("fake"))


def test_bridge_close_stops_the_child(bridge):
    _run(bridge.register_server(create_stdio_config("fake", FAKE, timeout=10)))
    proc = bridge.mcp_clients["fake"].transport._proc
    _run(bridge.close())
    assert proc.poll() is not None


def test_bridged_stdio_call_goes_through_the_node_gate(bridge):
    """The node's own pipeline (scope check, audit) gates the stdio tool, and each call's own
    asyncio.run() reuses the same child."""
    _run(bridge.register_server(create_stdio_config("fake", FAKE, timeout=10)))
    node = bridge.node
    events = []
    node.audit_hook = events.append

    denied = node.security.generate_jwt("c1", ["tool:something_else"])
    ok, out = node.authorize_and_invoke("mcp:fake:echo", {"a": 1}, denied)
    assert not ok and out == "Unauthorized"

    tok = node.security.generate_jwt("c1", ["tool:mcp:fake:echo"])
    pid = bridge.mcp_clients["fake"].transport._proc.pid
    for i in range(2):
        ok, out = node.authorize_and_invoke("mcp:fake:echo", {"i": i}, tok)
        assert ok and out == {"i": i}
    assert bridge.mcp_clients["fake"].transport._proc.pid == pid   # same child both times
    assert events


def test_open_and_closed_tool_schemas_at_the_gate():
    """A tool that takes keys it does not list passes them through the node's check; one that
    lists its keys stays strict, and declared keys are still type-checked."""
    check = SMCPNode._validate_parameters
    assert check({"x": 1}, {}) is not None
    assert check({"x": 1}, {"additionalProperties": True}) is None
    assert check({"n": "a"}, {"n": {"type": "integer"}, "additionalProperties": True}) is not None
    assert check({"additionalProperties": 5}, {"additionalProperties": {"type": "integer"}}) is None
    params = MCPBridge._capability_parameters
    assert params({"type": "object"}) == {"additionalProperties": True}
    assert params({"type": "object", "properties": {"a": {}}}) == {"a": {}}
    assert params({"type": "object", "additionalProperties": False}) == {}
    assert params({"type": "object", "properties": {"a": {}}, "additionalProperties": True}) == {
        "a": {}, "additionalProperties": True}
