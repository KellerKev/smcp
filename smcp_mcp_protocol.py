#!/usr/bin/env python3
"""What SMCP's MCP ingress (server role) and MCP client (bridge role) share about MCP itself.

MCP has two eras:

- **modern** (``2026-07-28`` and later): stateless. There is no ``initialize``. Every request
  carries its protocol version and the client's capabilities in ``params._meta``, every result
  names its ``resultType``, and the server answers ``server/discover``.
- **legacy** (``2025-11-25`` and earlier): an ``initialize`` handshake fixes the version for the
  connection (stdio) or session (HTTP).

A dual-era peer speaks both: a request that carries modern ``_meta`` is served statelessly, and
an ``initialize`` selects legacy semantics. See the MCP specification, "Versioning" and
"Streamable HTTP" (2026-07-28).
"""
import base64
from typing import Any, Dict, Optional, Tuple

MODERN_VERSIONS = ("2026-07-28",)
LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SUPPORTED_VERSIONS = MODERN_VERSIONS + LEGACY_VERSIONS
# A legacy HTTP request without an MCP-Protocol-Version header is taken to be this version.
LEGACY_DEFAULT_VERSION = "2025-03-26"

META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_CAPS = "io.modelcontextprotocol/clientCapabilities"
META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
META_LOG_LEVEL = "io.modelcontextprotocol/logLevel"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"

# JSON-RPC and MCP error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
TOOL_ERROR = -32000              # legacy range, implementation-defined: an SMCP refusal
HEADER_MISMATCH = -32020
MISSING_CLIENT_CAPABILITY = -32021
UNSUPPORTED_VERSION = -32022
# Codes a client recognises as a modern server answering (so it stays modern).
MODERN_ERROR_CODES = frozenset({HEADER_MISMATCH, MISSING_CLIENT_CAPABILITY, UNSUPPORTED_VERSION})

# Methods whose Streamable HTTP request carries an Mcp-Name header, and the param it repeats.
NAMED_METHODS = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}

# Multi round-trip requests (2026-07-28, "Multi Round-Trip Requests"): the only requests a
# server may answer with resultType "input_required", and the request it may ask for that this
# client can fulfil. Roots and sampling are deprecated in 2026-07-28; this client offers neither.
INPUT_REQUIRED_METHODS = frozenset({"tools/call", "prompts/get", "resources/read"})
ELICIT_METHOD = "elicitation/create"
ELICITATION_MODES = ("form", "url")
ELICIT_ACTIONS = ("accept", "decline", "cancel")


def is_modern_version(version: Any) -> bool:
    """True for a date-string version of 2026-07-28 or later (dates sort as strings)."""
    return isinstance(version, str) and len(version) == 10 and version >= MODERN_VERSIONS[-1]


def request_meta(params: Any) -> Dict[str, Any]:
    meta = params.get("_meta") if isinstance(params, dict) else None
    return meta if isinstance(meta, dict) else {}


def is_modern_request(message: Dict[str, Any]) -> bool:
    """A request (or notification) of the modern era: its _meta names a protocol version."""
    return META_VERSION in request_meta(message.get("params"))


def rpc_error(rid: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    out: Dict[str, Any] = {"jsonrpc": "2.0", "error": err}
    if rid is not None:
        out["id"] = rid
    return out


def rpc_result(rid: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _safe_header_ascii(value: str) -> bool:
    return (value == value.strip() and all(0x20 <= ord(c) <= 0x7E for c in value))


def encode_header_value(value: str) -> str:
    """A header value as Streamable HTTP sends it: plain when it is safe ASCII, else
    ``=?base64?<base64 of the UTF-8 bytes>?=``."""
    if _safe_header_ascii(value):
        return value
    return "=?base64?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="


def decode_header_value(value: str) -> str:
    """The value a header stands for (decodes the ``=?base64?…?=`` form). Raises ValueError."""
    if value.startswith("=?base64?") and value.endswith("?="):
        return base64.b64decode(value[len("=?base64?"):-2], validate=True).decode("utf-8")
    return value


def pick_version(offered, mine=SUPPORTED_VERSIONS, modern: Optional[bool] = None) -> Optional[str]:
    """The newest version in both lists (optionally only modern or only legacy ones)."""
    common = [v for v in mine if v in set(offered or ())]
    if modern is not None:
        common = [v for v in common if is_modern_version(v) == modern]
    return max(common) if common else None


def split_result(response: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """``(result, error)`` of a JSON-RPC response."""
    if not isinstance(response, dict):
        return None, {"code": INTERNAL_ERROR, "message": "not a JSON-RPC response"}
    if "error" in response:
        err = response["error"]
        return None, err if isinstance(err, dict) else {"code": INTERNAL_ERROR, "message": str(err)}
    result = response.get("result")
    return (result if isinstance(result, dict) else {}), None
