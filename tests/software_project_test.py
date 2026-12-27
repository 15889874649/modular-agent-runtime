"""软件程序项目实测: 仓库环境真起服务走 HTTP。

两层口径,严格分开,不冒充:
A 自主层: 无供应商绑定(MockBrain+本地执行器)时,对话下发"写完整软件项目",
  看任务是否真产出多文件项目。预期如实暴露缺口。
B 工具链层: 操作者经平台 API(工作区域/shell/文件产物)生成多文件项目 ->
  运行测试 -> 测试抓到预埋 bug -> 修复 -> 复测 -> 打包 zip -> 上传产物 ->
  下载校验 sha256 -> 解包到干净目录复测+CLI 冒烟。
  B 证明平台工具链能支撑完整项目交付,不证明模型已能自主写项目:
  执行模型当前只有单次文本产出(ModelExecutor),无工具循环/多文件落盘协议。

用法: python3 tests/software_project_test.py [--no-report] [--package-out PATH]
退出码: B 层确定性项全过为 0;A 层缺口如实记录,不判 B 失败。
"""
import base64, datetime, hashlib, json, os, sys, tempfile, threading, time
import urllib.request as ur, urllib.error
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from agent_runtime.runtime import Runtime
from agent_runtime.memory import Memory
from agent_runtime.brain import MockBrain
from agent_runtime.adapters import Hands
from agent_runtime.hosted import WorkspaceStore
from agent_runtime.service import AgentService, make_server
from agent_runtime.shelltool import ShellTool

results = []  # (layer, name, ok, detail)

def record(layer, name, ok, detail=""):
    results.append((layer, name, bool(ok), str(detail)[:400]))
    print(("PASS " if ok else "FAIL ") + f"[{layer}] {name} " + str(detail)[:180])

