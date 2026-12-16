<p align="center">
  <img src="assets/logo.svg" alt="SMCP — Secure Model Context Protocol" width="440">
</p>

<h1 align="center">SMCP — Secure Model Context Protocol</h1>

<p align="center">
  <b>Authenticated, encrypted and auditable tool calls for AI agents, across machines and between agents.</b>
</p>

<p align="center">
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11+-blue.svg" alt="Python 3.11+"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="License: MIT"></a>
  <a href="https://modelcontextprotocol.io/"><img src="https://img.shields.io/badge/MCP-compatible-6E56CF.svg" alt="MCP-compatible"></a>
</p>

## Why SMCP

AI agents increasingly act through tools that execute code and access production data. The
[Model Context Protocol](https://modelcontextprotocol.io/) (MCP) standardises how such tools are
described and invoked, but it was designed for a single, trusted machine.

Once a tool server is reachable over a network, or one agent delegates work to another, MCP alone
does not authenticate the caller, protect messages in transit, or limit what a delegated agent may
do.

SMCP provides these properties without changing MCP's tool model. Existing MCP tools continue to
work; the security layer is applied around them.

## How it works

```mermaid
sequenceDiagram
    participant A as Agent or MCP client
    participant S as SMCP server
    participant P as Peer agent
    A->>S: Handshake with a fresh nonce
    S-->>A: Signed reply that echoes the nonce
    A->>S: API key or identity-provider token
    S-->>A: Session token (JWT)
    A->>S: Tool call: encrypted, signed, single use
    S-->>A: Result: encrypted, signed
    S->>P: Federated forward with a signed delegation link
```

1. **Mutual authentication.** The client sends a fresh nonce; the server must return it in a signed
   reply, which defeats replayed and forged handshakes. In version 4 the server signs with its own
   identity key, the client can prove its own, and each session gets its own keys from an X25519
   exchange; version 3 uses one secret shared within a trust domain.
2. **Sessions.** An API key or a token from an external identity provider (OAuth2, JWKS) is
   exchanged for a session token, signed with a shared secret (HS256) or a private key (RS256).
3. **Protected messages.** Every message in both directions is encrypted and signed over its
   canonical payload, accepted only within a freshness window and only once.
4. **Delegation.** When work passes between agents, each hop signs a link chained to the original
   client token; permissions, tools, hop budget and lifetime can only narrow.

## Security properties

| Risk | Control |
|---|---|
| Unauthenticated calls to a tool server | API key or identity-provider token exchanged for a session JWT; RS256 tokens can be verified by clients but not forged |
| Interception or alteration in transit | Per-message encryption in both directions; in version 4, keys per session and per direction, each message bound to its session, place and header |
| One party impersonating another | Version 4: an identity key per party instead of a secret shared by all; clients pin the server's key, servers can register or require client keys |
| Replay of captured messages | Freshness window and single-use message identifiers; in version 4, sequence numbers |
| Insecure configuration | Refuses to start with empty, weak or publicly known secrets, or with plaintext transport to non-loopback hosts |
| Delegated agents exceeding their mandate | Signed delegation chains in which every permission can only narrow |

## Capabilities

| Area | What SMCP provides |
|---|---|
| **Security modes** | basic and encrypted modes, RS256 asymmetric tokens, enterprise mode with external identity providers |
| **Multi-agent (A2A)** | discovery (static, DNS, Consul, etcd), sequential and parallel orchestration, federated forwarding with delegation chains |
| **MCP interoperability** | MCP 2026-07-28 (stateless) and 2025-11-25 down to 2024-11-05 (`initialize`), in both directions: standard MCP clients call SMCP tools through the ingress (Streamable HTTP or stdio), and standard MCP servers become SMCP tools through the bridge (remote over Streamable HTTP, or local stdio servers it launches with a minimal environment), including servers that ask the user for input (elicitation, through a handler the host gives); both under the same security pipeline |
| **Connectors** | hardened DuckDB and filesystem connectors, fail-closed by default |
| **Integrations** | CrewAI and MindsDB examples |

## Quick start

Requires [pixi](https://pixi.sh).

```bash
git clone https://github.com/KellerKev/smcp.git && cd smcp
pixi install
pixi run create-config   # a configuration with fresh, strong secrets
pixi run server          # start the server
pixi run test            # the full test suite
```

A client connects with `SMCPClient` and invokes tools with `invoke_tool`; see the
[guide](docs/guide.md) for a complete example.

## Documentation

| Read | For |
|---|---|
| [Complete guide](docs/guide.md) | security modes, RS256 and enterprise setup, A2A, connectors, configuration, demos |
| [Protocol](docs/SMCP_PROTOCOL.md) | the wire protocol |
| [A2A and federation](docs/SMCP_A2A_SPEC.md) | agent-to-agent forwarding, delegation chains, and results back to the sender |
| [Architecture](docs/ARCHITECTURE_OVERVIEW.md) | components and how they fit together |
| [MCP and SMCP](docs/MCP_SMCP_COMPARISON.md) | what SMCP adds to MCP |
| [Connectors](docs/CONNECTOR_DEVELOPMENT_GUIDE.md) | building tools against the connector interface |
| [Use cases](docs/USE_CASES.md) | where SMCP fits |

## Status

The core protocol, security modes, delegation chains and connectors are hardened and covered by
the test suite, including end-to-end server and client tests on loopback. See the
[guide](docs/guide.md#-status) for the status of each component.

## Projects that work together

Five open projects, one job each: proof, a safe channel, the agent, memory, training. Each works on its own.

```mermaid
flowchart LR
    W["Wolfgang<br/>agent"] -- implements --> O["OAA<br/>proof formats"]
    W -- "tools over" --> S["SMCP<br/>secure channel"]
    W -- "remembers with" --> Z["Zettelkasten memory<br/>agent memory"]
    Z -- "served over" --> S
    R["Rixi<br/>AI and ML training"] -- "agents over" --> S
    O -- "spec 08 profiles" --> S
```

| Project | What it does | How it fits |
|---|---|---|
| [OAA](https://github.com/KellerKev/OAA) | Open specifications, test vectors and an offline verifier: evidence of what agents and gateways did | The formats the others implement; its spec 08 profiles SMCP |
| **SMCP** (this repository) | Authenticated, encrypted tool calls between agents, tools and other agents | The channel Wolfgang, Zettelkasten memory and Rixi speak |
| [Wolfgang](https://github.com/KellerKev/wolfgang) | A security- and privacy-first agent harness | OAA's reference agent; remembers with Zettelkasten memory |
| [Zettelkasten memory](https://github.com/KellerKev/zettelkasten-memory) | Private, linked long-term memory for agents | Wolfgang's graph memory; one memory server for many agents over SMCP |
| [Rixi](https://github.com/KellerKev/rixi) | An open platform for AI and ML training | Its agents work together over SMCP 4.0 |

## Contact and license

[MIT](LICENSE) © [Kevin Keller](https://kevinkeller.org). Contact: [kevinkeller.org/contact](https://kevinkeller.org/contact/).
