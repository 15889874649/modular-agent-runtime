"""供应商配置: 先配置供应商,选供应商后自动拉取模型列表下拉选择,手填兜底。

- 元数据存 hosted.db 的 providers / organ_bindings 表(全局供应商,器官绑定按空间)
- 密钥明文绝不进 DB/接口回显: 存本地 secrets 文件(0600)或只存环境变量名引用
- 公开视图只给掩码(••••+末4位)、has_key、key_source(local/env/none)
- 模型列表: GET {base_url}/models 自动拉取;失败如实报错,前端保留手填兜底
- 测试连接: 用所选/手填模型发一条最小 chat/completions
"""
import json, os, re, time, uuid
from urllib.parse import urlparse

KINDS = ("inference", "image", "video", "audio", "embedding", "other")
# 只有大脑必须绑模型;眼睛/耳朵可选复用大脑、专用模型或本地工具。
# 框架/知识/记忆/手/工具由平台与工具实现,不绑模型。
MODEL_ORGAN_KINDS = ("brain", "eyes", "ears", "image", "executor")  # image=生图/executor=执行模型能力位(非八器官);brain=决策模型
SENSE_ORGAN_KINDS = ("eyes", "ears")
NON_MODEL_ORGAN_KINDS = ("framework", "knowledge", "memory", "hands", "tools")
BINDING_MODES = ("dedicated", "reuse_brain", "tool")

def mask_key(key):
    if not key: return ""
    return "••••" + key[-4:] if len(key) > 4 else "••••"

def _validate(name, base_url, kind, extra, models):
    name = (name or "").strip()
    if not name: raise ValueError("供应商名称必填")
    base_url = (base_url or "").strip().rstrip("/")
    u = urlparse(base_url)
    if u.scheme not in ("http", "https") or not u.netloc:
        raise ValueError("接口地址须为 http(s):// 开头的完整地址")
    if u.username or u.password or u.query or u.fragment:
        raise ValueError("接口地址不得内嵌账号密码/查询串")
    if kind not in KINDS: raise ValueError(f"kind 须为 {'/'.join(KINDS)}")
    if extra is not None and not isinstance(extra, dict):
        raise ValueError("扩展参数须为 JSON 对象")
    if models is not None and (not isinstance(models, list)
                               or any(not isinstance(m, str) for m in models)):
        raise ValueError("模型列表须为字符串数组(手填)")
    return name, base_url

