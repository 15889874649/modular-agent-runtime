import subprocess, json, os, shutil, struct
class ToolRegistry:
    """工具注册中心: 工具以 name->callable 注册,统一 call() 返回结构化结果。"""
    def __init__(self): self.tools = {}
    def register(self, name, fn, description=""):
        self.tools[name] = {"fn": fn, "description": description}; return name
    def list(self): return [{"name": n, "description": t["description"]} for n, t in self.tools.items()]
    def call(self, name, **kw):
        if name not in self.tools: return {"ok": False, "error": f"未知工具 {name}"}
        try: return {"ok": True, "result": self.tools[name]["fn"](**kw)}
        except Exception as e: return {"ok": False, "error": str(e)[:300]}
class MCPClient:
    """通用 MCP 客户端适配器(stdio JSON-RPC): 启动任意 MCP server 命令,
    initialize -> tools/list -> tools/call。HTTP 传输预留同接口。"""
    def __init__(self, command): self.command = command; self.proc = None; self._id = 0
    def _rpc(self, method, params=None):
        self._id += 1
        req = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}}
        self.proc.stdin.write(json.dumps(req) + "\n"); self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line: raise RuntimeError("MCP server 无响应")
        return json.loads(line)
    def connect(self):
        self.proc = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True)
        r = self._rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                     "clientInfo": {"name": "agent-runtime", "version": "0.1"}})
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.proc.stdin.flush()
        return r.get("result", r)
    def list_tools(self):
        r = self._rpc("tools/list"); return r.get("result", {}).get("tools", [])
    def call_tool(self, name, arguments=None):
        r = self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
        return r.get("result", r)
    def close(self):
        if self.proc: self.proc.terminate(); self.proc = None
class Ears:
    """耳朵: ffprobe 客观检查 + 转写接口桩(接本地 ASR 或第三方 API 时实现 transcribe)。"""
    def probe(self, path):
        if not shutil.which("ffprobe"): return {"ok": False, "error": "ffprobe未安装"}
        r = subprocess.run(["ffprobe", "-v", "quiet", "-print_format", "json",
                            "-show_format", "-show_streams", path],
                           capture_output=True, text=True, timeout=60)
        if r.returncode != 0: return {"ok": False, "error": r.stderr[:300]}
        d = json.loads(r.stdout); fmt = d.get("format", {})
        return {"ok": True, "duration_s": float(fmt.get("duration", 0)),
                "format": fmt.get("format_name"),
                "streams": [s.get("codec_type") for s in d.get("streams", [])]}
    def transcribe(self, path, backend=None):
        if backend is None:
            return {"ok": False, "error": "转写未接入(预留: 本地ASR/第三方API)", "path": path}
        return backend(path)
class Eyes:
    """眼睛: 图片元数据(格式/尺寸,纯标准库) + 多模态理解接口桩。"""
    def metadata(self, path):
        try:
            with open(path, "rb") as f: head = f.read(32)
        except Exception as e: return {"ok": False, "error": str(e)[:200]}
        if head[:8] == b"\x89PNG\r\n\x1a\n" and len(head) >= 24:
            w, h = struct.unpack(">II", head[16:24]); return {"ok": True, "format": "png", "width": w, "height": h}
        if head[:2] == b"\xff\xd8": return {"ok": True, "format": "jpeg"}
        if head[:6] in (b"GIF87a", b"GIF89a"):
            w, h = struct.unpack("<HH", head[6:10]); return {"ok": True, "format": "gif", "width": w, "height": h}
        return {"ok": False, "error": "未知图片格式"}
    def inspect(self, image_path, prompt="", backend=None):
        meta = self.metadata(image_path)
        if backend is None:
            return {"ok": False, "error": "视觉理解未接入(预留: 多模态API/本地VLM)",
                    "path": image_path, "metadata": meta}
        return backend(image_path, prompt)
class Hands:
    """手: 受控执行器。文件动作限沙盒目录,命令限白名单,其余须框架批准。"""
    ALLOWED = {"echo", "noop"}
    def __init__(self, sandbox=None):
        self.sandbox = os.path.abspath(sandbox or os.path.join(os.path.dirname(__file__), "..", "sandbox"))
    def _inside(self, path):
        p = os.path.abspath(os.path.join(self.sandbox, path))
        return p if p.startswith(self.sandbox + os.sep) else None
    def write_file(self, path, content, approved=False):
        p = self._inside(path)
        if p is None and not approved: return {"ok": False, "error": "路径在沙盒外且未批准,已拦截"}
        p = p or os.path.abspath(path)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w", encoding="utf-8").write(content)
        return {"ok": True, "path": p, "bytes": len(content.encode())}
    def read_file(self, path, approved=False):
        p = self._inside(path)
        if p is None and not approved: return {"ok": False, "error": "路径在沙盒外且未批准,已拦截"}
        p = p or os.path.abspath(path)
        try: return {"ok": True, "content": open(p, encoding="utf-8").read()}
        except Exception as e: return {"ok": False, "error": str(e)[:200]}
    def execute(self, action, params=None, approved=False):
        if action not in self.ALLOWED and not approved:
            return {"ok": False, "error": f"动作 {action} 不在白名单且未批准,已拦截"}
        return {"ok": True, "action": action, "params": params or {}}
