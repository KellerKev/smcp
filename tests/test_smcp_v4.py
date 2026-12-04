"""SMCP 4.0 (docs/SMCP_PROTOCOL.md §10): identity keys instead of the shared secret, keys per
session, every message bound to its place. Held to what it promises:

- the server proves its key; a pinned client accepts no other, and nothing is sent before;
- the client proves its key when it has one; a server that registered a key for it, or requires
  one, accepts nothing else;
- a message opens only once, in its session, in its direction, at its sequence number, with its
  id, type and timestamp; there is no flag or signature to strip;
- sessions do not share keys;
- the vector reproduces byte for byte.
"""
import asyncio
import copy
import json
import secrets
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import smcp_v4 as v4

NOW = 1767225600


def _session(client_identity=None, pins=None, node_id="gw"):
    server_key = Ed25519PrivateKey.generate()
    hs = v4.ClientHandshake("agent", identity=client_identity)
    answer, server = v4.server_answer(server_key, node_id, hs.hello())
    client = hs.finish(answer, pinned_server_keys=pins if pins is not None else [v4.public_hex(server_key)])
    return hs, client, server, server_key, answer


def test_both_sides_derive_the_same_keys_and_messages_open_in_order():
    hs, client, server, _, _ = _session()
    assert client.session_id == server.session_id and client.server_key == server.server_key
    for i in range(3):
        _, t, p = server.unwrap(client.wrap("tool_invoke", {"n": i}))
        assert (t, p) == ("tool_invoke", {"n": i})
        _, t, p = client.unwrap(server.wrap("tool_response", {"n": i, "ü": "ß"}))
        assert p == {"n": i, "ü": "ß"}


def test_a_message_opens_once_and_only_in_its_place():
    _, client, server, _, _ = _session()
    m0, m1 = client.wrap("tool_invoke", {"a": 1}), client.wrap("tool_invoke", {"a": 2})
    with pytest.raises(v4.V4Error, match="sequence"):
        server.unwrap(m1)                                  # reordered (or m0 dropped)
    server.unwrap(m0)
    with pytest.raises(v4.V4Error, match="sequence"):
        server.unwrap(m0)                                  # replayed
    # the same message with its sequence number changed to fit does not open
    forged = dict(m0, seq=1)
    with pytest.raises(v4.V4Error, match="does not open"):
        server.unwrap(forged)
    server.unwrap(m1)


@pytest.mark.parametrize("field,value", [("type", "auth"), ("id", "another-id"), ("timestamp", None)])
def test_the_header_is_bound(field, value):
    _, client, server, _, _ = _session()
    m = client.wrap("tool_invoke", {"a": 1})
    m[field] = value if value is not None else m["timestamp"] + 1
    with pytest.raises(v4.V4Error, match="does not open"):
        server.unwrap(m)


def test_nothing_unencrypted_and_no_stale_messages():
    _, client, server, _, _ = _session()
    m = client.wrap("tool_invoke", {"a": 1})
    with pytest.raises(v4.V4Error, match="encrypted"):
        server.unwrap(dict(m, encrypted=False))
    with pytest.raises(v4.V4Error, match="replay window"):
        server.unwrap(m, now=m["timestamp"] + v4.REPLAY_WINDOW + 1)
    with pytest.raises(v4.V4Error, match="whole seconds"):
        server.unwrap(dict(m, timestamp=m["timestamp"] + 0.5))


def test_no_reflection_and_no_moving_between_sessions():
    _, client, server, _, _ = _session()
    m = client.wrap("tool_invoke", {"a": 1})
    with pytest.raises(v4.V4Error, match="does not open"):
        client.unwrap(m)                                   # sent back to its sender
    _, client2, server2, _, _ = _session()
    assert client2.session_id != client.session_id and client2._send_key != client._send_key
    with pytest.raises(v4.V4Error, match="does not open"):
        server2.unwrap(m)                                  # into another session


