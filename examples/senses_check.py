#!/usr/bin/env python3
"""感官实测:眼睛(浏览器抓取/图片)/耳朵(转写)/手(文件产物)/工具(MCP)/记忆知识引用。

逐项真跑,结果分三档:通过 / 未接入(如实标注原因) / 失败。
用法: python3 examples/senses_check.py [语音文件]
耳朵转写需 faster-whisper(pip install faster-whisper,"av>=12,<14");
模型由 SENSES_EARS_MODEL 指定(默认 tiny,首次会下载)。
眼睛视觉理解需 AGENT_EYES_BASE_URL/AGENT_EYES_MODEL/AGENT_EYES_API_KEY,
未配置时如实报未接入,不冒充。
"""
import base64, os, struct, subprocess, sys, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agent_runtime.adapters import Eyes, Ears, Hands, MCPClient, ToolRegistry
from agent_runtime.memory import Memory
from agent_runtime.hosted import WorkspaceStore
from agent_runtime.runtime import Runtime
from agent_runtime.brain import MockBrain
from agent_runtime.service import AgentService

results = []
def report(name, status, detail=""):
    results.append((name, status))
    print(f"[{status}] {name}" + (f" — {detail}" if detail else ""))

tmp = tempfile.mkdtemp(prefix="senses-")

# ---- 眼睛:浏览器抓取(真公网) ----
r = Eyes().browse("https://example.com")
if r.get("ok") and "Example Domain" in (r.get("title", "") + r.get("text", "")):
    report("眼睛·浏览器抓取 example.com", "通过",
           f"title={r['title']!r} 正文{len(r['text'])}字 链接{len(r['links'])} {r['latency_ms']}ms")
else:
    report("眼睛·浏览器抓取 example.com", "失败", str(r)[:200])
r = Eyes().browse("http://127.0.0.1:9/")
report("眼睛·浏览器拦截本机地址", "通过" if r.get("error_kind") == "blocked_private" else "失败",
       r.get("error", "")[:80])

# ---- 眼睛:图片元数据 + 视觉理解 ----
png = os.path.join(tmp, "sense.png")
if subprocess.run(["ffmpeg", "-v", "quiet", "-f", "lavfi",
                   "-i", "color=c=red:s=64x48:d=0.1", "-frames:v", "1", "-y", png]).returncode != 0:
    open(png, "wb").write(b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR"
                           + struct.pack(">II", 64, 48) + b"\x08\x02\x00\x00\x00")
m = Eyes().metadata(png)
report("眼睛·图片元数据", "通过" if m.get("ok") and m.get("width") == 64 else "失败", str(m))
eyes_cfg = {"base_url": os.environ.get("AGENT_EYES_BASE_URL", ""),
            "model": os.environ.get("AGENT_EYES_MODEL", "")}
if eyes_cfg["base_url"] and eyes_cfg["model"] and os.environ.get("AGENT_EYES_API_KEY"):
    r = Eyes(eyes_cfg).inspect(png, "这张图是什么颜色?只答颜色。")
    report("眼睛·视觉理解(API)", "通过" if r.get("ok") else "失败",
           str(r.get("description") or r.get("error"))[:120])
else:
    r = Eyes().inspect(png)
    report("眼睛·视觉理解", "未接入",
           "未配置 AGENT_EYES_BASE_URL/MODEL/API_KEY;" + r.get("error", "")[:60])

# ---- 耳朵:probe + 转写(合成/传入语音) ----
speech = sys.argv[1] if len(sys.argv) > 1 else "/tmp/senses-speech.mp3"
ears = Ears({"model": os.environ.get("SENSES_EARS_MODEL", "tiny")})
if os.path.isfile(speech):
    p = ears.probe(speech)
    report("耳朵·ffprobe", "通过" if p.get("ok") else "失败", str(p)[:120])
    ready = ears.transcribe_ready()
    if ready["ready"]:
        r = ears.transcribe(speech, language="zh")
        report("耳朵·转写", "通过" if r.get("ok") and r.get("text") else "失败",
               f"model={r.get('model')} text={r.get('text', '')[:80]!r} "
               f"lang={r.get('language')} {r.get('error', '')[:80]}")
    else:
        report("耳朵·转写", "未接入", ready.get("error", ""))
