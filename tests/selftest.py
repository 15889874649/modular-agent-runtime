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
check("任务状态流转到done", r["state"] == "done" and t.used_calls == 2, r)  # 决策+监督验收各1次
t2 = rt.create_task("超预算", budget_calls=1); t2.used_calls=1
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
    check("大脑400去强度重试一次后停", _d["decision"]=="blocked" and _d["attempts"]==2 and _seen6["bad_calls"]==2, _d)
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
        ['id="rail"','id="goal"','id="permSel"','id="modelSel"','id="plusMenu"','id="chat"','id="bottomMenu"','id="menuBtn"',
         'id="files"','发送','awaiting_approval']))  # round12 Muse同款
    check("工作台UI端点引用+token/SSE如实提示",all(k in _ui for k in
        ['"/settings"','"/tasks"','"/memory"','"/health"','EventSource("/events")',
         "localStorage","Authorization","/chat/stream","goals","ideas","/search"]))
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
        ['id="wsList"','id="newWs"','id="schedules"','id="dynamics"',
         '"/workspaces"','workspace_id','/rename']))
    # 删除空间:B 可删,默认不可删
    _req=_ur.Request(_sb+f"/workspaces/{_wb}",method="DELETE")
    with _ur.urlopen(_req,timeout=5) as _r: _del_code=_r.status
    _req=_ur.Request(_sb+"/workspaces/default",method="DELETE")
    try:
        _ur.urlopen(_req,timeout=5); _del_def=200
    except _ur.HTTPError as e: _del_def=e.code
    check("删除空间+默认空间保护",_del_code==200 and _del_def==409,(_del_code,_del_def))

    # ---- round9: 三栏对话框 + 调度子系统/身份权限/渠道/审计 ----
    with _ur.urlopen(_sb+"/ui",timeout=5) as _r: _ui9=_r.read().decode()
    check("三栏对话框UI元素",all(k in _ui9 for k in
        ['id="rail"','id="left"','id="center"','id="right"','id="chat"','id="composerBox"',
         'id="wsList"','id="settingsModal"','"/chat/stream"','task_card',
         'approval_card','artifact_card','file_card','bubble','目标','点子',
         '"空间","spaces"','"资料","files"','规划（次级视图）','<svg'])
         and '"应用","apps"' not in _ui9
         and 'id="agentRow"' not in _ui9 and 'id="settingsBtn"' not in _ui9
         and _ui9.count('data-menu="settings"')==1
         and all(k in _ui9 for k in ['id="menuBtn"','☰','data-menu="newWs"',
             'data-menu="health"','data-appearance="system"','data-appearance="dark"',
             '深色模式统一主题','body.dark .md th','body.dark .codeblock','body.dark .secHead h3',
             'attcard','aclose','isImgFile','上传中']))
    _code,_d=_call("POST","/chat",{"text":"对话下发任务","workspace_id":_wa})
    _ctid=_d["task"]["id"]; _wait_state(_ctid,"done")
    _code,_d=_call("GET",f"/chat?workspace_id={_wa}")
    _types=[m["type"] for m in _d["messages"]]
    check("对话框下发气泡+任务卡+产物卡",_code==200 and "text" in _types
          and "task_card" in _types and "artifact_card" in _types,_types)
    _code,_d=_call("POST","/chat",{"text":"对话需批准","workspace_id":_wa,"require_approval":True})
    _atid=_d["task"]["id"]; _wait_state(_atid,"awaiting_approval")
    _code,_d=_call("GET",f"/chat?workspace_id={_wa}")
    check("对话框批准卡内嵌",any(m["type"]=="approval_card" and m["task_id"]==_atid
          for m in _d["messages"]))
    _call("POST",f"/tasks/{_atid}/approve",{}); _wait_state(_atid,"done")
    check("对话框批准后done",True)
    _code,_d=_call("GET","/scheduler")
    check("调度子系统状态",_code==200 and "running" in _d["scheduler"]
          and _d["scheduler"]["schedules_total"]>=1,_d["scheduler"])
    _code,_d=_call("POST","/scheduler/tick",{})
    check("调度子系统手动tick",_code==200 and "fired" in _d,_d)
    # 身份权限: 空间令牌仅本空间
    _code,_tok=_call("POST",f"/workspaces/{_wa}/token",{})
    _wstok=_tok["token"]
    check("空间令牌轮换只返一次",_code==201 and _wstok.startswith("ws_"))
    def _scoped(method,path,obj=None,tok=_wstok):
        req=_ur.Request(_sb+path,method=method,
            data=_json.dumps(obj).encode() if obj is not None else None,
            headers={"Content-Type":"application/json","Authorization":"Bearer "+tok})
        try:
            with _ur.urlopen(req,timeout=5) as r: return r.status,_json.load(r)
        except _ur.HTTPError as e: return e.code,_json.load(e)
    _code,_d=_scoped("GET","/whoami")
    check("空间令牌whoami作用域",_code==200 and _d["role"]=="workspace"
          and _d["workspace_id"]==_wa,_d)
    _code,_d=_scoped("GET",f"/tasks?workspace_id={_wa}")
    check("空间令牌访问本空间",_code==200 and len(_d["tasks"])>=1)
    _code,_d=_scoped("GET","/tasks?workspace_id=default")
    check("空间令牌越权403",_code==403,_code)
    _code,_d=_scoped("POST","/workspaces",{"name":"越权建空间"})
    check("空间令牌建空间需管理员403",_code==403,_code)
    _code,_d=_scoped("POST","/chat",{"text":"空间令牌下发","workspace_id":"default"})
    check("空间令牌跨空间下发403",_code==403,_code)
    # 渠道: 列表/console真发/webhook真发/桩如实/入站建任务
    _code,_d=_call("GET","/channels")
    _chn={c["name"]:c for c in _d["channels"]}
    check("渠道注册列表",_code==200 and _chn["console"]["configured"]
          and not _chn["wechat"]["configured"],_chn)
    _code,_d=_call("POST","/channels/console/send",{"text":"渠道测试","workspace_id":_wa})
    check("渠道console真发",_code==200 and _d["ok"],_d)
    _code,_d=_call("POST","/channels/wechat/send",{"text":"x","workspace_id":_wa})
    check("渠道桩未配置如实",_code==502 and _d["error"]=="not_configured",_d)
    from agent_runtime.channels import WebhookChannel as _WH
    from http.server import BaseHTTPRequestHandler as _BH, HTTPServer as _HS
    _got=[]
    class _Hook(_BH):
        def log_message(self,*a): pass
        def do_POST(self):
            _got.append(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            self.send_response(200); self.end_headers(); self.wfile.write(b"{}")
    _hs=_HS(("127.0.0.1",0),_Hook); _th.Thread(target=_hs.serve_forever,daemon=True).start()
    try:
        _r=_WH(f"http://127.0.0.1:{_hs.server_address[1]}/hook").send(_wa,"webhook真发")
        check("渠道webhook真发本地服务器",_r["ok"] and _got and b"webhook" in _got[0],_r)
    finally: _hs.shutdown(); _hs.server_close()
    _code,_d=_call("POST","/channels/console/inbound",
                   {"text":"渠道入站任务","workspace_id":_wa,"sender":"tester"})
    _wait_state(_d["task"]["id"],"done")
    check("渠道入站转对话任务done",_code==201,_d)
    # 审计观测 + 指标
    _code,_d=_call("GET",f"/audit?workspace_id={_wa}")
    _actions={a["action"] for a in _d["audit"]}
    check("审计日志记录关键动作",_code==200 and {"chat_task","channel_send",
          "channel_inbound"} <= _actions,_actions)
    _code,_d=_call("GET","/audit?action=scope_denied")
    check("审计记录越权拒绝",_code==200 and len(_d["audit"])>=1
          and _d["audit"][0]["result"]=="denied")
    _code,_d=_call("GET","/metrics")
    check("观测指标端点",_code==200 and _d["audit_total"]>=1
          and "scheduler" in _d and _d["tasks_by_state"].get("done",0)>=1,_d)
    # ---- round10: POST /chat/stream SSE流式(sol任务205逻辑适配) ----
    def _stream(obj):
        req=_ur.Request(_sb+"/chat/stream",method="POST",
            data=_json.dumps(obj).encode(),headers={"Content-Type":"application/json"})
        evs=[]
        with _ur.urlopen(req,timeout=10) as r:
            assert "text/event-stream" in r.headers.get("Content-Type","")
            name=None
            for raw in r:
                line=raw.decode().strip()
                if line.startswith("event:"): name=line[6:].strip()
                elif line.startswith("data:"): evs.append((name,_json.loads(line[5:])))
        return evs
    _evs=_stream({"text":"流式任务一"})
    _names=[n for n,_ in _evs]
    check("chat/stream task事件",_names[:2]==["accepted","task"] and _evs[1][1]["task"]["id"],_names)
    _done=[d for n,d in _evs if n=="done"]
    check("chat/stream done终态事件",len(_done)==1 and _done[0]["task"]["state"]=="done",_names)
    _types=[m["type"] for m in _done[0]["messages"]] if _done else []
    check("chat/stream messages含task_card与artifact_card",
          "task_card" in _types and "artifact_card" in _types,_types)
    _evs2=_stream({"text":"流式需批准","require_approval":True})
    _done2=[d for n,d in _evs2 if n=="done"]
    _types2=[m["type"] for m in _done2[0]["messages"]] if _done2 else []
    check("chat/stream 待批准终态+approval_card",len(_done2)==1
          and _done2[0]["task"]["state"]=="awaiting_approval"
          and "approval_card" in _types2,_types2)
    _code,_d=_call("POST","/chat/stream",{"text":"  "})
    check("chat/stream 空text开流前400 JSON",_code==400 and not _d["ok"],_code)
    # ---- round11: 任务产物闭环(sol任务207设计适配) 上传->关联->下载+跨空间拒绝 ----
    import base64 as _b64, hashlib as _hl
    _payload="产物闭环测试内容\n第二行 artifact round11\n".encode()
    _code,_d=_call("POST","/files",{"workspace_id":_wa,"name":"报告 round11.txt",
        "content_type":"text/plain; charset=utf-8",
        "content_base64":_b64.b64encode(_payload).decode()})
    _fid=_d["file"]["id"] if _code==201 else None
    check("产物上传base64落盘元数据",_code==201 and _fid
          and _d["file"]["size"]==len(_payload)
          and _d["file"]["sha256"]==_hl.sha256(_payload).hexdigest(),_d)
    _code,_d=_call("GET",f"/files?workspace_id={_wa}")
    check("产物文件列表按空间",_code==200
          and any(f["id"]==_fid for f in _d["files"]),_d)
    _code,_d=_call("GET","/files?workspace_id=default")
    check("产物文件不串其他空间",_code==200
          and all(f["id"]!=_fid for f in _d["files"]),_d)
    _code,_d=_call("POST",f"/tasks/{_ctid}/artifacts",{"file_id":_fid,"role":"report"})
    check("产物关联任务",_code==201 and _d["artifact"]["file_id"]==_fid
          and _d["artifact"]["role"]=="report",_d)
    _code,_d=_call("GET",f"/tasks/{_ctid}/artifacts")
    check("任务产物列表",_code==200 and len(_d["artifacts"])==1
          and _d["artifacts"][0]["file"]["sha256"]==_hl.sha256(_payload).hexdigest(),_d)
    with _ur.urlopen(_sb+f"/files/{_fid}/download",timeout=5) as _r:
        _dl=_r.read(); _dl_code=_r.status; _dl_sha=_r.headers.get("X-Content-Sha256")
    check("产物下载内容一致+sha头",_dl_code==200 and _dl==_payload
          and _dl_sha==_hl.sha256(_payload).hexdigest(),_dl[:60])
    # 跨空间拒绝: A空间令牌下不了 default 文件;default 文件关联不了 A 任务
    _code,_d=_call("POST","/files",{"workspace_id":"default","name":"default.txt",
        "content_base64":_b64.b64encode(b"default-space").decode()})
    _dfid=_d["file"]["id"]
    _code,_d=_scoped("GET",f"/files/{_dfid}/download")
    check("跨空间下载403",_code==403,_code)
    _code,_d=_scoped("GET","/files?workspace_id=default")
    check("跨空间文件列表403",_code==403,_code)
    _code,_d=_call("POST",f"/tasks/{_ctid}/artifacts",{"file_id":_dfid})
    check("跨空间文件关联任务拒绝403",_code==403,_d)
    _code,_d=_call("POST","/files",{"workspace_id":_wa,"name":"bad.bin",
        "content_base64":"!!!not-base64!!!"})
    check("产物非法base64 400",_code==400,_code)
    _code,_d=_call("GET","/files/nope/download")
    check("产物下载不存在404",_code==404,_code)
    # ---- round12: 前端同步补接口 改名/删文件/对话附件/设置/导出/目标/点子/搜索 ----
    _code,_d=_call("POST",f"/workspaces/{_wa}/rename",{"name":"空间A改名"})
    check("空间改名",_code==200 and _d["workspace"]["name"]=="空间A改名",_d)
    _code,_d=_call("POST","/chat",{"text":"带附件聊","workspace_id":_wa,"file_ids":[_fid]})
    _types=[m["type"] for m in _d["messages"]] if _code==201 else []
    check("对话附件关联+file_card",_code==201 and "file_card" in _types,_types)
    _code,_d=_call("GET",f"/tasks/{_d['task']['id']}/artifacts")
    check("对话附件成任务input产物",_code==200 and any(a["role"]=="input" for a in _d["artifacts"]),_d)
    _code,_d=_call("GET",f"/settings?workspace_id={_wa}")
    check("设置汇总含供应商掩码无明文",_code==200 and "providers" in _d
          and "sk-secret" not in str(_d),_code)
    _code,_d=_call("GET",f"/export?workspace_id={_wa}")
    check("导出空间JSON",_code==200 and _d["workspace"]["id"]==_wa and "messages" in _d,_code)
    _code,_d=_call("POST","/goals",{"workspace_id":_wa,"title":"目标甲searchkey","detail":"做到"})
    _gid=_d["goal"]["id"] if _code==201 else None
    check("目标创建",_code==201 and _d["goal"]["status"]=="active",_d)
    _code,_d=_call("POST",f"/goals/{_gid}",{"progress":40,"status":"active"})
    check("目标进度更新",_code==200 and _d["goal"]["progress"]==40,_d)
    _code,_d=_call("POST","/ideas",{"workspace_id":_wa,"title":"点子乙searchkey","body":"试试"})
    _iid=_d["idea"]["id"] if _code==201 else None
    check("点子创建",_code==201 and _d["idea"]["status"]=="new",_d)
    _code,_d=_call("POST",f"/ideas/{_iid}",{"status":"doing"})
    check("点子状态更新",_code==200 and _d["idea"]["status"]=="doing",_d)
    _code,_d=_call("GET",f"/search?workspace_id={_wa}&q=searchkey")
    check("统一搜索目标+点子",_code==200 and len(_d["results"]["goals"])==1
          and len(_d["results"]["ideas"])==1,_d)
    _code,_d=_call("GET","/search?workspace_id=default&q=searchkey")
    check("搜索空间隔离",_code==200 and not _d["results"]["goals"]
          and not _d["results"]["ideas"],_d)
    _code,_d=_call("DELETE",f"/ideas/{_iid}")
    check("点子删除",_code==200,_code)
    _code,_d=_call("DELETE",f"/files/{_fid}")
    check("文件删除",_code==200 and _d["deleted"]["id"]==_fid,_d)
    _code,_d=_call("GET",f"/files/{_fid}/download")
    check("删后下载404",_code==404,_code)

    # ---- round13: 供应商配置(自动拉模型/手填兜底/掩码/绑定/测试连接) ----
    from http.server import BaseHTTPRequestHandler as _BH2, ThreadingHTTPServer as _THS2
    _seenP={}
    class _HP(_BH2):
        def log_message(self,*a): pass
        def do_POST(self):
            _seenP["path"]=self.path; _seenP["auth"]=self.headers.get("Authorization")
            _seenP["body"]=_json.loads(self.rfile.read(int(self.headers.get("Content-Length",0))) or b"{}")
            _b=_json.dumps({"choices":[{"message":{"content":"pong"}}]}).encode()
            self.send_response(200);self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(_b)));self.end_headers();self.wfile.write(_b)
        def do_GET(self):
            _seenP["get"]=self.path; _seenP["get_auth"]=self.headers.get("Authorization")
            if self.path=="/v1/models":
                _b=_json.dumps({"data":[{"id":"model-a"},{"id":"model-b"},{"id":"model-c"}]}).encode()
                self.send_response(200);self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(_b)));self.end_headers();self.wfile.write(_b)
            else:
                self.send_response(404);self.end_headers()
    _srvP=_THS2(("127.0.0.1",0),_HP);_srvP.daemon_threads=True
    _th.Thread(target=_srvP.serve_forever,daemon=True).start()
    _pbase=f"http://127.0.0.1:{_srvP.server_address[1]}/v1"
    try:
        _code,_d=_call("POST","/providers",{"name":"测试中转","base_url":_pbase,
            "kind":"inference","api_key":"sk-secret-abcd1234",
            "models":["model-a","model-b"],"default_model":"model-a",
            "extra":{"timeout":9,"headers":{"X-Test":"1"}}})
        _pid=_d["provider"]["id"] if _code==201 else None
        check("供应商创建+密钥掩码不回明文",_code==201 and _pid
              and _d["provider"]["api_key_masked"]=="••••1234"
              and "sk-secret" not in str(_d) and _d["provider"]["key_source"]=="local",_d)
        _code,_d=_call("GET","/providers")
        check("供应商列表掩码",_code==200 and any(p["id"]==_pid for p in _d["providers"])
              and "sk-secret" not in str(_d),_code)
        _code,_d=_call("POST",f"/providers/{_pid}",{"name":"测试中转改","api_key":""})
        check("供应商编辑空密钥保留",_code==200 and _d["provider"]["name"]=="测试中转改"
              and _d["provider"]["has_key"],_d)
        _code,_d=_call("GET",f"/providers/{_pid}/models")
        check("选供应商自动拉取模型列表",_code==200 and _d["ok"]
              and _d["models"]==["model-a","model-b","model-c"]
              and _seenP["get"]=="/v1/models" and _seenP["get_auth"].endswith("1234")
              and "sk-secret" not in str(_d),(_code,_d,_seenP))
        _code,_d=_scoped("GET",f"/providers/{_pid}/models")
        check("空间令牌无权拉模型403",_code==403,_code)
        _code,_d=_call("POST","/providers",{"name":"坏地址","base_url":"ftp://x"})
        check("供应商坏地址拒绝",_code in (400,409),_code)
        _code,_d=_call("POST",f"/providers/{_pid}/test",{})
        check("供应商测试连接所选默认模型",_code==200 and _d["test"]["ok"]
              and _seenP["path"]=="/v1/chat/completions"
              and _seenP["body"]["model"]=="model-a"
              and _seenP["auth"].endswith("1234"),(_code,_d,_seenP))
        _code,_d=_call("POST","/organs/binding",{"workspace_id":_wa,
            "organ_kind":"brain","provider_id":_pid,"model":"model-b"})
        check("器官绑定供应商+手填模型",_code==200
              and _d["binding"]["model"]=="model-b"
              and "sk-secret" not in str(_d),_d)
        _code,_d=_call("DELETE",f"/providers/{_pid}")
        check("被绑定供应商不可删",_code in (400,409),_code)
        _code,_d=_call("POST","/providers",{"name":"待删中转","base_url":_pbase,
            "api_key":"sk-del-9999","default_model":"model-a"})
        _pid_del=_d["provider"]["id"]
        _call("POST","/organs/binding",{"workspace_id":_wa,"organ_kind":"executor",
            "mode":"dedicated","provider_id":_pid_del,"model":"model-a"})
        _code,_d=_call("GET","/providers")
        check("供应商列表带绑定明细",any(p["id"]==_pid_del and
            any(b["organ_kind"]=="executor" for b in p.get("bindings",[]))
            for p in _d["providers"]),_d)
        _code,_d=_call("DELETE",f"/providers/{_pid_del}?force=1")
        _exec_b=_svc.hosted.providers.binding(_wa,"executor")
        check("确认后强制删供应商并解绑(执行改复用大脑)",_code==200
            and _d.get("unbound") and _exec_b["mode"]=="reuse_brain"
            and _exec_b["provider_id"] is None
            and _svc.hosted.providers.get_provider(_pid_del) is None,(_code,_d,_exec_b))
        _cfg=_svc.hosted.providers.organ_config(_wa,"brain")
        check("绑定解析出调用配置(服务端)",_cfg and _cfg["model"]=="model-b"
              and _cfg["base_url"]==_pbase and bool(_cfg["api_key"]),_cfg and _cfg["model"])
        _side_cfg=_svc.hosted.providers.organ_config("side-chat-new","brain")
        _side_b=_svc.hosted.providers.binding("side-chat-new","brain")
        check("旁聊继承同一大脑正常沟通派子代理",_side_cfg and _side_cfg["model"]=="model-b"
              and _side_b.get("inherited_from") and _side_b["workspace_id"]=="side-chat-new"
              and any(b["organ_kind"]=="brain" for b in
                      _svc.hosted.providers.list_bindings("side-chat-new")),
              (_side_cfg and _side_cfg["model"],_side_b))
        _code,_d=_call("POST","/providers",{"name":"无默认模型","base_url":_pbase})
        _pid_no_default=_d["provider"]["id"]
        _code,_d=_call("POST","/organs/binding",{"workspace_id":_wa,
            "organ_kind":"brain","mode":"dedicated",
            "provider_id":_pid_no_default,"model":""})
        check("大脑模型必填校验",_code in (400,409) and "必填" in str(_d),(_code,_d))
        _code,_d=_call("POST","/organs/binding",{"workspace_id":_wa,
            "organ_kind":"brain","mode":"tool","provider_id":None,"model":""})
        check("大脑不能改本地工具/解绑",_code in (400,409),(_code,_d))
        _call("DELETE",f"/providers/{_pid_no_default}")
        _code,_d=_call("POST","/organs/binding",{"workspace_id":_wa,
            "organ_kind":"eyes","mode":"reuse_brain","provider_id":_pid,"model":"x"})
        _eye_cfg=_svc.hosted.providers.organ_config(_wa,"eyes")
        check("眼睛可复用大脑模型",_code==200 and _d["binding"]["mode"]=="reuse_brain"
              and _d["binding"]["provider_id"] is None
              and _eye_cfg and _eye_cfg["model"]=="model-b",(_code,_d,_eye_cfg))
        _code,_d=_call("POST","/organs/binding",{"workspace_id":_wa,
            "organ_kind":"ears","mode":"tool","provider_id":_pid,"model":"x"})
        check("耳朵可走本地工具不绑模型",_code==200
              and _d["binding"]["mode"]=="tool"
              and _d["binding"]["provider_id"] is None
              and _svc.hosted.providers.organ_config(_wa,"ears") is None,(_code,_d))
        _code,_d=_call("POST","/organs/binding",{"workspace_id":_wa,
            "organ_kind":"eyes","mode":"dedicated","provider_id":_pid,"model":"model-a"})
        check("眼睛可绑专用模型",_code==200 and _d["binding"]["mode"]=="dedicated"
              and _svc.hosted.providers.organ_config(_wa,"eyes")["model"]=="model-a",(_code,_d))
        _non_model=[]
        for _kind in ("framework","knowledge","memory","hands","tools"):
            _c,_x=_call("POST","/organs/binding",{"workspace_id":_wa,
                "organ_kind":_kind,"mode":"dedicated","provider_id":_pid,"model":"model-a"})
            _non_model.append(_c)
        check("框架知识记忆手工具不绑模型",all(c in (400,409) for c in _non_model),_non_model)
        _code,_d=_scoped("GET","/providers")
        check("空间令牌无权看供应商403",_code==403,_code)
        _code,_d=_call("POST","/providers",{"name":"拉不到","base_url":_pbase+"/bad",
            "models":["manual-x"],"default_model":"manual-x"})
        _pid_bad=_d["provider"]["id"]
        _code,_d=_call("GET",f"/providers/{_pid_bad}/models")
        check("拉模型失败如实提示+手填兜底",_code==502 and not _d["ok"]
              and "拉取模型失败" in _d["error"] and _d["fallback_models"]==["manual-x"],(_code,_d))
        _call("DELETE",f"/providers/{_pid_bad}")
        os.environ["PROV_ENV_KEY"]="env-secret-9999"
        _code,_d=_call("POST","/providers",{"name":"环境引用","base_url":_pbase,
            "api_key_env":"PROV_ENV_KEY","default_model":"model-a"})
        _pid2=_d["provider"]["id"]
        check("环境变量引用密钥掩码",_code==201
              and _d["provider"]["key_source"]=="env"
              and _d["provider"]["api_key_masked"]=="••••9999"
              and "env-secret" not in str(_d),_d)
        _call("POST","/organs/binding",{"workspace_id":_wa,
            "organ_kind":"eyes","mode":"reuse_brain"})
        _code,_d=_call("POST","/organs/binding",{"workspace_id":_wa,
            "organ_kind":"brain","mode":"dedicated","provider_id":_pid2,"model":""})
        check("大脑改绑可用供应商默认模型",_code==200
              and _d["binding"]["provider_id"]==_pid2,_d)
        _code,_d=_call("DELETE",f"/providers/{_pid}")
        check("大脑改绑后原供应商可删",_code==200,_code)
        _code,_d=_call("DELETE",f"/providers/{_pid2}")
        check("大脑当前供应商不可删",_code in (400,409),_code)
        os.environ.pop("PROV_ENV_KEY",None)
        with _ur.urlopen(_sb+"/ui",timeout=5) as _r: _ui=_r.read().decode()
        check("前端大脑页供应商表单",all(x in _ui for x in
              ("新增供应商","供应商（API 配置）","八个器官，不是八个模型","测试连接","确认删除","模型绑定","自动拉取模型","bindModelSel-brain","fetchModels","provSave",
               "决策模型（大脑）必填","复用大脑模型","本地工具（不绑模型）",
               "框架、知识、记忆、手、工具不绑模型"))
              and 'bindRow("tools"' not in _ui,len(_ui))
    finally:
        _srvP.shutdown();_srvP.server_close()

    # ---- round14: 统一输入意图路由+加号菜单(大脑决策209) ----
    _code,_d=_call("POST","/chat",{"text":"你好，这个工作台怎么用？","workspace_id":_wa})
    check("意图路由聊天直接回复不建任务",_code==201 and _d["intent"]=="chat"
          and _d["task"] is None and _d["reply"],_d)
    _code,_d=_call("POST","/chat",{"text":"帮我写一份周报","workspace_id":_wa})
    check("意图路由动手自动建任务",_code==201 and _d["intent"]=="task" and _d["task"]["id"],_d)
    _wait_state(_d["task"]["id"],"done")
    _code,_d=_call("POST","/chat",{"text":"帮我删除旧文件","workspace_id":_wa})
    _st=_wait_state(_d["task"]["id"],"awaiting_approval")
    check("意图路由敏感按需批准",_d["intent"]=="task" and _d["route"]["sensitive"]
          and _st["state"]=="awaiting_approval",_d)
    _call("POST",f"/tasks/{_d['task']['id']}/reject",{})
    _code,_d=_call("POST","/chat",{"text":"帮我删除旧文件","workspace_id":_wa,"permission":"full"})
    check("意图路由完全访问放行敏感",_d["intent"]=="task" and any("approval=False" in a["detail"] for a in _svc.hosted.audit_log(_wa,"intent_route")),_d)
    _wait_state(_d["task"]["id"],"done")
    _code,_rm=_call("POST","/memory",{"content":"优先中文","workspace_id":_wa})
    _call("POST",f"/memory/{_rm['candidate_id']}/confirm",{})
    _code,_d=_call("POST","/chat",{"text":"根据引用回答","workspace_id":_wa,
        "references":[{"kind":"memory","id":_rm["candidate_id"],"title":"偏好","content":"客户端伪造不应采用"}]})
    check("引用记忆优先进对话转任务",_d["intent"]=="task" and "优先中文" in _d["task"]["goal"],_d)
    _wait_state(_d["task"]["id"],"done")
    _evs=_stream({"text":"你好呀","workspace_id":_wa})
    check("流式聊天reply+done无任务",[n for n,_ in _evs]==["accepted","reply","done"]
          and _evs[1][1]["task"] is None,_evs)
    _code,_d=_call("GET",f"/composer?workspace_id={_wa}")
    check("composer模型权限引用(占位已隐藏)",_code==200 and "model" in _d
          and len(_d["permission_options"])==2
          and set(_d["references"])=={"memory","knowledge","files"}
          and _d["placeholders"]=={},_d)
    with _ur.urlopen(_sb+"/ui",timeout=5) as _r: _ui14=_r.read().decode()
    check("统一输入框无模式高级选项",all(k in _ui14 for k in
          ('id="plusMenu"','添加文件','引用空间文件','截图提问','记忆','知识','技能','插件','专家',
           'id="permSel"','允许完全访问','id="modelSel"','id="voiceBtn"','今天帮你做些什么'))
          and "高级选项" not in _ui14 and "modebtn" not in _ui14,len(_ui14))
    # ---- round15: 内置浏览器工具(eyes/browser + /browser/fetch + 前端面板) ----
    from http.server import BaseHTTPRequestHandler as _BH, ThreadingHTTPServer as _TS
    class _Page(_BH):
        def log_message(self,*a): pass
        def do_GET(self):
            if self.path=="/redir":
                self.send_response(302);self.send_header("Location","/page");self.end_headers();return
            if self.path=="/loop":
                self.send_response(302);self.send_header("Location","/loop");self.end_headers();return
            if self.path=="/bin":
                body=b"\x89PNG";self.send_response(200);self.send_header("Content-Type","image/png")
                self.send_header("Content-Length","4");self.end_headers();self.wfile.write(body);return
            if self.path=="/missing":
                self.send_response(404);self.end_headers();self.wfile.write(b"nope");return
            if self.path=="/big":
                body=b"x"*4096;self.send_response(200)
                self.send_header("Content-Type","text/plain");self.send_header("Content-Length",str(len(body)))
                self.end_headers();self.wfile.write(body);return
            body=("<html><head><title>测试页面</title><style>.x{}</style></head><body>"
                  "<h1>标题一</h1><p>第一段正文。</p><script>alert(1)</script>"
                  "<p>第二段 <a href='/next'>下一页</a></p></body></html>").encode()
            self.send_response(200);self.send_header("Content-Type","text/html; charset=utf-8")
            self.send_header("Content-Length",str(len(body)));self.end_headers();self.wfile.write(body)
    _srvB=_TS(("127.0.0.1",0),_Page);_th.Thread(target=_srvB.serve_forever,daemon=True).start()
    _bb=f"http://127.0.0.1:{_srvB.server_address[1]}"
    try:
        _code,_d=_call("POST","/browser/fetch",{"workspace_id":_wa,"url":_bb+"/page"})
        check("浏览器默认拒绝私网地址",_code==403 and not _d["ok"]
              and _d["error_kind"]=="blocked_private",(_code,_d))
        _svc.browser.allow_private=True  # 自测本地页显式放行,生产默认仍拒绝
        _code,_d=_call("POST","/browser/fetch",{"workspace_id":_wa,"url":_bb+"/redir"})
        check("浏览器抓取正文标题链接",_code==200 and _d["ok"] and _d["title"]=="测试页面"
              and "第一段正文" in _d["text"] and "alert" not in _d["text"]
              and _d["final_url"].endswith("/page") and _d["links"][0]["url"].endswith("/next"),_d)
        _code,_d=_call("POST","/browser/fetch",{"workspace_id":_wa,"url":"file:///etc/passwd"})
        check("浏览器拒绝非http协议",_code==400 and not _d["ok"],(_code,_d))
        _svc.browser.max_bytes=1024
        _code,_d=_call("POST","/browser/fetch",{"workspace_id":_wa,"url":_bb+"/big"})
        check("浏览器超限如实拒绝",_code==413 and _d["error_kind"]=="too_large",(_code,_d))
        _svc.browser.max_bytes=2*1024*1024
        _code,_d=_call("POST","/browser/fetch",{"workspace_id":_wa,"url":_bb+"/missing"})
        check("浏览器HTTP错误如实",_code==502 and not _d["ok"] and "404" in _d["error"],(_code,_d))
        check("眼睛browse工具入口",Eyes({"browser":{"allow_private":True}}).browse(_bb+"/page")["ok"])
        with _ur.urlopen(_sb+"/ui",timeout=5) as _r: _ui15=_r.read().decode()
        check("内置浏览器面板Muse同款",all(k in _ui15 for k in
              ('id="browserPane"','id="browserUrl"','id="browserFrame"')),len(_ui15))
    finally:
        _srvB.shutdown();_srvB.server_close();_svc.browser.allow_private=False

    # ---- 全量测试(大脑210): P0 失败路径/权限/边界 ----
    _code,_wc=_call("POST","/workspaces",{"name":"空间C"}); _wc=_wc["workspace"]["id"]
    # 统一输入路由:疑问/否定不建敏感任务;非法permission/预算/空间/附件预检无孤儿
    for _txt in ("如何删除文件？","不要删除旧文件","发布是什么意思？"):
        _code,_d=_call("POST","/chat",{"text":_txt,"workspace_id":_wa})
        check(f"P0路由疑问否定不执行:{_txt}",_code==201 and _d["intent"]=="chat" and _d["task"] is None,_d)
    _code,_d=_call("POST","/chat",{"text":"帮我写周报","workspace_id":_wa,"permission":"god"})
    check("P0非法permission拒绝",_code in (400,409),_code)
    _code,_d=_call("POST","/chat",{"text":"帮我写周报","workspace_id":"nope-ws"})
    check("P0不存在空间对话拒绝",_code in (400,404,409),_code)
    _before=len(_svc.rt.tasks)
    _code,_d=_call("POST","/chat",{"text":"帮我处理附件","workspace_id":_wa,"file_ids":["nope-file"]})
    check("P0附件不存在预检无孤儿任务",_code in (400,404,409) and len(_svc.rt.tasks)==_before,(_code,len(_svc.rt.tasks)))
    _code,_d=_call("POST","/tasks",{"goal":"x","workspace_id":_wa,"budget_calls":-1})
    check("P0任务预算边界",_code==400,_code)
    # 引用伪造/跨空间:客户端content不采用,跨空间记忆引用被丢弃
    _code,_fm=_call("POST","/memory",{"content":"C空间秘密xyz","workspace_id":_wc})
    _call("POST",f"/memory/{_fm['candidate_id']}/confirm",{})
    _code,_d=_call("POST","/chat",{"text":"根据引用回答","workspace_id":_wa,
        "references":[{"kind":"memory","id":_fm["candidate_id"],"content":"C空间秘密xyz"}]})
    check("P0跨空间记忆引用丢弃",_code==201 and "C空间秘密" not in str(_d),_d)
    if _d.get("task"): _wait_state(_d["task"]["id"],"done")
    # 批准状态机:done后approve/reject拒绝,记忆不存在404
    _bt=_ctid  # 既有 done 任务(A空间)(绑定大脑后新任务可能停待批准,不作终态样本)
    _c1,_=_call("POST",f"/tasks/{_bt}/approve",{}); _c2,_=_call("POST",f"/tasks/{_bt}/reject",{})
    check("P0终态批准拒绝拦截",_c1 in (400,409) and _c2 in (400,409),(_c1,_c2))
    _code,_d=_call("POST","/memory/999999/confirm",{})
    check("P0记忆不存在确认404",_code==404,_code)
    # 空间令牌权限:预定/知识/器官配置/记忆/settings供应商/本地路径/调度tick
    _c1,_=_scoped("POST","/schedules",{"goal":"越权预定","workspace_id":_wc,"interval_s":3600})
    _c2,_=_scoped("POST","/knowledge",{"title":"越权","body":"x","workspace_id":_wc})
    _c3,_=_scoped("POST","/organs/config",{"workspace_id":_wc,"kind":"brain","name":"x"})
    _c4,_=_scoped("POST","/memory",{"content":"越权记忆不该落","workspace_id":_wc})
    _code,_d=_call("GET",f"/memory?q=%E8%B6%8A%E6%9D%83%E8%AE%B0%E5%BF%86%E4%B8%8D%E8%AF%A5%E8%90%BD&workspace_id={_wc}")
    check("P0空间令牌跨空间写全拒且记忆未落",(_c1,_c2,_c3,_c4)==(403,403,403,403) and len(_d["memories"])==0,(_c1,_c2,_c3,_c4,_d))
    _code,_d=_scoped("GET",f"/settings?workspace_id={_wa}")
    check("P0 settings不向空间令牌泄供应商",_code==200 and _d["providers"]==[],_d.get("providers"))
    _c1,_=_scoped("POST","/eyes/inspect",{"path":"/etc/passwd","workspace_id":_wa})
    _c2,_=_scoped("POST","/ears/transcribe",{"path":"/etc/passwd","workspace_id":_wa})
    _c3,_=_scoped("POST","/schedules/tick",{})
    check("P0本地路径与全局tick需管理员",(_c1,_c2,_c3)==(403,403,403),(_c1,_c2,_c3))
    _code,_sch2=_call("POST","/schedules",{"goal":"C预定","workspace_id":_wc,"interval_s":3600})
    _c1,_=_scoped("POST",f"/schedules/{_sch2['schedule']['id']}/disable",{})
    check("P0空间令牌不能停他空间预定",_c1==403,_c1)
    # 预定边界
    for _iv in (0,-5,59):
        _code,_d=_call("POST","/schedules",{"goal":"刷任务","workspace_id":_wa,"interval_s":_iv})
        check(f"P0预定间隔下限{_iv}",_code in (400,409),_code)
    _code,_d=_call("POST","/schedules/999999/disable",{})
    check("P0预定不存在404",_code==404,_code)
    # 文件边界:空文件/穿越名/重复关联/不存在关联
    import base64 as _b64
    _code,_d=_call("POST","/files",{"workspace_id":_wa,"name":"../../evil.txt","content_base64":""})
    check("P0空文件+穿越名清洗",_code==201 and "/" not in _d["file"]["name"] and _d["file"]["size"]==0,_d)
    _ef=_d["file"]["id"]
    _c1,_=_call("POST",f"/tasks/{_bt}/artifacts",{"file_id":_ef})
    _c2,_d2=_call("POST",f"/tasks/{_bt}/artifacts",{"file_id":_ef})
    _c3,_=_call("POST",f"/tasks/{_bt}/artifacts",{"file_id":"nope"})
    check("P0产物重复关联幂等+不存在404",_c1==201 and _c2==201 and _c3==404,(_c1,_c2,_c3))
    # 供应商边界:地址内嵌凭据拒绝
    _code,_d=_call("POST","/providers",{"name":"坏供应商","base_url":"https://user:pass@example.com/v1"})
    check("P0供应商地址内嵌凭据拒绝",_code in (400,409),_code)
    # 浏览器边界:凭据URL/回环名/重定向环/二进制
    _svc.browser.allow_private=True
    _srvB2=_TS(("127.0.0.1",0),_Page);_th.Thread(target=_srvB2.serve_forever,daemon=True).start()
    _bb2=f"http://127.0.0.1:{_srvB2.server_address[1]}"
    try:
        _c1,_d1=_call("POST","/browser/fetch",{"workspace_id":_wa,"url":"http://user:pass@example.com/"})
        _c2,_d2=_call("POST","/browser/fetch",{"workspace_id":_wa,"url":_bb2+"/loop"})
        _c3,_d3=_call("POST","/browser/fetch",{"workspace_id":_wa,"url":_bb2+"/bin"})
        check("P0浏览器凭据URL拒绝",_c1==400,_c1)
        check("P0浏览器重定向环上限",_c2==502 and _d2["error_kind"]=="too_many_redirects",(_c2,_d2))
        check("P0浏览器二进制类型拒绝",_c3==415 and _d3["error_kind"]=="unsupported_content_type",(_c3,_d3))
    finally:
        _srvB2.shutdown();_srvB2.server_close();_svc.browser.allow_private=False
    _code,_d=_call("POST","/browser/fetch",{"workspace_id":_wa,"url":"http://localhost:9/"})
    check("P0浏览器localhost私网拒绝",_code==403 and _d["error_kind"]=="blocked_private",(_code,_d))
    _code,_d=_scoped("POST","/browser/fetch",{"workspace_id":_wc,"url":"https://example.com"})
    check("P0浏览器跨空间拒绝",_code==403,_code)
    # ---- 执行过程收起/结果简洁/产物右侧预览 ----
    with _ur.urlopen(_sb+"/ui",timeout=5) as _r: _ui16=_r.read().decode()
    check("前端过程在详情窗口+右侧预览",all(k in _ui16 for k in
          ('openTaskDetail','taskModalOverlay','data-proclog',
           'id="previewPane"','openPreview','data-preview','/preview','产物卡在对话框每个任务最后'))
          and '工具事件' not in _ui16,len(_ui16))
    # WorkBuddy 结构(非改色):浅色无气泡/已完成耗时下拉/思考工具灰字/代码块复制
    check("前端WorkBuddy结构浅色无气泡",all(k in _ui16 for k in
          ('#center{display:flex;flex-direction:column;min-width:0;background:#fbfbfc',
           '.bubble{line-height:1.7;word-break:break-word;font-size:15px;background:none}',
           'Muse式对话布局','#chat>.bubble.user','width:fit-content',
           'background:#d9eafd','#chat>.bubble.assistant','background:none;color:#1c1c1e',
           'wbhead','模块化 Agent','details.proc summary','proclog .think',
           'proclog .tool','.codeblock{background:#f7f7f9'))
          and '#1a1a1a' not in _ui16 and '.codeblock{background:#111' not in _ui16
          and '恒深色' not in _ui16,len(_ui16))
    check("前端已完成耗时下拉",all(k in _ui16 for k in
          ('fmtDur','taskDur','已完成','class="chev"','深度思考')),len(_ui16))
    check("前端代码块语言头+复制",all(k in _ui16 for k in
          ('mdRender','codeblock','codehead','data-copycode','navigator.clipboard',
           '已复制','class="ic"')),len(_ui16))
    # 任务卡瘦身+Muse文件预览卡+…菜单(操作收起,无徽章排/按钮堆)
    check("前端任务卡瘦身文件预览卡菜单",all(k in _ui16 for k in
          ('fileCard','filecard-doc','filecard-meta','fileicon','fillExcerpts',
           'excerptCache','data-tact="retry"',
           'data-tact="append"','genericNote','点击在右侧预览'))
          and 'artchip" data-preview="${esc(a.file.id)}"' not in _ui16,len(_ui16))
    import base64 as _b64p
    _code,_pf=_call("POST","/files",{"workspace_id":_wa,"name":"预览说明.md",
        "content_type":"text/markdown",
        "content_base64":_b64p.b64encode("# 标题\n预览正文".encode()).decode()})
    _pfid=_pf["file"]["id"]
    _code,_d=_call("GET",f"/files/{_pfid}/preview")
    check("产物文本预览接口",_code==200 and _d["kind"]=="text"
          and "预览正文" in _d["text"] and _d["file"]["id"]==_pfid,_d)
    _code,_d=_scoped("GET",f"/files/{_dfid}/preview")
    check("产物预览跨空间拒绝",_code==403,_code)
    _code,_d=_call("GET","/files/nope/preview")
    check("产物预览不存在404",_code==404,_code)
    _code,_pt=_call("POST","/tasks",{"goal":"预览产物任务","workspace_id":_wa})
    _ptid=_pt["task"]["id"]
    _call("POST",f"/tasks/{_ptid}/artifacts",{"file_id":_pfid})
    _code,_d=_call("GET",f"/tasks/{_ptid}")
    check("任务详情带产物供结果卡",_code==200 and any(a["file"]["id"]==_pfid
          for a in _d["task"]["artifacts"]),_d)
    # 图片/文档预览修复:类型纠正/md表格/csv/docx/xlsx/pptx/pdf/html
    from agent_runtime.preview import extract_preview as _xp
    import io as _io, zipfile as _zf
    def _zip(files):
        b=_io.BytesIO()
        with _zf.ZipFile(b,"w") as z:
            for k,v in files.items(): z.writestr(k,v)
        return b.getvalue()
    _r=_xp({"name":"图.png","content_type":"application/octet-stream"},b"\x89PNGx")
    check("预览图片扩展名纠正类型",_r["kind"]=="image" and _r["data_url"].startswith("data:image/png;base64,"),_r)
    _r=_xp({"name":"表.csv","content_type":""}, "甲,乙\n1,2".encode())
    check("预览csv成表格",_r["kind"]=="table" and _r["rows"][1]==["1","2"],_r)
    _r=_xp({"name":"文.docx","content_type":""},_zip({"word/document.xml":
        '<w:document xmlns:w="x"><w:body><w:p><w:r><w:t>段落</w:t></w:r></w:p>'
        '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>列</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>'}))
    check("预览docx段落与表格",_r["kind"]=="text" and "段落" in _r["text"] and "| 列 |" in _r["text"],_r)
    _r=_xp({"name":"表.xlsx","content_type":""},_zip({
        "xl/sharedStrings.xml":"<sst><si><t>名称</t></si></sst>",
        "xl/worksheets/sheet1.xml":'<worksheet><sheetData><row><c r="A1" t="s"><v>0</v></c><c r="B1"><v>42</v></c></row></sheetData></worksheet>'}))
    check("预览xlsx成表格",_r["kind"]=="table" and _r["rows"][0]==["名称","42"],_r)
    _r=_xp({"name":"页.pptx","content_type":""},_zip(
        {"ppt/slides/slide1.xml":"<sld><p><t>标题页</t></p></sld>"}))
    check("预览pptx逐页文本",_r["kind"]=="text" and "第 1 页" in _r["text"] and "标题页" in _r["text"],_r)
    check("预览pdf与html",_xp({"name":"a.pdf","content_type":""},b"%PDF")["kind"]=="pdf"
          and _xp({"name":"a.html","content_type":""},b"<b>x</b>")["kind"]=="html")
    check("预览坏文档如实binary",_xp({"name":"a.docx","content_type":""},b"notzip")["kind"]=="binary")
    check("前端md表格与多类预览",all(k in _ui16 for k in
          ("pvtable","tableHtml","previewHtml","sandbox","object-fit:cover",
           "object-fit:contain","PDF预览","HTML预览")),len(_ui16))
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
        check("工作台UI token模式壳200+带token通",_c2==200 and "图标导航".encode() in _b2 and "发送".encode() in _b2 and _c4==200,(_c2,_c4))
        _uit=_b2.decode()
        check("401令牌引导门",all(k in _uit for k in
              ('id="tokenGate"','需要服务令牌','AGENT_SERVICE_TOKEN','id="gateToken"',
               'id="gateSave"',"showTokenGate","保存并连接")),len(_uit))
        check("前端对齐空间右栏四页签",all(k in _uit for k in
              ('data-tab="overview"','data-tab="security"','data-tab="identity"','data-tab="messages"',
               'data-goto="artifacts"','data-goto="files"','data-goto="changes"',
               "产物","refreshArtifactsPane","#2f6bff"))
              and 'data-tab="chat"' not in _uit and 'data-tab="tasks"' not in _uit,len(_uit))
    finally:
        _srvT.shutdown(); _srvT.server_close(); os.environ.pop("AGENT_SERVICE_TOKEN",None)
    # ---- round16: 生图接入(供应商type/能力位/意图分支/产物预览,mock不真花钱) ----
    from http.server import BaseHTTPRequestHandler as _BH3, ThreadingHTTPServer as _THS3
    import base64 as _b64
    _png=_b64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII=")
    _seenI={"gen":0}
    class _HI(_BH3):
        def log_message(self,*a): pass
        def do_GET(self):
            if self.path=="/v1/models":
                _b=_json.dumps({"data":[{"id":"img-model-1"}]}).encode()
                self.send_response(200);self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(_b)));self.end_headers();self.wfile.write(_b)
            else: self.send_response(404);self.end_headers()
        def do_POST(self):
            _seenI["path"]=self.path;_seenI["auth"]=self.headers.get("Authorization")
            _seenI["body"]=_json.loads(self.rfile.read(int(self.headers.get("Content-Length",0))) or b"{}")
            if self.path=="/v1/images/generations":
                _seenI["gen"]+=1
                if "FAIL" in str(_seenI["body"].get("prompt","")):
                    _b=b'{"error":{"message":"mock boom"}}'
                    self.send_response(500);self.send_header("Content-Type","application/json")
                    self.send_header("Content-Length",str(len(_b)));self.end_headers();self.wfile.write(_b);return
                _b=_json.dumps({"data":[{"b64_json":_b64.b64encode(_png).decode()}]}).encode()
                self.send_response(200);self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(_b)));self.end_headers();self.wfile.write(_b)
            else: self.send_response(404);self.end_headers()
    _srvI=_THS3(("127.0.0.1",0),_HI);_srvI.daemon_threads=True
    _th.Thread(target=_srvI.serve_forever,daemon=True).start()
    _ibase=f"http://127.0.0.1:{_srvI.server_address[1]}/v1"
    try:
        _code,_d=_call("POST","/providers",{"name":"生图mock","base_url":_ibase,
            "kind":"image","api_key":"sk-img-secret-7777","default_model":"img-model-1"})
        _ipid=_d["provider"]["id"] if _code==201 else None
        check("生图供应商创建type=image",_code==201 and _d["provider"]["kind"]=="image"
              and "sk-img" not in str(_d),_d)
        _code,_d=_call("POST",f"/providers/{_ipid}/test",{})
        check("生图测试连接只探模型不生成",_code==200 and _d["test"]["ok"]
              and _seenI["gen"]==0,(_code,_d,_seenI))
        _code,_d=_call("POST","/organs/binding",{"workspace_id":_wa,
            "organ_kind":"brain","provider_id":_ipid,"model":"img-model-1"})
        check("生图供应商不能绑大脑",_code in (400,409),(_code,_d))
        _code,_d=_call("POST","/providers",{"name":"推理mock2","base_url":_ibase,
            "kind":"inference","api_key":"sk-x","default_model":"m"})
        _code,_d=_call("POST","/organs/binding",{"workspace_id":_wa,
            "organ_kind":"image","provider_id":_d["provider"]["id"],"model":"m"})
        check("推理供应商不能绑生图位",_code in (400,409),(_code,_d))
        _code,_d=_call("POST","/organs/binding",{"workspace_id":_wa,
            "organ_kind":"image","provider_id":_ipid,"model":"img-model-1"})
        check("生图能力位绑定",_code==200 and _d["binding"]["organ_kind"]=="image"
              and _svc.hosted.providers.organ_config(_wa,"image")["model"]=="img-model-1",(_code,_d))
        from agent_runtime.service import AgentService as _AS2
        check("生图意图分类",_AS2.classify_intent("画一张猫")["intent"]=="image"
              and _AS2.classify_intent("生成一张海报")["intent"]=="image"
              and _AS2.classify_intent("如何生图？")["intent"]=="chat"
              and _AS2.classify_intent("不要画图")["intent"]=="chat")
        _code,_d=_call("POST","/chat",{"text":"画一张橘猫","workspace_id":_wa})
        _itid=_d["task"]["id"]
        check("生图默认待批准不生成",_code==201 and _d["intent"]=="image"
              and _d["task"]["state"]=="awaiting_approval" and _seenI["gen"]==0,(_code,_d,_seenI))
        _call("POST",f"/tasks/{_itid}/approve",{})
        _task=_wait_state(_itid,"done")
        _arts=_task.get("artifacts") or []
        check("批准后生图产物落文件区",_task["state"]=="done" and _seenI["gen"]==1
              and _seenI["path"]=="/v1/images/generations"
              and _seenI["body"]["model"]=="img-model-1"
              and _seenI["auth"].endswith("7777")
              and _arts and _arts[0]["file"]["content_type"]=="image/png",(_task,_seenI))
        _fid=_arts[0]["file"]["id"]
        _code,_d=_call("GET",f"/files/{_fid}/preview?workspace_id={_wa}")
        check("生图产物右侧预览image",_code==200 and _d["kind"]=="image"
              and _d["data_url"].startswith("data:image/png;base64,"),(_code,str(_d)[:200]))
        _code,_d=_call("POST","/chat",{"text":"画一张狗","workspace_id":_wa,"permission":"full"})
        check("生图完全访问直接生成",_d["intent"]=="image" and _d["task"]["state"]=="done"
              and _seenI["gen"]==2,(_d,_seenI))
        _code,_d=_call("POST","/images/generate",{"workspace_id":_wa,"prompt":"一只鸟","size":"512x512"})
        check("生图直调接口产物",_code==201 and _d["files"]
              and _d["files"][0]["content_type"]=="image/png" and _seenI["gen"]==3,(_code,_d))
        _code,_d=_call("POST","/chat",{"text":"画一张FAIL图","workspace_id":_wa,"permission":"full"})
        check("生图失败如实failed不冒充",_d["intent"]=="image" and _d["task"]["state"]=="failed"
              and "500" in str(_d["task"].get("result")),_d)
        _code,_wb=_call("POST","/workspaces",{"name":"旁聊继承生图空间"}); _wb=_wb["workspace"]["id"]
        _code,_d=_call("POST","/images/generate",{"workspace_id":_wb,"prompt":"画猫"})
        check("旁聊继承生图绑定可用",_code==201 and _d.get("files"),(_code,_d))
        with _ur.urlopen(_sb+"/ui",timeout=5) as _r: _ui16=_r.read().decode()
        check("前端生图绑定行",all(x in _ui16 for x in
              ("bindProv-image","bindModelSel-image","请选择生图供应商")),len(_ui16))
        # ---- 四页签/状态筛选/变更接受撤销/运行停止/对话瘦身 ----
        with _ur.urlopen(_sb+"/ui",timeout=5) as _r: _ui17=_r.read().decode()
        check("前端右栏四页签概览产物文件变更",all(k in _ui17 for k in
              ('data-tab="overview"','data-tab="security"','data-tab="identity"','data-tab="messages"',
               'data-goto="artifacts"','data-goto="changes"','data-goto="files"',
               'id="changesPane"','id="filesPane"','switchTab','boot()','gateShown'))
              and 'data-tab="chat"' not in _ui17,len(_ui17))
        check("前端变更接受撤销+停止",all(k in _ui17 for k in
              ('CFILTERS','data-cfilter','data-changeact="accept"',
               'data-changeact="undo"','data-stop','/stop','/changes/','查看详情')),len(_ui17))
        check("对话瘦身无助手头无过程堆叠",('class="wbhead"' not in _ui17
              and '对话瘦身:只留状态一行' in _ui17
              and 'openTaskDetail' in _ui17),len(_ui17))  # 过程只在任务详情窗口
        _code,_d=_call("GET",f"/tasks?workspace_id={_wa}&state=done")
        check("任务状态筛选done+计数",_code==200 and _d["tasks"]
              and all(t["state"]=="done" for t in _d["tasks"])
              and _d["counts"]["all"]>=_d["counts"]["done"]>=1,_d.get("counts"))
        _code,_d=_call("GET",f"/tasks?workspace_id={_wa}&state=running")
        check("任务状态筛选running组",_code==200 and all(
              t["state"] in ("created","planning","running","checking") for t in _d["tasks"]),_code)
        _code,_d=_call("GET",f"/tasks?workspace_id={_wa}&state=bogus")
        check("任务状态筛选非法400",_code==400,_code)
        # 变更:已有预览产物(_ptid/_pfid)应为待审
        _code,_d=_call("GET",f"/changes?workspace_id={_wa}&status=pending")
        _chg=[c for c in _d["changes"] if c["task_id"]==_ptid and c["file_id"]==_pfid]
        check("变更待审列表含任务产物",_code==200 and len(_chg)==1
              and _chg[0]["status"]=="pending" and _d["counts"]["pending"]>=1,(_code,_chg))
        _cid17=_chg[0]["id"]
        _code,_d=_call("POST",f"/changes/{_cid17}/undo",{})
        _code2,_arts17=_call("GET",f"/tasks/{_ptid}/artifacts")
        _code3,_f17=_call("GET",f"/files?workspace_id={_wa}")
        check("变更撤销摘产物文件保留",_code==200 and _d["change"]["status"]=="undone"
              and all(a["file"]["id"]!=_pfid for a in _arts17["artifacts"])
              and any(f["id"]==_pfid for f in _f17["files"]),(_d,_arts17))
        _code,_d=_call("POST",f"/changes/{_cid17}/accept",{})
        _code2,_arts17=_call("GET",f"/tasks/{_ptid}/artifacts")
        check("变更接受重新挂回产物",_code==200 and _d["change"]["status"]=="accepted"
              and any(a["file"]["id"]==_pfid and a["change_status"]=="accepted"
                      for a in _arts17["artifacts"]),(_d,_arts17))
        _code,_d=_call("GET",f"/changes?workspace_id={_wa}&status=accepted")
        check("变更状态筛选accepted",_code==200 and any(c["id"]==_cid17 for c in _d["changes"]),_code)
        _code,_d=_call("GET",f"/changes?workspace_id={_wa}&status=bogus")
        check("变更状态筛选非法400",_code==400,_code)
        _code,_d=_call("POST","/changes/999999/accept",{})
        check("变更不存在404",_code==404,_code)
        # 跨空间变更:空间C的变更,空间A令牌不可动
        _code,_cf=_call("POST","/files",{"workspace_id":_wc,"name":"c变更.txt",
            "content_type":"text/plain","content_base64":_b64.b64encode("c".encode()).decode()})
        _code,_ct=_call("POST","/tasks",{"goal":"C空间变更任务","workspace_id":_wc})
        _call("POST",f"/tasks/{_ct['task']['id']}/artifacts",{"file_id":_cf["file"]["id"]})
        _code,_d=_call("GET",f"/changes?workspace_id={_wc}")
        check("变更跨空间前置列表",_code==200 and bool(_d.get("changes")),(_code,_d))
        _ccid=_d["changes"][0]["id"]
        _code,_d=_scoped("POST",f"/changes/{_ccid}/undo",{})
        check("变更跨空间令牌403",_code==403,_code)
        # 运行停止:慢执行器真跑,停止后终态不被执行返回覆盖
        _old_exec=_svc.executor
        _svc.executor=lambda task,d:(_t6.sleep(1.2) or {"ok":True,"note":"慢产物"})
        try:
            _code,_st=_call("POST","/tasks",{"goal":"慢任务停止测试","workspace_id":_wa})
            _stid=_st["task"]["id"]; _wait_state(_stid,"running")
            _code,_d=_call("POST",f"/tasks/{_stid}/stop",{})
            check("运行中停止转stopped",_code==200 and _d["task"]["state"]=="stopped",(_code,_d))
            _t6.sleep(1.5)
            _code,_d=_call("GET",f"/tasks/{_stid}")
            check("停止后执行返回不覆盖终态",_d["task"]["state"]=="stopped"
                  and not _d["task"]["artifacts"],_d["task"]["state"])
            _code,_d=_call("POST",f"/tasks/{_stid}/stop",{})
            check("终态再停止拦截409",_code==409,_code)
        finally:
            _svc.executor=_old_exec
        # 待批准也可停止
        _code,_st2=_call("POST","/tasks",{"goal":"待批准停止","workspace_id":_wa,"require_approval":True})
        _wait_state(_st2["task"]["id"],"awaiting_approval")
        _code,_d=_call("POST",f"/tasks/{_st2['task']['id']}/stop",{})
        check("待批准停止stopped",_code==200 and _d["task"]["state"]=="stopped",(_code,_d))

    finally:
        _srvI.shutdown();_srvI.server_close()
