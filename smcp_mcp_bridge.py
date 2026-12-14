#!/usr/bin/env python3
"""
SMCP-MCP Bridge Implementation
==============================
Universal bridge for integrating any MCP-compliant server into SMCP framework.
Enables seamless connection to custom MCP servers like MindDB, LangChain, and others.

Architecture:
- MCPBridge: Core bridge class for MCP server integration
- MCPServerConfig: Configuration for individual MCP servers
- MCPProtocolAdapter: Protocol translation between SMCP and MCP
- MCPCapabilityMapper: Maps MCP capabilities to SMCP capabilities

Features:
- Auto-discovery of MCP server capabilities
- Protocol translation (SMCP ↔ MCP)
- Security token management
- Connection pooling and retry logic
- Capability-based routing
"""

import asyncio
import json
import uuid
import aiohttp
import websockets
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


class MCPServerType(Enum):
    """Supported MCP server types"""
    MINDSDB = "mindsdb"
    LANGCHAIN = "langchain"
    CUSTOM = "custom"
    OPENAI_COMPATIBLE = "openai_compatible"
    HUGGINGFACE = "huggingface"
    VECTOR_DB = "vector_db"
    KNOWLEDGE_BASE = "knowledge_base"


@dataclass
class MCPServerConfig:
    """Configuration for an MCP server"""
    server_id: str
    server_type: MCPServerType
    name: str
    url: str = ""                     # unused for a stdio server
    capabilities: List[str] = field(default_factory=list)
    auth_type: str = "bearer"  # bearer, api_key, oauth2, custom
    auth_token: Optional[str] = None
    api_key: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    timeout: int = 30
    max_retries: int = 3
    connection_pool_size: int = 5
    
    # MindDB specific
    mindsdb_project: Optional[str] = None
    mindsdb_model: Optional[str] = None
    
    # Protocol settings. "mcp" is a standard MCP server over Streamable HTTP at `url`, and
    # "mcp-stdio" (or "stdio") one run as the child process `command`; both in either era of
    # MCP (2026-07-28 stateless, or 2025-11-25 and earlier with initialize), whose tools become
    # capabilities. ws, http and sse send this bridge's own JSON-RPC methods (MindsDB, LangChain
    # presets).
    protocol: str = "ws"  # ws, http, sse, mcp, mcp-stdio
    command: Optional[List[str]] = None
    # stdio servers: the child gets a minimal environment (HOME, PATH, USER and the like) plus
    # `env`, so the node's own secrets are not handed to it; inherit_env passes everything.
    env: Dict[str, str] = field(default_factory=dict)
    inherit_env: bool = False
    cwd: Optional[str] = None
    version: str = "1.0"
    # Transport security: refuse to send credentials over plaintext unless this
    # is explicitly set AND the target is loopback.
    allow_insecure: bool = False
    # Standard MCP servers ("mcp", "mcp-stdio") only: a host that can ask a user gives a handler
    # here, handler(params, server_info) -> ElicitResult (plain or async; see smcp_mcp_client).
    # The client then declares elicitation (these modes) and the server may ask, in either era.
    # None (the default): no elicitation is declared, and a server that asks gets nothing.
    elicit: Optional[Callable[[Dict[str, Any], Dict[str, Any]], Any]] = None
    elicitation_modes: List[str] = field(default_factory=lambda: ["form"])
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert config to dictionary"""
        return {
            "server_id": self.server_id,
            "server_type": self.server_type.value,
            "name": self.name,
            "url": self.url,
            "capabilities": self.capabilities,
            "auth_type": self.auth_type,
            "metadata": self.metadata,
            "timeout": self.timeout,
            "max_retries": self.max_retries,
            "protocol": self.protocol,
            "version": self.version,
            "command": self.command,
            "env": sorted(self.env),          # names only: the values are often credentials
        }

    def __post_init__(self):
        if self.protocol == "stdio":
            self.protocol = "mcp-stdio"


class MCPProtocolAdapter:
    """Adapts between SMCP and MCP protocols"""
    
    def __init__(self):
        self.protocol_mappings = {
            "smcp_to_mcp": {
                "execute_task": "mcp.execute",
                "query_capability": "mcp.query",
                "store_data": "mcp.store",
                "retrieve_data": "mcp.retrieve"
            },
            "mcp_to_smcp": {
                "mcp.result": "task_result",
                "mcp.error": "task_error",
                "mcp.status": "task_status"
            }
        }
    
    def translate_request(self, smcp_request: Dict[str, Any], target_server: MCPServerConfig) -> Dict[str, Any]:
        """Translate SMCP request to MCP format"""
        
        # Base MCP request structure
        mcp_request = {
            "jsonrpc": "2.0",
            "id": smcp_request.get("request_id", str(uuid.uuid4())),
            "method": self._get_mcp_method(smcp_request.get("action", "execute"), target_server.server_type),
            "params": {}
        }
        
        # Handle different server types
        if target_server.server_type == MCPServerType.MINDSDB:
            mcp_request["params"] = self._translate_for_mindsdb(smcp_request, target_server)
        elif target_server.server_type == MCPServerType.LANGCHAIN:
            mcp_request["params"] = self._translate_for_langchain(smcp_request)
        else:
            # Generic MCP translation
            mcp_request["params"] = {
                "task": smcp_request.get("task", {}),
                "context": smcp_request.get("context", {}),
                "options": smcp_request.get("options", {})
            }
        
        return mcp_request
    
    def translate_response(self, mcp_response: Dict[str, Any], source_server: MCPServerConfig) -> Dict[str, Any]:
        """Translate MCP response to SMCP format"""
        
        smcp_response = {
            "status": "completed" if "result" in mcp_response else "error",
            "timestamp": datetime.now().isoformat(),
            "server_id": source_server.server_id,
            "server_type": source_server.server_type.value
        }
        
        if "result" in mcp_response:
            smcp_response["result"] = mcp_response["result"]
        elif "error" in mcp_response:
            smcp_response["error"] = mcp_response["error"]
            smcp_response["status"] = "error"
        
        # Add server-specific metadata
        if source_server.server_type == MCPServerType.MINDSDB:
            smcp_response["mindsdb_metadata"] = {
                "project": source_server.mindsdb_project,
                "model": source_server.mindsdb_model,
                "query_time": mcp_response.get("query_time")
            }
        
        return smcp_response
    
    def _get_mcp_method(self, action: str, server_type: MCPServerType = None) -> str:
        """Map SMCP action to MCP method"""
        if server_type == MCPServerType.MINDSDB:
            if action == "execute_task":
                return "mindsdb/query"
            elif action == "query_capability":
                return "mindsdb/models"
        
        return self.protocol_mappings["smcp_to_mcp"].get(action, "mcp.execute")
    
    def _translate_for_mindsdb(self, request: Dict[str, Any], config: MCPServerConfig) -> Dict[str, Any]:
        """Translate request for MindDB MCP protocol"""
        task = request.get("task", {})
        
        # MindDB MCP uses specific method names
        if task.get("query_type") == "sql_ml":
            # SQL-ML query
            return {
                "query": task.get("prompt", ""),
                "project": config.mindsdb_project or "mindsdb",
                "timeout": 30
            }
        else:
            # General AI task
            return {
                "messages": [{"role": "user", "content": task.get("prompt", "")}],
                "model": config.mindsdb_model or task.get("model", "gpt-4"),
                "project": config.mindsdb_project or "mindsdb",
                "parameters": {
                    "temperature": task.get("temperature", 0.7),
                    "max_tokens": task.get("max_tokens", 1000)
                }
            }
    
    def _translate_for_langchain(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Translate request for LangChain"""
        task = request.get("task", {})
        
        return {
            "chain_id": task.get("chain_id", "default"),
            "input": task.get("prompt", ""),
            "memory": task.get("memory", {}),
            "callbacks": task.get("callbacks", [])
        }


