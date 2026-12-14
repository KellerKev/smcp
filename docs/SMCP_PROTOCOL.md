# SMCP Wire Protocol (v3.0 and v4.0)

This is the normative specification for the SMCP transport protocol, sufficient
to implement an interoperable client or server in any language. The Python
reference is `smcp_core.py`; a Rust reference lives in malgra-tunnel
(`src/protocol.rs`). Conformance test vectors are in `tests/conformance_vectors.json`.

Protocol versions: **3.0** (§1–§9) and **4.0** (§10). Peers exchange
`protocol_version` in the handshake; a mismatched **major** version is rejected
(see §6).

Version 3 authenticates every participant with one shared `secret_key`: whoever
holds it can act as any participant, and every session uses the same keys. That
suits one trust domain. Version 4 (§10) gives each party its own identity key and
each session its own keys, and is the version to use when the parties are not one
trust domain (an agent and a gateway run by someone else, a gateway and the tool
servers behind it).

## 1. Message envelope

Every message is a JSON object with exactly these fields:

```json
{
  "id": "<uuid4 string>",
  "type": "handshake|auth|capability_discovery|tool_invoke|tool_response|error|heartbeat",
  "timestamp": <float, unix seconds>,
  "payload": { ... },
  "encrypted": <bool>,
  "signature": "<hex string | null>"
}
```

- `id` — unique per message (UUIDv4). Also the replay key (§5).
- `type` — one of the MessageType values above.
- `timestamp` — unix seconds as a JSON number (see §4 for its canonical string form).
- `payload` — object; when `encrypted` is true it is `{"encrypted_data": "<token>"}` (§3).
- `encrypted` — whether `payload` carries ciphertext.
- `signature` — lowercase hex HMAC over the canonical signing input (§4), or null.

## 2. Key schedule (v3)

All symmetric keys derive from a per-deployment `secret_key` and `kdf_salt`,
shared by peers in the same trust domain:

```
salt      = kdf_salt bytes, or the constant b"malgra-tunnel-v3" if unset
master    = PBKDF2-HMAC-SHA256(secret_key, salt, iterations=600000, dklen=32)
cipher_key= HKDF-SHA256(master, salt=None, info=b"malgra-tunnel-v3-cipher", L=32)
mac_key   = HKDF-SHA256(master, salt=None, info=b"malgra-tunnel-v3-mac",    L=32)
```

The raw `secret_key` is never used directly as a key. `cipher_key` feeds the
payload cipher (§3); `mac_key` keys the message signature (§4).

## 3. Payload encryption

Payload encryption uses **Fernet** (AES-128-CBC + HMAC-SHA256, the standard
`cryptography` Fernet construction) with the key `base64url(cipher_key)`:

```
encrypted_data = Fernet(base64url(cipher_key)).encrypt(utf8(json(payload)))
```

Decryption MAY enforce a TTL (the receiver rejects Fernet tokens older than the
replay window, §5). When `encrypted` is true and `payload` is non-empty, `payload`
MUST be exactly `{"encrypted_data": "<fernet token>"}`. The `encrypted` flag MUST
agree with the presence of `encrypted_data` (a mismatch is rejected).

## 4. Message signature

The signature is `hex(HMAC-SHA256(mac_key, signing_input))` where the signing
input is the concatenation, in order, of:

```
signing_input = id ++ type ++ ts_str ++ canonical(payload)
```

- `id` — the message id string.
- `type` — the message type string value.
- `ts_str` — the timestamp rendered so integer seconds become `"<n>.0"`
  (e.g. `1700000000` → `"1700000000.0"`); non-integers use the shortest
  round-tripping decimal. This matches the Rust f64 serialization.
- `canonical(payload)` — JSON of the payload with **sorted keys** and compact
  separators (`","` and `":"`), matching serde_json's compact form.

Signatures are compared in constant time. Note the `encrypted` boolean is NOT
part of the signing input; receivers instead require it to agree with the
payload shape (§3).

