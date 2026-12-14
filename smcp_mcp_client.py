#!/usr/bin/env python3
"""A standard MCP client for SMCP's bridge, for both eras of MCP.

``MCPClient.connect`` finds out which era the server speaks, as the MCP specification
(2026-07-28, "Versioning") recommends for a dual-era client:

1. Probe with ``server/discover`` under the newest modern version. A ``DiscoverResult``, or a
   recognised modern error (such as -32022 with the versions the server supports), means the
   server is modern: every later request carries its version and this client's capabilities in
   ``params._meta``.
2. Anything else (another error, an HTTP error without a modern error body, a timeout) means
   legacy: ``initialize`` with the newest legacy version, then ``notifications/initialized``. The
   version the server answers with is used from then on (on HTTP, in MCP-Protocol-Version).

Transports: ``HTTPTransport`` (Streamable HTTP; JSON or a per-request SSE stream back) and
``StdioTransport`` (a child process, one JSON-RPC message per line). Both work from any event
loop, so a bridged tool can be called from the node's worker threads.

This client declares no client capabilities (no sampling, elicitation or roots). A modern
server that answers ``input_required`` (it needs one of those) gets an MCPError back to the
caller, as does a legacy server's request to the client.
"""
import asyncio
import itertools
import json
import logging
import queue
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from smcp_mcp_protocol import (
    INTERNAL_ERROR, LEGACY_VERSIONS, META_CLIENT_CAPS, META_CLIENT_INFO, META_VERSION,
    METHOD_NOT_FOUND, MODERN_ERROR_CODES, MODERN_VERSIONS, NAMED_METHODS, UNSUPPORTED_VERSION,
    encode_header_value, is_modern_version, pick_version, split_result,
)

logger = logging.getLogger("smcp_mcp_client")


class MCPError(Exception):
    """A JSON-RPC error from the server (or a result this client cannot use)."""

    def __init__(self, code: int, message: str, data: Any = None, status: Optional[int] = None):
        super().__init__(f"MCP error {code}: {message}")
        self.code, self.message, self.data, self.status = code, message, data, status


class TransportError(Exception):
    """The transport failed: no JSON-RPC answer at all (connection, HTTP status, timeout)."""

    def __init__(self, message: str, status: Optional[int] = None, timed_out: bool = False):
        super().__init__(message)
        self.status = status
        self.timed_out = timed_out


# --------------------------------------------------------------------------- transports
class HTTPTransport:
    """Streamable HTTP: one POST per message to one endpoint. A new aiohttp session per call, so
    the transport is not tied to one event loop."""

    def __init__(self, url: str, headers: Optional[Dict[str, str]] = None, timeout: float = 30.0,
                 allow_insecure: bool = False):
        from smcp_config import enforce_secure_url
        enforce_secure_url(url, allow_insecure=allow_insecure)
        self.url = url
        self.headers = dict(headers or {})
        self.timeout = timeout
        self.session_id: Optional[str] = None       # legacy sessions only

    async def send(self, message: Dict[str, Any], headers: Dict[str, str]) -> Optional[Dict[str, Any]]:
        import aiohttp

        h = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
             **self.headers, **headers}
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as s:
                async with s.post(self.url, data=json.dumps(message), headers=h) as resp:
                    sid = resp.headers.get("Mcp-Session-Id")
                    if sid:
                        self.session_id = sid
                    if resp.status == 202 or "id" not in message:
                        if resp.status >= 400:
                            raise TransportError(f"HTTP {resp.status}", resp.status)
                        return None
                    ctype = resp.headers.get("Content-Type", "")
                    if "text/event-stream" in ctype:
                        answer = await self._from_stream(resp, message.get("id"))
                    else:
                        raw = await resp.read()
                        try:
                            answer = json.loads(raw) if raw else None
                        except ValueError:
                            answer = None
                    if resp.status >= 400 and not (isinstance(answer, dict) and "error" in answer):
                        raise TransportError(f"HTTP {resp.status}", resp.status)
                    if answer is None:
                        raise TransportError(f"HTTP {resp.status} without a JSON-RPC answer", resp.status)
                    if isinstance(answer, dict) and "error" in answer:
                        answer = {**answer, "_http_status": resp.status}
                    return answer
        except asyncio.TimeoutError as e:
            raise TransportError("timed out", timed_out=True) from e
        except aiohttp.ClientError as e:
            raise TransportError(str(e)) from e

    @staticmethod
    async def _from_stream(resp, rid) -> Optional[Dict[str, Any]]:
        """The response to request ``rid`` from a per-request SSE stream (notifications such as
        progress on the way are skipped)."""
        data: List[str] = []
        async for raw in resp.content:
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
                continue
            if line == "" and data:
                try:
                    msg = json.loads("\n".join(data))
                except ValueError:
                    msg = None
                data = []
                if isinstance(msg, dict) and msg.get("id") == rid and ("result" in msg or "error" in msg):
                    return msg
        return None

    async def close(self) -> None:
        return None


