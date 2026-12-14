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

Asking the user (elicitation). A client made with ``elicit=handler`` declares the
``elicitation`` capability (``elicitation_modes``, form by default) and fulfils the server's
``elicitation/create`` requests with the handler: ``handler(params, server_info)``, plain or
async, returns an ElicitResult (``{"action": "accept", "content": {...}}``, or ``decline`` /
``cancel``). The host decides how to ask; the MCP specification requires it to show which server
asks, and to let the user decline. In the modern era a server asks by answering
``input_required`` (multi round-trip requests): the client gathers the answers and retries the
original request with ``inputResponses`` and the server's ``requestState`` returned unchanged.
An ``input_required`` with only a ``requestState`` is retried as it is (with a short backoff).
In the legacy era the server sends ``elicitation/create`` as a request on the open request (a
line on stdio, an event on the HTTP response stream), and the handler's answer goes back to it.

Roots and sampling are deprecated in 2026-07-28, and this client offers neither. Without a
handler it declares no client capabilities; a server that asks for anything it did not declare
gets nothing, and the caller an MCPError.
"""
import asyncio
import inspect
import itertools
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple, Union

from smcp_mcp_protocol import (
    ELICIT_ACTIONS, ELICIT_METHOD, ELICITATION_MODES, INPUT_REQUIRED_METHODS, INTERNAL_ERROR,
    INVALID_PARAMS, LEGACY_VERSIONS, META_CLIENT_CAPS, META_CLIENT_INFO, META_VERSION,
    METHOD_NOT_FOUND, MISSING_CLIENT_CAPABILITY, MODERN_ERROR_CODES, MODERN_VERSIONS,
    NAMED_METHODS, UNSUPPORTED_VERSION, encode_header_value, is_modern_version, pick_version,
    rpc_error, rpc_result, split_result,
)

# handler(params, server_info) -> ElicitResult, plain or async
ElicitHandler = Callable[[Dict[str, Any], Dict[str, Any]], Union[Dict[str, Any], Awaitable[Dict[str, Any]]]]
# what a transport calls with a legacy server's request to the client; returns the answer
ServerRequestHandler = Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]


# What a stdio server inherits by default: the variables the official MCP Python SDK passes.
_DEFAULT_ENV_POSIX = ("HOME", "LOGNAME", "PATH", "SHELL", "TERM", "USER")
_DEFAULT_ENV_WINDOWS = ("APPDATA", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "PATH", "PATHEXT",
                        "PROCESSOR_ARCHITECTURE", "SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "USERNAME",
                        "USERPROFILE")


def default_environment() -> Dict[str, str]:
    """The minimal environment a stdio server gets, so the node's own secrets are not handed to
    a third-party process. A value starting with "()" is a shell function and is left out."""
    names = _DEFAULT_ENV_WINDOWS if sys.platform == "win32" else _DEFAULT_ENV_POSIX
    return {n: v for n in names if (v := os.environ.get(n)) is not None and not v.startswith("()")}


def _default_answer(msg: Dict[str, Any]) -> Dict[str, Any]:
    """A legacy server's request to a client that has nothing to offer: ping is answered, the
    rest refused."""
    if msg.get("method") == "ping":
        return rpc_result(msg.get("id"), {})
    return rpc_error(msg.get("id"), METHOD_NOT_FOUND, "not supported by this client")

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
        self.on_server_request: Optional[ServerRequestHandler] = None   # set by MCPClient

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
                        answer = await self._from_stream(resp, message.get("id"),
                                                         lambda msg: self._answer(s, h, msg))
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
    async def _from_stream(resp, rid, answer_request=None) -> Optional[Dict[str, Any]]:
        """The response to request ``rid`` from a per-request SSE stream. Notifications on the
        way (such as progress) are skipped; a legacy server's request to the client is handed to
        ``answer_request``."""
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
                if not isinstance(msg, dict):
                    continue
                if msg.get("id") == rid and ("result" in msg or "error" in msg):
                    return msg
                if "method" in msg and "id" in msg and answer_request is not None:
                    await answer_request(msg)
        return None

    async def _answer(self, session, headers: Dict[str, str], msg: Dict[str, Any]) -> None:
        """Answer a legacy server's request with a POST of the response (Streamable HTTP)."""
        answer = await self.on_server_request(msg) if self.on_server_request else _default_answer(msg)
        h = {k: v for k, v in headers.items() if k not in ("Mcp-Method", "Mcp-Name")}
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        async with session.post(self.url, data=json.dumps(answer), headers=h) as resp:
            if resp.status >= 400:
                logger.warning("the server refused our answer to %s: HTTP %s", msg.get("method"), resp.status)

    async def close(self) -> None:
        return None