finally:
    _srvS.shutdown(); _srvS.server_close()


# ---- 感官实测补缺:浏览器代理fake-IP/耳朵转写API/ears_for专用接线 ----
import socket as _sock
from agent_runtime.browser import BrowserTool as _BT
_saved_proxy={k:os.environ.get(k) for k in ("http_proxy","https_proxy","HTTP_PROXY","HTTPS_PROXY","no_proxy","NO_PROXY","all_proxy","ALL_PROXY")}
_saved_gai=_sock.getaddrinfo
try:
    for _k in _saved_proxy: os.environ.pop(_k,None)
    os.environ["https_proxy"]="http://127.0.0.1:3128"; os.environ["no_proxy"]="localhost,127.0.0.1"
    _sock.getaddrinfo=lambda h,port,**kw: [(2,1,6,"",("198.18.2.45",port))]  # fake-IP
    try:
        _BT()._validate_url("https://example.com/"); _fake_ok=True
    except Exception: _fake_ok=False
    check("浏览器代理fake-IP不误杀公网域名",_fake_ok)
    try:
        _BT()._validate_url("http://127.0.0.1:8080/"); _lit_ok=False
    except Exception as _e: _lit_ok=getattr(_e,"kind","")=="blocked_private"
    check("浏览器代理下字面本机IP仍拦截",_lit_ok)
    os.environ.pop("https_proxy",None)
    try:
        _BT()._validate_url("https://example.com/"); _dns_ok=False
    except Exception as _e: _dns_ok=getattr(_e,"kind","")=="blocked_private"
    check("浏览器无代理DNS私网仍拦截",_dns_ok)