# ---------------- 待生成的多文件项目(tasklite 任务管理 CLI) ----------------
# store.search 预埋 bug: 大小写敏感(需求为不敏感),由项目自带测试抓出后修复。
FILES = {
"pyproject.toml": '''[build-system]
requires = ["setuptools>=61"]
build-backend = "setuptools.build_meta"

[project]
name = "tasklite"
version = "0.1.0"
description = "本地任务管理 CLI(标准库零依赖)"
requires-python = ">=3.9"

[project.scripts]
tasklite = "tasklite.cli:main"

[tool.setuptools.packages.find]
where = ["src"]
''',
"README.md": '''# tasklite

本地任务管理 CLI,Python 标准库零依赖,JSON 文件持久化。

## 用法
```bash
PYTHONPATH=src python3 -m tasklite --db tasks.json add "写周报" --tag work
PYTHONPATH=src python3 -m tasklite --db tasks.json list
PYTHONPATH=src python3 -m tasklite --db tasks.json done 1
PYTHONPATH=src python3 -m tasklite --db tasks.json search 周报
PYTHONPATH=src python3 -m tasklite --db tasks.json stats
```

## 测试
```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
''',
".gitignore": "__pycache__/\n*.pyc\ntasks.json\n",
"src/tasklite/__init__.py": '"""tasklite: 本地任务管理。"""\n__version__ = "0.1.0"\n',
"src/tasklite/models.py": '''from dataclasses import dataclass, field, asdict

@dataclass
class Task:
    id: int
    title: str
    tag: str = ""
    done: bool = False

    def __post_init__(self):
        self.title = (self.title or "").strip()
        if not self.title:
            raise ValueError("标题不能为空")
        self.tag = (self.tag or "").strip()

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, d):
        return cls(id=int(d["id"]), title=d["title"],
                   tag=d.get("tag", ""), done=bool(d.get("done", False)))
''',
"src/tasklite/store.py": '''import json, os
from .models import Task

class TaskStore:
    """JSON 文件持久化的任务仓库。"""
    def __init__(self, path):
        self.path = path
        self._tasks = []
        self._next_id = 1
        if os.path.exists(path):
            data = json.load(open(path, encoding="utf-8"))
            self._tasks = [Task.from_dict(d) for d in data.get("tasks", [])]
            self._next_id = int(data.get("next_id", 1))

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"next_id": self._next_id,
                       "tasks": [t.to_dict() for t in self._tasks]},
                      f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def add(self, title, tag=""):
        t = Task(id=self._next_id, title=title, tag=tag)
        self._next_id += 1
        self._tasks.append(t)
        self._save()
        return t

    def list(self, status="all", tag=None):
        out = list(self._tasks)
        if status == "open":
            out = [t for t in out if not t.done]
        elif status == "done":
            out = [t for t in out if t.done]
        if tag:
            out = [t for t in out if t.tag == tag]
        return out

    def get(self, task_id):
        for t in self._tasks:
            if t.id == int(task_id):
                return t
        raise KeyError(f"任务不存在: {task_id}")

    def complete(self, task_id):
        t = self.get(task_id)
        t.done = True
        self._save()
        return t

    def delete(self, task_id):
        t = self.get(task_id)
        self._tasks.remove(t)
        self._save()
        return t

    def search(self, query):
        # 需求: 标题大小写不敏感子串搜索
        return [t for t in self._tasks if query in t.title]

    def stats(self):
        total = len(self._tasks)
        done = sum(1 for t in self._tasks if t.done)
        return {"total": total, "done": done, "open": total - done,
                "completion_rate": round(done / total, 4) if total else 0.0}
''',
"src/tasklite/cli.py": '''import argparse, sys
from .store import TaskStore

def _fmt(t):
    return f"[{'x' if t.done else ' '}] #{t.id} {t.title}" + (f" ({t.tag})" if t.tag else "")

def main(argv=None):
    ap = argparse.ArgumentParser(prog="tasklite")
    ap.add_argument("--db", default="tasks.json")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("add"); p.add_argument("title"); p.add_argument("--tag", default="")
    p = sub.add_parser("list"); p.add_argument("--status", default="all",
                                               choices=["all", "open", "done"])
    p.add_argument("--tag", default=None)
    p = sub.add_parser("done"); p.add_argument("id", type=int)
    p = sub.add_parser("delete"); p.add_argument("id", type=int)
    p = sub.add_parser("search"); p.add_argument("query")
    sub.add_parser("stats")
    a = ap.parse_args(argv)
    store = TaskStore(a.db)
    try:
        if a.cmd == "add":
            print(_fmt(store.add(a.title, a.tag)))
        elif a.cmd == "list":
            for t in store.list(a.status, a.tag):
                print(_fmt(t))
        elif a.cmd == "done":
            print(_fmt(store.complete(a.id)))
        elif a.cmd == "delete":
            print("deleted", _fmt(store.delete(a.id)))
        elif a.cmd == "search":
            for t in store.search(a.query):
                print(_fmt(t))
        elif a.cmd == "stats":
            s = store.stats()
            print(f"total={s['total']} done={s['done']} open={s['open']} "
                  f"rate={s['completion_rate']:.0%}")
    except (KeyError, ValueError) as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
''',
"src/tasklite/__main__.py": "from .cli import main\n\nif __name__ == \"__main__\":\n    raise SystemExit(main())\n",
"tests/test_store.py": '''import os, tempfile, unittest
from tasklite.store import TaskStore

class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "tasks.json")
        self.s = TaskStore(self.db)

    def test_add_and_persist(self):
        self.s.add("写周报", "work")
        again = TaskStore(self.db)
        self.assertEqual([t.title for t in again.list()], ["写周报"])

    def test_empty_title_rejected(self):
        with self.assertRaises(ValueError):
            self.s.add("   ")

    def test_complete_and_filter(self):
        a = self.s.add("A"); self.s.add("B")
        self.s.complete(a.id)
        self.assertEqual([t.title for t in self.s.list("done")], ["A"])
        self.assertEqual([t.title for t in self.s.list("open")], ["B"])

    def test_delete_and_missing(self):
        a = self.s.add("A")
        self.s.delete(a.id)
        self.assertEqual(self.s.list(), [])
        with self.assertRaises(KeyError):
            self.s.complete(999)

    def test_search_case_insensitive(self):
        self.s.add("Write Report")
        self.assertEqual(len(self.s.search("report")), 1)
        self.assertEqual(len(self.s.search("REPORT")), 1)

    def test_stats(self):
        a = self.s.add("A"); self.s.add("B"); self.s.complete(a.id)
        self.assertEqual(self.s.stats(),
                         {"total": 2, "done": 1, "open": 1,
                          "completion_rate": 0.5})

if __name__ == "__main__":
    unittest.main()
''',
"tests/test_cli.py": '''import io, os, tempfile, unittest
from contextlib import redirect_stdout
from tasklite.cli import main

class CliTest(unittest.TestCase):
    def setUp(self):
        self.db = os.path.join(tempfile.mkdtemp(), "tasks.json")

    def run_cli(self, *args):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(["--db", self.db, *args])
        return code, buf.getvalue()

    def test_add_list_done_stats(self):
        code, out = self.run_cli("add", "写周报", "--tag", "work")
        self.assertEqual(code, 0); self.assertIn("#1", out)
        code, out = self.run_cli("done", "1")
        self.assertIn("[x]", out)
        code, out = self.run_cli("stats")
        self.assertIn("total=1 done=1", out)
        self.assertIn("rate=100%", out)

    def test_search(self):
        self.run_cli("add", "Write Report")
        code, out = self.run_cli("search", "report")
        self.assertIn("Write Report", out)

    def test_missing_id_error_code(self):
        code, _ = self.run_cli("done", "999")
        self.assertEqual(code, 1)

if __name__ == "__main__":
    unittest.main()
''',
}