class StdioTransport:
    """A child process speaking MCP over stdio, started on first use and kept for the
    transport's lifetime. Blocking pipes run in a worker thread, so any event loop can use the
    transport (the bridge calls each tool from a fresh ``asyncio.run``).

    The child gets a minimal environment (``default_environment``) plus ``env``; with
    ``inherit_env`` it gets this process's whole environment instead. Its stderr is logged at
    debug level (it must be read, or a chatty server blocks once the pipe fills). A server that
    dies is not started again behind the client's back, which would skip the handshake: every
    later request fails at once, until ``close()``.

    The hop is a pipe to a child on the same machine: nothing crosses a network, so there is no
    transport to encrypt and no bearer token to send. Authorization, consent, output filtering
    and audit happen on the SMCP side before a call reaches the pipe."""

    def __init__(self, command: Sequence[str], env: Optional[Dict[str, str]] = None,
                 timeout: float = 30.0, cwd: Optional[str] = None, *, inherit_env: bool = False,
                 name: Optional[str] = None):
        if not command:
            raise ValueError("a stdio MCP server needs a command to run")
        self.command = list(command)
        self.env = dict(env or {})
        self.inherit_env = inherit_env
        self.cwd = cwd
        self.timeout = timeout
        self.name = name or self.command[0]
        self._proc: Optional[subprocess.Popen] = None
        self._lines: "queue.Queue" = queue.Queue()
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()          # the exchange and the reader both write
        self._ended: Optional[str] = None           # why the started server is gone
        self.on_server_request: Optional[ServerRequestHandler] = None   # set by MCPClient

    @property
    def closed(self) -> bool:
        return self._ended is not None

    def _start(self) -> subprocess.Popen:
        if self._ended is not None:
            raise TransportError(f"{self.name} is not running ({self._ended})")
        if self._proc is None:
            child_env = dict(os.environ) if self.inherit_env else default_environment()
            child_env.update(self.env)
            try:
                self._proc = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                              stderr=subprocess.PIPE, env=child_env, cwd=self.cwd,
                                              text=True, encoding="utf-8", bufsize=1)
            except OSError as e:
                raise TransportError(f"cannot start {self.name}: {e}") from None
            self._lines = queue.Queue()
            threading.Thread(target=self._read, args=(self._proc, self._lines), daemon=True,
                             name=f"mcp-stdio-out:{self.name}").start()
            threading.Thread(target=self._drain, args=(self._proc, self.name), daemon=True,
                             name=f"mcp-stdio-err:{self.name}").start()
        return self._proc

    def _read(self, proc: subprocess.Popen, lines: "queue.Queue") -> None:
        """Hand the server's lines to the exchange. A request the server makes that needs no
        handler (ping, and what this client never offers) is answered at once, also between
        calls; elicitation waits for the open call, whose loop runs the handler."""
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                msg = None
            if (isinstance(msg, dict) and "method" in msg and "id" in msg
                    and not (msg["method"] == ELICIT_METHOD and self.on_server_request is not None)):
                try:
                    self._write(proc, _default_answer(msg))
                except (OSError, ValueError):
                    pass
                continue
            lines.put(line)
        lines.put(None)                            # the process ended

    def _write(self, proc: subprocess.Popen, message: Dict[str, Any]) -> None:
        with self._write_lock:
            proc.stdin.write(json.dumps(message) + "\n")
            proc.stdin.flush()

    @staticmethod
    def _drain(proc: subprocess.Popen, name: str) -> None:
        for line in proc.stderr:
            logger.debug("%s stderr: %s", name, line.rstrip())

    def _exchange(self, message: Dict[str, Any],
                  loop: Optional[asyncio.AbstractEventLoop] = None) -> Optional[Dict[str, Any]]:
        with self._lock:
            proc = self._start()
            try:
                self._write(proc, message)
            except (BrokenPipeError, OSError, ValueError) as e:
                self._ended = f"write failed: {e}"
                raise TransportError(f"{self.name} is not running ({self._ended})") from None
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
                    try:
                        code = proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        code = None                # stdout closed, process still there
                    self._ended = "closed its stdout" if code is None else f"exited with code {code}"
                    raise TransportError(f"{self.name} {self._ended} during {message.get('method')}")
                try:
                    msg = json.loads(line)
                except ValueError:                 # stray output; MCP says the server MUST NOT
                    if line.strip():
                        logger.warning("%s wrote non-JSON to stdout: %.200s", self.name, line.strip())
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("id") == message["id"] and ("result" in msg or "error" in msg):
                    return msg
                if "method" in msg and "id" in msg:
                    # a legacy server's request to the client, answered on the caller's loop
                    if self.on_server_request is not None and loop is not None:
                        answer = asyncio.run_coroutine_threadsafe(self.on_server_request(msg), loop).result()
                        deadline = time.monotonic() + self.timeout   # the user's time is not the server's
                    else:
                        answer = _default_answer(msg)
                    self._write(proc, answer)

    async def send(self, message: Dict[str, Any], headers: Dict[str, str]) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self._exchange, message, asyncio.get_running_loop())

    async def close(self) -> None:
        """Close the server's stdin (the specification's stdio shutdown), then terminate it,
        then kill it if it ignores both. The transport may be used again afterwards: it starts
        a new process."""
        proc, self._proc, self._ended = self._proc, None, None
        if proc is None:
            return
        await asyncio.to_thread(self._stop, proc)

    @staticmethod
    def _stop(proc: subprocess.Popen, grace: float = 2.0) -> None:
        try:
            proc.stdin.close()
        except Exception:
            pass
        for stop in (None, proc.terminate, proc.kill):
            try:
                if stop is not None:
                    stop()
                proc.wait(timeout=grace)
                return
            except subprocess.TimeoutExpired:
                continue
            except Exception:
                return