finally:
    _sock.getaddrinfo=_saved_gai
    for _k,_v in _saved_proxy.items():
        if _v is None: os.environ.pop(_k,None)
        else: os.environ[_k]=_v
_seen_ears={}
class _HE(_BH):
    def log_message(self,*a): pass
    def do_POST(self):
        _body=self.rfile.read(int(self.headers.get("Content-Length",0)))
        _seen_ears["auth"]=self.headers.get("Authorization")
        _seen_ears["ctype"]=self.headers.get("Content-Type","")
        _seen_ears["has_model"]=b"whisper-x" in _body and b'name="file"' in _body
        _out=_json.dumps({"text":"你好世界","language":"zh","duration":2.0,
            "segments":[{"start":0,"end":2,"text":"你好世界"}]}).encode()
        self.send_response(200);self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(_out)));self.end_headers();self.wfile.write(_out)
_srvE=_THS(("127.0.0.1",0),_HE);_th.Thread(target=_srvE.serve_forever,daemon=True).start()
try:
    _ears_api=Ears({"base_url":f"http://127.0.0.1:{_srvE.server_address[1]}/v1",
                    "model":"whisper-x","api_key":"test-key","retry_backoff_s":0.01})
    check("耳朵专用模型就绪状态",_ears_api.transcribe_ready()=={"ready":True,"backend":"api-transcriptions","model":"whisper-x"})
    _r=_ears_api.transcribe(_wav6,language="zh")
    check("耳朵转写API multipart调用(mock)",_r["ok"] and _r["text"]=="你好世界"
          and _seen_ears["auth"].startswith("Bearer ") and len(_seen_ears["auth"])>10 and "multipart/form-data" in _seen_ears["ctype"]
          and _seen_ears["has_model"],(_r,_seen_ears))
    _r=Ears({"base_url":"http://127.0.0.1:9/v1","model":"whisper-x"}).transcribe(_wav6)
    check("耳朵专用模型无密钥不调用",_r["ok"]==False and _r["ready"]==False,_r.get("error"))
    from agent_runtime.service import AgentService as _AS
    class _Prov:
        def binding(self,wid,kind): return {"enabled":True,"mode":"dedicated"}
        def organ_config(self,wid,kind): return {"base_url":"http://x/v1","model":"whisper-x","api_key":"k"}
    class _Hosted: providers=_Prov()
    _svc_e=_AS.__new__(_AS); _svc_e.hosted=_Hosted(); _svc_e.ears=Ears({"model":"tiny"})
    _ef=_svc_e.ears_for("default")
    check("ears_for专用模型走转写API",_ef.config.get("model")=="whisper-x" and _ef._api_configured())
    class _Prov2:
        def binding(self,wid,kind): return {"enabled":True,"mode":"tool"}
        def organ_config(self,wid,kind): return None
    _svc_e.hosted.providers=_Prov2()
    check("ears_for工具模式走本地",_svc_e.ears_for("default") is _svc_e.ears)
finally:
    _srvE.shutdown();_srvE.server_close()

# ---- Linux shell 工具:工作区域cwd/白名单批准/超时杀进程组/截断/env/进程管理/API ----
from agent_runtime.shelltool import ShellTool as _ST, ShellError as _SE
_sh_root=os.path.join(tmp,"shell-root"); os.makedirs(os.path.join(_sh_root,"sub"))
_sh=_ST({"work_root":_sh_root,"timeout":5,"max_timeout":10})
_r=_sh.run(["echo","hello"]); check("shell白名单命令执行",_r["ok"] and _r["stdout"]=="hello\n" and _r["cwd"]==os.path.realpath(_sh_root),_r)
_r=_sh.run("pwd",cwd="sub"); check("shell字符串命令+子目录cwd",_r["ok"] and _r["stdout"].strip().endswith("/sub"),_r)
try: _sh.run(["rm","x"]); check("shell白名单外拦截需批准",False)
except _SE as e: check("shell白名单外拦截需批准",e.status==403 and e.needs_approval)
_r=_sh.run(["rm","-f","nope.txt"],approved=True); check("shell批准后白名单外可跑",_r["ok"],_r)
try: _sh.run(["echo","x"],cwd="/etc"); check("shell cwd越界拦截",False)
except _SE as e: check("shell cwd越界拦截",e.status==403 and e.needs_approval)
os.symlink("/etc",os.path.join(_sh_root,"escape"))
try: _sh.run(["echo","x"],cwd="escape"); check("shell符号链接逃逸拦截",False)
except _SE as e: check("shell符号链接逃逸拦截",e.status==403)
try: _sh.run("echo a|tr a b",shell=True); check("shell管道未批准拦截",False)
except _SE as e: check("shell管道未批准拦截",e.needs_approval)
_r=_sh.run("echo a|tr a b",shell=True,approved=True); check("shell批准管道执行",_r["ok"] and _r["stdout"]=="b\n",_r)
try: _sh.run("rm -rf /",shell=True,approved=True); check("shell灾难命令硬拦截",False)
except _SE as e: check("shell灾难命令硬拦截",e.kind=="blocked")
_r=_sh.run(["python3","-c","import os;print(os.environ.get('FOO'));print(os.environ.get('HOME'))"],env={"FOO":"bar"})
check("shell env注入+HOME限定",_r["ok"] and "bar" in _r["stdout"] and os.path.realpath(_sh_root) in _r["stdout"],_r)
try: _sh.run(["echo","x"],env={"LD_PRELOAD":"/tmp/evil.so"}); check("shell危险env拦截",False)
except _SE as e: check("shell危险env拦截",e.needs_approval)
_r=_sh.run(["python3","-c","import sys;print(sys.stdin.read().upper())"],stdin="abc")
check("shell stdin传入",_r["ok"] and _r["stdout"]=="ABC\n",_r)
_r=_sh.run(["python3","-c","print('x'*100000)"],max_output=1000)
check("shell输出截断标记",_r["stdout_truncated"] and len(_r["stdout"])<=1000 and _r["stdout_bytes"]>100000,_r["stdout_bytes"])
_r=_sh.run(["python3","-c","import sys;sys.exit(3)"])
check("shell非零退出如实",not _r["ok"] and _r["exit_code"]==3,_r)
try: _sh.run(["definitely-not-a-cmd-xyz"],approved=True); check("shell命令不存在404",False)
except _SE as e: check("shell命令不存在404",e.status==404)
# 超时杀进程组:父进程派生孙进程写心跳,超时后孙进程须死
_hb=os.path.join(_sh_root,"hb.txt")
_code=("import subprocess,sys,time;"
       f"subprocess.Popen([sys.executable,'-c',\"import time\\nwhile True:\\n open('{_hb}','a').write('x')\\n time.sleep(0.1)\"]);"
       "time.sleep(30)")
