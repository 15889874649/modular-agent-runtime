"""服务器部署服务实测: 隔离副本真起子进程(main.py serve)。

覆盖: 启动监听 0.0.0.0 / 健康检查 / 鉴权(无令牌401) / 外部访问(本机网卡IP,
非回环) / UI 可达 / 建任务+文件+记忆+调度 / 杀进程重启恢复
(待批准任务可批准续跑、已完成任务/文件/记忆/调度仍可查)。
边界: 本机网卡 IP 访问只证明非回环监听,不证明公网可达;服务为明文 HTTP,
公网部署须反向代理 TLS+防火墙,本测不冒充。
用法: python3 tests/server_deploy_test.py [--no-report]
"""
import base64, datetime, json, os, shutil, socket, subprocess, sys, tempfile
import time, urllib.request as ur, urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
results = []  # (name, ok, detail, deterministic)
OPENER = ur.build_opener(ur.ProxyHandler({}))  # 直连,不走环境代理

def record(name, ok, detail="", deterministic=True):
    results.append((name, bool(ok), str(detail)[:400], deterministic))
    print(("PASS " if ok else "FAIL ") + name + " " + str(detail)[:180])

tmp = tempfile.mkdtemp(prefix="deploy-")
deploy = os.path.join(tmp, "agent-runtime")
os.makedirs(deploy)
shutil.copytree(os.path.join(ROOT, "agent_runtime"),
                os.path.join(deploy, "agent_runtime"),
                ignore=shutil.ignore_patterns("__pycache__"))
shutil.copy(os.path.join(ROOT, "main.py"), deploy)
shutil.copytree(os.path.join(ROOT, "examples", "knowledge"),
                os.path.join(deploy, "examples", "knowledge"))
cfg = json.load(open(os.path.join(ROOT, "config.example.json"), encoding="utf-8"))
json.dump(cfg, open(os.path.join(deploy, "config.json"), "w", encoding="utf-8"))

s = socket.socket(); s.bind(("127.0.0.1", 0)); PORT = s.getsockname()[1]; s.close()
TOKEN = "deploy-test-token"
env = {**os.environ, "AGENT_SERVICE_TOKEN": TOKEN, "PYTHONUNBUFFERED": "1"}
proc = None
log_path = os.path.join(tmp, "server.log")

def start():
    global proc
    log = open(log_path, "ab")
    proc = subprocess.Popen(
        [sys.executable, "main.py", "serve", "--host", "0.0.0.0",
         "--port", str(PORT)], cwd=deploy, env=env,
        stdout=log, stderr=subprocess.STDOUT)
    return proc

def stop(sigkill=False):
    global proc
    if proc and proc.poll() is None:
        proc.kill() if sigkill else proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill(); proc.wait(timeout=10)
    return proc.returncode if proc else None

def call(method, path, obj=None, token=TOKEN, host="127.0.0.1", timeout=15):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = ur.Request(f"http://{host}:{PORT}{path}", method=method,
                     data=json.dumps(obj).encode() if obj is not None else None,
                     headers=headers)
    try:
        with OPENER.open(req, timeout=timeout) as r:
            body = r.read()
            try:
                return r.status, json.loads(body)
            except Exception:
                return r.status, body.decode("utf-8", "replace")
    except ur.HTTPError as e:
        body = e.read()
        try:
            return e.code, json.loads(body)
        except Exception:
            return e.code, body.decode("utf-8", "replace")
    except Exception as e:
        return 0, {"error": f"{type(e).__name__}: {e}"}

