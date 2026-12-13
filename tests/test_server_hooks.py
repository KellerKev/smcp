"""What an embedding application needs from the reference server without reaching into its
internals: an identity key in a directory that does not exist yet, a config check that asks a
role only for what it uses, and handlers that run as coroutines on the server's event loop."""

import asyncio
import os
import secrets
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import smcp_v4 as v4  # noqa: E402
from smcp_config import SMCPConfig, SecurityConfig  # noqa: E402
from smcp_core import MessageType  # noqa: E402


# -- the identity key ---------------------------------------------------------------------------


def test_the_identity_key_directory_is_made(tmp_path):
    path = tmp_path / "state" / "smcp" / "server.key"
    key = v4.load_or_create_identity(str(path))
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert oct(path.parent.stat().st_mode & 0o777) == "0o700"
    assert v4.public_hex(v4.load_or_create_identity(str(path))) == v4.public_hex(key)


def test_two_processes_making_the_key_at_once_share_it(tmp_path, monkeypatch):
    path = tmp_path / "server.key"
    theirs = v4.load_or_create_identity(str(tmp_path / "theirs.key"))
    (tmp_path / "theirs.key").rename(path)  # the other process wins the race ...
    real_exists = os.path.exists
    monkeypatch.setattr(os.path, "exists", lambda p: False if str(p) == str(path) else real_exists(p))
    ours = v4.load_or_create_identity(str(path))  # ... after this one looked
    assert v4.public_hex(ours) == v4.public_hex(theirs)


# -- validate(role) ----------------------------------------------------------------------------


def _v4_client_config(**kw):
    return SMCPConfig(node_id="agent", server_url="ws://127.0.0.1:1", api_key=secrets.token_urlsafe(32),
                      security=SecurityConfig(server_public_keys=["ab" * 32], **kw))


def test_a_version_4_client_needs_no_server_secrets():
    cfg = _v4_client_config()
    assert cfg.validate(role="client") == []
    assert any("jwt_secret" in i for i in cfg.validate())  # role unknown: everything, as before
    from smcp_client import SMCPClient

    SMCPClient(cfg)  # was refused for want of a jwt_secret it never uses


def test_a_version_3_client_still_needs_the_channel_secrets():
    cfg = SMCPConfig(node_id="agent", server_url="ws://127.0.0.1:1", api_key=secrets.token_urlsafe(32))
    issues = cfg.validate(role="client")
    assert any("secret_key" in i for i in issues) and any("kdf_salt" in i for i in issues)
    assert not any("jwt_secret" in i for i in issues)


def test_a_server_needs_no_url_and_no_hmac_secret_when_it_signs_with_rs256(tmp_path):
    cfg = SMCPConfig(node_id="gw", api_key=secrets.token_urlsafe(32),
                     security=SecurityConfig(identity_key_path=str(tmp_path / "k"), min_protocol="4.0",
                                             jwt_algorithm="RS256",
                                             jwt_private_key_path=str(tmp_path / "jwt.pem")))
    assert cfg.validate(role="server") == []
    cfg.security.jwt_algorithm = "HS256"
    assert any("jwt_secret" in i for i in cfg.validate(role="server"))
    with pytest.raises(ValueError):
        cfg.validate(role="gateway")


# -- async dispatch ------------------------------------------------------------------------------


def _kw():
    return dict(api_key=secrets.token_urlsafe(32), secret_key=secrets.token_urlsafe(32),
                jwt_secret=secrets.token_urlsafe(32), kdf_salt=secrets.token_urlsafe(16))


def _server(tmp_path, kw):
    from smcp_server import SMCPServer

    server = SMCPServer(SMCPConfig(node_id="gw", **kw, security=SecurityConfig(
        allow_insecure_transit=True, identity_key_path=str(tmp_path / "server.key"))))
    seen = []

    async def handler(message, plain):
        await asyncio.sleep(0)  # a real await: this runs on the server's loop
        seen.append((message.type, plain, threading.current_thread() is threading.main_thread(),
                     message.payload.get("tool_name")))
        if message.type == MessageType.AUTH:
            return server.node.create_message(MessageType.AUTH, {
                    "status": "success", "token": "t-" + secrets.token_hex(4), "expires_in": 60,
                    "request_id": message.id}, plain=plain)
        if message.payload.get("tool_name") == "boom":
            raise RuntimeError("handler failed")
        return server.node.create_message(MessageType.TOOL_RESPONSE, {
            "tool_name": message.payload.get("tool_name"), "result": {"async": True},
            "status": "success", "request_id": message.id}, plain=plain)

    server.node.set_async_dispatch(handler, types=[MessageType.AUTH, MessageType.TOOL_INVOKE])
    return server, seen


@pytest.mark.parametrize("version", ["4.0", "3"])
def test_handlers_run_as_coroutines_after_the_library_checked_the_message(tmp_path, version):
    import websockets
    from smcp_client import SMCPClient

    kw = _kw()
    server, seen = _server(tmp_path, kw)
    pins = [v4.public_hex(server.identity)] if version == "4.0" else []

    async def go():
        async with websockets.serve(server.handle_client, "127.0.0.1", 0) as ws:
            port = ws.sockets[0].getsockname()[1]
            client = SMCPClient(SMCPConfig(node_id="agent", server_url=f"ws://127.0.0.1:{port}", **kw,
                                           security=SecurityConfig(allow_insecure_transit=True,
                                                                   server_public_keys=pins)))
            await client.connect()
            try:
                ok = await client.invoke_tool("lookup", q="x")
                with pytest.raises(Exception, match="Message processing failed"):
                    await client.invoke_tool("boom")
                return ok
            finally:
                await client.disconnect()

    assert asyncio.run(go()) == {"async": True}
    plain = version == "4.0"
    assert (MessageType.AUTH, plain, True, None) in seen
    assert (MessageType.TOOL_INVOKE, plain, True, "lookup") in seen


def test_a_message_that_fails_the_checks_never_reaches_the_handler(tmp_path):
    from smcp_core import SMCPNode

    kw = _kw()
    server, seen = _server(tmp_path, kw)
    other = SMCPNode("mallory", secrets.token_urlsafe(32), secrets.token_urlsafe(32), kw["kdf_salt"])
    forged = other.create_message(MessageType.TOOL_INVOKE, {"tool_name": "lookup", "token": "x"})
    good = SMCPNode("agent", kw["secret_key"], kw["jwt_secret"], kw["kdf_salt"]).create_message(
        MessageType.TOOL_INVOKE, {"tool_name": "lookup", "token": "x"})

    async def go():
        bad = await server.dispatch(forged, plain=False)
        first = await server.dispatch(good, plain=False)
        replayed = await server.dispatch(good, plain=False)
        return bad, first, replayed

    bad, first, replayed = asyncio.run(go())
    assert bad.type == MessageType.ERROR and first.type == MessageType.TOOL_RESPONSE
    assert replayed.type == MessageType.ERROR
    assert [s[3] for s in seen] == ["lookup"]  # only the genuine, first one


def test_the_handshake_stays_with_the_library(tmp_path):
    server, _ = _server(tmp_path, _kw())
    with pytest.raises(ValueError, match="handshake"):
        server.node.set_async_dispatch(lambda m, p: None, types=[MessageType.HANDSHAKE])
    server.node.set_async_dispatch(None)
    assert server.node.async_dispatch is None