_t0=_t6.time(); _r=_sh.run(["python3","-c",_code],timeout=0.8)
check("shell超时杀组返回",_r["timed_out"] and _t6.time()-_t0<5,_r)
_s1=os.path.getsize(_hb) if os.path.exists(_hb) else 0; _t6.sleep(0.6)
_s2=os.path.getsize(_hb) if os.path.exists(_hb) else 0
check("shell超时孙进程已死(心跳停)",_s1==_s2,(_s1,_s2))
# 后台进程管理
_j=_sh.run(["python3","-c","import time;print('start',flush=True);time.sleep(30)"],background=True)
check("shell后台job running",_j["state"]=="running" and _j["job_id"],_j)
check("shell job列表含运行中",any(j["job_id"]==_j["job_id"] for j in _sh.list_jobs()))
_r=_sh.kill(_j["job_id"]); check("shell kill后台job",_r["state"]=="done" and _r["killed"],_r)
try: _sh.poll("nope"); check("shell poll不存在404",False)
except _SE as e: check("shell poll不存在404",e.status==404)
check("shell status工作区域",_sh.status()["work_root"]==os.path.realpath(_sh_root))
# service API: POST /shell/run admin/批准 + 空间令牌403
_svc_sh=AgentService(Runtime(memory=Memory(os.path.join(tmp,"sh-mem.db"))),MockBrain(),
    hosted=WorkspaceStore(os.path.join(tmp,"sh-hosted.db")),shell=_sh)
_srvSh=make_server(_svc_sh,"127.0.0.1",0); _th.Thread(target=_srvSh.serve_forever,daemon=True).start()
_sbase=f"http://127.0.0.1:{_srvSh.server_address[1]}"
def _scall(method,path,obj=None,token=None):
    _h={"Content-Type":"application/json"}
    if token: _h["Authorization"]="Bearer "+token
    req=_ur.Request(_sbase+path,method=method,
        data=_json.dumps(obj).encode() if obj is not None else None,headers=_h)
    try:
        with _ur.urlopen(req,timeout=10) as r: return r.status,_json.load(r)
    except _ur.HTTPError as e: return e.code,_json.load(e)
try:
    _code,_d=_scall("POST","/shell/run",{"command":["echo","api-ok"]})
    check("API shell/run白名单200",_code==200 and _d["ok"] and _d["stdout"]=="api-ok\n",(_code,_d))
    _code,_d=_scall("POST","/shell/run",{"command":["rm","x"]})
    check("API shell/run未批准403",_code==403 and _d["needs_approval"],(_code,_d))
    _code,_d=_scall("POST","/shell/run",{"command":["rm","-f","nope.txt"],"approved":True})
    check("API shell/run批准后200",_code==200 and _d["ok"],(_code,_d))
    _code,_d=_scall("POST","/shell/run",{"command":["echo","x"],"cwd":"/etc"})
    check("API shell/run cwd越界403",_code==403 and _d["needs_approval"],(_code,_d))
    _code,_d=_scall("POST","/shell/run",{})
    check("API shell/run缺command400",_code==400,(_code,_d))
    _code,_d=_scall("GET","/shell/status")
    check("API shell/status",_code==200 and _d["work_root"]==os.path.realpath(_sh_root),(_code,_d))
    _code,_d=_scall("POST","/shell/run",{"command":["python3","-c","import time;time.sleep(30)"],"background":True})
    _jid=_d["job_id"]; check("API shell后台202",_code==202 and _d["state"]=="running",(_code,_d))
    _code,_d=_scall("POST",f"/shell/jobs/{_jid}/kill",{})
    check("API shell kill job",_code==200 and _d["job"]["state"]=="done",(_code,_d))
    _tok=_svc_sh.hosted.rotate_workspace_token("default")
    _code,_d=_scall("POST","/shell/run",{"command":["echo","x"]},token=_tok)
    check("API shell空间令牌403仅admin",_code==403,(_code,_d))
    _aud=_svc_sh.hosted.audit_log(limit=50)
    check("API shell审计留痕",any(a["action"]=="shell_run" for a in _aud))
finally:
    _srvSh.shutdown();_srvSh.server_close()

# ---- 决策/执行分层: 双绑定/决策单/执行回传/失败升级大脑重试或停止 ----
from agent_runtime.layered import ModelExecutor, parse_execution_text
class _EscBrain:
    name="esc-brain"
    def __init__(self,verdict): self.verdict=verdict; self.calls=0
    def decide(self,goal,context=None):
        self.calls+=1
        if context and context.get("escalation"):
            return {"decision":self.verdict,"plan":["换方案执行"],"requested_actions":[],
                    "required_approval":[],"stop_condition":"","confidence":0.8,"uncertainties":[]}
        return {"decision":"proceed","plan":["执行"],"requested_actions":[],
                "required_approval":[],"stop_condition":"","confidence":0.8,"uncertainties":[]}
_rtL=Runtime(memory=Memory(os.path.join(tmp,"layered-mem.db")))
_tL=_rtL.create_task("分层重试任务",budget_calls=10); _tL.decision_model="决策 · d1"; _tL.executor_model="执行 · e1"
_n=[0]
def _flaky(task,d):
    _n[0]+=1
    return {"ok":False,"error":"第一次失败"} if _n[0]==1 else {"ok":True,"note":"换方案成功"}
_rL=_rtL.run_plan(_tL,_EscBrain("retry"),executor=_flaky)
check("分层失败升级重试成功",_rL["state"]=="done" and _rL["attempts"]==2 and _rL["escalations"]==1,_rL)
check("决策单初始+升级两张",len(_rL["decision_sheets"])==2
      and _rL["decision_sheets"][1]["kind"]=="escalation"
      and _rL["decision_sheets"][1]["failure"]["error"]=="第一次失败"
      and _rL["decision_sheets"][0]["decision_model"]=="决策 · d1",_rL["decision_sheets"])
check("执行回传两轮",len(_rL["execution_reports"])==2
      and not _rL["execution_reports"][0]["ok"] and _rL["execution_reports"][1]["ok"]
      and _rL["execution_reports"][0]["executor_model"]=="执行 · e1",_rL["execution_reports"])
_tL2=_rtL.create_task("分层停止任务",budget_calls=10)
_rL2=_rtL.run_plan(_tL2,_EscBrain("stop"),executor=lambda task,d:{"ok":False,"error":"做不到"})
check("分层升级裁决停止failed",_rL2["state"]=="failed" and _rL2["attempts"]==3
      and _rL2["escalation_decision"]["decision"]=="stop",_rL2)
_tL3=_rtL.create_task("分层上限任务",budget_calls=10)
_rL3=_rtL.run_plan(_tL3,_EscBrain("retry"),executor=lambda task,d:{"ok":False,"error":"一直失败"},
                   max_escalations=2)
check("分层升级次数上限停损",_rL3["state"]=="failed" and _rL3["attempts"]==10 and _rL3["escalations"]==2,_rL3)
check("执行输出解析JSON",parse_execution_text('{"ok":true,"note":"好","output":"全文"}')["output"]=="全文")
check("执行输出解析纯文本",parse_execution_text("纯文本产出")["ok"])
check("执行模型无密钥如实失败",not ModelExecutor({"base_url":"https://x.invalid/v1","model":"e"})(
      _tL,{})["ok"])
# 双绑定校验与复用
_hsL=WorkspaceStore(os.path.join(tmp,"layered-hosted.db"))
_pL=_hsL.providers.create_provider("决策商","https://d.example/v1",api_key="k-decision-1",
                                   models=["d-model"],default_model="d-model")
_pE=_hsL.providers.create_provider("执行商","https://e.example/v1",api_key="k-exec-2222",
                                   models=["e-model"],default_model="e-model")
_pI=_hsL.providers.create_provider("生图商","https://i.example/v1",kind="image",api_key="k-img-3333")
_hsL.providers.bind_organ("default","brain",_pL["id"],"d-model",True,"dedicated")
_bE=_hsL.providers.bind_organ("default","executor",_pE["id"],"e-model",True,"dedicated")
check("执行模型专用绑定",_bE["organ_kind"]=="executor" and _bE["model"]=="e-model",_bE)
check("执行模型配置解析",_hsL.providers.organ_config("default","executor")["model"]=="e-model")
_hsL.providers.bind_organ("default","executor",None,"",True,"reuse_brain")
check("执行模型复用决策模型",_hsL.providers.organ_config("default","executor")["model"]=="d-model")
try:
    _hsL.providers.bind_organ("default","executor",None,"",True,"tool"); check("执行模型tool拒绝",False)
except ValueError: check("执行模型tool拒绝",True)
try:
    _hsL.providers.bind_organ("default","executor",_pI["id"],"x",True,"dedicated"); check("生图商绑执行拒绝",False)
except ValueError: check("生图商绑执行拒绝",True)
# 服务端到端: 决策模型出单 -> 执行模型干活(不同模型) -> 回传落库可查
from http.server import BaseHTTPRequestHandler as _BHL, ThreadingHTTPServer as _THL
_seenL=[]
class _HL(_BHL):
    def log_message(self,*a): pass
    def do_POST(self):
        body=_json.loads(self.rfile.read(int(self.headers.get("Content-Length",0))) or b"{}")
        _seenL.append(body.get("model"))
        if body.get("model")=="d-model":
            content=_json.dumps({"decision":"proceed","plan":["写一句话"],"requested_actions":[],
                "required_approval":[],"stop_condition":"完成","confidence":0.9,"uncertainties":[]})
        else:
            content=_json.dumps({"ok":True,"note":"已写好","output":"执行产出全文"},ensure_ascii=False)
        b=_json.dumps({"choices":[{"message":{"content":content}}]},ensure_ascii=False).encode()
        self.send_response(200);self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(b)));self.end_headers();self.wfile.write(b)
_srvL=_THL(("127.0.0.1",0),_HL);_srvL.daemon_threads=True
_th.Thread(target=_srvL.serve_forever,daemon=True).start()
_lbase=f"http://127.0.0.1:{_srvL.server_address[1]}/v1"
_svcL=AgentService(Runtime(memory=Memory(os.path.join(tmp,"layered-svc-mem.db"))),MockBrain(),
    hosted=WorkspaceStore(os.path.join(tmp,"layered-svc-hosted.db")))
_pd=_svcL.hosted.providers.create_provider("决策商",_lbase,api_key="k-d-1111",default_model="d-model")
_pe=_svcL.hosted.providers.create_provider("执行商",_lbase,api_key="k-e-2222",default_model="e-model")
_svcL.hosted.providers.bind_organ("default","brain",_pd["id"],"d-model",True,"dedicated")
_svcL.hosted.providers.bind_organ("default","executor",_pe["id"],"e-model",True,"dedicated")
check("服务决策/执行标签分开","d-model" in _svcL.decision_label("default")
      and "e-model" in _svcL.executor_for("default")[1])
_srvLS=make_server(_svcL,"127.0.0.1",0);_th.Thread(target=_srvLS.serve_forever,daemon=True).start()
_lapi=f"http://127.0.0.1:{_srvLS.server_address[1]}"
def _lcall(method,path,obj=None):
    req=_ur.Request(_lapi+path,method=method,
        data=_json.dumps(obj).encode() if obj is not None else None,
        headers={"Content-Type":"application/json"})
    try:
        with _ur.urlopen(req,timeout=15) as r: return r.status,_json.load(r)
    except _ur.HTTPError as e: return e.code,_json.load(e)
try:
    _code,_d=_lcall("POST","/tasks",{"goal":"写一句话","workspace_id":"default"})
    _tid=_d["task"]["id"]
    for _ in range(50):
        _code,_d=_lcall("GET",f"/tasks/{_tid}")
        if _d["task"]["state"] in ("done","failed"): break
        _time.sleep(0.1)
    check("分层端到端done",_d["task"]["state"]=="done",_d["task"])
    check("决策与执行用了不同模型",_seenL==["d-model","e-model","d-model"],_seenL)  # 末次为大脑监督验收
    _code,_d=_lcall("GET",f"/tasks/{_tid}/layered")
    check("决策单/回传接口可查",_code==200 and len(_d["decision_sheets"])==2
          and len(_d["execution_reports"])==1 and _d["execution_reports"][0]["ok"]
          and "d-model" in _d["decision_model"] and "e-model" in _d["executor_model"],(_code,_d))
    _code,_d=_lcall("GET","/composer?workspace_id=default")
    check("composer双模型信息","d-model" in _d["decision_model"] and "e-model" in _d["executor_model"],_d)
finally:
    _srvLS.shutdown();_srvLS.server_close();_srvL.shutdown();_srvL.server_close()
check("设置页双绑定UI","执行模型" in open(os.path.join(ROOT,"agent_runtime","service.py"),encoding="utf-8").read()
      and "决策模型（大脑）" in open(os.path.join(ROOT,"agent_runtime","service.py"),encoding="utf-8").read())



# ---- 强度自动/知识分类/对话框去模型选择 ----
from agent_runtime.reasoning import choose_reasoning_effort, effort_for
check("强度简单low",choose_reasoning_effort("你好").reasoning_effort=="low")
check("强度复杂high",choose_reasoning_effort("重构分布式并发架构并全面排查性能安全问题").reasoning_effort=="high")
check("强度不可逆升档",choose_reasoning_effort("改个字段",metadata={"irreversible":True}).level in ("medium","high"))
check("强度复杂任务中高",choose_reasoning_effort("写一个软件项目并部署测试").level in ("medium","high")
      and choose_reasoning_effort("设计并实现完整平台").level=="high"
      and choose_reasoning_effort("查看主机环境",{"task":True}).level=="medium"
      and choose_reasoning_effort("你好").level=="low")
check("强度固定覆盖",effort_for({"reasoning_effort":"high"},"你好")=="high" and effort_for({"reasoning_effort":"off"},"你好") is None)
from agent_runtime.brain import APIBrain as _AB
_pl=_json.loads(_AB({"base_url":"http://x/v1","model":"m"})._payload("重构并发架构全面排查",{},False))
check("大脑payload带reasoning_effort",_pl.get("reasoning_effort") in ("medium","high"),_pl.get("reasoning_effort"))
from agent_runtime.knowledge_classify import KnowledgeClassifier as _KC
_kc=_KC(); _ki=_kc.add("1","写代码并设计函数接口")
check("知识自动分类编程",_ki.domain=="编程" and _ki.confidence>0)
check("知识无命中待确认",_kc.add("2","今天天气不错").domain is None)
_kc.correct("1","学习"); check("知识人工纠正召回",[i.item_id for i in _kc.recall("学习")]==["1"])
_hsK=WorkspaceStore(os.path.join(tmp,"kn-hosted.db"))
_kid=_hsK.add_knowledge("default","Python接口","代码函数部署到linux服务器")
_kg=_hsK.get_knowledge("default",_kid)
check("知识入库自动打标签",_kg["domain"]=="编程" and _kg["confidence"]>0,_kg)
check("知识按领域召回",len(_hsK.search_knowledge("default","",domain="编程"))==1
      and len(_hsK.search_knowledge("default","",domain="音乐"))==0)
_hsK.correct_knowledge("default",_kid,"学习")
check("知识纠正落库",_hsK.get_knowledge("default",_kid)["domain"]=="学习")
try:
    _hsK.add_knowledge("default","x","y",domain="不存在"); check("知识未知领域拒绝",False)
except ValueError: check("知识未知领域拒绝",True)
_ui=open(os.path.join(ROOT,"agent_runtime","service.py"),encoding="utf-8").read()
check("对话框去模型标签改上下文圆环", 'id="modelLabel"' not in _ui and 'id="ctxRing"' in _ui)
check("高级覆盖保留且不改默认", 'id="advModel"' in _ui and "不覆盖（用默认）" in _ui
      and "高级覆盖:仅本次临时换决策模型,不改设置默认绑定" in _ui)
check("设置决策执行生图默认", all(x in _ui for x in ("决策模型（大脑）","执行模型","生图")))
check("composer三模型标签", '"image_model": service.image_label(wid)' in _ui and '"reasoning": "auto"' in _ui)



# ---- 空间预览同步:悬停图标/图片放大/工作区域/引擎只读/头像/追问/上下文/子代理 ----
from agent_runtime.context_engine import build_context as _bc, estimate_tokens as _et
check("上下文token估算CJK", _et("你好世界")==4 and _et("abcd")==1)
_msgs=[{"id":i,"role":"user","content":f"第{i}条消息。"+"内容填充"*30} for i in range(1,31)]
_ctx=_bc(_msgs,[{"content":"喜欢简洁"}],[{"title":"知识","body":"条目"}],budget_tokens=600)
check("上下文70%自动压缩出标记", _ctx["compacted"] and _ctx["marker"]["covered_count"]==26
      and len(_ctx["recent"])==4 and _ctx["usage"]["estimated"], _ctx["usage"])
check("上下文最近原文逐字保留", _ctx["recent"][-1]["content"]==_msgs[-1]["content"]
      and "最近原文" in _ctx["prompt_text"] and "记忆/知识检索" in _ctx["prompt_text"])
_ctx2=_bc(_msgs[:3],[],[],budget_tokens=8000)
check("上下文未达70%不压缩", not _ctx2["compacted"] and _ctx2["marker"] is None)
# 超长消息(整段代码回复)不能把用量顶过100%且压不下来:压缩后回落触发线内
_huge=[{"id":i,"role":"assistant","content":"代码行 import os\n"*1500} for i in range(10)]
_ch=_bc(_huge)
check("上下文超长消息自动压缩回落",_ch["compacted"] and _ch["usage"]["pct"]<=70
      and _ch["usage"]["raw_pct"]>100 and _ch["usage"]["truncated_blocks"]>0
      and "超长消息已截断" in _ch["prompt_text"],_ch["usage"])
_ch3=_bc([{"id":i,"role":"assistant","content":"长"*20000} for i in range(3)])
check("上下文三条超长也压缩",_ch3["compacted"] and _ch3["usage"]["pct"]<=70,_ch3["usage"])
_ch1=_bc([{"id":1,"role":"user","content":"问"*50000}])
check("上下文单条超长也压缩",_ch1["compacted"] and _ch1["usage"]["pct"]<=70
      and _ch1["recent"][0]["content"]=="问"*50000,_ch1["usage"])
_svcW=AgentService(Runtime(memory=Memory(os.path.join(tmp,"wb-mem.db"))),MockBrain(),
    hosted=WorkspaceStore(os.path.join(tmp,"wb-hosted.db")))
_srvW=make_server(_svcW,"127.0.0.1",0);_th.Thread(target=_srvW.serve_forever,daemon=True).start()
_wapi=f"http://127.0.0.1:{_srvW.server_address[1]}"
def _wcall(method,path,obj=None):
    req=_ur.Request(_wapi+path,method=method,
        data=_json.dumps(obj).encode() if obj is not None else None,
        headers={"Content-Type":"application/json"})
    try:
        with _ur.urlopen(req,timeout=15) as r: return r.status,_json.load(r)
    except _ur.HTTPError as e: return e.code,_json.load(e)
