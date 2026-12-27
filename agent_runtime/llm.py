"""OpenAI 兼容 LLM 调用统一层:路径归一 + 端点回退。

部署实测问题(2026-12-27):配供应商后大脑 502 upstream forbidden。
排查结论:仓库此前只打 {base_url}/chat/completions 一条路——
1) base_url 没带 /v1(如 https://ai.tkapi.site)时路径直接错位;
2) 部分中转对新模型只开 /responses,chat/completions 回 403/502 forbidden;
3) reasoning_effort 部分上游不认。
本层按序尝试并记住可用端点(进程内缓存),失败如实抛最后错误并带尝试轨迹:
  chat/completions(带强度) -> chat/completions(去强度) -> /responses
  base 候选:归一后主路径 -> /v1 增删的备选路径
只对 400/403/404/405/502 做端点回退;401 不回退(密钥问题,换端点没用)。
"""
import json, os
from urllib.parse import urlparse, urlunparse
from .http_util import request_with_retry, HttpRequestError

_SUFFIXES = ("/chat/completions", "/responses", "/models", "/images/generations",
             "/audio/transcriptions")
_FALLBACK_STATUS = (400, 403, 404, 405, 502)
_endpoint_cache = {}  # (base_url, model) -> "chat"|"responses" 已验证可用端点

def normalize_base_url(base_url):
    """剥掉误填的端点后缀;无路径时补 /v1(OpenAI 兼容中转通行形态)。"""
    u = urlparse((base_url or "").strip())
    path = (u.path or "").rstrip("/")
    for suf in _SUFFIXES:
        if path.endswith(suf):
            path = path[: -len(suf)].rstrip("/")
            break
    if not path:
        path = "/v1"
    return urlunparse((u.scheme, u.netloc, path, "", "", ""))

def base_candidates(base_url):
    """主候选 + /v1 增删备选(去重保序)。"""
    primary = normalize_base_url(base_url)
    out = [primary]
    u = urlparse(primary)
    if u.path.endswith("/v1"):
        alt_path = u.path[: -len("/v1")] or ""
        out.append(urlunparse((u.scheme, u.netloc, alt_path, "", "", "")))
    else:
        out.append(primary + "/v1")
    seen, uniq = set(), []
    for b in out:
        if b not in seen:
            seen.add(b); uniq.append(b)
    return uniq

def _headers(config, key):
    extra = (config.get("extra") or {}).get("headers") or {}
    return {"Content-Type": "application/json",
            **{k: v for k, v in extra.items() if k.lower() != "authorization"},
            "Authorization": f"Bearer {key}"}

def _extra_payload(config):
    return dict((config.get("extra") or {}).get("payload") or {})

def extract_chat_text(data):
    msg = data["choices"][0]["message"]
    content = msg.get("content") or ""
    if isinstance(content, list):
        content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
    return content, msg.get("tool_calls")

def extract_responses_text(data):
    if isinstance(data.get("output_text"), str) and data["output_text"]:
        return data["output_text"]
    parts = []
    for item in data.get("output") or []:
        if not isinstance(item, dict):
            continue
        for c in item.get("content") or []:
            if isinstance(c, dict) and isinstance(c.get("text"), str):
                parts.append(c["text"])
    return "".join(parts)

def _chat_payload(config, messages, effort, stream=False):
    extra = _extra_payload(config)
    auto = {"reasoning_effort": effort} if effort and "reasoning_effort" not in extra else {}
    payload = {**extra, **auto, "model": str(config["model"]).strip(),
            "stream": stream, "messages": messages}
    if stream and "stream_options" not in payload:
        payload["stream_options"] = {"include_usage": True}  # 流式也要真实用量
    return payload

def _responses_messages(messages):
    """chat 格式 content parts -> responses 格式(text->input_text,image_url->input_image)。"""
    out = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            parts = []
            for p in c:
                if not isinstance(p, dict):
                    continue
                if p.get("type") == "text":
                    parts.append({"type": "input_text", "text": p.get("text", "")})
                elif p.get("type") == "image_url":
                    url = (p.get("image_url") or {}).get("url", "")
                    if url:
                        parts.append({"type": "input_image", "image_url": url})
                else:
                    parts.append(p)
            out.append({**m, "content": parts})
        else:
            out.append(m)
    return out

