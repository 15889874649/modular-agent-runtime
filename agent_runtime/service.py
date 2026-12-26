"""工作台服务 API: stdlib http.server, REST + SSE 事件流 + 最小工作台 UI(GET /ui)。
工作台把本服务当核心驱动部件对接: 建任务/查状态/批准/器官健康/记忆/知识/眼耳。
默认绑 127.0.0.1;设环境变量 AGENT_SERVICE_TOKEN 后所有 API 请求须带
Authorization: Bearer <token>(仅 /ui 静态壳免鉴权,壳内无数据,token 在页面里填)。
接口文档: docs/workbench-api.md。启动: python3 main.py serve --port 8765,浏览器开 /ui
"""
import json, os, queue, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

class _ApprovalBrain:
    """包装大脑: 强制要求批准(工作台建任务时 require_approval=true)。"""
    def __init__(self, brain): self.brain = brain; self.name = getattr(brain, "name", "brain")
    def decide(self, goal, context=None):
        d = self.brain.decide(goal, context)
        if not d.get("required_approval"): d["required_approval"] = ["工作台人工批准"]
        return d

class AgentService:
    """服务层: 持有 Runtime 与各器官,任务后台线程执行,状态变更广播到 SSE 订阅者。"""
    def __init__(self, runtime, brain, executor=None, knowledge=None, ears=None, eyes=None):
        self.rt = runtime; self.brain = brain; self.executor = executor
        self.knowledge = knowledge; self.ears = ears; self.eyes = eyes
        self.results = {}; self._subs = []; self._lock = threading.Lock()
    # ---- 事件总线 ----
    def publish(self, event):
        event = {"ts": time.time(), **event}
        with self._lock: subs = list(self._subs)
        for q in subs:
            try: q.put_nowait(event)
            except queue.Full: pass
        return event
    def subscribe(self):
        q = queue.Queue(maxsize=200)
        with self._lock: self._subs.append(q)
        return q
    def unsubscribe(self, q):
        with self._lock:
            if q in self._subs: self._subs.remove(q)
    # ---- 任务 ----
    def task_dict(self, t):
        return {"id": t.id, "goal": t.goal, "state": t.state,
                "budget_calls": t.budget_calls, "used_calls": t.used_calls,
                "budget_cost": t.budget_cost, "used_cost": t.used_cost,
                "log": t.log, "result": self.results.get(t.id)}
    def create_task(self, goal, budget_calls=20, require_approval=False, run=True):
        t = self.rt.create_task(goal, budget_calls=budget_calls)
        prev = t.on_change
        def on_change(task, prev=prev):
            if prev: prev(task)
            self.publish({"type": "task_state", "task_id": task.id, "state": task.state})
        t.on_change = on_change
        self.publish({"type": "task_created", "task_id": t.id, "goal": goal, "state": t.state})
        if run:
            brain = _ApprovalBrain(self.brain) if require_approval else self.brain
            threading.Thread(target=self._run, args=(t, brain), daemon=True).start()
        return t
    def _run(self, t, brain):
        try:
            ctx = self.rt.assemble_context(t.goal, self.knowledge, self.rt.memory)
            self.results[t.id] = self.rt.run_plan(t, brain, executor=self.executor, context=ctx)
        except Exception as e:
            self.results[t.id] = {"task": t.id, "state": t.state, "error": str(e)[:300]}
            self.publish({"type": "task_error", "task_id": t.id, "error": str(e)[:300]})
    def approve(self, task_id):
        t = self.rt.tasks[task_id]
        threading.Thread(target=self._approve, args=(t,), daemon=True).start()
        return t
    def _approve(self, t):
        try: self.results[t.id] = self.rt.approve_and_run(t, self.brain, executor=self.executor)
        except Exception as e:
            self.results[t.id] = {"task": t.id, "state": t.state, "error": str(e)[:300]}
            self.publish({"type": "task_error", "task_id": t.id, "error": str(e)[:300]})
    def reject(self, task_id):
        t = self.rt.tasks[task_id]
        r = self.rt.reject(t); self.results[task_id] = r
        self.publish({"type": "task_state", "task_id": t.id, "state": t.state})
        return r

