#!/usr/bin/env python3
"""CLI: run|status|organs|memory|knowledge|tools|demo"""
import sys, os, json, argparse
ROOT = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, ROOT)
from agent_runtime.runtime import Runtime
from agent_runtime.memory import Memory
from agent_runtime.knowledge import Knowledge
from agent_runtime.brain import MockBrain
from agent_runtime.store import TaskStore
from agent_runtime.adapters import MCPClient, Hands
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
    p = sub.add_parser("run"); p.add_argument("goal", nargs="+"); p.add_argument("--budget", type=int, default=5)
    sub.add_parser("status"); sub.add_parser("organs"); sub.add_parser("demo"); sub.add_parser("tools")
    p = sub.add_parser("serve"); p.add_argument("--host", default="127.0.0.1"); p.add_argument("--port", type=int, default=8765)
    p = sub.add_parser("knowledge"); p.add_argument("query", nargs="?", default="")
    p = sub.add_parser("memory"); p.add_argument("action", choices=["list","propose","confirm","recall"])
    p.add_argument("args", nargs="*")
    a = ap.parse_args()
    if a.cmd == "serve":
        from agent_runtime.service import build_service, serve
        serve(build_service(ROOT), a.host, a.port); return
    rt = build(); cmd = a.cmd or "demo"
    out = lambda x: print(json.dumps(x, ensure_ascii=False, indent=1, default=str)[:4000])
    if cmd == "status":
        recovered = rt.recover()
        out({"organs": len(rt.registry.list()), "missing": rt.registry.missing_kinds(),
             "recovered_tasks": [{"id": t.id, "goal": t.goal, "state": t.state} for t in recovered],
             "health": rt.health()})
    elif cmd == "organs": out(rt.registry.list())
    elif cmd == "knowledge": out(Knowledge().search(a.query))
    elif cmd == "memory":
        if a.action == "propose": out({"candidate_id": rt.memory.propose("note", " ".join(a.args), "cli")})
        elif a.action == "confirm": rt.memory.confirm(int(a.args[0])); out({"confirmed": a.args[0]})
        elif a.action == "recall": out(rt.memory.recall(" ".join(a.args)))
        else: out(rt.memory.recall("", only_confirmed=False))
    elif cmd == "tools":
        c = MCPClient([sys.executable, os.path.join(ROOT, "examples", "example_mcp_server.py")])
        c.connect(); out(c.list_tools()); c.close()
    elif cmd == "run":
        hands = Hands(sandbox=os.path.join(ROOT, "sandbox"))
        t = rt.create_task(" ".join(a.goal), budget_calls=a.budget)
        out(rt.run_plan(t, MockBrain(),
            executor=lambda task, d: hands.write_file("report.txt", f"goal: {task.goal}\n")))
    else:
        hands = Hands(sandbox=os.path.join(ROOT, "sandbox"))
        t = rt.create_task("通用闭环演示: 写一份报告到沙盒", budget_calls=5)
        out(rt.run_plan(t, MockBrain(),
            executor=lambda task, d: hands.write_file("report.txt", "hello from agent-runtime\n")))
if __name__ == "__main__": main()
