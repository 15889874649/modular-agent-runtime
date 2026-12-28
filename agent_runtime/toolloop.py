"""执行工具循环: 执行模型多步调用工具完成任务(写项目/跑测试/修bug)。

协议(模型每轮只输出一个 JSON):
  {"action":"tool","tool":"write_file","args":{...}}
  {"action":"done","ok":true,"note":"...","output":"..."}
也兼容 OpenAI 原生 tool_calls。工具全部限定在工作区域内:
read_file/write_file/edit_file/list_dir/search_code/shell/browser_fetch/
process_list/process_kill。shell 复用 ShellTool(白名单/超时/杀进程组)。
步数上限+任务预算+停止信号三重停损;每步留痕 steps。
"""
import json, os, re, time

TOOL_SPECS = [
 {"name":"read_file","args":"{path}","desc":"读工作区域内文件(截断60k字符)"},
 {"name":"write_file","args":"{path,content}","desc":"写/覆盖文件,自动建目录;写前自动快照原内容,变更可回滚"},
 {"name":"edit_file","args":"{path,old,new}","desc":"精确替换一段文本(old 须唯一出现);写前自动快照,变更可回滚"},
 {"name":"list_dir","args":"{path?}","desc":"列目录"},
 {"name":"search_code","args":"{query,path?}","desc":"在工作区域内搜文本,返回文件:行"},
 {"name":"shell","args":"{command,cwd?,timeout?}","desc":"跑本机命令(字符串支持管道/&&/重定向;完全访问时可操作系统任意路径,系统巡查命令免批准;shell 任意操作无快照,不可回滚,改文件优先 write_file/edit_file)"},
 {"name":"browser_fetch","args":"{url}","desc":"抓取网页文本"},
 {"name":"process_list","args":"{}","desc":"列后台进程"},
 {"name":"process_kill","args":"{job_id}","desc":"终止后台进程"},
 {"name":"inspect_image","args":"{path,prompt?}","desc":"眼睛看图(工作区域内图片)"},
 {"name":"transcribe_audio","args":"{path}","desc":"耳朵转写音频(工作区域内)"},
 {"name":"mcp_call","args":"{server,tool,arguments?}","desc":"调用已配置 MCP 服务器的工具(server=配置名;先 mcp_list 看可用)"},
 {"name":"mcp_list","args":"{server?}","desc":"列已配置 MCP 服务器及其工具"},
 {"name":"browser_act","args":"{url,actions?}","desc":"内置浏览器真操作(需宿主机装 playwright;actions=[{type:goto/click/click_text/fill/press/scroll/wait/screenshot,url?,text?,selector?,value?,key?}],screenshot 存工作区域并登记产物);未装如实报"},
]

