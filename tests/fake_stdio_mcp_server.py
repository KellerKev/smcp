"""A minimal stdio MCP server for tests: newline-delimited JSON-RPC 2.0.

Tools: `echo` (returns its arguments), `fail` (isError result), `slow`
(sleeps `seconds`), `whoami` (reports env vars the bridge passed). tools/list
is paginated across two pages. Before answering `initialize` it writes a
non-JSON line to stdout (which a client must survive); after `initialized`
it sends the client a `roots/list` request (which a client must answer).
"""
import json
import os
import sys
import time

TOOLS = [
    {"name": "echo", "description": "echo", "inputSchema": {"type": "object"}},
    {"name": "fail", "description": "fail", "inputSchema": {"type": "object"}},
    {"name": "slow", "description": "slow", "inputSchema": {"type": "object"}},
    {"name": "whoami", "description": "env", "inputSchema": {"type": "object"}},
]
client_replies = []


def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def text(value):
    return {"content": [{"type": "text", "text": json.dumps(value)}]}


for line in sys.stdin:
    msg = json.loads(line)
    method, mid = msg.get("method"), msg.get("id")
    if method is None:                       # a reply to our roots/list
        client_replies.append(msg)
        continue
    if method == "initialize":
        print("this is not json", flush=True)
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": msg["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake", "version": "0"}}})
    elif method == "notifications/initialized":
        send({"jsonrpc": "2.0", "id": "srv-1", "method": "roots/list"})
    elif method == "ping":
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "tools/list":
        cursor = (msg.get("params") or {}).get("cursor")
        page = TOOLS[2:] if cursor == "p2" else TOOLS[:2]
        result = {"tools": page}
        if cursor != "p2":
            result["nextCursor"] = "p2"
        send({"jsonrpc": "2.0", "id": mid, "result": result})
    elif method == "tools/call":
        name = msg["params"]["name"]
        args = msg["params"].get("arguments") or {}
        if name == "echo":
            send({"jsonrpc": "2.0", "id": mid,
                  "result": {**text(args), "structuredContent": args}})
        elif name == "fail":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": "it broke"}], "isError": True}})
        elif name == "slow":
            time.sleep(float(args.get("seconds", 1)))
            send({"jsonrpc": "2.0", "id": mid, "result": text("done")})
        elif name == "whoami":
            send({"jsonrpc": "2.0", "id": mid, "result": text({
                "FAKE_TOKEN": os.environ.get("FAKE_TOKEN"),
                "BRIDGE_SECRET": os.environ.get("BRIDGE_SECRET"),
                "roots_reply": client_replies[:1]})})
        else:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32602, "message": f"unknown tool {name}"}})
    else:
        send({"jsonrpc": "2.0", "id": mid,
              "error": {"code": -32601, "message": "method not found"}})