tmp = tempfile.mkdtemp(prefix="swproj-")
work = os.path.join(tmp, "work"); os.makedirs(work)
sandbox = os.path.join(tmp, "sandbox"); os.makedirs(sandbox)
hands = Hands(sandbox=sandbox)
# 与 build_service 默认一致: MockBrain + 本地执行器只写 goal txt
executor = lambda task, d: hands.write_file(f"task-{task.id}.txt",
                                            f"goal: {task.goal}\n")
svc = AgentService(Runtime(memory=Memory(os.path.join(tmp, "mem.db"))),
                   MockBrain(), executor=executor,
                   hosted=WorkspaceStore(os.path.join(tmp, "hosted.db")),
                   shell=ShellTool({"work_root": work}))
srv = make_server(svc, "127.0.0.1", 0)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"

def call(method, path, obj=None, raw=False):
    req = ur.Request(base + path, method=method,
                     data=json.dumps(obj).encode() if obj is not None else None,
                     headers={"Content-Type": "application/json"})
    try:
        with ur.urlopen(req, timeout=60) as r:
            body = r.read()
            return r.status, (body if raw else json.loads(body)), dict(r.headers)
    except ur.HTTPError as e:
        body = e.read()
        try:
            return e.code, (body if raw else json.loads(body)), dict(e.headers)
        except Exception:
            return e.code, body, dict(e.headers)

def shell(cmd, cwd=None, stdin=None, env=None):
    code, d, _ = call("POST", "/shell/run",
                      {"workspace_id": "default", "command": cmd,
                       "cwd": cwd or work, "stdin": stdin, "env": env,
                       "timeout": 120})
    return code, d

def wait_task(tid, timeout=20):
    deadline = time.time() + timeout
    d = {}
    while time.time() < deadline:
        _, d, _ = call("GET", f"/tasks/{tid}")
        if d["task"]["state"] in ("done", "failed", "stopped",
                                  "awaiting_approval"):
            return d["task"]
        time.sleep(0.1)
    return d.get("task", {})