class ToolBox:
    """工作区域限定的工具集。root=激活工作区域路径;permission=read/ask/full。"""
    def __init__(self, root, shell=None, browser=None, permission="ask", eyes=None, ears=None,
                 mcp_servers=None, snapshot_hook=None, workspace_id=None, task_id=None):
        self.root = os.path.realpath(root)
        os.makedirs(self.root, exist_ok=True)
        self.shell = shell; self.browser = browser; self.eyes = eyes; self.ears = ears
        self.mcp_servers = list(mcp_servers or [])  # [{name,transport,command,url}] P2 运行时接入
        self.permission = permission or "ask"
        self.written = []
        # 写前快照钩子:hook(workspace_id,task_id,abs_path)->变更dict(artifacts.
        # record_file_write);无钩子/无 task_id 时不快照(如实无变更记录)
        self.snapshot_hook = snapshot_hook
        self.workspace_id = workspace_id; self.task_id = task_id
        self.file_changes = []  # [{path,change_id,rollbackable,rollback_note}]
    def _inside(self, path):
        p = path if os.path.isabs(path or "") else os.path.join(self.root, path or ".")
        p = os.path.realpath(p)
        if self.permission == "full":
            return p  # 完全访问=系统级:绝对路径直达,不限工作区域
        if p != self.root and not p.startswith(self.root + os.sep):
            raise ValueError(f"路径在工作区域外,已拦截: {path}")
        return p
    def _writable(self):
        if self.permission == "read":
            raise ValueError("工作区域为只读权限,写操作已拦截")
    def call(self, name, args):
        args = args or {}
        try:
            fn = getattr(self, "t_" + name, None)
            if fn is None: return {"ok": False, "error": f"未知工具 {name}"}
            return fn(args)
        except Exception as e:
            return {"ok": False, "error": str(e)[:400]}
    def t_read_file(self, a):
        p = self._inside(a["path"])
        txt = open(p, encoding="utf-8", errors="replace").read()
        return {"ok": True, "path": os.path.relpath(p, self.root),
                "content": txt[:60000], "truncated": len(txt) > 60000}
    def _snapshot_before(self, p):
        """落盘前快照+登记变更;钩子失败不阻断写入,如实标不可回滚。"""
        if not self.snapshot_hook or not self.task_id: return None
        try:
            ch = self.snapshot_hook(self.workspace_id or "default", self.task_id, p)
            info = {"change_id": ch.get("id"),
                    "rollbackable": bool(ch.get("rollbackable")),
                    "rollback_note": ch.get("rollback_note") or ""}
        except Exception as e:
            info = {"change_id": None, "rollbackable": False,
                    "rollback_note": f"快照登记失败,不可回滚: {str(e)[:160]}"}
        rel = os.path.relpath(p, self.root)
        if not any(x["path"] == rel for x in self.file_changes):
            self.file_changes.append({"path": rel, **info})
        return info
    def t_write_file(self, a):
        self._writable(); p = self._inside(a["path"])
        if os.path.isdir(p): raise ValueError(f"目标是目录,不能写文件: {a['path']}")
        snap = self._snapshot_before(p)
        os.makedirs(os.path.dirname(p) or self.root, exist_ok=True)
        content = str(a.get("content") or "")
        open(p, "w", encoding="utf-8").write(content)
        rel = os.path.relpath(p, self.root)
        if rel not in self.written: self.written.append(rel)
        return {"ok": True, "path": rel, "bytes": len(content.encode()),
                **({"snapshot": snap} if snap else {})}
    def t_edit_file(self, a):
        self._writable(); p = self._inside(a["path"])
        txt = open(p, encoding="utf-8").read(); old = str(a.get("old") or "")
        if not old or txt.count(old) != 1:
            return {"ok": False, "error": f"old 须唯一出现(实际{txt.count(old)}次)"}
        snap = self._snapshot_before(p)
        open(p, "w", encoding="utf-8").write(txt.replace(old, str(a.get("new") or "")))
        rel = os.path.relpath(p, self.root)
        if rel not in self.written: self.written.append(rel)
        return {"ok": True, "path": rel, **({"snapshot": snap} if snap else {})}
    def t_list_dir(self, a):
        p = self._inside(a.get("path") or ".")
        items = []
        for n in sorted(os.listdir(p))[:200]:
            full = os.path.join(p, n)
            items.append({"name": n, "dir": os.path.isdir(full),
                          "size": os.path.getsize(full) if os.path.isfile(full) else None})
        return {"ok": True, "path": os.path.relpath(p, self.root), "items": items}
    def t_search_code(self, a):
        q = str(a.get("query") or ""); base = self._inside(a.get("path") or ".")
        if not q: return {"ok": False, "error": "query 为空"}
        hits = []
        for dp, dns, fns in os.walk(base):
            dns[:] = [d for d in dns if d not in (".git", "__pycache__", "node_modules")]
            for fn in fns:
                fp = os.path.join(dp, fn)
                if os.path.getsize(fp) > 512000: continue
                try: lines = open(fp, encoding="utf-8", errors="ignore").readlines()
                except Exception: continue
                for i, line in enumerate(lines, 1):
                    if q in line:
                        hits.append(f"{os.path.relpath(fp,self.root)}:{i}:{line.strip()[:160]}")
                        if len(hits) >= 80: return {"ok": True, "hits": hits, "truncated": True}
        return {"ok": True, "hits": hits}
    def t_shell(self, a):
        cmd = a.get("command")
        if self.permission == "read" and not a.get("approved"):
            prog = str(cmd or "").strip().split(" ")[0].split("/")[-1]
            if prog not in ("ls","cat","grep","rg","pwd","head","tail","wc","git","python3",
                            "uname","uptime","free","df","ps","hostname","whoami","date"):
                return {"ok": False, "error": "只读工作区域,shell 写命令已拦截"}
        if self.shell is None: return {"ok": False, "error": "shell 工具未接入"}
        from .shelltool import ShellError, DEFAULT_ALLOWED
        full = self.permission == "full"
        # 管道/&&/重定向:完全访问直接 shell 执行;ask 时各段都在白名单也直跑不问
        use_shell = isinstance(cmd, str) and bool(re.search(r"[|;&<>]|\$\(|`", cmd))
        approved = bool(a.get("approved")) or full
        if use_shell and not approved:
            segs = re.split(r"\|\||&&|[|;]", cmd)
            progs = []
            for seg in segs:
                seg = seg.strip().lstrip("(").strip()
                if seg: progs.append(seg.split(" ")[0].split("/")[-1])
            if progs and all(x in DEFAULT_ALLOWED for x in progs) and ">" not in cmd:
                approved = True
        try:
            r = self.shell.run(cmd, cwd=a.get("cwd"),
                               timeout=a.get("timeout"), approved=approved,
                               shell=use_shell, work_root=self.root,
                               allow_outside_cwd=full)
        except ShellError as e:
            return {"ok": False, "error": e.message, "needs_approval": e.needs_approval}
        return {"ok": r.get("exit_code") == 0, "rollbackable": False,
                "rollback_note": "shell 任意操作无快照,不可回滚",
                **{k: r.get(k) for k in
                ("exit_code","stdout","stderr","timed_out","stdout_truncated","cwd")}}
    def t_browser_fetch(self, a):
        if self.browser is None: return {"ok": False, "error": "浏览器未接入"}
        try:
            r = self.browser.fetch(str(a.get("url") or ""))
            return {"ok": True, "title": r.get("title",""), "url": r.get("final_url",""),
                    "text": (r.get("text") or "")[:20000]}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}
    def t_process_list(self, a):
        if self.shell is None: return {"ok": False, "error": "shell 工具未接入"}
        return {"ok": True, "jobs": self.shell.list_jobs()}
    def t_process_kill(self, a):
        if self.shell is None: return {"ok": False, "error": "shell 工具未接入"}
        try: return {"ok": True, "job": self.shell.kill(str(a.get("job_id") or ""))}
        except Exception as e: return {"ok": False, "error": str(e)[:200]}

    def t_inspect_image(self, a):
        if self.eyes is None: return {"ok": False, "error": "眼睛未接入"}
        return self.eyes.inspect(self._inside(a["path"]), a.get("prompt") or "")
    def t_transcribe_audio(self, a):
        if self.ears is None: return {"ok": False, "error": "耳朵未接入"}
        return self.ears.transcribe(self._inside(a["path"]))
    def _mcp_client(self, name):
        cfg = next((x for x in self.mcp_servers if x.get("name") == name), None)
        if cfg is None:
            raise ValueError(f"MCP 服务器未配置: {name}(已配置:{[x.get('name') for x in self.mcp_servers]})")
        from .adapters import MCPClient, MCPHttpClient
        import shlex
        if cfg.get("transport") == "http":
            return MCPHttpClient(cfg.get("url") or "")
        cmd = cfg.get("command") or ""
        return MCPClient(shlex.split(cmd) if isinstance(cmd, str) else list(cmd))
    def t_mcp_list(self, a):
        if not self.mcp_servers:
            return {"ok": False, "error": "未配置 MCP 服务器(设置/接口 POST /mcp 添加后 Agent 可自主调用)"}
        names = [a["server"]] if a.get("server") else [x.get("name") for x in self.mcp_servers]
        out = {}
        for name in names:
            cli = self._mcp_client(name)
            try:
                cli.connect()
                out[name] = [{"name": t.get("name"), "description": (t.get("description") or "")[:200]}
                             for t in cli.list_tools()]
            finally:
                try: cli.close()
                except Exception: pass
        return {"ok": True, "servers": out}
    def t_mcp_call(self, a):
        if self.permission == "read":
            return {"ok": False, "error": "只读权限,MCP 调用已拦截(可能有副作用)"}
        cli = self._mcp_client(str(a.get("server") or ""))
        try:
            cli.connect()
            r = cli.call_tool(str(a.get("tool") or ""), a.get("arguments") or {})
        finally:
            try: cli.close()
            except Exception: pass
        return {"ok": not (isinstance(r, dict) and r.get("isError")),
                "server": a.get("server"), "tool": a.get("tool"), "result": r}
    def t_browser_act(self, a):
        """完整浏览器自动化:宿主机装了 playwright 才真跑(JS/点击/填表);
        没装如实报未就绪并给安装命令,不拿静态抓取冒充。"""
        try:
            from playwright.sync_api import sync_playwright
        except Exception:
            return {"ok": False, "error": "完整浏览器自动化未就绪:宿主机未装 playwright"
                    "(pip install playwright && playwright install chromium);"
                    "静态抓取可用 browser_fetch"}
        url = str(a.get("url") or "")
        if url and not url.startswith(("http://", "https://")):
            url = "https://" + url
        if not url.startswith(("http://", "https://")):
            return {"ok": False, "error": "url 须 http(s)"}
        steps = []; shot = None
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.goto(url, timeout=30000)
                for act in (a.get("actions") or [])[:20]:
                    t = act.get("type")
                    try:
                        if t == "goto" and act.get("url"):
                            page.goto(str(act["url"]), timeout=30000)
                        elif t == "click" and act.get("selector"):
                            page.click(act["selector"], timeout=10000)
                        elif t == "click_text" and act.get("text"):
                            page.get_by_text(str(act["text"]), exact=False).first.click(timeout=10000)
                        elif t == "fill" and act.get("selector"):
                            page.fill(act["selector"], str(act.get("value") or ""), timeout=10000)
                        elif t == "press":
                            page.keyboard.press(str(act.get("key") or "Enter"))
                        elif t == "scroll":
                            page.mouse.wheel(0, int(act.get("dy") or 600))
                            page.wait_for_timeout(400)
                        elif t == "wait":
                            page.wait_for_timeout(min(10000, int(act.get("ms") or 1000)))
                        elif t == "screenshot":
                            d = os.path.join(self.root, "browser-shots")
                            os.makedirs(d, exist_ok=True)
                            fn = "browser-%d.png" % int(time.time() * 1000)
                            page.screenshot(path=os.path.join(d, fn))
                            shot = os.path.join("browser-shots", fn)
                            if shot not in self.written: self.written.append(shot)
                        else:
                            steps.append({"action": t, "ok": False, "error": "不支持的动作"})
                            continue
                        steps.append({"action": t, "ok": True, "url": page.url})
                    except Exception as e:
                        steps.append({"action": t, "ok": False, "error": str(e)[:200]})
                text = page.inner_text("body")[:20000]
                links = page.eval_on_selector_all(
                    "a[href]", "els=>els.slice(0,50).map(e=>({text:(e.innerText||'').trim().slice(0,80),url:e.href}))")
                return {"ok": True, "url": page.url, "title": page.title(),
                        "text": text, "links": links, "steps": steps,
                        **({"screenshot": shot} if shot else {})}
            finally:
                browser.close()

