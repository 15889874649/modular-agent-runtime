"""托管模式: 多工作空间 / 设备心跳 / 周期调度 / 自我学习循环。

工作台(空间前端预览或本地 /ui)是壳,本模块是仓库里的真实现:
- WorkspaceStore: 空间增删、器官配置按空间隔离、知识条目按空间隔离(SQLite workspace_id)
- 设备心跳: 设备开着时周期上报,工作台据 last_heartbeat 判在线
- 周期任务: schedules 表 + tick 到期下发(持续任务队列)
- 自我学习: 任务产物提炼为记忆候选(候选/确认分离,不自动进正式记忆)
"""
import sqlite3, time, json, os, uuid, hashlib, secrets

DEFAULT_WORKSPACE = "default"

def _ensure_column(db, table, col, decl):
    cols = [r[1] for r in db.execute(f"PRAGMA table_info({table})")]
    if cols and col not in cols:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")

class WorkspaceStore:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False); self.db.row_factory = sqlite3.Row
        self.db.executescript("""CREATE TABLE IF NOT EXISTS workspaces(
          id TEXT PRIMARY KEY, name TEXT, created REAL);
          CREATE TABLE IF NOT EXISTS organ_configs(
          workspace_id TEXT, kind TEXT, name TEXT, enabled INT DEFAULT 1, config TEXT DEFAULT '{}',
          PRIMARY KEY(workspace_id, kind, name));
          CREATE TABLE IF NOT EXISTS knowledge_entries(
          id INTEGER PRIMARY KEY, workspace_id TEXT, title TEXT, body TEXT, created REAL);
          CREATE TABLE IF NOT EXISTS devices(
          id TEXT PRIMARY KEY, workspace_id TEXT, name TEXT, info TEXT DEFAULT '{}',
          last_heartbeat REAL, created REAL);
          CREATE TABLE IF NOT EXISTS schedules(
          id INTEGER PRIMARY KEY, workspace_id TEXT, goal TEXT, interval_s REAL,
          next_run REAL, enabled INT DEFAULT 1, budget_calls INT DEFAULT 20,
          require_approval INT DEFAULT 0, last_task_id TEXT, runs INT DEFAULT 0, created REAL);
          CREATE TABLE IF NOT EXISTS learning_log(
          id INTEGER PRIMARY KEY, workspace_id TEXT, task_id TEXT, candidate_id INT,
          summary TEXT, ts REAL);
          CREATE TABLE IF NOT EXISTS chat_messages(
          id INTEGER PRIMARY KEY, workspace_id TEXT, role TEXT, type TEXT,
          content TEXT, task_id TEXT, meta TEXT DEFAULT '{}', ts REAL);
          CREATE TABLE IF NOT EXISTS audit_log(
          id INTEGER PRIMARY KEY, ts REAL, actor TEXT, workspace_id TEXT,
          action TEXT, target TEXT, detail TEXT, result TEXT);
          CREATE TABLE IF NOT EXISTS workspace_tokens(
          workspace_id TEXT PRIMARY KEY, token_hash TEXT, created REAL);""")
        self.db.execute("INSERT OR IGNORE INTO workspaces VALUES(?,?,?)",
                        (DEFAULT_WORKSPACE, "默认空间", time.time()))
        self.db.commit()
    # ---- 空间 ----
    def create_workspace(self, name, wid=None):
        wid = wid or uuid.uuid4().hex[:12]
        self.db.execute("INSERT INTO workspaces VALUES(?,?,?)", (wid, name, time.time()))
        self.db.commit(); return {"id": wid, "name": name}
    def list_workspaces(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM workspaces ORDER BY created")]
    def get_workspace(self, wid):
        r = self.db.execute("SELECT * FROM workspaces WHERE id=?", (wid,)).fetchone()
        return dict(r) if r else None
    def delete_workspace(self, wid):
        if wid == DEFAULT_WORKSPACE: raise ValueError("默认空间不可删除")
        if not self.get_workspace(wid): raise ValueError(f"空间不存在 {wid}")
        for tbl in ("organ_configs", "knowledge_entries", "devices", "schedules", "learning_log", "chat_messages", "workspace_tokens"):
            self.db.execute(f"DELETE FROM {tbl} WHERE workspace_id=?", (wid,))
        self.db.execute("DELETE FROM workspaces WHERE id=?", (wid,)); self.db.commit()
        return {"deleted": wid}
    # ---- 器官配置(按空间) ----
    def set_organ_config(self, wid, kind, name, enabled=True, config=None):
        self.db.execute("""INSERT INTO organ_configs VALUES(?,?,?,?,?)
          ON CONFLICT(workspace_id,kind,name) DO UPDATE SET enabled=excluded.enabled, config=excluded.config""",
          (wid, kind, name, 1 if enabled else 0, json.dumps(config or {}, ensure_ascii=False)))
        self.db.commit(); return self.organ_configs(wid)
    def organ_configs(self, wid):
        return [{"workspace_id": r["workspace_id"], "kind": r["kind"], "name": r["name"],
                 "enabled": bool(r["enabled"]), "config": json.loads(r["config"] or "{}")}
                for r in self.db.execute(
                    "SELECT * FROM organ_configs WHERE workspace_id=? ORDER BY kind,name", (wid,))]
    # ---- 知识条目(按空间) ----
    def add_knowledge(self, wid, title, body):
        cur = self.db.execute("INSERT INTO knowledge_entries(workspace_id,title,body,created) VALUES(?,?,?,?)",
                              (wid, title, body, time.time())); self.db.commit(); return cur.lastrowid
    def search_knowledge(self, wid, query="", limit=10):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM knowledge_entries WHERE workspace_id=? AND (title LIKE ? OR body LIKE ?) ORDER BY id DESC LIMIT ?",
            (wid, f"%{query}%", f"%{query}%", limit))]
    # ---- 设备心跳 ----
    def heartbeat(self, device_id, wid=DEFAULT_WORKSPACE, name="", info=None):
        now = time.time()
        self.db.execute("""INSERT INTO devices VALUES(?,?,?,?,?,?)
          ON CONFLICT(id) DO UPDATE SET workspace_id=excluded.workspace_id, name=excluded.name,
          info=excluded.info, last_heartbeat=excluded.last_heartbeat""",
          (device_id, wid, name or device_id, json.dumps(info or {}, ensure_ascii=False), now, now))
        self.db.commit(); return self.device(device_id)
    def device(self, device_id, online_window_s=90):
        r = self.db.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
        if not r: return None
        d = dict(r); d["info"] = json.loads(d["info"] or "{}")
        d["online"] = (time.time() - (d["last_heartbeat"] or 0)) <= online_window_s
        return d
    def list_devices(self, wid=None, online_window_s=90):
        rows = self.db.execute("SELECT id FROM devices" + (" WHERE workspace_id=?" if wid else ""),
                               (wid,) if wid else ())
        return [self.device(r[0], online_window_s) for r in rows]
    # ---- 周期任务 ----
    def add_schedule(self, wid, goal, interval_s, budget_calls=20, require_approval=False, first_delay_s=None):
        now = time.time()
        cur = self.db.execute("""INSERT INTO schedules(workspace_id,goal,interval_s,next_run,enabled,
          budget_calls,require_approval,created) VALUES(?,?,?,?,1,?,?,?)""",
          (wid, goal, float(interval_s), now + (interval_s if first_delay_s is None else first_delay_s),
           int(budget_calls), 1 if require_approval else 0, now))
        self.db.commit(); return self.schedule(cur.lastrowid)
    def schedule(self, sid):
        r = self.db.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
        if not r: return None
        d = dict(r); d["enabled"] = bool(d["enabled"]); d["require_approval"] = bool(d["require_approval"])
        return d
    def list_schedules(self, wid=None):
        rows = self.db.execute("SELECT id FROM schedules" + (" WHERE workspace_id=?" if wid else "") + " ORDER BY id",
                               (wid,) if wid else ())
        return [self.schedule(r[0]) for r in rows]
    def set_schedule_enabled(self, sid, enabled):
        self.db.execute("UPDATE schedules SET enabled=? WHERE id=?", (1 if enabled else 0, sid))
        self.db.commit(); return self.schedule(sid)
    def delete_schedule(self, sid):
        self.db.execute("DELETE FROM schedules WHERE id=?", (sid,)); self.db.commit()
        return {"deleted": sid}
    def due_schedules(self, now=None):
        now = now or time.time()
        return [self.schedule(r[0]) for r in self.db.execute(
            "SELECT id FROM schedules WHERE enabled=1 AND next_run<=? ORDER BY next_run", (now,))]
    def mark_schedule_run(self, sid, task_id, now=None):
        now = now or time.time(); s = self.schedule(sid)
        self.db.execute("UPDATE schedules SET next_run=?, last_task_id=?, runs=runs+1 WHERE id=?",
                        (now + s["interval_s"], task_id, sid)); self.db.commit()
        return self.schedule(sid)
    # ---- 学习日志 ----
    def log_learning(self, wid, task_id, candidate_id, summary):
        self.db.execute("INSERT INTO learning_log(workspace_id,task_id,candidate_id,summary,ts) VALUES(?,?,?,?,?)",
                        (wid, task_id, candidate_id, summary, time.time())); self.db.commit()
    def learning_log(self, wid=None, limit=50):
        q = "SELECT * FROM learning_log" + (" WHERE workspace_id=?" if wid else "") + " ORDER BY id DESC LIMIT ?"
        return [dict(r) for r in self.db.execute(q, ((wid, limit) if wid else (limit,)))]

    # ---- 对话消息(对话框式工作台: 气泡/任务卡/批准卡/产物卡同流) ----
    def add_chat_message(self, wid, role, type, content, task_id=None, meta=None):
        cur = self.db.execute(
            "INSERT INTO chat_messages(workspace_id,role,type,content,task_id,meta,ts) VALUES(?,?,?,?,?,?,?)",
            (wid, role, type, content, task_id, json.dumps(meta or {}, ensure_ascii=False), time.time()))
        self.db.commit(); return cur.lastrowid
    def chat_messages(self, wid, limit=200):
        out = []
        for r in self.db.execute(
                "SELECT * FROM chat_messages WHERE workspace_id=? ORDER BY id DESC LIMIT ?", (wid, limit)):
            d = dict(r); d["meta"] = json.loads(d["meta"] or "{}"); out.append(d)
        return list(reversed(out))
    # ---- 审计观测(大脑#203) ----
    def audit(self, actor, workspace_id, action, target="", detail="", result="ok"):
        cur = self.db.execute(
            "INSERT INTO audit_log(ts,actor,workspace_id,action,target,detail,result) VALUES(?,?,?,?,?,?,?)",
            (time.time(), actor, workspace_id, action, str(target), str(detail)[:500], result))
        self.db.commit(); return cur.lastrowid
    def audit_log(self, workspace_id=None, action=None, limit=100):
        q = "SELECT * FROM audit_log"; conds = []; args = []
        if workspace_id: conds.append("workspace_id=?"); args.append(workspace_id)
        if action: conds.append("action=?"); args.append(action)
        if conds: q += " WHERE " + " AND ".join(conds)
        return [dict(r) for r in self.db.execute(q + " ORDER BY id DESC LIMIT ?", args + [limit])]
    # ---- 空间级权限令牌(大脑#203: 只存 sha256,明文仅创建/轮换时返回一次) ----
    def rotate_workspace_token(self, wid):
        if not self.get_workspace(wid): raise ValueError(f"空间不存在 {wid}")
        token = "ws_" + secrets.token_urlsafe(24)
        self.db.execute("""INSERT INTO workspace_tokens VALUES(?,?,?)
          ON CONFLICT(workspace_id) DO UPDATE SET token_hash=excluded.token_hash, created=excluded.created""",
          (wid, hashlib.sha256(token.encode()).hexdigest(), time.time()))
        self.db.commit(); return token
    def workspace_for_token(self, token):
        if not token: return None
        h = hashlib.sha256(token.encode()).hexdigest()
        r = self.db.execute("SELECT workspace_id FROM workspace_tokens WHERE token_hash=?", (h,)).fetchone()
        return r[0] if r else None
    def has_workspace_token(self, wid):
        return self.db.execute("SELECT 1 FROM workspace_tokens WHERE workspace_id=?",
                               (wid,)).fetchone() is not None

def extract_learning_candidate(task, result):
    """从任务产物提炼一条记忆候选文本(规则提炼,不冒充模型总结)。"""
    res = (result or {}).get("result") or {}
    note = res.get("note") or res.get("path") or res.get("content") or ""
    summary = f"任务「{task.goal}」完成(state={task.state})" + (f",产物:{str(note)[:200]}" if note else "")
    return summary
