#!/usr/bin/env python3
"""通用研究助手端到端示例: 知识查询 -> 大脑规划(mock) -> 手执行沙盒 -> 记忆候选确认。
真实LLM大脑换 config brain.type=api 并配环境变量密钥(未验证)。"""
import sys, os, json, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, ROOT)
from agent_runtime.runtime import Runtime
from agent_runtime.memory import Memory
from agent_runtime.knowledge import Knowledge
from agent_runtime.brain import MockBrain
from agent_runtime.store import TaskStore
from agent_runtime.adapters import Hands
def run(topic="organ", workdir=None):
    workdir = workdir or tempfile.mkdtemp()
    mem = Memory(os.path.join(workdir, "memory.db"))
    rt = Runtime(memory=mem, store=TaskStore(os.path.join(workdir, "tasks.db")))
    for kind, name in [("framework","runtime"),("brain","mock"),("knowledge","local-folder"),
                       ("memory","sqlite"),("eyes","metadata"),("ears","ffprobe"),
                       ("hands","sandbox-whitelist"),("tools","registry")]:
        rt.register_organ(kind, name)
    kb = Knowledge(); hits = kb.search(topic)
    ctx = rt.assemble_context(topic, knowledge=kb, memory=mem)
    hands = Hands(sandbox=os.path.join(workdir, "sandbox"))
    def executor(task, decision):
        body = f"# 研究报告: {topic}\n\n规划: {decision['plan']}\n\n知识命中 {len(hits)} 条:\n" + \
               "\n".join(f"- {h.get('title','')}" for h in hits) + "\n"
        return hands.write_file("research-report.md", body)
    t = rt.create_task(f"研究主题 {topic} 并写报告", budget_calls=5)
    r = rt.run_plan(t, MockBrain(), executor=executor, context=ctx, timeout_s=30)
    mid = mem.propose("finding", f"已完成 {topic} 研究报告", "research_assistant")
    mem.confirm(mid)
    return {"state": r["state"], "knowledge_hits": len(hits),
            "report": r["result"].get("path"), "memory_confirmed": len(mem.recall(topic)) > 0,
            "events": [e["type"] for e in rt.store.events(t.id)]}
if __name__ == "__main__":
    print(json.dumps(run(sys.argv[1] if len(sys.argv) > 1 else "organ"), ensure_ascii=False, indent=1))