_TOOL_JSON_RE = re.compile(
    r'\{\s*"(?:action|tool)"\s*:\s*"(?:tool|shell|write_file|read_file|edit_file|'
    r'list_dir|search_code|browser_fetch|process_list|process_kill|inspect_image|'
    r'transcribe_audio)"|\{"action"\s*:\s*"tool"')

def looks_like_tool_call(txt):
    """文本是否像原始工具调用 JSON(绝不能当任务结果展示给用户)。"""
    t = (txt or "").strip()
    return bool(_TOOL_JSON_RE.search(t)) and ('"args"' in t or '"tool"' in t)

_TOOL_HUMAN = {"shell": "运行命令", "write_file": "写文件", "edit_file": "修改文件",
    "read_file": "读文件", "list_dir": "查看目录", "search_code": "搜索代码",
    "browser_fetch": "抓取网页", "process_list": "查看进程", "process_kill": "终止进程",
    "inspect_image": "看图片", "transcribe_audio": "转写音频",
    "mcp_call": "调用 MCP 工具", "mcp_list": "查看 MCP 工具",
    "browser_act": "浏览器自动化"}

def steps_summary(steps):
    parts = []
    for st in steps or []:
        name = _TOOL_HUMAN.get(st.get("tool"), st.get("tool") or "操作")
        if not parts or parts[-1] != name: parts.append(name)
    return "、".join(parts)