class MCPCapabilityMapper:
    """Maps MCP server capabilities to SMCP capabilities"""
    
    def __init__(self):
        self.capability_map = {
            # MindDB capabilities
            "mindsdb.predict": ["ai_prediction", "ml_inference"],
            "mindsdb.train": ["model_training", "ml_training"],
            "mindsdb.query": ["database_query", "sql_execution"],
            
            # LangChain capabilities
            "langchain.chain": ["chain_execution", "workflow"],
            "langchain.agent": ["agent_execution", "autonomous_task"],
            "langchain.memory": ["context_management", "memory_storage"],
            
            # Generic MCP capabilities
            "mcp.execute": ["task_execution", "general_processing"],
            "mcp.store": ["data_storage", "persistence"],
            "mcp.retrieve": ["data_retrieval", "query"],
            "mcp.transform": ["data_transformation", "processing"]
        }
    
    def discover_capabilities(self, mcp_capabilities: List[str]) -> List[str]:
        """Map MCP capabilities to SMCP capabilities"""
        smcp_capabilities = []
        
        for mcp_cap in mcp_capabilities:
            if mcp_cap in self.capability_map:
                smcp_capabilities.extend(self.capability_map[mcp_cap])
            else:
                # Keep unknown capabilities as-is
                smcp_capabilities.append(mcp_cap)
        
        return list(set(smcp_capabilities))  # Remove duplicates
    
    def get_required_mcp_capability(self, smcp_capability: str) -> Optional[str]:
        """Get MCP capability needed for SMCP capability"""
        for mcp_cap, smcp_caps in self.capability_map.items():
            if smcp_capability in smcp_caps:
                return mcp_cap
        return None


