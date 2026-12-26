"""常用任务实测: 真起服务走 HTTP,逐项验证并生成 docs/full-test-report.md。

覆盖: 写文件 / 改代码 / 查资料(browser fetch example.com) / 生图(无密钥如实 +
mock 供应商) / 整理文件 / 定时巡查 / 多步任务(子代理并行+追问) / 失败重试。
用法: python3 tests/fulltest.py [--no-report]
退出码: 确定性项全过为 0;example.com 外网抓取失败只如实记录,不判整体失败
(网络环境不可控),但会在报告里标明。
"""
import base64, datetime, json, os, sys, tempfile, threading, time
import urllib.request as ur, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agent_runtime.runtime import Runtime
from agent_runtime.memory import Memory
from agent_runtime.brain import MockBrain
from agent_runtime.hosted import WorkspaceStore
from agent_runtime.service import AgentService, make_server

results = []  # (name, ok, detail, deterministic)

def record(name, ok, detail="", deterministic=True):
    results.append((name, bool(ok), str(detail)[:300], deterministic))
    print(("PASS " if ok else "FAIL ") + name + " " + str(detail)[:160])

tmp = tempfile.mkdtemp(prefix="fulltest-")
work = os.path.join(tmp, "work"); os.makedirs(work)
attempts = {"n": 0}
def flaky_executor(task, decision):
    """失败重试场景: 含'flaky'的目标第一次失败,升级重试后成功。"""
    if "flaky" in task.goal:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return {"ok": False, "error": "模拟第一次执行失败"}
        return {"ok": True, "note": f"第 {attempts['n']} 次尝试成功"}
    return {"ok": True, "note": "本地执行器完成:" + task.goal[:60]}

svc = AgentService(Runtime(memory=Memory(os.path.join(tmp, "mem.db"))),
                   MockBrain(), executor=flaky_executor,
                   hosted=WorkspaceStore(os.path.join(tmp, "hosted.db")))
srv = make_server(svc, "127.0.0.1", 0)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"

def call(method, path, obj=None):
    req = ur.Request(base + path, method=method,
                     data=json.dumps(obj).encode() if obj is not None else None,
                     headers={"Content-Type": "application/json"})
    try:
        with ur.urlopen(req, timeout=30) as r:
            return r.status, json.load(r)
    except ur.HTTPError as e:
        return e.code, json.load(e)

def shell(cmd, cwd=None):
    return call("POST", "/shell/run", {"workspace_id": "default",
                                       "command": cmd, "cwd": cwd})