def humanize_result(text, steps=None):
    """结果转人话:原始工具 JSON/命令绝不露给用户,换成步骤摘要。"""
    t = str(text or "").strip()
    if not t:
        summ = steps_summary(steps)
        return f"已完成:{summ}。详细过程见任务详情。" if summ else ""
    if looks_like_tool_call(t):
        summ = steps_summary(steps)
        return (f"已执行:{summ}。详细过程见任务详情。" if summ
                else "操作已执行,详细过程见任务详情。")
    # 去掉夹杂的工具 JSON 代码块
    t = re.sub(r"```(?:json)?\s*\{[^`]*?\"action\"\s*:\s*\"tool\"[^`]*?```",
               "(操作过程见任务详情)", t, flags=re.S)
    return t

def _loads_repair(txt):
    """容错 JSON:字面换行/尾逗号/非法转义都尽量修好再解析。"""
    cands = [txt]
    i, j = txt.find("{"), txt.rfind("}")
    if i >= 0 and j > i: cands.append(txt[i:j+1])
    for c in list(cands):
        cands.append(re.sub(r",\s*([}\]])", r"\1", c))
        cands.append(re.sub(r'\\(?![\"\\/bfnrtu])', r"\\\\",
                            re.sub(r",\s*([}\]])", r"\1", c)))
    for c in cands:
        try:
            obj = json.loads(c, strict=False)
            if isinstance(obj, dict): return obj
        except Exception:
            continue
    return None

