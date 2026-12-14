# SMCP Agent-to-Agent (A2A) Spec

How SMCP nodes discover each other, delegate tasks, and forward client-authorized
requests across a federation. Builds on the wire protocol
([SMCP_PROTOCOL.md](SMCP_PROTOCOL.md)). References: `smcp_a2a.py`,
`smcp_distributed_a2a.py`, `smcp_distributed_transport.py`,
`smcp_federated_auth.py`, `smcp_discovery.py`.

## 1. Agents & capabilities

An agent is an SMCP node with an `AgentInfo` (id, name, specialties,
capabilities) and registered capability handlers. Capability names are unique
per node: registering a name that already exists is refused unless an explicit
override is requested (anti-shadowing). Capabilities are advertised via
`capability_discovery`.

## 2. Cross-node transport

Nodes talk over the authenticated SMCP WebSocket RPC — a node runs a receiving
server exposing the `distributed_task_execute` capability and calls peers with an
`SMCPClient` pool (`PeerConnectionPool`). Every cross-node RPC:

- is authenticated (the caller holds a session token for the capability),
- is encrypted + signed by the wire protocol,
- has a bounded timeout so a silent peer cannot wedge the caller.

### `distributed_task_execute`
Params: `{"task": {"task_id", "task_type", "task_data"}}`. The receiver
authorizes the **inner** `task_type` against an allowlist (default: the node's
application handlers, excluding control-plane capabilities such as
`cross_server_delegate`, `distributed_workflow`, `federated_forward`,
`federated_key_exchange`). A task_type outside the allowlist is refused — a
caller authorized only for `distributed_task_execute` cannot pivot to arbitrary
handlers.

## 3. Discovery

`discovery_method` selects a provider (`smcp_discovery.py`):

- `static` — the configured `cluster.nodes`.
- `dns` — SRV records for `discovery_config.service_name` (requires dnspython).
- `consul` — Consul health API (`/v1/health/service/<name>?passing=1`).
- `etcd` — etcd v3 range read over `discovery_config.etcd_prefix`; values are
  node JSON documents.

Discovery backends are security-sensitive: Consul/etcd fetches enforce TLS to
non-loopback hosts and a request timeout, malformed entries are skipped (never
crash discovery), and **discovery may add nodes but must not repoint a
statically-configured (trusted) node's host/port**. Routing prefers trusted
(static) nodes over discovered ones for a given capability, so a poisoned backend
cannot shadow a trusted provider.

## 4. Federated token forwarding

A node forwards a client's request to a peer while proving the client authorized
it. Message flow (`federated_forward` capability):

1. The forwarder builds a **forwarding proof** bound to `{client_jwt,
   forwarded_by, forwarded_to (the target node), task_hash, nonce, expires_at}`.
2. It signs the proof (see §5), encrypts the request under a session key (§7),
   and calls the target's `federated_forward` with `{encrypted_request, from_node}`.
3. The receiver derives/looks up the session key, decrypts, verifies the proof,
   checks `from_node == proof.forwarded_by`, validates the client JWT, checks the
   forwarder is trusted, verifies the **delegation chain** (§6), then executes
   within the chain's narrowed scope — not with the raw client token.

Client tokens carry the federation `iss`/`aud` binding and a `forwarding_allowed`
list; verification is algorithm-pinned. Multi-party federations SHOULD verify
client tokens with **RS256** (issuer holds the private key, peers hold the public
key) via `security.federation_jwt_*` — this is independent of the transport JWT,
so a verify-only node still mints its own session tokens.

## 5. Forwarding proofs

Two schemes, selected by the signer's configuration:

- **PS256 (per-node asymmetric, recommended):** the signer signs the canonical
  proof JSON with its own RSA private key (RSA-PSS, SHA-256); verifiers check
  against the signer's registered public key. No shared-secret holder can forge.
- **HS256 (shared-secret HMAC, demo/single-domain):** HMAC over the canonical
  proof JSON keyed by the federation's shared secret
  (`security.federation_hmac_secret`). It MUST NOT be the key a node signs its
  own transport session tokens with: every peer that checks an HMAC proof holds
  this secret, and could otherwise mint session tokens for any namespace of that
  node. (Nodes that set no federation secret fall back to `jwt_secret`, with a
  warning, for compatibility.)

Security rules (normative):
- The verifier MUST NOT let the message pick a weaker scheme: if the claimed
  `forwarded_by` has a registered public key, the proof MUST be PS256.
- A node configured with its own proof key MUST reject all HMAC proofs.
- `forwarded_to` MUST be non-empty and equal the receiver's node id (target
  binding; an empty target does not opt out).
- Each `nonce` is single-use within a bounded, size-capped, lock-guarded replay
  cache; `expires_at` bounds validity.

## 6. Delegation chains (narrowed security context)

A request that crosses several agents carries a **delegation chain**: one signed
link per hop. Each link can only narrow what the next agent may do, so an agent
three hops from the user holds at most what every agent before it chose to pass
on — never the full authority of the client token.

