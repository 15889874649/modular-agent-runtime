import os, json, re, urllib.request, urllib.error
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
class APIBrain:
    """第三方 LLM API 大脑适配器(OpenAI兼容 /chat/completions)。
    密钥只从环境变量读,不落盘。config: {base_url, model, api_key_env, timeout}"""
    def __init__(self, config): self.config = config; self.name = config.get("model", "api-brain")
    def decide(self, goal, context=None):
        key = os.environ.get(self.config.get("api_key_env", "AGENT_BRAIN_API_KEY"))
        if not key:
            return normalize_decision({"decision": "blocked",
                "required_approval": ["配置大脑API密钥环境变量"],
                "stop_condition": "无密钥", "uncertainties": ["未配置密钥,未调用"]})
        body = json.dumps({"model": self.config["model"], "messages": [
            {"role": "system", "content": "你是决策大脑,只输出JSON: decision,plan,requested_actions,required_approval,stop_condition,confidence,uncertainties"},
            {"role": "user", "content": json.dumps({"goal": goal, "context": context or {}}, ensure_ascii=False)}]}).encode()
        req = urllib.request.Request(self.config["base_url"].rstrip("/") + "/chat/completions", data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
        try:
            with urllib.request.urlopen(req, timeout=self.config.get("timeout", 120)) as r:
                txt = json.load(r)["choices"][0]["message"]["content"]
        except Exception as e:
            return normalize_decision({"decision": "blocked", "uncertainties": [f"大脑API调用失败: {str(e)[:200]}"]})
        return parse_decision_text(txt)