# --------------------------------------------------------------------------- client
class MCPClient:
    """A dual-era MCP client: ``connect``, ``list_tools``, ``call_tool``."""

    def __init__(self, transport: Any, *, client_name: str = "smcp-bridge",
                 client_version: str = "4.0", modern_versions: Sequence[str] = MODERN_VERSIONS,
                 legacy_versions: Sequence[str] = LEGACY_VERSIONS,
                 elicit: Optional[ElicitHandler] = None,
                 elicitation_modes: Sequence[str] = ("form",), max_input_rounds: int = 16):
        modes = tuple(dict.fromkeys(elicitation_modes or ()))
        if elicit is not None and (not modes or any(m not in ELICITATION_MODES for m in modes)):
            raise ValueError(f"elicitation_modes must be some of {ELICITATION_MODES}, got {modes!r}")
        if max_input_rounds < 1:
            raise ValueError("max_input_rounds must be at least 1")
        self.elicit = elicit
        self.elicitation_modes = modes if elicit is not None else ()
        self.max_input_rounds = max_input_rounds
        self.transport = transport
        if hasattr(transport, "on_server_request"):
            transport.on_server_request = self._answer_server_request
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
            "capabilities": self.capabilities(),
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
        cursor, seen = None, set()
        for _ in range(1000):
            result = await self.request("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(t for t in result.get("tools") or [] if isinstance(t, dict) and t.get("name"))
            cursor = result.get("nextCursor")
            if not cursor or cursor in seen:         # a repeated cursor would loop forever
                break
            seen.add(cursor)
        return tools

    async def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """The CallToolResult (``content``, ``structuredContent``, ``isError``)."""
        return await self.request("tools/call", {"name": name, "arguments": arguments or {}})

    async def request(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        """One request, to its final result: in the modern era an ``input_required`` answer is
        fulfilled and the request retried (multi round-trip requests), at most
        ``max_input_rounds`` times."""
        if self.version is None:
            await self.connect()
        if not self.modern:
            return await self._request(method, params, version=self.version, modern=False)
        original = {k: v for k, v in params.items() if k not in ("inputResponses", "requestState")}
        attempt, waits = dict(original), 0
        for _ in range(self.max_input_rounds):
            result = await self._request(method, attempt, version=self.version, modern=True)
            if result.get("resultType", "complete") == "complete":   # an older server may leave it out
                return result
            asked, state = result.get("inputRequests"), result.get("requestState")
            if asked is not None and not isinstance(asked, dict):
                raise MCPError(INTERNAL_ERROR, "inputRequests is not an object")
            if state is not None and not isinstance(state, str):
                raise MCPError(INTERNAL_ERROR, "requestState is not a string")
            if not asked and state is None:
                raise MCPError(INTERNAL_ERROR, "input_required without inputRequests or requestState")
            attempt = dict(original)                 # a new request: fresh id, only this round's input
            if asked:
                attempt["inputResponses"] = {key: await self._fulfil(key, wanted) for key, wanted in asked.items()}
                waits = 0
            else:                                    # state only (the server sheds load or is working)
                if waits:
                    await asyncio.sleep(min(0.05 * 2 ** (waits - 1), 1.0))
                waits += 1
            if state is not None:
                attempt["requestState"] = state      # echoed exactly; never read
        raise MCPError(INTERNAL_ERROR, f"the server still needed input after {self.max_input_rounds} rounds")

    def capabilities(self) -> Dict[str, Any]:
        """The client capabilities this client declares: elicitation, when it has a handler."""
        if self.elicit is None:
            return {}
        return {"elicitation": {mode: {} for mode in self.elicitation_modes}}

    async def close(self) -> None:
        await self.transport.close()

    # ---- asking the user
    async def _fulfil(self, key: str, wanted: Any) -> Dict[str, Any]:
        """The answer to one of a modern server's inputRequests."""
        method = wanted.get("method") if isinstance(wanted, dict) else None
        if method != ELICIT_METHOD or self.elicit is None:
            raise MCPError(MISSING_CLIENT_CAPABILITY,
                           f"the server asked for {method or 'something'} ({key}), which this client did not declare")
        return await self._elicit(wanted.get("params"))

    async def _elicit(self, params: Any) -> Dict[str, Any]:
        if not isinstance(params, dict):
            raise MCPError(INVALID_PARAMS, "elicitation/create without params")
        mode = params.get("mode") or "form"
        if mode not in self.elicitation_modes:
            raise MCPError(MISSING_CLIENT_CAPABILITY, f"elicitation mode {mode!r} was not declared")
        out = self.elicit(dict(params), dict(self.server_info))
        if inspect.isawaitable(out):
            out = await out
        action = out.get("action") if isinstance(out, dict) else None
        if action not in ELICIT_ACTIONS:
            raise MCPError(INTERNAL_ERROR, f"the elicitation handler gave no valid action (one of {ELICIT_ACTIONS})")
        answer: Dict[str, Any] = {"action": action}
        if action == "accept" and mode == "form":
            content = out.get("content")
            if not isinstance(content, dict):
                raise MCPError(INTERNAL_ERROR, "an accepted form elicitation needs content (an object)")
            answer["content"] = content
        return answer

    async def _answer_server_request(self, msg: Dict[str, Any]) -> Dict[str, Any]:
        """A legacy server's request to this client (the transport sends the answer back)."""
        if msg.get("method") == ELICIT_METHOD and self.elicit is not None:
            try:
                return rpc_result(msg.get("id"), await self._elicit(msg.get("params")))
            except MCPError as e:
                return rpc_error(msg.get("id"), e.code, e.message)
            except Exception:
                logger.exception("the elicitation handler failed")
                return rpc_error(msg.get("id"), INTERNAL_ERROR, "elicitation failed")
        return _default_answer(msg)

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
            if kind == "input_required" and method not in INPUT_REQUIRED_METHODS:
                raise MCPError(INTERNAL_ERROR, f"input_required is not allowed on {method}")
            if kind not in ("complete", "input_required"):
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
        meta.update({META_VERSION: version, META_CLIENT_CAPS: self.capabilities(),
                     META_CLIENT_INFO: dict(self.client_info)})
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