class MCPConnectionPool:
    """Connection pool for MCP servers"""
    
    def __init__(self, config: MCPServerConfig):
        self.config = config
        self.connections: List[Any] = []
        self.available: asyncio.Queue = asyncio.Queue()
        self.lock = asyncio.Lock()
        self.initialized = False
    
    async def initialize(self):
        """Initialize connection pool"""
        if self.initialized:
            return
        
        async with self.lock:
            if self.initialized:
                return
            
            for _ in range(self.config.connection_pool_size):
                conn = await self._create_connection()
                if conn:
                    self.connections.append(conn)
                    await self.available.put(conn)

            # Fail closed: a pool with zero live connections must not report
            # success — otherwise every acquire() blocks forever on an empty
            # queue with no error. Surface the failure to the caller instead.
            if not self.connections:
                raise ConnectionError(
                    f"Connection pool for {self.config.name} has no live "
                    f"connections (all {self.config.connection_pool_size} attempts failed)"
                )

            self.initialized = True
            logger.info(f"Initialized connection pool for {self.config.name} with {len(self.connections)} connections")
    
    def _verify_transport_security(self):
        """Refuse to open a connection that would leak credentials over plaintext.

        Bearer tokens / API keys are attached as headers, so a ws://http:// URL to
        anything but loopback (with an explicit opt-in) is rejected.
        """
        from smcp_config import enforce_secure_url
        enforce_secure_url(self.config.url, allow_insecure=self.config.allow_insecure)

    async def _create_connection(self):
        """Create a new connection based on protocol"""
        try:
            self._verify_transport_security()
            if self.config.protocol == "ws":
                # WebSocket connection. The header kwarg was renamed from
                # extra_headers to additional_headers in websockets>=14; try the
                # modern name first and fall back so the auth headers are always
                # sent (silently dropping them would break authentication).
                headers = self._get_auth_headers()
                try:
                    return await websockets.connect(
                        self.config.url, additional_headers=headers
                    )
                except TypeError:
                    return await websockets.connect(
                        self.config.url, extra_headers=headers
                    )
            elif self.config.protocol == "http":
                # HTTP session
                session = aiohttp.ClientSession(
                    headers=self._get_auth_headers(),
                    timeout=aiohttp.ClientTimeout(total=self.config.timeout)
                )
                return session
            elif self.config.protocol == "sse":
                # Server-Sent Events connection (for MindDB MCP)
                session = aiohttp.ClientSession(
                    headers=self._get_auth_headers(),
                    timeout=aiohttp.ClientTimeout(total=self.config.timeout)
                )
                return session
            else:
                logger.warning(f"Unsupported protocol: {self.config.protocol}")
                return None
        except Exception as e:
            logger.error(f"Failed to create connection to {self.config.name}: {e}")
            return None
    
    def _get_auth_headers(self) -> Dict[str, str]:
        """Get authentication headers"""
        headers = {}
        
        if self.config.auth_type == "bearer" and self.config.auth_token:
            headers["Authorization"] = f"Bearer {self.config.auth_token}"
        elif self.config.auth_type == "api_key" and self.config.api_key:
            headers["X-API-Key"] = self.config.api_key
        
        return headers
    
    async def acquire(self):
        """Acquire a connection from pool, waiting at most `timeout` seconds so a
        stalled/empty pool raises instead of hanging the caller forever."""
        if not self.initialized:
            await self.initialize()

        try:
            return await asyncio.wait_for(
                self.available.get(), timeout=self.config.timeout
            )
        except asyncio.TimeoutError:
            raise TimeoutError(
                f"Timed out acquiring a connection from the {self.config.name} pool"
            )

    async def release(self, connection):
        """Release a connection back to the pool. A connection that has died is
        replaced with a fresh one rather than being handed back (which would
        make that pool slot permanently serve a closed connection)."""
        if self._is_dead(connection):
            try:
                self.connections.remove(connection)
            except ValueError:
                pass
            replacement = await self._create_connection()
            if replacement:
                self.connections.append(replacement)
                await self.available.put(replacement)
            return
        await self.available.put(connection)

    @staticmethod
    def _is_dead(connection) -> bool:
        """Best-effort check whether a pooled connection is no longer usable."""
        if connection is None:
            return True
        # websockets: `closed` attr; aiohttp.ClientSession: `closed` attr.
        closed = getattr(connection, "closed", None)
        return bool(closed)
    
    async def close(self):
        """Close all connections"""
        for conn in self.connections:
            try:
                if hasattr(conn, 'close'):
                    await conn.close()
            except Exception as e:
                logger.error(f"Error closing connection: {e}")
        
        self.connections.clear()
        self.initialized = False


