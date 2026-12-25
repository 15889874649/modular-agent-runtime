#!/usr/bin/env python3
"""示例 MCP server(stdio): echo / add 两个工具,供 MCPClient 适配器自测与演示。"""
import sys, json
TOOLS=[{"name":"echo","description":"回声","inputSchema":{"type":"object","properties":{"text":{"type":"string"}}}},
       {"name":"add","description":"两数相加","inputSchema":{"type":"object","properties":{"a":{"type":"number"},"b":{"type":"number"}}}}]
for line in sys.stdin:
    try: req=json.loads(line)
    except Exception: continue
    m=req.get("method"); rid=req.get("id")
    if rid is None: continue
    if m=="initialize": result={"protocolVersion":"2025-03-26","capabilities":{},"serverInfo":{"name":"example","version":"0.1"}}
    elif m=="tools/list": result={"tools":TOOLS}
    elif m=="tools/call":
        p=req.get("params",{}); a=p.get("arguments",{})
        val=a.get("text","") if p.get("name")=="echo" else a.get("a",0)+a.get("b",0)
        result={"content":[{"type":"text","text":str(val)}],"isError":False}
    else: result={}
    sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":rid,"result":result})+"\n"); sys.stdout.flush()