else:
    report("耳朵·转写", "未接入", f"无语音文件 {speech}(传参指定)")

# ---- 手:沙盒文件 + 产物存取 ----
hands = Hands(sandbox=os.path.join(tmp, "sandbox"))
w = hands.write_file("notes/a.txt", "感官测试产物")
rd = hands.read_file("notes/a.txt")
esc = hands.write_file("../escape.txt", "x")
report("手·沙盒写读+越界拦截",
       "通过" if w.get("ok") and rd.get("content") == "感官测试产物" and not esc.get("ok") else "失败",
       f"write={w.get('bytes')}B escape拦截={not esc.get('ok')}")
hosted = WorkspaceStore(os.path.join(tmp, "hosted.db"),
                        files_root=os.path.join(tmp, "files"))
ws = hosted.create_workspace("感官空间")["id"]
up = hosted.artifacts.upload(ws, "产物.md", "text/markdown",
                              base64.b64encode("# 产物\n正文".encode()).decode())
meta, data = hosted.artifacts.read_file(up["id"])
report("手·产物上传下载一致",
       "通过" if data.decode() == "# 产物\n正文" and meta["sha256"] == up["sha256"] else "失败",
       f"{up['name']} {up['size']}B sha256={up['sha256'][:12]}")

# ---- 工具:MCP stdio + 注册中心 ----
reg = ToolRegistry(); reg.register("double", lambda x: x * 2, "翻倍")
report("工具·注册中心", "通过" if reg.call("double", x=21).get("result") == 42 else "失败")
c = MCPClient([sys.executable, os.path.join(ROOT, "examples", "example_mcp_server.py")])
try:
    c.connect()
    names = [t["name"] for t in c.list_tools()]
    res = c.call_tool("add", {"a": 20, "b": 22})
    val = res["content"][0]["text"]
    report("工具·MCP stdio", "通过" if names == ["echo", "add"] and val == "42" else "失败",
           f"tools={names} add(20,22)={val}")
finally:
    c.close()

# ---- 记忆/知识引用:服务端回查,伪造与跨空间丢弃 ----
mem = Memory(os.path.join(tmp, "mem.db"))
mid = mem.propose("preference", "报告要简洁", "senses", workspace_id=ws)
cand_ctx, _ = AgentService(Runtime(memory=mem), MockBrain(),
                               hosted=hosted)._ref_context(
    [{"kind": "memory", "id": mid}], ws)
mem.confirm(mid)
kid = hosted.add_knowledge(ws, "部署说明", "部署在 Linux 服务器上")
svc = AgentService(Runtime(memory=mem), MockBrain(), hosted=hosted)
ctx, clean = svc._ref_context(
    [{"kind": "memory", "id": mid, "content": "客户端伪造"},
     {"kind": "knowledge", "id": kid}], ws)
ctx_other, clean_other = svc._ref_context(
    [{"kind": "memory", "id": mid}, {"kind": "knowledge", "id": kid}], "other-ws")
ok = ("报告要简洁" in ctx and "客户端伪造" not in ctx and "Linux" in ctx
      and len(clean) == 2 and clean_other == [] and "报告要简洁" not in cand_ctx)
report("记忆知识·引用回查防伪造/跨空间/候选不引用", "通过" if ok else "失败",
       f"clean={len(clean)} 跨空间={len(clean_other)} 候选引用={'有' if '报告要简洁' in cand_ctx else '无'}")

print("\n汇总:", " / ".join(f"{n}={s}" for n, s in results))
sys.exit(1 if any(s == "失败" for _, s in results) else 0)