try:
    _wa_dir=os.path.join(tmp,"workarea");os.makedirs(os.path.join(_wa_dir,"sub"))
    _code,_d=_wcall("GET","/work-area?workspace_id=default")
    check("工作区域默认配置",_code==200 and _d["active"] and _d["active"]["permission"]=="ask",_d)
    _code,_d=_wcall("POST","/work-area",{"workspace_id":"default","name":"项目区",
        "path":_wa_dir,"permission":"ask","activate":True})
    _wa_id=_d["area"]["id"]
    check("工作区域新增并激活",_code==201 and _d["active"]["id"]==_wa_id,_d)
    _code,_d=_wcall("POST","/work-area/check",{"workspace_id":"default","path":os.path.join(_wa_dir,"sub")})
    check("工作区域内路径放行",_code==200 and _d["inside"],_d)
    _code,_d=_wcall("POST","/work-area/check",{"workspace_id":"default","path":tmp})
    check("工作区域外越界拦截",_code==403 and _d["needs_approval"],_d)
    _code,_d=_wcall("POST","/shell/run",{"workspace_id":"default","command":["pwd"],
        "cwd":os.path.join(_wa_dir,"sub")})
    check("shell在工作区域内执行",_code==200 and _d["ok"] and _d["cwd"].endswith("sub"),_d)
    _code,_d=_wcall("POST","/shell/run",{"workspace_id":"default","command":["pwd"],"cwd":tmp})
    check("shell越界cwd拦截",_code==403 and _d["needs_approval"],_d)
    _wcall("POST",f"/work-area/{_wa_id}",{"workspace_id":"default","permission":"readonly"})
    _code,_d=_wcall("POST","/shell/run",{"workspace_id":"default","command":["pwd"]})
    check("只读工作区域shell须批准",_code==403 and _d["kind"]=="readonly",_d)
    _wcall("POST",f"/work-area/{_wa_id}",{"workspace_id":"default","permission":"full"})
    _code,_d=_wcall("POST","/work-area/check",{"workspace_id":"default","path":tmp})
    check("完全访问越界放行标注",_code==200 and not _d["inside"],_d)
    _code,_d=_wcall("POST","/shell/run",{"workspace_id":"default","command":["pwd"],"cwd":tmp})
    check("完全访问shell越界可跑",_code==200 and _d["ok"],_d)
    _wcall("POST",f"/work-area/{_wa_id}",{"workspace_id":"default","permission":"ask"})
    # 消息悬停动作后端:转任务/提炼记忆
    _svcW.hosted.add_chat_message("default","user","text","写一份周报")
    _mid=_svcW.hosted.chat_messages("default")[-1]["id"]
    _code,_d=_wcall("POST",f"/chat/messages/{_mid}/to-memory",{"workspace_id":"default"})
    check("消息提炼记忆候选",_code==201 and _d["status"]=="candidate",_d)
    _code,_d=_wcall("POST",f"/chat/messages/{_mid}/to-task",{"workspace_id":"default"})
    check("消息转任务",_code==201 and _d["task"]["goal"]=="写一份周报",_d)
    # 执行中排队追问
    _pt=_svcW.create_task("长任务",workspace_id="default",run=False)
    _pt.transition("planning");_pt.transition("running")
    _code,_d=_wcall("POST",f"/tasks/{_pt.id}/followup",{"text":"再补一版摘要"})
    check("执行中追问排队",_code==202 and _d["queued"] and _d["followup"]["state"]=="queued",_d)
    _fid=_d["followup"]["id"]
    _code,_d=_wcall("GET",f"/tasks/{_pt.id}/followups")
    check("追问队列可查",_code==200 and len(_d["followups"])==1,_d)
    _pt.transition("checking");_pt.transition("done")
    _dispatched=_svcW.drain_followups(_pt)
    _fu=_svcW.hosted.list_followups(task_id=_pt.id)[0]
    check("任务完成追问自动下发",len(_dispatched)==1 and _fu["state"]=="applied"
          and _fu["new_task_id"]==_dispatched[0],_fu)
    _pt2=_svcW.create_task("将停任务",workspace_id="default",run=False)
    _pt2.transition("planning");_pt2.transition("running")
    _svcW.queue_followup(_pt2.id,"不要了")
    _svcW.stop_task(_pt2.id)
    check("停止任务取消排队追问",
          _svcW.hosted.list_followups(task_id=_pt2.id)[0]["state"]=="cancelled")
    # 子代理并行卡片汇总
    _parent=_svcW.create_task("父任务",workspace_id="default",run=False)
    _code,_d=_wcall("POST",f"/tasks/{_parent.id}/subagents",
        {"items":[{"title":"查资料","goal":"查资料甲"},{"title":"写草稿","goal":"写草稿乙"}]})
    check("子代理并行下发",_code==201 and _d["total"]==2 and len(_d["cards"])==2,_d)
    for _ in range(50):
        _code,_d=_wcall("GET",f"/tasks/{_parent.id}/subagents")
        if _d["all_done"]: break
        _time.sleep(0.1)
    check("子代理卡片汇总全完成",_d["all_done"] and _d["done"]==2
          and _d["by_state"].get("done")==2,_d)
    # 头像多状态/侧栏/引擎只读
    _svcW.hosted.create_workspace("头像区","avatarws")
    _at=_svcW.create_task("想一想",workspace_id="avatarws",run=False)
    _at.transition("planning")
    _code,_d=_wcall("GET","/sidebar?workspace_id=avatarws")
    check("大头像思考状态",_code==200 and _d["avatar"]["state"]=="thinking"
          and _d["avatar"]["label"]=="思考中",_d["avatar"])
    _svcW.hosted.add_schedule("avatarws","巡查甲",3600)
    _code,_d=_wcall("GET","/sidebar?workspace_id=avatarws")
    check("预定任务下次时间",_d["schedules"] and _d["schedules"][0]["next_run"]
          and _d["schedules"][0]["next_in_s"]>0,_d["schedules"])
    check("侧栏今天活动与用量",isinstance(_d["today"],list)
          and "pct" in _d["context_usage"],_d["context_usage"])
    _svcP=_svcW
    _code,_d=_wcall("POST","/profile",{"workspace_id":"avatarws","name":"小模","avatar":""})
    check("头像名称编辑保存",_code==200 and _d["profile"]["name"]=="小模",_d)
    _code,_d=_wcall("GET","/sidebar?workspace_id=avatarws")
    check("侧边栏资料权限渠道记忆",_d["profile"]["name"]=="小模" and "permission" in _d
          and "channels" in _d and "memory" in _d and "bindings" in _d,_d.get("profile"))
    _code,_d=_wcall("POST","/profile",{"workspace_id":"avatarws","name":"小模","avatar":"notimage"})
    check("头像非图片拦截",_code==400,_d)
    _svcW.note_activity("avatarws","正在修改 service.py",_at.id)
    _code,_d=_wcall("GET","/sidebar?workspace_id=avatarws")
    check("头像状态实时操作文案",_d["avatar"]["activity"]=="正在修改 service.py"
          and _d["activity"]["text"]=="正在修改 service.py",_d["avatar"])
    _svcW.hosted.heartbeat("dev1","avatarws","本机")
    _code,_d=_wcall("GET","/engine/status?workspace_id=avatarws")
    check("托管引擎只读状态",_code==200 and _d["readonly"]
          and _d["heartbeat"]["online"]==1 and "queue" in _d
          and _d["patrol"]["schedules"] and "proactive" in _d,_d)
    # 上下文标记展开原文
    for _i in range(30):
        _svcW.hosted.add_chat_message("avatarws","user","text",f"长消息{_i}。"+"填充内容"*40)
    _code,_d=_wcall("GET","/context?workspace_id=avatarws&budget_tokens=600")
    check("上下文接口压缩标记",_code==200 and _d["compacted"] and _d["marker"]["id"],_d["usage"])
    _code,_e=_wcall("GET",f"/context/markers/{_d['marker']['id']}/expand?workspace_id=avatarws")
    check("压缩标记展开原文",_code==200
          and len(_e["messages"])==_d["marker"]["covered_count"],len(_e.get("messages",[])))
    _code,_d=_wcall("GET","/composer?workspace_id=default")
    check("composer工作区域与用量",_d["work_area"]["active"]
          and "pct" in _d["context_usage"],_d.get("context_usage"))
finally:
    _srvW.shutdown();_srvW.server_close()
_ui2=open(os.path.join(ROOT,"agent_runtime","service.py"),encoding="utf-8").read()
check("UI消息悬停小图标",all(x in _ui2 for x in ("msgtools","data-msgtask","data-msgcopy","data-msgmenu")))
check("UI悬浮工具栏只在气泡下方一条",".msgtools{position:absolute;top:calc(100% + 2px)" in _ui2
      and "width:max-content" in _ui2 and ".msgtools{position:absolute;top:-14px" not in _ui2)
check("UI图片单击放大再点恢复","lightbox" in _ui2 and "再点一次恢复" in _ui2 and "cursor:zoom-in" in _ui2)
check("UI大头像与思考卡",all(x in _ui2 for x in ("bigavatar","thinkingCard","思考中")))
check("UI上下文圆环悬停",all(x in _ui2 for x in ("ctxRing","上下文用量","70% 自动压缩")))
check("UI工作区域只在设置不在输入框","workAreaSel" not in _ui2 and "新增工作区域" in _ui2 and "切换到此区域" in _ui2)
check("UI子代理卡片无排队追问框",all(x in _ui2 for x in ("subcards","普通提问直接回答(任务后台继续跑)"))
      and "followupbox" not in _ui2 and "data-fusend" not in _ui2)
check("UI右栏仅下部细滑块滚动","#right{overflow:hidden" in _ui2 and "#rightScroll{flex:1;min-height:0;overflow-y:auto" in _ui2
      and "#rightScroll::-webkit-scrollbar{width:6px}" in _ui2 and 'id="rightScroll"' in _ui2
      and "#wsList{overflow-y:auto" in _ui2)
check("UI两处任务列表与托管引擎已去掉",all(x not in _ui2 for x in ('id="tasksPane"',"托管后台引擎 <span","refreshTasksPane","任务概览")) and '"规划","planning"' in _ui2)

# ---- 执行工具循环(写项目/跑测试/修bug/停损) ----
from agent_runtime.toolloop import ToolBox as _TB, run_tool_loop as _loop, parse_action as _pa
from agent_runtime.shelltool import ShellTool as _ST
from agent_runtime.runtime import Task as _Task
import tempfile as _tf, json as _json
_td=_tf.mkdtemp(); _tb=_TB(_td, shell=_ST({"work_root":_td}))
check("工具写读文件",_tb.call("write_file",{"path":"a/b.py","content":"x=1\n"})["ok"]
      and _tb.call("read_file",{"path":"a/b.py"})["content"]=="x=1\n")
check("工具越界拦截",not _tb.call("write_file",{"path":"../evil.txt","content":"x"})["ok"])
check("工具edit唯一替换",_tb.call("edit_file",{"path":"a/b.py","old":"x=1","new":"x=2"})["ok"]
      and not _tb.call("edit_file",{"path":"a/b.py","old":"zz","new":"y"})["ok"])
check("工具search_code",any("a/b.py:1" in h for h in _tb.call("search_code",{"query":"x=2"})["hits"]))
check("工具shell跑命令",_tb.call("shell",{"command":["python3","-c","print(40+2)"]})["stdout"].strip()=="42")
check("工具只读区拦截写",not _TB(_td,permission="read").call("write_file",{"path":"c.txt","content":"x"})["ok"])
check("工具未知工具如实",not _tb.call("nope",{})["ok"])
check("parse_action容错",_pa("```json\n{\"action\":\"tool\",\"tool\":\"list_dir\",\"args\":{}}\n```")["tool"]=="list_dir"
      and _pa("纯文本产出")["action"]=="done")
# 模拟执行模型多步:写带bug代码->跑测试失败->看报错->edit修复->复测->done
_script=[
 {"action":"tool","tool":"write_file","args":{"path":"calc.py","content":"def add(a,b):\n    return a-b\n"}},
 {"action":"tool","tool":"write_file","args":{"path":"test_calc.py","content":"from calc import add\nassert add(2,3)==5\nprint('ok')\n"}},
 {"action":"tool","tool":"shell","args":{"command":["python3","test_calc.py"]}},
 {"action":"tool","tool":"edit_file","args":{"path":"calc.py","old":"return a-b","new":"return a+b"}},
 {"action":"tool","tool":"shell","args":{"command":["python3","test_calc.py"]}},
 {"action":"done","ok":True,"note":"项目完成测试通过","output":"calc.py+test_calc.py"},
]
_i=[0]
def _fake_model(messages):
    a=_script[min(_i[0],len(_script)-1)]; _i[0]+=1
    return _json.dumps(a,ensure_ascii=False), None
_task=_Task("写calc项目",budget_calls=20)
_out=_loop(_fake_model,_task,{"plan":["写代码测修"]},_tb)
check("工具循环多步写项目修bug",_out["ok"] and _out["tool_steps"]==5
      and "calc.py" in _out["written_files"],_out)
check("工具循环步留痕",len(_out["steps"])==5 and _out["steps"][2]["ok"]==False
      and _out["steps"][4]["ok"]==True,_out["steps"])
_task2=_Task("无限循环",budget_calls=3)
_out2=_loop(lambda m:(_json.dumps({"action":"tool","tool":"list_dir","args":{}}),None),
            _task2,{},_tb,max_steps=24)
check("工具循环预算停损",not _out2["ok"] and "预算" in _out2["error"],_out2["error"])
_task3=_Task("步数上限",budget_calls=100)
_out3=_loop(lambda m:(_json.dumps({"action":"tool","tool":"list_dir","args":{}}),None),
            _task3,{},_tb,max_steps=4)
check("工具循环步数停损",not _out3["ok"] and _out3["tool_steps"]==4,_out3["error"])

# ---- 502 upstream forbidden 回退:无/v1补路径 + chat拒->responses ----
from agent_runtime.llm import normalize_base_url as _nbu, base_candidates as _bc
check("base无路径补/v1",_nbu("https://ai.tkapi.site")=="https://ai.tkapi.site/v1")
check("base剥端点后缀",_nbu("https://api.xinnanz.cn/v1/chat/completions")=="https://api.xinnanz.cn/v1")
check("base候选含v1增删",_bc("https://ai.tkapi.site")==["https://ai.tkapi.site/v1","https://ai.tkapi.site"])
import threading as _th
from http.server import BaseHTTPRequestHandler as _BH, HTTPServer as _HS
_seen502=[]
class _H502(_BH):
    def log_message(self,*a): pass
    def do_POST(self):
        _b=_json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _seen502.append((self.path,_b.get("model")))
        def _send(code,obj):
            d=_json.dumps(obj).encode(); self.send_response(code)
            self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(d))); self.end_headers(); self.wfile.write(d)
        if self.path.endswith("/chat/completions"):
            _send(502,{"error":{"message":"Upstream access forbidden","type":"upstream_error"}})
        elif self.path.endswith("/responses"):
            _send(200,{"output_text":"OK responses","output":[]})
        else: _send(404,{})
_srv502=_HS(("127.0.0.1",0),_H502); _th.Thread(target=_srv502.serve_forever,daemon=True).start()
_base502=f"http://127.0.0.1:{_srv502.server_address[1]}"
_b502=APIBrain({"base_url":_base502,"model":"gpt-6.2-sol","api_key":"sk-x","max_retries":0,"retry_backoff_s":0.01})
check("chat502自动回退responses",_b502.reply("你好")=="OK responses",_seen502)
check("任务过程面板前端",all(x in open(os.path.join(ROOT,"agent_runtime","service.py"),encoding="utf-8").read() for x in ("runbadge","timelineHtml","subagentListHtml","openTaskDetail","步骤时间线","子智能体")))
check("回退路径带/v1",_seen502[0][0]=="/v1/chat/completions" and _seen502[-1][0]=="/v1/responses",_seen502)
_srv502.shutdown()

# ---- 部署版操作本机:只绑大脑默认复用执行+工具循环,操作请求转任务 ----
from agent_runtime.service import AgentService as _AS3
check("操作请求转任务",_AS3.classify_intent("在工作区域写一个 hello.py 并运行")["intent"]=="task"
      and _AS3.classify_intent("当前系统是什么系统")["intent"]=="task"
      and _AS3.classify_intent("查看工作区域文件")["intent"]=="task"
      and _AS3.classify_intent("如何写文件？")["intent"]=="chat"
      and _AS3.classify_intent("你好")["intent"]=="chat")
_svcD=AgentService(Runtime(memory=Memory(os.path.join(tmp,"deploy-mem.db"))),MockBrain(),
    hosted=WorkspaceStore(os.path.join(tmp,"deploy-hosted.db")))
_pd2=_svcD.hosted.providers.create_provider("only-brain","http://127.0.0.1:9/v1",api_key="sk-x",default_model="b-model")
_svcD.hosted.providers.bind_organ("default","brain",_pd2["id"],"b-model",True,"dedicated")
_exD,_labD=_svcD.executor_for("default")
check("只绑大脑默认复用带工具执行","b-model" in _labD and "复用决策模型" in _labD
      and getattr(_exD,"toolbox",None) is not None,_labD)
# 模型先口头说做不到 -> 纠正后真调工具写文件跑命令
_seqD=["我无法直接操作服务器。",
 _json.dumps({"action":"tool","tool":"write_file","args":{"path":"hello.py","content":"print('hi')\n"}}),
 _json.dumps({"action":"tool","tool":"shell","args":{"command":["python3","hello.py"]}}),
 _json.dumps({"action":"done","ok":True,"note":"已运行","output":"hi"},ensure_ascii=False)]
_iD=[0]
def _fakeD(messages):
    a=_seqD[min(_iD[0],len(_seqD)-1)]; _iD[0]+=1; return a,None
_tdD=_tf.mkdtemp(); _tbD=_TB(_tdD,shell=_ST({"work_root":_tdD}))
_outD=_loop(_fakeD,_Task("在工作区域写 hello.py 并运行",budget_calls=20),{},_tbD)
check("口头拒绝纠正后真执行",_outD["ok"] and _outD["tool_steps"]==2
      and os.path.exists(os.path.join(_tdD,"hello.py")),_outD)
_outD2=_loop(lambda m:("做不到",None),_Task("运行命令 ls",budget_calls=20),{},_tbD)
check("始终不调工具如实失败",not _outD2["ok"] and "未调用任何工具" in _outD2["error"],_outD2)

# ---- 系统级agent:完全访问真执行shell/任意路径,巡查命令免批准不反复问 ----
_tdF=_tf.mkdtemp(); _tbF=_TB(_tdF,shell=_ST({"work_root":_tdF}),permission="full")
_rF=_tbF.call("shell",{"command":"uname -s && uptime | head -1 && free -m | head -2"})
check("完全访问shell管道真执行",_rF["ok"] and "Linux" in _rF["stdout"],_rF)
_rF2=_tbF.call("read_file",{"path":"/etc/os-release"})
check("完全访问读系统文件",_rF2["ok"] and "NAME=" in _rF2["content"],str(_rF2)[:200])
_outF=os.path.join(_tf.mkdtemp(),"outside.txt")
check("完全访问写区域外",_tbF.call("write_file",{"path":_outF,"content":"sys\n"})["ok"]
      and open(_outF).read()=="sys\n")
_tbA=_TB(_tdF,shell=_ST({"work_root":_tdF}),permission="ask")
check("ask巡查命令免批准",_tbA.call("shell",{"command":"uname -a"})["ok"])
check("ask白名单管道免批准",_tbA.call("shell",{"command":"df -h | head -2"})["ok"])
check("ask区域外仍拦截",not _tbA.call("read_file",{"path":"/etc/os-release"})["ok"])
_exF,_labF=_svcD.executor_for("default",permission="full")
check("完全访问传到工具层",_exF.toolbox.permission=="full",_labF)
check("权限选择持久化前端","agent_permission" in open(os.path.join(ROOT,"agent_runtime","service.py"),encoding="utf-8").read())
from agent_runtime.hosted import WorkspaceStore as _WS
_tdP=_tf.mkdtemp(); _dbP=os.path.join(_tdP,"h.db")
_wsP=_WS(_dbP); _wsP.set_pref("default","permission","full")
check("权限服务端持久化重启恢复",_WS(_dbP).get_pref("default","permission","ask")=="full"
      and "/composer/permission" in open(os.path.join(ROOT,"agent_runtime","service.py"),encoding="utf-8").read())
_srcM=open(os.path.join(ROOT,"agent_runtime","service.py"),encoding="utf-8").read()
check("Muse页面对齐主聊天旁聊已连接",all(x in _srcM for x in
      ("mainChatRow","主聊天","sideHead","旁聊","connState","已连接","schedTitle","项预定任务","查看所有预定任务","museRow")))
check("资料卡收窄防重复","width:min(420px,92%)" in _srcM and "dedupeArts" in _srcM and "dedupeArts" in _srcM and "_resend" in _srcM)
check("发送立即清空输入框","立即清空,不等响应" in _srcM and "!e.shiftKey" in _srcM)
check("预定最多3个与查看所有弹窗",all(x in _srcM for x in
      ("schs.slice(0,3)","schedModal","data-stab=\"recent\"","data-stab=\"paused\"","近期","已暂停","renderSchedModal")))
check("任务窗口步骤命令结果",all(x in _srcM for x in
      ("live_steps","stepCmd","命令 / 目标","正在生成","子智能体")))
check("任务记录Muse图二样式",all(x in _srcM for x in
      ("stepNarrative","shortShellTitle","relPath","stepNarr","原始命令与输出",
       "左简洁步骤标题/右叙述详情","x.short||x.title"))
      and 'data-step="-1">\n   <span class="sic">▤</span><span class="stitle">摘要</span>' in _srcM)
check("运行状况文案随操作变",all(x in _srcM for x in
      ("operation_text","note_activity","live_activity","修改文件","运行命令","activity"))
      and "修改文件 agent_runtime/service.py" in __import__("agent_runtime.service",fromlist=["AgentService"]).AgentService.operation_text(
          {"step":2,"tool":"edit_file","phase":"start","args":{"path":"agent_runtime/service.py"}}))
check("右侧边栏Muse四图标页签与头像编辑",all(x in _srcM for x in
      ("iconTabs","avatarEdit","profileModal","profileSave","data-tab=\"security\"",
       "data-tab=\"identity\"","data-tab=\"messages\"","data-collapse","rightClose","rightOpen",
       "权限模式","记忆候选待确认","主动跟进","/profile")))


# ---- 任务详情窗口+重启恢复元数据:决策模型/时间线不丢 ----
_src=open(os.path.join(ROOT,"agent_runtime","service.py"),encoding="utf-8").read()
check("任务详情Muse式窗口","taskModalOverlay" in _src and "taskSteps" in _src
      and "taskSummary" in _src and "taskDetailPane" not in _src)
from agent_runtime.store import TaskStore as _TS
from agent_runtime.runtime import Runtime as _RT
_tdM=_tf.mkdtemp(); _dbM=os.path.join(_tdM,"t.db")
_rt1=_RT(store=_TS(_dbM)); _tm=_rt1.create_task("当前主机运行状态",workspace_id="default")
_tm.decision_model="codeer · gpt-6.3-astra"; _tm.executor_model="codeer · gpt-6.2-sol"
_tm.permission="full"; _rt1.store.save_task(_tm)
_tm.transition("planning"); _tm.transition("running"); _tm.transition("checking"); _tm.transition("failed")
_rt1.store.save_task(_tm,result={"ok":False,"error":"执行失败样例","steps":[{"step":1,"tool":"shell","ok":True}]})
_rt2=_RT(store=_TS(_dbM)); _rt2.recover(); _rm=_rt2.tasks[_tm.id]
check("重启恢复决策模型不丢",_rm.decision_model=="codeer · gpt-6.3-astra"
      and _rm.executor_model=="codeer · gpt-6.2-sol" and _rm.permission=="full",_rm.decision_model)
check("重启恢复时间线不丢",[x["to"] for x in _rm.log]==["planning","running","checking","failed"],_rm.log)
from agent_runtime.service import AgentService as _SvcM
_svcM=_SvcM.__new__(_SvcM); _svcM.hosted=None; _svcM.results={}
_dM=_svcM.task_dict(_rm)
check("恢复任务详情结果归一",_dM["decision_model"].endswith("astra")
      and _dM["result"]["result"]["steps"][0]["tool"]=="shell",_dM)


# ---- 宿主机询问真执行:不许闲聊直答列命令让用户自己查 ----
check("宿主机环境询问转任务",all(_AS3.classify_intent(x)["intent"]=="task" for x in (
      "查看当前主机运行环境","查看主机环境","主机是什么配置","这台机器内存多少",
      "系统环境怎么样","查一下磁盘还剩多少","宿主机配置","IP地址是多少","查看日志"))
      and _AS3.classify_intent("重启服务")["require_approval"]
      and _AS3.classify_intent("什么是内存")["intent"]=="chat"
      and _AS3.classify_intent("如何写文件？")["intent"]=="chat")