**Reference vector:** `HMAC` with `mac_key` derived from
secret=`interop-secret-value-32-bytes-xx`, jwt=`jwt`, salt=`interop-salt`, over a
message `id="fixedid"`, `type="auth"`, `timestamp=1700000000.0`, `payload={"x":1}`
yields signature
`661c3041e7cc52690927113ca9bc39c08899613f94e7d770addecd349374f8ca`.

## 5. Replay & freshness

Receivers keep a window (default 300s). A message is accepted only if
`|now - timestamp| <= window` and its `id` has not been seen before within the
window; ids are recorded and pruned as they age. Encrypted payloads additionally
carry a Fernet TTL as defence in depth.

## 6. Session state machine

```
HANDSHAKE  -> mutual auth: client sends {client_id, protocol_version, nonce};
              server verifies major version, echoes client_nonce in a signed reply.
AUTH       -> client sends {api_key[, client_id]}; server constant-time compares,
              mints a session JWT (§7) with least-privilege scopes, returns {token}.
CAPABILITY_DISCOVERY -> client sends {token}; server returns advertised capabilities.
TOOL_INVOKE -> client sends {token, tool_name, parameters}; server checks scope,
              validates parameters against the capability schema, dispatches,
              returns {tool_name, result, status}.
HEARTBEAT  -> liveness.
ERROR      -> {request_id, error, timestamp}; a signed message like any other.
```

Version negotiation: the handshake compares the major component of
`protocol_version`. A version 3 node refuses a different major with an ERROR. A
handshake that asks for 4.0 follows §10.

## 7. Session tokens (JWT)

On AUTH the server mints a JWT bound to `iss="smcp"`, `aud="smcp"`, with `exp`
(1h) and `iat`. Two algorithms:

- **HS256** (default): signed and verified with the shared `jwt_secret`.
- **RS256** (recommended for multi-party): the server holds the private key and
  mints; clients verify with the public key and cannot forge. `exp`/`iat` are
  required; `iss`/`aud` are enforced.

Authorization scopes: `tool:<name>` authorizes a specific tool; `tool_invoke`
authorizes any tool; `discovery` authorizes capability discovery. Capabilities
with `auth_required=false` may be called without a token.

## 8. Transport

Messages are framed one-per-WebSocket-message (JSON text). TLS (`wss://`) is
required to non-loopback hosts unless an explicit insecure-transit opt-in is set
for a loopback target. Servers enforce a max message size and per-IP rate limits.

## 9. Interoperability notes

SMCP is a standalone secure agent protocol, not JSON-RPC/MCP on the wire. It
interoperates with MCP in both directions and both MCP eras (2026-07-28, and
2025-11-25 down to 2024-11-05): the ingress (`smcp_mcp_ingress.py`) serves SMCP
tools to MCP clients, and the bridge (`smcp_mcp_bridge.py`, `smcp_mcp_client.py`)
makes the tools of MCP servers SMCP tools; see docs/guide.md, "MCP Compatibility". To
implement a conformant peer, reproduce §2–§7 exactly and check against the
vectors in `tests/conformance_vectors.json`.

## 10. Version 4.0

Version 4.0 keeps the message types, the session state machine (§6) and the
session tokens (§7). It replaces the key schedule (§2), payload encryption (§3),
signatures (§4) and replay rules (§5). The Python reference is `smcp_v4.py`; the
vectors are in `tests/smcp_v4_vectors.json`. `LF` is one line feed; hex is
lowercase.

### 10.1 Keys

- Each party MAY have an **identity key**, Ed25519. A server that speaks 4.0 MUST
  have one. A client that has one proves it (§10.3).
- Each session makes one **X25519** key pair on each side, used for that
  handshake only and then dropped.
- A client MUST know the server's identity key before it sends anything but the
  hello (configured, or pinned on first use by an application that tells its
  user). A client that pins a server key MUST NOT speak version 3 with that
  server.

### 10.2 Handshake

The hello and its answer are unencrypted `handshake` envelopes with
`"encrypted": false` and `"signature": null`.