package_out = None
if "--package-out" in sys.argv:
    package_out = sys.argv[sys.argv.index("--package-out") + 1]

try:
    code, d, _ = call("POST", "/work-area",
                      {"workspace_id": "default", "name": "软件项目实测区",
                       "path": work, "permission": "ask", "activate": True})
    record("B工具链", "工作区域配置", code == 201, work)

    # ---------- A 自主层: 对话下发写完整项目 ----------
    _, prov, _ = call("GET", "/providers?workspace_id=default")
    providers = prov.get("providers") or []
    bindings = prov.get("bindings") or []
    record("A自主", "仓库无供应商/模型绑定(自主前提缺失)",
           not providers and not bindings,
           f"providers={len(providers)} bindings={len(bindings)}")
    code, d, _ = call("POST", "/chat",
                      {"workspace_id": "default",
                       "text": "帮我写一个完整的软件程序项目:多文件任务管理CLI,"
                               "含测试,运行测试修bug并打包"})
    auto_task = wait_task(d["task"]["id"]) if d.get("task") else {}
    sandbox_files = sorted(os.listdir(sandbox))
    project_like = [f for f in sandbox_files
                    if f.endswith((".py", ".toml", ".zip"))]
    record("A自主", "对话下发后真产出多文件项目",
           bool(project_like),
           f"state={auto_task.get('state')} decision={auto_task.get('decision_model')} "
           f"executor={auto_task.get('executor_model')} sandbox={sandbox_files}")

    # ---------- B 工具链层: 生成多文件项目 ----------
    proj = os.path.join(work, "tasklite")
    code, d = shell(["mkdir", "-p", "tasklite/src/tasklite", "tasklite/tests"])
    record("B工具链", "建项目目录", d.get("ok"), d.get("command", ""))
    writer = ("import sys,os;p=sys.argv[1];os.makedirs(os.path.dirname(p),"
              "exist_ok=True);open(p,'w',encoding='utf-8').write(sys.stdin.read())")
    written = []
    for rel, content in FILES.items():
        code, d = shell(["python3", "-c", writer, os.path.join(proj, rel)],
                        stdin=content)
        if d.get("ok"):
            written.append(rel)
    on_disk = []
    for dirpath, _, names in os.walk(proj):
        for n in names:
            on_disk.append(os.path.relpath(os.path.join(dirpath, n), proj))
    record("B工具链", f"多文件项目生成({len(FILES)}文件)",
           sorted(written) == sorted(FILES) and sorted(on_disk) == sorted(FILES),
           ", ".join(sorted(on_disk)))
    total_lines = sum(c.count("\n") + 1 for c in FILES.values())
    record("B工具链", "项目规模(文件/行数)", len(FILES) >= 8 and total_lines >= 250,
           f"{len(FILES)} files, {total_lines} lines")

    # ---------- 运行测试: 预埋 bug 应被抓出 ----------
    env = {"PYTHONPATH": os.path.join(proj, "src")}
    code, d = shell(["python3", "-B", "-m", "unittest", "discover",
                     "-s", "tests", "-v"], cwd=proj, env=env)
    out1 = (d.get("stdout") or "") + (d.get("stderr") or "")
    record("B工具链", "首跑测试抓到预埋bug(search大小写)",
           not d.get("ok") and "test_search_case_insensitive" in out1
           and "FAIL" in out1,
           f"exit={d.get('exit_code')} " +
           next((ln for ln in out1.splitlines() if "FAIL:" in ln), "")[:120])

    # ---------- 修 bug 并复测 ----------
    fixer = ("p='src/tasklite/store.py';s=open(p,encoding='utf-8').read();"
             "old='return [t for t in self._tasks if query in t.title]';"
             "new='q=query.lower();return [t for t in self._tasks "
             "if q in t.title.lower()]';"
             "assert old in s,'patch target missing';"
             "open(p,'w',encoding='utf-8').write(s.replace(old,new));"
             "print('patched')")
    code, d = shell(["python3", "-c", fixer], cwd=proj)
    record("B工具链", "修复bug(补丁落盘)", d.get("ok") and "patched" in d.get("stdout", ""),
           d.get("stdout", "").strip())
    code, d = shell(["python3", "-B", "-m", "unittest", "discover",
                     "-s", "tests", "-v"], cwd=proj, env=env)
    out2 = (d.get("stdout") or "") + (d.get("stderr") or "")
    record("B工具链", "复测全过", d.get("ok") and "OK" in out2,
           next((ln for ln in out2.splitlines() if ln.startswith("Ran ")), "")
           + " / OK")

    # CLI 端到端冒烟
    smoke = ("import subprocess,sys,os,json;"
             "env=dict(os.environ,PYTHONPATH='src');"
             "r=lambda *a:subprocess.run([sys.executable,'-B','-m','tasklite',"
             "'--db','smoke.json',*a],capture_output=True,text=True,env=env);"
             "print(r('add','Write Report','--tag','work').stdout.strip());"
             "print(r('add','买牛奶').stdout.strip());"
             "print(r('done','1').stdout.strip());"
             "print('search:',r('search','report').stdout.strip());"
             "print(r('stats').stdout.strip())")
    code, d = shell(["python3", "-c", smoke], cwd=proj)
    sout = d.get("stdout", "")
    record("B工具链", "CLI冒烟(add/done/search/stats)",
           d.get("ok") and "search: [x] #1 Write Report" in sout
           and "total=2 done=1 open=1 rate=50%" in sout,
           " | ".join(sout.splitlines()))

    # ---------- 打包产物 ----------
    packer = ("import zipfile,os;"
              "z=zipfile.ZipFile('tasklite-0.1.0.zip','w',zipfile.ZIP_DEFLATED);"
              "[z.write(os.path.join(dp,f),os.path.relpath(os.path.join(dp,f),'.')) "
              "for dp,dn,fs in os.walk('tasklite') for f in fs "
              "if '__pycache__' not in dp and not f.endswith(('.pyc','.json'))];"
              "z.close();print('packed')")
    code, d = shell(["python3", "-c", packer], cwd=work)
    zip_path = os.path.join(work, "tasklite-0.1.0.zip")
    names = zipfile.ZipFile(zip_path).namelist() if os.path.exists(zip_path) else []
    record("B工具链", "打包zip(无pycache/数据文件)",
           d.get("ok") and len(names) == len(FILES)
           and not any("__pycache__" in n or n.endswith(".json") for n in names),
           f"{len(names)} entries, {os.path.getsize(zip_path) if names else 0}B")
    zip_bytes = open(zip_path, "rb").read()
    zip_sha = hashlib.sha256(zip_bytes).hexdigest()

    # 上传为任务产物并关联
    code, d, _ = call("POST", "/files",
                      {"workspace_id": "default", "name": "tasklite-0.1.0.zip",
                       "content_type": "application/zip",
                       "content_base64": base64.b64encode(zip_bytes).decode()})
    fid = (d.get("file") or {}).get("id")
    record("B工具链", "产物上传文件区", code == 201 and bool(fid),
           f"file_id={fid} size={(d.get('file') or {}).get('size')}")
    code, d, _ = call("POST", f"/tasks/{auto_task['id']}/artifacts",
                      {"file_id": fid, "role": "artifact"})
    record("B工具链", "产物关联任务", code == 201, f"task={auto_task['id']}")
    code, d, _ = call("GET", f"/tasks/{auto_task['id']}/artifacts")
    arts = d.get("artifacts") or []
    record("B工具链", "任务产物列表可查",
           any((a.get("file") or a).get("name") == "tasklite-0.1.0.zip"
               for a in arts), f"artifacts={len(arts)}")

    # 下载校验 + 解包干净目录复测
    code, body, headers = call("GET", f"/files/{fid}/download", raw=True)
    dl_sha = hashlib.sha256(body).hexdigest() if isinstance(body, bytes) else ""
    record("B工具链", "产物下载sha256一致",
           code == 200 and dl_sha == zip_sha,
           f"sha256={dl_sha[:16]}… header={headers.get('X-Content-Sha256','')[:16]}…")
    verify = os.path.join(work, "verify"); os.makedirs(verify, exist_ok=True)
    open(os.path.join(verify, "pkg.zip"), "wb").write(body)
    code, d = shell(["python3", "-c",
                     "import zipfile;zipfile.ZipFile('pkg.zip').extractall('.');"
                     "print('extracted')"], cwd=verify)
    vproj = os.path.join(verify, "tasklite")
    code, d = shell(["python3", "-B", "-m", "unittest", "discover",
                     "-s", "tests"], cwd=vproj,
                    env={"PYTHONPATH": os.path.join(vproj, "src")})
    vout = (d.get("stdout") or "") + (d.get("stderr") or "")
    record("B工具链", "解包干净目录复测全过",
           d.get("ok") and "OK" in vout,
           next((ln for ln in vout.splitlines() if ln.startswith("Ran ")), "")
           + " / OK")

    if package_out:
        os.makedirs(os.path.dirname(os.path.abspath(package_out)), exist_ok=True)
        open(package_out, "wb").write(zip_bytes)
        print("产物副本已写", package_out)