def parse_action(txt):
    """解析模型一轮输出 -> {action:tool|done|invalid_tool,...};容错代码块/夹杂文本。"""
    txt = (txt or "").strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", txt, re.S)
    if m: txt = m.group(1).strip()
    obj = _loads_repair(txt)
    if not isinstance(obj, dict):
        if looks_like_tool_call(txt):
            return {"action": "invalid_tool", "raw_len": len(txt)}
        return {"action": "done", "ok": True, "note": "执行产出(纯文本)",
                "output": humanize_result(txt)}
    if obj.get("action") == "tool" or obj.get("tool"):
        return {"action": "tool", "tool": str(obj.get("tool") or ""),
                "args": obj.get("args") if isinstance(obj.get("args"), dict) else {}}
    return {"action": "done", "ok": bool(obj.get("ok", True)),
            "note": humanize_result(str(obj.get("note") or ""))[:500],
            "output": humanize_result(str(obj.get("output") or "")),
            "error": (humanize_result(str(obj.get("error")))[:500] if obj.get("error") else "")}

SYSTEM = ("你是执行模型,按决策单用工具多步完成任务,不改决策。可用工具:\n"
          + "\n".join(f"- {t['name']} {t['args']} {t['desc']}" for t in TOOL_SPECS)
          + "\n每轮只输出一个JSON:调用工具 {\"action\":\"tool\",\"tool\":\"write_file\",\"args\":{...}};"
            "完成 {\"action\":\"done\",\"ok\":true,\"note\":\"一句话结果\",\"output\":\"完整产出或文件清单\"}。"
            "写代码须真写文件并跑测试验证,失败看报错修了再测;做不到 done ok=false 说明原因。"
            "shell 命令保持简短(1500字内),复杂脚本先 write_file 写成脚本文件再 shell 运行,不要把长脚本塞进一条命令的JSON里。""done 的 note/output 必须用中文人话写结果,绝不粘贴工具调用JSON或原始命令。""查宿主机环境/状态/配置/内存/磁盘/CPU/进程/端口/IP/日志:必须真跑命令"
            "(如 cat /etc/os-release、uname -a、uptime、free -h、df -h)拿实时输出再汇总,"
            "不许列命令让用户自己执行,不许写待检测/未获取,不许凭记忆编数值。")