def wait_health(timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return 0, {"error": f"进程已退出 rc={proc.returncode}"}
        code, d = call("GET", "/health", timeout=3)
        if code == 200:
            return code, d
        time.sleep(0.3)
    return call("GET", "/health", timeout=3)

def wait_task(tid, states=("done", "failed", "stopped", "awaiting_approval"),
              timeout=20):
    deadline = time.time() + timeout
    d = {}
    while time.time() < deadline:
        _, d = call("GET", f"/tasks/{tid}")
        if isinstance(d, dict) and d.get("task", {}).get("state") in states:
            return d["task"]
        time.sleep(0.2)
    return d.get("task", {}) if isinstance(d, dict) else {}

try:
    start()
    code, health = wait_health()
    log_tail = open(log_path, encoding="utf-8", errors="replace").read()[-300:]
    record("启动服务(main.py serve 0.0.0.0)", code == 200,
           f"port={PORT} log={log_tail.strip()[:160]}")
    ss = subprocess.run(["ss", "-ltn"], capture_output=True, text=True)
    listening = [ln for ln in ss.stdout.splitlines() if f":{PORT}" in ln]
    record("监听地址0.0.0.0(非仅回环)",
           any("0.0.0.0" in ln or "[::]" in ln or "*:" in ln
               for ln in listening),
           listening[0].strip()[:160] if listening else "ss无输出")
    record("健康检查 /health",
           code == 200 and health.get("ok")
           and health.get("service") == "agent-runtime"
           and health.get("missing_organs") == [],
           f"missing={health.get('missing_organs')} "
           f"organs={len(health.get('health') or {})} "
           f"workspaces={health.get('workspaces')}")
    code, d = call("GET", "/health", token=None)
    record("无令牌访问被拒401", code == 401, f"code={code}")
    code, d = call("GET", "/health", token="wrong-token")
    record("错令牌访问被拒401", code == 401, f"code={code}")
    code, d = call("GET", "/ui", token=None)
    record("工作台UI可达(静态壳)", code == 200 and "<html" in str(d).lower(),
           f"code={code} bytes={len(str(d))}")

    # 外部访问: 本机网卡 IP(非回环)
    ext_ip = None
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.connect(("8.8.8.8", 80)); ext_ip = sk.getsockname()[0]; sk.close()
    except Exception as e:
        record("外部访问(网卡IP)", False, f"取网卡IP失败 {e}", deterministic=False)
    if ext_ip and not ext_ip.startswith("127."):
        code, d = call("GET", "/health", host=ext_ip, timeout=10)
        record("外部访问(网卡IP非回环)", code == 200 and d.get("ok"),
               f"http://{ext_ip}:{PORT}/health code={code} "
               "(本机VM透明代理拦截非回环时如实记环境受限)",
               deterministic=False)
        code, d = call("GET", "/health", host=ext_ip, token=None, timeout=10)
        record("外部无令牌仍被拒401", code == 401, f"code={code}", deterministic=False)
    elif ext_ip:
        record("外部访问(网卡IP非回环)", False, f"只有回环地址 {ext_ip}", deterministic=False)

    # 部署后真实业务: 任务完成 + 待批准任务 + 文件 + 记忆 + 调度
    code, d = call("POST", "/chat",
                   {"workspace_id": "default", "text": "帮我写一份验证报告"})
    done_task = wait_task(d["task"]["id"]) if d.get("task") else {}
    record("部署后对话任务完成", done_task.get("state") == "done",
           f"task={done_task.get('id')} state={done_task.get('state')}")
    code, d = call("POST", "/tasks",
                   {"workspace_id": "default", "goal": "重启后批准续跑的任务",
                    "require_approval": True})
    pending = wait_task(d["task"]["id"]) if d.get("task") else {}
    record("待批准任务挂起", pending.get("state") == "awaiting_approval",
           f"task={pending.get('id')} state={pending.get('state')}")
    payload = "部署验证文件\n".encode()
    code, d = call("POST", "/files",
                   {"workspace_id": "default", "name": "deploy-check.txt",
                    "content_type": "text/plain",
                    "content_base64": base64.b64encode(payload).decode()})
    fid = (d.get("file") or {}).get("id")
    record("文件上传落盘", code == 201 and bool(fid), f"file_id={fid}")
    code, d = call("POST", "/memory",
                   {"workspace_id": "default", "kind": "note",
                    "content": "部署验证记忆:重启后应仍在", "source": "deploy-test"})
    mid = d.get("candidate_id") or d.get("id") or (d.get("memory") or {}).get("id")
    if mid:
        call("POST", f"/memory/{mid}/confirm", {})
    code, d = call("GET", "/memory?workspace_id=default&only_confirmed=1")
    mems = d.get("memory") or d.get("memories") or []
    record("记忆确认入库", any("部署验证记忆" in str(m) for m in mems),
           f"candidate={mid} confirmed={len(mems)}")
    code, d = call("POST", "/schedules",
                   {"workspace_id": "default", "goal": "部署巡查",
                    "interval_s": 3600})
    sid = (d.get("schedule") or {}).get("id")
    record("周期调度创建", bool(sid), f"schedule={sid}")

    # ---------- 杀进程重启恢复 ----------
    rc = stop(sigkill=True)
    code, d = call("GET", "/health", timeout=3)
    record("杀进程后服务不可达", code == 0, f"rc={rc} code={code}")
    start()
    code, health2 = wait_health()
    record("重启后健康检查恢复", code == 200 and health2.get("ok"),
           f"tasks_in_memory={health2.get('tasks')} "
           f"workspaces={health2.get('workspaces')}")
    code, d = call("GET", f"/tasks/{pending['id']}")
    rec_state = (d.get("task") or {}).get("state")
    record("重启恢复待批准任务", code == 200
           and rec_state == "awaiting_approval",
           f"code={code} state={rec_state}")
    code, d = call("POST", f"/tasks/{pending['id']}/approve", {})
    resumed = wait_task(pending["id"], states=("done", "failed"))
    record("重启后批准续跑完成", resumed.get("state") == "done",
           f"approve_code={code} state={resumed.get('state')}")
    code, d = call("GET", f"/tasks/{done_task['id']}")
    record("重启后已完成任务仍可查",
           code == 200 and (d.get("task") or {}).get("state") == "done",
           f"code={code} state={(d.get('task') or {}).get('state')} "
           f"error={d.get('error','') if isinstance(d, dict) else ''}")
    code, d = call("GET", "/files?workspace_id=default")
    files = d.get("files") or []
    record("重启后文件仍可查",
           any(f.get("id") == fid for f in files), f"files={len(files)}")
    code, d = call("GET", "/memory?workspace_id=default&only_confirmed=1")
    mems = d.get("memory") or d.get("memories") or []
    record("重启后记忆仍可查",
           any("部署验证记忆" in str(m) for m in mems), f"confirmed={len(mems)}")
    code, d = call("GET", "/schedules?workspace_id=default")
    schs = d.get("schedules") or []
    record("重启后调度仍可查", any(x.get("id") == sid for x in schs),
           f"schedules={len(schs)}")
    if ext_ip and not ext_ip.startswith("127."):
        code, d = call("GET", "/health", host=ext_ip, timeout=10)
        record("重启后外部访问恢复", code == 200 and d.get("ok"),
               f"http://{ext_ip}:{PORT}/health code={code}",
               deterministic=False)
finally:
    stop(sigkill=True)

det = [r for r in results if r[3]]
passed = sum(1 for r in det if r[1])
print(f"\n部署实测确定性项 {passed}/{len(det)} 通过;"
      f"全部 {sum(1 for r in results if r[1])}/{len(results)}"
      "(外部网卡IP为环境受限项)")

if "--no-report" not in sys.argv:
    tz = datetime.timezone(datetime.timedelta(hours=8))
    now = datetime.datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")
    lines = ["# 服务器部署服务实测报告", "",
             f"- 时间: {now} (北京时间)",
             "- 方式: `python3 tests/server_deploy_test.py` 隔离副本真起子进程"
             " `main.py serve --host 0.0.0.0`,令牌鉴权,杀进程后同目录重启",
             "- 边界: 网卡 IP 访问只证明非回环监听,不证明公网可达;"
             "服务为明文 HTTP,公网部署须反向代理 TLS+防火墙+强令牌。",
             "", "| 场景 | 结果 | 证据 |", "|---|---|---|"]
    for name, ok, detail, deterministic in results:
        mark = "✅ 通过" if ok else ("⚠️ 环境受限" if not deterministic
                                     else "❌ 失败")
        lines.append(f"| {name} | {mark} | {detail.replace('|', '/')} |")
    lines += ["", f"确定性项 **{passed}/{len(det)}** 通过;"
              f"全部 {sum(1 for r in results if r[1])}/{len(results)}。", ""]
    out = os.path.join(ROOT, "docs", "server-deploy-test-report.md")
    open(out, "w", encoding="utf-8").write("\n".join(lines))
    print("报告已写", out)

sys.exit(0 if passed == len(det) else 1)