finally:
    srv.shutdown(); srv.server_close()

b = [r for r in results if r[0] == "B工具链"]
a = [r for r in results if r[0] == "A自主"]
b_pass = sum(1 for r in b if r[2])
print(f"\nB工具链 {b_pass}/{len(b)} 通过;A自主 {sum(1 for r in a if r[2])}/{len(a)}"
      "(含前提缺失确认,多文件产出项预期失败=缺口证据)")

if "--no-report" not in sys.argv:
    tz = datetime.timezone(datetime.timedelta(hours=8))
    now = datetime.datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")
    lines = ["# 软件程序项目实测报告", "",
             f"- 时间: {now} (北京时间)",
             "- 方式: `python3 tests/software_project_test.py` 真起服务走 HTTP,"
             "临时目录隔离,标准库零依赖",
             "- 项目: tasklite 任务管理 CLI(pyproject/README/包代码/CLI/单测)",
             "",
             "## 结论(两层口径,不混报)", "",
             f"- **工具链层 {b_pass}/{len(b)} 通过**: 工作区域+shell+文件产物"
             "能支撑多文件生成→测试→修 bug→打包→下载校验→解包复测。",
             "- **自主层未达标**: 仓库无供应商/模型绑定(MockBrain+本地执行器),"
             "对话下发只产出 goal txt,不产出项目文件;且执行模型当前只有"
             "单次文本产出(ModelExecutor 落单个 md),无工具循环/多文件落盘"
             "协议,即使绑真实模型也不能自主迭代写完整项目。需补: 执行模型"
             "工具调用循环(shell/文件读写)+多文件产物协议+测试失败回喂修复。",
             "",
             "| 层 | 场景 | 结果 | 证据 |", "|---|---|---|---|"]
    for layer, name, ok, detail in results:
        mark = "✅ 通过" if ok else "❌ 未通过"
        lines.append(f"| {layer} | {name} | {mark} | "
                     f"{detail.replace('|', '/')} |")
    lines += ["", "## 说明", "",
              "- 修 bug 为预埋 bug(search 大小写敏感)由项目自带测试抓出后"
              "打补丁复测,证明测试-修复闭环的工具链,不证明模型自主修复。",
              "- 打包排除 __pycache__/*.pyc/运行时 JSON;下载 sha256 与打包"
              "文件一致;解包到干净目录复测全过。", ""]
    out = os.path.join(ROOT, "docs", "software-project-test-report.md")
    open(out, "w", encoding="utf-8").write("\n".join(lines))
    print("报告已写", out)

sys.exit(0 if b_pass == len(b) else 1)
