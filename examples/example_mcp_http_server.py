#!/usr/bin/env python3
"""示例 MCP server(HTTP 传输): echo / add 两个工具,供 MCPHttpClient 真调演示。
启动: python3 examples/example_mcp_http_server.py [port]  (默认 8766,绑 127.0.0.1)"""
import sys, json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
TOOLS = [{"name": "echo", "description": "回声", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}},
         {"name": "add", "description": "两数相加", "inputSchema": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}}}]
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, obj=None):
        body = json.dumps(obj).encode() if obj is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Mcp-Session-Id", "example-session")
        self.send_header("Content-Length", str(len(body))); self.end_headers()
        if body: self.wfile.write(body)
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        m, rid = req.get("method"), req.get("id")
        if rid is None: return self._send(202)
        if m == "initialize":
            result = {"protocolVersion": "2025-03-26", "capabilities": {},
                      "serverInfo": {"name": "example-http", "version": "0.1"}}
        elif m == "tools/list": result = {"tools": TOOLS}
        elif m == "tools/call":
            p = req.get("params", {}); a = p.get("arguments", {})
            if p.get("name") not in ("echo", "add"):
                return self._send(200, {"jsonrpc": "2.0", "id": rid, "error":
                                        {"code": -32602, "message": f"未知工具 {p.get('name')}"}})
            val = a.get("text", "") if p.get("name") == "echo" else a.get("a", 0) + a.get("b", 0)
            result = {"content": [{"type": "text", "text": str(val)}], "isError": False}
        else:
            return self._send(200, {"jsonrpc": "2.0", "id": rid, "error":
                                    {"code": -32601, "message": "未知方法"}})
        self._send(200, {"jsonrpc": "2.0", "id": rid, "result": result})
    def do_DELETE(self): self._send(200)
if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8766
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler); srv.daemon_threads = True
    print(f"example MCP HTTP server on http://127.0.0.1:{port}/mcp", flush=True)
    srv.serve_forever()