class MCPBridge:
    """Main bridge class for MCP server integration"""
    
    # Bridged capabilities are namespaced under this prefix so a foreign MCP
    # server can never register a name that collides with (shadows) a native
    # SMCP tool: mcp:<server_id>:<capability>.
    BRIDGE_NS = "mcp"

    def __init__(self, node: Any = None):
        self.servers: Dict[str, MCPServerConfig] = {}
        self.connection_pools: Dict[str, MCPConnectionPool] = {}
        self.protocol_adapter = MCPProtocolAdapter()
        self.capability_mapper = MCPCapabilityMapper()
        self.capability_index: Dict[str, List[str]] = {}  # capability -> [server_ids]
        # Standard MCP servers (protocol "mcp" / "mcp-stdio"): their client and tool schemas.
        self.mcp_clients: Dict[str, Any] = {}
        self.mcp_tools: Dict[str, Dict[str, Dict[str, Any]]] = {}
        # Owning SMCPNode. When attached, each bridged capability is registered as
        # a native node capability so bridged invocations flow through the SAME
        # gate as native tools (per-tool authz, param validation, consent hook,
        # output filter, audit) — no separate enforcement path.
        self.node = node

    def attach_node(self, node: Any) -> None:
        """Attach the owning SMCPNode so bridged tools inherit its security
        pipeline. Call before register_server (or re-register)."""
        self.node = node

    def _bridged_name(self, server_id: str, capability: str) -> str:
        return f"{self.BRIDGE_NS}:{server_id}:{capability}"

    def _register_bridged_capabilities(self, config: MCPServerConfig,
                                       smcp_capabilities: List[str]) -> None:
        if config.server_id in self.mcp_tools:
            return self._register_mcp_tools(config)
        """Expose each bridged capability as a native, namespaced node capability
        whose handler routes to this specific MCP server through execute_task."""
        if self.node is None:
            return
        from smcp_core import Capability
        for cap in smcp_capabilities:
            bridged_name = self._bridged_name(config.server_id, cap)
            if bridged_name in getattr(self.node, "capabilities", {}):
                continue  # already registered (idempotent re-register)

            def make_handler(server_id: str, capability: str):
                def handler(task: Dict[str, Any] = None):
                    # Runs in the node's worker-thread dispatch; drive the async
                    # bridge call to completion here.
                    return asyncio.run(
                        self._execute_on_server(server_id, task or {}, capability))
                return handler

            self.node.register_capability(
                Capability(
                    name=bridged_name,
                    description=f"Bridged MCP capability '{cap}' on {config.name}",
                    parameters={"task": {"type": "object"}},
                ),
                make_handler(config.server_id, cap),
            )
        
    def _register_mcp_tools(self, config: MCPServerConfig) -> None:
        """A standard MCP server's tools as namespaced node capabilities, with the tools' own
        input properties, so the node validates arguments before the call leaves."""
        from smcp_core import Capability
        for tool_name, tool in self.mcp_tools[config.server_id].items():
            bridged_name = self._bridged_name(config.server_id, tool_name)
            if bridged_name in getattr(self.node, "capabilities", {}):
                continue
            schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {}

            def make_handler(server_id: str, name: str):
                def handler(**arguments):
                    return asyncio.run(self._call_mcp_tool(server_id, name, arguments))
                return handler

            self.node.register_capability(
                Capability(name=bridged_name,
                           description=tool.get("description") or f"MCP tool '{tool_name}' on {config.name}",
                           parameters=self._capability_parameters(schema)),
                make_handler(config.server_id, tool_name))

    @staticmethod
    def _capability_parameters(schema: Dict[str, Any]) -> Dict[str, Any]:
        """An MCP inputSchema in the node's capability form: the properties, plus a
        ``required`` list when the schema has one, and ``additionalProperties: true`` when the
        tool takes keys it does not list (it says so, or it lists none and does not forbid them).
        Otherwise the node refuses any key the tool did not declare."""
        params = dict(schema.get("properties") or {})
        if isinstance(schema.get("required"), list) and "required" not in params:
            params["required"] = list(schema["required"])
        extra = schema.get("additionalProperties")
        if "additionalProperties" not in params and (
                extra is True or isinstance(extra, dict) or (extra is None and not params)):
            params["additionalProperties"] = True
        return params

    def _mcp_client(self, config: MCPServerConfig):
        from smcp_mcp_client import HTTPTransport, MCPClient, StdioTransport
        if config.protocol == "mcp-stdio":
            if not config.command:
                raise ValueError("protocol mcp-stdio needs a command")
            transport = StdioTransport(config.command, env=config.env, timeout=config.timeout,
                                       cwd=config.cwd, inherit_env=config.inherit_env, name=config.name)
        else:
            transport = HTTPTransport(config.url, headers=MCPConnectionPool(config)._get_auth_headers(),
                                      timeout=config.timeout, allow_insecure=config.allow_insecure)
        return MCPClient(transport, elicit=config.elicit, elicitation_modes=config.elicitation_modes)

    async def _register_standard_mcp(self, config: MCPServerConfig) -> bool:
        client = self._mcp_client(config)
        try:
            await client.connect()
            tools = {t["name"]: t for t in await client.list_tools()}
            if config.capabilities:                  # an allowlist, not a rename
                missing = sorted(set(config.capabilities) - set(tools))
                if missing:
                    raise ValueError(f"the server does not offer tools {missing}")
                tools = {n: t for n, t in tools.items() if n in config.capabilities}
        except Exception as e:
            logger.error(f"Failed to register MCP server {config.name}: {e}")
            await client.close()
            return False
        config.capabilities = sorted(tools)
        self.servers[config.server_id] = config
        self.mcp_clients[config.server_id] = client
        self.mcp_tools[config.server_id] = tools
        for name in config.capabilities:
            providers = self.capability_index.setdefault(name, [])
            if providers:
                logger.warning(f"Capability {name!r} already provided by {providers[0]!r}; "
                               f"{config.server_id!r} also claims it (potential shadowing). "
                               f"Routing keeps the first-registered provider.")
            providers.append(config.server_id)
        if self.node is not None:
            self._register_mcp_tools(config)
        logger.info(f"Registered MCP server {config.name} (MCP {client.version}, "
                    f"{'modern' if client.modern else 'legacy'}) with tools: {config.capabilities}")
        return True

    async def _call_mcp_tool(self, server_id: str, name: str, arguments: Dict[str, Any]) -> Any:
        from smcp_mcp_client import tool_result_value
        result = await self.mcp_clients[server_id].call_tool(name, arguments)
        return tool_result_value(result)

    async def register_server(self, config: MCPServerConfig) -> bool:
        """Register an MCP server. Only commit the server into the routing
        tables once its pool is live — a partial registration would leave a
        phantom server that _select_server routes tasks to, producing endless
        KeyError-driven failures."""
        if config.protocol in ("mcp", "mcp-stdio"):
            return await self._register_standard_mcp(config)
        pool = None
        try:
            # Create connection pool first (fails closed if unreachable).
            pool = MCPConnectionPool(config)
            await pool.initialize()

            # Commit the server now that we know it is reachable.
            self.servers[config.server_id] = config
            self.connection_pools[config.server_id] = pool

            # Discover and index capabilities
            if not config.capabilities:
                config.capabilities = await self._discover_server_capabilities(config)

            # Map to SMCP capabilities
            smcp_capabilities = self.capability_mapper.discover_capabilities(config.capabilities)

            # Update capability index. Registration order is preserved and used
            # by _select_server (first-registered wins), so a server registered
            # later cannot shadow an earlier server's capability for routing; a
            # collision is logged as a potential shadowing attempt.
            for capability in smcp_capabilities:
                if capability not in self.capability_index:
                    self.capability_index[capability] = []
                if self.capability_index[capability]:
                    logger.warning(
                        f"Capability {capability!r} already provided by "
                        f"{self.capability_index[capability][0]!r}; {config.server_id!r} "
                        f"also claims it (potential shadowing). Routing keeps the "
                        f"first-registered provider."
                    )
                self.capability_index[capability].append(config.server_id)

            # Expose bridged capabilities as native node capabilities so their
            # invocations inherit the SMCP security pipeline (Workstream A).
            self._register_bridged_capabilities(config, smcp_capabilities)

            logger.info(f"Registered MCP server: {config.name} with capabilities: {smcp_capabilities}")
            return True

        except Exception as e:
            logger.error(f"Failed to register MCP server {config.name}: {e}")
            # Roll back any partial state so nothing routes to this server.
            self.servers.pop(config.server_id, None)
            self.connection_pools.pop(config.server_id, None)
            if pool is not None:
                try:
                    await pool.close()
                except Exception:
                    pass
            return False
    
    async def _discover_server_capabilities(self, config: MCPServerConfig) -> List[str]:
        """Discover server capabilities through introspection"""
        try:
            # Send capability discovery request
            discovery_request = {
                "jsonrpc": "2.0",
                "id": str(uuid.uuid4()),
                "method": "mcp.capabilities",
                "params": {}
            }
            
            response = await self._send_request(config.server_id, discovery_request)
            
            if response and "result" in response:
                return response["result"].get("capabilities", [])
            
            # Return default capabilities based on server type
            if config.server_type == MCPServerType.MINDSDB:
                return ["mindsdb.predict", "mindsdb.query", "mindsdb.train"]
            elif config.server_type == MCPServerType.LANGCHAIN:
                return ["langchain.chain", "langchain.agent", "langchain.memory"]
            else:
                return ["mcp.execute", "mcp.store", "mcp.retrieve"]
                
        except Exception as e:
            logger.warning(f"Could not discover capabilities for {config.name}: {e}")
            return []
    
    async def execute_task(self, task: Dict[str, Any], capability: Optional[str] = None) -> Dict[str, Any]:
        """Execute a task on an appropriate MCP server (capability-routed)."""
        server_id = self._select_server(capability, task)
        if not server_id:
            return {
                "status": "error",
                "error": f"No MCP server available for capability: {capability}"
            }
        return await self._execute_on_server(server_id, task, capability)

    async def _execute_on_server(self, server_id: str, task: Dict[str, Any],
                                 capability: Optional[str] = None) -> Dict[str, Any]:
        """Send a task to a specific MCP server, with audit provenance.

        Note: the SMCP↔foreign-MCP hop is secured by TLS + bearer only — per-message
        SMCP crypto cannot apply to a non-SMCP server. Authorization/consent/output
        filtering happen on SMCP's own side via the native pipeline (Workstream A).
        """
        server_config = self.servers.get(server_id)
        if server_config is None:
            return {"status": "error", "error": f"Unknown MCP server: {server_id}"}

        self._audit({"event": "bridge_invoke", "server_id": server_id,
                     "capability": capability, "bridged": True, "status": "start"})

        if server_id in self.mcp_clients:
            arguments = task.get("arguments") if isinstance(task.get("arguments"), dict) else task
            try:
                value = await self._call_mcp_tool(server_id, capability or "", arguments)
            except Exception as e:
                self._audit({"event": "bridge_invoke", "server_id": server_id,
                             "capability": capability, "bridged": True, "status": "error"})
                return {"status": "error", "error": str(e), "server_id": server_id}
            self._audit({"event": "bridge_invoke", "server_id": server_id,
                         "capability": capability, "bridged": True, "status": "success"})
            return {"status": "completed", "result": value, "server_id": server_id,
                    "timestamp": datetime.now().isoformat()}

        mcp_request = self.protocol_adapter.translate_request(
            {"action": "execute_task", "task": task}, server_config)
        response = await self._send_request_with_retry(server_id, mcp_request)

        if not response:
            self._audit({"event": "bridge_invoke", "server_id": server_id,
                         "capability": capability, "bridged": True, "status": "error"})
            return {"status": "error",
                    "error": f"Failed to execute task on {server_config.name}"}

        result = self.protocol_adapter.translate_response(response, server_config)
        self._audit({"event": "bridge_invoke", "server_id": server_id,
                     "capability": capability, "bridged": True, "status": "success"})
        return result

    def _audit(self, event: Dict[str, Any]) -> None:
        """Emit a bridged-call audit event via the owning node, if attached."""
        node = getattr(self, "node", None)
        if node is not None and hasattr(node, "_emit_audit"):
            node._emit_audit(event)
    
    def _select_server(self, capability: Optional[str], task: Dict[str, Any]) -> Optional[str]:
        """Select appropriate server for task"""
        
        # If specific capability requested
        if capability and capability in self.capability_index:
            server_ids = self.capability_index[capability]
            # TODO: Add load balancing logic
            return server_ids[0] if server_ids else None
        
        # Check for server type hints in task
        if "server_type" in task:
            server_type = MCPServerType(task["server_type"])
            for server_id, config in self.servers.items():
                if config.server_type == server_type:
                    return server_id
        
        # Default to first available server
        return next(iter(self.servers.keys())) if self.servers else None
    
    async def _send_request_with_retry(self, server_id: str, request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Send request with retry logic"""
        config = self.servers[server_id]
        
        for attempt in range(config.max_retries):
            try:
                response = await self._send_request(server_id, request)
                if response:
                    return response
            except Exception as e:
                logger.warning(f"Request attempt {attempt + 1} failed for {config.name}: {e}")
                if attempt < config.max_retries - 1:
                    await asyncio.sleep(2 ** attempt)  # Exponential backoff
        
        return None
    
    async def _send_request(self, server_id: str, request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Send request to MCP server"""
        config = self.servers[server_id]
        pool = self.connection_pools[server_id]
        
        connection = await pool.acquire()
        
        try:
            if config.protocol == "ws":
                # WebSocket request
                await connection.send(json.dumps(request))
                response = await asyncio.wait_for(
                    connection.recv(),
                    timeout=config.timeout
                )
                return json.loads(response)
                
            elif config.protocol == "http":
                # HTTP request
                async with connection.post(
                    config.url,
                    json=request,
                    timeout=config.timeout
                ) as resp:
                    return await resp.json()

            elif config.protocol == "sse":
                # Server-Sent Events (e.g. MindsDB MCP): POST the JSON-RPC
                # request and read the first `data:` event off the stream.
                async with connection.post(
                    config.url,
                    json=request,
                    headers={"Accept": "text/event-stream"},
                    timeout=config.timeout,
                ) as resp:
                    content_type = resp.headers.get("Content-Type", "")
                    if "text/event-stream" not in content_type:
                        # Some servers answer a POST with a plain JSON body.
                        return await resp.json()
                    async for raw_line in resp.content:
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if line.startswith("data:"):
                            payload = line[len("data:"):].strip()
                            if payload and payload != "[DONE]":
                                return json.loads(payload)
                    return None

            else:
                logger.error(f"Unsupported protocol: {config.protocol}")
                return None
                
        except asyncio.TimeoutError:
            logger.error(f"Request timeout for {config.name}")
            return None
        except Exception as e:
            logger.error(f"Request failed for {config.name}: {e}")
            return None
        finally:
            await pool.release(connection)
    
    async def query_mindsdb(self, query: str, project: str = "default", model: str = "gpt-4") -> Dict[str, Any]:
        """Specialized method for MindDB queries"""
        
        # Find MindDB server
        mindsdb_server = None
        for server_id, config in self.servers.items():
            if config.server_type == MCPServerType.MINDSDB:
                mindsdb_server = config
                break
        
        if not mindsdb_server:
            return {"status": "error", "error": "No MindDB server registered"}
        
        # Create MindDB-specific request
        task = {
            "prompt": query,
            "model": model,
            "context": {"project": project}
        }
        
        return await self.execute_task(task, "mindsdb.predict")
    
    async def execute_langchain(self, chain_id: str, input_data: str, memory: Optional[Dict] = None) -> Dict[str, Any]:
        """Execute LangChain chain"""
        
        task = {
            "chain_id": chain_id,
            "prompt": input_data,
            "memory": memory or {},
            "server_type": "langchain"
        }
        
        return await self.execute_task(task, "langchain.chain")
    
    def get_registered_servers(self) -> List[Dict[str, Any]]:
        """Get list of registered servers"""
        return [config.to_dict() for config in self.servers.values()]
    
    def get_available_capabilities(self) -> Dict[str, List[str]]:
        """Get all available capabilities and their servers"""
        return dict(self.capability_index)
    
    async def health_check(self, server_id: str) -> bool:
        """Check health of specific server"""
        if server_id not in self.servers:
            return False
        client = self.mcp_clients.get(server_id)
        if client is not None:
            try:                                  # modern: server/discover; legacy: ping
                await client.request("server/discover" if client.modern else "ping", {})
                return True
            except Exception:
                return False

        health_request = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "mcp.health",
            "params": {}
        }
        
        response = await self._send_request(server_id, health_request)
        return response is not None and response.get("result", {}).get("status") == "healthy"
    
    async def close(self):
        """Close all connections"""
        for pool in self.connection_pools.values():
            await pool.close()
        for client in self.mcp_clients.values():
            await client.close()
        self.mcp_clients.clear()
        self.mcp_tools.clear()
        
        self.servers.clear()
        self.connection_pools.clear()
        self.capability_index.clear()