def _arg_detail(tool, args):
    """实时动作参数详情:命令/文件/查询完整保留(截断防爆),文件内容只报大小不露正文。"""
    a = args or {}; out = {}
    for k in ("path", "query", "url", "cwd", "job_id"):
        if a.get(k) not in (None, ""): out[k] = str(a[k])[:600]
    if a.get("command") not in (None, ""):
        cmd = a["command"]
        out["command"] = (" ".join(str(x) for x in cmd) if isinstance(cmd, list)
                          else str(cmd))[:2000]
    if a.get("timeout"): out["timeout"] = a["timeout"]
    if a.get("prompt"): out["prompt"] = str(a["prompt"])[:300]
    for k in ("content", "old", "new"):
        if a.get(k) is not None:
            s = str(a[k]); out[k + "_chars"] = len(s)
            out[k + "_lines"] = s.count("\n") + (1 if s else 0)
    return out

def _result_detail(result):
    """实时动作结果详情:退出码/输出尾部/字节/命中数,供任务窗口逐步展示。"""
    r = result or {}; out = {}
    for k in ("path", "exit_code", "bytes", "timed_out", "stdout_truncated",
              "truncated", "title", "url", "cwd", "needs_approval",
              "rollbackable", "rollback_note"):
        if r.get(k) not in (None, ""): out[k] = r[k]
    if isinstance(r.get("snapshot"), dict):
        out["change_id"] = r["snapshot"].get("change_id")
        out["rollbackable"] = r["snapshot"].get("rollbackable")
        out["rollback_note"] = r["snapshot"].get("rollback_note")
    if r.get("error"): out["error"] = str(r["error"])[:600]
    for k in ("stdout", "stderr"):
        if r.get(k): out[k + "_tail"] = str(r[k])[-1200:]
    if isinstance(r.get("hits"), list):
        out["hits"] = len(r["hits"]); out["hits_head"] = r["hits"][:5]
    if isinstance(r.get("items"), list):
        out["items"] = len(r["items"])
        out["items_head"] = [str(x.get("name")) for x in r["items"][:12]
                             if isinstance(x, dict)]
    if isinstance(r.get("jobs"), list): out["jobs"] = len(r["jobs"])
    if r.get("content") is not None: out["content_chars"] = len(str(r["content"]))
    if r.get("text"): out["text_chars"] = len(str(r["text"]))
    if r.get("transcript") or r.get("text_zh"):
        out["transcript_head"] = str(r.get("transcript") or r.get("text_zh"))[:300]
    if r.get("description"): out["description"] = str(r["description"])[:500]
    return out

def _step_summary(tool, result, detail):
    if not result.get("ok"):
        return str(result.get("error") or "失败")[:300]
    if tool == "shell":
        tail = (detail.get("stdout_tail") or detail.get("stderr_tail") or "").strip()
        last = tail.splitlines()[-1][:160] if tail else ""
        return f"退出码 {detail.get('exit_code', 0)}" + (f" · {last}" if last else "")
    if tool in ("write_file", "edit_file"):
        return f"{detail.get('path','')}" + (f" · {detail['bytes']} 字节" if detail.get("bytes") else "")
    if tool == "read_file": return f"{detail.get('path','')} · {detail.get('content_chars',0)} 字"
    if tool == "list_dir": return f"{detail.get('path','.') } · {detail.get('items',0)} 项"
    if tool == "search_code": return f"命中 {detail.get('hits',0)} 处"
    if tool == "browser_fetch": return str(detail.get("title") or detail.get("url") or "")[:200]
    return str(detail.get("path") or detail.get("title") or "完成")[:200]

