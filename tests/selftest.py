import sys, os, tempfile, subprocess, shutil, struct
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, ROOT)
from agent_runtime.runtime import Runtime, BudgetExceeded
from agent_runtime.memory import Memory
from agent_runtime.knowledge import Knowledge
from agent_runtime.brain import MockBrain, APIBrain, parse_decision_text
from agent_runtime.adapters import ToolRegistry, MCPClient, Ears, Eyes, Hands
ok = fail = 0
def check(name, cond, extra=""):
    global ok, fail
    print(("PASS " if cond else "FAIL ") + name + (" " + str(extra)[:200] if extra else ""))
    ok += bool(cond); fail += not cond
tmp = tempfile.mkdtemp(); mem = Memory(os.path.join(tmp, "mem.db")); rt = Runtime(memory=mem)
for kind, name in [("framework", "runtime"), ("brain", "mock"), ("knowledge", "local-folder"),
                   ("memory", "sqlite"), ("eyes", "metadata"), ("ears", "ffprobe"),
                   ("hands", "sandbox-whitelist"), ("tools", "registry")]:
    rt.register_organ(kind, name)
check("八器官注册齐全", rt.registry.missing_kinds() == [], rt.registry.missing_kinds())
mid = mem.propose("preference", "喜欢简洁的报告", "selftest")
check("候选记忆不进recall", mem.recall("简洁") == [])
mem.confirm(mid); check("确认后可recall", len(mem.recall("简洁")) == 1)
check("知识示例查询", len(Knowledge().search("organ")) > 0)
t = rt.create_task("写一份报告", budget_calls=5)
r = rt.run_plan(t, MockBrain(), executor=lambda task, d: {"ok": True})
check("任务状态流转到done", r["state"] == "done" and t.used_calls == 1, r)
t2 = rt.create_task("超预算", budget_calls=0)
try:
    rt.run_plan(t2, MockBrain()); check("预算拦截", False)
except BudgetExceeded as e: check("预算拦截", True, e)
try:
    t.transition("running"); check("非法流转拦截", False)
