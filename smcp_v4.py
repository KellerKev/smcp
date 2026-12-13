"""SMCP 4.0 sessions (docs/SMCP_PROTOCOL.md §10).

Version 3 rests on one secret shared by every participant: whoever holds it can act as any of them,
and every session uses the same keys. Version 4 removes the shared secret from the channel:

- each side has its own Ed25519 identity key; the server always proves its key, the client proves
  its key when it has one (and the server can require it);
- each session has its own keys, from an X25519 exchange of keys made for that session alone, so a
  key leaked later does not open sessions recorded earlier;
- every message after the handshake is AES-256-GCM with one key per direction, bound to its id,
  type, timestamp and sequence number, so it cannot be altered, replayed, reordered, reflected or
  moved to another session. There is no separate signature and no unsigned flag.

This module is pure: no sockets, no clocks except where a timestamp is checked, no configuration.
It is copied unchanged into the implementations that speak SMCP 4.0 in Python, so keep it
self-contained (it needs only the `cryptography` package).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PROTOCOL_V4 = "4.0"
LABEL = "smcp-4"
REPLAY_WINDOW = 300          # seconds a message's timestamp may differ from the receiver's clock
MAX_ID = 128


class V4Error(Exception):
    """A handshake or a message that does not verify. The text is safe to show the peer."""


# --- keys -------------------------------------------------------------------------------------

def _raw(pub) -> bytes:
    return pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def public_hex(key) -> str:
    """Lowercase hex of the raw public key of an Ed25519 or X25519 private or public key."""
    if hasattr(key, "public_key"):
        key = key.public_key()
    return _raw(key).hex()


def identity_from_hex(seed_hex: str) -> Ed25519PrivateKey:
    """An identity key from the hex of its 32-byte seed (the form Malgra keeps its instance key in)."""
    seed = bytes.fromhex(seed_hex.strip())
    if len(seed) != 32:
        raise ValueError("an identity key is 32 bytes (64 hex characters)")
    return Ed25519PrivateKey.from_private_bytes(seed)


def load_or_create_identity(path: str) -> Ed25519PrivateKey:
    """Load an identity key file (hex seed), or make one, readable by its owner only. A missing
    directory is made too (owner only); two processes making the key at once get the same one."""
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return identity_from_hex(f.read())
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    key = Ed25519PrivateKey.generate()
    seed = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                             serialization.NoEncryption())
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:  # made by another process in the meantime: use that one
        with open(path, encoding="utf-8") as f:
            return identity_from_hex(f.read())
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(seed.hex() + "\n")
    return key


def _ed_verify(pub_hex: str, message: bytes, sig_hex: str) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub_hex)).verify(bytes.fromhex(sig_hex), message)
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def _hex_of_len(value, n: int, what: str) -> str:
    s = str(value or "").lower()
    if len(s) != 2 * n or any(c not in "0123456789abcdef" for c in s):
        raise V4Error(f"{what} must be {n} bytes in lowercase hex")
    return s


def _check_id(value, what: str) -> str:
    s = str(value or "")
    if not s or len(s) > MAX_ID or any(not (0x21 <= ord(c) <= 0x7e) for c in s):
        raise V4Error(f"{what} must be 1 to {MAX_ID} printable ASCII characters without spaces")
    return s


# --- the handshake transcript and what is derived from it ---------------------------------------

def transcript(client_id: str, client_nonce: str, client_eph: str, offered: Iterable[str],
               node_id: str, server_nonce: str, server_eph: str, server_key: str) -> bytes:
    """Everything both sides said in the handshake, one item per line. The server signs it, the
    client signs it when it has a key, and the session keys are derived from it."""
    return "\n".join([LABEL, client_id, client_nonce, client_eph, ",".join(offered),
                      node_id, server_nonce, server_eph, server_key]).encode("ascii")


def server_signed(t: bytes) -> bytes:
    return f"{LABEL} server\n".encode() + t


def client_signed(t: bytes) -> bytes:
    return f"{LABEL} client\n".encode() + t


def derive(shared: bytes, t: bytes) -> Tuple[bytes, bytes, str]:
    """(client-to-server key, server-to-client key, session id) from the X25519 shared secret."""
    salt = hashlib.sha256(t).digest()

    def key(direction: str) -> bytes:
        return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt,
                    info=f"{LABEL} {direction}".encode()).derive(shared)

    return key("c2s"), key("s2c"), salt.hex()[:32]


def _ts_int(ts) -> int:
    f = float(ts)
    if not f.is_integer():
        raise V4Error("timestamp must be whole seconds")
    return int(f)


def aad(direction: str, session_id: str, msg_id: str, msg_type: str, ts, seq: int) -> bytes:
    """What every message is bound to besides its key."""
    return f"{LABEL} {direction}\n{session_id}\n{msg_id}\n{msg_type}\n{_ts_int(ts)}\n{int(seq)}".encode()


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


# --- the session --------------------------------------------------------------------------------

@dataclass
class Session:
    """An established SMCP 4.0 session, on either side."""
    role: str                               # "client" | "server"
    session_id: str
    transcript: bytes
    client_id: str
    node_id: str
    server_key: str                         # the server's identity key, hex
    _send_key: bytes = field(repr=False, default=b"")
    _recv_key: bytes = field(repr=False, default=b"")
    send_seq: int = 0
    recv_seq: int = 0
    client_key: Optional[str] = None        # set once the client proved a key (server side)
    client_verified: bool = False           # server side: the client's first message was checked

    @property
    def _dirs(self) -> Tuple[str, str]:
        return ("c2s", "s2c") if self.role == "client" else ("s2c", "c2s")

    def wrap(self, msg_type: str, payload: dict, *, msg_id: Optional[str] = None, ts=None,
             nonce: Optional[bytes] = None) -> dict:
        """Seal a message for the wire. `msg_id`, `ts` and `nonce` are for test vectors only."""
        import uuid
        msg_id = msg_id or str(uuid.uuid4())
        ts = float(int(time.time())) if ts is None else float(ts)
        seq = self.send_seq
        nonce = nonce or os.urandom(12)
        a = aad(self._dirs[0], self.session_id, msg_id, msg_type, ts, seq)
        ct = AESGCM(self._send_key).encrypt(nonce, canonical(payload), a)
        self.send_seq += 1
        return {"id": msg_id, "type": msg_type, "timestamp": ts, "seq": seq,
                "payload": {"ct": base64.b64encode(nonce + ct).decode("ascii")},
                "encrypted": True, "signature": None}

    def unwrap(self, envelope: dict, *, now: Optional[float] = None) -> Tuple[str, str, dict]:
        """Open a message: (id, type, payload). Refuses anything not in its place."""
        if not isinstance(envelope, dict) or envelope.get("encrypted") is not True:
            raise V4Error("every message after the handshake is encrypted")
        msg_id = _check_id(envelope.get("id"), "id")
        msg_type = str(envelope.get("type") or "")
        try:
            seq = int(envelope.get("seq"))
            ts = _ts_int(envelope.get("timestamp"))
        except (TypeError, ValueError):
            raise V4Error("seq and timestamp are required")
        if seq != self.recv_seq:
            raise V4Error("message out of sequence (replayed, reordered or dropped)")
        now = time.time() if now is None else now
        if abs(now - ts) > REPLAY_WINDOW:
            raise V4Error("message timestamp outside the replay window")
        try:
            blob = base64.b64decode(str((envelope.get("payload") or {}).get("ct") or ""), validate=True)
            a = aad(self._dirs[1], self.session_id, msg_id, msg_type, ts, seq)
            plain = AESGCM(self._recv_key).decrypt(blob[:12], blob[12:], a)
            payload = json.loads(plain)
        except (InvalidTag, ValueError, TypeError):
            raise V4Error("message does not open in this session")
        if not isinstance(payload, dict):
            raise V4Error("payload must be an object")
        self.recv_seq += 1
        return msg_id, msg_type, payload

    # server side: the client's proof of its key rides on its first message
    def verify_client(self, payload: dict, pinned: Optional[Iterable[str]] = None,
                      require: bool = False) -> dict:
        """Check (and remove) `client_key`/`client_sig` from the client's first message. With
        `pinned` keys for this client, one of them must have signed; with `require`, some key must."""
        if self.role != "server":
            raise V4Error("only the server verifies the client")
        payload = dict(payload)
        key, sig = payload.pop("client_key", None), payload.pop("client_sig", None)
        pinned = [str(k).lower() for k in (pinned or [])]
        if self.client_verified:
            if key or sig:
                raise V4Error("the client key is proven once, on the first message")
            return payload
        self.client_verified = True
        if key or sig:
            key = _hex_of_len(key, 32, "client_key")
            if not _ed_verify(key, client_signed(self.transcript), str(sig or "")):
                raise V4Error("the client's signature over the handshake does not verify")
            if pinned and key not in pinned:
                raise V4Error("the client key is not the one registered for this client")
            self.client_key = key
        elif pinned or require:
            raise V4Error("this server requires the client to prove its key")
        return payload


# --- client side --------------------------------------------------------------------------------

class ClientHandshake:
    """The client's half: `hello()` to send, `finish(answer)` for the session."""

    def __init__(self, client_id: str, *, offered: Iterable[str] = (PROTOCOL_V4,),
                 identity: Optional[Ed25519PrivateKey] = None,
                 _eph: Optional[X25519PrivateKey] = None, _nonce: Optional[str] = None):
        self.client_id = _check_id(client_id, "client_id")
        self.offered = [str(v) for v in offered]
        if PROTOCOL_V4 not in self.offered:
            raise ValueError("a version 4 handshake offers 4.0")
        self.identity = identity
        self._eph = _eph or X25519PrivateKey.generate()
        self.nonce = _nonce or os.urandom(16).hex()

    def hello(self) -> dict:
        return {"protocol_version": PROTOCOL_V4, "versions": self.offered, "client_id": self.client_id,
                "nonce": self.nonce, "eph": public_hex(self._eph)}

    def finish(self, answer: dict, pinned_server_keys: Optional[Iterable[str]] = None) -> Session:
        """Verify the server's answer and derive the session. With pinned keys, the server's key
        must be one of them; without, the caller decides whether to trust the key it learns
        (`session.server_key`)."""
        if not isinstance(answer, dict) or str(answer.get("protocol_version")) != PROTOCOL_V4:
            raise V4Error("the server did not answer with version 4")
        if answer.get("client_nonce") != self.nonce:
            raise V4Error("the server's answer is not for this handshake")
        node_id = _check_id(answer.get("node_id"), "node_id")
        server_key = _hex_of_len(answer.get("server_key"), 32, "server_key")
        server_eph = _hex_of_len(answer.get("eph"), 32, "eph")
        server_nonce = _hex_of_len(answer.get("nonce"), 16, "nonce")
        pins = [str(k).lower() for k in (pinned_server_keys or [])]
        if pins and server_key not in pins:
            raise V4Error("the server's key is not the pinned one (possible man in the middle)")
        t = transcript(self.client_id, self.nonce, public_hex(self._eph), self.offered,
                       node_id, server_nonce, server_eph, server_key)
        if not _ed_verify(server_key, server_signed(t), str(answer.get("sig") or "")):
            raise V4Error("the server's signature over the handshake does not verify")
        shared = self._eph.exchange(X25519PublicKey.from_public_bytes(bytes.fromhex(server_eph)))
        self._eph = None                                     # used once
        c2s, s2c, sid = derive(shared, t)
        return Session("client", sid, t, self.client_id, node_id, server_key, c2s, s2c)

    def proof(self, session: Session) -> Dict[str, str]:
        """`client_key` and `client_sig` to add to the first message, when the client has a key."""
        if self.identity is None:
            return {}
        return {"client_key": public_hex(self.identity),
                "client_sig": self.identity.sign(client_signed(session.transcript)).hex()}