# Configuration presets for common MCP servers
MCP_SERVER_PRESETS = {
    "mindsdb": {
        "server_type": MCPServerType.MINDSDB,
        "protocol": "sse",  # Server-Sent Events for MCP
        "auth_type": "bearer",
        "capabilities": ["mindsdb.predict", "mindsdb.query", "mindsdb.train", "mindsdb.sql"],
        "timeout": 60,
        "metadata": {
            "description": "MindDB AI Database with MCP Protocol (SSE)",
            "version": "latest",
            "features": ["sql_ml", "time_series", "nlp", "mcp", "sse"]
        }
    },
    "langchain": {
        "server_type": MCPServerType.LANGCHAIN,
        "protocol": "ws",
        "auth_type": "bearer",
        "capabilities": ["langchain.chain", "langchain.agent", "langchain.memory"],
        "timeout": 30,
        "metadata": {
            "description": "LangChain Framework",
            "version": "0.1.0",
            "features": ["chains", "agents", "memory", "tools"]
        }
    },
    "openai_compatible": {
        "server_type": MCPServerType.OPENAI_COMPATIBLE,
        "protocol": "http",
        "auth_type": "bearer",
        "capabilities": ["completion", "embedding", "moderation"],
        "timeout": 30,
        "metadata": {
            "description": "OpenAI Compatible API",
            "version": "v1",
            "features": ["chat", "completion", "embedding"]
        }
    }
}


