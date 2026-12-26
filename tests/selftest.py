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

# ---- round6: 耳朵转写后端 / 眼睛vision / 大脑流式+重试(本地mock服务器) ----
import types as _types
_ears=Ears()
check("耳朵转写就绪状态如实", isinstance(_ears.transcribe_ready()["ready"],bool), _ears.transcribe_ready())
_wav6=os.path.join(tmp,"speech.wav")
if shutil.which("ffmpeg"):
    subprocess.run(["ffmpeg","-v","quiet","-f","lavfi","-i","sine=frequency=330:duration=1","-y",_wav6],check=True)
else: open(_wav6,"wb").write(b"RIFF")
if not _ears.transcribe_ready()["ready"]:
    _r=_ears.transcribe(_wav6)
    check("耳朵未装faster-whisper降级报未就绪", _r["ok"]==False and _r["ready"]==False and "未就绪" in _r["error"], _r.get("error"))
else:
    check("耳朵faster-whisper已装(真转写见功能实测)", True)
# 注入假 faster_whisper 模块测分段解析(标注:假后端,非真模型)
_fake=_types.ModuleType("faster_whisper")
class _Seg:
    def __init__(s,a,b,t): s.start,s.end,s.text=a,b,t
class _Info: language="zh"; language_probability=0.98; duration=2.0
class _FakeModel:
    def __init__(s,*a,**k): pass
    def transcribe(s,path,language=None,beam_size=5):
        return iter([_Seg(0.0,1.0," 你好"),_Seg(1.0,2.0,"世界 ")]),_Info()
_fake.WhisperModel=_FakeModel
_saved=sys.modules.get("faster_whisper"); sys.modules["faster_whisper"]=_fake
try:
    _r=Ears({"model":"tiny"}).transcribe(_wav6)
    check("耳朵转写分段解析(假后端)", _r["ok"] and _r["text"]=="你好世界" and len(_r["segments"])==2 and _r["language"]=="zh", _r)
finally:
    if _saved is None: sys.modules.pop("faster_whisper",None)
    else: sys.modules["faster_whisper"]=_saved
check("耳朵转写文件不存在拦截", Ears().transcribe(os.path.join(tmp,"no.wav"))["ok"]==False)

from http.server import BaseHTTPRequestHandler as _BH, ThreadingHTTPServer as _THS
import threading as _th, json as _json
_seen6={"vision":None,"vision_auth":None,"brain_calls":0,"stream_calls":0,"bad_calls":0}
class _H6(_BH):
    def log_message(self,*a): pass
    def _send(self,code,obj=None,raw=None,ctype="application/json"):
        body=raw.encode() if raw is not None else _json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type",ctype)
        self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        payload=_json.loads(self.rfile.read(int(self.headers.get("Content-Length",0))) or b"{}")
        if self.path=="/vision/chat/completions":
            _seen6["vision"]=payload; _seen6["vision_auth"]=self.headers.get("Authorization")
            return self._send(200,{"choices":[{"message":{"content":"图中是一个3x2的PNG测试图"}}],"usage":{"total_tokens":10}})
        if self.path=="/flaky/chat/completions":
            _seen6["brain_calls"]+=1
            if _seen6["brain_calls"]<3: return self._send(500,{"error":"boom"})
            return self._send(200,{"choices":[{"message":{"content":'{"decision":"proceed","plan":["重试后成功"],"confidence":0.9}'}}]})
        if self.path=="/bad/chat/completions":
            _seen6["bad_calls"]+=1; return self._send(400,{"error":"bad request"})
        if self.path=="/stream/chat/completions":
            _seen6["stream_calls"]+=1
            if _seen6["stream_calls"]==1: return self._send(503,{"error":"busy"})
            chunks=['{"decision":"proceed",','"plan":["流式"],"confidence":0.8}']
            raw="".join(f'data: {_json.dumps({"choices":[{"delta":{"content":c}}]})}\n\n' for c in chunks)+"data: [DONE]\n\n"
            return self._send(200,raw=raw,ctype="text/event-stream")
        return self._send(404,{})