# --- server side --------------------------------------------------------------------------------

def server_answer(identity: Ed25519PrivateKey, node_id: str, hello: dict, *,
                  supported: Iterable[str] = (PROTOCOL_V4,),
                  _eph: Optional[X25519PrivateKey] = None,
                  _nonce: Optional[str] = None) -> Tuple[dict, Session]:
    """Answer a client's version 4 hello: (the answer to send, the session)."""
    if not isinstance(hello, dict) or str(hello.get("protocol_version")) != PROTOCOL_V4:
        raise V4Error("not a version 4 hello")
    offered = hello.get("versions") or [PROTOCOL_V4]
    if not isinstance(offered, list) or PROTOCOL_V4 not in offered or len(offered) > 8:
        raise V4Error("versions must be a list that contains 4.0")
    offered = [str(v) for v in offered]
    client_id = _check_id(hello.get("client_id"), "client_id")
    client_nonce = _hex_of_len(hello.get("nonce"), 16, "nonce")
    client_eph = _hex_of_len(hello.get("eph"), 32, "eph")
    node_id = _check_id(node_id, "node_id")
    eph = _eph or X25519PrivateKey.generate()
    nonce = _nonce or os.urandom(16).hex()
    server_key = public_hex(identity)
    t = transcript(client_id, client_nonce, client_eph, offered, node_id, nonce, public_hex(eph), server_key)
    try:
        shared = eph.exchange(X25519PublicKey.from_public_bytes(bytes.fromhex(client_eph)))
    except ValueError:
        raise V4Error("eph is not a usable X25519 key")
    c2s, s2c, sid = derive(shared, t)
    answer = {"protocol_version": PROTOCOL_V4, "node_id": node_id, "server_key": server_key,
              "eph": public_hex(eph), "nonce": nonce, "client_nonce": client_nonce,
              "sig": identity.sign(server_signed(t)).hex()}
    return answer, Session("server", sid, t, client_id, node_id, server_key, s2c, c2s)


def is_v4_hello(envelope: dict) -> bool:
    """A handshake that asks for version 4 (its payload is not encrypted)."""
    if not isinstance(envelope, dict) or envelope.get("type") != "handshake":
        return False
    p = envelope.get("payload")
    return isinstance(p, dict) and str(p.get("protocol_version", "")).split(".", 1)[0] == "4"


def plain_envelope(msg_type: str, payload: dict, msg_id: Optional[str] = None) -> dict:
    """The unencrypted handshake messages (and refusals before a session exists)."""
    import uuid
    return {"id": msg_id or str(uuid.uuid4()), "type": msg_type, "timestamp": float(int(time.time())),
            "payload": payload, "encrypted": False, "signature": None}


__all__ = ["PROTOCOL_V4", "LABEL", "REPLAY_WINDOW", "V4Error", "Session", "ClientHandshake",
           "server_answer", "transcript", "derive", "aad", "canonical", "public_hex",
           "identity_from_hex", "load_or_create_identity", "is_v4_hello", "plain_envelope",
           "server_signed", "client_signed"]
