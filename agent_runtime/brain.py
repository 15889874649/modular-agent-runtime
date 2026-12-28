import os, json, re
from .http_util import request_with_retry, HttpRequestError
from .llm import call_llm, normalize_base_url
DECISION_KEYS = ["decision", "plan", "requested_actions", "required_approval",
                 "stop_condition", "confidence", "uncertainties"]
def normalize_decision(d):
    """把大脑输出补齐为统一决策结构,缺字段给安全默认值。"""
    if not isinstance(d, dict): d = {"decision": "blocked", "uncertainties": ["大脑输出非结构化"]}
    out = {"decision": d.get("decision", "proceed"), "plan": d.get("plan", []),
           "requested_actions": d.get("requested_actions", []),
           "required_approval": d.get("required_approval", []),
           "stop_condition": d.get("stop_condition", "目标完成或预算耗尽"),
           "confidence": d.get("confidence", 0), "uncertainties": d.get("uncertainties", [])}
    for k in ("verdict", "conclusion", "gaps"):  # 监督验收字段透传
        if d.get(k) not in (None, "", []): out[k] = d[k]
    return out
def parse_decision_text(txt):
    """容错解析: 纯JSON / ```json代码块 / 文本中夹JSON。"""
    txt = txt.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", txt, re.S)
    if m: txt = m.group(1).strip()
    try: return normalize_decision(json.loads(txt))
    except Exception:
        m = re.search(r"\{.*\}", txt, re.S)
        if m:
            try: return normalize_decision(json.loads(m.group(0)))
            except Exception: pass
    return normalize_decision({"decision": "blocked", "uncertainties": ["无法解析大脑输出", txt[:200]]})
class MockBrain:
    """离线 mock 大脑: 结构化决策,不花钱,用于自测/试跑。"""
    name = "mock"
    def decide(self, goal, context=None):
        return normalize_decision({"decision": "proceed",
            "plan": [f"理解目标:{goal}", "查知识与记忆", "调用工具执行", "客观检查后汇报"],
            "confidence": 0.5, "uncertainties": ["mock大脑,未接真实LLM"]})
    def review(self, goal, decision=None, report=None):
        return {"verdict": "accept", "conclusion": "", "gaps": [], "plan": [],
                "confidence": 0.5, "uncertainties": ["mock大脑验收"]}
    def reply(self, text, context=None, images=None, on_delta=None):
        return "收到。我先按对话理解："+text[:200]+"。需要我动手时直接说要做什么，我会自动转成任务。"
    def decide_stream(self, goal, context=None, on_delta=None):
        d = self.decide(goal, context)
        if on_delta: on_delta(json.dumps(d, ensure_ascii=False))
        d["attempts"] = 1; return d
