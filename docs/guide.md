# SMCP: complete guide

The complete reference. A short introduction is in the [README](../README.md).

## 🎬 Demo: Multi-Agent Business Intelligence in Action

![CrewAI + SMCP Demo](../crewai_demo.gif)

*CrewAI + SMCP orchestrating multiple AI agents to generate business-intelligence reports over
e-commerce, SaaS, and IoT data using local Ollama models, DuckDB, and secure multi-agent
coordination.*

## 🚀 What SMCP is

[MCP](https://modelcontextprotocol.io/) is a great way to give an AI model tools, but it's built for
a **local, trusted transport** (stdio on a single machine). **SMCP keeps MCP's tool model exactly
as-is and wraps it in a security + coordination layer**, so the same tools work *across machines* and
*between agents*:

- 🔒 **Authentication** — `api_key` → JWT sessions, with an optional asymmetric (RS256) mode so a
  server signs tokens that clients can verify but cannot forge
- 🔐 **Encryption** — authenticated per-message payload encryption; ECDH key exchange for
  forward-secret session keys
- 🛡️ **Fail-closed by design** — the server/client refuse to start with empty, weak, or
  publicly-known secrets; plaintext transport is refused to non-loopback hosts
- 🔁 **Replay protection** — signed messages carry a freshness window and are accepted only once
- 🤝 **Multi-agent (A2A)** — agent-to-agent discovery and orchestration, sequential or parallel
- 🪢 **Delegation chains** — a security context that only narrows as it passes from agent to agent:
  each hop signs a link that can shrink permissions, tools, hop budget, and lifetime, never grow them
- 🔌 **Connectors** — hardened DuckDB and filesystem integrations to build tools against
- ✅ **MCP-compatible** — the security layer is opt-in; standard MCP tools keep working

Pick the posture that fits — from a simple API key for local testing up to per-message encryption
with an audit trail (see [Security modes](#-security-modes) below).

> **Status:** SMCP's *core* — auth (API-key / JWT / RS256), per-message encryption,
> replay protection, per-tool authorization, TLS enforcement, fail-closed config, the connectors,
> and external-IdP OAuth2 — is security-hardened and covered by an automated test suite (`pixi run
> test`, 218 tests). The DuckDB connector fails closed at the engine level (host filesystem/network
> access is off unless opted in, and raw SQL is screened for file/network/extension access); the
> filesystem connector enforces its extension allowlist symmetrically on read/delete/list; and
> `SMCPConfig.load()` preserves every setting (TLS, JWT algorithm, and the full OAuth2/crypto/cluster
> blocks) rather than silently dropping them. The distributed / agent-to-agent layer talks between
> nodes over the authenticated SMCP WebSocket RPC (a 2-node socket round-trip is exercised by the
> test suite), with pluggable discovery (static / DNS-SRV / Consul / etcd). Federated auth supports an
> RS256 issuer — one node mints tokens with a private key, peers verify with the public key and cannot
> forge — plus audience/issuer-bound tokens, per-node asymmetric forwarding proofs (no shared secret
> can forge), optional forward-secret ECDH session keys, and delegation chains that carry a narrowed
> security context through a chain of agents. Capability shadowing is refused, tool
> invocation supports pluggable consent/output-filter hooks and a structured audit stream, and the
> handshake negotiates protocol version. The wire protocol is specified in
> [docs/SMCP_PROTOCOL.md](SMCP_PROTOCOL.md) with conformance vectors so third parties can build
> interoperable clients.
>
> SMCP is a standalone secure agent protocol (its own client, server, and A2A spec), not JSON-RPC/MCP
> on the wire; it interoperates with MCP **bidirectionally** through the bridge (outbound bridged MCP
> tools now inherit the full SMCP security pipeline — per-tool authz, consent, output-filter, audit,
> anti-shadowing namespacing) and the inbound ingress ([`smcp_mcp_ingress.py`](../smcp_mcp_ingress.py))
> which lets standard MCP clients call SMCP tools under the same gate. LLM-layer threats (prompt
> injection, tool poisoning) are handled via pluggable safety hooks; a ready-made
> [Malgra guardrail plugin](MALGRA_INTEGRATION.md) wires those hooks to the
> [Malgra](https://github.com/KellerKev/malgra) policy engine (span-provenance injection detection,
> tool-poisoning defense), and Malgra is a byte-for-byte-interoperable Rust SMCP peer.

See the [Roadmap](../ROADMAP.md) for what's deferred and current limitations.

## 📚 Documentation

### Protocol specs
- [**SMCP Wire Protocol**](SMCP_PROTOCOL.md) - Normative v3.0 spec (envelope, key schedule, signing, state machine) with conformance vectors
- [**SMCP A2A Spec**](SMCP_A2A_SPEC.md) - Agents, discovery, federated forwarding, proofs, session keys, results back to the sender (§9)

### Architecture & Design
- [**Architecture Overview**](ARCHITECTURE_OVERVIEW.md) - Complete system architecture, data flows, and design patterns
- [**Demo Architectures**](DEMO_ARCHITECTURES.md) - Detailed walkthroughs of each demo with step-by-step flows
- [**MCP vs SMCP Comparison**](MCP_SMCP_COMPARISON.md) - Comprehensive comparison between standard MCP and SMCP
- [**Use Cases**](USE_CASES.md) - Real-world applications and implementation scenarios

### Technical Guides
- [**AI SQL Generation Guide**](AI_SQL_GENERATION_GUIDE.md) - Using LLMs for SQL query generation
- [**Connector Development Guide**](CONNECTOR_DEVELOPMENT_GUIDE.md) - Building custom connectors
- [**CrewAI Integration**](CREWAI_SMCP_INTEGRATION.md) - Integrating CrewAI with SMCP

## ✨ Key Features

### 🔐 Security modes

Choose per deployment — the same tools, a stronger posture as you need it:

- **Simple** — API key authentication → JWT sessions (local/dev)
- **Basic** — JWT sessions; rely on TLS (`wss://`) for transport security
- **Encrypted** — ECDH key exchange + authenticated per-message payload encryption
- **Enterprise** — OAuth2 client-credentials against an external identity provider (JWKS or a
  pinned static public key), with full token verification

Regardless of mode, the security layer is **fail-closed**: `SMCPConfig.validate()` rejects empty,
too-short, placeholder, or publicly-known secrets, and both `SMCPServer` and `SMCPClient` refuse to
start if validation fails. `validate(role="client")` and `validate(role="server")` ask only for what
that role uses: a client never needs `jwt_secret` (only a server signs session tokens), an SMCP 4.0
client (pinned `server_public_keys` or `min_protocol = "4.0"`) needs no shared `secret_key` or
`kdf_salt`, and a server needs no `server_url`, nor a `jwt_secret` when it signs with RS256.
`SMCPServer` and `SMCPClient` check their own role; `validate()` without one checks everything.

### 🔑 Asymmetric tokens (RS256)

By default JWTs are signed with a shared secret (HS256) — fine within a single trust domain. For
multi-party deployments, set `jwt_algorithm="RS256"` with a server-held private key and a client
public key: the server mints tokens, clients verify them, and a client **cannot forge its own**.

**Federations should use RS256.** With a shared HS256 secret, any node that holds it can mint a token
for any identity. Under RS256, one **issuer** node holds the private key and mints client tokens
(`smcp_federated_auth.mint_client_jwt`); every other node holds only the public key and *verifies* —
a compromised verifier cannot forge identities. Generate a keypair with:

```bash
pixi run python tools/generate_jwt_keys.py generate -o ./jwt_keys
```

Configure the **federation** verification with its own settings — these are separate from the
transport JWT, so a verify-only node still runs an HS256 transport that mints its own session tokens:

```toml
[security]
# Federation client-token verification (every node): verify RS256-issued client tokens
federation_jwt_algorithm = "RS256"
federation_jwt_public_key_path = "./jwt_keys/jwt_public.pem"
# The transport JWT (jwt_algorithm) stays HS256 by default and mints session tokens.
```

The issuer node signs client tokens with `./jwt_keys/jwt_private.pem` via `mint_client_jwt` — it does
not need to expose that key through the transport config. (Setting the transport's own
`jwt_algorithm = "RS256"` is a separate choice and requires `jwt_private_key_path` on any node that
runs a server, since the server mints session tokens.)

Tokens are bound to the federation issuer/audience, forwarding proofs are bound to their target node,
and cross-node calls run over the authenticated SMCP WebSocket RPC.

**Delegation chains — a narrowed context through a chain of agents.** Every forwarded request carries
a signed delegation chain, one link per hop. Each link can only narrow what the next agent may do —
`permissions`, an optional `tools` allow-list, the remaining hop budget, and the lifetime — and the
receiver authorizes with that narrowed scope, not with the raw client token. A node delegates onward
from the context its request arrived with:

```python
# at the originating node: hand nodeB only storage tasks, for ten minutes
await node_a.forward_request(task, "nodeB", client_jwt,
                             scope={"permissions": ["task:storage"]}, ttl=600)

# at nodeB, inside _process_task_with_client_auth(task, ..., context=ctx):
await node_b.forward_request(sub_task, "nodeC", context=ctx,
                             scope={"permissions": ["task:storage"], "tools": ["read_file"]})
```

The client token bounds the chain with `max_delegation_depth` (default 3), optional `tools`, and
`origin_node` — the node the token is handed to, the only one allowed to start a chain
(`mint_client_jwt(..., origin_node="nodeA", max_delegation_depth=2, tools=[...])`). Set
`origin_node`: every hop receives the client token, and without it a dishonest intermediate could
restart from the token's full scope instead of extending the chain it was given. Links are signed
with each node's proof key, so with per-node keys every agent along the path is cryptographically
attributable, and a widened, re-ordered, truncated, re-rooted, expired, or looping chain is
rejected. Set `security.require_delegation_chain = true` to refuse requests from peers that forward
without one.
See [§6 of the A2A spec](SMCP_A2A_SPEC.md#6-delegation-chains-narrowed-security-context).

**Hardening a federation further:**

- **Per-node proof signing** — give each node its own keypair so no shared secret can forge a
  forwarding proof. Set `security.proof_signing_key_path` on each node and register peers'
  public keys via `add_peer(node_id, endpoint, proof_public_key_path=...)`. Generate per-node keys
  with `tools/generate_jwt_keys.py generate -o keys/<node> -n <node>`. Without keys, proofs fall back
  to the shared-secret HMAC.
- **Forward secrecy** — set `crypto.perfect_forward_secrecy = true` to run an ephemeral ECDH
  handshake per session (keys discarded after use), so compromising long-term secrets can't decrypt
  past traffic.
- **Node discovery** — set `cluster.discovery_method` to `static` (default), `dns` (SRV records),
  `consul`, or `etcd`, with backend details in `cluster.discovery_config`. `dns` needs the optional
  `dnspython` dependency; `consul`/`etcd` talk to their HTTP APIs directly.

### 🏢 External-IdP OAuth2 (enterprise mode)

Enterprise mode validates OAuth2 access tokens from an external identity provider. It **fails
closed**: `oauth2.audience`, `oauth2.issuer`, and a key source (`oauth2.jwks_url` **or**
`oauth2.local_public_key_path`) are required, tokens are verified with the algorithm pinned to
RS256 and `exp`/`iat`/`aud`/`iss` required, IdP calls are forced to HTTPS with certificate
verification (a CA bundle can be pinned via `oauth2.ca_cert_path`), and JWKS key rotation is handled
automatically. Covered by an end-to-end test suite that runs against a mock OIDC provider (token
endpoint + JWKS), including wrong-audience, wrong-issuer, expired, `alg=none`, HS/RS-confusion, and
key-rotation cases.

### 🤖 Agent-to-Agent (A2A) System

- Multi-agent task orchestration
- Dynamic agent discovery
- Parallel and sequential workflows
- Per-tool authorization (a token scope authorizes a specific tool, not everything)

### 🔌 Native Connectors

- **DuckDB**: high-performance analytical queries. Filesystem/network access is **off by default**,
  enforced at the DuckDB engine level (`enable_external_access`); raw SQL is screened for
  file/network/extension access, identifiers are validated, and sanctioned file loads are confined to
  a configured directory. Opt into raw file SQL explicitly with `allow_raw_file_sql`.
- **Filesystem**: secure local storage with symlink-safe path containment, an extension allowlist
  enforced on read/delete/list (not just write), and read/write size caps.
- **Extensible**: easy to add custom connectors.

### 🏗️ Technical Features

- Configuration via TOML/YAML/ENV with a strict priority order
- Logging and monitoring examples
- Connection cap, per-client rate limiting, and message-size limits enforced by the server

## 📦 Installation

### Prerequisites

- Python 3.11+
- [Pixi](https://pixi.sh) package manager
- [Ollama](https://ollama.ai) (for the AI features in the demos)
- Docker (only for the MindsDB integration examples)

### Quick Start

1. **Clone the repository**:
```bash
git clone https://github.com/KellerKev/smcp.git
cd smcp
```

2. **Install dependencies with pixi**:
```bash
# Install pixi if you don't have it
curl -fsSL https://pixi.sh/install.sh | bash

# Core environment (fast)
pixi install

# Optional: heavy integrations (CrewAI + MindsDB SDK)
pixi install -e integrations
```

3. **Set up Ollama and pull a small model for the demos**:
```bash
# Install Ollama, then:
ollama serve &

# The examples default to a small, fast model:
ollama pull llama3.2:1b
```
The example/test model is configurable — set `SMCP_DEMO_MODEL` to use a different one:
```bash
export SMCP_DEMO_MODEL="qwen2.5-coder:7b-instruct-q4_K_M"
```

4. **(Optional) MindsDB for the MCP-bridge / ML examples**:
```bash
docker run -d --name smcp-mindsdb -p 47334:47334 -p 47337:47337 mindsdb/mindsdb
# Wait until healthy, then verify:
curl http://localhost:47334/api/status
```

📚 **Full Setup Guide**: See [SETUP_GUIDE.md](../SETUP_GUIDE.md) for detailed instructions.

## 🧪 Testing

```bash
# Full pytest suite (security, connectors, and end-to-end server/client)
pixi run test

# Just the crypto interop vector
pixi run test-interop
```

The suite covers config validation, the removal of the old demo backdoor, replay/staleness
rejection, per-tool authorization, JWT issuer/audience/expiry, the RS256 verify-only client, TLS
enforcement, DuckDB injection/path-confinement, and filesystem traversal/size caps. The
external-IdP OAuth2 flow is exercised end-to-end against a mock OIDC provider. The
server/client end-to-end test stands up a real server and client on loopback (the Ollama-backed
test skips automatically if Ollama or the demo model isn't available).

## 🎯 Quick Demo

The example scripts generate strong, per-machine demo secrets automatically (cached in a
git-ignored `examples/.demo_secrets.json`) so a server and client interoperate under the hardened
validation without any secrets in the repo.

### 1. Server + client end to end

```bash
# Terminal 1
pixi run example-server

# Terminal 2
pixi run example-client
```
Exercises handshake → auth → capability discovery → tool invocation, plus a live Ollama call.

### 2. DuckDB analytics

```bash
pixi run python tools/generate_sample_data.py   # writes sample_data/
pixi run duckdb-example
```
Loads tens of thousands of rows, has the model generate SQL from a business question, executes it
via the SMCP DuckDB connector, and analyzes the results.

### 3. Complete system showcase

```bash
pixi run python examples/showcase_complete_system.py
```

### 4. Multi-agent report generation (CrewAI)

```bash
pixi run -e integrations crewai-report-demo
```
Runs Data Analyst → Business Analyst → Report Writer → Quality Reviewer agents against local Ollama
and writes an executive report to `./crewai_reports/`.

### 5. MindsDB integration (requires the MindsDB container above)

```bash
pixi run python examples/basic/basic_a2a_mcp_sample.py
pixi run python examples/mindsdb_integration_example.py
```

## 🏃 Running a server, and connecting a client

### Server

```bash
# Generate a config with fresh strong secrets, then start:
pixi run create-config
pixi run server
```

### Client (library)

```python
import secrets
from smcp_client import SMCPClient
from smcp_config import SMCPConfig

# Secrets are required and must match the server's (shared-secret modes).
# The server refuses to start, and the client refuses to connect, with weak/empty values.
config = SMCPConfig(
    mode="basic",
    server_url="ws://localhost:8765",
    api_key=secrets.token_urlsafe(32),
    secret_key=secrets.token_urlsafe(32),
    jwt_secret=secrets.token_urlsafe(32),
    kdf_salt=secrets.token_urlsafe(16),
)
config.security.allow_insecure_transit = True  # loopback only; use wss:// in production

client = SMCPClient(config)
await client.connect()

capabilities = client.list_capabilities()
result = await client.invoke_tool("calculator", operation="add", a=15, b=27)

await client.disconnect()
```

An SMCP 4.0 client needs only the API key and the server's public key:
`SMCPConfig(server_url=..., api_key=..., security=SecurityConfig(server_public_keys=[...]))`.
`security.identity_key_path` is made on first use, with its directory (owner only).

### Handlers that await (embedding the server)

Tool handlers are synchronous and run in a worker thread. An application whose handlers await
(a database, an async plugin) registers a coroutine for the message types it answers itself:

```python
from smcp_core import MessageType

async def handle(message, plain):
    # the library has checked the message already: signature, freshness, replay and decryption
    # (SMCP 3), or its SMCP 4.0 session opened it. plain=True: the session seals the answer.
    result = await my_tools.call(message.payload["tool_name"], message.payload.get("parameters", {}))
    return server.node.create_message(MessageType.TOOL_RESPONSE, {
        "tool_name": message.payload["tool_name"], "result": result, "status": "success",
        "request_id": message.id}, plain=plain)

server.node.set_async_dispatch(handle, types=[MessageType.TOOL_INVOKE])
```

It runs on the server's event loop; other types keep the synchronous handlers. The handshake is
never handed over. An exception in the handler is answered with an error, and logged.

## 📁 Project Structure

```
smcp/
├── smcp_*.py                 # Core SMCP modules
├── connectors/               # Native connector implementations
│   ├── smcp_duckdb_connector.py
│   └── smcp_filesystem_connector.py
├── examples/                 # Demo applications
│   ├── _demo_support.py      # Shared strong-secret helper for the demos
│   ├── basic/                # Basic (JWT) mode examples
│   ├── encrypted/            # Encrypted mode examples
│   └── *.py                  # Integration examples
├── tests/                    # Pytest suite (security, connectors, e2e)
├── tools/                    # Utility scripts (sample data, key generation)
├── docs/                     # Documentation
└── pixi.toml                 # Environments and tasks
```

## 🔧 Configuration

SMCP merges configuration from (highest priority first): CLI args → environment → config file →
defaults. Secrets are required; the app fails closed if they're missing or weak.

### Environment variables
```bash
export SCP_API_KEY="$(python -c 'import secrets;print(secrets.token_urlsafe(32))')"
export SCP_SECRET_KEY="$(python -c 'import secrets;print(secrets.token_urlsafe(32))')"
export SCP_JWT_SECRET="$(python -c 'import secrets;print(secrets.token_urlsafe(32))')"
export SCP_KDF_SALT="$(python -c 'import secrets;print(secrets.token_urlsafe(16))')"
export SCP_MODE="basic"
```
See [.env.example](../.env.example) for the full list. Share `SCP_SECRET_KEY` / `SCP_JWT_SECRET` /
`SCP_KDF_SALT` across nodes in a federation.

### TOML
```bash
pixi run create-config   # writes scp_config.toml with fresh strong secrets
```

## 🛡️ Security notes

1. **Secrets** — 32+ char random `secret_key`/`jwt_secret`, 16+ char `kdf_salt`; never commit them.
   `validate()` rejects empty/short/placeholder/known values.
2. **Transport** — set `security.tls_enabled=True` (with cert/key) and use `wss://`/`https://` in
   production. Plaintext is only permitted to loopback, and only when
   `security.allow_insecure_transit` is set.
3. **Tokens** — use `jwt_algorithm="RS256"` (server private key, client public key) when clients
   should not be able to mint their own tokens.
4. **Connectors** — keep DuckDB `enable_external_access=False` unless you need host file/network
   access, and set a `data_dir` to confine file operations.

## 🤝 MCP Compatibility

SMCP keeps MCP's tool model intact; the security layer is additive. Both directions speak both
eras of MCP:

| Era | Versions | How a peer starts |
|---|---|---|
| modern | `2026-07-28` | no handshake: every request carries `_meta["io.modelcontextprotocol/protocolVersion"]` and `clientCapabilities`; `server/discover` describes the server |
| legacy | `2025-11-25`, `2025-06-18`, `2025-03-26`, `2024-11-05` | `initialize` negotiates the version, then `notifications/initialized` |

**Inbound** ([`smcp_mcp_ingress.py`](../smcp_mcp_ingress.py)). `MCPIngress(node)` serves a node's
tools to MCP clients. Every `tools/call` goes through `SMCPNode.authorize_and_invoke`, the gate
native SMCP calls pass. The ingress serves modern and legacy requests side by side:

- A request with modern `_meta` is served statelessly. Results carry `resultType`, and lists carry
  `ttlMs` and `cacheScope`. Unknown versions get `-32022` with the supported list.
- `initialize` selects legacy semantics.

Transports:

- `handle_request(message, bearer)`: no transport.
- `handle_http(method, headers, body)`: Streamable HTTP. It checks the `MCP-Protocol-Version`,
  `Mcp-Method` and `Mcp-Name` headers against the body (`-32020` when they differ) and the `Origin`
  header (`allowed_origins`). It answers POST only, with no sessions and no server stream (GET and
  DELETE get 405), and notifications with 202.
- `serve_stdio(bearer=...)`.

`versions=` limits what is served, for example `MODERN_VERSIONS` for a modern-only server.

**Outbound** ([`smcp_mcp_bridge.py`](../smcp_mcp_bridge.py),
[`smcp_mcp_client.py`](../smcp_mcp_client.py)). A server registered with `protocol="mcp"` (Streamable
HTTP at `url`) or `protocol="mcp-stdio"` (`command`) is reached with `MCPClient`:

1. The client probes with `server/discover`.
2. If the server answers as a legacy server, the client falls back to `initialize`, as the
   specification recommends.

The server's tools become namespaced node capabilities (`mcp:<server_id>:<tool>`) with the tools'
own input schemas. They are therefore authorized, consented, filtered and audited like native
tools. The bridge refuses to send credentials over plaintext unless the target is loopback.

**Local MCP servers over stdio.** Most MCP servers run locally and speak MCP over stdio: the
client launches the server and exchanges JSON-RPC on its stdin and stdout. `create_stdio_config`
registers one (`protocol="mcp-stdio"`, or `"stdio"`):

```python
from smcp_mcp_bridge import MCPBridge, create_stdio_config

bridge = MCPBridge(node=node)
await bridge.register_server(create_stdio_config(
    "lakesh", ["lakesh", "mcp", "--read-only"],
    env={"LAKESH_CONFIG": "/path/to/config.toml"},
    tools=["query", "list_tables", "describe_table"],   # optional allowlist
))
# Each tool is now a node capability, e.g. "mcp:lakesh:query", gated like a native tool:
# a token needs the scope "tool:mcp:lakesh:query" to call it.
```

- **Namespaced, never shadowing.** A server cannot claim the name of a native SMCP tool. `tools`
  (for any standard MCP server, `capabilities`) is an allowlist: naming a tool the server does
  not offer fails the registration.
- **Arguments are checked against the tool's schema.** The node refuses keys a tool does not
  declare. A tool whose schema lists no properties, or allows more than it lists, is registered
  with `additionalProperties: true`, and its own server checks those keys.
- **Minimal environment.** The child gets only `HOME`, `PATH`, `USER` and the like, plus the
  `env` you pass, so the node's own secrets are not handed to a third-party process.
  `inherit_env=True` passes everything. `cwd` sets its working directory.
- **One child per server, for the bridge's lifetime.** A call that times out does not end the
  session. A server's requests that need no handler (`ping`, and the roots or sampling this
  client never offers) are answered at once, also between calls. Its stderr goes to the debug
  log. A server that dies is not restarted behind the client's back (that would skip the
  handshake): calls fail until the server is registered again. `bridge.close()` closes its
  stdin, then terminates it.
- **The hop is a local pipe.** Nothing crosses a network between the bridge and the server, so
  there is no transport to encrypt. SMCP's own encryption covers the leg from the client to the
  node.

**Asking the user (elicitation).** A host that can ask a user gives the bridge a handler:

```python
async def ask(params, server_info):
    # show params["message"], name server_info["name"] as the one asking, offer decline
    return {"action": "accept", "content": {"name": "octocat"}}   # or {"action": "decline"}

MCPServerConfig(..., protocol="mcp", elicit=ask, elicitation_modes=["form"])   # or MCPClient(t, elicit=ask)
```

The client then declares the `elicitation` capability (form mode by default; add `"url"` for URL
mode) and fulfils `elicitation/create` with the handler, which may be a plain function or a
coroutine:

- **Modern:** the server answers `input_required` (multi round-trip requests). The client asks
  the handler for every request in `inputRequests`. It then retries the original request under a
  new id, with `inputResponses` and the `requestState` returned unchanged. An `input_required`
  that carries only a `requestState` is retried as it is, with a short backoff. A retry carries
  only its own round's answers and state. After `max_input_rounds` (16) the call fails.
- **Legacy:** the server sends `elicitation/create` as a request while the call is open, as a
  line on stdio or as an event on the HTTP response stream. The handler's answer goes back on
  the same stdio stream, or is posted to the endpoint.

Without a handler the client declares no capabilities. A server that asks anyway, or asks for a
mode that was not declared, gets nothing, and the call fails with an `MCPError`. Roots and
sampling are deprecated in MCP 2026-07-28 and are not offered: a request for them fails the call
the same way. A legacy server's `ping` is always answered.

The `ws`, `http` and `sse` protocols keep the bridge's own method names for the MindsDB and
LangChain presets.

## 🤲 Contributing

Contributions are welcome. Please run `pixi run test` before opening a pull request.

## 📄 License

This project is licensed under the MIT License.

## 🙏 Acknowledgments

- Built on top of the [Model Context Protocol](https://github.com/modelcontextprotocol)
- Uses [Ollama](https://ollama.ai) for local AI models
- Integrates with [CrewAI](https://github.com/joaomdmoura/crewAI) for orchestration
- Database features powered by [DuckDB](https://duckdb.org)

## 🚦 Status

- ✅ **Core SMCP**: security-hardened and test-covered (218 tests)
- ✅ **Basic/Encrypted modes**: security-hardened, test-covered
- ✅ **A2A / distributed system**: real multi-node networking over the authenticated SMCP
  WebSocket RPC (handshake → auth → tool-invoke), with a 2-node socket test. Pluggable node
  discovery (`static` / `dns` / `consul` / `etcd`); Consul/etcd are unit-tested against mocked
  backends and wired to real services in a deployment
- ✅ **DuckDB / Filesystem connectors**: hardened, fail-closed by default, test-covered
- ✅ **CrewAI Integration**: working demo (in the `integrations` env)
- ✅ **MindsDB integration**: working demo (requires a MindsDB container)
- ✅ **Enterprise / OAuth2 mode**: external-IdP token validation, hardened and test-covered
  (JWKS + static-key), verified against a mock OIDC provider
- ✅ **Federated auth**: RS256 issuer/verify (an issuer mints with a private key, peers verify with
  the public key and cannot forge), audience/issuer-bound tokens, per-node asymmetric forwarding
  proofs (RSA-PSS; no shared secret can forge), and optional forward-secret ECDH session keys
  (`crypto.perfect_forward_secrecy`), test-covered. HS256 shared-secret remains available for a
  single trust domain
- ✅ **MCP interop (bidirectional, MCP 2026-07-28 and the legacy versions)**: outbound bridged MCP
  tools inherit the SMCP security pipeline (per-tool authz, consent, output-filter, audit,
  anti-shadowing namespacing), and standard MCP servers are reached with a dual-era client
  ([`smcp_mcp_client.py`](../smcp_mcp_client.py)); inbound
  [`smcp_mcp_ingress.py`](../smcp_mcp_ingress.py) lets standard MCP clients call SMCP tools under the
  same gate over Streamable HTTP or stdio, test-covered
- ✅ **Malgra guardrail plugin**: [`smcp_malgra_guard.py`](../smcp_malgra_guard.py) wires the
  consent/output-filter hooks to Malgra's policy engine for prompt-injection / tool-poisoning defense
  (with a local injection-regex fast path + fail-open/closed), test-covered. See
  [docs/MALGRA_INTEGRATION.md](MALGRA_INTEGRATION.md)
- ✅ **Delegation chains**: signed, hash-chained links narrow scope, tools, hop budget, and lifetime
  at every hop; receivers authorize with the narrowed scope (`tests/test_delegation.py`). The
  link/hash/permission-matching vectors are published under `delegation` in the federation
  conformance file for other implementations. Receivers that don't verify chains yet ignore them and
  apply the client token's scope, so mixed federations keep working
- ✅ **Cross-language interop**: the federation crypto (canonical proofs, HMAC/PS256 proofs, RS256
  tokens, ECDH, AES-GCM-AAD) is verified byte-for-byte against the Rust
  [Malgra](https://github.com/KellerKev/malgra) implementation via shared conformance vectors
  (`tests/federation_conformance_vectors.json`). The same vectors are reproduced by the Python
  ecosystem federation peers — [rixi](https://github.com/KellerKev/rixi) (full peer),
  [zettelkasten-memory](https://github.com/KellerKev/zettelkasten-memory) (receiver),
  [Wolfgang](https://github.com/KellerKev/wolfgang) (sender) — and
  [apkallu](https://github.com/KellerKev/apkallu-knowledge-agent) integrates this package's
  federation layer directly (`smcp_federated_auth` is packaged for dependents to import)

---

**Want to explore MCP security concepts?** Start with the [Quick Demo](#-quick-demo) above.