class ProviderStore:
    def __init__(self, db, secrets_path):
        self.db = db; self.secrets_path = secrets_path
        self.db.executescript("""CREATE TABLE IF NOT EXISTS providers(
          id TEXT PRIMARY KEY, name TEXT, kind TEXT DEFAULT 'inference',
          base_url TEXT, api_key_env TEXT DEFAULT '', extra TEXT DEFAULT '{}',
          models TEXT DEFAULT '[]', default_model TEXT DEFAULT '',
          enabled INT DEFAULT 1, created REAL, updated REAL);
          CREATE TABLE IF NOT EXISTS organ_bindings(
          workspace_id TEXT, organ_kind TEXT, provider_id TEXT, model TEXT DEFAULT '',
          enabled INT DEFAULT 1, updated REAL, mode TEXT DEFAULT 'dedicated',
          PRIMARY KEY(workspace_id, organ_kind));""")
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(organ_bindings)")}
        if "mode" not in cols:
            self.db.execute(
                "ALTER TABLE organ_bindings ADD COLUMN mode TEXT DEFAULT 'dedicated'")
        # 清理旧版给非模型器官留下的绑定,避免继续占用供应商或误导配置页。
        self.db.execute(
            "DELETE FROM organ_bindings WHERE organ_kind NOT IN ('brain','eyes','ears','image','executor')")
        self.db.execute(
            "UPDATE organ_bindings SET mode='dedicated' WHERE organ_kind='brain'")
        self.db.execute(
            """UPDATE organ_bindings SET mode='dedicated'
               WHERE organ_kind IN ('eyes','ears')
                 AND (mode IS NULL OR mode NOT IN ('dedicated','reuse_brain','tool'))""")
        self.db.commit()
    # ---- 密钥本地存储(0600,不进 DB) ----
    def _secrets(self):
        try:
            with open(self.secrets_path, encoding="utf-8") as f: return json.load(f)
        except Exception: return {}
    def _save_secret(self, pid, key):
        data = self._secrets()
        if key: data[pid] = key
        else: data.pop(pid, None)
        os.makedirs(os.path.dirname(os.path.abspath(self.secrets_path)), exist_ok=True)
        tmp = self.secrets_path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, self.secrets_path)
        try: os.chmod(self.secrets_path, 0o600)
        except OSError: pass
    def resolve_key(self, row):
        """取真实密钥(仅服务端调用): 本地 secrets 优先,其次环境变量引用。"""
        key = self._secrets().get(row["id"])
        if key: return key
        env = row.get("api_key_env") or ""
        return os.environ.get(env) if env else None
    def _public(self, row):
        key = self.resolve_key(row)
        return {"id": row["id"], "name": row["name"], "kind": row["kind"],
                "base_url": row["base_url"], "api_key_env": row["api_key_env"] or "",
                "api_key_masked": mask_key(key), "has_key": bool(key),
                "key_source": ("local" if self._secrets().get(row["id"])
                               else "env" if key else "none"),
                "extra": json.loads(row["extra"] or "{}"),
                "models": json.loads(row["models"] or "[]"),
                "default_model": row["default_model"] or "",
                "enabled": bool(row["enabled"]),
                "bindings": [{"workspace_id": r[0], "organ_kind": r[1]}
                             for r in self.db.execute(
                                 "SELECT workspace_id,organ_kind FROM organ_bindings"
                                 " WHERE provider_id=? ORDER BY workspace_id,organ_kind",
                                 (row["id"],))],
                "created": row["created"], "updated": row["updated"]}
    def _row(self, pid):
        r = self.db.execute("SELECT * FROM providers WHERE id=?", (pid,)).fetchone()
        return dict(r) if r else None
    # ---- CRUD ----
    def list_providers(self):
        return [self._public(dict(r)) for r in self.db.execute(
            "SELECT * FROM providers ORDER BY created")]
    def get_provider(self, pid):
        row = self._row(pid)
        return self._public(row) if row else None
    def create_provider(self, name, base_url, kind="inference", api_key=None,
                        api_key_env="", extra=None, models=None, default_model="",
                        enabled=True):
        name, base_url = _validate(name, base_url, kind, extra, models)
        if api_key_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", api_key_env):
            raise ValueError("api_key_env 须为合法环境变量名")
        pid = "prov_" + uuid.uuid4().hex[:10]; now = time.time()
        self.db.execute("INSERT INTO providers VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (pid, name, kind, base_url, api_key_env or "",
             json.dumps(extra or {}, ensure_ascii=False),
             json.dumps([m.strip() for m in (models or []) if m.strip()], ensure_ascii=False),
             (default_model or "").strip(), 1 if enabled else 0, now, now))
        self.db.commit()
        if api_key: self._save_secret(pid, api_key.strip())
        return self.get_provider(pid)
    def update_provider(self, pid, **kw):
        row = self._row(pid)
        if not row: raise ValueError(f"供应商不存在 {pid}")
        name, base_url = _validate(kw.get("name", row["name"]),
            kw.get("base_url", row["base_url"]), kw.get("kind", row["kind"]),
            kw.get("extra"), kw.get("models"))
        env = kw.get("api_key_env", row["api_key_env"]) or ""
        if env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env):
            raise ValueError("api_key_env 须为合法环境变量名")
        extra = kw["extra"] if kw.get("extra") is not None else json.loads(row["extra"] or "{}")
        models = ([m.strip() for m in kw["models"] if m.strip()]
                  if kw.get("models") is not None else json.loads(row["models"] or "[]"))
        self.db.execute("""UPDATE providers SET name=?,kind=?,base_url=?,api_key_env=?,
          extra=?,models=?,default_model=?,enabled=?,updated=? WHERE id=?""",
          (name, kw.get("kind", row["kind"]), base_url, env,
           json.dumps(extra, ensure_ascii=False), json.dumps(models, ensure_ascii=False),
           (kw.get("default_model", row["default_model"]) or "").strip(),
           1 if kw.get("enabled", bool(row["enabled"])) else 0, time.time(), pid))
        self.db.commit()
        # 密钥: 传非空才替换;clear_key=true 才清除;空字符串=保留原密钥
        if kw.get("clear_key"): self._save_secret(pid, None)
        elif kw.get("api_key"): self._save_secret(pid, kw["api_key"].strip())
        return self.get_provider(pid)
    def delete_provider(self, pid, force=False):
        """删供应商。被绑定时默认 409 拦截并列明绑定;force=True 时先解绑再删:
        大脑/生图绑定整行删除(回到未绑定,如实标注),执行/眼睛/耳朵改复用大脑。"""
        if not self._row(pid): raise ValueError(f"供应商不存在 {pid}")
        bound = self.db.execute(
            "SELECT workspace_id,organ_kind FROM organ_bindings WHERE provider_id=?",
            (pid,)).fetchall()
        if bound and not force:
            raise ValueError("供应商仍被绑定("
                + ",".join(f"{r[0]}/{r[1]}" for r in bound)
                + "),确认删除将同时解绑")
        unbound = []
        for wid, organ in bound:
            if organ in ("executor", "eyes", "ears"):
                self.db.execute(
                    """UPDATE organ_bindings SET provider_id=NULL,model='',
                       mode='reuse_brain',updated=?
                       WHERE workspace_id=? AND organ_kind=?""",
                    (time.time(), wid, organ))
            else:
                self.db.execute(
                    "DELETE FROM organ_bindings WHERE workspace_id=? AND organ_kind=?",
                    (wid, organ))
            unbound.append({"workspace_id": wid, "organ_kind": organ})
        self.db.execute("DELETE FROM providers WHERE id=?", (pid,)); self.db.commit()
        self._save_secret(pid, None)
        return {"deleted": pid, "unbound": unbound}
    # ---- 模型绑定(按空间):大脑必填;眼睛/耳朵可选 ----
    def bind_organ(self, wid, organ_kind, provider_id=None, model="",
                   enabled=True, mode=None):
        if organ_kind in NON_MODEL_ORGAN_KINDS:
            raise ValueError(f"{organ_kind} 不绑模型:由平台/工具实现")
        if organ_kind not in MODEL_ORGAN_KINDS:
            raise ValueError(
                f"organ_kind 须为 {'/'.join(MODEL_ORGAN_KINDS)}")
        model = (model or "").strip()
        if mode is None:
            # 兼容旧调用:传供应商=专用模型;眼睛/耳朵不传=本地工具。
            mode = "dedicated" if provider_id or organ_kind == "brain" else \
                "reuse_brain" if organ_kind == "executor" else "tool"
        if mode not in BINDING_MODES:
            raise ValueError(f"mode 须为 {'/'.join(BINDING_MODES)}")
        if organ_kind == "brain" and mode != "dedicated":
            raise ValueError("大脑必须绑定模型,不能复用自身或改用本地工具")
        if organ_kind == "image" and mode != "dedicated":
            raise ValueError("生图只能绑定生图供应商+模型,不能复用大脑或本地工具")
        if organ_kind == "executor" and mode == "tool":
            raise ValueError("执行模型不能用本地工具:绑专用执行模型,或复用决策模型(大脑)")
        if mode == "dedicated":
            if not provider_id:
                raise ValueError(
                    "大脑供应商与模型必填" if organ_kind == "brain"
                    else f"{organ_kind} 选择专用模型时供应商与模型必填")
            row = self._row(provider_id)
            if not row:
                raise ValueError(f"供应商不存在 {provider_id}")
            if organ_kind == "image" and row["kind"] != "image":
                raise ValueError("生图须绑 kind=生图(image) 的供应商,请先把供应商类型改成生图")
            if organ_kind == "brain" and row["kind"] == "image":
                raise ValueError("生图供应商不能绑决策模型(大脑),请绑推理供应商")
            if organ_kind == "executor" and row["kind"] == "image":
                raise ValueError("生图供应商不能绑执行模型,请绑推理供应商")
            if not model and not (row["default_model"] or "").strip():
                raise ValueError(
                    "大脑模型必填(手填模型或供应商默认模型)" if organ_kind == "brain"
                    else f"{organ_kind} 专用模型必填(手填模型或供应商默认模型)")
        else:
            # 复用大脑/本地工具不保存供应商与模型,避免残留配置误生效。
            provider_id, model = None, ""
        self.db.execute(
            """INSERT INTO organ_bindings
               (workspace_id,organ_kind,provider_id,model,enabled,updated,mode)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(workspace_id,organ_kind) DO UPDATE SET
               provider_id=excluded.provider_id, model=excluded.model,
               enabled=excluded.enabled, updated=excluded.updated,
               mode=excluded.mode""",
            (wid, organ_kind, provider_id, model,
             1 if enabled else 0, time.time(), mode))
        self.db.commit()
        return self.binding(wid, organ_kind)
    def binding(self, wid, organ_kind):
        r = self.db.execute("""SELECT * FROM organ_bindings
          WHERE workspace_id=? AND organ_kind=?""", (wid, organ_kind)).fetchone()
        inherited_from = None
        if not r:
            # 旁聊/新空间同一大脑:本空间没绑就继承主聊(default 优先,
            # 其次最近绑过的空间),正常沟通与派子代理不用每空间重绑。
            # 本空间显式绑了则以本空间为准(上面已命中)。
            r = self.db.execute("""SELECT * FROM organ_bindings
              WHERE organ_kind=? AND workspace_id!=?
              ORDER BY (workspace_id='default') DESC, updated DESC LIMIT 1""",
              (organ_kind, wid)).fetchone()
            if not r: return None
            inherited_from = r["workspace_id"]
        d = dict(r); d["enabled"] = bool(d["enabled"])
        d["mode"] = d.get("mode") or "dedicated"
        d["provider"] = self.get_provider(d["provider_id"]) if d["provider_id"] else None
        if inherited_from:
            d["workspace_id"] = wid; d["inherited_from"] = inherited_from
        return d
    def list_bindings(self, wid):
        kinds = [r[0] for r in self.db.execute(
            "SELECT DISTINCT organ_kind FROM organ_bindings ORDER BY organ_kind")]
        return [b for b in (self.binding(wid, k) for k in kinds) if b]
    def organ_config(self, wid, organ_kind):
        """解析模型调用配置(含真实密钥,仅服务端用,绝不回接口)。

        非模型器官返回 None;眼睛/耳朵未配置或 mode=reuse_brain 时复用大脑;
        mode=tool 时返回 None,由本地工具/默认适配器处理。
        """
        if organ_kind not in MODEL_ORGAN_KINDS:
            return None
        b = self.binding(wid, organ_kind)
        if organ_kind in SENSE_ORGAN_KINDS + ("executor",) and (
                not b or (b["enabled"] and b["mode"] == "reuse_brain")):
            # 执行模型未绑/复用 -> 用决策模型执行(分层退化为单模型,如实标注)
            return self.organ_config(wid, "brain")
        if not b or not b["enabled"] or b["mode"] != "dedicated" \
                or not b["provider"] or not b["provider"]["enabled"]:
            return None
        row = self._row(b["provider_id"]); p = b["provider"]
        model = b["model"] or p["default_model"]
        if not model: return None
        return {"base_url": p["base_url"], "model": model, "kind": p["kind"],
                "api_key": self.resolve_key(row), "api_key_env": p["api_key_env"],
                "extra": p["extra"], "provider_id": p["id"], "provider_name": p["name"]}
    # ---- 自动拉取模型列表 ----
    def list_models(self, pid, timeout=15):
        row = self._row(pid)
        if not row: raise ValueError(f"供应商不存在 {pid}")
        p = self._public(row); extra = p["extra"] or {}
        manual = list(p["models"] or [])
        if p["default_model"] and p["default_model"] not in manual:
            manual.append(p["default_model"])
        from .http_util import DEFAULT_UA
        headers = {"Accept": "application/json", "User-Agent": DEFAULT_UA, **(extra.get("headers") or {})}
        key = self.resolve_key(row)
        if key: headers["Authorization"] = f"Bearer {key}"
        import urllib.request, urllib.error
        from .llm import normalize_base_url as _nbu
        url = _nbu(p["base_url"]) + "/models"
        t0 = time.time()
        try:
            req = urllib.request.Request(url, method="GET", headers=headers)
            with urllib.request.urlopen(req, timeout=min(60,max(1,float(extra.get("timeout", timeout))))) as resp:
                status = resp.status
                data = json.loads(resp.read(2_000_000).decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            detail = ""
            try: detail = e.read().decode("utf-8", "replace")[:200]
            except Exception: pass
            return {"ok": False, "provider_id": pid, "status": e.code,
                    "models": [], "fallback_models": manual,
                    "latency_ms": round((time.time()-t0)*1000),
                    "error": f"拉取模型失败 HTTP {e.code}: {detail}".strip()}
        except Exception as e:
            return {"ok": False, "provider_id": pid, "status": None,
                    "models": [], "fallback_models": manual,
                    "latency_ms": round((time.time()-t0)*1000),
                    "error": f"拉取模型失败: {e}"[:300]}
        items = data.get("data") if isinstance(data, dict) else data
        if items is None and isinstance(data, dict): items = data.get("models")
        models = []
        for it in items or []:
            mid = it.get("id") or it.get("name") if isinstance(it, dict) else it
            if isinstance(mid, str) and mid.strip() and mid.strip() not in models:
                models.append(mid.strip())
        if not models:
            return {"ok": False, "provider_id": pid, "status": status,
                    "models": [], "fallback_models": manual,
                    "latency_ms": round((time.time()-t0)*1000),
                    "error": "供应商 /models 未返回可用模型,可手填"}
        return {"ok": True, "provider_id": pid, "status": status,
                "models": models, "fallback_models": manual, "source": "remote",
                "latency_ms": round((time.time()-t0)*1000)}
    # ---- 测试连接(所选/手填模型最小请求) ----
    def test_provider(self, pid, model=None, timeout=15):
        row = self._row(pid)
        if not row: raise ValueError(f"供应商不存在 {pid}")
        p = self._public(row)
        model = (model or p["default_model"] or "").strip()
        if not model:
            return {"ok": False, "provider_id": pid,
                    "error": "未填模型:先选择或手填模型名再测"}
        key = self.resolve_key(row)
        if not key:
            return {"ok": False, "provider_id": pid, "model": model,
                    "error": "未配置密钥(本地密钥或环境变量引用均为空)"}
        if p["kind"] == "image":
            # 生图供应商测试只探 /models,不真生成(不花钱);生成走 /images/generations
            r = self.list_models(pid, timeout=timeout)
            return {"ok": bool(r.get("ok")), "provider_id": pid, "model": model,
                    "status": r.get("status"), "latency_ms": r.get("latency_ms"),
                    "detail": ("生图供应商可达,模型列表 %d 个(未真生成)" % len(r.get("models") or [])
                               if r.get("ok") else ""),
                    "error": r.get("error", "")}
        from .http_util import HttpRequestError
        from .llm import call_llm
        t0 = time.time()
        cfg = {"base_url": p["base_url"], "model": model, "api_key": key,
               "extra": p["extra"] or {}, "timeout": min(60, max(1, float((p["extra"] or {}).get("timeout", timeout)))),
               "max_retries": 0, "retry_backoff_s": 0.1}
        try:
            txt, _, attempts, endpoint = call_llm(
                cfg, [{"role": "user", "content": "ping"}], key=key, effort=None)
            return {"ok": True, "provider_id": pid, "model": model, "status": 200,
                    "endpoint": endpoint,
                    "latency_ms": round((time.time() - t0) * 1000), "attempts": attempts,
                    "detail": f"模型 {model} 经 {endpoint} 连通: {txt[:80]}"}
        except HttpRequestError as e:
            return {"ok": False, "provider_id": pid, "model": model,
                    "status": e.status, "attempts": e.attempts,
                    "latency_ms": round((time.time() - t0) * 1000),
                    "error": str(e)[:500]}