class APIBrain:
    """第三方 LLM API 大脑适配器(OpenAI兼容 /chat/completions)。
    密钥只从环境变量读,不落盘。
    config: {base_url, model, api_key_env, timeout, max_retries(默认2), retry_backoff_s(默认0.5)}
    decide(): 429/5xx/连接错误指数退避重试,结果带 attempts。
    decide_stream(): SSE 流式,增量经 on_delta 回调,拼完后容错解析为决策;
    仅首字节前(连接/HTTP错误)重试,中途断流不重试(防重复生成),返回 blocked+partial。"""
    def __init__(self, config): self.config = config; self.name = config.get("model", "api-brain")
    def _key(self): return self.config.get("api_key") or os.environ.get(self.config.get("api_key_env", "AGENT_BRAIN_API_KEY"))
    def _no_key(self):
        d = normalize_decision({"decision": "blocked",
            "required_approval": ["配置大脑API密钥环境变量"],
            "stop_condition": "无密钥", "uncertainties": ["未配置密钥,未调用"]})
        d["attempts"] = 0; return d
    def _payload(self, goal, context, stream):
        extra=(self.config.get("extra") or {}).get("payload") or {}
        from .reasoning import effort_for
        eff=effort_for(self.config, goal, {"task": True})
        auto={"reasoning_effort":eff} if eff and "reasoning_effort" not in extra else {}
        return json.dumps({**extra,**auto,"model": self.config["model"], "stream": stream, "messages": [
            {"role": "system", "content": "你是部署在用户机器上的模块化Agent决策大脑,执行模型可通过工具操作工作区域文件/shell/浏览器;涉及本机操作就规划工具步骤,不要声称无法操作服务器;查宿主机环境/状态必须规划 shell 真跑命令拿实时输出,不许让用户自己执行命令。只输出JSON: decision,plan,requested_actions,required_approval,stop_condition,confidence,uncertainties"},
            {"role": "user", "content": json.dumps({"goal": goal, "context": context or {}}, ensure_ascii=False)}]}).encode()
    def _post(self, goal, context, stream):
        try:
            return self._post_once(goal, context, stream)
        except HttpRequestError as e:
            # 部分中转不认 reasoning_effort -> upstream forbidden/400,去掉重试一次
            if e.status in (403, 502) and not self.config.get("_no_reasoning"):
                self.config = {**self.config, "reasoning_effort": "off", "_no_reasoning": True}
                return self._post_once(goal, context, stream)
            raise
    def _post_once(self, goal, context, stream):
        return request_with_retry(
            normalize_base_url(self.config["base_url"]) + "/chat/completions",
            self._payload(goal, context, stream),
            {"Content-Type": "application/json",
             **{k:v for k,v in ((self.config.get("extra") or {}).get("headers") or {}).items()
                if k.lower()!="authorization"},
             "Authorization": f"Bearer {self._key()}"},
            timeout=self.config.get("timeout", 120),
            max_retries=self.config.get("max_retries", 2),
            backoff_s=self.config.get("retry_backoff_s", 0.5))
    def reply(self, text, context=None, images=None, on_delta=None):
        """images=[data_url...] 时图片直传大脑多模态(content parts),不经单独视觉描述;
        模型不支持图片被上游拒时去掉图片重试纯文本并如实标注,不说视觉未配置。"""
        if not self._key(): return "大脑模型尚未配置密钥，先在设置里配置供应商后我再正式回复。"
        from .reasoning import effort_for
        sys_msg={"role":"system","content":"你是部署在用户机器上的模块化 Agent，可通过任务工具循环操作工作区域文件、运行命令、抓网页；不要声称无法操作服务器，需要动手的事会转成任务执行。涉及宿主机实时环境/状态/配置/内存/磁盘等信息，不要凭记忆编数值、不要列命令让用户自己查、不要写待检测，这类请求应由工具真跑命令返回。用户发来图片时直接看图回答,不要说看不到图或视觉未配置。简洁中文回复；引用上下文优先。"}
        def _call(with_images):
            content=([{"type":"text","text":text}] +
                     [{"type":"image_url","image_url":{"url":u}} for u in images]
                     ) if with_images else text
            txt,_,_,_ep = call_llm(self.config, [sys_msg,
                {"role":"user","content":content}], key=self._key(),
                effort=effort_for(self.config, text), on_delta=on_delta)
            return txt
        try:
            return _call(bool(images))
        except Exception as e:
            if images:  # 多模态被拒:纯文本重试,结果如实标注没看成图
                try:
                    return _call(False) + "\n\n（注：图片已直传大脑模型，但上游拒绝了图片输入，上面是未看图的回复；可换支持多模态的模型再发一次。）"
                except Exception:
                    pass
            hint=""
            if isinstance(e,HttpRequestError) and e.status in (401,403,502):
                hint="（上游拒绝：已自动试 chat/completions 与 /responses、/v1 增删；仍拒多为密钥无此模型权限或模型名不在分组内，请在设置里测试连接看实际端点/换模型核对）"
            return f"大脑调用失败：{str(e)[:400]}{hint}"
    def decide(self, goal, context=None, on_delta=None):
        if not self._key(): return self._no_key()
        try:
            from .reasoning import effort_for
            txt,_,attempts,_ep = call_llm(self.config, [
                {"role":"system","content":"你是部署在用户机器上的模块化Agent决策大脑,执行模型可通过工具操作工作区域文件/shell/浏览器;涉及本机操作就规划工具步骤,不要声称无法操作服务器;查宿主机环境/状态必须规划 shell 真跑命令拿实时输出,不许让用户自己执行命令。只输出JSON: decision,plan,requested_actions,required_approval,stop_condition,confidence,uncertainties"},
                {"role":"user","content":json.dumps({"goal":goal,"context":context or {}},ensure_ascii=False)}],
                key=self._key(), effort=effort_for(self.config, goal, {"task": True}), on_delta=on_delta)
        except HttpRequestError as e:
            d = normalize_decision({"decision": "blocked",
                "uncertainties": [f"大脑API调用失败({e.attempts}次尝试): {str(e)[:400]}"]})
            d["attempts"] = e.attempts; return d
        except Exception as e:
            d = normalize_decision({"decision": "blocked", "uncertainties": [f"大脑API响应异常: {str(e)[:200]}"]})
            d["attempts"] = attempts; return d
        d = parse_decision_text(txt); d["attempts"] = attempts; return d
    def review(self, goal, decision=None, report=None):
        """监督验收:执行回传反馈大脑,大脑对照目标/决策单验收。
        verdict=accept 通过并给面向用户的 conclusion;revise 指出 gaps 并给
        修正 plan 打回执行模型;partial 部分完成。无密钥/调用失败如实 skipped,
        不冒充验收通过,也不因此把已完成任务判失败。"""
        if not self._key():
            return {"verdict": "skipped", "conclusion": "", "plan": [],
                    "gaps": ["大脑未配置密钥,未验收"]}
        try:
            from .reasoning import effort_for
            txt,_,_,_ep = call_llm(self.config, [
                {"role":"system","content":
                 "你是决策大脑,正在监督验收执行模型刚完成的工作。对照目标与决策单,"
                 "只依据执行回传的证据(产出/文件/步骤/验证)判断,不臆测没做的事。"
                 "只输出JSON:{\"verdict\":\"accept|revise|partial\","
                 "\"conclusion\":\"面向用户的一句话完成结论\","
                 "\"gaps\":[\"与目标的差距\"],\"plan\":[\"revise时打回执行的修正步骤\"],"
                 "\"confidence\":0到1}。证据不足以证明完成时 verdict=revise 并在 gaps 写明缺什么证据/产出。"},
                {"role":"user","content":json.dumps(
                    {"goal":goal,"decision_sheet":decision or {},
                     "execution_report":report or {}},ensure_ascii=False)[:12000]}],
                key=self._key(), effort=effort_for(self.config, goal, {"task": True}))
        except Exception as e:
            return {"verdict": "skipped", "conclusion": "", "plan": [],
                    "gaps": [f"大脑验收调用失败:{str(e)[:200]}"]}
        d = parse_decision_text(txt)
        verdict = str(d.get("verdict") or d.get("decision") or "").lower()
        if verdict not in ("accept", "revise", "partial"):
            return {"verdict": "skipped", "conclusion": "", "plan": [],
                    "gaps": ["大脑验收输出无法解析,未验收"]}
        return {"verdict": verdict, "conclusion": str(d.get("conclusion") or "")[:800],
                "gaps": [str(g)[:300] for g in (d.get("gaps") or [])][:10],
                "plan": d.get("plan") or [], "confidence": d.get("confidence", 0)}
    def decide_stream(self, goal, context=None, on_delta=None):
        """统一流式层:chat/responses SSE 增量 on_delta,端点回退同 decide。"""
        return self.decide(goal, context, on_delta=on_delta)
