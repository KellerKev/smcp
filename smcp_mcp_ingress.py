#!/usr/bin/env python3
"""Inbound MCP -> SMCP ingress.

Exposes an ``SMCPNode``'s native tools to standard MCP clients. Every MCP-originated call is
funneled through ``SMCPNode.authorize_and_invoke``, the same enforcement point the native SMCP
transport uses. An MCP client's ``tools/call`` is therefore gated identically: per-tool
authorization, parameter validation, the consent gate, output filtering, and audit.

The ingress speaks both eras of MCP (see ``smcp_mcp_protocol``):

- **modern** (2026-07-28): stateless requests that carry their version and client capabilities
  in ``params._meta``; ``server/discover``, ``tools/list``, ``tools/call``; every result names
  its ``resultType``.
- **legacy** (2025-11-25, 2025-06-18, 2025-03-26, 2024-11-05): ``initialize`` (version
  negotiation), ``notifications/initialized``, ``ping``, ``tools/list``, ``tools/call``.

``handle_request`` is transport-agnostic: a parsed JSON-RPC message in, a JSON-RPC response
(or None for a notification) out. ``handle_http`` adds the Streamable HTTP rules (headers,
Origin, status codes); ``serve_stdio`` runs the stdio transport.
"""
import json
import logging
import sys
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Tuple

from smcp_mcp_protocol import (
    HEADER_MISMATCH, INVALID_PARAMS, INVALID_REQUEST, LEGACY_DEFAULT_VERSION, META_CLIENT_CAPS,
    META_SERVER_INFO, META_VERSION, METHOD_NOT_FOUND, MISSING_CLIENT_CAPABILITY, NAMED_METHODS,
    PARSE_ERROR, SUPPORTED_VERSIONS, TOOL_ERROR, UNSUPPORTED_VERSION, decode_header_value,
    is_modern_request, is_modern_version, request_meta, rpc_error, rpc_result,
)

logger = logging.getLogger("smcp_mcp_ingress")

# Kept for importers of the old names.
_METHOD_NOT_FOUND = METHOD_NOT_FOUND
_INVALID_REQUEST = INVALID_REQUEST
_TOOL_ERROR = TOOL_ERROR

# Modern errors that Streamable HTTP answers with a status of their own.
_HTTP_STATUS = {METHOD_NOT_FOUND: 404, INVALID_PARAMS: 400, INVALID_REQUEST: 400, PARSE_ERROR: 400,
                HEADER_MISMATCH: 400, MISSING_CLIENT_CAPABILITY: 400, UNSUPPORTED_VERSION: 400}