```
client -> {"protocol_version": "4.0", "versions": ["4.0", …], "client_id": "…",
           "nonce": "<16 bytes hex>", "eph": "<client X25519 public key, 32 bytes hex>"}
server -> {"protocol_version": "4.0", "node_id": "…", "server_key": "<Ed25519, 32 bytes hex>",
           "eph": "<server X25519 public key>", "nonce": "<16 bytes hex>",
           "client_nonce": "<the client's nonce>", "sig": "<Ed25519 signature, hex>",
           "request_id": "<id of the hello>"}
```

`client_id` and `node_id` are 1 to 128 printable ASCII characters without
spaces. Both sides compute

```
transcript = "smcp-4" LF client_id LF client_nonce LF client_eph LF versions joined by ","
             LF node_id LF server_nonce LF server_eph LF server_key
sig        = Ed25519(server identity key, "smcp-4 server" LF transcript)
shared     = X25519(own ephemeral private key, peer ephemeral public key)
salt       = SHA-256(transcript)
k_c2s      = HKDF-SHA256(ikm = shared, salt, info = "smcp-4 c2s", 32 bytes)
k_s2c      = HKDF-SHA256(ikm = shared, salt, info = "smcp-4 s2c", 32 bytes)
session_id = the first 32 hex characters of hex(salt)
```

The client MUST check that `client_nonce` is its own, that `server_key` is the
key it expects, and that `sig` verifies, before it sends anything else. Because
the offered versions are in the signed transcript, a version list changed in
transit makes the signature fail.

A server that does not speak 4.0 answers with an `error`. A version 3 server
does so too (it finds no valid signature on the hello). A client MAY then fall
back to version 3 only if it holds no pin for that server, is not configured for
4.0 only, and has not spoken 4.0 with that server before.

### 10.3 Messages

Every message after the handshake, in both directions, is

```json
{"id": "…", "type": "…", "timestamp": 1767225600.0, "seq": 0,
 "payload": {"ct": "<base64 of nonce (12 bytes) ‖ AES-256-GCM ciphertext>"},
 "encrypted": true, "signature": null}
```

with the key of its direction (`k_c2s` from the client, `k_s2c` from the server),
a fresh random nonce, the plaintext `canonical(payload)` (sorted keys, compact,
UTF-8), and the associated data

```
"smcp-4 " direction LF session_id LF id LF type LF timestamp LF seq
```

where `direction` is `c2s` or `s2c`, `timestamp` is whole seconds written as an
integer, and `seq` counts the sender's messages in the session from 0.

A receiver MUST refuse a message that is not encrypted, whose `seq` is not the
next one it expects, whose `timestamp` is not whole seconds or is more than 300
seconds from its clock, or that does not open. A server then answers with an
unencrypted `error` and closes the connection: a session that lost its place
cannot continue. There is no separate signature and no flag outside the
authenticated data.

A message therefore cannot be altered, replayed, reordered, dropped without
notice, reflected to its sender, or moved to another session.

### 10.4 The client's key

A client with an identity key adds two fields to the payload of its **first**
message (normally `auth`):

```
"client_key": "<Ed25519 public key, hex>",
"client_sig": Ed25519(client identity key, "smcp-4 client" LF transcript)
```

The server removes them before the message is handled. If it has keys registered
for `client_id`, the key MUST be one of them; if it requires client keys, a first
message without a valid proof is refused. A proof on a later message is refused.
On `auth`, the server uses the `client_id` of the handshake, not one in the
payload.

### 10.5 What version 4 gives

- No secret shared by all participants: holding one party's key lets you act as
  that party only.
- Keys per session from an exchange of keys made for it: a long-term key that
  leaks later does not open sessions recorded before (forward secrecy).
- The server is authenticated by its key, the client by its key when it has one
  and by its credential (`api_key` or token, §6) in any case, inside a session
  only that server can read.

Configuration in the reference: `security.identity_key_path`,
`security.server_public_keys` (client), `security.client_public_keys` and
`security.require_client_key` (server), `security.min_protocol = "4.0"` to turn
version 3 off.