def test_the_server_key_must_be_the_pinned_one_and_must_sign_this_handshake():
    with pytest.raises(v4.V4Error, match="pinned"):
        _session(pins=["ab" * 32])
    server_key = Ed25519PrivateKey.generate()
    hs = v4.ClientHandshake("agent")
    answer, _ = v4.server_answer(server_key, "gw", hs.hello())
    # an answer made for another handshake (a replayed answer) is not for this one
    other = v4.ClientHandshake("agent")
    with pytest.raises(v4.V4Error, match="not for this handshake"):
        other.finish(answer, [v4.public_hex(server_key)])
    # anything changed in the answer breaks the signature over the transcript
    for k, val in (("node_id", "gw2"), ("eph", "11" * 32), ("nonce", "22" * 16)):
        with pytest.raises(v4.V4Error):
            v4.ClientHandshake("agent", _nonce=hs.nonce, _eph=hs._eph).finish(dict(answer, **{k: val}),
                                                                                [v4.public_hex(server_key)])
    # the offer is in the transcript: a server that saw a different offer signed something else
    hs2 = v4.ClientHandshake("agent", offered=["4.0", "3.0"])
    stripped = dict(hs2.hello(), versions=["4.0"])
    answer2, _ = v4.server_answer(server_key, "gw", stripped)
    with pytest.raises(v4.V4Error, match="signature"):
        hs2.finish(answer2, [v4.public_hex(server_key)])


def test_client_keys():
    me = Ed25519PrivateKey.generate()
    hs, client, server, _, _ = _session(client_identity=me)
    first = client.wrap("auth", dict({"api_key": "k"}, **hs.proof(client)))
    _, _, p = server.unwrap(first)
    assert server.verify_client(p, pinned=[v4.public_hex(me)]) == {"api_key": "k"}
    assert server.client_key == v4.public_hex(me)
    with pytest.raises(v4.V4Error, match="once"):
        server.verify_client(dict(p))                      # not again on a later message
    # registered with another key
    hs, client, server, _, _ = _session(client_identity=me)
    _, _, p = server.unwrap(client.wrap("auth", dict({"api_key": "k"}, **hs.proof(client))))
    with pytest.raises(v4.V4Error, match="registered"):
        server.verify_client(p, pinned=["cd" * 32])
    # a proof made for another session
    hs_a, client_a, _, _, _ = _session(client_identity=me)
    hs_b, client_b, server_b, _, _ = _session(client_identity=me)
    _, _, p = server_b.unwrap(client_b.wrap("auth", dict({"api_key": "k"}, **hs_a.proof(client_a))))
    with pytest.raises(v4.V4Error, match="does not verify"):
        server_b.verify_client(p)
    # required, but none proven
    _, client, server, _, _ = _session()
    _, _, p = server.unwrap(client.wrap("auth", {"api_key": "k"}))
    with pytest.raises(v4.V4Error, match="requires"):
        server.verify_client(p, require=True)


def test_the_vector_reproduces():
    import make_smcp_v4_vectors as mk
    assert (ROOT / "tests" / "smcp_v4_vectors.json").read_text(encoding="utf-8") == mk.render()


def test_the_vector_opens_from_the_specification():
    """Recompute the handshake and open each message with the formulas of §10 alone."""
    import base64
    import hashlib
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    v = json.loads((ROOT / "tests" / "smcp_v4_vectors.json").read_text(encoding="utf-8"))
    h, a = v["hello"], v["answer"]
    t = "\n".join(["smcp-4", h["client_id"], h["nonce"], h["eph"], ",".join(h["versions"]),
                   a["node_id"], a["nonce"], a["eph"], a["server_key"]])
    assert t == v["transcript"]
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(a["server_key"])).verify(
        bytes.fromhex(a["sig"]), ("smcp-4 server\n" + t).encode())
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(v["client_proof"]["client_key"])).verify(
        bytes.fromhex(v["client_proof"]["client_sig"]), ("smcp-4 client\n" + t).encode())
    c_eph = X25519PrivateKey.from_private_bytes(bytes.fromhex(v["keys"]["client_ephemeral_private_hex"]))
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
    shared = c_eph.exchange(X25519PublicKey.from_public_bytes(bytes.fromhex(a["eph"])))
    assert shared.hex() == v["shared_secret_hex"]
    salt = hashlib.sha256(t.encode()).digest()
    k = {d: HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=f"smcp-4 {d}".encode()).derive(shared)
         for d in ("c2s", "s2c")}
    assert (k["c2s"].hex(), k["s2c"].hex(), salt.hex()[:32]) == (v["k_c2s_hex"], v["k_s2c_hex"], v["session_id"])
    seqs = {"c2s": 0, "s2c": 0}
    for m in v["messages"]:
        e, d = m["envelope"], m["direction"]
        aad = f"smcp-4 {d}\n{v['session_id']}\n{e['id']}\n{e['type']}\n{int(e['timestamp'])}\n{e['seq']}"
        assert aad == m["aad"] and e["seq"] == seqs[d]
        seqs[d] += 1
        blob = base64.b64decode(e["payload"]["ct"])
        assert AESGCM(k[d]).decrypt(blob[:12], blob[12:], aad.encode()).decode() == m["plaintext"]