_srv6=_THS(("127.0.0.1",0),_H6); _srv6.daemon_threads=True
_th.Thread(target=_srv6.serve_forever,daemon=True).start()
_base6=f"http://127.0.0.1:{_srv6.server_address[1]}"
os.environ["AGENT_EYES_API_KEY"]="test-key"; os.environ["AGENT_BRAIN_API_KEY"]="test-key"
try:
    _eyes=Eyes({"base_url":_base6+"/vision","model":"vision-x","retry_backoff_s":0.01})
    _r=_eyes.inspect(png,"这是什么图?")
    _content=_seen6["vision"]["messages"][0]["content"]
    check("眼睛vision本地mock描述返回", _r["ok"] and "PNG" in _r["description"], _r)
    check("眼睛vision请求格式(image_url data URL+鉴权)",
          _content[1]["type"]=="image_url" and _content[1]["image_url"]["url"].startswith("data:image/png;base64,")
          and _seen6["vision_auth"]=="Bearer test-key" and _seen6["vision"]["model"]=="vision-x")
    check("眼睛vision远程URL直传", _eyes.inspect("https://example.com/a.jpg")["ok"]
          and _seen6["vision"]["messages"][0]["content"][1]["image_url"]["url"]=="https://example.com/a.jpg")
    del os.environ["AGENT_EYES_API_KEY"]
    check("眼睛vision无密钥不调用", _eyes.inspect(png)["ok"]==False)
    os.environ["AGENT_EYES_API_KEY"]="test-key"
    _brain=APIBrain({"base_url":_base6+"/flaky","model":"m","retry_backoff_s":0.01})
    _d=_brain.decide("目标")
    check("大脑500重试后成功", _d["decision"]=="proceed" and _d["attempts"]==3 and _seen6["brain_calls"]==3, _d)
    _bad=APIBrain({"base_url":_base6+"/bad","model":"m","retry_backoff_s":0.01})
    _d=_bad.decide("目标")
    check("大脑400不重试", _d["decision"]=="blocked" and _d["attempts"]==1 and _seen6["bad_calls"]==1, _d)
    _deltas=[]
    _sb=APIBrain({"base_url":_base6+"/stream","model":"m","retry_backoff_s":0.01})
    _d=_sb.decide_stream("目标",on_delta=_deltas.append)
    check("大脑流式SSE增量+解析", _d["decision"]=="proceed" and _d["plan"]==["流式"] and len(_deltas)==2, _d)
    check("大脑流式首字节前503重试", _d["attempts"]==2 and _seen6["stream_calls"]==2)
finally:
    _srv6.shutdown(); _srv6.server_close()
    os.environ.pop("AGENT_EYES_API_KEY",None); os.environ.pop("AGENT_BRAIN_API_KEY",None)


# ---- round6b: 工作台服务API REST+SSE(本地真调) ----
from agent_runtime.service import AgentService, make_server
from agent_runtime.store import TaskStore
import urllib.request as _ur, time as _t6
_svc_rt=Runtime(memory=Memory(os.path.join(tmp,"svc-mem.db")),store=TaskStore(os.path.join(tmp,"svc-tasks.db")))
for _k,_n in [("framework","runtime"),("brain","mock"),("knowledge","local"),("memory","sqlite"),
              ("eyes","metadata"),("ears","faster-whisper"),("hands","sandbox"),("tools","registry")]:
    _svc_rt.register_organ(_k,_n)
from agent_runtime.hosted import WorkspaceStore
_svc=AgentService(_svc_rt,MockBrain(),executor=lambda task,d:{"ok":True,"note":"svc产物"},
    hosted=WorkspaceStore(os.path.join(tmp,"svc-hosted.db")),
                  knowledge=Knowledge(),ears=Ears(),eyes=Eyes())