def _is_plaintext_loopback(url: str) -> bool:
    """True only for ws://http:// URLs pointing at loopback — a safe dev default.

    Remote plaintext URLs return False so enforce_secure_url() will reject them.
    """
    from urllib.parse import urlparse
    p = urlparse(url)
    return (p.scheme or "").lower() in ("ws", "http") and \
        p.hostname in ("localhost", "127.0.0.1", "::1")


def create_stdio_config(
    server_id: str,
    command: List[str],
    name: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    tools: Optional[List[str]] = None,
    timeout: int = 120,
    cwd: Optional[str] = None,
    inherit_env: bool = False,
) -> MCPServerConfig:
    """A local MCP server that speaks stdio (most do), launched by the bridge.

    `tools` optionally limits which of its tools are exposed (naming one it does not offer fails
    the registration). Example, lakesh (a DuckDB SQL CLI and MCP server) in read-only mode:

        create_stdio_config("lakesh", ["lakesh", "mcp", "--read-only"],
                            env={"LAKESH_CONFIG": "/path/to/config.toml"})
    """
    return MCPServerConfig(
        server_id=server_id, server_type=MCPServerType.CUSTOM, name=name or server_id,
        protocol="mcp-stdio", command=list(command), env=dict(env or {}),
        capabilities=list(tools or []), timeout=timeout, cwd=cwd, inherit_env=inherit_env,
        max_retries=1,
    )