# --- end to end: the reference server and client over a WebSocket --------------------------------

def _kw():
    return dict(api_key=secrets.token_urlsafe(32), secret_key=secrets.token_urlsafe(32),
                jwt_secret=secrets.token_urlsafe(32), kdf_salt=secrets.token_urlsafe(16))


def _run(server_security, client_security, *, shared=None, client_id="agent"):
    """Start a server, connect a client, add 2 and 3. Returns (result, server)."""
    import websockets
    from smcp_client import SMCPClient
    from smcp_config import SMCPConfig, SecurityConfig
    from smcp_server import SMCPServer
    kw = shared or _kw()
    server = SMCPServer(SMCPConfig(node_id="gw", **kw, security=SecurityConfig(allow_insecure_transit=True, **server_security)))

    async def go():
        async with websockets.serve(server.handle_client, "127.0.0.1", 0) as ws:
            port = ws.sockets[0].getsockname()[1]
            client = SMCPClient(SMCPConfig(node_id=client_id, server_url=f"ws://127.0.0.1:{port}", **kw,
                                           security=SecurityConfig(allow_insecure_transit=True, **client_security)))
            await client.connect()
            try:
                return await client.invoke_tool("calculator", operation="add", a=2, b=3), client
            finally:
                await client.disconnect()
    return asyncio.run(go()), server


def test_end_to_end_version_4(tmp_path):
    key = tmp_path / "server.key"
    server_key = v4.public_hex(v4.load_or_create_identity(str(key)))
    (result, client), server = _run({"identity_key_path": str(key)}, {"server_public_keys": [server_key]})
    assert result == 5 and client.session is not None and client.session.server_key == server_key
    assert oct(key.stat().st_mode & 0o777) == "0o600"


def test_end_to_end_version_3_still_served_by_a_version_4_server(tmp_path):
    (result, client), _ = _run({"identity_key_path": str(tmp_path / "k")}, {})
    assert result == 5 and client.session is None


def test_end_to_end_wrong_pin_sends_nothing(tmp_path):
    with pytest.raises(Exception, match="pinned"):
        _run({"identity_key_path": str(tmp_path / "k")}, {"server_public_keys": ["ab" * 32]})


def test_end_to_end_version_4_only_server_needs_no_shared_secret(tmp_path):
    key = tmp_path / "server.key"
    pub = v4.public_hex(v4.load_or_create_identity(str(key)))
    kw = dict(api_key=secrets.token_urlsafe(32), jwt_secret=secrets.token_urlsafe(32))
    (result, _), _ = _run({"identity_key_path": str(key), "min_protocol": "4.0"},
                          {"server_public_keys": [pub], "min_protocol": "4.0"}, shared=kw)
    assert result == 5
    with pytest.raises(Exception):
        _run({"identity_key_path": str(key), "min_protocol": "4.0"}, {}, shared=dict(kw, **{
            "secret_key": secrets.token_urlsafe(32), "kdf_salt": secrets.token_urlsafe(16)}))


def test_end_to_end_client_keys(tmp_path):
    skey, ckey = tmp_path / "server.key", tmp_path / "client.key"
    spub = v4.public_hex(v4.load_or_create_identity(str(skey)))
    cpub = v4.public_hex(v4.load_or_create_identity(str(ckey)))
    (result, client), _ = _run({"identity_key_path": str(skey), "client_public_keys": {"agent": [cpub]}},
                               {"server_public_keys": [spub], "identity_key_path": str(ckey)})
    assert result == 5
    with pytest.raises(Exception, match="requires the client to prove"):
        _run({"identity_key_path": str(skey), "client_public_keys": {"agent": [cpub]}},
             {"server_public_keys": [spub]})
    with pytest.raises(Exception, match="registered"):
        _run({"identity_key_path": str(skey), "client_public_keys": {"agent": ["ef" * 32]}},
             {"server_public_keys": [spub], "identity_key_path": str(ckey)})
    with pytest.raises(Exception, match="requires the client to prove"):
        _run({"identity_key_path": str(skey), "require_client_key": True}, {"server_public_keys": [spub]})


def test_a_pinned_client_refuses_a_server_without_version_4(tmp_path):
    with pytest.raises(Exception, match="does not speak SMCP 4.0"):
        _run({}, {"server_public_keys": ["ab" * 32]})
