#!/usr/bin/env python3
"""
SCP Client SDK - Easy-to-use client library for SCP protocol
"""

import asyncio
import json
import websockets
from typing import Dict, Any, Optional
from contextlib import asynccontextmanager
import yaml
from dataclasses import dataclass

from smcp_core import SMCPNode, MessageType, SMCPMessage
import smcp_v4
from smcp_config import SMCPConfig, SCPConfig


class SMCPClient:
    """High-level SCP client"""
    
    def __init__(self, config: SMCPConfig = None):
        self.config = config or SMCPConfig()
        # Fail closed: a client with empty/weak/known secrets cannot establish a
        # trustworthy channel, so refuse rather than connect insecurely.
        issues = self.config.validate(role="client")
        if issues:
            raise ValueError(
                "Refusing to create SMCPClient with an insecure configuration:\n  - "
                + "\n  - ".join(issues)
            )
        self.node = SMCPNode(
            self.config.node_id, self.config.secret_key, self.config.jwt_secret,
            getattr(self.config, "kdf_salt", ""), api_key=self.config.api_key,
            jwt_algorithm=self.config.security.jwt_algorithm,
            jwt_private_key_path=self.config.security.jwt_private_key_path,
            jwt_public_key_path=self.config.security.jwt_public_key_path,
        )
        # SMCP 4.0: pinning the server's key means speaking 4.0 with it, and nothing else
        sec = self.config.security
        self.server_pins = [str(k).lower() for k in (getattr(sec, "server_public_keys", None) or [])]
        self.identity = (smcp_v4.load_or_create_identity(sec.identity_key_path)
                         if getattr(sec, "identity_key_path", None) else None)
        if str(getattr(sec, "min_protocol", "3.0") or "3.0").split(".", 1)[0] == "4" and not self.server_pins:
            raise ValueError("SMCP 4.0 needs security.server_public_keys: the server's key must be "
                             "known to authenticate it")
        self.session = None
        self._v4 = None
        self.websocket = None
        self.auth_token = None
        self.capabilities = {}
        self.connected = False
    
    async def connect(self):
        """Connect to SCP server"""
        from smcp_config import enforce_secure_url, build_client_ssl_context
        try:
            # Refuse plaintext transport unless explicitly allowed to loopback.
            enforce_secure_url(
                self.config.server_url,
                allow_insecure=self.config.security.allow_insecure_transit,
            )
            ssl_ctx = build_client_ssl_context(self.config)
            self.websocket = await websockets.connect(
                self.config.server_url,
                ping_interval=20,
                ping_timeout=10,
                ssl=ssl_ctx,
                max_size=self.config.security.max_message_size,
            )
            
            await self._handshake()
            await self._authenticate()
            await self._discover_capabilities()
            
            self.connected = True
            print(f"✓ Connected to SCP server at {self.config.server_url}")
            
        except Exception as e:
            print(f"✗ Connection failed: {str(e)}")
            raise
    
    async def disconnect(self):
        """Disconnect from server"""
        if self.websocket:
            await self.websocket.close()
        self.connected = False
        print("✓ Disconnected from SCP server")
    
    async def _handshake_v4(self):
        """SMCP 4.0: X25519 session keys, the server's identity key checked against the pin."""
        hs = smcp_v4.ClientHandshake(self.config.node_id, identity=self.identity)
        hello = smcp_v4.plain_envelope("handshake", hs.hello())
        await self.websocket.send(json.dumps(hello))
        reply = json.loads(await self.websocket.recv())
        if not isinstance(reply, dict) or reply.get("type") != "handshake":
            err = (reply.get("payload") or {}).get("error") if isinstance(reply, dict) else None
            raise Exception(f"SMCP 4.0 handshake refused: {err or 'unexpected reply'}")
        self.session = hs.finish(reply.get("payload") or {}, pinned_server_keys=self.server_pins)
        self._v4 = hs
        self.node.plain_messages = True                       # the session encrypts from now on
        print("✓ Handshake complete (SMCP 4.0)")

    async def _handshake(self):
        """Perform handshake with mutual auth: send a fresh nonce the server must echo in a signed
        response (server->client authentication)."""
        if self.server_pins:
            return await self._handshake_v4()
        import secrets as _secrets
        nonce = _secrets.token_hex(16)
        message = self.node.create_message(MessageType.HANDSHAKE, {
            "client_id": self.config.node_id,
            "protocol_version": "3.0",
            "nonce": nonce
        }, encrypt=False)

        # _send_message already verified the server's signature.
        response = await self._send_message(message)
        if response["type"] != "handshake":
            raise Exception("Handshake failed")
        payload = response.get("payload", {})
        if response.get("encrypted") and "encrypted_data" in payload:
            payload = self.node.security.decrypt_payload(payload["encrypted_data"])
        if (payload or {}).get("client_nonce") != nonce:
            raise Exception("Handshake failed: server did not echo our nonce (possible MITM/replay)")

        print(f"✓ Handshake complete")
    
    async def _authenticate(self):
        """Authenticate with server"""
        message = self.node.create_message(MessageType.AUTH, {
            "api_key": self.config.api_key
        })
        
        response = await self._send_message(message)
        
        # Decrypt response
        if response.get("encrypted") and "encrypted_data" in response.get("payload", {}):
            decrypted = self.node.security.decrypt_payload(response["payload"]["encrypted_data"])
        else:
            decrypted = response.get("payload", {})
        
        if decrypted.get("status") != "success":
            raise Exception("Authentication failed")
        
        self.auth_token = decrypted.get("token")
        print("✓ Authentication successful")
    
    async def _discover_capabilities(self):
        """Discover capabilities"""
        message = self.node.create_message(MessageType.CAPABILITY_DISCOVERY, {
            "token": self.auth_token
        })
        
        response = await self._send_message(message)
        
        # Decrypt response
        if response.get("encrypted") and "encrypted_data" in response.get("payload", {}):
            decrypted = self.node.security.decrypt_payload(response["payload"]["encrypted_data"])
        else:
            decrypted = response.get("payload", {})
        
        self.capabilities = decrypted.get("capabilities", {})
        print(f"✓ Discovered {len(self.capabilities)} capabilities")
    
    async def invoke_tool(self, tool_name: str, **parameters) -> Any:
        """Invoke a tool"""
        if not self.connected:
            raise Exception("Not connected to server")
        
        message = self.node.create_message(MessageType.TOOL_INVOKE, {
            "token": self.auth_token,
            "tool_name": tool_name,
            "parameters": parameters
        })
        
        response = await self._send_message(message)
        
        # Decrypt response
        if response.get("encrypted") and "encrypted_data" in response.get("payload", {}):
            decrypted = self.node.security.decrypt_payload(response["payload"]["encrypted_data"])
        else:
            decrypted = response.get("payload", {})
        
        if response["type"] == "error":
            raise Exception(f"Tool invocation failed: {decrypted.get('error')}")
        if response["type"] != "tool_response":
            raise Exception(f"Tool invocation failed: unexpected {response['type']!r} reply")
        if decrypted.get("tool_name") not in (None, tool_name):
            # the answer to another tool's call, however validly signed, is not this one's
            raise Exception(f"Tool invocation failed: the reply is for tool "
                            f"{decrypted.get('tool_name')!r}, not {tool_name!r}")
        
        return decrypted.get("result")
    
    async def _send_message(self, message: SMCPMessage) -> Dict[str, Any]:
        """Send message and get response. Mutual auth: verify the server's payload-bound signature
        on every reply (rejects unsigned/forged responses)."""
        if self.session is not None:
            return await self._send_v4(message)
        await self.websocket.send(json.dumps(message.to_dict()))
        response_data = await self.websocket.recv()
        response = json.loads(response_data)
        reply = SMCPMessage.from_dict(response)
        if not self.node.security.verify_signature(reply):
            raise Exception("server message signature invalid (mutual auth failed)")
        # A valid signature says the server made this reply at some point — not that it is the
        # reply to this request. It has to be fresh and new (the same check the server makes
        # of requests), and when it names the request it answers, that has to be this one.
        if not self.node._check_and_record_replay(reply):
            raise Exception("server reply is stale or was already received (replay rejected)")
        payload = response.get("payload") or {}
        if response.get("encrypted") and "encrypted_data" in payload:
            try:
                payload = self.node.security.decrypt_payload(payload["encrypted_data"])
            except Exception:
                payload = {}
        answered = payload.get("request_id") if isinstance(payload, dict) else None
        if answered not in (None, "", message.id):
            raise Exception("server reply answers another request")
        return response
    
    async def _send_v4(self, message: SMCPMessage) -> Dict[str, Any]:
        """SMCP 4.0: seal with the session, open the answer in its place. Messages are created
        unencrypted (see create), the session encrypts them."""
        payload = dict(message.payload or {})
        if self.session.send_seq == 0:
            payload.update(self._v4.proof(self.session))     # the client's key, proven once
        await self.websocket.send(json.dumps(self.session.wrap(message.type.value, payload, msg_id=message.id)))
        raw = json.loads(await self.websocket.recv())
        if isinstance(raw, dict) and raw.get("encrypted") is False and raw.get("type") == "error":
            raise Exception(f"server refused the message: {(raw.get('payload') or {}).get('error')}")
        _, msg_type, opened = self.session.unwrap(raw)
        answered = opened.get("request_id")
        if answered not in (None, "", message.id):
            raise Exception("server reply answers another request")
        return {"id": raw.get("id"), "type": msg_type, "payload": opened, "encrypted": False}

    def list_capabilities(self) -> Dict[str, Any]:
        """List available capabilities"""
        return self.capabilities
    
    async def chat_with_ai(self, prompt: str, model: str = "llama2") -> str:
        """Convenience method for AI chat"""
        try:
            result = await self.invoke_tool("ai_chat", prompt=prompt, model=model)
            if isinstance(result, dict):
                return result.get("response", str(result))
            return str(result)
        except Exception as e:
            return f"AI chat failed: {str(e)}"


@asynccontextmanager
async def scp_client(config: SMCPConfig = None):
    """Context manager for SCP client"""
    client = SMCPClient(config)
    try:
        await client.connect()
        yield client
    finally:
        await client.disconnect()


def scp_tool(name: str, description: str, parameters: Dict[str, Any]):
    """Decorator for tool registration"""
    def decorator(func):
        func._scp_tool = {
            "name": name,
            "description": description,
            "parameters": parameters
        }
        return func
    return decorator


# Example usage
async def example_usage():
    """Example client usage"""
    config = SCPConfig(
        node_id="example_client",
        server_url="ws://localhost:8765",
        api_key="demo_key_123"
    )
    
    async with scp_client(config) as client:
        # List capabilities
        capabilities = client.list_capabilities()
        print(f"Available tools: {list(capabilities.keys())}")
        
        # Use calculator
        result = await client.invoke_tool("calculator", operation="add", a=10, b=20)
        print(f"10 + 20 = {result}")
        
        # Chat with AI (if available)
        if "ai_chat" in capabilities:
            response = await client.chat_with_ai("What is 2+2?")
            print(f"AI says: {response}")


if __name__ == "__main__":
    asyncio.run(example_usage())