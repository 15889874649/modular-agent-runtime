"""生图工具: 调生图供应商 OpenAI 兼容 POST {base_url}/images/generations。

- 绑定在 organ_bindings 的 image 能力位(非八器官),供应商 kind 须为 image
- 兼容 data[].b64_json 与 data[].url 两种返回;url 下载限 10MiB、拒私网字面地址
- 失败如实抛错(带 HTTP 状态),绝不冒充已生成;密钥只进 Authorization 头
"""
import base64, binascii, ipaddress, json, re, time
import urllib.request, urllib.error
from urllib.parse import urlparse

MAX_IMAGE_BYTES = 10 * 1024 * 1024
_SIZE = re.compile(r"^\d{2,5}x\d{2,5}$")

def _check_public_url(url):
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("生图返回的 url 不是 http(s) 地址")
    try:
        ip = ipaddress.ip_address(u.hostname)
    except ValueError:
        return  # 域名不在此解析(与浏览器工具同口径,字面地址才拦)
    if ip.is_private or ip.is_loopback or ip.is_reserved or ip.is_link_local:
        raise ValueError("生图返回的 url 指向私网/本机地址,拒绝下载")

def _sniff(data):
    if data.startswith(b"\x89PNG"): return "image/png", "png"
    if data.startswith(b"\xff\xd8"): return "image/jpeg", "jpg"
    if data.startswith(b"GIF8"): return "image/gif", "gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP": return "image/webp", "webp"
    return "image/png", "png"

def generate_image(cfg, prompt, size="1024x1024", n=1, timeout=120):
    """cfg: providers.organ_config(wid,'image') 解析结果。返回 [{data,content_type,ext,revised_prompt}]。"""
    prompt = (prompt or "").strip()
    if not prompt: raise ValueError("生图提示词必填")
    if len(prompt) > 4000: raise ValueError("生图提示词过长(上限4000字)")
    size = (size or "1024x1024").strip()
    if not _SIZE.match(size): raise ValueError("size 须为 宽x高,如 1024x1024")
    n = int(n or 1)
    if not 1 <= n <= 4: raise ValueError("n 须为 1-4")
    if not cfg or not cfg.get("api_key"):
        raise ValueError("生图供应商未配置密钥")
    extra = cfg.get("extra") or {}
    payload = {"model": cfg["model"], "prompt": prompt, "n": n,
               "size": size, "response_format": "b64_json"}
    payload.update(extra.get("image_payload") or {})
    payload["model"], payload["prompt"] = cfg["model"], prompt
    from .http_util import DEFAULT_UA
    headers = {"Content-Type": "application/json", "User-Agent": DEFAULT_UA, **(extra.get("headers") or {})}
    headers["Authorization"] = f"Bearer {cfg['api_key']}"  # extra 不得覆盖鉴权头
    from .llm import normalize_base_url
    url = normalize_base_url(cfg["base_url"]) + "/images/generations"
    to = min(300, max(5, float(extra.get("image_timeout", timeout))))
    t0 = time.time()
    try:
        req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=to) as resp:
            body = resp.read(64 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        detail = ""
        try: detail = e.read().decode("utf-8", "replace")[:300]
        except Exception: pass
        raise ValueError(f"生图失败 HTTP {e.code}: {detail}".strip())
    except Exception as e:
        raise ValueError(f"生图请求失败: {e}"[:300])
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        raise ValueError("生图供应商返回非 JSON,无法解析")
    items = data.get("data") if isinstance(data, dict) else None
    if not items:
        err = (data.get("error") or {}) if isinstance(data, dict) else {}
        raise ValueError("生图供应商未返回图片: "
                         + str(err.get("message") or str(data)[:200]))
    out = []
    for it in items[:n]:
        if not isinstance(it, dict): continue
        raw = None
        if it.get("b64_json"):
            try: raw = base64.b64decode(it["b64_json"], validate=False)
            except (binascii.Error, ValueError):
                raise ValueError("生图返回的 b64_json 不是合法 base64")
        elif it.get("url"):
            _check_public_url(it["url"])
            try:
                with urllib.request.urlopen(it["url"], timeout=to) as resp:
                    raw = resp.read(MAX_IMAGE_BYTES + 1)
            except Exception as e:
                raise ValueError(f"下载生图结果失败: {e}"[:300])
        if not raw: continue
        if len(raw) > MAX_IMAGE_BYTES:
            raise ValueError("生成图片超过 10MiB 上限")
        ct, ext = _sniff(raw)
        out.append({"data": raw, "content_type": ct, "ext": ext,
                    "revised_prompt": str(it.get("revised_prompt") or "")[:500]})
    if not out: raise ValueError("生图供应商返回中没有可用图片数据")
    return {"images": out, "model": cfg["model"],
            "provider_name": cfg.get("provider_name", ""),
            "latency_ms": round((time.time() - t0) * 1000)}