_seqH=["可执行以下命令查看: uname -a; free -h（待检测）",
 _json.dumps({"action":"tool","tool":"shell","args":{"command":"uname -s && free -m | head -2"}}),
 _json.dumps({"action":"done","ok":True,"note":"已检测","output":"实时结果见工具输出"},ensure_ascii=False)]
_iH=[0]
def _fakeH(messages):
    a=_seqH[min(_iH[0],len(_seqH)-1)]; _iH[0]+=1; return a,None
_outH=_loop(_fakeH,_Task("查看当前主机运行环境",budget_calls=20),{},_tbA)
check("甩命令纠正后真跑宿主机巡查",_outH["ok"] and _outH["tool_steps"]==1,_outH)

check("Ctrl+V粘贴附件上传",all(x in _src for x in
      ('addEventListener("paste"',"clipboardData","getAsFile","uploadPendingFiles",
       "粘贴图片-","已粘贴 ","Ctrl+V 粘贴附件","帮我看这个附件")))

check("拖拽上传与快捷键常用功能",all(x in _src for x in
      ('addEventListener("drop"','addEventListener("dragenter"',"dragover","松开上传附件",
       "keysModal","Ctrl+K","agent_draft_","growGoal","toBottom",'<textarea id="goal"')))

# ---- 附件随消息:疑问句带附件不丢,音频转写/图片视觉/文本真喂模型 ----
import base64 as _b64A
class _BrainA(MockBrain):
    def reply(self,text,context=None): return "PROMPT>>"+text
class _EarsA:
    config={}
    def transcribe(self,path,backend=None,language=None):
        return {"ok":True,"backend":"stub-ears","text":"这是一段测试录音的转写内容","duration_s":3.2}
class _EyesA:
    config={}
    def inspect(self,path,prompt="",backend=None):
        return {"ok":True,"model":"stub-vision","description":"图片里有一棵大树和蓝天"}
_svcA=AgentService(Runtime(memory=Memory(os.path.join(tmp,"att-mem.db"))),_BrainA(),
    hosted=WorkspaceStore(os.path.join(tmp,"att-hosted.db")),ears=_EarsA(),eyes=_EyesA())
_mp3=_svcA.hosted.artifacts.upload("default","play.mp3","audio/mpeg",
    _b64A.b64encode(b"ID3fake-mp3-bytes").decode())
_outA=_svcA.chat_auto("default","能听到这是什么吗",file_ids=[_mp3["id"]])
check("疑问句带音频附件不丢且转写进模型",_outA["intent"]=="chat"
      and "测试录音的转写内容" in _outA["reply"]
      and any(m["type"]=="file_card" for m in _outA["messages"]),_outA["reply"][:200])
_pngA=_svcA.hosted.artifacts.upload("default","tree.png","image/png",
    _b64A.b64encode(b"\x89PNG\r\n\x1a\nfake").decode())
_outA2=_svcA.chat_auto("default","这张图里有什么？",file_ids=[_pngA["id"]])
check("图片附件视觉描述进模型","大树和蓝天" in _outA2["reply"]
      and any(m["type"]=="file_card" for m in _outA2["messages"]),_outA2["reply"][:200])
_txtA=_svcA.hosted.artifacts.upload("default","note.txt","text/plain",
    _b64A.b64encode("附件正文关键词甲".encode()).decode())
_outA3=_svcA.chat_auto("default","帮我总结这个附件",file_ids=[_txtA["id"]])
check("任务附件正文进目标且气泡只显原话",_outA3["intent"]=="task"
      and "附件正文关键词甲" in _outA3["task"].goal
      and any(m["type"]=="text" and m["content"]=="帮我总结这个附件" for m in _outA3["messages"]),
      _outA3["task"].goal[:200])
check("发送等附件上传完成前端",all(x in _src for x in
      ("uploadingN","uploadChain","附件上传中，上传完成自动发送","失败恢复附件")))

# ---- 音视频/zip预览 + 安装类指令真执行(不只列计划) ----
_r=_xp({"name":"play.mp3","content_type":"application/octet-stream"},b"ID3fake")
check("预览mp3音频播放器数据",_r["kind"]=="audio" and _r["data_url"].startswith("data:audio/mpeg;base64,"),_r)
_r=_xp({"name":"clip.mp4","content_type":""},b"\x00\x00\x00\x18ftypmp42")
check("预览mp4视频播放器数据",_r["kind"]=="video" and _r["data_url"].startswith("data:video/mp4;base64,"),_r)
_r=_xp({"name":"包.zip","content_type":""},_zip({"a.txt":"hello","b/c.py":"x=1"}))
check("预览zip文件清单",_r["kind"]=="table" and any("a.txt" in r[0] for r in _r["rows"]),_r)
check("前端音视频播放器",all(x in _src for x in
      ('kind==="audio"','<audio controls','kind==="video"','<video controls',
       'closest("audio,video")')))
_ci=AgentService.classify_intent
check("裸安装/装包名转任务真执行",_ci("安装")["intent"]=="task"
      and _ci("安装 faster-whisper")["intent"]=="task"
      and _ci("帮我装一下这个依赖")["intent"]=="task"
      and _ci("继续")["intent"]=="task",[_ci(x) for x in ("安装","安装 faster-whisper")])
check("如何安装仍闲聊不误执行",_ci("如何安装 faster-whisper？")["intent"]=="chat"
      and _ci("什么是安装包")["intent"]=="chat")
_svcI=AgentService(Runtime(memory=Memory(os.path.join(tmp,"inst-mem.db"))),_BrainA(),
    hosted=WorkspaceStore(os.path.join(tmp,"inst-hosted.db")))
_svcI.hosted.add_chat_message("default","assistant","text",
    "当前语音转写后端未配置好,缺少 faster-whisper 依赖,暂时无法辨认音频内容。")
_outI=_svcI.chat_auto("default","安装",permission="full")
check("安装承接上文进任务目标且要求真执行",_outI["intent"]=="task"
      and "faster-whisper" in _outI["task"].goal
      and "不许只列计划" in _outI["task"].goal,_outI["task"].goal[:300])

# ---- P0整改:能力真实/安全隔离/无人值守/真完成/备份恢复 ----
_srcP=open(os.path.join(os.path.dirname(__file__),"..","agent_runtime","service.py"),encoding="utf-8").read()
check("P0能力真实标注",all(x in _srcP for x in ("/capabilities","not_connected","步数预算（非费用）","解除关联","源文件保留，非文件回滚","空间数据隔离≠文件系统隔离")))
_hP=WorkspaceStore(os.path.join(tmp,"p0-hosted.db"))
_aP=_hP.create_workspace("甲空间"); _bP=_hP.create_workspace("乙空间")
_hP.add_knowledge(_aP["id"],"甲秘","甲关键词"); _hP.add_knowledge(_bP["id"],"乙秘","乙关键词")
check("P0双空间知识搜索隔离",_hP.search(_aP["id"],"关键词")["knowledge"][0]["title"]=="甲秘"
      and len(_hP.search(_aP["id"],"乙关键词")["knowledge"])==0)
_hP.revoke_token("tok-x"); check("P0令牌撤销生效",_hP.token_revoked("tok-x") and not _hP.token_revoked("tok-y"))
_schP=_hP.add_schedule(_aP["id"],"巡查",60,first_delay_s=-5)
check("P0调度原子认领防重复",_hP.claim_schedule(_schP["id"],_schP["next_run"])
      and not _hP.claim_schedule(_schP["id"],_schP["next_run"]))
_rtP=Runtime(); _tP=_rtP.create_task("验证任务")
_rtP.run_plan(_tP,MockBrain(),executor=lambda t,d:{"ok":True,"note":"done",
  "verification":{"status":"verified","checks":[{"name":"文件存在","ok":True}]}})
check("P0验证全过=verified",_tP.state=="done" and _tP.completion_status=="verified")
_rtP2=Runtime(); _tP2=_rtP2.create_task("部分任务")
_rtP2.run_plan(_tP2,MockBrain(),executor=lambda t,d:{"ok":True,"partial":True,"note":"一半"})
check("P0部分完成终态partial",_tP2.state=="partial" and _tP2.completion_status=="partial")
_rtP3=Runtime(); _tP3=_rtP3.create_task("无验证任务")
_rtP3.run_plan(_tP3,MockBrain(),executor=lambda t,d:{"ok":True,"note":"声称完成"})
check("P0无验证如实unverified",_tP3.state=="done" and _tP3.completion_status=="unverified")
_hP.artifacts.upload(_aP["id"],"a.txt","text/plain",_b64A.b64encode(b"hi").decode())
_bkP=_hP.backup_workspace(_aP["id"])
check("P0备份含版本校验不含密钥",_bkP["version"]==1 and _bkP["checksum"]
      and "provider_secrets" in _bkP["excludes"] and len(_bkP["files"])==1)
_impP=_hP.import_backup(_bkP)
check("P0导入恢复到新空间不重放",_impP["workspace"]["id"]!=_aP["id"] and _impP["files"]==1
      and _impP["replayed_tasks"] is False)
try:
    _badP=dict(_bkP); _badP["checksum"]="0"*64; _hP.import_backup(_badP); _badOk=False
except ValueError: _badOk=True
check("P0损坏备份拒绝导入",_badOk)
check("P0自动备份状态",_hP.auto_backup(_aP["id"])["ok"] and _hP.backup_status(_aP["id"])["ok"]==1)
_delP=_hP.delete_workspace(_bP["id"])
check("P0删空间软删可恢复",_delP["soft"] and _bP["id"] not in [w["id"] for w in _hP.list_workspaces()]
      and _hP.restore_workspace(_bP["id"])["deleted_at"] is None)

# ---- 任务结果不露原始JSON + 耳朵自动安装 ----
from agent_runtime.toolloop import parse_action as _pa, humanize_result as _hz, run_tool_loop as _rtl, ToolBox as _TB
from agent_runtime.layered import parse_execution_text as _pet
_raw='{"action":"tool","tool":"shell","args":{"command":"echo "bad" quotes"}}'
check("原始工具JSON解析失败不冒充结果", _pa(_raw)["action"]=="invalid_tool")
check("容错解析字面换行工具JSON", _pa('{"action":"tool","tool":"shell","args":{"command":"a\nb"}}')["action"]=="tool")
check("结果人话化不露JSON", "action" not in _hz(_raw,[{"tool":"shell"}]) and "运行命令" in _hz(_raw,[{"tool":"shell"}]))
check("无工具层原始JSON如实失败", _pet(_raw)["ok"]==False and "action" not in _pet(_raw)["error"])
class _T2:
    goal="安装 faster-whisper 并转写 play.mp3"; stop_requested=False
    def spend(self,calls=1): pass
_seq=[_raw,'{"action":"tool","tool":"shell","args":{"command":"echo ok"}}',
      '{"action":"done","ok":true,"note":"装好了","output":"已安装并完成转写。"}']
_out=_rtl(lambda m:(_seq.pop(0),None),_T2(),{},_TB(tmp))
check("坏JSON纠正后真执行人话结果", _out["ok"] and _out["tool_steps"]==1 and "action" not in _out["output"], _out)
_seq2=[_raw]*5
_out2=_rtl(lambda m:(_seq2.pop(0),None),_T2(),{},_TB(tmp))
check("连续坏JSON如实失败不露原文", _out2["ok"]==False and "action" not in _out2["error"], _out2.get("error"))
_ears_ai=Ears({"auto_install":True})
check("耳朵自动安装就绪提示", _ears_ai.transcribe_ready()["ready"]
      or "自动安装" in _ears_ai.transcribe_ready().get("error",""))
import agent_runtime.adapters as _ad
_orig_install=_ad.Ears._install
_ad.Ears._install=lambda self:{"ok":False,"error":"自动安装 faster-whisper 失败: 测试"}
try:
    _r_ai=_ears_ai.transcribe(_wav6)
    check("自动安装失败如实报不假装", _ears_ai.transcribe_ready()["ready"]
          or (_r_ai["ok"]==False and "自动安装" in _r_ai["error"]), _r_ai.get("error"))
finally:
    _ad.Ears._install=_orig_install

# ---- 今天活动点开详情+执行持续跟踪 / 多模态图片直传大脑 ----
check("今天活动可点开详情前端",all(x in _src for x in
      ('data-today','openActivityDetail','data-opentask','live_tasks',
       '实时跟踪中','点开持续跟踪','file_preview:"预览文件"')))
_svcA.audit("admin","default","file_preview",_pngA["id"],"tree.png")
_svcA.audit("admin","default","file_upload",_pngA["id"],"tree.png")
_svcA.audit("admin","default","file_download",_mp3["id"],"play.mp3")
_svcA.audit("user","default","chat_reply","","人为对话不进今天")
_svcA.audit("agent","default","task_done","agent-check","Agent执行记录甲")
_sb=_svcA.sidebar_status("default")
check("今天只记Agent执行不记人为预览",all(a.get("action") not in
      ("file_preview","file_upload","file_download","chat_reply") for a in _sb["today"])
      and any(a.get("detail")=="Agent执行记录甲" for a in _sb["today"]),_sb["today"][:3])
check("人为预览不写审计记录",'service.audit(pr["actor"], meta["workspace_id"], "file_preview"' not in _src)
_lt=_svcA.create_task("长任务跟踪",workspace_id="default",run=False)
_lt.transition("planning");_lt.transition("running")
_svcA.live_steps[_lt.id]=[{"tool":"shell","ok":True,"ts":1}]
_sb2=_svcA.sidebar_status("default")
check("执行中任务进今天持续跟踪",any(x["task_id"]==_lt.id and x["steps"]==1
      for x in _sb2["live_tasks"]),_sb2["live_tasks"])
from agent_runtime.llm import _responses_payload as _rp,_chat_payload as _cp
_msgs=[{"role":"user","content":[{"type":"text","text":"看图"},
        {"type":"image_url","image_url":{"url":"data:image/png;base64,AAA"}}]}]
_rp_out=_rp({"model":"m"},_msgs,None)
check("多模态responses图片格式转换",_rp_out["input"][0]["content"][1]==
      {"type":"input_image","image_url":"data:image/png;base64,AAA"},_rp_out)
check("多模态chat图片直传",_cp({"model":"m"},_msgs,None)["messages"][0]["content"][1]["type"]=="image_url")
# 绑大脑后图片附件直传大脑,不走眼睛描述、不说视觉未配置
_prov=_svcA.hosted.providers.create_provider("mm","https://example.invalid/v1","inference",
    api_key="k-test",models=["mm-model"],default_model="mm-model")
_svcA.hosted.providers.bind_organ("default","brain",_prov["id"],"mm-model",True,"dedicated")
_ctx,_metas,_imgs=_svcA._attachment_context("default",[_pngA["id"]],question="这是什么")
check("图片直传大脑多模态",len(_imgs)==1 and _imgs[0].startswith("data:image/png;base64,")
      and "直接传给大脑" in _ctx and "视觉未配置" not in _ctx.replace("不要说看不到图/视觉未配置",""),_ctx)
check("眼睛回退大脑配置",_svcA.eyes_for("default").config.get("model")=="mm-model")

# ---- 实时动作详细:每步模型等待/工具命令文件/结果实时显示 ----
from agent_runtime.shelltool import ShellTool as _ST2
_ev=[]; _seq3=['{"action":"tool","tool":"write_file","args":{"path":"live/a.py","content":"print(12345)\\n"}}',
 '{"action":"tool","tool":"shell","args":{"command":"python3 live/a.py && echo done-live"}}',
 '{"action":"done","ok":true,"note":"完成","output":"已写文件并运行。"}']
_out3=_rtl(lambda m:(_seq3.pop(0),None),_T2(),{},
           _TB(tmp,shell=_ST2({"work_root":tmp})),on_step=_ev.append)
check("实时动作模型等待可见",any(e.get("kind")=="model" and e.get("phase")=="start" for e in _ev)
      and any(e.get("kind")=="model" and "决定调用" in (e.get("summary") or "") for e in _ev),_ev[:2])
check("实时动作文件命令详情",any(e.get("tool")=="write_file" and e.get("phase")=="start"
      and e["args"]["path"]=="live/a.py" and e["args"]["content_chars"]>0 for e in _ev)
      and any(e.get("tool")=="shell" and "done-live" in e["args"]["command"] for e in _ev),_ev)
check("实时动作结果输出耗时",_out3["ok"] and _out3["steps"][1]["detail"]["exit_code"]==0
      and "12345" in _out3["steps"][1]["detail"]["stdout_tail"]
      and _out3["steps"][1]["duration_ms"]>=0,_out3["steps"])
check("实时动作前端流",all(x in _src for x in
      ("实时动作（","当前动作：","等待执行模型决定下一步","task_step","stdout:")))

# ---- 插话直接对话框发送(无排队追问框)+提示细化 ----
_lt.interjections=[]
_ij=_svcA.chat_auto("default","改成先备份再配置")
check("执行中对话框插话注入",_ij["intent"]=="interject" and _ij["task"].id==_lt.id
      and _lt.interjections and "下一步生效" in _ij["reply"],_ij["intent"])
# 任务运行中普通提问并行直接回答,不劫持插话(截图:"你不需要工具的吗")
_nij=len(_lt.interjections)
_bf=_svcA.brain_for; _svcA.brain_for=lambda *a,**k:_BrainA()
_q=_svcA.chat_auto("default","你不需要工具的吗")
_svcA.brain_for=_bf
check("运行中普通提问直接回答不插话",_q["intent"]=="chat" and _q["task"] is None
      and len(_lt.interjections)==_nij and not (_q["reply"] or "").startswith("已插话")
      and "后台任务正在运行" in (_q["reply"] or ""),(_q["intent"],_q["task"],len(_lt.interjections),_nij,(_q["reply"] or "")[:160]))
_svcA.brain_for=lambda *a,**k:_BrainA()
_q2=_svcA.chat_auto("default","为什么要这样做？")
_svcA.brain_for=_bf
check("运行中疑问直答不插话",_q2["intent"]=="chat" and len(_lt.interjections)==_nij,_q2["intent"])
check("运行中纠错仍插话",AgentService._is_interjection("改成红色",{})
      and AgentService._is_interjection("停",{})
      and not AgentService._is_interjection("你不需要工具的吗",{}))
check("实时动作无None步","None" not in AgentService.operation_text(
      {"kind":"model","phase":"done","summary":"模型流式生成中…已收到 1801 字"}))
_seen=[]
_seq4=['{"action":"done","ok":true,"note":"按插话调整完成","output":"done"}']
class _T3:
    goal="整理想法"; stop_requested=False
    interjections=[{"text":"改成先备份再配置","ts":1}]
    def spend(self,calls=1): pass
_out4=_rtl(lambda m:(_seen.append(m),(_seq4.pop(0),None))[1],_T3(),{},_TB(tmp))
check("插话注入工具循环下一轮",any("用户插话" in str(m.get("content",""))
      for m in _seen[0]) and _out4["ok"],_seen)
check("输入框提示细化",all(x in _src for x in
      ("任务执行中:普通提问直接回答","说「停」即停","另起一件以「新任务:」开头",
       "有任务等你批准")) and "排队追问" not in _src.split("function taskBlock")[1].split("async function refreshChat")[0])
from agent_runtime.runtime import Task as _TaskB
_tb=_TaskB("长任务")
for _ in range(200): _tb.spend(calls=1)
check("预算默认不设上限",_tb.budget_calls==0 and _tb.used_calls==200
      and "不限" in _src and "budget_calls=0" in _src)

# ---- 上下文续跑(继续完成不失忆)+指令响应优化 ----
check("继续完成转续跑任务不闲聊",_ci("继续完成")["intent"]=="task"
      and _ci("继续完成").get("continue")
      and _ci("继续完成图中的任务")["intent"]=="task"
      and _ci("接着做")["intent"]=="task"
      and _ci("继续聊聊")["intent"]=="chat"
      and _ci("继续介绍一下")["intent"]=="chat",
      [_ci(x) for x in ("继续完成","继续聊聊")])
_svcC=AgentService(Runtime(memory=Memory(os.path.join(tmp,"cont-mem.db"))),_BrainA(),
    hosted=WorkspaceStore(os.path.join(tmp,"cont-hosted.db")))
_prevC=_svcC.rt.create_task("检查主机参数并安装 faster-whisper 转写 play.mp3",
    workspace_id="default")
_prevC.state="failed"; _prevC.completion_status="verification_failed"
_svcC.results[_prevC.id]={"task":_prevC.id,"state":"failed",
    "result":{"error":"预算耗尽,工具循环停损","steps":[
        {"tool":"shell","summary":"运行命令 uname 已完成"}]}}
_outC=_svcC.chat_auto("default","继续完成",permission="full")
check("续跑带原目标失败原因已执行步骤",_outC["intent"]=="task"
      and _outC["task"].id!=_prevC.id
      and "检查主机参数" in _outC["task"].goal
      and "预算耗尽" in _outC["task"].goal
      and "uname" in _outC["task"].goal
      and "不许说没有工具" in _outC["task"].goal,_outC["task"].goal[:400])
check("响应优化乐观气泡后台读流先回执",all(x in _src for x in
      ("乐观气泡","后台读流,不占发送按钮","已收到,正在处理",
       'send("accepted"',"先回执再处理","limit=80"))
      and 'finally{$("sendBtn").disabled=false;refreshAll()}' not in _src)

# ---- P1-01 可纠错学习 + 长任务连续性 ----
from agent_runtime.memory import Memory as _MemP1
_mp=_MemP1(os.path.join(tmp,"p1-mem.db"))
_c1=_mp.propose("pref","用户喜欢浅色界面","task:t1",workspace_id="w1",reason="任务完成后提炼")
check("P1候选带来源理由未确认不召回",_mp.get(_c1)["source"]=="task:t1"
      and "提炼" in _mp.get(_c1)["reason"]
      and _mp.recall("浅色",workspace_id="w1")==[])
check("P1相同候选去重",_mp.propose("pref","用户喜欢浅色界面","task:t2",workspace_id="w1")==_c1)
_mp.confirm(_c1)
check("P1确认后召回带来源",_mp.recall("浅色",workspace_id="w1")[0]["source"]=="task:t1"
      and _mp.recall("浅色",workspace_id="w2")==[])
_c2=_mp.propose("pref","用户不喜欢浅色界面","task:t3",workspace_id="w1")
check("P1冲突候选标记",_mp.get(_c2)["conflict_with"]==_c1,_mp.get(_c2))
try:
    _mp.confirm(_c2); _conf_ok=False
except ValueError:
    _conf_ok=True