except ValueError: check("非法流转拦截", True)
d = APIBrain({"base_url": "https://example.invalid/v1", "model": "x"}).decide("hi")
check("API大脑无密钥blocked", d["decision"] == "blocked")
check("决策容错解析代码块", parse_decision_text('```json\n{"decision":"proceed","plan":["a"]}\n```')["plan"] == ["a"])
check("决策容错解析夹杂文本", parse_decision_text('好的 {"decision":"stop"} 以上')["decision"] == "stop")
hands = Hands(sandbox=os.path.join(tmp, "sandbox"))
check("手未批准动作拦截", hands.execute("send_email")["ok"] == False)
check("手白名单动作放行", hands.execute("echo")["ok"] == True)
check("手沙盒内写文件", hands.write_file("a/b.txt", "hi")["ok"] and hands.read_file("a/b.txt")["content"] == "hi")
check("手沙盒外写拦截", hands.write_file("../escape.txt", "x")["ok"] == False)
png = os.path.join(tmp, "t.png")
open(png, "wb").write(b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + struct.pack(">II", 3, 2) + b"\x08\x02\x00\x00\x00")
m = Eyes().metadata(png); check("眼睛图片元数据", m["ok"] and m["width"] == 3 and m["height"] == 2, m)
check("眼睛理解未接入如实", Eyes().inspect(png)["ok"] == False)
if shutil.which("ffmpeg") and shutil.which("ffprobe"):
    wav = os.path.join(tmp, "t.wav")
    subprocess.run(["ffmpeg", "-v", "quiet", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-y", wav], check=True)
    p = Ears().probe(wav); check("耳朵ffprobe时长", p["ok"] and abs(p["duration_s"] - 1) < 0.2, p)
else: check("耳朵ffprobe(跳过,无ffmpeg)", True)
check("耳朵转写未接入如实", Ears().transcribe("/tmp/x.wav")["ok"] == False)
reg = ToolRegistry(); reg.register("double", lambda x: x * 2, "翻倍")
check("工具注册中心调用", reg.call("double", x=21)["result"] == 42)
check("工具注册中心未知工具", reg.call("nope")["ok"] == False)
c = MCPClient([sys.executable, os.path.join(ROOT, "examples", "example_mcp_server.py")])
try:
    c.connect(); names = [t["name"] for t in c.list_tools()]
    check("MCP客户端列工具", names == ["echo", "add"], names)
    res = c.call_tool("add", {"a": 2, "b": 3})
    check("MCP客户端调工具", res["content"][0]["text"] == "5", res)
finally: c.close()
# --- 第2轮: 配置/批准恢复/试跑闸/上下文组装 ---
from agent_runtime.config import load_config, build_brain
cfg=load_config(os.path.join(ROOT,"config.example.json"))
check("配置加载合并默认值",cfg["budget"]["default_calls"]==20 and cfg["brain"]["type"]=="mock")
check("配置构建mock大脑",build_brain(cfg).name=="mock")
class ApprovalBrain:
    name="approval"
    def decide(self,goal,context=None):
        return {"decision":"proceed","plan":[],"requested_actions":[],"required_approval":["外部动作"],
                "stop_condition":"","confidence":0.5,"uncertainties":[]}
t3=rt.create_task("需批准任务",budget_calls=5)
r3=rt.run_plan(t3,ApprovalBrain(),executor=lambda task,d:{"ok":True})
check("批准闸停在awaiting_approval",r3["state"]=="awaiting_approval")
r4=rt.approve_and_run(t3,ApprovalBrain(),executor=lambda task,d:{"ok":True})
check("批准后恢复到done",r4["state"]=="done")
o=rt.register_organ("tools","trial-tool",activate=False)
rt.registry.trial("tools","trial-tool",lambda: False)
check("试跑未过不激活",o.status=="trial")
rt.registry.trial("tools","trial-tool",lambda: True)
check("试跑过才激活",o.status=="active")
ctx=rt.assemble_context("organ",knowledge=Knowledge(),memory=mem)
check("上下文组装含知识与记忆",len(ctx["knowledge"])>0 and len(ctx["memory"])>0,ctx)


# --- 第3轮: 持久化/健康降级/配置热加载/CLI ---
from agent_runtime.store import TaskStore
from agent_runtime.config import validate_config, ConfigReloader
import json as _json
store=TaskStore(os.path.join(tmp,"tasks.db"))
rt2=Runtime(memory=mem,store=store)
t5=rt2.create_task("持久化任务",budget_calls=5)
rt2.run_plan(t5,MockBrain(),executor=lambda task,d:{"ok":True})
rows=store.load_tasks(["done"])
check("任务持久化落盘done",len(rows)==1 and rows[0]["id"]==t5.id,rows)
check("事件日志有created/finished",[e["type"] for e in store.events(t5.id)]==["created","finished"])
t6=rt2.create_task("中断任务",budget_calls=5); t6.transition("planning"); t6.transition("running")
rt3=Runtime(store=TaskStore(os.path.join(tmp,"tasks.db")))
rec=rt3.recover()
check("重启恢复中断任务转待批准",len(rec)==1 and rec[0].state=="awaiting_approval",[(x.id,x.state) for x in rec])
rt3.register_organ("tools","bad-tool"); rt3.register_organ("tools","good-tool")
rep=rt3.health({("tools","bad-tool"):lambda:1/0,("tools","good-tool"):lambda:True})
check("健康检查down与ok",rep["tools:bad-tool"]["health"]=="down" and rep["tools:good-tool"]["health"]=="ok",rep)
check("降级后get跳过down器官",rt3.registry.get("tools").name=="good-tool")
check("配置校验抓非法",len(validate_config({"brain":{"type":"x"},"budget":{"default_calls":-1,"default_cost":0}}))>=2)
cfgp=os.path.join(tmp,"cfg.json"); open(cfgp,"w").write(_json.dumps({"budget":{"default_calls":7}}))
rel=ConfigReloader(cfgp)
check("热加载初始值",rel.cfg["budget"]["default_calls"]==7)
import time as _t; _t.sleep(0.02)
open(cfgp,"w").write(_json.dumps({"budget":{"default_calls":9}})); os.utime(cfgp,( _t.time()+2,_t.time()+2))
r=rel.check(); check("热加载合法变更生效",r["changed"] and rel.cfg["budget"]["default_calls"]==9,r)
open(cfgp,"w").write(_json.dumps({"brain":{"type":"api","api":{}}})); os.utime(cfgp,(_t.time()+4,_t.time()+4))
r=rel.check(); check("热加载非法保留旧配置",not r["changed"] and r["errors"] and rel.cfg["budget"]["default_calls"]==9,r)
for args in [["organs"],["status"],["memory","list"],["knowledge","organ"],["tools"],["run","写报告"]]:
    cp=subprocess.run([sys.executable,os.path.join(ROOT,"main.py")]+args,capture_output=True,text=True,timeout=60)
    check(f"CLI {' '.join(args)}",cp.returncode==0,cp.stderr[:200])


# --- 第4轮: 端到端示例 + 错误注入 ---
sys.path.insert(0, os.path.join(ROOT,"examples"))
from research_assistant import run as research_run
rr=research_run("organ", workdir=os.path.join(tmp,"research"))
check("研究助手端到端done",rr["state"]=="done" and rr["knowledge_hits"]>0 and rr["memory_confirmed"],rr)
check("研究助手报告落盘",os.path.exists(rr["report"]))
import time as _time
t7=rt.create_task("超时任务",budget_calls=5)
r7=rt.run_plan(t7,MockBrain(),executor=lambda task,d:_time.sleep(2) or {"ok":True},timeout_s=0.2)
check("器官超时停损failed",r7["state"]=="failed" and "超时" in r7["result"]["error"],r7)
t8=rt.create_task("预算耗尽任务",budget_calls=1)
def greedy(task,d):
    task.spend(calls=1); return {"ok":True}
r8=rt.run_plan(t8,MockBrain(),executor=greedy)
check("预算耗尽拦截failed",r8["state"]=="failed" and "预算" in r8["result"]["error"],r8)
t9=rt.create_task("批准拒绝任务",budget_calls=5)
rt.run_plan(t9,ApprovalBrain(),executor=lambda task,d:{"ok":True})
r9=rt.reject(t9)
check("批准拒绝转stopped",r9["state"]=="stopped" and t9.state=="stopped")
try:
    rt.reject(t9); check("非待批准拒绝拦截",False)
except ValueError: check("非待批准拒绝拦截",True)
cp=subprocess.run([sys.executable,os.path.join(ROOT,"examples","research_assistant.py"),"organ"],capture_output=True,text=True,timeout=60)
check("研究助手CLI示例",cp.returncode==0 and '"state": "done"' in cp.stdout,cp.stderr[:200])


# --- 第5轮: MCP HTTP 传输(本地测试服务器实测,未连真实第三方服务) ---
from agent_runtime.adapters import MCPHttpClient, MCPError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
os.environ.setdefault("no_proxy","127.0.0.1,localhost")
if "127.0.0.1" not in os.environ["no_proxy"]: os.environ["no_proxy"]+=",127.0.0.1,localhost"
_seen={"session":None,"deleted":False,"notified":False}
_HTTP_TOOLS=[{"name":n,"description":n,"inputSchema":{"type":"object"}} for n in ("echo","add","explode","sleep")]
class _MCPHttpHandler(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def _send(self,code,obj=None,extra=None):
        body=b"" if obj is None else _json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(body)))
        for k,v in (extra or {}).items(): self.send_header(k,v)
        self.end_headers(); self.wfile.write(body)
    def do_DELETE(self):
        _seen["deleted"]=self.headers.get("Mcp-Session-Id")=="test-session-1"; self._send(200)
    def do_POST(self):
        req=_json.loads(self.rfile.read(int(self.headers.get("Content-Length",0))) or b"{}")
        m,rid=req.get("method"),req.get("id")
        if rid is None:
            _seen["notified"]=m=="notifications/initialized"; return self._send(202)
        if m=="initialize":
            return self._send(200,{"jsonrpc":"2.0","id":rid,"result":{
                "protocolVersion":"2025-03-26","capabilities":{},
                "serverInfo":{"name":"http-test","version":"0.1"}}},
                extra={"Mcp-Session-Id":"test-session-1"})
        _seen["session"]=self.headers.get("Mcp-Session-Id")
        if m=="tools/list":
            return self._send(200,{"jsonrpc":"2.0","id":rid,"result":{"tools":_HTTP_TOOLS}})
        if m=="tools/call":
            p=req.get("params",{}); a=p.get("arguments",{}); name=p.get("name")
            if name=="explode": return self._send(500,{"error":"boom"})
            if name=="sleep": _time.sleep(1.5)
            if name not in ("echo","add","sleep"):
                return self._send(200,{"jsonrpc":"2.0","id":rid,"error":{
                    "code":-32602,"message":f"未知工具 {name}"}})
            val=a.get("text","") if name=="echo" else a.get("a",0)+a.get("b",0)
            return self._send(200,{"jsonrpc":"2.0","id":rid,"result":{
                "content":[{"type":"text","text":str(val)}],"isError":False}})
        return self._send(200,{"jsonrpc":"2.0","id":rid,"error":{"code":-32601,"message":"未知方法"}})
_srv=ThreadingHTTPServer(("127.0.0.1",0),_MCPHttpHandler); _srv.daemon_threads=True
threading.Thread(target=_srv.serve_forever,daemon=True).start()
_url=f"http://127.0.0.1:{_srv.server_address[1]}/mcp"
try:
    hc=MCPHttpClient(_url,timeout=5)
    init=hc.connect()
    check("MCP HTTP initialize",init["serverInfo"]["name"]=="http-test" and _seen["notified"],init)
    names=[t["name"] for t in hc.list_tools()]
    check("MCP HTTP列工具",names==["echo","add","explode","sleep"],names)
    res=hc.call_tool("add",{"a":2,"b":3})
    check("MCP HTTP调工具",res["content"][0]["text"]=="5",res)
    check("MCP HTTP会话头透传",_seen["session"]=="test-session-1" and hc.session_id=="test-session-1")
    try:
        hc.call_tool("nope"); check("MCP HTTP JSON-RPC错误响应",False)
    except MCPError as e: check("MCP HTTP JSON-RPC错误响应","-32602" in str(e),e)
    try:
        hc.call_tool("explode"); check("MCP HTTP 500错误响应",False)
    except MCPError as e: check("MCP HTTP 500错误响应","500" in str(e),e)
    slow=MCPHttpClient(_url,timeout=0.3); slow.connect()
    _t0=_time.time()
    try:
        slow.call_tool("sleep"); check("MCP HTTP超时处理",False)
    except MCPError as e: check("MCP HTTP超时处理",_time.time()-_t0<1.5,e)
    import socket as _sock
    _s=_sock.socket(); _s.bind(("127.0.0.1",0)); _dead=_s.getsockname()[1]; _s.close()
    try:
        MCPHttpClient(f"http://127.0.0.1:{_dead}/mcp",timeout=2).connect()
        check("MCP HTTP连接失败处理",False)
    except MCPError as e: check("MCP HTTP连接失败处理",True,e)
    hc.close()
    check("MCP HTTP close发DELETE终止会话",_seen["deleted"] and hc.session_id is None)
finally:
    _srv.shutdown(); _srv.server_close()
print(f"\n{ok} passed, {fail} failed"); sys.exit(1 if fail else 0)