def wait_task(tid, states=("done", "failed", "stopped"), timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        _, d = call("GET", f"/tasks/{tid}")
        if d["task"]["state"] in states:
            return d["task"]
        time.sleep(0.1)
    return d["task"]

try:
    # 工作区域指向实测目录
    code, d = call("POST", "/work-area", {"workspace_id": "default", "name": "实测区",
                                          "path": work, "permission": "ask",
                                          "activate": True})
    record("工作区域配置", code == 201 and d["active"]["path"] == os.path.realpath(work))

    # 1 写文件
    code, d = shell(["python3", "-c",
                     "open('hello.txt','w',encoding='utf-8').write('你好,模块化Agent\\n')"])
    content = open(os.path.join(work, "hello.txt"), encoding="utf-8").read() \
        if os.path.exists(os.path.join(work, "hello.txt")) else ""
    record("写文件", code == 200 and d["ok"] and "你好" in content, content.strip())

    # 2 改代码: 先埋 bug 再修
    shell(["python3", "-c",
           "open('calc.py','w').write('def add(a,b):\\n    return a-b\\n')"])
    code, d = shell(["python3", "-B", "-c", "import calc;assert calc.add(2,3)==5"])
    record("改代码-先复现bug", not d["ok"], f"exit={d['exit_code']}")
    shell(["python3", "-c",
           "s=open('calc.py').read().replace('a-b','a+b');open('calc.py','w').write(s)"])
    code, d = shell(["python3", "-B", "-c", "import calc;assert calc.add(2,3)==5;print('fixed')"])
    record("改代码-修复后通过", d["ok"] and "fixed" in d["stdout"], d["stdout"].strip())

    # 3 查资料: browser fetch example.com(真外网,失败如实记录)
    code, d = call("POST", "/browser/fetch",
                   {"workspace_id": "default", "url": "https://example.com"})
    record("查资料 browser fetch example.com",
           bool(d.get("ok")) and "Example Domain" in (d.get("title") or d.get("text") or ""),
           f"status={code} title={d.get('title')} chars={len(d.get('text') or '')} "
           f"error={d.get('error','')}", deterministic=False)

    # 4 生图: 无密钥如实报错 -> mock 供应商出图落产物
    code, d = call("POST", "/images/generate",
                   {"workspace_id": "default", "prompt": "一只猫"})
    record("生图无密钥如实报错", code == 400 and "生图" in d.get("error", ""),
           d.get("error", ""))
    png1x1 = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII=")
    class ImgH(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_POST(self):
            body = json.dumps({"data": [{"b64_json":
                base64.b64encode(png1x1).decode()}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body)
    img_srv = ThreadingHTTPServer(("127.0.0.1", 0), ImgH)
    threading.Thread(target=img_srv.serve_forever, daemon=True).start()
    prov = svc.hosted.providers.create_provider(
        "mock生图", f"http://127.0.0.1:{img_srv.server_address[1]}/v1",
        kind="image", api_key="mock-key", default_model="mock-img")
    svc.hosted.providers.bind_organ("default", "image", prov["id"], "mock-img",
                                    True, "dedicated")
    code, d = call("POST", "/images/generate",
                   {"workspace_id": "default", "prompt": "一只猫(mock)"})
    img_ok = code == 201 and d.get("files")
    if img_ok:
        _, pv = call("GET", f"/files/{d['files'][0]['id']}/preview")
        img_ok = pv.get("kind") == "image"
    record("生图 mock 供应商出图落产物", img_ok,
           f"model={d.get('model')} files={len(d.get('files') or [])}")
    img_srv.shutdown()

    # 5 整理文件: 散文件按扩展名归档
    for name in ("a.txt", "b.md", "c.txt", "d.log"):
        open(os.path.join(work, name), "w").write(name)
    code, d = shell(["python3", "-c",
                     "import os,shutil\n"
                     "for f in os.listdir('.'):\n"
                     " if os.path.isfile(f) and '.' in f:\n"
                     "  ext=f.rsplit('.',1)[1];os.makedirs(ext,exist_ok=True);"
                     "shutil.move(f,os.path.join(ext,f))\n"
                     "print(sorted(os.listdir('.')))"])
    organized = all(os.path.exists(os.path.join(work, ext, f)) for ext, f in
                    (("txt", "a.txt"), ("md", "b.md"), ("log", "d.log")))
    record("整理文件按扩展名归档", d["ok"] and organized, d["stdout"].strip()[:120])

    # 6 定时巡查: 1 秒周期,手动 tick + 调度器状态
    code, d = call("POST", "/schedules", {"workspace_id": "default",
                                          "goal": "巡查:检查工作区",
                                          "interval_s": 3600, "first_delay_s": 0})
    sid = d["schedule"]["id"] if d.get("schedule") else None
    code, d = call("POST", "/scheduler/tick", {})
    fired = d.get("fired") or []
    _, sb = call("GET", "/sidebar?workspace_id=default")
    nxt = [x for x in sb["schedules"] if x["id"] == sid]
    record("定时巡查触发+下次时间", bool(fired) and nxt and nxt[0]["next_in_s"] > 3000,
           f"fired={fired} next_in_s={nxt[0]['next_in_s'] if nxt else None}")
    if fired:
        wait_task(fired[0])

    # 7 多步任务: 父任务 + 子代理并行 + 汇总;再排队追问
    parent = svc.create_task("多步:汇总报告", workspace_id="default", run=False)
    code, d = call("POST", f"/tasks/{parent.id}/subagents",
                   {"items": [{"title": "查资料", "goal": "收集素材"},
                              {"title": "写草稿", "goal": "起草正文"},
                              {"title": "校对", "goal": "检查错别字"}]})
    summary = d
    for _ in range(100):
        _, summary = call("GET", f"/tasks/{parent.id}/subagents")
        if summary["all_done"]:
            break
        time.sleep(0.1)
    record("多步-子代理并行汇总", summary["all_done"] and summary["done"] == 3,
           f"done={summary['done']}/{summary['total']} by_state={summary['by_state']}")
    long_t = svc.create_task("长任务", workspace_id="default", run=False)
    long_t.transition("planning"); long_t.transition("running")
    code, d = call("POST", f"/tasks/{long_t.id}/followup", {"text": "完成后补摘要"})
    queued = code == 202 and d["queued"]
    long_t.transition("checking"); long_t.transition("done")
    dispatched = svc.drain_followups(long_t)
    fu_task = wait_task(dispatched[0]) if dispatched else {}
    record("多步-执行中追问排队下发", queued and fu_task.get("state") == "done",
           f"queued={queued} followup_state={fu_task.get('state')}")

    # 8 失败重试: 执行失败 -> 升级决策 -> 重试成功
    code, d = call("POST", "/tasks", {"goal": "flaky 任务", "workspace_id": "default"})
    t = wait_task(d["task"]["id"])
    record("失败重试(升级后重试成功)", t["state"] == "done" and attempts["n"] == 2
           and t.get("escalations", 0) >= 1,
           f"state={t['state']} attempts={attempts['n']} escalations={t.get('escalations')}")

    # 9 对话全链路 + 上下文/引擎/侧栏接口
    code, d = call("POST", "/chat", {"text": "帮我写一份周报", "workspace_id": "default"})
    t = wait_task(d["task"]["id"]) if d.get("task") else {}
    record("对话下发任务完成", t.get("state") == "done", t.get("state"))
    code, d = call("GET", "/context?workspace_id=default")
    record("上下文混合策略接口", code == 200 and "usage" in d
           and d["threshold_pct"] == 70, d.get("usage"))
    code, d = call("GET", "/engine/status?workspace_id=default")
    record("托管引擎只读接口", code == 200 and d["readonly"]
           and set(d) >= {"heartbeat", "queue", "patrol", "proactive"})
finally:
    srv.shutdown(); srv.server_close()

det = [r for r in results if r[3]]
passed = sum(1 for r in det if r[1])
print(f"\n确定性项 {passed}/{len(det)} 通过;全部 {sum(1 for r in results if r[1])}/{len(results)}")

if "--no-report" not in sys.argv:
    tz = datetime.timezone(datetime.timedelta(hours=8))
    now = datetime.datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")
    lines = ["# 常用任务实测报告", "",
             f"- 时间: {now} (北京时间)",
             "- 方式: `python3 tests/fulltest.py` 真起服务走 HTTP,临时目录隔离,标准库零依赖",
             "- 口径: 生图为 mock 供应商(无真实密钥);example.com 为真外网抓取,"
             "失败如实记录不判整体失败", "",
             "| 场景 | 结果 | 证据 |", "|---|---|---|"]
    for name, ok, detail, deterministic in results:
        mark = "✅ 通过" if ok else ("⚠️ 未通过(外网)" if not deterministic else "❌ 失败")
        lines.append(f"| {name} | {mark} | {detail.replace('|', '/')} |")
    lines += ["", f"确定性项 **{passed}/{len(det)}** 通过;"
              f"全部 {sum(1 for r in results if r[1])}/{len(results)}。", "",
              "## 已知边界(不冒充)", "",
              "- 上下文 token 用量为估算(CJK 约 1 字/token),非模型分词器真值;",
              "  压缩摘要为抽取式(逐条首句),原文保留可展开,非语义总结。",
              "- 托管引擎「主动跟进」为只读派生提示,不自动发送/执行。",
              "- 生图真实供应商未测(无密钥),mock 只证明调用/落盘/预览链路。",
              "- 前端为静态壳 + API 轮询/SSE,悬停/放大/圆环等交互以 UI 代码与",
              "  自测字符串断言为准,未做浏览器真机截图验收。", ""]
    out = os.path.join(ROOT, "docs", "full-test-report.md")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    open(out, "w", encoding="utf-8").write("\n".join(lines))
    print("报告已写", out)

sys.exit(0 if passed == len(det) else 1)