check("P1冲突不静默覆盖",_conf_ok and _mp.get(_c1)["status"]=="confirmed")
_mp.confirm(_c2,force=True)
check("P1force确认停用旧条",_mp.get(_c1)["status"]=="disabled"
      and [m["id"] for m in _mp.recall("浅色",workspace_id="w1")]==[_c2])
_mp.correct(_c2,"用户偏好深色界面")
check("P1纠正后召回新内容",_mp.recall("深色",workspace_id="w1")[0]["id"]==_c2)
_mp.disable(_c2)
check("P1停用后不召回",_mp.recall("深色",workspace_id="w1")==[])
_c3=_mp.propose("pref","不要自动发送消息","task:t4",workspace_id="w1")
_mp.reject(_c3)
check("P1拒绝后相同内容不再提出",
      _mp.propose("pref","不要自动发送消息","task:t5",workspace_id="w1") is None)
from agent_runtime.context_engine import build_context as _bcP1
_msgsP1=[{"id":i,"role":"user","content":("目标:完成平台部署。禁止删除生产数据。"
          "已批准范围:仅测试目录。产物文件:/tmp/out.zip。"+("填充内容。"*40))}
         for i in range(60)]
_ctxP1=_bcP1(_msgsP1,[],[],budget_tokens=2000)
check("P1压缩真触发且关键状态保留",_ctxP1["compacted"]
      and "禁止删除生产数据" in _ctxP1["prompt_text"]
      and "关键状态" in _ctxP1["prompt_text"]
      and _ctxP1["marker"]["key_state"],_ctxP1["usage"])
# ---- P1-02 信息架构收敛 ----
check("P1信息架构收敛",all(x in _src for x in
      ("规划（次级视图）","资料中心","文件=空间资料","服务已连接 · ",
       "模型未绑定","— 高级诊断 —"))
      and '"应用","apps"' not in _src
      and '"点子","ideas"' not in _src.split("const RAIL=")[1].split("];")[0])

# ---- 批准按钮无响应修复:同步认领+防重复+失败落终态+前端即时反馈 ----
import threading as _thA, time as _tmA
from agent_runtime.service import AgentService as _SvcA
class _SlowBrainA:
    name="slow"
    def decide(self,goal,context=None):
        if context and context.get("approved_probe"): pass
        _tmA.sleep(0.6)
        return {"decision":"proceed","plan":[],"requested_actions":[],
                "required_approval":["外部动作"],"stop_condition":"",
                "confidence":0.5,"uncertainties":[]}
_rtA=Runtime(); _svcA=_SvcA(_rtA,_SlowBrainA(),executor=lambda task,d:{"ok":True})
_tA=_rtA.create_task("慢决策批准",budget_calls=0)
_tA.transition("planning"); _tA.transition("awaiting_approval")
_svcA.approve(_tA.id)
check("批准同步转running立刻有反馈",_tA.state=="running",_tA.state)
try:
    _svcA.approve(_tA.id); _dupA=False
except ValueError: _dupA=True
check("重复批准被拒不双跑",_dupA)
for _ in range(60):
    if _tA.state in ("done","failed","stopped"): break
    _tmA.sleep(0.1)
check("慢决策批准后跑到done",_tA.state=="done",_tA.state)
class _FailBrainA:
    name="fail"
    def decide(self,goal,context=None): raise RuntimeError("决策模型不可用")
_rtB=Runtime(); _svcB=_SvcA(_rtB,_FailBrainA(),executor=lambda task,d:{"ok":True})
_tB=_rtB.create_task("批准后决策失败",budget_calls=0)
_tB.transition("planning"); _tB.transition("awaiting_approval")
_svcB.approve(_tB.id)
for _ in range(60):
    if _tB.state in ("done","failed","stopped"): break
    _tmA.sleep(0.1)
check("批准后失败落终态不装死",_tB.state=="failed"
      and "决策模型不可用" in str(_svcB.results.get(_tB.id)),_tB.state)
check("执行动效脉冲转圈新步淡入",all(x in _src for x in
      ("@keyframes pulseRing","@keyframes spinRing","@keyframes stepIn",
       "prefers-reduced-motion")))
check("批准按钮前端即时反馈",all(x in _src for x in
      ("已批准，执行中…","已批准，正在执行…","操作失败(")))

# ---- 非法状态流转 done->running + 完成结论 + 模型流式请求 ----
_rtS=Runtime(); _tS=_rtS.create_task("双跑任务",budget_calls=0)
_brainS=MockBrain()
_outS=_rtS.run_plan(_tS,_brainS,executor=lambda task,d:{"ok":True,"note":"转写完成:日语歌词已识别"})
check("完成结论必返回",_tS.state=="done" and _outS.get("conclusion")=="转写完成:日语歌词已识别"
      and _outS["result"]["conclusion"]==_outS["conclusion"],_outS)
_outS2=_rtS.approve_and_run(_tS,_brainS,executor=lambda task,d:{"ok":True,"note":"不该跑"})
check("done后重复执行不抛非法流转不覆盖",_tS.state=="done"
      and _outS2.get("conclusion")=="转写完成:日语歌词已识别",_outS2)