# 最小工作台 UI: 同源单文件 HTML(无外部资源),调下方 REST/SSE 端点。
# /ui 静态壳免鉴权(浏览器导航带不了 Bearer 头,壳内无数据);API 仍按 token 鉴权。
# token 存 localStorage 并带到 fetch;EventSource 不能带头,token 模式下 UI 如实提示
# SSE 不可用并回退 3 秒轮询。
UI_HTML = r'''
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>agent-runtime 工作台</title>
<style>
body{font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;margin:0;background:#f4f5f7;color:#1c1e21;font-size:14px}
header{background:#1f2430;color:#fff;padding:10px 16px;display:flex;flex-wrap:wrap;gap:10px;align-items:center}
header h1{font-size:16px;margin:0}
header .sp{flex:1}
input,button,select{font:inherit;padding:5px 8px;border:1px solid #c4c9d1;border-radius:6px;background:#fff}
button{cursor:pointer;background:#2f6fed;color:#fff;border-color:#2f6fed}
button.ghost{background:#fff;color:#1c1e21;border-color:#c4c9d1}
button.danger{background:#c0392b;border-color:#c0392b}
button:disabled{opacity:.5;cursor:default}
main{max-width:1100px;margin:14px auto;padding:0 12px;display:grid;gap:12px}
section{background:#fff;border:1px solid #e1e4ea;border-radius:10px;padding:12px 14px}
section h2{font-size:14px;margin:0 0 10px}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.grow{flex:1;min-width:200px}
#organs{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px}
.organ{border:1px solid #e1e4ea;border-radius:8px;padding:8px}
.organ b{display:block}
.organ span{color:#666;font-size:12px}
.badge{display:inline-block;padding:1px 8px;border-radius:99px;background:#e8ebf0;font-size:12px}
.badge.awaiting_approval{background:#fde9c8}.badge.done{background:#d3f2dc}
.badge.failed,.badge.stopped{background:#f8d7d7}.badge.running,.badge.planning,.badge.checking{background:#d6e6fd}
table{width:100%;border-collapse:collapse}
td,th{text-align:left;padding:6px 4px;border-bottom:1px solid #eef0f3;vertical-align:top}
#eventLog{background:#14181f;color:#cfe3c8;border-radius:8px;padding:10px;height:180px;overflow:auto;
  font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;white-space:pre-wrap;word-break:break-all}
#msg{min-height:20px;color:#c0392b}
.muted{color:#666;font-size:12px}
</style>
</head>
<body>
<header>
  <h1>agent-runtime 工作台</h1>
  <span id="healthStatus" class="badge">连接中…</span>
  <span class="sp"></span>
  <label>Token <input id="tokenInput" type="password" placeholder="AGENT_SERVICE_TOKEN(无则留空)" size="26"></label>
  <button id="saveToken" class="ghost">保存</button>
  <button id="clearToken" class="ghost">清除</button>
</header>
<main>
  <div id="msg" role="alert"></div>

  <section>
    <h2>八器官状态 <button id="refreshOrgans" class="ghost">刷新</button></h2>
    <div id="organs">加载中…</div>
  </section>

  <section>
    <h2>建任务</h2>
    <div class="row">
      <input id="goal" class="grow" placeholder="任务目标,例如:写一份报告">
      <label>预算调用 <input id="budget" type="number" value="20" min="1" style="width:70px"></label>
      <label><input id="requireApproval" type="checkbox"> require_approval(需人工批准)</label>
      <button id="createTask">创建任务</button>
    </div>
  </section>

  <section>
    <h2>任务列表 <button id="refreshTasks" class="ghost">刷新</button>
      <span class="muted">每 3 秒自动轮询;awaiting_approval 时可批准/拒绝</span></h2>
    <div id="tasks">加载中…</div>
  </section>

  <section>
    <h2>记忆候选</h2>
    <div class="row">
      <input id="memoryContent" class="grow" placeholder="提一条候选记忆(确认后才会被大脑引用)">
      <button id="proposeMemory">提候选</button>
      <button id="refreshMemory" class="ghost">刷新</button>
    </div>
    <div id="memories" style="margin-top:8px">加载中…</div>
  </section>

  <section>
    <h2>事件日志 <span id="sseStatus" class="badge">SSE 未连接</span></h2>
    <p class="muted" id="sseNote"></p>
    <div id="eventLog"></div>
  </section>
</main>
<script>
"use strict";
const $ = id => document.getElementById(id);
const TOKEN_KEY = "agent_service_token";
let token = localStorage.getItem(TOKEN_KEY) || "";
$("tokenInput").value = token;
let es = null;              // EventSource(仅无 token 模式可用)
let prevStates = {};        // 轮询模式下靠它发现状态变化并记日志
let firstPoll = true;

function esc(s){return String(s ?? "").replace(/[&<>"']/g,
  c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));}
function msg(t){ $("msg").textContent = t || ""; }
function log(line){
  const el = $("eventLog");
  el.textContent += new Date().toLocaleTimeString() + " " + line + "\n";
  el.scrollTop = el.scrollHeight;
}
async function api(method, path, body){
  const headers = {"Content-Type": "application/json"};
  if (token) headers["Authorization"] = "Bearer " + token;
  const r = await fetch(path, {method, headers,
    body: body === undefined ? undefined : JSON.stringify(body)});
  let data = null;
  try { data = await r.json(); } catch(e) { /* 非 JSON 响应 */ }
  if (r.status === 401) msg("401 未授权:请在右上角填入 AGENT_SERVICE_TOKEN 并保存。");
  else if (!r.ok) msg(method + " " + path + " 失败(" + r.status + "):" +
                      ((data && data.error) || "未知错误"));
  else msg("");
  return {status: r.status, ok: r.ok, data};
}

async function refreshHealth(){
  const {ok, status, data} = await api("GET", "/health");
  if (status === 401 && es) { es.close(); es = null;
    $("sseStatus").textContent = "SSE 不可用(服务要求 token)";
    $("sseNote").textContent = "服务设了 AGENT_SERVICE_TOKEN:请在右上角填 token 保存;" +
      "token 模式下 EventSource 带不了 Authorization 头,SSE 不可用,将回退 3 秒轮询。"; }
  $("healthStatus").textContent = ok
    ? "服务正常 · 任务 " + data.tasks + " · 缺失器官 " +
      (data.missing_organs.length ? data.missing_organs.join(",") : "无")
    : "服务不可用/未授权";
  return ok;
}
async function refreshOrgans(){
  const {ok, data} = await api("GET", "/organs");
  if (!ok) { $("organs").textContent = "加载失败(见上方提示)"; return; }
  $("organs").innerHTML = data.organs.map(o =>
    '<div class="organ"><b>' + esc(o.kind) + '</b>' + esc(o.name) +
    '<br><span>status=' + esc(o.status) + ' · health=' + esc(o.health) +
    (o.health_detail ? " · " + esc(o.health_detail) : "") + "</span></div>").join("")
    || "无已注册器官";
}
async function refreshTasks(){
  const {ok, data} = await api("GET", "/tasks");
  if (!ok) { $("tasks").textContent = "加载失败(见上方提示)"; return; }
  if (!data.tasks.length) { $("tasks").textContent = "暂无任务"; prevStates = {}; return; }
  const rows = data.tasks.map(t => {
    if (!firstPoll && prevStates[t.id] !== t.state)
      log("[轮询] task " + t.id + " " + (prevStates[t.id] || "(新)") + " -> " + t.state);
    prevStates[t.id] = t.state;
    const actions = t.state === "awaiting_approval"
      ? '<button data-action="approve" data-id="' + esc(t.id) + '">批准</button> ' +
        '<button class="danger" data-action="reject" data-id="' + esc(t.id) + '">拒绝</button>'
      : "";
    return "<tr><td>" + esc(t.id) + "</td><td>" + esc(t.goal) + '</td><td><span class="badge ' +
      esc(t.state) + '">' + esc(t.state) + "</span></td><td>" +
      t.used_calls + "/" + t.budget_calls + "</td><td>" + actions + "</td></tr>";
  }).join("");
  firstPoll = false;
  $("tasks").innerHTML = "<table><tr><th>ID</th><th>目标</th><th>状态</th><th>调用</th><th>操作</th></tr>" +
    rows + "</table>";
}
async function refreshMemory(){
  const {ok, data} = await api("GET", "/memory");
  if (!ok) { $("memories").textContent = "加载失败(见上方提示)"; return; }
  if (!data.memories.length) { $("memories").textContent = "暂无记忆"; return; }
  $("memories").innerHTML = "<table><tr><th>ID</th><th>内容</th><th>状态</th><th>操作</th></tr>" +
    data.memories.map(m => {
      const actions = m.status === "candidate"
        ? '<button data-action="mem-confirm" data-id="' + m.id + '">确认</button> ' +
          '<button class="danger" data-action="mem-reject" data-id="' + m.id + '">拒绝</button>'
        : "";
      return "<tr><td>" + m.id + "</td><td>" + esc(m.content) + '</td><td><span class="badge">' +
        esc(m.status) + "</span></td><td>" + actions + "</td></tr>";
    }).join("") + "</table>";
}
async function refreshAll(){ await refreshHealth(); refreshOrgans(); refreshTasks(); refreshMemory(); }

/* SSE:EventSource 不能带 Authorization 头。
   无 token 时正常订阅 /events;填了 token(token 模式)则如实提示不可用,回退 3 秒轮询,
   事件日志只记轮询发现的状态变化,不假装 SSE 通。 */
function setupEvents(){
  if (es) { es.close(); es = null; }
  if (token) {
    $("sseStatus").textContent = "SSE 不可用(token 模式)";
    $("sseNote").textContent = "已填 token:浏览器 EventSource 无法携带 Authorization 头," +
      "SSE 事件流在 token 模式下不可用;已回退为 3 秒轮询,下方日志记录轮询发现的任务状态变化。";
    log("[提示] token 模式:SSE 不可用,回退轮询");
    return;
  }
  $("sseNote").textContent = "无 token 模式:订阅 GET /events 实时事件流;任务列表同时 3 秒轮询对齐。";
  es = new EventSource("/events");
  es.onopen = () => { $("sseStatus").textContent = "SSE 已连接"; };
  es.onerror = () => { $("sseStatus").textContent = "SSE 断开/重连中(若服务设了 token,请填 token 后保存)"; };
  ["hello","task_created","task_state","task_error",
   "memory_candidate","memory_confirmed","memory_rejected"].forEach(name =>
    es.addEventListener(name, e => {
      log("[SSE] " + name + " " + e.data);
      refreshTasks(); refreshMemory(); refreshHealth();
    }));
}

$("createTask").onclick = async () => {
  const goal = $("goal").value.trim();
  if (!goal) { msg("任务目标必填"); return; }
  const {ok, data} = await api("POST", "/tasks", {
    goal, budget_calls: parseInt($("budget").value, 10) || 20,
    require_approval: $("requireApproval").checked});
  if (ok) { log("[UI] 已建任务 " + data.task.id + " state=" + data.task.state);
            $("goal").value = ""; refreshTasks(); refreshHealth(); }
};
$("goal").addEventListener("keydown", e => { if (e.key === "Enter") $("createTask").click(); });
$("proposeMemory").onclick = async () => {
  const content = $("memoryContent").value.trim();
  if (!content) { msg("记忆内容必填"); return; }
  const {ok, data} = await api("POST", "/memory",
    {kind: "note", content, source: "workbench-ui"});
  if (ok) { log("[UI] 记忆候选 #" + data.candidate_id); $("memoryContent").value = ""; refreshMemory(); }
};
document.addEventListener("click", async e => {
  const b = e.target.closest("button[data-action]");
  if (!b) return;
  const {action, id} = b.dataset;
  b.disabled = true;
  if (action === "approve") await api("POST", "/tasks/" + id + "/approve", {});
  else if (action === "reject") await api("POST", "/tasks/" + id + "/reject", {});
  else if (action === "mem-confirm") await api("POST", "/memory/" + id + "/confirm", {});
  else if (action === "mem-reject") await api("POST", "/memory/" + id + "/reject", {});
  refreshTasks(); refreshMemory();
});
$("refreshOrgans").onclick = refreshOrgans;
$("refreshTasks").onclick = refreshTasks;
$("refreshMemory").onclick = refreshMemory;
$("saveToken").onclick = () => {
  token = $("tokenInput").value.trim();
  if (token) localStorage.setItem(TOKEN_KEY, token); else localStorage.removeItem(TOKEN_KEY);
  log("[UI] token 已" + (token ? "保存到 localStorage" : "清除"));
  setupEvents(); refreshAll();
};
$("clearToken").onclick = () => { $("tokenInput").value = ""; $("saveToken").click(); };

setupEvents();
refreshAll();
setInterval(() => { refreshTasks(); refreshMemory(); refreshHealth(); }, 3000);
</script>
</body>
</html>
'''

