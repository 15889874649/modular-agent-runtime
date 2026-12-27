"""真实模型用量账本(P2-01):只记供应商实际返回的 usage,缺失记未知。

- call_llm 每次成功调用后 record():有 usage 记数值+source=provider;
  无 usage 记 known=0(未知),绝不用步数/估算冒充 token,费用无可信价格不算。
- 归属经 contextvars:service 在任务/对话执行前 set_context(workspace,task,role),
  线程内决策/执行/闲聊调用自动归到该任务。
- sink 由 service 注册(hosted 落库);无 sink 时内存保留最近记录供自测/无托管模式。
"""
import contextvars, threading, time

_ctx = contextvars.ContextVar("usage_ctx", default={})
_sink = None
_mem = []
_lock = threading.Lock()

def set_context(workspace_id=None, task_id=None, role=None):
    cur = dict(_ctx.get() or {})
    if workspace_id is not None: cur["workspace_id"] = workspace_id
    if task_id is not None: cur["task_id"] = task_id
    if role is not None: cur["role"] = role
    return _ctx.set(cur)

def reset_context(token):
    try: _ctx.reset(token)
    except Exception: pass

def set_sink(fn):
    global _sink; _sink = fn

def normalize_usage(u):
    """chat(prompt/completion)与 responses(input/output)统一;无有效数值返回 None。"""
    if not isinstance(u, dict): return None
    def _n(*keys):
        for k in keys:
            v = u.get(k)
            if isinstance(v, (int, float)) and v >= 0: return int(v)
        return None
    inp = _n("prompt_tokens", "input_tokens")
    out = _n("completion_tokens", "output_tokens")
    total = _n("total_tokens")
    if total is None and inp is not None and out is not None: total = inp + out
    if inp is None and out is None and total is None: return None
    det_in = u.get("prompt_tokens_details") or u.get("input_tokens_details") or {}
    det_out = u.get("completion_tokens_details") or u.get("output_tokens_details") or {}
    cached = det_in.get("cached_tokens") if isinstance(det_in, dict) else None
    reasoning = det_out.get("reasoning_tokens") if isinstance(det_out, dict) else None
    return {"input_tokens": inp, "output_tokens": out, "total_tokens": total,
            "cached_tokens": int(cached) if isinstance(cached, (int, float)) else None,
            "reasoning_tokens": int(reasoning) if isinstance(reasoning, (int, float)) else None}

def record(model="", provider_name="", endpoint="", usage=None, role=None):
    ctx = dict(_ctx.get() or {})
    norm = normalize_usage(usage)
    rec = {"ts": time.time(), "workspace_id": ctx.get("workspace_id") or "default",
           "task_id": ctx.get("task_id") or "", "role": role or ctx.get("role") or "",
           "model": model or "", "provider_name": provider_name or "",
           "endpoint": endpoint or "", "known": 1 if norm else 0,
           "source": "provider" if norm else "unknown",
           **(norm or {"input_tokens": None, "output_tokens": None, "total_tokens": None,
                       "cached_tokens": None, "reasoning_tokens": None})}
    with _lock:
        _mem.append(rec); del _mem[:-500]
    if _sink:
        try: _sink(rec)
        except Exception: pass
    return rec

def recent(limit=100):
    with _lock: return list(_mem[-limit:])

def summarize(records):
    known = [r for r in records if r.get("known")]
    def _sum(k): return sum(r.get(k) or 0 for r in known)
    return {"calls": len(records), "known_calls": len(known),
            "unknown_calls": len(records) - len(known),
            "input_tokens": _sum("input_tokens") if known else None,
            "output_tokens": _sum("output_tokens") if known else None,
            "total_tokens": _sum("total_tokens") if known else None,
            "cached_tokens": _sum("cached_tokens") if known else None,
            "source": "provider" if known else "unknown",
            "cost": None, "cost_note": "无可信价格依据,不展示费用"}