def run_tool_loop(call_model, task, decision, toolbox, max_steps=None, on_step=None):
    """call_model(messages)->(text, tool_calls|None)。返回执行回传 dict。"""
    # 写前快照按任务登记:注入 task_id/workspace_id(同一 toolbox 跨重试复用,
    # 同任务同路径只留首次快照,由 artifacts.record_file_write 保证)
    toolbox.task_id = getattr(task, "id", None) or toolbox.task_id
    toolbox.workspace_id = getattr(task, "workspace_id", None) or toolbox.workspace_id or "default"
    _perm = getattr(toolbox, "permission", "ask")
    _mcp_names = [x.get("name") for x in getattr(toolbox, "mcp_servers", []) or []]
    _sys = SYSTEM + (f"\n已配置 MCP 服务器:{_mcp_names}(用 mcp_list 看工具、mcp_call 调用)。"
                     if _mcp_names else "") + (f"\n当前权限={_perm},工作区域={toolbox.root}。"
        + ("完全访问:可直接操作系统任意路径与命令(含管道),不要请示、不要只回显命令,必须真调工具拿真实输出。"
           if _perm == "full" else "系统巡查类只读命令免批准,直接调工具执行,不要只回显命令。"))
    _goal_txt = json.dumps({"goal": task.goal, "decision_sheet": decision},
                           ensure_ascii=False)
    _imgs = getattr(task, "att_images", None) or []
    _user = ([{"type": "text", "text": _goal_txt}] +
             [{"type": "image_url", "image_url": {"url": u}} for u in _imgs]
             ) if _imgs else _goal_txt
    messages = [{"role": "system", "content": _sys},
                {"role": "user", "content": _user}]
    steps = []
    # 操作类目标必须真调工具:模型口头说做不到/纯文本冒充完成时纠正重试,不假报 done
    _needs_tools = bool(re.search(
        r"文件|脚本|代码|目录|命令|运行|执行|系统|进程|磁盘|工作区域|保存|"
        r"主机|宿主机|服务器|本机|机器|环境|内存|CPU|cpu|端口|配置|日志|负载|IP|重启|安装|"
        r"\.(py|js|ts|md|txt|json|html|sh|css)\b", task.goal or ""))
    _corrections = 0; _invalid = 0
    step = 0
    while max_steps is None or step < max_steps:  # 默认步数不设上限,用户停止/插话叫停
        step += 1
        if getattr(task, "stop_requested", False):
            return {"ok": False, "error": "用户停止", "steps": steps, "tool_steps": len(steps)}
        try: task.spend(calls=1)
        except Exception as e:
            return {"ok": False, "error": f"预算耗尽,工具循环停损: {e}",
                    "steps": steps, "tool_steps": len(steps)}
        # 对话框插话:用户执行中直接发送的话,下一轮注入模型并留实时记录
        for _ij in list(getattr(task, "interjections", []) or []):
            task.interjections.remove(_ij)
            messages.append({"role": "user", "content":
                f"用户插话(优先按此调整后续步骤,已完成的不重做):{_ij.get('text','')}"})
            if on_step: on_step({"kind": "interject", "step": step, "tool": "",
                                 "phase": "done", "ok": True, "ts": time.time(),
                                 "started_ts": _ij.get("ts") or time.time(),
                                 "summary": f"用户插话:{str(_ij.get('text',''))[:160]}"})
        # 实时动作:等执行模型决定下一步也要可见(长等待不再只有"执行中")
        _mstart = time.time()
        if on_step: on_step({"kind": "model", "step": step, "tool": "",
                             "phase": "start", "ts": _mstart, "started_ts": _mstart,
                             "summary": "等待执行模型决定下一步"})
        try:
            txt, tool_calls = call_model(messages)
        except Exception:
            if on_step: on_step({"kind": "model", "step": step, "tool": "",
                                 "phase": "done", "ok": False, "ts": time.time(),
                                 "started_ts": _mstart, "ended_ts": time.time(),
                                 "duration_ms": int((time.time() - _mstart) * 1000),
                                 "summary": "执行模型调用失败"})
            raise
        if tool_calls:  # OpenAI 原生 tool_calls
            tc = tool_calls[0]; fn = tc.get("function") or {}
            try: args = json.loads(fn.get("arguments") or "{}")
            except Exception: args = {}
            act = {"action": "tool", "tool": fn.get("name") or "", "args": args}
        else:
            act = parse_action(txt)
        _mend = time.time()
        if on_step: on_step({"kind": "model", "step": step, "tool": "",
                             "phase": "done", "ok": act["action"] != "invalid_tool",
                             "ts": _mend, "started_ts": _mstart, "ended_ts": _mend,
                             "duration_ms": int((_mend - _mstart) * 1000),
                             "summary": ("决定调用 " + _TOOL_HUMAN.get(act.get("tool"), act.get("tool") or "工具")
                                         if act["action"] == "tool" else
                                         "决定收尾" if act["action"] == "done"
                                         else "输出无法解析,纠正重试")})
        if act["action"] == "invalid_tool":
            # 原始工具 JSON 解析失败:绝不当结果展示,纠正模型输出短而合法的 JSON
            _invalid += 1
            if _invalid > 3:
                return {"ok": False, "steps": steps, "tool_steps": len(steps),
                        "written_files": list(toolbox.written),
                        "error": "执行模型连续输出无法解析的工具调用,任务未完成;"
                                 "可重试,或换执行模型。已执行步骤见任务详情。"}
            messages.append({"role": "assistant", "content": (txt or "")[:2000]})
            messages.append({"role": "user", "content":
                "纠正:你上一轮的工具调用 JSON 无法解析(多半命令太长/嵌套引号/heredoc)。"
                "不要再输出那段长命令。复杂脚本先用 write_file 写成脚本文件(内容短些),"
                "再用 shell 运行它;每轮只输出一个短而合法的 JSON,字符串内不要未转义的引号。"})
            continue
        if act["action"] == "done":
            if _needs_tools and not steps and _corrections < 2:
                _corrections += 1
                messages.append({"role": "assistant", "content": txt or ""})
                messages.append({"role": "user", "content":
                    "纠正:这是操作本机服务的任务,你有工具可用,必须先调用工具"
                    "(write_file/shell/list_dir等)真执行,不能口头说做不到或纯文本冒充完成。"
                    "现在只输出一个工具调用JSON。"})
                continue
            if _needs_tools and not steps:
                return {"ok": False,
                        "error": "执行模型未调用任何工具就结束,操作未真执行",
                        "steps": steps, "tool_steps": 0, "written_files": []}
            out = {"ok": act["ok"],
                   "note": humanize_result(act.get("note") or "", steps)[:500],
                   "output": humanize_result(act.get("output") or "", steps),
                   "error": (humanize_result(act.get("error"), steps)[:500] if act.get("error") else ""),
                   "steps": steps, "tool_steps": len(steps),
                   "written_files": list(toolbox.written),
            "file_changes": list(getattr(toolbox, "file_changes", []))}
            return out
        _tstart = time.time()
        rec = {"kind": "tool", "step": step, "tool": act["tool"], "ts": _tstart,
               "started_ts": _tstart, "args": _arg_detail(act["tool"], act["args"])}
        if on_step: on_step({**rec, "phase": "start"})  # 实时动作:命令/文件开始即报
        result = toolbox.call(act["tool"], act["args"])
        _tend = time.time(); _detail = _result_detail(result)
        rec.update({"ok": bool(result.get("ok")), "ts": _tend, "ended_ts": _tend,
               "duration_ms": int((_tend - _tstart) * 1000),
               "detail": _detail,
               "summary": _step_summary(act["tool"], result, _detail)})
        steps.append(rec)
        if on_step: on_step({**rec, "phase": "done"})
        messages.append({"role": "assistant", "content": json.dumps(act, ensure_ascii=False)})
        messages.append({"role": "user", "content": "工具结果: " + json.dumps(
            result, ensure_ascii=False)[:12000]})
    return {"ok": False, "error": f"工具循环达上限{max_steps}步未完成,已停损",
            "steps": steps, "tool_steps": len(steps),
            "written_files": list(toolbox.written),
            "file_changes": list(getattr(toolbox, "file_changes", []))}

