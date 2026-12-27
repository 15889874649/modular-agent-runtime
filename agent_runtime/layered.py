"""决策/执行分层(sol 设计落地): 决策模型出决策单,执行模型按单执行并回传,
执行失败升级回决策模型裁决重试(换方案)或停止。框架掌状态/预算/停损不变。

- 决策模型 = 大脑绑定(brain): 擅长决策的模型统一决策,只出单不直接执行
- 执行模型 = executor 绑定: 其他模型按决策单干活;未绑/复用时用决策模型
- 决策单 decision_sheet / 执行回传 execution_report 均落库可查(见 hosted)
"""
import json, os, time, uuid
from .brain import normalize_decision, parse_decision_text
from .http_util import request_with_retry, HttpRequestError
from .llm import call_llm

def model_label(cfg, fallback=""):
    if not cfg: return fallback
    name = cfg.get("provider_name") or ""
    model = cfg.get("model") or ""
    return f"{name} · {model}" if name and model else (model or name or fallback)

def make_decision_sheet(task, decision, round_no, kind="initial",
                        decision_model="", executor_model="", failure=None):
    """决策单: 决策模型一轮裁决的完整记录(初始/批准后/失败升级)。"""
    d = normalize_decision(decision)
    return {"id": "ds_" + uuid.uuid4().hex[:10], "task_id": task.id,
            "workspace_id": getattr(task, "workspace_id", "default"),
            "round": round_no, "kind": kind, "goal": task.goal,
            "decision": d["decision"], "plan": d["plan"],
            "requested_actions": d["requested_actions"],
            "required_approval": d["required_approval"],
            "stop_condition": d["stop_condition"],
            "confidence": d["confidence"], "uncertainties": d["uncertainties"],
            "decision_model": decision_model, "executor_model": executor_model,
            "failure": failure, "created": time.time()}

def make_execution_report(task, attempt, result, sheet_id="", executor_model=""):
    """执行回传: 执行模型一轮执行的结果回执(ok/产出/错误),供决策模型裁决。"""
    r = result if isinstance(result, dict) else {"ok": False, "error": str(result)}
    return {"id": "er_" + uuid.uuid4().hex[:10], "task_id": task.id,
            "workspace_id": getattr(task, "workspace_id", "default"),
            "attempt": attempt, "decision_sheet_id": sheet_id,
            "ok": bool(r.get("ok")), "note": str(r.get("note") or "")[:500],
            "error": str(r.get("error") or "")[:500],
            "path": r.get("path") or "", "executor_model": executor_model,
            "result": {k: v for k, v in r.items()
                       if k in ("ok", "note", "error", "path", "model",
                                "provider_name", "attempts", "output_chars", "tool_steps", "written_files")},
            "created": time.time()}

def parse_execution_text(txt):
    """执行模型输出容错解析: JSON {ok,note,output} 或纯文本(视为产出)。"""
    txt = (txt or "").strip()
    if not txt: return {"ok": False, "error": "执行模型返回空内容"}
    from .toolloop import looks_like_tool_call, humanize_result
    if looks_like_tool_call(txt):
        # 原始工具调用不是结果:如实失败,绝不把 JSON 露给用户
        return {"ok": False,
                "error": "执行模型只输出了工具调用、没有真正执行出结果,任务未完成,可重试。"}
    d = parse_decision_text(txt)
    # parse_decision_text 解析失败会给 blocked;先试直接 JSON
    try:
        obj = json.loads(txt[txt.index("{"):txt.rindex("}") + 1])
        if isinstance(obj, dict) and ("output" in obj or "note" in obj or "ok" in obj):
            return {"ok": bool(obj.get("ok", True)),
                    "note": humanize_result(str(obj.get("note") or ""))[:500],
                    "output": humanize_result(str(obj.get("output") or "")),
                    "error": (humanize_result(str(obj.get("error")))[:500] if obj.get("error") else "")}
    except Exception:
        pass
    if d.get("decision") == "blocked" and d.get("uncertainties"):
        return {"ok": True, "note": "执行产出(纯文本)", "output": humanize_result(txt)}
    return {"ok": True, "note": "执行产出", "output": humanize_result(txt)}

