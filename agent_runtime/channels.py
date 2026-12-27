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
import json, os, urllib.request, urllib.error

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

class TelegramChannel(ChannelAdapter):
    """Telegram 真实现:Bot API sendMessage。配 AGENT_TELEGRAM_BOT_TOKEN +
    AGENT_TELEGRAM_CHAT_ID 后可投递;入站接受 Bot API update 结构。"""
    name = "telegram"; kind = "im"
    def __init__(self, token=None, chat_id=None, timeout=15, api_base="https://api.telegram.org"):
        self.token = token; self.chat_id = chat_id; self.timeout = timeout
        self.api_base = api_base.rstrip("/")
    def configured(self): return bool(self.token and self.chat_id)
    def send(self, workspace_id, text, meta=None):
        if not self.configured():
            return {"ok": False, "channel": self.name, "error": "not_configured",
                    "detail": "Telegram 未配置:设 AGENT_TELEGRAM_BOT_TOKEN 与 AGENT_TELEGRAM_CHAT_ID"}
        chat_id = (meta or {}).get("chat_id") or self.chat_id
        body = json.dumps({"chat_id": chat_id, "text": str(text)[:4000]}).encode()
        req = urllib.request.Request(f"{self.api_base}/bot{self.token}/sendMessage",
            data=body, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                d = json.loads(r.read().decode() or "{}")
            return {"ok": bool(d.get("ok")), "channel": self.name,
                    "message_id": (d.get("result") or {}).get("message_id")}
        except urllib.error.HTTPError as e:
            return {"ok": False, "channel": self.name, "status": e.code,
                    "error": f"Telegram 返回 HTTP {e.code}(核对 token/chat_id)"}
        except Exception as e:
            return {"ok": False, "channel": self.name, "error": str(e)[:200]}
    def normalize_inbound(self, payload):
        msg = payload.get("message") or payload.get("edited_message") or {}
        text = (msg.get("text") or payload.get("text") or "").strip()
        if not text: raise ValueError("入站消息 text 必填")
        sender = str((msg.get("from") or {}).get("id") or payload.get("sender") or "telegram")
        return {"workspace_id": payload.get("workspace_id", "default"),
                "text": text, "sender": sender}

class WecomChannel(ChannelAdapter):
    """企业微信群机器人真实现:webhook key 投递文本。配 AGENT_WECOM_WEBHOOK_URL
    (含 key 的完整地址)后可投递;个人微信无官方接口,不冒充。"""
    name = "wechat"; kind = "im"
    def __init__(self, webhook_url=None, timeout=15):
        self.url = webhook_url; self.timeout = timeout
    def configured(self): return bool(self.url)
    def send(self, workspace_id, text, meta=None):
        if not self.url:
            return {"ok": False, "channel": self.name, "error": "not_configured",
                    "detail": "企业微信未配置:设 AGENT_WECOM_WEBHOOK_URL(群机器人 webhook 地址)"}
        body = json.dumps({"msgtype": "text",
                           "text": {"content": str(text)[:2000]}},
                          ensure_ascii=False).encode()
        req = urllib.request.Request(self.url, data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                d = json.loads(r.read().decode() or "{}")
            return {"ok": d.get("errcode") == 0, "channel": self.name,
                    "errcode": d.get("errcode"), "errmsg": d.get("errmsg")}
        except Exception as e:
            return {"ok": False, "channel": self.name, "error": str(e)[:200]}

def default_channels(webhook_url=None, webhook_token=None):
    reg = ChannelRegistry()
    reg.register(ConsoleChannel())
    reg.register(WebhookChannel(webhook_url, webhook_token))
    reg.register(WecomChannel(os.environ.get("AGENT_WECOM_WEBHOOK_URL")))
    reg.register(TelegramChannel(os.environ.get("AGENT_TELEGRAM_BOT_TOKEN"),
                                 os.environ.get("AGENT_TELEGRAM_CHAT_ID")))
    return reg