class StdioTransport:
    """A child process speaking MCP over stdio. Blocking pipes run in a worker thread, so any
    event loop can use the transport."""

    def __init__(self, command: Sequence[str], env: Optional[Dict[str, str]] = None,
                 timeout: float = 30.0, cwd: Optional[str] = None):
        self.command = list(command)
        self.env = env
        self.cwd = cwd
        self.timeout = timeout
        self._proc: Optional[subprocess.Popen] = None
        self._lines: "queue.Queue" = queue.Queue()
        self._lock = threading.Lock()

    def _start(self) -> subprocess.Popen:
        if self._proc is None or self._proc.poll() is not None:
            self._proc = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL, env=self.env, cwd=self.cwd,
                                          text=True, encoding="utf-8", bufsize=1)
            self._lines = queue.Queue()
            threading.Thread(target=self._read, args=(self._proc, self._lines), daemon=True).start()
        return self._proc

    @staticmethod
    def _read(proc: subprocess.Popen, lines: "queue.Queue") -> None:
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)                            # the process ended

    def _exchange(self, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self._lock:
            proc = self._start()
            try:
                proc.stdin.write(json.dumps(message) + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as e:
                raise TransportError(f"server process closed: {e}") from e
            if "id" not in message:
                return None
            deadline = time.monotonic() + self.timeout
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TransportError("timed out", timed_out=True)
                try:
                    line = self._lines.get(timeout=left)
                except queue.Empty:
                    raise TransportError("timed out", timed_out=True) from None
                if line is None:
                    raise TransportError("server process ended")
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue                       # stray output; MCP says the server MUST NOT
                if not isinstance(msg, dict):
                    continue
                if msg.get("id") == message["id"] and ("result" in msg or "error" in msg):
                    return msg
                if "method" in msg and "id" in msg:
                    # a legacy server's request to the client: ping is answered, the rest refused
                    answer = ({"jsonrpc": "2.0", "id": msg["id"], "result": {}} if msg["method"] == "ping"
                              else {"jsonrpc": "2.0", "id": msg["id"], "error": {
                                  "code": METHOD_NOT_FOUND, "message": "not supported by this client"}})
                    proc.stdin.write(json.dumps(answer) + "\n")
                    proc.stdin.flush()

    async def send(self, message: Dict[str, Any], headers: Dict[str, str]) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self._exchange, message)

    async def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.stdin.close()
                proc.wait(timeout=2)
            except Exception:
                proc.kill()


# --------------------------------------------------------------------------- client
class MCPClient:
    """A dual-era MCP client: ``connect``, ``list_tools``, ``call_tool``."""

    def __init__(self, transport: Any, *, client_name: str = "smcp-bridge",
                 client_version: str = "4.0", modern_versions: Sequence[str] = MODERN_VERSIONS,
                 legacy_versions: Sequence[str] = LEGACY_VERSIONS):
        self.transport = transport
        self.client_info = {"name": client_name, "version": client_version}
        self.modern_versions = tuple(sorted(modern_versions, reverse=True))
        self.legacy_versions = tuple(sorted(legacy_versions, reverse=True))
        self.version: Optional[str] = None
        self.modern: Optional[bool] = None
        self.server_info: Dict[str, Any] = {}
        self.server_capabilities: Dict[str, Any] = {}
        self.instructions: Optional[str] = None
        self._ids = itertools.count(1)

    # ---- era detection
    async def connect(self) -> str:
        """Find the server's era and version; returns the version in use."""
        if self.modern_versions:
            version = self.modern_versions[0]
            for _ in range(2):
                try:
                    result = await self._request("server/discover", {}, version=version, modern=True)
                except MCPError as e:
                    if e.code == UNSUPPORTED_VERSION and isinstance(e.data, dict):
                        other = pick_version(e.data.get("supported"), self.modern_versions, modern=True)
                        if other and other != version:
                            version = other
                            continue
                        break                      # modern, but no modern version in common
                    if e.code in MODERN_ERROR_CODES:
                        raise                      # a modern server refusing this client
                    break                          # any other error: legacy
                except TransportError as e:
                    if e.status is None and not e.timed_out:
                        raise                      # unreachable: no point trying legacy
                    break                          # an HTTP error or no answer in time: legacy
                else:
                    chosen = pick_version(result.get("supportedVersions"), self.modern_versions, modern=True)
                    if chosen and chosen != version:
                        version = chosen
                    self.version, self.modern = version, True
                    self.server_capabilities = result.get("capabilities") or {}
                    self.instructions = result.get("instructions")
                    self.server_info = (result.get("_meta") or {}).get("io.modelcontextprotocol/serverInfo") or {}
                    return version
        if not self.legacy_versions:
            raise MCPError(UNSUPPORTED_VERSION, "the server speaks no MCP version this client does")
        return await self._initialize()

    async def _initialize(self) -> str:
        result = await self._request("initialize", {
            "protocolVersion": self.legacy_versions[0],
            "capabilities": {},
            "clientInfo": dict(self.client_info),
        }, modern=False)
        version = result.get("protocolVersion")
        if version not in self.legacy_versions:
            raise MCPError(UNSUPPORTED_VERSION, f"the server answered initialize with {version!r}",
                           {"supported": list(self.legacy_versions), "requested": str(version)})
        self.version, self.modern = version, False
        self.server_capabilities = result.get("capabilities") or {}
        self.server_info = result.get("serverInfo") or {}
        self.instructions = result.get("instructions")
        await self._notify("notifications/initialized", {})
        return version

    # ---- operations
    async def list_tools(self) -> List[Dict[str, Any]]:
        """All tools (follows nextCursor)."""
        tools: List[Dict[str, Any]] = []
        cursor = None
        for _ in range(1000):
            result = await self.request("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(t for t in result.get("tools") or [] if isinstance(t, dict) and t.get("name"))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    async def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """The CallToolResult (``content``, ``structuredContent``, ``isError``)."""
        return await self.request("tools/call", {"name": name, "arguments": arguments or {}})

    async def request(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if self.version is None:
            await self.connect()
        return await self._request(method, params, version=self.version, modern=bool(self.modern))

    async def close(self) -> None:
        await self.transport.close()

    # ---- wire
    async def _request(self, method: str, params: Dict[str, Any], *, version: Optional[str] = None,
                       modern: bool) -> Dict[str, Any]:
        message = {"jsonrpc": "2.0", "id": next(self._ids), "method": method,
                   "params": self._params(params, version, modern)}
        answer = await self.transport.send(message, self._headers(message, version, modern))
        result, error = split_result(answer)
        if error is not None:
            raise MCPError(int(error.get("code", INTERNAL_ERROR)), str(error.get("message", "")),
                           error.get("data"), (answer or {}).get("_http_status"))
        if modern:
            kind = result.get("resultType", "complete")   # an older server may leave it out
            if kind == "input_required":
                raise MCPError(INTERNAL_ERROR, "the server needs input this client cannot give "
                                               "(sampling, elicitation or roots)", result.get("inputRequests"))
            if kind != "complete":
                raise MCPError(INTERNAL_ERROR, f"unknown resultType {kind!r}")
        return result

    async def _notify(self, method: str, params: Dict[str, Any]) -> None:
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        try:
            await self.transport.send(message, self._headers(message, self.version, False))
        except TransportError as e:
            logger.debug("notification %s not delivered: %s", method, e)

    def _params(self, params: Dict[str, Any], version: Optional[str], modern: bool) -> Dict[str, Any]:
        if not modern:
            return dict(params)
        meta = dict(params.get("_meta") or {})
        meta.update({META_VERSION: version, META_CLIENT_CAPS: {}, META_CLIENT_INFO: dict(self.client_info)})
        return {**params, "_meta": meta}

    @staticmethod
    def _headers(message: Dict[str, Any], version: Optional[str], modern: bool) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        if modern:
            headers["MCP-Protocol-Version"] = str(version)
            headers["Mcp-Method"] = message["method"]
            param = NAMED_METHODS.get(message["method"])
            if param:
                headers["Mcp-Name"] = encode_header_value(str(message["params"].get(param, "")))
        elif version and message["method"] != "initialize":
            headers["MCP-Protocol-Version"] = version
        return headers


def tool_result_value(result: Dict[str, Any]) -> Any:
    """What a CallToolResult stands for: its structuredContent when there is one, else the text of
    its text blocks (parsed as JSON when it is JSON). Raises MCPError for ``isError``."""
    texts = [b.get("text", "") for b in result.get("content") or []
             if isinstance(b, dict) and b.get("type") == "text"]
    if result.get("isError"):
        raise MCPError(INTERNAL_ERROR, "\n".join(texts) or "tool error")
    if "structuredContent" in result:
        return result["structuredContent"]
    text = "\n".join(texts)
    try:
        return json.loads(text)
    except ValueError:
        return text
