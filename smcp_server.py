#!/usr/bin/env python3
"""
SCP Server - WebSocket server with tool registration
"""

import asyncio
import json
import logging
import websockets
from typing import Dict, Any, Callable, Optional
import platform
import requests
from datetime import datetime

from smcp_core import SMCPNode, MessageType, SMCPMessage, Capability
import smcp_v4
from smcp_config import SMCPConfig


class SMCPServer:
    """SCP WebSocket Server"""
    
    def __init__(self, config: SMCPConfig = None):
        self.config = config or SMCPConfig(node_id="scp_server")
        # Fail closed: never start a server with empty/weak/known secrets, even
        # when constructed directly (the CLI enforces this too, but the library
        # path must not be a way around it).
        issues = self.config.validate(role="server")
        if issues:
            raise ValueError(
                "Refusing to start SMCPServer with an insecure configuration:\n  - "
                + "\n  - ".join(issues)
            )
        self.node = SMCPNode(
            self.config.node_id,
            self.config.secret_key,
            self.config.jwt_secret,
            getattr(self.config, "kdf_salt", ""),
            api_key=self.config.api_key,
            jwt_algorithm=self.config.security.jwt_algorithm,
            jwt_private_key_path=self.config.security.jwt_private_key_path,
            jwt_public_key_path=self.config.security.jwt_public_key_path,
        )
        # SMCP 4.0: the node's identity key (created on first use); without one, 4.0 is not offered.
        sec = self.config.security
        self.identity = (smcp_v4.load_or_create_identity(sec.identity_key_path)
                         if getattr(sec, "identity_key_path", None) else None)
        self.v4_only = str(getattr(sec, "min_protocol", "3.0") or "3.0").split(".", 1)[0] == "4"
        if self.v4_only and self.identity is None:
            raise ValueError("min_protocol 4.0 needs security.identity_key_path (the server's identity key)")
        self.connections = {}
        self._rate_windows = {}  # client_addr -> list[request timestamps]
        self.running = False
        
        # Setup logging
        logging.basicConfig(level=logging.INFO)
        self.logger = logging.getLogger('scp_server')
        
        # Register built-in tools
        self._register_builtin_tools()
    
    def _register_builtin_tools(self):
        """Register built-in tools"""
        # Calculator tool
        calc_capability = Capability(
            name="calculator",
            description="Basic calculator operations",
            parameters={
                "operation": {"type": "string", "enum": ["add", "subtract", "multiply", "divide"]},
                "a": {"type": "number"},
                "b": {"type": "number"}
            }
        )
        self.node.register_capability(calc_capability, self._calculator_handler)
        
        # System info tool
        sysinfo_capability = Capability(
            name="system_info",
            description="Get system information",
            parameters={}
        )
        self.node.register_capability(sysinfo_capability, self._system_info_handler)
        
        # AI chat tool (Ollama integration)
        ai_capability = Capability(
            name="ai_chat",
            description="Chat with local AI model via Ollama",
            parameters={
                "prompt": {"type": "string", "description": "Message to send to AI"},
                "model": {"type": "string", "default": "llama2", "description": "AI model to use"}
            }
        )
        self.node.register_capability(ai_capability, self._ai_chat_handler)
    
    def _calculator_handler(self, operation: str, a: float, b: float) -> float:
        """Calculator tool handler"""
        if operation == "add":
            return a + b
        elif operation == "subtract":
            return a - b
        elif operation == "multiply":
            return a * b
        elif operation == "divide":
            if b == 0:
                raise ValueError("division by zero")
            return a / b
        else:
            raise ValueError(f"Unknown operation: {operation}")
    
    def _system_info_handler(self) -> Dict[str, Any]:
        """System info tool handler"""
        import os
        return {
            "platform": platform.platform(),
            "python_version": platform.python_version(),
            "current_time": datetime.now().isoformat(),
            "working_directory": os.getcwd(),
            "node_id": self.node.node_id
        }
    
    def _ai_chat_handler(self, prompt: str, model: str = "llama2") -> Dict[str, Any]:
        """AI chat tool handler using Ollama"""
        try:
            response = requests.post(
                'http://localhost:11434/api/generate',
                json={
                    "model": model,
                    "prompt": prompt,
                    "stream": False
                },
                timeout=30
            )
            
            if response.status_code == 200:
                ai_response = response.json().get("response", "No response")
                return {
                    "response": ai_response,
                    "model": model,
                    "prompt_length": len(prompt)
                }
            else:
                return {
                    "error": f"AI service error: {response.status_code}",
                    "model": model
                }
        except requests.exceptions.RequestException as e:
            return {
                "error": f"Failed to connect to Ollama: {str(e)}",
                "model": model,
                "note": "Make sure Ollama is running on localhost:11434"
            }
    
    def register_tool(self, name: str, description: str, parameters: Dict[str, Any], handler: Callable):
        """Register a custom tool"""
        capability = Capability(name=name, description=description, parameters=parameters)
        self.node.register_capability(capability, handler)
        self.logger.info(f"✓ Registered tool: {name}")
    
    def _allow_request(self, client_addr: str) -> bool:
        """Sliding-window rate limiter: at most security.rate_limit requests per
        minute per client address. Returns False when the limit is exceeded."""
        import time
        limit = self.config.security.rate_limit
        if not limit or limit <= 0:
            return True
        now = time.time()
        window = self._rate_windows.setdefault(client_addr, [])
        cutoff = now - 60.0
        # Drop timestamps older than the 60s window.
        window[:] = [t for t in window if t >= cutoff]
        if len(window) >= limit:
            return False
        window.append(now)
        return True

    def v4_hello(self, envelope: dict):
        """Answer an SMCP 4.0 hello: (the envelope to send, the session or None)."""
        if self.identity is None:
            return smcp_v4.plain_envelope("error", {"error": "This node does not speak SMCP 4.0"}), None
        try:
            answer, session = smcp_v4.server_answer(self.identity, self.node.node_id, envelope.get("payload"))
        except smcp_v4.V4Error as e:
            return smcp_v4.plain_envelope("error", {"error": f"Handshake refused: {e}"}), None
        answer["request_id"] = str(envelope.get("id") or "")
        return smcp_v4.plain_envelope("handshake", answer), session

    def v4_open(self, session, envelope: dict) -> SMCPMessage:
        """Open a message of an SMCP 4.0 session into the node's message form (raises V4Error)."""
        msg_id, msg_type, payload = session.unwrap(envelope)
        sec = self.config.security
        payload = session.verify_client(payload, pinned=(sec.client_public_keys or {}).get(session.client_id),
                                        require=bool(sec.require_client_key))
        if msg_type == MessageType.AUTH.value:
            payload["client_id"] = session.client_id        # the id the handshake bound
        try:
            mtype = MessageType(msg_type)
        except ValueError:
            raise smcp_v4.V4Error(f"unknown message type {msg_type!r}")
        return SMCPMessage(id=msg_id, type=mtype, timestamp=float(envelope.get("timestamp")),
                           payload=payload, encrypted=False)

    async def dispatch(self, message: SMCPMessage, *, plain: bool) -> Optional[SMCPMessage]:
        """The answer to one message: checked and opened by the library (SMCP 3 here; SMCP 4.0
        by its session already), then handed to the node's async dispatch when it takes this
        type (``SMCPNode.set_async_dispatch``), else to the synchronous handlers in a worker
        thread (they may block)."""
        loop = asyncio.get_running_loop()
        node = self.node
        if plain:
            if message.type == MessageType.HANDSHAKE or not node.wants_async(message):
                return await loop.run_in_executor(None, node.process_plain, message)
        elif not node.wants_async(message):
            return await loop.run_in_executor(None, node.process_message, message)
        else:
            message, error = await loop.run_in_executor(None, node.open_message, message)
            if error is not None:
                return error
        try:
            return await node.async_dispatch(message, plain)
        except Exception:
            self.logger.exception("async dispatch of %s failed", message.type.value)
            return node.create_error_response(message.id, "Message processing failed", plain=plain)

    async def handle_client(self, websocket):
        """Handle client connection"""
        client_addr = f"{websocket.remote_address[0]}:{websocket.remote_address[1]}"
        # Rate limiting is keyed on the client IP, not ip:port — otherwise every
        # new TCP connection is a fresh bucket, so an attacker multiplies their
        # allowance by opening parallel connections (or resets it by reconnecting).
        client_ip = websocket.remote_address[0]

        # Enforce the concurrent-connection cap (fail closed, don't grow unbounded).
        max_conns = self.config.security.max_connections
        if max_conns and len(self.connections) >= max_conns:
            self.logger.warning(f"Connection refused (max_connections={max_conns}): {client_addr}")
            await websocket.close(code=1013, reason="server at capacity")
            return

        self.connections[client_addr] = websocket
        self.logger.info(f"✓ Client connected: {client_addr}")
        session = None          # an SMCP 4.0 session, once the client asked for one

        try:
            async for raw_message in websocket:
                try:
                    if session is not None:
                        # SMCP 4.0: every message opens in the session, or the connection ends
                        if not self._allow_request(client_ip):
                            await websocket.send(json.dumps(session.wrap("error", {"error": "Rate limit exceeded"})))
                            continue
                        try:
                            message = self.v4_open(session, json.loads(raw_message))
                        except (smcp_v4.V4Error, ValueError, TypeError) as e:
                            await websocket.send(json.dumps(smcp_v4.plain_envelope("error", {"error": str(e)})))
                            await websocket.close(code=1008, reason="SMCP 4.0 message refused")
                            break
                        response = await self.dispatch(message, plain=True)
                        if response:
                            await websocket.send(json.dumps(session.wrap(response.type.value, response.payload)))
                        continue
                    # Per-client rate limiting (keyed on IP, see above).
                    if not self._allow_request(client_ip):
                        # Send a properly signed protocol error the client can
                        # parse and verify (a raw dict lacks "id"/signature and
                        # crashes the client's from_dict/verify path).
                        err = self.node.create_error_response("", "Rate limit exceeded")
                        await websocket.send(json.dumps(err.to_dict()))
                        continue

                    # Parse message
                    message_data = json.loads(raw_message)
                    if smcp_v4.is_v4_hello(message_data):
                        reply, session = self.v4_hello(message_data)
                        await websocket.send(json.dumps(reply))
                        continue
                    if self.v4_only:
                        await websocket.send(json.dumps(smcp_v4.plain_envelope(
                            "error", {"error": "This node requires SMCP 4.0"})))
                        await websocket.close(code=1008, reason="SMCP 4.0 required")
                        break
                    message = SMCPMessage.from_dict(message_data)

                    # Process message. Tool handlers are synchronous and may
                    # block (e.g. the AI handler does a 30s HTTP call), so run
                    # dispatch in a worker thread — otherwise one slow handler
                    # freezes the whole event loop: every other connection, all
                    # responses, and the ping/pong keepalives stall until it
                    # returns. Offloading keeps the server responsive.
                    response = await self.dispatch(message, plain=False)

                    # Send response
                    if response:
                        await websocket.send(json.dumps(response.to_dict()))

                except json.JSONDecodeError:
                    self.logger.error("Invalid JSON received")
                    err = self.node.create_error_response("", "Invalid JSON")
                    await websocket.send(json.dumps(err.to_dict()))
                except Exception as e:
                    self.logger.error(f"Message processing error: {e}")
                    # Signed protocol error so the client can parse + verify it.
                    err = self.node.create_error_response("", "Message processing failed")
                    await websocket.send(json.dumps(err.to_dict()))

        except websockets.exceptions.ConnectionClosed:
            pass
        except Exception as e:
            self.logger.error(f"Connection error: {e}")
        finally:
            if client_addr in self.connections:
                del self.connections[client_addr]
            self._rate_windows.pop(client_addr, None)
            self.logger.info(f"✗ Client disconnected: {client_addr}")
    
    async def start(self, host: str = "localhost", port: int = 8765):
        """Start the server"""
        import ssl as _ssl
        from smcp_config import build_server_ssl_context, _host_is_loopback

        self.running = True

        # Transport security: build the TLS context if enabled, otherwise refuse
        # to bind a plaintext listener on a non-loopback interface unless the
        # operator has explicitly opted into insecure transit.
        ssl_ctx = build_server_ssl_context(self.config)
        if ssl_ctx is None and not _host_is_loopback(host):
            if not self.config.security.allow_insecure_transit:
                raise ValueError(
                    f"Refusing to bind a plaintext (ws://) listener on {host}:{port}. "
                    f"Enable security.tls_enabled (with cert/key), or bind to localhost, "
                    f"or set security.allow_insecure_transit for development."
                )
            self.logger.warning(
                f"Serving PLAINTEXT ws:// on {host}:{port} (allow_insecure_transit is set)"
            )

        scheme = "wss" if ssl_ctx else "ws"
        self.logger.info(f"🚀 SCP Server starting on {scheme}://{host}:{port}")
        self.logger.info(f"📋 Registered {len(self.node.capabilities)} capabilities:")

        for name, cap in self.node.capabilities.items():
            self.logger.info(f"   - {name}: {cap.description}")

        start_server = websockets.serve(
            self.handle_client,
            host,
            port,
            ping_interval=20,
            ping_timeout=10,
            ssl=ssl_ctx,
            max_size=self.config.security.max_message_size,
        )
        
        self.logger.info(f"✓ Server ready - waiting for connections...")
        await start_server
        
        # Keep running
        try:
            await asyncio.Future()  # Run forever
        except KeyboardInterrupt:
            self.logger.info("🛑 Server shutdown requested")
        finally:
            self.running = False
    
    def stop(self):
        """Stop the server"""
        self.running = False


# Decorator for easy tool registration
def tool(name: str, description: str, parameters: Dict[str, Any] = None):
    """Decorator to register server tools"""
    def decorator(func):
        func._scp_tool = {
            "name": name,
            "description": description,
            "parameters": parameters or {}
        }
        return func
    return decorator


# Example usage
async def example_server():
    """Example server with custom tools"""
    server = SCPServer()
    
    # Register custom tool
    @tool("greet", "Greet a user", {"name": {"type": "string"}})
    def greet_user(name: str) -> Dict[str, str]:
        return {
            "greeting": f"Hello, {name}!",
            "timestamp": datetime.now().isoformat()
        }
    
    # Register the decorated function
    tool_info = greet_user._scp_tool
    server.register_tool(
        tool_info["name"],
        tool_info["description"],
        tool_info["parameters"],
        greet_user
    )
    
    # Start server
    await server.start()


# Backward-compatible alias: some callers/examples refer to the server class as
# ``SCPServer``; the canonical name is ``SMCPServer``.
SCPServer = SMCPServer


if __name__ == "__main__":
    try:
        asyncio.run(example_server())
    except KeyboardInterrupt:
        print("\n✓ Server stopped")