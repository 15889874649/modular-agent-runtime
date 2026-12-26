"""渠道接入接口(大脑#203): 消息渠道适配器桩 + 注册中心。

定位: 工作台对话框是主渠道;外部消息渠道(微信/Telegram/邮件/Webhook…)经统一
适配器接入——入站消息转成对话/任务,出站把任务结果/批准提醒推回渠道。
本轮交付接口与两个真实现 + 两个如实标注未配置的桩,不假装已接通外部平台:
- WebhookChannel: 真实现,HTTP POST JSON 到配置 URL(本地测试服务器已实测)。
- ConsoleChannel: 真实现,写进程日志/内存队列(本地调试与自测)。
- StubChannel(wechat/telegram): 接口齐全但 send/inbound 如实报 not_configured,
  接真实平台时实现同接口替换注册即可,上层不改。
适配器接口: name / kind / configured() / send(workspace_id, text, meta)->dict /
normalize_inbound(payload)->{workspace_id, text, sender} 或抛 ValueError。
"""
import json, urllib.request, urllib.error

class ChannelAdapter:
    name = "base"; kind = "base"
    def configured(self): return False
    def send(self, workspace_id, text, meta=None):
        return {"ok": False, "channel": self.name, "error": "not_configured",
                "detail": f"渠道 {self.name} 未配置,未发送"}
    def normalize_inbound(self, payload):
        text = (payload.get("text") or "").strip()
        if not text: raise ValueError("入站消息 text 必填")
        return {"workspace_id": payload.get("workspace_id", "default"),
                "text": text, "sender": payload.get("sender", self.name)}
    def describe(self):
        return {"name": self.name, "kind": self.kind, "configured": self.configured()}

class ConsoleChannel(ChannelAdapter):
    name = "console"; kind = "console"
    def __init__(self): self.sent = []
    def configured(self): return True
    def send(self, workspace_id, text, meta=None):
        item = {"workspace_id": workspace_id, "text": text, "meta": meta or {}}
        self.sent.append(item); print(f"[channel:console] ({workspace_id}) {text}", flush=True)
        return {"ok": True, "channel": self.name, "queued": len(self.sent)}

class WebhookChannel(ChannelAdapter):
    name = "webhook"; kind = "webhook"
    def __init__(self, url=None, token=None, timeout=10):
        self.url = url; self.token = token; self.timeout = timeout
    def configured(self): return bool(self.url)
    def send(self, workspace_id, text, meta=None):
        if not self.url:
            return {"ok": False, "channel": self.name, "error": "not_configured",
                    "detail": "webhook URL 未配置(AGENT_CHANNEL_WEBHOOK_URL),未发送"}
        body = json.dumps({"workspace_id": workspace_id, "text": text,
                           "meta": meta or {}}, ensure_ascii=False).encode()
        headers = {"Content-Type": "application/json"}
        if self.token: headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return {"ok": 200 <= r.status < 300, "channel": self.name, "status": r.status}
        except urllib.error.HTTPError as e:
            return {"ok": False, "channel": self.name, "status": e.code,
                    "error": f"webhook 返回 HTTP {e.code}"}
        except Exception as e:
            return {"ok": False, "channel": self.name, "error": str(e)[:200]}

class StubChannel(ChannelAdapter):
    """外部平台桩: 接口齐全,未接真实平台前如实报未配置。"""
    def __init__(self, name, kind, hint):
        self.name = name; self.kind = kind; self.hint = hint
    def send(self, workspace_id, text, meta=None):
        return {"ok": False, "channel": self.name, "error": "not_configured",
                "detail": self.hint}

class ChannelRegistry:
    def __init__(self): self._channels = {}
    def register(self, adapter):
        self._channels[adapter.name] = adapter; return adapter
    def get(self, name): return self._channels.get(name)
    def list(self): return [c.describe() for c in self._channels.values()]
    def send(self, name, workspace_id, text, meta=None):
        c = self.get(name)
        if not c: return {"ok": False, "channel": name, "error": "unknown_channel"}
        return c.send(workspace_id, text, meta)

def default_channels(webhook_url=None, webhook_token=None):
    reg = ChannelRegistry()
    reg.register(ConsoleChannel())
    reg.register(WebhookChannel(webhook_url, webhook_token))
    reg.register(StubChannel("wechat", "im", "微信渠道未接入: 需企业微信/公众号凭据后实现适配器"))
    reg.register(StubChannel("telegram", "im", "Telegram 渠道未接入: 需 Bot Token 后实现适配器"))
    return reg