def make_handler(service):
    token = os.environ.get("AGENT_SERVICE_TOKEN")
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def _json(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body)
        def _err(self, code, msg): self._json(code, {"ok": False, "error": msg})
        def _html(self, code, text):
            body = text.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body)
        def _auth(self):
            if token and self.headers.get("Authorization") != f"Bearer {token}":
                self._err(401, "未授权: 须带 Authorization: Bearer <AGENT_SERVICE_TOKEN>"); return False
            return True
        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if not n: return {}
            try: return json.loads(self.rfile.read(n) or b"{}")
            except Exception: return None
        def do_GET(self):
            u = urlparse(self.path); q = parse_qs(u.query); path = u.path.rstrip("/") or "/"
            if path == "/ui": return self._html(200, UI_HTML)  # 静态壳免鉴权,数据端点仍鉴权
            if not self._auth(): return
            try:
                if path in ("/", "/health"):
                    return self._json(200, {"ok": True, "service": "agent-runtime",
                        "missing_organs": service.rt.registry.missing_kinds(),
                        "health": service.rt.health(), "tasks": len(service.rt.tasks)})
                if path == "/organs":
                    return self._json(200, {"ok": True, "organs": service.rt.registry.list(),
                                            "missing": service.rt.registry.missing_kinds()})
                if path == "/tasks":
                    return self._json(200, {"ok": True,
                        "tasks": [service.task_dict(t) for t in service.rt.tasks.values()]})
                if path.startswith("/tasks/"):
                    t = service.rt.tasks.get(path.split("/")[2])
                    if not t: return self._err(404, "任务不存在")
                    d = service.task_dict(t)
                    if service.rt.store: d["events"] = service.rt.store.events(t.id)
                    return self._json(200, {"ok": True, "task": d})
                if path == "/memory":
                    if not service.rt.memory: return self._err(501, "记忆未接入")
                    only = q.get("only_confirmed", ["0"])[0] in ("1", "true")
                    return self._json(200, {"ok": True, "memories":
                        service.rt.memory.recall(q.get("q", [""])[0], only_confirmed=only)})
                if path == "/knowledge":
                    if not service.knowledge: return self._err(501, "知识未接入")
                    return self._json(200, {"ok": True,
                        "hits": service.knowledge.search(q.get("q", [""])[0])})
                if path == "/ears/ready":
                    if not service.ears: return self._err(501, "耳朵未接入")
                    return self._json(200, {"ok": True, **service.ears.transcribe_ready()})
                if path == "/events": return self._sse(q.get("task_id", [None])[0])
                return self._err(404, f"未知路径 {path}")
            except Exception as e: return self._err(500, str(e)[:300])
        def _sse(self, task_id=None):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache"); self.end_headers()
            sub = service.subscribe()
            try:
                self.wfile.write(b'event: hello\ndata: {"ok": true, "service": "agent-runtime"}\n\n')
                self.wfile.flush()
                while True:
                    try: ev = sub.get(timeout=15)
                    except queue.Empty:
                        self.wfile.write(b": heartbeat\n\n"); self.wfile.flush(); continue
                    if task_id and ev.get("task_id") not in (None, task_id): continue
                    self.wfile.write(f"event: {ev.get('type', 'message')}\n"
                                     f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally: service.unsubscribe(sub)
        def do_POST(self):
            if not self._auth(): return
            path = urlparse(self.path).path.rstrip("/") or "/"
            body = self._body()
            if body is None: return self._err(400, "请求体须为 JSON")
            try:
                if path == "/tasks":
                    goal = (body.get("goal") or "").strip()
                    if not goal: return self._err(400, "goal 必填")
                    t = service.create_task(goal, budget_calls=int(body.get("budget_calls", 20)),
                                            require_approval=bool(body.get("require_approval")))
                    return self._json(201, {"ok": True, "task": service.task_dict(t)})
                if path.startswith("/tasks/"):
                    parts = path.split("/"); tid, action = parts[2], parts[3] if len(parts) > 3 else ""
                    if tid not in service.rt.tasks: return self._err(404, "任务不存在")
                    if action == "approve":
                        t = service.approve(tid)
                        return self._json(202, {"ok": True, "task": service.task_dict(t)})
                    if action == "reject":
                        return self._json(200, {"ok": True, **service.reject(tid)})
                    return self._err(404, f"未知动作 {action}")
                if path == "/memory":
                    if not service.rt.memory: return self._err(501, "记忆未接入")
                    content = (body.get("content") or "").strip()
                    if not content: return self._err(400, "content 必填")
                    mid = service.rt.memory.propose(body.get("kind", "note"), content,
                                                    body.get("source", "workbench"))
                    service.publish({"type": "memory_candidate", "memory_id": mid})
                    return self._json(201, {"ok": True, "candidate_id": mid, "status": "candidate"})
                if path.startswith("/memory/"):
                    parts = path.split("/"); mid, action = int(parts[2]), parts[3] if len(parts) > 3 else ""
                    if action == "confirm": service.rt.memory.confirm(mid)
                    elif action == "reject": service.rt.memory.reject(mid)
                    else: return self._err(404, f"未知动作 {action}")
                    service.publish({"type": f"memory_{action}ed", "memory_id": mid})
                    return self._json(200, {"ok": True, "memory_id": mid, "action": action})
                if path == "/ears/transcribe":
                    if not service.ears: return self._err(501, "耳朵未接入")
                    if not body.get("path"): return self._err(400, "path 必填(本机音频路径)")
                    return self._json(200, service.ears.transcribe(body["path"],
                                                                   language=body.get("language")))
                if path == "/eyes/inspect":
                    if not service.eyes: return self._err(501, "眼睛未接入")
                    if not body.get("path"): return self._err(400, "path 必填(本机图片路径或URL)")
                    return self._json(200, service.eyes.inspect(body["path"], body.get("prompt", "")))
                return self._err(404, f"未知路径 {path}")
            except ValueError as e: return self._err(409, str(e)[:300])
            except Exception as e: return self._err(500, str(e)[:300])
    return Handler

def serve(service, host="127.0.0.1", port=8765):
    """阻塞启动服务;返回 server 对象前先打印监听地址。测试可用 make_server。"""
    srv = make_server(service, host, port)
    print(f"agent-runtime service on http://{host}:{srv.server_address[1]} "
          f"(工作台 UI: /ui,接口文档 docs/workbench-api.md,Ctrl+C 停止)", flush=True)
    try: srv.serve_forever()
    except KeyboardInterrupt: pass
    finally: srv.server_close()

def make_server(service, host="127.0.0.1", port=8765):
    srv = ThreadingHTTPServer((host, port), make_handler(service))
    srv.daemon_threads = True
    return srv

def build_service(root=None, config=None):
    """按配置组装默认服务: Runtime+记忆+任务库+知识+眼耳+手执行器,八器官注册。"""
    from .runtime import Runtime
    from .memory import Memory
    from .store import TaskStore
    from .knowledge import Knowledge
    from .adapters import Ears, Eyes, Hands
    from .config import load_config, build_brain
    root = root or os.path.join(os.path.dirname(__file__), "..")
    cfg = config or load_config(os.path.join(root, "config.json"))
    def _path(p): return p if os.path.isabs(p) else os.path.join(root, p)
    rt = Runtime(memory=Memory(_path(cfg["memory"]["path"])),
                 store=TaskStore(_path(cfg.get("tasks", {}).get("path", "data/tasks.db"))))
    brain = build_brain(cfg)
    eyes_cfg, ears_cfg = cfg.get("eyes", {}), cfg.get("ears", {})
    for kind, name in [("framework", "runtime"), ("brain", brain.name),
                       ("knowledge", "local-folder"), ("memory", "sqlite"),
                       ("eyes", eyes_cfg.get("model") or "metadata"),
                       ("ears", "faster-whisper"), ("hands", "sandbox-whitelist"),
                       ("tools", "registry")]:
        rt.register_organ(kind, name)
    rt.recover()
    hands = Hands(sandbox=_path(cfg["hands"]["sandbox"]))
    executor = lambda task, d: hands.write_file(f"task-{task.id}.txt", f"goal: {task.goal}\n")
    return AgentService(rt, brain, executor=executor,
                        knowledge=Knowledge(_path(cfg["knowledge"]["root"])),
                        ears=Ears(ears_cfg), eyes=Eyes(eyes_cfg))

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(prog="agent-runtime-service")
    ap.add_argument("--host", default="127.0.0.1"); ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args(); serve(build_service(), a.host, a.port)