def _responses_payload(config, messages, effort, stream=True):
    extra = _extra_payload(config)
    # chat 专属字段不带进 responses;reasoning_effort 转 reasoning.effort
    for k in ("reasoning_effort", "max_tokens", "max_completion_tokens"):
        extra.pop(k, None)
    payload = {**extra, "model": str(config["model"]).strip(), "stream": stream,
               "input": _responses_messages(messages)}
    if effort:
        payload["reasoning"] = {"effort": effort}
    return payload


def _merge_tool_calls(acc, deltas):
    """chat 流式 tool_calls 增量按 index 拼装(id/name/arguments 分片)。"""
    for d in deltas or []:
        if not isinstance(d, dict): continue
        idx = d.get("index", len(acc))
        while len(acc) <= idx: acc.append({"id": "", "type": "function",
                                           "function": {"name": "", "arguments": ""}})
        cur = acc[idx]
        if d.get("id"): cur["id"] = d["id"]
        if d.get("type"): cur["type"] = d["type"]
        fn = d.get("function") or {}
        if fn.get("name"): cur["function"]["name"] += fn["name"]
        if fn.get("arguments"): cur["function"]["arguments"] += fn["arguments"]
    return acc

def _read_stream(resp, kind, on_delta=None):
    """读 SSE 流(chat delta / responses output_text.delta)拼全文;
    上游忽略 stream 直接回 JSON 时同样兼容。返回 (text, tool_calls)。"""
    ctype = ""
    try: ctype = (resp.headers.get("Content-Type") or "").lower()
    except Exception: pass
    parts, tool_calls, saw_sse, usage = [], [], False, None
    for raw in resp:
        line = raw.decode("utf-8", "replace").strip() if isinstance(raw, (bytes, bytearray)) else str(raw).strip()
        if not line: continue
        if line.startswith("event:"): saw_sse = True; continue
        if line.startswith("data:"):
            saw_sse = True
            data = line[5:].strip()
            if data == "[DONE]": break
        elif saw_sse:
            continue
        else:
            data = line  # 非 SSE:整行 JSON(可能多行,逐行尝试)
        try: obj = json.loads(data)
        except Exception: continue
        if not isinstance(obj, dict): continue
        if isinstance(obj.get("usage"), dict): usage = obj["usage"]
        _resp = obj.get("response")
        if isinstance(_resp, dict) and isinstance(_resp.get("usage"), dict):
            usage = _resp["usage"]
        delta_text = ""
        if kind == "chat":
            choices = obj.get("choices") or []
            if choices and isinstance(choices[0], dict):
                ch = choices[0]
                delta = ch.get("delta") or ch.get("message") or {}
                c = delta.get("content") or ""
                if isinstance(c, list):
                    c = "".join(x.get("text", "") for x in c if isinstance(x, dict))
                delta_text = c if isinstance(c, str) else ""
                _merge_tool_calls(tool_calls, delta.get("tool_calls"))
        else:
            t = obj.get("type") or ""
            if t == "response.output_text.delta":
                delta_text = obj.get("delta") or ""
            elif t in ("response.completed", "response.done") and not parts:
                delta_text = extract_responses_text(obj.get("response") or {})
            elif isinstance(obj.get("output_text"), str) and obj["output_text"] and not parts:
                delta_text = obj["output_text"]
            elif obj.get("output") and not parts:
                delta_text = extract_responses_text(obj)
        if delta_text:
            parts.append(delta_text)
            if on_delta:
                try: on_delta(delta_text)
                except Exception: pass
    return "".join(parts), (tool_calls or None), usage