class MCPIngress:
    """Adapt inbound MCP JSON-RPC (both eras) to an SMCPNode, enforcing SMCP authorization."""

    def __init__(self, node: Any, token_resolver: Optional[Callable[[Optional[str]], Optional[str]]] = None,
                 *, server_name: str = "smcp", server_version: str = "4.0",
                 instructions: Optional[str] = None,
                 versions: Iterable[str] = SUPPORTED_VERSIONS,
                 list_ttl_ms: int = 60_000,
                 allowed_origins: Iterable[str] = ()):
        """``node`` is the SMCPNode whose tools are exposed. ``token_resolver`` maps the inbound
        MCP bearer token to an SMCP session token (which carries the authorization scopes); the
        default treats the bearer AS the SMCP session token. Return None to present an
        unauthenticated call (only tools with auth_required=False will run).

        ``versions`` are the MCP versions served (drop the legacy ones for a modern-only server).
        ``allowed_origins`` are the browser origins ``handle_http`` accepts; a request with any
        other ``Origin`` header is refused (403), one without the header is not affected."""
        self.node = node
        self.token_resolver = token_resolver or (lambda bearer: bearer)
        self.server_info = {"name": server_name, "version": server_version}
        self.instructions = instructions
        self.versions = tuple(sorted(set(versions), reverse=True))
        if not self.versions or any(v not in SUPPORTED_VERSIONS for v in self.versions):
            raise ValueError(f"versions must be a non-empty subset of {SUPPORTED_VERSIONS}")
        self.modern_versions = tuple(v for v in self.versions if is_modern_version(v))
        self.legacy_versions = tuple(v for v in self.versions if not is_modern_version(v))
        self.list_ttl_ms = int(list_ttl_ms)
        self.allowed_origins = frozenset(allowed_origins)

    # ------------------------------------------------------------------ dispatch
    def handle_request(self, request: Dict[str, Any], bearer: Optional[str] = None,
                       legacy_version: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Handle one JSON-RPC message; return the response object, or None for a notification.

        ``legacy_version`` is the version a legacy connection or session negotiated (on HTTP,
        its MCP-Protocol-Version header); it decides version-dependent result fields."""
        if not isinstance(request, dict):
            return rpc_error(None, INVALID_REQUEST, "Invalid JSON-RPC request")
        rid = request.get("id")
        method = request.get("method")
        if request.get("jsonrpc") != "2.0" or not isinstance(method, str) or not method:
            return rpc_error(rid, INVALID_REQUEST, "Invalid JSON-RPC request")
        notification = "id" not in request
        try:
            if is_modern_request(request):
                response = self._modern(request, bearer)
            else:
                response = self._legacy(request, bearer, legacy_version)
        except Exception:                      # never leak a traceback to the client
            logger.exception("MCP request %s failed", method)
            response = rpc_error(rid, -32603, "Internal error")
        return None if notification else response

    def _modern(self, request: Dict[str, Any], bearer: Optional[str]) -> Dict[str, Any]:
        rid, method = request.get("id"), request["method"]
        params = request.get("params") or {}
        meta = request_meta(params)
        version = meta.get(META_VERSION)
        if version not in self.modern_versions:
            return rpc_error(rid, UNSUPPORTED_VERSION, "Unsupported protocol version",
                             {"supported": list(self.versions), "requested": str(version)})
        if not isinstance(meta.get(META_CLIENT_CAPS), dict):
            return rpc_error(rid, INVALID_PARAMS,
                             f"params._meta must carry {META_CLIENT_CAPS} (an object)")

        if method == "server/discover":
            result = {"supportedVersions": list(self.versions),
                      "capabilities": {"tools": {"listChanged": False}},
                      "ttlMs": self.list_ttl_ms, "cacheScope": "public"}
            if self.instructions:
                result["instructions"] = self.instructions
            return rpc_result(rid, self._modern_result(result))
        if method == "tools/list":
            return rpc_result(rid, self._modern_result({
                "tools": self._list_tools(), "ttlMs": self.list_ttl_ms, "cacheScope": "private"}))
        if method == "tools/call":
            out = self._call_tool(rid, params, bearer, structured="any")
            return rpc_result(rid, self._modern_result(out["result"])) if "result" in out else out
        return rpc_error(rid, METHOD_NOT_FOUND, f"Method not found: {method}")

    def _modern_result(self, result: Dict[str, Any]) -> Dict[str, Any]:
        return {"resultType": "complete", **result,
                "_meta": {META_SERVER_INFO: dict(self.server_info)}}

    def _legacy(self, request: Dict[str, Any], bearer: Optional[str],
                version: Optional[str]) -> Optional[Dict[str, Any]]:
        rid, method = request.get("id"), request["method"]
        params = request.get("params") or {}
        if method == "initialize":
            return self._initialize(rid, params)
        if not self.legacy_versions:
            return rpc_error(rid, UNSUPPORTED_VERSION, "Unsupported protocol version",
                             {"supported": list(self.versions), "requested": str(version or "")})
        if method.startswith("notifications/"):
            return None                      # initialized, cancelled: nothing to answer
        if method == "ping":
            return rpc_result(rid, {})
        if method == "tools/list":
            return rpc_result(rid, {"tools": self._list_tools()})
        if method == "tools/call":
            structured = "object" if (version or LEGACY_DEFAULT_VERSION) >= "2025-06-18" else None
            return self._call_tool(rid, params, bearer, structured=structured)
        return rpc_error(rid, METHOD_NOT_FOUND, f"Method not found: {method}")

    def _initialize(self, rid: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        if not self.legacy_versions:
            # modern-only: name the versions it does serve
            return rpc_error(rid, UNSUPPORTED_VERSION, "This server does not support initialize",
                             {"supported": list(self.versions), "requested": str(requested)})
        # the requested version when served, else the newest legacy version served
        version = requested if requested in self.legacy_versions else self.legacy_versions[0]
        result = {"protocolVersion": version,
                  "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": dict(self.server_info)}
        if self.instructions:
            result["instructions"] = self.instructions
        return rpc_result(rid, result)

    # ------------------------------------------------------------------ tools
    def _call_tool(self, rid: Any, params: Any, bearer: Optional[str],
                   structured: Optional[str]) -> Dict[str, Any]:
        if not isinstance(params, dict):
            return rpc_error(rid, INVALID_PARAMS, "tools/call params must be an object")
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not name or not isinstance(name, str):
            return rpc_error(rid, INVALID_REQUEST, "tools/call requires 'name'")
        if not isinstance(arguments, dict):
            return rpc_error(rid, INVALID_PARAMS, "tools/call arguments must be an object")
        if name not in getattr(self.node, "capabilities", {}):
            return rpc_error(rid, INVALID_PARAMS, f"Unknown tool: {name}")
        try:
            token = self.token_resolver(bearer)
        except Exception:
            token = None
        ok, outcome = self.node.authorize_and_invoke(name, arguments, token)
        if not ok:
            # Surface the SMCP refusal as an error, as a native SMCP call gets one.
            return rpc_error(rid, TOOL_ERROR, str(outcome))
        result: Dict[str, Any] = {"content": [{"type": "text", "text": self._as_text(outcome)}],
                                  "isError": False}
        if structured == "any" and not isinstance(outcome, str):
            result["structuredContent"] = outcome
        elif structured == "object" and isinstance(outcome, dict):
            result["structuredContent"] = outcome
        return rpc_result(rid, result)

    def _list_tools(self):
        tools = []
        for name in sorted(getattr(self.node, "capabilities", {})):  # deterministic order
            cap = self.node.capabilities[name]
            params = dict(cap.parameters or {})
            required = params.pop("required", None) if isinstance(params.get("required"), list) else None
            open_ended = params.pop("additionalProperties", None) if isinstance(
                params.get("additionalProperties"), bool) else None
            schema: Dict[str, Any] = {"type": "object", "properties": params}
            if required:
                schema["required"] = required
            if open_ended:
                schema["additionalProperties"] = True
            tools.append({"name": name, "description": cap.description, "inputSchema": schema})
        return tools

    @staticmethod
    def _as_text(value: Any) -> str:
        if isinstance(value, str):
            return value
        try:
            return json.dumps(value)
        except (TypeError, ValueError):
            return str(value)

    # Kept for subclasses of the old ingress.
    @staticmethod
    def _ok(rid, result):
        return rpc_result(rid, result)

    @staticmethod
    def _error(rid, code, message):
        return rpc_error(rid, code, message)

    # ------------------------------------------------------------------ Streamable HTTP
    def handle_http(self, http_method: str, headers: Mapping[str, str], body: bytes
                    ) -> Tuple[int, Dict[str, str], bytes]:
        """One Streamable HTTP exchange at the MCP endpoint: ``(status, headers, body)``.

        POST only (GET and DELETE: 405; this server opens no server-to-client stream and keeps no
        session). Modern requests must repeat their version, method and name in the
        MCP-Protocol-Version, Mcp-Method and Mcp-Name headers (else 400, -32020). A legacy request
        is served under its MCP-Protocol-Version header (2025-03-26 when there is none). An
        accepted notification is answered 202 with no body. The bearer comes from Authorization."""
        h = {str(k).lower(): str(v) for k, v in headers.items()}
        origin = h.get("origin")
        if origin is not None and origin not in self.allowed_origins:
            return self._http(403, rpc_error(None, INVALID_REQUEST, "Origin not allowed"))
        if http_method.upper() != "POST":
            return 405, {"Allow": "POST"}, b""
        try:
            message = json.loads(body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else body)
        except (ValueError, UnicodeDecodeError):
            return self._http(400, rpc_error(None, PARSE_ERROR, "Parse error"))
        if not isinstance(message, dict) or "method" not in message:
            # a batch, or a response: neither is a request this endpoint takes
            return self._http(400, rpc_error(None, INVALID_REQUEST,
                                             "The body must be one JSON-RPC request or notification"))
        rid = message.get("id")
        auth = h.get("authorization", "")
        bearer = auth[7:].strip() if auth[:7].lower() == "bearer " else None
        header_version = h.get("mcp-protocol-version")

        if is_modern_request(message):
            problem = self._modern_headers(message, h)
            if problem:
                return self._http(400, rpc_error(rid, HEADER_MISMATCH, problem))
            response = self.handle_request(message, bearer)
            if response is None:
                return 202, {}, b""
            code = response.get("error", {}).get("code")
            return self._http(_HTTP_STATUS.get(code, 200), response)

        # legacy
        if header_version is not None and message.get("method") != "initialize" \
                and header_version not in self.legacy_versions:
            return self._http(400, rpc_error(rid, UNSUPPORTED_VERSION, "Unsupported protocol version",
                                             {"supported": list(self.versions),
                                              "requested": header_version}))
        response = self.handle_request(message, bearer, legacy_version=header_version)
        if response is None:
            return 202, {}, b""
        return self._http(200, response)

    @staticmethod
    def _modern_headers(message: Dict[str, Any], h: Dict[str, str]) -> Optional[str]:
        """What is wrong with a modern request's standard headers, or None."""
        params = message.get("params") or {}
        version = request_meta(params).get(META_VERSION)
        checks = [("MCP-Protocol-Version", "mcp-protocol-version", version),
                  ("Mcp-Method", "mcp-method", message.get("method"))]
        param = NAMED_METHODS.get(message.get("method"))
        if param:
            checks.append(("Mcp-Name", "mcp-name", params.get(param) if isinstance(params, dict) else None))
        for name, key, expected in checks:
            if key not in h:
                return f"Header mismatch: {name} header is missing"
            try:
                value = decode_header_value(h[key])
            except (ValueError, UnicodeDecodeError):
                return f"Header mismatch: {name} header value is not valid"
            if value != expected:
                return f"Header mismatch: {name} header value {value!r} does not match body value {expected!r}"
        return None

    @staticmethod
    def _http(status: int, payload: Dict[str, Any]) -> Tuple[int, Dict[str, str], bytes]:
        return status, {"Content-Type": "application/json"}, json.dumps(payload).encode("utf-8")

    # ------------------------------------------------------------------ stdio
    def serve_stdio(self, stdin=None, stdout=None, bearer: Optional[str] = None) -> None:
        """Run the stdio transport: one JSON-RPC message per line in, one response per line out.
        ``bearer`` is the credential every call of this process runs with (stdio has no
        headers). A legacy ``initialize`` fixes the version for the process."""
        stdin = stdin or sys.stdin
        stdout = stdout or sys.stdout
        legacy_version: Optional[str] = None
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                response = rpc_error(None, PARSE_ERROR, "Parse error")
            else:
                response = self.handle_request(message, bearer, legacy_version)
                if isinstance(message, dict) and message.get("method") == "initialize" \
                        and response and "result" in response:
                    legacy_version = response["result"].get("protocolVersion")
            if response is not None:
                stdout.write(json.dumps(response) + "\n")
                stdout.flush()