_srvS=make_server(_svc,"127.0.0.1",0)
_th.Thread(target=_srvS.serve_forever,daemon=True).start()
_sb=f"http://127.0.0.1:{_srvS.server_address[1]}"
def _call(method,path,obj=None):
    req=_ur.Request(_sb+path,method=method,
        data=_json.dumps(obj).encode() if obj is not None else None,
        headers={"Content-Type":"application/json"})
    try:
        with _ur.urlopen(req,timeout=5) as r: return r.status,_json.load(r)
    except _ur.HTTPError as e: return e.code,_json.load(e)
def _wait_state(tid,want,timeout=5):
    t0=_t6.time()
    while _t6.time()-t0<timeout:
        _,d=_call("GET",f"/tasks/{tid}")
        if d["task"]["state"]==want: return d["task"]
        _t6.sleep(0.05)
    return d["task"]
try:
    _code,_d=_call("GET","/health"); check("服务API health",_code==200 and _d["ok"] and _d["missing_organs"]==[],_d)
    _code,_d=_call("GET","/organs"); check("服务API器官列表",_code==200 and len(_d["organs"])==8)
    _code,_d=_call("POST","/tasks",{"goal":"服务任务一","budget_calls":5})
    _tid=_d["task"]["id"]; check("服务API建任务201",_code==201 and _tid,_d)
    _task=_wait_state(_tid,"done"); check("服务API任务跑到done",_task["state"]=="done" and _task["result"]["result"]["ok"],_task["state"])
    _code,_d=_call("POST","/tasks",{"goal":"需批准任务","require_approval":True})
    _tid2=_d["task"]["id"]; _task=_wait_state(_tid2,"awaiting_approval")
    check("服务API批准闸等待",_task["state"]=="awaiting_approval",_task["state"])
    _code,_d=_call("POST",f"/tasks/{_tid2}/approve",{})
    _task=_wait_state(_tid2,"done"); check("服务API批准后done",_code==202 and _task["state"]=="done",_task["state"])
    _code,_d=_call("POST","/tasks",{"goal":"拒绝任务","require_approval":True})
    _tid3=_d["task"]["id"]; _wait_state(_tid3,"awaiting_approval")
    _code,_d=_call("POST",f"/tasks/{_tid3}/reject",{})
    check("服务API拒绝stopped",_code==200 and _d["state"]=="stopped",_d)
    _code,_d=_call("GET","/tasks/nope"); check("服务API任务不存在404",_code==404)
    _code,_d=_call("POST","/memory",{"kind":"note","content":"工作台记忆测试","source":"selftest"})
    _mid=_d["candidate_id"]; check("服务API记忆候选",_code==201 and _mid,_d)
    _code,_d=_call("POST",f"/memory/{_mid}/confirm",{})
    _code2,_d2=_call("GET","/memory?q=%E5%B7%A5%E4%BD%9C%E5%8F%B0%E8%AE%B0%E5%BF%86&only_confirmed=1")
    check("服务API记忆确认后可查",_code==200 and len(_d2["memories"])==1,_d2)
    _code,_d=_call("GET","/knowledge?q=organ"); check("服务API知识查询",_code==200 and len(_d["hits"])>0)
    _code,_d=_call("GET","/ears/ready"); check("服务API耳朵就绪状态",_code==200 and "ready" in _d,_d)
    _code,_d=_call("POST","/eyes/inspect",{"path":png})
    check("服务API眼睛未配置如实",_code==200 and _d["ok"]==False and _d["metadata"]["width"]==3,_d)
    # SSE: 连上后建任务,应收到 task_created/task_state 事件
    import http.client as _hc
    _conn=_hc.HTTPConnection("127.0.0.1",_srvS.server_address[1],timeout=5)
    _conn.request("GET","/events"); _resp=_conn.getresponse()
    _hello=_resp.readline()+_resp.readline()
    check("服务API SSE hello",_resp.status==200 and b"hello" in _hello,_hello[:80])
    _call("POST","/tasks",{"goal":"SSE任务"})
    _buf=b""
    for _ in range(30):
        _line=_resp.readline()
        if not _line: break
        _buf+=_line
        if b"task_state" in _buf and b"done" in _buf: break
    check("服务API SSE任务事件流",b"task_created" in _buf and b"done" in _buf,_buf[:200])
    _conn.close()
    # ---- round7: 最小工作台 UI(GET /ui) ----
    with _ur.urlopen(_sb+"/ui",timeout=5) as _r:
        _ui=_r.read().decode(); _ui_code=_r.status; _ui_ct=_r.headers.get("Content-Type","")
    check("工作台UI /ui 200+html",_ui_code==200 and "text/html" in _ui_ct,_ui_ct)
    check("工作台UI关键元素",all(k in _ui for k in
        ['id="organs"','id="goal"','id="requireApproval"','id="tasks"','id="memories"',
         'id="eventLog"','id="tokenInput"','awaiting_approval']))
    check("工作台UI端点引用+token/SSE如实提示",all(k in _ui for k in
        ['"/organs"','"/tasks"','"/memory"','"/health"','EventSource("/events")',
         "localStorage","Authorization","SSE 不可用","回退"]))
    # ---- round8: 多工作空间隔离 + 托管(心跳/周期/学习) ----
    _code,_wa=_call("POST","/workspaces",{"name":"空间A"}); _wa=_wa["workspace"]["id"]
    _code,_wb=_call("POST","/workspaces",{"name":"空间B"}); _wb=_wb["workspace"]["id"]
    check("多空间创建",_code==201 and _wa!=_wb,(_wa,_wb))
    _code,_d=_call("GET","/workspaces")
    check("多空间列表含默认+A+B",len(_d["workspaces"])>=3,[w["name"] for w in _d["workspaces"]])
    _code,_ta=_call("POST","/tasks",{"goal":"A空间任务","workspace_id":_wa})
    _wait_state(_ta["task"]["id"],"done")
    _code,_la=_call("GET",f"/tasks?workspace_id={_wa}")
    _code,_lb=_call("GET",f"/tasks?workspace_id={_wb}")
    check("任务按空间隔离",any(t["goal"]=="A空间任务" for t in _la["tasks"])
          and all(t["goal"]!="A空间任务" for t in _lb["tasks"]))
    _call("POST","/memory",{"content":"A空间记忆xyz","workspace_id":_wa})
    _code,_ma=_call("GET",f"/memory?q=xyz&workspace_id={_wa}")
    _code,_mb=_call("GET",f"/memory?q=xyz&workspace_id={_wb}")
    check("记忆按空间隔离",len(_ma["memories"])==1 and len(_mb["memories"])==0,(_ma,_mb))
    _call("POST","/knowledge",{"title":"A知识","body":"隔离知识条目qwerty","workspace_id":_wa})
    _code,_ka=_call("GET",f"/knowledge?q=qwerty&workspace_id={_wa}")
    _code,_kb=_call("GET",f"/knowledge?q=qwerty&workspace_id={_wb}")
    check("知识按空间隔离",len(_ka["hits"])==1 and len(_kb["hits"])==0)
    _call("POST","/organs/config",{"workspace_id":_wa,"kind":"brain","name":"mock","enabled":False})
    _code,_ca=_call("GET",f"/organs/config?workspace_id={_wa}")
    _code,_cb=_call("GET",f"/organs/config?workspace_id={_wb}")
    check("器官配置按空间隔离",len(_ca["configs"])==1 and _ca["configs"][0]["enabled"]==False
          and len(_cb["configs"])==0)
    _code,_d=_call("POST","/devices/heartbeat",{"device_id":"dev-1","workspace_id":_wa,"name":"本机"})
    check("设备心跳在线",_code==200 and _d["device"]["online"]==True,_d)
    _code,_d=_call("GET",f"/devices?workspace_id={_wa}")
    check("设备列表按空间",len(_d["devices"])==1 and _d["devices"][0]["id"]=="dev-1")
    _code,_sch=_call("POST","/schedules",{"goal":"周期巡检","workspace_id":_wa,
                                           "interval_s":3600,"first_delay_s":-1})
    check("周期任务创建",_code==201 and _sch["schedule"]["enabled"]==True,_sch)
    _code,_tick=_call("POST","/schedules/tick",{})
    check("周期任务到期触发下发",len(_tick["fired"])==1,_tick)
    _pt=_wait_state(_tick["fired"][0],"done")
    check("周期任务跑到done且属A空间",_pt["state"]=="done" and _pt["workspace_id"]==_wa,_pt)
    _code,_d=_call("GET",f"/schedules?workspace_id={_wa}")
    check("周期任务runs计数+next_run推进",_d["schedules"][0]["runs"]==1
          and _d["schedules"][0]["next_run"]>_t6.time(),_d["schedules"][0])
    _code,_d=_call("GET",f"/learning?workspace_id={_wa}")
    check("学习提炼候选日志",len(_d["learning"])>=1 and "A空间任务" in _d["learning"][0]["summary"]
          or any("A空间任务" in x["summary"] for x in _d["learning"]),_d["learning"][:1])
    _cid=_d["learning"][0]["candidate_id"]
    _code,_mm=_call("GET",f"/memory?workspace_id={_wa}")
    check("学习候选进记忆候选区未自动确认",
          any(m["id"]==_cid and m["status"]=="candidate" for m in _mm["memories"]))
    _code,_d=_call("GET",f"/learning?workspace_id={_wb}")
    check("学习日志按空间隔离",len(_d["learning"])==0)
    with _ur.urlopen(_sb+"/ui",timeout=5) as _r: _ui2=_r.read().decode()
    check("本地UI多空间界面",all(k in _ui2 for k in
        ['id="workspaceSelect"','id="createWorkspace"','id="schedules"','id="learning"',
         '"/workspaces"','workspace_id']))
    # 删除空间:B 可删,默认不可删
    _req=_ur.Request(_sb+f"/workspaces/{_wb}",method="DELETE")
    with _ur.urlopen(_req,timeout=5) as _r: _del_code=_r.status
    _req=_ur.Request(_sb+"/workspaces/default",method="DELETE")
    try:
        _ur.urlopen(_req,timeout=5); _del_def=200
    except _ur.HTTPError as e: _del_def=e.code
    check("删除空间+默认空间保护",_del_code==200 and _del_def==409,(_del_code,_del_def))
    # token 模式: /ui 静态壳免鉴权(浏览器带不了Bearer头),API 未授权401、带token通
    os.environ["AGENT_SERVICE_TOKEN"]="selftest-token"
    _srvT=make_server(_svc,"127.0.0.1",0)
    _th.Thread(target=_srvT.serve_forever,daemon=True).start()
    _tb=f"http://127.0.0.1:{_srvT.server_address[1]}"
    def _raw(path,headers=None):
        req=_ur.Request(_tb+path,headers=headers or {})
        try:
            with _ur.urlopen(req,timeout=5) as r: return r.status,r.read()
        except _ur.HTTPError as e: return e.code,e.read()
    try:
        _c1,_=_raw("/health"); _c2,_b2=_raw("/ui"); _c3,_=_raw("/events")
        _c4,_=_raw("/health",{"Authorization":"Bearer selftest-token"})
        _c5,_=_raw("/health",{"Authorization":"Bearer wrong"})
        check("工作台UI token模式API未授权401",_c1==401 and _c3==401 and _c5==401,(_c1,_c3,_c5))
        check("工作台UI token模式壳200+带token通",_c2==200 and b'id="organs"' in _b2 and _c4==200,(_c2,_c4))
    finally:
        _srvT.shutdown(); _srvT.server_close(); os.environ.pop("AGENT_SERVICE_TOKEN",None)
finally:
    _srvS.shutdown(); _srvS.server_close()

print(f"\n{ok} passed, {fail} failed"); sys.exit(1 if fail else 0)