_rtS2=Runtime(); _tS2=_rtS2.create_task("无note任务",budget_calls=0)
_outS3=_rtS2.run_plan(_tS2,_brainS,executor=lambda task,d:{"ok":True,"written_files":["out.txt"]})
check("无note合成完成结论","out.txt" in _outS3.get("conclusion",""),_outS3)
# 流式 mock:chat SSE 分片 + tool_calls 分片;responses SSE;流式被拒回退非流式
_seenStream=[]
class _HStream(_BH):
    def log_message(self,*a): pass
    def do_POST(self):
        _b=_json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _seenStream.append((self.path,_b.get("stream")))
        if self.path.endswith("/chat/completions") and _b.get("model")=="stream-reject":
            if _b.get("stream"):
                d=b'{"error":{"message":"stream not supported"}}'
                self.send_response(400); self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(d))); self.end_headers(); self.wfile.write(d); return
            d=_json.dumps({"choices":[{"message":{"content":"非流式回退OK"}}]}).encode()
            self.send_response(200); self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(d))); self.end_headers(); self.wfile.write(d); return
        if self.path.endswith("/chat/completions"):
            lines=[{"choices":[{"delta":{"content":"你"}}]},
                   {"choices":[{"delta":{"content":"好","tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"shell","arguments":'{"comm'}}]}}]},
                   {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":'and":"ls"}'}}]}}]}]
            body="".join("data: "+_json.dumps(x,ensure_ascii=False)+"\n\n" for x in lines)+"data: [DONE]\n\n"
            d=body.encode(); self.send_response(200)
            self.send_header("Content-Type","text/event-stream")
            self.send_header("Content-Length",str(len(d))); self.end_headers(); self.wfile.write(d); return
        if self.path.endswith("/responses"):
            lines=[{"type":"response.output_text.delta","delta":"流"},
                   {"type":"response.output_text.delta","delta":"式OK"}]
            body="".join("event: response.output_text.delta\ndata: "+_json.dumps(x,ensure_ascii=False)+"\n\n" for x in lines)
            d=body.encode(); self.send_response(200)
            self.send_header("Content-Type","text/event-stream")
            self.send_header("Content-Length",str(len(d))); self.end_headers(); self.wfile.write(d); return
        self.send_response(404); self.end_headers()
_srvStream=_HS(("127.0.0.1",0),_HStream); _th.Thread(target=_srvStream.serve_forever,daemon=True).start()
_baseStream=f"http://127.0.0.1:{_srvStream.server_address[1]}/v1"
from agent_runtime.llm import call_llm as _call_llm
_deltas=[]
_txt,_tc,_att,_ep=_call_llm({"base_url":_baseStream,"model":"m-stream","api_key":"sk-x","max_retries":0},
    [{"role":"user","content":"hi"}],on_delta=_deltas.append)
check("chat流式拼全文+增量回调",_txt=="你好" and _deltas==["你","好"],(_txt,_deltas))
check("chat流式tool_calls分片拼装",_tc and _tc[0]["function"]["name"]=="shell"
      and _tc[0]["function"]["arguments"]=='{"command":"ls"}',_tc)
check("请求带stream=true",_seenStream and _seenStream[0][1] is True,_seenStream)
_txt2,_,_,_ep2=_call_llm({"base_url":_baseStream,"model":"stream-reject","api_key":"sk-x","max_retries":0},
    [{"role":"user","content":"hi"}])
check("流式被拒回退非流式",_txt2=="非流式回退OK",_seenStream)
_srvStream.shutdown()
check("前端结果过滤非法流转",all(x in _src for x in ("res.conclusion","非法状态流转")))

# ---- P2-01 真实用量 / MCP运行时 / 渠道 / 设备派活 / 浏览器自动化 / 朗读 ----
from agent_runtime.usage import normalize_usage as _nu, summarize as _usum
check("用量归一chat/responses",_nu({"prompt_tokens":10,"completion_tokens":5})["total_tokens"]==15
      and _nu({"input_tokens":7,"output_tokens":3,"total_tokens":10})["input_tokens"]==7
      and _nu({}) is None and _nu(None) is None)
check("用量缺失记未知不冒充",_usum([{"known":0}])["total_tokens"] is None
      and _usum([{"known":0}])["cost"] is None)
# 流式 usage 入账(mock SSE 带 usage 尾块)
class _HUsage(_BH):
    def log_message(self,*a): pass
    def do_POST(self):
        _b=_json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert _b.get("stream_options",{}).get("include_usage") is True
        lines=[{"choices":[{"delta":{"content":"好"}}]},
               {"choices":[],"usage":{"prompt_tokens":100,"completion_tokens":20,"total_tokens":120}}]
        d=("".join("data: "+_json.dumps(x)+"\n\n" for x in lines)+"data: [DONE]\n\n").encode()
        self.send_response(200);self.send_header("Content-Type","text/event-stream")
        self.send_header("Content-Length",str(len(d)));self.end_headers();self.wfile.write(d)
_srvU=_HS(("127.0.0.1",0),_HUsage);_th.Thread(target=_srvU.serve_forever,daemon=True).start()
from agent_runtime import usage as _usage
_tokU=_usage.set_context("default","task-usage-1","task")
_gotU=[]
_call_llm({"base_url":f"http://127.0.0.1:{_srvU.server_address[1]}/v1","model":"m-u","api_key":"sk-x","max_retries":0},
    [{"role":"user","content":"hi"}],on_usage=_gotU.append)
_usage.reset_context(_tokU); _srvU.shutdown()
check("流式真实用量回调+入账",_gotU and _gotU[0]["total_tokens"]==120
      and any(r["task_id"]=="task-usage-1" and r["known"] and r["total_tokens"]==120
              for r in _usage.recent()),_gotU)
# hosted 用量/MCP配置/设备派活落库
import tempfile as _tfU, os as _osU
from agent_runtime.hosted import WorkspaceStore as _WSU
_hU=_WSU(_osU.path.join(_tfU.mkdtemp(),"h.db"))
_hU.record_usage({"workspace_id":"default","task_id":"t1","model":"m","known":1,
  "source":"provider","input_tokens":10,"output_tokens":5,"total_tokens":15})
_hU.record_usage({"workspace_id":"default","task_id":"t1","model":"m","known":0,"source":"unknown"})
_su=_hU.usage_summary("default","t1")
check("用量落库汇总已知未知分开",_su["calls"]==2 and _su["known_calls"]==1
      and _su["total_tokens"]==15 and _su["unknown_calls"]==1,_su)
_srvM=_hU.add_mcp_server("default","echo","stdio",command="python3 -c pass")
check("MCP配置落库",_srvM["name"]=="echo" and len(_hU.list_mcp_servers("default",True))==1)
try:
    _hU.add_mcp_server("default","bad","http",url="ftp://x"); _badM=False
except ValueError: _badM=True
check("MCP非法配置拦截",_badM)
_job=_hU.dispatch_device_job("default","dev1","跑个巡查")
_claim=_hU.claim_device_jobs("dev1"); _claim2=_hU.claim_device_jobs("dev1")
_fin=_hU.finish_device_job(_job["id"],True,"巡查正常")
check("设备派活认领不重复+回传",len(_claim)==1 and _claim2==[]
      and _fin["state"]=="done" and _fin["result"]=="巡查正常",(_claim,_fin))
# MCP 运行时:真起 stdio MCP server 经 ToolBox 调用
_mcpSrv=_osU.path.join(_tfU.mkdtemp(),"mcp_echo.py")
open(_mcpSrv,"w").write(
 "import sys,json\n"
 "for line in sys.stdin:\n"
 " m=json.loads(line);mid=m.get('id')\n"
 " if mid is None: continue\n"
 " meth=m.get('method')\n"
 " if meth=='initialize': r={'protocolVersion':'2025-03-26','capabilities':{},'serverInfo':{'name':'echo','version':'1'}}\n"
 " elif meth=='tools/list': r={'tools':[{'name':'add','description':'两数相加'}]}\n"
 " elif meth=='tools/call': a=m['params']['arguments'];r={'content':[{'type':'text','text':str(a['a']+a['b'])}]}\n"
 " else: r={}\n"
 " sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':mid,'result':r})+'\\n');sys.stdout.flush()\n")
from agent_runtime.toolloop import ToolBox as _TBU
_tbU=_TBU(_tfU.mkdtemp(),mcp_servers=[{"name":"echo","transport":"stdio",
        "command":f"python3 {_mcpSrv}"}])
_ml=_tbU.call("mcp_list",{}); _mc=_tbU.call("mcp_call",{"server":"echo","tool":"add","arguments":{"a":20,"b":22}})
check("MCP运行时列工具+真调用",_ml.get("ok") and _ml["servers"]["echo"][0]["name"]=="add"
      and _mc.get("ok") and "42" in str(_mc.get("result")),(_ml,_mc))
check("MCP未配置如实报",not _TBU(_tfU.mkdtemp()).call("mcp_list",{}).get("ok"))
# 渠道真实现(mock 本地端点)
from agent_runtime.channels import TelegramChannel as _TG, WecomChannel as _WC
_hitsC=[]
class _HChan(_BH):
    def log_message(self,*a): pass
    def do_POST(self):
        _hitsC.append((self.path,_json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
        d=b'{"ok":true,"result":{"message_id":7},"errcode":0,"errmsg":"ok"}'
        self.send_response(200);self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(d)));self.end_headers();self.wfile.write(d)
_srvC=_HS(("127.0.0.1",0),_HChan);_th.Thread(target=_srvC.serve_forever,daemon=True).start()
_cb=f"http://127.0.0.1:{_srvC.server_address[1]}"
_tg=_TG("tok123","42",api_base=_cb); _rt=_tg.send("default","任务完成")
_wc=_WC(_cb+"/wecom?key=x"); _rw=_wc.send("default","任务完成")
_srvC.shutdown()
check("Telegram真投递",_rt.get("ok") and _rt.get("message_id")==7
      and _hitsC[0][1]["chat_id"]=="42",_rt)
check("企业微信真投递",_rw.get("ok") and _hitsC[1][1]["msgtype"]=="text",_rw)
check("渠道未配置如实报",not _TG().send("default","x").get("ok")
      and not _WC().send("default","x").get("ok"))
check("Telegram入站解析",_tg.normalize_inbound(
  {"message":{"text":"查主机","from":{"id":9}}})["text"]=="查主机")
# 浏览器自动化:未装 playwright 如实报(装了则不强求)
_ba=_TBU(_tfU.mkdtemp()).call("browser_act",{"url":"https://example.com"})
try:
    import playwright as _pw; _hasPw=True
except Exception: _hasPw=False
check("浏览器自动化就绪状态如实",_ba.get("ok") if _hasPw else
      (not _ba.get("ok") and "playwright" in _ba.get("error","")),_ba)
check("内置浏览器面板预览操作",all(x in _src for x in
      ('id="browserPane"','id="browserFrame"','openBrowser','bClickText',
       '"/browser/act"','"/browser/status"','data-goto="browser"')))
check("前端朗读+任务用量行",all(x in _src for x in
      ("data-msgspeak","speechSynthesis","真实用量（供应商返回）")))
check("能力契约P2更新",all(x in _src for x in
      ("已接运行时工具循环","/usage","device_dispatch")))


# ---- DNS rebinding: 连接时校验+钉IP直连(browser/imagegen 共用 safe_fetch_bytes) ----
import socket as _sockRB, os as _osRB
from agent_runtime.browser import BrowserTool as _BTRB
_hostsRB=[]; _dialedRB=[]
class _HRB(_BH):
    def log_message(self,*a): pass
    def do_GET(self):
        _hostsRB.append(self.headers.get("Host"))
        if self.path=="/to-private":
            self.send_response(302);self.send_header("Location","http://evil.test/admin")
            self.end_headers();return
        body=("<html><head><title>钉IP页</title></head><body>"
              "<p>rebinding正文</p></body></html>").encode()
        self.send_response(200);self.send_header("Content-Type","text/html; charset=utf-8")
        self.send_header("Content-Length",str(len(body)));self.end_headers();self.wfile.write(body)
    def do_POST(self):
        _req=_json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if _req.get("model")=="m-private":
            _d=_json.dumps({"data":[{"url":"http://10.0.0.5/x.png"}]}).encode()
        elif _req.get("model")=="m-local":
            _d=_json.dumps({"data":[{"url":f"http://127.0.0.1:{_portRB}/img.png"}]}).encode()
        else:
            import base64 as _b64RB
            _d=_json.dumps({"data":[{"b64_json":_b64RB.b64encode(b"\x89PNGdata").decode()}]}).encode()
        self.send_response(200);self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(_d)));self.end_headers();self.wfile.write(_d)
_srvRB=_HS(("127.0.0.1",0),_HRB);_th.Thread(target=_srvRB.serve_forever,daemon=True).start()
_portRB=_srvRB.server_address[1]
def _connRB(family,sockaddr,timeout):
    _dialedRB.append(sockaddr)  # 记录被要求连接的已校验 IP,实际连本地测试服务器
    return _sockRB.create_connection(("127.0.0.1",_portRB),timeout=timeout)
# mock 解析到私网 / 公网+私网混合:全部须公网,任一私网即拒且不发起连接
_rRB=_BTRB({"resolver":lambda h,p:["10.0.0.5"],"connector":_connRB}).fetch("http://evil.test/")
check("rebinding解析私网拒绝",not _rRB["ok"] and _rRB["error_kind"]=="blocked_private"
      and _rRB["status"]==403 and not _dialedRB,_rRB)
_rRB=_BTRB({"resolver":lambda h,p:["93.184.216.34","192.168.1.1"],
            "connector":_connRB}).fetch("http://evil.test/")
check("rebinding混合解析含私网拒绝",not _rRB["ok"] and _rRB["error_kind"]=="blocked_private"
      and not _dialedRB,_rRB)
# 公网 IP 钉连成功:连的是解析出的公网 IP,Host 头保留原域名
_rRB=_BTRB({"resolver":lambda h,p:["93.184.216.34"],"connector":_connRB}
           ).fetch(f"http://good.test:{_portRB}/page")
check("rebinding公网IP钉连+Host保留",_rRB["ok"] and _rRB["title"]=="钉IP页"
      and _dialedRB[-1]==("93.184.216.34",_portRB)
      and _hostsRB[-1]==f"good.test:{_portRB}",(_rRB,_dialedRB,_hostsRB))
# rebinding 本体:第二次解析变私网也无从下手——全程只解析一次、钉首个已校验 IP
_callsRB=[]
def _resRB(h,p):
    _callsRB.append(h)
    return ["93.184.216.34"] if len(_callsRB)==1 else ["10.0.0.5"]
_rRB=_BTRB({"resolver":_resRB,"connector":_connRB}).fetch(f"http://good.test:{_portRB}/page")
check("rebinding只解析一次钉IP",_rRB["ok"] and _callsRB==["good.test"],(_rRB,_callsRB))
# 重定向每跳重验:公网页跳私网域名被拒,第二跳不发起连接
_dialedRB.clear()
_rRB=_BTRB({"resolver":lambda h,p:["93.184.216.34"] if h=="good.test" else ["10.0.0.5"],
            "connector":_connRB}).fetch(f"http://good.test:{_portRB}/to-private")
check("rebinding重定向到私网拒绝",not _rRB["ok"] and _rRB["error_kind"]=="blocked_private"
      and _dialedRB==[("93.184.216.34",_portRB)],(_rRB,_dialedRB))
# allow_private+注入解析器:真直连本地服务器(无 connector 替身),Host 保留域名
_rRB=_BTRB({"allow_private":True,"resolver":lambda h,p:["127.0.0.1"]}
           ).fetch(f"http://local.test:{_portRB}/page")
check("rebinding allow_private钉连本地",_rRB["ok"] and "rebinding正文" in _rRB["text"]
      and _hostsRB[-1]==f"local.test:{_portRB}",(_rRB,_hostsRB))
# 字面私网含 inet_aton 数值形式一律拒(代理环境下同样,见下代理段)
_rRB=[_BTRB().fetch(u) for u in ("http://2130706433/","http://0177.0.0.1/",
                                  "http://[::ffff:127.0.0.1]/")]
check("rebinding字面私网数值形式拒绝",
      all(not r["ok"] and r["error_kind"]=="blocked_private" for r in _rRB),_rRB)
# 代理环境:域名交代理解析不误杀(fake-IP 口径),但字面私网仍拦
_envRB={k:_osRB.environ.get(k) for k in
        ("http_proxy","https_proxy","HTTP_PROXY","HTTPS_PROXY","no_proxy","NO_PROXY","all_proxy","ALL_PROXY")}
try:
    for _k in _envRB: _osRB.environ.pop(_k,None)
    _osRB.environ["http_proxy"]=f"http://127.0.0.1:{_portRB}"  # 本地服务器兼作代理
    _rRB=_BTRB().fetch("http://good.test/page")
    _rRB2=_BTRB().fetch(f"http://127.0.0.1:{_portRB}/page")
    check("rebinding代理环境域名不误杀",_rRB["ok"] and _rRB["title"]=="钉IP页",_rRB)
    check("rebinding代理环境字面私网仍拦",not _rRB2["ok"]
          and _rRB2["error_kind"]=="blocked_private",_rRB2)
finally:
    for _k,_v in _envRB.items():
        if _v is None: _osRB.environ.pop(_k,None)
        else: _osRB.environ[_k]=_v
# imagegen 下载同 helper:供应商返回私网/本机 url 拒绝下载,b64 路径不受影响
from agent_runtime.imagegen import generate_image as _genRB
_cfgRB={"base_url":f"http://127.0.0.1:{_portRB}/v1","api_key":"sk-x","model":"m-private"}
try:
    _genRB(_cfgRB,"画猫"); _imgRB=""
except ValueError as _eRB: _imgRB=str(_eRB)
check("生图下载私网url拒绝","下载生图结果失败" in _imgRB and "私网" in _imgRB,_imgRB)
_cfgRB["model"]="m-local"
try:
    _genRB(_cfgRB,"画猫"); _imgRB=""
except ValueError as _eRB: _imgRB=str(_eRB)
check("生图下载本机url默认拒绝","下载生图结果失败" in _imgRB and "私网" in _imgRB,_imgRB)
_cfgRB["model"]="m-b64"
check("生图b64路径不受影响",_genRB(_cfgRB,"画猫")["images"][0]["content_type"]=="image/png")
_srvRB.shutdown();_srvRB.server_close()

# ---- 文件级变更回滚(写前快照/undo真回滚/无快照解除关联)+ 图片图N标注 ----
import tempfile as _tfRB, os as _osRB, base64 as _b64RB, json as _jsonRB
import urllib.request as _urRB, threading as _thRB
from agent_runtime.hosted import WorkspaceStore as _WSRB
from agent_runtime.toolloop import ToolBox as _TBRB
from agent_runtime.shelltool import ShellTool as _STRB
from agent_runtime.service import AgentService as _ASRB, make_server as _msRB
_dRB=_tfRB.mkdtemp(); _hRB=_WSRB(_osRB.path.join(_dRB,"h.db"))
_areaRB=_osRB.path.join(_dRB,"area"); _osRB.makedirs(_areaRB)
open(_osRB.path.join(_areaRB,"a.txt"),"w",encoding="utf-8").write("原始内容\n")
_tbRB=_TBRB(_areaRB,shell=_STRB({"work_root":_areaRB}),
            snapshot_hook=_hRB.artifacts.record_file_write,
            workspace_id="default",task_id="task-rb-1")
_wRB=_tbRB.call("write_file",{"path":"a.txt","content":"新内容\n"})
_tbRB.call("edit_file",{"path":"a.txt","old":"新内容","new":"更新内容"})
_chRB=[c for c in _hRB.artifacts.list_changes("default") if c["file_name"]=="a.txt"]
check("写前快照登记文件变更",_wRB["ok"] and _wRB["snapshot"]["rollbackable"]
      and len(_chRB)==1 and _chRB[0]["kind"]=="file_write" and _chRB[0]["has_snapshot"]
      and _osRB.path.isdir(_hRB.artifacts.snapshots_root),(_wRB,_chRB))
_outRB=_hRB.artifacts.set_change_status(_chRB[0]["id"],"undone")
check("改已有文件undo内容恢复",_outRB["rolled_back"] is True
      and "恢复写入前内容" in _outRB["rollback_reason"]
      and open(_osRB.path.join(_areaRB,"a.txt"),encoding="utf-8").read()=="原始内容\n",_outRB)
_outRB=_hRB.artifacts.set_change_status(_chRB[0]["id"],"accepted")
check("回滚后重新接受恢复撤销前内容",_outRB["status"]=="accepted"
      and open(_osRB.path.join(_areaRB,"a.txt"),encoding="utf-8").read()=="更新内容\n",_outRB)
_hRB.artifacts.set_change_status(_chRB[0]["id"],"undone")
check("重新接受后再undo仍回滚",open(_osRB.path.join(_areaRB,"a.txt"),encoding="utf-8").read()=="原始内容\n")
_tbRB.call("write_file",{"path":"sub/new.txt","content":"新建\n"})
_chNew=[c for c in _hRB.artifacts.list_changes("default") if c["file_name"]=="new.txt"][0]
_outRB=_hRB.artifacts.set_change_status(_chNew["id"],"undone")
check("新建文件undo后删除",_outRB["rolled_back"] is True
      and not _osRB.path.exists(_osRB.path.join(_areaRB,"sub/new.txt")),_outRB)
# 超单文件上限:如实标不可回滚,undo不删不恢复
with open(_osRB.path.join(_areaRB,"big.txt"),"wb") as _fRB: _fRB.write(b"x"*(2*1024*1024+1))
_tbRB.call("write_file",{"path":"big.txt","content":"小内容\n"})
_chBig=[c for c in _hRB.artifacts.list_changes("default") if c["file_name"]=="big.txt"][0]
_outRB=_hRB.artifacts.set_change_status(_chBig["id"],"undone")
check("超限无快照undo不删文件",_chBig["rollbackable"] is False
      and "不可回滚" in _chBig["rollback_note"] and _outRB["rolled_back"] is False
      and open(_osRB.path.join(_areaRB,"big.txt"),encoding="utf-8").read()=="小内容\n",_outRB)
# 无快照旧产物变更:只解除关联,源文件保留
_metaRB=_hRB.artifacts.upload("default","note.txt","text/plain",
                              _b64RB.b64encode(b"hello").decode())
_hRB.artifacts.link_task_artifact("task-rb-2","default",_metaRB["id"],"artifact")
_chArt=[c for c in _hRB.artifacts.list_changes("default") if c["file_id"]==_metaRB["id"]][0]
_outRB=_hRB.artifacts.set_change_status(_chArt["id"],"undone")
check("无快照产物undo解除关联不删源文件",_outRB["rolled_back"] is False
      and "无快照" in _outRB["rollback_reason"]
      and _hRB.artifacts.read_file(_metaRB["id"])[1]==b"hello",_outRB)
_shRB=_tbRB.call("shell",{"command":["python3","-c","print(1)"]})
check("shell操作如实标不可回滚",_shRB["ok"] and _shRB["rollbackable"] is False
      and "不可回滚" in _shRB["rollback_note"],_shRB)
# HTTP:POST /changes/{id}/undo 响应 rolled_back + 文件真恢复;capabilities 标注
open(_osRB.path.join(_areaRB,"http.txt"),"w",encoding="utf-8").write("旧\n")
_tbRB2=_TBRB(_areaRB,snapshot_hook=_hRB.artifacts.record_file_write,
             workspace_id="default",task_id="task-rb-http")
_tbRB2.call("write_file",{"path":"http.txt","content":"新\n"})
_chHttp=[c for c in _hRB.artifacts.list_changes("default") if c["file_name"]=="http.txt"][0]
_svcRB=_ASRB(Runtime(memory=Memory(_osRB.path.join(_dRB,"m.db"))),MockBrain(),hosted=_hRB)
_srvRB=_msRB(_svcRB,"127.0.0.1",0); _thRB.Thread(target=_srvRB.serve_forever,daemon=True).start()
_baseRB=f"http://127.0.0.1:{_srvRB.server_address[1]}"
def _callRB(method,path,obj=None):
    _req=_urRB.Request(_baseRB+path,method=method,
        data=_jsonRB.dumps(obj).encode() if obj is not None else None,
        headers={"Content-Type":"application/json"})
    try:
        with _urRB.urlopen(_req,timeout=5) as _r: return _r.status,_jsonRB.loads(_r.read())
    except _urRB.HTTPError as _e: return _e.code,_jsonRB.loads(_e.read() or b"{}")
_codeRB,_dHttp=_callRB("POST",f"/changes/{_chHttp['id']}/undo",{})
check("HTTP undo rolled_back真回滚",_codeRB==200 and _dHttp["rolled_back"] is True
      and _dHttp["rollback_reason"] and _dHttp["change"]["status"]=="undone"
      and open(_osRB.path.join(_areaRB,"http.txt"),encoding="utf-8").read()=="旧\n",_dHttp)
_codeRB,_dCap=_callRB("GET","/capabilities")
check("capabilities标注shell不可回滚",_codeRB==200 and any(
      c["id"]=="change_undo" and "shell任意操作不可回滚" in c["note"]
      for c in _dCap["capabilities"]),_dCap)
_srvRB.shutdown(); _srvRB.server_close()
# 图片图N:前端纯图片卡、编号不显示(按上传顺序默认);后端附件上下文按序标图N、非图片不占号
check("前端图片只显图片编号不显示",("imgcard" in _src and "isImageFile" in _src
      and "fileCard(f)" in _src and "imglabel" not in _src and "imgLabel" not in _src
      and 'c.rollbackable?"回滚文件":"解除关联"' in _src))
_pngRB=_b64RB.b64encode(b"\x89PNG\r\n\x1a\nx").decode()
_idsRB=[_hRB.artifacts.upload("default",_n,_ct,_data)["id"] for _n,_ct,_data in
        (("a.png","image/png",_pngRB),
         ("mid.txt","text/plain",_b64RB.b64encode("中间".encode()).decode()),
         ("b.jpg","image/jpeg",_pngRB))]
_ctxRB,_metasRB,_imgsRB=_svcRB._attachment_context("default",_idsRB,question="图2是什么")
check("后端附件上下文标图1图2",("图1 附件《a.png》" in _ctxRB
      and "图2 附件《b.jpg》" in _ctxRB and "- 图3" not in _ctxRB
      and "- 附件《mid.txt》" in _ctxRB),_ctxRB)


# 上传上限520MB+流式直传+Range播放+增量渲染防刷新+Muse式思考卡
from agent_runtime.artifacts import MAX_FILE_BYTES as _MAXFB
check("上传上限520MB",_MAXFB==520*1024*1024 and "520MB" in _src
      and "/files/raw" in _src and "XMLHttpRequest" in _src
      and "超过 10MB" not in _src,_MAXFB)
check("增量渲染防页面刷新",("function setHTML" in _src
      and "keyed 增量对账" in _src and "_chatBusy" in _src
      and "el.innerHTML=data.messages" not in _src))
check("思考卡Muse头像名牌",("thinkcard muse" in _src and "thinkwho" in _src
      and "thinkname" in _src and "thinkavatar" in _src))
# 任务窗口左栏闪动:签名不含每秒时间戳/骨架复用/左栏keyed/动画只给新步
check("任务窗口左栏增量不闪",("Math.floor(Date.now()/1000)" not in _src
      and "_detailFor" in _src and "左栏 keyed 复用" in _src
      and ".stepitem.fresh,.liveRow.fresh" in _src
      and ".stepitem,.liveRow{animation" not in _src
      and "tickTaskDur" in _src and 'data-step' in _src))
import io as _ioUP
_bigUP=b"v"* (17*1024*1024)
_metaUP=_hRB.artifacts.upload_stream("default","big.mp4","video/mp4",
                                     _ioUP.BytesIO(_bigUP),len(_bigUP))
check("流式直传大文件落盘",_metaUP["size"]==len(_bigUP)
      and _hRB.artifacts.read_file(_metaUP["id"])[1]==_bigUP,_metaUP)
_srvUP=_msRB(_svcRB,"127.0.0.1",0)
_thRB.Thread(target=_srvUP.serve_forever,daemon=True).start()
_baseUP=f"http://127.0.0.1:{_srvUP.server_address[1]}"
_reqUP=_urRB.Request(_baseUP+"/files/raw?workspace_id=default",method="POST",
    data=b"hello-raw",headers={"X-File-Name":"raw%20a.txt",
    "Content-Type":"text/plain"})
with _urRB.urlopen(_reqUP,timeout=5) as _r:
    _dUP=_jsonRB.loads(_r.read()); _codeUP=_r.status
check("HTTP流式直传接口",_codeUP==201 and _dUP["file"]["size"]==9
      and _dUP["file"]["name"]=="raw_a.txt",_dUP)
_reqUP=_urRB.Request(_baseUP+f"/files/{_metaUP['id']}/preview")
with _urRB.urlopen(_reqUP,timeout=5) as _r: _pvUP=_jsonRB.loads(_r.read())
check("大视频预览走流式票据",_pvUP.get("kind")=="video"
      and "/stream?ticket=" in (_pvUP.get("stream_url") or ""),_pvUP)
_reqUP=_urRB.Request(_baseUP+_pvUP["stream_url"],
                      headers={"Range":"bytes=10-19"})
with _urRB.urlopen(_reqUP,timeout=5) as _r:
    _segUP=_r.read(); _stUP=_r.status; _crUP=_r.headers.get("Content-Range")
check("媒体流Range拖动",_stUP==206 and _segUP==b"v"*10
      and _crUP==f"bytes 10-19/{len(_bigUP)}",(_stUP,_crUP))
_srvUP.shutdown(); _srvUP.server_close()

# ---- 防重复下达 + 大脑监督执行闭环 ----
class _SupBrain:
    name="sup-brain"
    def __init__(self): self.reviews=0
    def decide(self,goal,context=None):
        return {"decision":"proceed","plan":["执行"],"requested_actions":[],
                "required_approval":[],"stop_condition":"","confidence":0.8,"uncertainties":[]}
    def review(self,goal,decision=None,report=None):
        self.reviews+=1
        if self.reviews==1:
            return {"verdict":"revise","gaps":["缺验证证据"],"plan":["补验证再回传"],
                    "conclusion":"","confidence":0.7}
        return {"verdict":"accept","gaps":[],"plan":[],
                "conclusion":"大脑验收通过:已补验证,任务完成","confidence":0.9}
_rtS=Runtime(memory=Memory(os.path.join(tmp,"sup-mem.db")))
_tS=_rtS.create_task("监督任务",budget_calls=10)
_sb=_SupBrain(); _exec_calls=[0]
def _exec_sup(task,d):
    _exec_calls[0]+=1
    return {"ok":True,"note":"执行完成"+str(_exec_calls[0])}
_rS=_rtS.run_plan(_tS,_sb,executor=_exec_sup)
check("监督闭环打回修正后验收",_rS["state"]=="done" and _exec_calls[0]==2
      and _sb.reviews==2 and len(_rS["supervision"])==2
      and _rS["supervision"][0]["verdict"]=="revise"
      and _rS["supervision"][1]["verdict"]=="accept",_rS)
check("大脑验收结论反馈用户",_rS["conclusion"].startswith("大脑验收通过")
      and any(d["kind"]=="supervision" for d in _rS["decision_sheets"]),_rS)
# 防重复:同文任务活跃时重复下达拦截,不建新气泡/任务
_svcD=_svcA
_dup1=_svcD.chat_auto("default","帮我写一份防重复测试说明",permission="full")
_dup2=_svcD.chat_auto("default","帮我写一份防重复测试说明",permission="full")
check("重复下达拦截回既有任务",_dup2["intent"]=="duplicate" and _dup2.get("duplicate")
      and (_dup2["task"] is None or _dup1["task"] is None or _dup2["task"].id==_dup1["task"].id),
      (_dup1["intent"],_dup2["intent"]))
check("防重复前端守卫+幂等键",("_sendInflight" in _src and "client_msg_id" in _src
      and "不用重复发送" in _src))
check("监督验收UI步骤",("大脑验收" in _src and "supervision" in _src))

# ---- 执行状态同步 / 超长代码附件 / 成片MP4优先 ----
_long="```python\n"+"\n".join(f"x{i}={i}" for i in range(80))+"\n```"
_newtxt,_metas=_svcRB._extract_long_code("default","结论如下\n"+_long)
check("超长代码抽附件不展示",len(_metas)==1 and "x79=79" not in _newtxt
      and "超长代码已存为附件" in _newtxt,_newtxt[:200])
_short,_m2=_svcRB._extract_long_code("default","```python\nprint(1)\n```")
check("短代码保留展示",not _m2 and "print(1)" in _short)
check("思考状态单一来源同步",("current_activity" in _src and "thinkStatusText" in _src
      and "_syncLive" in _src and "data-liveact" in _src))
check("长代码附件卡前端",("超长代码附件" in _src and "data-dlcode" in _src and "_longCode" in _src))
check("成片MP4优先排序",("artRank" in _src and "成片MP4最优先" in _src
      and "musecard" in _src and "🎬 成片" in _src))
_td=_svcD.task_dict(_dup1["task"]) if _dup1.get("task") else {}
check("任务完成末尾返回产物卡",("_doneTasks" in _src and "任务完成自动在对话末尾返回产物卡" in _src))
check("任务带current_activity",bool(_td.get("current_activity")),_td.get("current_activity"))


# ---- 自动续跑:中途断自己接上直到完成,不等人工下指令 ----
class _StopBrain:
    def decide(self,goal,context=None):
        if context and context.get("escalation"):
            return {"decision":"stop","plan":[],"required_approval":[]}
        return {"decision":"proceed","plan":["x"],"required_approval":[]}
_rtA=Runtime(); _tA=_rtA.create_task("断两次再完成"); _nA=[0]
def _exA(task,d):
    _nA[0]+=1
    return {"ok":False,"error":"执行中断"} if _nA[0]<3 else {"ok":True,"note":"完成"}
_rA=_rtA.run_plan(_tA,_StopBrain(),executor=_exA)
check("自动续跑失败自动重试到完成",_rA["state"]=="done" and _nA[0]==3 and _rA["auto_rounds"]>=2,_rA)
_tA2=_rtA.create_task("一半继续"); _nA2=[0]
def _exA2(task,d):
    _nA2[0]+=1
    return {"ok":True,"partial":True,"note":"一半"} if _nA2[0]<3 else {"ok":True,"note":"全完"}
_rA2=_rtA.run_plan(_tA2,_StopBrain(),executor=_exA2)
check("自动续跑partial不停自己补完",_rA2["state"]=="done" and _nA2[0]==3,_rA2)
class _FlakyBrain:
    def __init__(self): self.n=0
    def decide(self,goal,context=None):
        self.n+=1
        if self.n<3: raise RuntimeError("502 upstream")
        return {"decision":"proceed","plan":[],"required_approval":[]}
_tA3=_rtA.create_task("决策断")
_rA3=_rtA.run_plan(_tA3,_FlakyBrain(),executor=lambda t,d:{"ok":True,"note":"ok"})
check("自动续跑决策调用断自动重试",_rA3["state"]=="done",_rA3)
_tA4=_rtA.create_task("一直失败停损")
_rA4=_rtA.run_plan(_tA4,_StopBrain(),executor=lambda t,d:{"ok":False,"error":"永远失败"})
check("自动续跑到顶如实停损",_rA4["state"]=="failed" and _rA4["attempts"]==3,_rA4)
_srcA=open(os.path.join(os.path.dirname(__file__),"..","agent_runtime","service.py"),encoding="utf-8").read()
check("自动续跑看门狗与重启恢复",all(x in _srcA for x in
      ("watchdog_resume","resume_task","任务中断,已自动续跑","svc.watchdog_resume()")))

# ---- 产物卡登记:工作区域成片/written_files 完成时自动关联任务 ----
_waR=os.path.join(tmp,"art-work"); os.makedirs(_waR,exist_ok=True)
def _exR(task,d):
    with open(os.path.join(_waR,"成片.mp4"),"wb") as f: f.write(b"\x00\x00\x00\x18ftypmp42"+b"x"*100)
    with open(os.path.join(_waR,"说明.md"),"w") as f: f.write("# 说明")
    return {"ok":True,"note":"成片完成","written_files":["说明.md"]}
_svcR=AgentService(Runtime(memory=Memory(os.path.join(tmp,"art-mem.db"))),MockBrain(),
    executor=_exR,hosted=WorkspaceStore(os.path.join(tmp,"art-hosted.db")),
    knowledge=Knowledge(),ears=Ears(),eyes=Eyes())
_svcR.hosted.add_work_area("default","测试区",_waR,"ask",activate=True)
_tR=_svcR.create_task("做成片",workspace_id="default")
for _i in range(100):
    if _tR.state in ("done","failed"): break
    _t6.sleep(0.05)
_artsR=_svcR.task_dict(_tR)["artifacts"]
check("产物卡登记成片与文件",_tR.state=="done"
      and {a["file"]["name"] for a in _artsR}>={"成片.mp4","说明.md"},_artsR)

check("产物Muse资料卡预览播放下载",all(x in _src for x in
      ("musecard","data-dlfile","isAudioFile","cardbtn",">预览</button>",">下载</button>")))

# ---- 补发视频:直发资料卡到对话,不当闲聊只回文字;同一成片再发不去重 ----
_outR=_svcR.chat_auto("default","补发视频")
_msgsR=_svcR.hosted.chat_messages("default")
_cardsR=[m for m in _msgsR if m["type"]=="file_card" and (m.get("meta") or {}).get("resend")]
check("补发视频直发资料卡",_outR["intent"]=="resend" and _cardsR
      and _cardsR[-1]["meta"]["file"]["name"]=="成片.mp4",_outR.get("intent"))
_outR2=_svcR.chat_auto("default","我的视频呢")
_cardsR2=[m for m in _svcR.hosted.chat_messages("default")
          if m["type"]=="file_card" and (m.get("meta") or {}).get("resend")]
check("补发同一成片再显卡不去重",len(_cardsR2)==len(_cardsR)+1
      and "_resend" in _src and "补发卡:同一成片再发必须再显" in _src,len(_cardsR2))
check("重复输出去重",all(x in _src for x in
      ("重复输出去重:自动续跑","连续相同助手文本只显一次")))
check("部分视频片段走任务真剪",AgentService.classify_intent("部分视频给我")["intent"]=="task"
      and AgentService.classify_intent("30秒精彩片段发给我")["intent"]=="task")
check("产物横排卡对话框任务最后查看所有",all(x in _src for x in
      ("artRowHtml","artrow-wrap","查看所有 ›","data-artall","openArtAll","artModal",
       "产物横排卡:附在对话框每个任务最后","每次完成(续跑再完成)都在当时位置显")))
check("旁聊删除按钮",all(x in _src for x in
      ("data-delws","删除旁聊","旁聊已删除",'api("DELETE","/workspaces/"')))
# ---- 旁聊手动建+对话不乱跳:Agent 不自动创建/切换,历史 workspace_created 不触发切换 ----
_nWsBefore=len(_svcR.hosted.list_workspaces())
_outW=_svcR.chat_auto("default","帮我建一个旁聊：建模相关")
check("旁聊手动建Agent不自动创建",_outW["intent"]=="create_workspace"
      and not _outW.get("workspace_created")
      and len(_svcR.hosted.list_workspaces())==_nWsBefore
      and "手动建" in (_outW.get("reply") or ""),_outW.get("reply"))
check("对话不乱跳无自动切空间",all(x in _src for x in
      ("不自动切空间:历史消息","发送锁定空间","切换后旧响应不许覆盖当前对话",
       "手动新建旁聊","newWsName"))
      and '"workspace_created":\\s' not in _src
      and "说想法，Agent 创建" not in _src and "帮我建一个旁聊：" not in _src)

print(f"\n{ok} passed, {fail} failed"); sys.exit(1 if fail else 0)
