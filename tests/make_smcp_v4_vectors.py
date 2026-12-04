"""Regenerate tests/smcp_v4_vectors.json (SMCP 4.0, docs/SMCP_PROTOCOL.md §10).

Every value is fixed (keys from seeds, nonces, ids, timestamps), so the file is reproduced byte
for byte, and any implementation can check its handshake and sealing against it. Test-only keys.
"""
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey

import smcp_v4 as v4


def seed(name: str) -> bytes:
    return hashlib.sha256(f"smcp v4 test vector: {name}".encode()).digest()


def build() -> dict:
    server_id = Ed25519PrivateKey.from_private_bytes(seed("server identity"))
    client_id_key = Ed25519PrivateKey.from_private_bytes(seed("client identity"))
    c_eph = X25519PrivateKey.from_private_bytes(seed("client ephemeral"))
    s_eph = X25519PrivateKey.from_private_bytes(seed("server ephemeral"))
    c_nonce, s_nonce = seed("client nonce")[:16].hex(), seed("server nonce")[:16].hex()

    hs = v4.ClientHandshake("agent-1", offered=["4.0", "3.0"], identity=client_id_key, _eph=c_eph, _nonce=c_nonce)
    hello = hs.hello()
    answer, server = v4.server_answer(server_id, "gateway-1", hello, _eph=s_eph, _nonce=s_nonce)
    client = hs.finish(answer, pinned_server_keys=[v4.public_hex(server_id)])
    shared = c_eph.exchange(X25519PublicKey.from_public_bytes(bytes.fromhex(answer["eph"])))
    k_c2s, k_s2c, sid = v4.derive(shared, client.transcript)
    proof = hs.proof(client)

    auth_payload = dict({"api_key": "test-only-api-key"}, **proof)
    m1 = client.wrap("auth", auth_payload, msg_id="msg-0001", ts=1767225600, nonce=seed("message 1 nonce")[:12])
    r1 = server.wrap("auth", {"status": "success", "token": "test-only-session-token", "request_id": "msg-0001"},
                     msg_id="msg-0002", ts=1767225601, nonce=seed("message 2 nonce")[:12])
    m2 = client.wrap("tool_invoke", {"token": "test-only-session-token", "tool_name": "calculator",
                                     "parameters": {"operation": "add", "a": 2, "b": 3}},
                     msg_id="msg-0003", ts=1767225602, nonce=seed("message 3 nonce")[:12])
    return {
        "description": "SMCP 4.0 (docs/SMCP_PROTOCOL.md §10) with every value fixed. Test-only keys. "
                       "Nonces are fixed here for reproducibility; real ones are random and never reused.",
        "keys": {
            "server_identity_seed_hex": seed("server identity").hex(), "server_key": v4.public_hex(server_id),
            "client_identity_seed_hex": seed("client identity").hex(), "client_key": v4.public_hex(client_id_key),
            "client_ephemeral_private_hex": seed("client ephemeral").hex(),
            "server_ephemeral_private_hex": seed("server ephemeral").hex(),
        },
        "hello": hello,
        "answer": answer,
        "transcript": client.transcript.decode(),
        "server_signed": v4.server_signed(client.transcript).decode(),
        "client_signed": v4.client_signed(client.transcript).decode(),
        "shared_secret_hex": shared.hex(),
        "salt_hex": hashlib.sha256(client.transcript).hexdigest(),
        "k_c2s_hex": k_c2s.hex(), "k_s2c_hex": k_s2c.hex(), "session_id": sid,
        "client_proof": proof,
        "messages": [
            {"direction": "c2s", "plaintext": v4.canonical(auth_payload).decode(),
             "aad": v4.aad("c2s", sid, "msg-0001", "auth", 1767225600, 0).decode(), "envelope": m1},
            {"direction": "s2c", "plaintext": v4.canonical(json.loads(json.dumps(
                {"status": "success", "token": "test-only-session-token", "request_id": "msg-0001"}))).decode(),
             "aad": v4.aad("s2c", sid, "msg-0002", "auth", 1767225601, 0).decode(), "envelope": r1},
            {"direction": "c2s", "plaintext": v4.canonical({"token": "test-only-session-token", "tool_name": "calculator",
                                                            "parameters": {"operation": "add", "a": 2, "b": 3}}).decode(),
             "aad": v4.aad("c2s", sid, "msg-0003", "tool_invoke", 1767225602, 1).decode(), "envelope": m2},
        ],
    }


def render() -> str:
    return json.dumps(build(), indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    (ROOT / "tests" / "smcp_v4_vectors.json").write_text(render(), encoding="utf-8")
    print("wrote tests/smcp_v4_vectors.json")