def call_llm(config, messages, key=None, effort=None, want_tool_calls=False,
             stream=True, on_delta=None, on_usage=None):
    """流式调用(默认 stream=true SSE,增量经 on_delta 回调),返回
    (text, tool_calls, attempts, endpoint)。上游拒流式/回空时自动回退
    非流式再换端点;config extra.payload.stream=false 可关。
    endpoint 如 'chat:/v1/chat/completions',供诊断如实标注实际走通的路。"""
    key = key or config.get("api_key") or os.environ.get(
        config.get("api_key_env", "AGENT_BRAIN_API_KEY"))
    model = str(config.get("model") or "").strip()
    if not model:
        raise HttpRequestError("未配置模型名,未调用", status=None, attempts=0)
    headers = {**_headers(config, key), "Accept": "text/event-stream, application/json"}
    if (_extra_payload(config).get("stream") is False): stream = False
    timeout = config.get("timeout", 120)
    cached = _endpoint_cache.get((config.get("base_url"), model))
    attempts, last_err, trail = 0, None, []
    for base in base_candidates(config.get("base_url")):
        plan = []
        if cached == "responses":
            plan = [("responses", effort), ("chat", None)]
        else:
            plan = [("chat", effort)]
            if effort:
                plan.append(("chat", None))
            plan.append(("responses", effort))
            if effort:
                plan.append(("responses", None))
        for kind, eff in plan:
          for use_stream in ((True, False) if stream else (False,)):
            url = base + ("/chat/completions" if kind == "chat" else "/responses")
            payload = (_chat_payload(config, messages, eff, stream=use_stream) if kind == "chat"
                       else _responses_payload(config, messages, eff, stream=use_stream))
            try:
                resp, n = request_with_retry(
                    url, json.dumps(payload).encode(), headers, timeout=timeout,
                    max_retries=config.get("max_retries", 2) if attempts == 0 else 0,
                    backoff_s=config.get("retry_backoff_s", 0.5))
                attempts += n
                with resp:
                    usage = None
                    if use_stream:
                        text, tool_calls, usage = _read_stream(resp, kind, on_delta)
                    else:
                        data = json.load(resp)
                        usage = data.get("usage") if isinstance(data, dict) else None
                        if kind == "chat":
                            text, tool_calls = extract_chat_text(data)
                        else:
                            text, tool_calls = extract_responses_text(data), None
                if not text and not tool_calls:
                    raise HttpRequestError(
                        f"{kind} 端点{'流式' if use_stream else ''}返回空内容",
                        status=502, attempts=attempts)
                _endpoint_cache[(config.get("base_url"), model)] = kind
                _ep = f"{kind}:{urlparse(url).path}"
                try:  # 真实用量入账:供应商返回才记数值,没返回记未知不冒充
                    from . import usage as _usage
                    _usage.record(model=model, provider_name=config.get("provider_name", ""),
                                  endpoint=_ep, usage=usage)
                except Exception: pass
                if on_usage:
                    try: on_usage(usage)
                    except Exception: pass
                return text, tool_calls, attempts, _ep
            except HttpRequestError as e:
                attempts += e.attempts
                last_err = e
                trail.append(f"{kind} {urlparse(url).path}{' stream' if use_stream else ''} -> HTTP {e.status}")
                if e.status == 401 or e.status not in _FALLBACK_STATUS:
                    raise HttpRequestError(str(e), status=e.status, attempts=attempts) from e
                _msg=str(e).lower()
                if use_stream and ("stream" in _msg or "流式" in _msg):
                    continue  # 明确拒流式/流式空内容:回退非流式同端点同强度
                if e.status == 400 and eff is None:
                    raise HttpRequestError(str(e), status=e.status, attempts=attempts) from e
                break  # 其余(强度不认/端点forbidden):跳过同组合非流式,去强度/换端点
            except Exception as e:  # 响应结构异常:回退非流式/换端点再试
                last_err = HttpRequestError(f"响应解析异常: {str(e)[:160]}",
                                            status=502, attempts=attempts)
                trail.append(f"{kind} {urlparse(url).path} -> 解析异常")
                continue
    err = HttpRequestError(
        f"{last_err}（已尝试: {'；'.join(trail)}。核对:接口地址是否带 /v1、"
        f"模型名「{model}」是否在该密钥分组内、该模型是否只开 Responses）",
        status=getattr(last_err, "status", None), attempts=attempts)
    raise err