def create_mindsdb_config(
    url: str = "http://localhost:47337/sse",
    api_key: str = "demo_key",
    project: str = "mindsdb",
    model: str = "gpt-4",
    name: str = "MindDB Server"
) -> MCPServerConfig:
    """Helper to create MindDB configuration"""
    
    preset = MCP_SERVER_PRESETS["mindsdb"]

    return MCPServerConfig(
        server_id=f"mindsdb_{uuid.uuid4().hex[:8]}",
        server_type=preset["server_type"],
        name=name,
        url=url,
        capabilities=preset["capabilities"],
        auth_type=preset["auth_type"],
        api_key=api_key,
        metadata=preset["metadata"],
        timeout=preset["timeout"],
        protocol=preset["protocol"],
        allow_insecure=_is_plaintext_loopback(url),
        mindsdb_project=project,
        mindsdb_model=model
    )


def create_langchain_config(
    url: str,
    auth_token: str,
    name: str = "LangChain Server"
) -> MCPServerConfig:
    """Helper to create LangChain configuration"""
    
    preset = MCP_SERVER_PRESETS["langchain"]
    
    return MCPServerConfig(
        server_id=f"langchain_{uuid.uuid4().hex[:8]}",
        server_type=preset["server_type"],
        name=name,
        url=url,
        capabilities=preset["capabilities"],
        auth_type=preset["auth_type"],
        auth_token=auth_token,
        metadata=preset["metadata"],
        timeout=preset["timeout"],
        protocol=preset["protocol"],
        allow_insecure=_is_plaintext_loopback(url)
    )


