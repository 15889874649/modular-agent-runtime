import subprocess, json, os, shutil, struct, socket, base64, urllib.request, urllib.error
from .http_util import request_with_retry, HttpRequestError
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
    initialize -> tools/list -> tools/call。HTTP 传输见 MCPHttpClient(同接口)。"""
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
class MCPError(RuntimeError):
    """MCP HTTP 传输错误: HTTP 状态错误 / JSON-RPC error / 超时 / 连接失败 / 响应不可解析。"""
class MCPHttpClient:
    """通用 MCP 客户端适配器(HTTP 传输, JSON-RPC over HTTP POST, 标准库 urllib):
    与 MCPClient 同接口 connect/list_tools/call_tool/close。
    响应接受普通 JSON 与 SSE(text/event-stream 的 data: 行)两种;
    initialize 返回的 Mcp-Session-Id 与协商的 protocolVersion 会在后续请求透传;
    close() 按 Streamable HTTP 约定发 DELETE 终止会话(尽力而为,失败不抛)。
    headers 可传额外请求头(如 Authorization),只存实例内存、不落盘。"""
    def __init__(self, url, timeout=30, headers=None):
        self.url = url; self.timeout = timeout; self.headers = dict(headers or {})
        self._id = 0; self.session_id = None; self.protocol_version = None
    def _post(self, payload):
        body = json.dumps(payload).encode()
        req = urllib.request.Request(self.url, data=body, method="POST", headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream", **self.headers})
        if self.session_id: req.add_header("Mcp-Session-Id", self.session_id)
        if self.protocol_version: req.add_header("MCP-Protocol-Version", self.protocol_version)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                status, resp_headers, text = r.status, r.headers, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:200] if e.fp else ""
            raise MCPError(f"MCP HTTP {e.code}: {detail}") from e
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, OSError) as e:
            raise MCPError(f"MCP HTTP 请求失败/超时({self.timeout}s): {e}") from e
        sid = resp_headers.get("Mcp-Session-Id")
        if sid: self.session_id = sid
        return status, resp_headers.get("Content-Type", ""), text
    def _parse(self, text, content_type, req_id):
        text = text.strip()
        if not text: return None
        if "text/event-stream" in content_type or text.startswith(("event:", "data:")):
            msgs = []
            for line in text.splitlines():
                if line.startswith("data:"):
                    try: msgs.append(json.loads(line[5:].strip()))
                    except Exception: pass
            for m in msgs:
                if isinstance(m, dict) and m.get("id") == req_id: return m
            if msgs: return msgs[-1]
            raise MCPError("MCP HTTP SSE 响应无可解析 data 行")
        try: return json.loads(text)
        except Exception as e: raise MCPError(f"MCP HTTP 响应非 JSON: {text[:200]}") from e
    def _rpc(self, method, params=None, notify=False):
        payload = {"jsonrpc": "2.0", "method": method}
        if params is not None: payload["params"] = params
        req_id = None
        if not notify:
            self._id += 1; req_id = self._id; payload["id"] = req_id
        _, content_type, text = self._post(payload)
        if notify: return None  # 通知无响应体(202/204/空)即成功
        msg = self._parse(text, content_type, req_id)
        if not isinstance(msg, dict): raise MCPError(f"MCP HTTP 响应异常: {text[:200]}")
        if msg.get("error"):
            err = msg["error"]
            raise MCPError(f"MCP JSON-RPC 错误 {err.get('code')}: {err.get('message')}")
        if msg.get("id") is not None and msg["id"] != req_id:
            raise MCPError(f"MCP HTTP 响应 id 不匹配: 期望 {req_id}, 收到 {msg['id']}")
        return msg.get("result", {})
    def connect(self):
        r = self._rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                     "clientInfo": {"name": "agent-runtime", "version": "0.1"}})
        self.protocol_version = r.get("protocolVersion") or self.protocol_version
        self._rpc("notifications/initialized", notify=True)
        return r
    def list_tools(self):
        return self._rpc("tools/list").get("tools", [])
    def call_tool(self, name, arguments=None):
        return self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
    def close(self):
        if not self.session_id: return
        req = urllib.request.Request(self.url, method="DELETE", headers=dict(self.headers))
        req.add_header("Mcp-Session-Id", self.session_id)
        try: urllib.request.urlopen(req, timeout=self.timeout).close()
        except Exception: pass  # 会话终止尽力而为,服务端不支持 DELETE 也不报错
        self.session_id = None
class Ears:
    """耳朵: ffprobe 客观检查 + faster-whisper 可选转写后端。
    config: {model(默认tiny), device(默认cpu), compute_type(默认int8), language(默认None自动检测)}
    faster-whisper 装了才用(模型懒加载缓存);没装降级返回 ready=False 如实报未就绪,不假装转写。
    transcribe(path, backend=callable) 仍可注入任意后端。"""
    def __init__(self, config=None):
        self.config = config or {}; self._model = None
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
    def _api_key(self):
        return self.config.get("api_key") or os.environ.get(
            self.config.get("api_key_env", "AGENT_EARS_API_KEY"))
    def _api_configured(self):
        return bool(self.config.get("base_url") and self.config.get("model"))
    def transcribe_ready(self):
        if self._api_configured():
            if self._api_key():
                return {"ready": True, "backend": "api-transcriptions",
                        "model": self.config["model"]}
            return {"ready": False, "backend": "api-transcriptions",
                    "error": "耳朵专用模型未配置API密钥,未调用"}
        if self._import_fw():
            return {"ready": True, "backend": "faster-whisper",
                    "model": self.config.get("model", "tiny")}
        hint = ("转写时会自动安装 faster-whisper 并下载模型(首次较慢)"
                if self.config.get("auto_install") else
                "pip install faster-whisper 后可用")
        return {"ready": False, "backend": "faster-whisper",
                "error": f"faster-whisper 未安装,转写未就绪({hint})"}
    def _transcribe_api(self, path, language=None):
        """OpenAI 兼容 /audio/transcriptions(multipart 上传),专用模型模式。"""
        import mimetypes, uuid
        key = self._api_key()
        if not key:
            return {"ok": False, "ready": False, "backend": "api-transcriptions",
                    "error": "耳朵专用模型未配置API密钥,未调用", "path": path}
        boundary = "----agentears" + uuid.uuid4().hex
        fields = [("model", self.config["model"]), ("response_format", "verbose_json")]
        if language or self.config.get("language"):
            fields.append(("language", language or self.config["language"]))
        body = b""
        for name, value in fields:
            body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                     f"name=\"{name}\"\r\n\r\n{value}\r\n").encode()
        mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                 f"filename=\"{os.path.basename(path)}\"\r\n"
                 f"Content-Type: {mime}\r\n\r\n").encode()
        body += open(path, "rb").read() + f"\r\n--{boundary}--\r\n".encode()
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}",
                   "Authorization": f"Bearer {key}",
                   **((self.config.get("extra") or {}).get("headers") or {})}
        try:
            resp, attempts = request_with_retry(
                __import__("agent_runtime.llm",fromlist=["normalize_base_url"]).normalize_base_url(self.config["base_url"]) + "/audio/transcriptions",
                body, headers, timeout=self.config.get("timeout", 180),
                max_retries=self.config.get("max_retries", 1),
                backoff_s=self.config.get("retry_backoff_s", 0.5))
            with resp: data = json.load(resp)
        except HttpRequestError as e:
            return {"ok": False, "ready": True, "backend": "api-transcriptions",
                    "error": f"转写API调用失败({e.attempts}次尝试): {str(e)[:200]}",
                    "path": path, "attempts": e.attempts}
        except Exception as e:
            return {"ok": False, "ready": True, "backend": "api-transcriptions",
                    "error": f"转写API响应异常: {str(e)[:200]}", "path": path}
        segs = [{"start": s.get("start"), "end": s.get("end"),
                 "text": (s.get("text") or "").strip()}
                for s in (data.get("segments") or []) if isinstance(s, dict)]
        return {"ok": True, "ready": True, "backend": "api-transcriptions",
                "model": self.config["model"], "path": path,
                "text": data.get("text", ""), "segments": segs,
                "language": data.get("language"),
                "duration_s": data.get("duration"), "attempts": attempts}
    def _venv_dir(self):
        return self.config.get("venv_dir") or os.path.join(
            os.path.expanduser("~"), ".cache", "modular-agent", "ears-venv")
    def _import_fw(self):
        """导入 faster_whisper;系统没装时找自动安装的 venv site-packages。"""
        try:
            import faster_whisper  # noqa
            return True
        except Exception:
            pass
        import glob, sys
        for sp in glob.glob(os.path.join(self._venv_dir(), "lib", "python*",
                                         "site-packages")):
            if sp not in sys.path: sys.path.insert(0, sp)
            try:
                import faster_whisper  # noqa
                return True
            except Exception:
                continue
        return False
    def _install(self):
        """自动安装 faster-whisper(真完成,不让用户手动装):
        先 pip 直装;Debian/Ubuntu PEP668 拦截时自动建 venv 装并挂到 sys.path。"""
        import sys, importlib
        cb = self.config.get("status_cb")
        if cb:
            try: cb("正在安装语音识别 faster-whisper(首次较慢)…")
            except Exception: pass
        timeout = int(self.config.get("install_timeout", 900))
        def _pip(py):
            return subprocess.run(
                [py, "-m", "pip", "install", "--quiet",
                 "--disable-pip-version-check", "faster-whisper", "av>=12,<14"],
                capture_output=True, text=True, timeout=timeout)
        try:
            r = _pip(sys.executable)
            if r.returncode == 0:
                importlib.invalidate_caches()
                if self._import_fw(): return {"ok": True, "installed": True}
            err = (r.stderr or r.stdout or "")
            if "externally-managed" not in err and "PEP 668" not in err:
                return {"ok": False, "error":
                        f"自动安装 faster-whisper 失败(pip 退出码{r.returncode}): {err.strip()[-300:]}"}
            # PEP668:建专用 venv 再装
            venv = self._venv_dir()
            vpy = os.path.join(venv, "bin", "python")
            if not os.path.exists(vpy):
                os.makedirs(os.path.dirname(venv), exist_ok=True)
                rv = subprocess.run([sys.executable, "-m", "venv", venv],
                                    capture_output=True, text=True, timeout=300)
                if rv.returncode != 0:
                    return {"ok": False, "error": "自动安装失败:创建 venv 失败"
                            f"(可能缺 python3-venv): {(rv.stderr or '').strip()[-250:]}"}
            r2 = _pip(vpy)
            if r2.returncode != 0:
                return {"ok": False, "error": "自动安装 faster-whisper 失败"
                        f"(venv pip 退出码{r2.returncode}): {(r2.stderr or '').strip()[-300:]}"}
            importlib.invalidate_caches()
            if self._import_fw():
                return {"ok": True, "installed": True, "venv": venv}
            return {"ok": False, "error": "faster-whisper 已装入 venv 但导入失败,可能需重启服务"}
        except Exception as e:
            return {"ok": False, "error": f"自动安装 faster-whisper 失败: {str(e)[:200]}"}
    def _load_model(self):
        if self._model is None:
            from faster_whisper import WhisperModel
            self._model = WhisperModel(self.config.get("model", "tiny"),
                device=self.config.get("device", "cpu"),
                compute_type=self.config.get("compute_type", "int8"))
        return self._model
    def transcribe(self, path, backend=None, language=None):
        if backend is not None: return backend(path)
        if not os.path.isfile(path):
            return {"ok": False, "ready": self.transcribe_ready()["ready"],
                    "error": f"音频文件不存在: {path}", "path": path}
        if self._api_configured():
            return self._transcribe_api(path, language=language)
        ready = self.transcribe_ready()
        installed_now = False
        if not ready["ready"] and self.config.get("auto_install"):
            inst = self._install()  # 真安装,不只列计划
            if not inst.get("ok"):
                return {"ok": False, "ready": False, "backend": "faster-whisper",
                        "error": inst["error"], "path": path, "probe": self.probe(path)}
            installed_now = True
            ready = self.transcribe_ready()
        if not ready["ready"]:
            return {"ok": False, "ready": False, "backend": "faster-whisper",
                    "error": ready["error"], "path": path, "probe": self.probe(path)}
        try:
            segments, info = self._load_model().transcribe(
                path, language=language or self.config.get("language"), beam_size=5)
            segs = [{"start": round(s.start, 3), "end": round(s.end, 3),
                     "text": s.text.strip()} for s in segments]
        except Exception as e:
            msg = str(e)
            if self.config.get("auto_install") and "metadata_errors" in msg:
                # av 版本不兼容:自动修复依赖版本(已加载的旧 av 需重启服务生效)
                inst = self._install()
                return {"ok": False, "ready": True, "backend": "faster-whisper",
                        "error": "转写依赖 av 版本不兼容,已自动修复为兼容版本,"
                                 "请重启服务后重新发送音频即可转写。"
                                 if inst.get("ok") else
                                 f"转写依赖 av 版本不兼容且自动修复失败: {inst.get('error','')[:200]}",
                        "path": path}
            return {"ok": False, "ready": True, "backend": "faster-whisper",
                    "error": f"转写失败: {msg[:250]}", "path": path}
        return {"ok": True, "ready": True, "backend": "faster-whisper",
                "installed_now": installed_now,
                "model": self.config.get("model", "tiny"), "path": path,
                "text": "".join(s["text"] for s in segs), "segments": segs,
                "language": getattr(info, "language", None),
                "language_probability": getattr(info, "language_probability", None),
                "duration_s": getattr(info, "duration", None)}
class Eyes:
    """眼睛: 图片元数据(格式/尺寸,纯标准库) + OpenAI兼容多模态 vision 理解。
    config: {base_url, model, api_key_env(默认AGENT_EYES_API_KEY), timeout,
             max_retries(默认2), retry_backoff_s(默认0.5)}
    inspect(path或http(s)URL, prompt): 本地图转 base64 data URL,远程图直传 URL;
    无 config/无密钥如实报未接入/未配置,不调用。backend=callable 可注入任意后端。"""
    MIME = {b"\x89PNG": "image/png", b"\xff\xd8": "image/jpeg",
            b"GIF8": "image/gif", b"RIFF": "image/webp"}
    def __init__(self, config=None): self.config = config or {}
    def browse(self, url, timeout=None, max_chars=None):
        """内置浏览器工具:打开 URL 抓取正文(静态 HTML,不执行 JS/无登录态)。"""
        from .browser import BrowserTool
        return BrowserTool(self.config.get("browser") or {}).fetch(
            url, timeout=timeout, max_chars=max_chars)
    fetch_url = browse
    def metadata(self, path):
        try:
            with open(path, "rb") as f: head = f.read(32)
        except Exception as e: return {"ok": False, "error": str(e)[:200]}
        if head[:8] == b"\x89PNG\r\n\x1a\n" and len(head) >= 24:
            w, h = struct.unpack(">II", head[16:24]); return {"ok": True, "format": "png", "width": w, "height": h}
        if head[:2] == b"\xff\xd8": return {"ok": True, "format": "jpeg"}
        if head[:6] in (b"GIF87a", b"GIF89a"):
            w, h = struct.unpack("<HH", head[6:10]); return {"ok": True, "format": "gif", "width": w, "height": h}
        if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            return {"ok": True, "format": "webp"}
        return {"ok": False, "error": "未知图片格式"}
    def _image_url(self, image_path):
        if image_path.startswith(("http://", "https://")): return image_path, None
        meta = self.metadata(image_path)
        data = open(image_path, "rb").read()
        mime = next((m for sig, m in self.MIME.items() if data.startswith(sig)), "image/png")
        return f"data:{mime};base64," + base64.b64encode(data).decode(), meta
    def inspect(self, image_path, prompt="", backend=None):
        if backend is not None: return backend(image_path, prompt)
        meta = None if image_path.startswith(("http://", "https://")) else self.metadata(image_path)
        if not self.config.get("base_url") or not self.config.get("model"):
            return {"ok": False, "error": "视觉理解未接入(配置 eyes.base_url/model 后可用)",
                    "path": image_path, "metadata": meta}
        key = self.config.get("api_key") or os.environ.get(self.config.get("api_key_env", "AGENT_EYES_API_KEY"))
        if not key:
            return {"ok": False, "error": "未配置眼睛API密钥环境变量,未调用",
                    "path": image_path, "metadata": meta}
        try: url, meta = self._image_url(image_path)
        except Exception as e:
            return {"ok": False, "error": f"读图失败: {str(e)[:200]}", "path": image_path, "metadata": meta}
        body = json.dumps({"model": self.config["model"], "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt or "描述这张图片的内容、文字与关键细节。"},
            {"type": "image_url", "image_url": {"url": url}}]}]}).encode()
        try:
            resp, attempts = request_with_retry(
                __import__("agent_runtime.llm",fromlist=["normalize_base_url"]).normalize_base_url(self.config["base_url"]) + "/chat/completions", body,
                {"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                 **((self.config.get("extra") or {}).get("headers") or {})},
                timeout=self.config.get("timeout", 120),
                max_retries=self.config.get("max_retries", 2),
                backoff_s=self.config.get("retry_backoff_s", 0.5))
            with resp: data = json.load(resp)
            content = data["choices"][0]["message"]["content"]
            if isinstance(content, list):  # 部分兼容实现返回分段 content
                content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
        except HttpRequestError as e:
            return {"ok": False, "error": f"视觉API调用失败({e.attempts}次尝试): {str(e)[:200]}",
                    "path": image_path, "metadata": meta, "attempts": e.attempts}
        except Exception as e:
            return {"ok": False, "error": f"视觉API响应异常: {str(e)[:200]}",
                    "path": image_path, "metadata": meta}
        return {"ok": True, "description": content, "model": self.config["model"],
                "path": image_path, "metadata": meta, "attempts": attempts,
                "usage": data.get("usage")}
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