A link is signed by its delegator with the same key and scheme as its forwarding
proofs (§5, including algorithm pinning), over the canonical JSON of:

```json
{
  "typ": "smcp-delegation", "v": 1,
  "parent": "<hex SHA-256>",
  "delegator": "nodeB", "delegatee": "nodeC",
  "scope": {"permissions": ["task:storage"], "tools": ["read_file"]},
  "depth": 1,
  "issued_at": 1700000060.0, "expires_at": 1700003600.0
}
```

carried as `{"link": {...}, "signature": "<hex>", "sig_alg": "PS256"|"HS256"}`.
`parent` is SHA-256 of the client token for the first link, and SHA-256 of the
canonical previous *signed* link (signature included) after that. The request
payload carries the chain as `delegation_chain`, and the forwarding proof carries
`chain_tip` = the hash of its last link, so a chain cannot be swapped under a
valid proof. (`chain_tip` appears only when a chain is sent; a chain-less proof
keeps its canonical form.)

**Scope.** `permissions` (required) and `tools` (optional) are lists of names; a
trailing `*` is a prefix wildcard (`task:*` covers `task:storage`; `task:storage`
does not cover `task:*`). The root scope is the client token's `permissions` and
`tools` claims. A link's scope MUST be covered by its parent's; when the parent
lists `tools`, the link MUST restate a subset (absent `tools` means no restriction
at that level). Unknown scope keys MUST be rejected — a restriction a node cannot
enforce must not be silently dropped.

**Hop budget.** The client token's `max_delegation_depth` (default 3, capped at 8)
is the number of links a chain may have. Each link's `depth` MUST be at most its
parent's minus one (the first link's parent is the budget) and non-negative; a
context with `depth` 0 cannot be delegated further.

**Anchoring.** Every hop receives the client token (it travels in the forwarding
proof), so a node handed a narrowed scope could otherwise start a fresh chain from
the token's full scope. A client token SHOULD therefore name the node it is handed
to in an `origin_node` claim. When it does, only that node may start a chain, and
a request without a chain is accepted only from that node. Without `origin_node`,
narrowing binds honest hops but not a dishonest forwarder that holds the token.

Verification rules (normative), for every link in order:
- the signature is valid for `delegator` under §5's algorithm pinning — so with
  per-node keys every delegator's public key must be registered at the verifier;
- `parent` matches as above, and `delegator` equals the previous `delegatee`;
- `delegator` is allowed by the client token's `forwarding_allowed`, and when the
  token names an `origin_node`, the first link's `delegator` is that node;