async def demo_mcp_bridge():
    """Demonstrate MCP Bridge functionality"""
    
    print("🌉 SMCP-MCP Bridge Demo")
    print("=" * 80)
    
    # Create bridge
    bridge = MCPBridge()
    
    # Example: Register MindDB server
    print("\n1️⃣ Registering MindDB Server...")
    mindsdb_config = create_mindsdb_config(
        url="http://localhost:47337/sse",  # MindDB MCP endpoint
        api_key="your_mindsdb_api_key",
        project="smcp_demo",
        model="gpt-4"
    )
    
    success = await bridge.register_server(mindsdb_config)
    if success:
        print("   ✅ MindDB server registered successfully")
        print(f"   📊 Capabilities: {mindsdb_config.capabilities}")
    else:
        print("   ❌ Failed to register MindDB server")
    
    # Example: Register LangChain server
    print("\n2️⃣ Registering LangChain Server...")
    langchain_config = create_langchain_config(
        url="ws://localhost:8080/langchain",
        auth_token="your_langchain_token"
    )
    
    success = await bridge.register_server(langchain_config)
    if success:
        print("   ✅ LangChain server registered successfully")
        print(f"   🔗 Capabilities: {langchain_config.capabilities}")
    else:
        print("   ❌ Failed to register LangChain server")
    
    # Show registered servers
    print("\n3️⃣ Registered MCP Servers:")
    servers = bridge.get_registered_servers()
    for server in servers:
        print(f"   • {server['name']} ({server['server_type']})")
        print(f"     URL: {server['url']}")
        print(f"     Capabilities: {', '.join(server['capabilities'])}")
    
    # Show capability mapping
    print("\n4️⃣ Available Capabilities:")
    capabilities = bridge.get_available_capabilities()
    for cap, servers in capabilities.items():
        print(f"   • {cap}: {', '.join(servers)}")
    
    # Example: Execute MindDB query
    print("\n5️⃣ Example: MindDB Query")
    result = await bridge.query_mindsdb(
        query="What are the key trends in AI for 2024?",
        project="smcp_demo",
        model="gpt-4"
    )
    
    if result["status"] == "completed":
        print("   ✅ Query successful")
        print(f"   📝 Response: {result.get('result', 'No response')[:200]}...")
    else:
        print(f"   ❌ Query failed: {result.get('error', 'Unknown error')}")
    
    # Example: Execute LangChain
    print("\n6️⃣ Example: LangChain Execution")
    result = await bridge.execute_langchain(
        chain_id="summarization_chain",
        input_data="Long document text here...",
        memory={"session_id": "demo_session"}
    )
    
    if result["status"] == "completed":
        print("   ✅ Chain execution successful")
        print(f"   📝 Result: {result.get('result', 'No result')[:200]}...")
    else:
        print(f"   ❌ Chain execution failed: {result.get('error', 'Unknown error')}")
    
    # Health check
    print("\n7️⃣ Health Checks:")
    for server_id in bridge.servers:
        healthy = await bridge.health_check(server_id)
        server_name = bridge.servers[server_id].name
        status = "✅ Healthy" if healthy else "❌ Unhealthy"
        print(f"   • {server_name}: {status}")
    
    # Cleanup
    await bridge.close()
    print("\n✅ MCP Bridge demo complete!")


if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.INFO)
    asyncio.run(demo_mcp_bridge())