class ModelExecutor:
    """执行模型适配器(OpenAI 兼容): 按决策单执行,产出回传;不做决策。
    sink(task, filename, text)->dict 可选: 把产出落盘为任务产物文件。"""
    def __init__(self, config, sink=None, toolbox=None, max_steps=None, on_step=None):
        self.config = config; self.sink = sink
        self.toolbox = toolbox; self.max_steps = max_steps; self.on_step = on_step
        self.name = config.get("model", "executor")
        self.label = model_label(config, self.name)
    def _key(self):
        return self.config.get("api_key") or os.environ.get(
            self.config.get("api_key_env", "AGENT_EXECUTOR_API_KEY"))
    def __call__(self, task, decision):
        if not self._key():
            return {"ok": False, "model": self.name,
                    "error": "执行模型未配置密钥,未调用(先在设置里配置执行模型供应商)"}
        if self.toolbox is not None:
            return self._call_with_tools(task, decision)
        from .reasoning import effort_for
        try:
            txt,_,attempts,_ep = call_llm(self.config, [
                {"role": "system", "content":
                 "你是执行模型,只按决策单执行,不改决策。输出JSON:"
                 "{\"ok\":true,\"note\":\"一句话结果\",\"output\":\"完整产出\"};"
                 "做不到则 ok=false 并在 note 写明原因。"},
                {"role": "user", "content": json.dumps(
                    {"goal": task.goal, "decision_sheet": decision},
                    ensure_ascii=False)}], key=self._key(),
                effort=effort_for(self.config, task.goal, {"task": True}))
        except HttpRequestError as e:
            return {"ok": False, "model": self.name, "attempts": e.attempts,
                    "error": f"执行模型调用失败({e.attempts}次尝试): {str(e)[:400]}"}
        except Exception as e:
            return {"ok": False, "model": self.name,
                    "error": f"执行模型响应异常: {str(e)[:400]}"}
        out = parse_execution_text(txt)
        out.update({"model": self.name, "provider_name": self.config.get("provider_name", ""),
                    "attempts": attempts, "output_chars": len(out.get("output") or "")})
        if out["ok"] and self.sink and out.get("output"):
            try:
                saved = self.sink(task, f"task-{task.id}-result.md", out["output"])
                if isinstance(saved, dict) and saved.get("path"):
                    out["path"] = saved["path"]
            except Exception as e:
                out["note"] = (out.get("note") or "") + f"(产物落盘失败:{str(e)[:80]})"
        if not out.get("written_files") and out.get("output"):
            out["output_excerpt"] = out["output"][:6000]
        out.pop("output", None)  # 全文进产物文件,摘录供对话直接显示结果
        return out


    def _call_with_tools(self, task, decision):
        """工具循环执行: 多步调工具(写文件/跑测试/修bug)直到 done/停损。"""
        from .toolloop import run_tool_loop
        from .reasoning import effort_for
        attempts_box = [0]
        _streamed=[0]
        def _on_delta(delta):
            _streamed[0]+=len(delta or "")
            if self.on_step and _streamed[0] % 200 < len(delta or ""):
                try: self.on_step(task, {"kind":"model","phase":"streaming",
                    "summary":f"模型流式生成中…已收到 {_streamed[0]} 字"})
                except Exception: pass
        def call_model(messages):
            _streamed[0]=0
            txt, tool_calls, attempts, _ep = call_llm(
                self.config, messages, key=self._key(),
                effort=effort_for(self.config, task.goal, {"task": True}),
                want_tool_calls=True, on_delta=_on_delta)
            attempts_box[0] += attempts
            return txt or "", tool_calls
        try:
            out = run_tool_loop(call_model, task, decision, self.toolbox,
                                max_steps=self.max_steps,
                                on_step=(lambda rec: self.on_step(task, rec)) if self.on_step else None)
        except HttpRequestError as e:
            return {"ok": False, "model": self.name, "attempts": attempts_box[0],
                    "error": f"执行模型调用失败: {str(e)[:400]}"}
        except Exception as e:
            return {"ok": False, "model": self.name,
                    "error": f"工具循环异常: {str(e)[:400]}"}
        out.update({"model": self.name,
                    "provider_name": self.config.get("provider_name", ""),
                    "attempts": attempts_box[0],
                    "output_chars": len(out.get("output") or "")})
        if out.get("ok") and self.sink and out.get("output"):
            try:
                saved = self.sink(task, f"task-{task.id}-result.md", out["output"])
                if isinstance(saved, dict) and saved.get("path"):
                    out["path"] = saved["path"]
            except Exception as e:
                out["note"] = (out.get("note") or "") + f"(产物落盘失败:{str(e)[:80]})"
        if not out.get("written_files") and out.get("output"):
            out["output_excerpt"] = out["output"][:6000]
        out.pop("output", None)
        return out