- no node appears twice in the path;
- scope narrows, `depth` decreases, `expires_at` is no later than the parent's
  (the client token's `exp` for the first link) and has not passed, and
  `issued_at` is not more than 60 s in the future;
- the last link's `delegatee` is the receiving node and its `delegator` is the
  authenticated sender (`from_node`, which equals `proof.forwarded_by`).

The effective scope is the last link's scope. To delegate further, the receiving
node signs a new link from that context. A receiver MAY accept a request without
a chain (an older peer) and apply the client token's own scope — only from the
token's `origin_node` when it names one; `security.require_delegation_chain = true`
refuses such requests outright.

Conformance vectors for links, hashes, and permission matching are in
`tests/federation_conformance_vectors.json` under `delegation`.

## 7. Session keys

- **Forward-secret (recommended, `crypto.perfect_forward_secrecy=true`):** an
  ephemeral ECDH exchange (`federated_key_exchange`, P-256) per session; the key
  is HKDF-derived with a salt bound to the exchange transcript (both ephemeral
  public keys), and ephemeral private keys are discarded. Under PFS a
  `federated_forward` with no established ECDH session is refused (no silent
  fallback to a long-term key).
- **Shared-secret (default):** an HKDF key over `secret_key` bound to the sorted
  node pair; deterministic on both sides, but not forward-secret.

Session payloads use AES-256-GCM with a fresh random 96-bit nonce and the
`session_id` (node pair) bound as GCM AAD, so ciphertext cannot be lifted onto a
different session.

## 8. Trust model summary

Transport session tokens authenticate client↔server within a node. Federated
client tokens authenticate the end user's identity across the federation
(RS256 recommended). Forwarding proofs authenticate the forwarding node
(per-node RSA recommended). Delegation chains bound what each hop may do: scope,
hop budget, and lifetime only ever narrow along the chain. Result messages (§9)
come back signed by the worker and bound to one task and one reply ticket; they
carry no authority. Discovery establishes *reachability*, not trust —
static configuration is authoritative.

## 9. Results back to the sender

A forwarded task (§4) gets one answer: the acknowledgement of `federated_forward`. A task
that takes longer (an agent working on it, a long job) reports its progress and its
result with **result messages**: numbered, signed by the node the task was forwarded to,
and bound to that one task. Forwarding them back as a new request would visit the sender
again, a loop that §6 refuses, and it would need authority the worker does not have. A
result therefore carries **no authority**: no client token, no delegation link. Delivering
one never runs anything at the sender.

Terms: the *sender* forwarded the task; the *worker* received it.

### 9.1 The reply ticket

When it wants results, the sender adds a `reply` object to the request payload (next to
`task` and `delegation_chain`):

```json
{"typ": "smcp-reply", "v": 1,
 "ticket": "<64 lowercase hex: 32 random bytes>",
 "to": "nodeA",
 "accept_until": 1700086400.0,
 "modes": ["pull", "push"]}
```

and the forwarding proof carries `reply_tip` = SHA-256 (hex) of the canonical JSON of
`reply`. Like `chain_tip`, `reply_tip` appears only when a `reply` is sent, so proofs
without one keep their canonical form, and an older receiver still verifies the proof.

- `to` is the sender's node id and MUST equal `proof.forwarded_by`.
- `accept_until` is chosen by the sender: the latest time a result is useful, in the
  future and at most 30 days ahead. It need not stay within the client token's `exp`:
  a result carries no authority.
- `modes` lists how the sender accepts results. It MUST contain `pull`, and MAY contain
  `push`.

The worker MUST refuse the request when `reply` and `reply_tip` do not match, when one
is present without the other, when `to` is not the sender, or when `reply` has unknown
fields. A receiver that does not implement §9 ignores `reply`. A sender knows from
capability discovery (`federated_result_poll` is listed) whether to expect results. The
acknowledgement of a request whose ticket was accepted carries
`"reply": {"ticket": "...", "accepted": true}`.

### 9.2 The result message

```json
{"typ": "smcp-result", "v": 1,
 "ticket": "<the ticket>",
 "task_hash": "<the task_hash of the forwarding proof>",
 "from": "nodeB", "to": "nodeA",
 "seq": 1,
 "status": "accepted" | "running" | "done" | "failed" | "rejected" | "cancelled" | "expired",
 "final": false,
 "result": <any JSON or null>,
 "note": "<string or null>",
 "issued_at": 1700000050.0}
```

carried as `{"result": {...}, "signature": "<hex>", "sig_alg": "PS256" | "HS256"}`. It is
signed by `from` over its canonical JSON, with the same key, scheme and algorithm
pinning as `from`'s forwarding proofs (§5). The messages of one ticket are numbered 1,
2, 3, … without gaps. `final` is true for `done`, `failed`, `rejected`, `cancelled` and
`expired`, and nothing follows a final message. A message is at most 64 KiB of
canonical JSON.

### 9.3 Verification at the sender (normative)

For each result message, in order:

- the ticket is one this node issued and still remembers;
- `to` is this node; `from` is the node the ticket's task was forwarded to and, for a
  push, the authenticated caller (`from_node`);
- `task_hash` is the one the task was forwarded with;
- `issued_at` is no later than the ticket's `accept_until`, and not more than 60 s in
  the future;
- the signature is valid for `from` under §5's pinning;
- `seq` is exactly one more than the last accepted for this ticket. A lower one is a
  duplicate and is dropped without error; a higher one is a gap (ask again from the
  last accepted); anything after a final message is refused.

A result message is never executed, and never treated as a request or a delegation. It
is handed to whatever started the task (an agent's inbox, a waiting call, a callback).

### 9.4 Delivery

**`federated_result_poll`** (at the worker; the sender calls it). Params
`{"from_node", "encrypted_request"}` under the §7 session with the sender (a fresh
`federated_key_exchange` when there is none); decrypted:
`{"ticket": "...", "after": <n>, "wait": <seconds>}`. Only the node named in the ticket's
`to` may poll it. The answer, encrypted under the same session, is
`{"results": [<signed result>, ...], "more": false}`: the results after `after`, as soon as
there is one, or when `wait` (at most 25 s) is up. Polling with `after: n` acknowledges
1…n, and the worker may forget them. This is the direction the task already took, so it
works when only the sender can open connections.

**`federated_result`** (at the sender; the worker calls it, when `push` is in `modes` and
the worker can reach the sender). Decrypted params: `{"results": [<signed result>, ...]}`;
answer: `{"accepted": <highest seq accepted, or null>}`, which acknowledges up to it.

### 9.5 Several hops

When A forwards to B and B delegates part of the task to C, B issues its own ticket to
C. C's results come to B; B decides what of them goes into its own results for A's
ticket, signed by B. A never sees a message from C and needs no key of C: each hop
answers to the one before it, as in §6.

### 9.6 Limits

A worker keeps at most 100 unacknowledged messages per ticket (dropping the oldest
non-final ones), and forgets a ticket at `accept_until` or once its final message is
acknowledged. A sender caps how many tickets it has open.

Reference: `new_reply`, `reply_tip`, `result_message`, `ResultInbox` (sender),
`ResultOutbox` (worker), and `FederatedSCPNode.forward_request(..., reply=True)`,
`poll_results`, `post_result`, `push_results` in `smcp_federated_auth.py`.
Conformance vectors (reply tip, a proof with it, result messages, and cases a sender
must refuse) are in `tests/federation_conformance_vectors.json` under `result`.
