#!/usr/bin/env python3
"""CLI: run|status|organs|memory|knowledge|tools|demo|serve|workspace|schedule|device|learn"""
import sys, os, json, argparse
ROOT = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, ROOT)
from agent_runtime.runtime import Runtime
from agent_runtime.memory import Memory
from agent_runtime.knowledge import Knowledge
from agent_runtime.brain import MockBrain
from agent_runtime.store import TaskStore
from agent_runtime.adapters import MCPClient, Hands
from agent_runtime.hosted import WorkspaceStore, DEFAULT_WORKSPACE
def hosted(): return WorkspaceStore(os.path.join(ROOT, "data", "hosted.db"))
def current_workspace():
    f = os.path.join(ROOT, "data", "current_workspace.txt")
    return open(f).read().strip() if os.path.exists(f) else DEFAULT_WORKSPACE
def build():
    rt = Runtime(memory=Memory(os.path.join(ROOT, "data", "memory.db")),
                 store=TaskStore(os.path.join(ROOT, "data", "tasks.db")))
    for kind, name in [("framework","runtime"),("brain","mock"),("knowledge","local-folder"),
                       ("memory","sqlite"),("eyes","metadata"),("ears","ffprobe"),
                       ("hands","sandbox-whitelist"),("tools","registry")]:
        rt.register_organ(kind, name)
    return rt
def main():
    ap = argparse.ArgumentParser(prog="agent-runtime")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("run"); p.add_argument("goal", nargs="+"); p.add_argument("--budget", type=int, default=0, help="步数预算,0=不限(默认)")
    p.add_argument("--workspace", default=None)
    p = sub.add_parser("workspace"); p.add_argument("action", choices=["list","create","delete","switch","current"])
    p.add_argument("args", nargs="*")
    p = sub.add_parser("schedule"); p.add_argument("action", choices=["list","add","enable","disable","delete"])
    p.add_argument("args", nargs="*"); p.add_argument("--interval", type=float, default=3600)
    p.add_argument("--workspace", default=None)
    p = sub.add_parser("device"); p.add_argument("action", choices=["list","heartbeat"]); p.add_argument("args", nargs="*")
    p = sub.add_parser("learn"); p.add_argument("action", choices=["list"]); p.add_argument("--workspace", default=None)
    sub.add_parser("status"); sub.add_parser("organs"); sub.add_parser("demo"); sub.add_parser("tools")
    p = sub.add_parser("serve"); p.add_argument("--host", default="127.0.0.1"); p.add_argument("--port", type=int, default=8765)
    p = sub.add_parser("knowledge"); p.add_argument("query", nargs="?", default="")
    p.add_argument("--workspace", default=None); p.add_argument("--add", default=None, help="标题|正文")
    p = sub.add_parser("memory"); p.add_argument("action", choices=["list","propose","confirm","recall"])
    p.add_argument("args", nargs="*"); p.add_argument("--workspace", default=None)
    a = ap.parse_args()
    if a.cmd == "serve":
        from agent_runtime.service import build_service, serve
        serve(build_service(ROOT), a.host, a.port); return
    rt = build(); cmd = a.cmd or "demo"
    wid = getattr(a, "workspace", None) or current_workspace()
    out = lambda x: print(json.dumps(x, ensure_ascii=False, indent=1, default=str)[:4000])
    if cmd == "status":
        recovered = rt.recover()
        out({"organs": len(rt.registry.list()), "missing": rt.registry.missing_kinds(),
             "recovered_tasks": [{"id": t.id, "goal": t.goal, "state": t.state} for t in recovered],
             "health": rt.health()})
    elif cmd == "organs": out(rt.registry.list())
    elif cmd == "workspace":
        h = hosted()
        if a.action == "create": out(h.create_workspace(" ".join(a.args)))
        elif a.action == "delete": out(h.delete_workspace(a.args[0]))
        elif a.action == "switch":
            if not h.get_workspace(a.args[0]): out({"ok": False, "error": "空间不存在"})
            else:
                os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
                open(os.path.join(ROOT, "data", "current_workspace.txt"), "w").write(a.args[0])
                out({"current": a.args[0]})
        elif a.action == "current": out({"current": current_workspace()})
        else: out(h.list_workspaces())
    elif cmd == "schedule":
        h = hosted()
        if a.action == "add": out(h.add_schedule(wid, " ".join(a.args), a.interval))
        elif a.action in ("enable", "disable"): out(h.set_schedule_enabled(int(a.args[0]), a.action == "enable"))
        elif a.action == "delete": out(h.delete_schedule(int(a.args[0])))
        else: out(h.list_schedules(wid))
    elif cmd == "device":
        h = hosted()
        if a.action == "heartbeat": out(h.heartbeat(a.args[0], wid, a.args[1] if len(a.args) > 1 else ""))
        else: out(h.list_devices())
    elif cmd == "learn": out(hosted().learning_log(wid))
    elif cmd == "knowledge":
        if a.add:
            title, _, body = a.add.partition("|")
            out({"knowledge_id": hosted().add_knowledge(wid, title, body)})
        else: out(hosted().search_knowledge(wid, a.query) + Knowledge().search(a.query))
    elif cmd == "memory":
        if a.action == "propose": out({"candidate_id": rt.memory.propose("note", " ".join(a.args), "cli", workspace_id=wid)})
        elif a.action == "confirm": rt.memory.confirm(int(a.args[0])); out({"confirmed": a.args[0]})
        elif a.action == "recall": out(rt.memory.recall(" ".join(a.args), workspace_id=wid))
        else: out(rt.memory.recall("", only_confirmed=False, workspace_id=wid))
    elif cmd == "tools":
        c = MCPClient([sys.executable, os.path.join(ROOT, "examples", "example_mcp_server.py")])
        c.connect(); out(c.list_tools()); c.close()
    elif cmd == "run":
        hands = Hands(sandbox=os.path.join(ROOT, "sandbox"))
        t = rt.create_task(" ".join(a.goal), budget_calls=a.budget, workspace_id=wid)
        out(rt.run_plan(t, MockBrain(),
            executor=lambda task, d: hands.write_file("report.txt", f"goal: {task.goal}\n")))
    else:
        hands = Hands(sandbox=os.path.join(ROOT, "sandbox"))
        t = rt.create_task("通用闭环演示: 写一份报告到沙盒", budget_calls=5)
        out(rt.run_plan(t, MockBrain(),
            executor=lambda task, d: hands.write_file("report.txt", "hello from agent-runtime\n")))
if __name__ == "__main__": main()
