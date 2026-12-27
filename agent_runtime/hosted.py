"""托管模式: 多工作空间 / 设备心跳 / 周期调度 / 自我学习循环。

工作台(空间前端预览或本地 /ui)是壳,本模块是仓库里的真实现:
- WorkspaceStore: 空间增删、器官配置按空间隔离、知识条目按空间隔离(SQLite workspace_id)
- 设备心跳: 设备开着时周期上报,工作台据 last_heartbeat 判在线
- 周期任务: schedules 表 + tick 到期下发(持续任务队列)
- 自我学习: 任务产物提炼为记忆候选(候选/确认分离,不自动进正式记忆)
"""
import sqlite3, time, json, os, uuid, hashlib, secrets, threading, base64

DEFAULT_WORKSPACE = "default"


class _MaterializedCursor:
    """execute 后立即取全行,避免共享连接上游标被其他线程打断。"""
    def __init__(self, rows, lastrowid, rowcount):
        self._rows = rows; self.lastrowid = lastrowid; self.rowcount = rowcount
    def fetchone(self):
        return self._rows.pop(0) if self._rows else None
    def fetchall(self):
        rows, self._rows = self._rows, []
        return rows
    def __iter__(self):
        return iter(self.fetchall())

class LockedConnection(sqlite3.Connection):
    """共享 sqlite 连接串行化:子代理并行/任务线程/API 并发时防
    'bad parameter or other API misuse'。execute 在锁内执行并物化结果。"""
    _lock = None
    def execute(self, sql, parameters=()):
        lock = self._lock or threading.RLock()
        with lock:
            cur = super().execute(sql, parameters)
            rows = cur.fetchall() if cur.description else []
            return _MaterializedCursor(rows, cur.lastrowid, cur.rowcount)
    def executescript(self, script):
        lock = self._lock or threading.RLock()
        with lock:
            return super().executescript(script)
    def commit(self):
        lock = self._lock or threading.RLock()
        with lock:
            return super().commit()

def locked_connect(path):
    db = sqlite3.connect(path, check_same_thread=False, factory=LockedConnection)
    db.row_factory = sqlite3.Row
    db._lock = threading.RLock()
    return db

def _ensure_column(db, table, col, decl):
    cols = [r[1] for r in db.execute(f"PRAGMA table_info({table})")]
    if cols and col not in cols:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")

class WorkspaceStore:
    def __init__(self, path, files_root=None):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.path = path
        # 产物文件落盘根: 默认与 hosted.db 同目录的 files/(空间隔离子目录)
        self.files_root = files_root or os.path.join(
            os.path.dirname(os.path.abspath(path)), "files")
        self.db = locked_connect(path)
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
          next_run REAL, enabled INT DEFAULT 1, budget_calls INT DEFAULT 0,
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
          CREATE TABLE IF NOT EXISTS goals(
          id INTEGER PRIMARY KEY, workspace_id TEXT, title TEXT, detail TEXT DEFAULT '',
          status TEXT DEFAULT 'active', progress INT DEFAULT 0, created REAL, updated REAL);
          CREATE TABLE IF NOT EXISTS ideas(
          id INTEGER PRIMARY KEY, workspace_id TEXT, title TEXT, body TEXT DEFAULT '',
          status TEXT DEFAULT 'new', created REAL, updated REAL);
          CREATE TABLE IF NOT EXISTS workspace_tokens(
          workspace_id TEXT PRIMARY KEY, token_hash TEXT, created REAL);
          CREATE TABLE IF NOT EXISTS decision_sheets(
          id TEXT PRIMARY KEY, workspace_id TEXT, task_id TEXT, round INT,
          kind TEXT, payload TEXT, created REAL);
          CREATE TABLE IF NOT EXISTS execution_reports(
          id TEXT PRIMARY KEY, workspace_id TEXT, task_id TEXT, attempt INT,
          ok INT, payload TEXT, created REAL);
          CREATE TABLE IF NOT EXISTS work_areas(
          id INTEGER PRIMARY KEY, workspace_id TEXT, name TEXT, path TEXT,
          permission TEXT DEFAULT 'ask', is_active INT DEFAULT 0,
          created REAL, updated REAL);
          CREATE TABLE IF NOT EXISTS followups(
          id INTEGER PRIMARY KEY, workspace_id TEXT, task_id TEXT, text TEXT,
          state TEXT DEFAULT 'queued', new_task_id TEXT,
          created REAL, applied_ts REAL);
          CREATE TABLE IF NOT EXISTS subagent_runs(
          id INTEGER PRIMARY KEY, workspace_id TEXT, parent_task_id TEXT,
          child_task_id TEXT, title TEXT, goal TEXT, created REAL);
          CREATE TABLE IF NOT EXISTS context_markers(
          id INTEGER PRIMARY KEY, workspace_id TEXT, summary TEXT,
          covered_from_id INT, covered_to_id INT, covered_count INT,
          kind TEXT DEFAULT 'extractive', created REAL);
          CREATE TABLE IF NOT EXISTS ui_prefs(
          workspace_id TEXT, key TEXT, value TEXT, updated REAL,
          PRIMARY KEY(workspace_id, key));""")
        for _c,_d in (("domain","TEXT"),("confidence","REAL DEFAULT 0"),("corrected","INT DEFAULT 0")):
            _ensure_column(self.db,"knowledge_entries",_c,_d)
        _ensure_column(self.db,"workspaces","deleted_at","REAL")  # P0-05 软删可恢复
        self.db.executescript("""CREATE TABLE IF NOT EXISTS revoked_tokens(
          token_hash TEXT PRIMARY KEY, revoked_at REAL, reason TEXT DEFAULT '');
          CREATE TABLE IF NOT EXISTS backup_log(
          id INTEGER PRIMARY KEY, workspace_id TEXT, path TEXT, ok INT,
          detail TEXT DEFAULT '', ts REAL);
          CREATE TABLE IF NOT EXISTS model_usage(
          id INTEGER PRIMARY KEY, ts REAL, workspace_id TEXT, task_id TEXT,
          role TEXT, model TEXT, provider_name TEXT, endpoint TEXT,
          known INT DEFAULT 0, source TEXT, input_tokens INT, output_tokens INT,
          total_tokens INT, cached_tokens INT, reasoning_tokens INT);
          CREATE TABLE IF NOT EXISTS mcp_servers(
          id INTEGER PRIMARY KEY, workspace_id TEXT, name TEXT, transport TEXT,
          command TEXT DEFAULT '', url TEXT DEFAULT '', enabled INT DEFAULT 1,
          created REAL, UNIQUE(workspace_id, name));
          CREATE TABLE IF NOT EXISTS device_jobs(
          id TEXT PRIMARY KEY, workspace_id TEXT, device_id TEXT, goal TEXT,
          state TEXT DEFAULT 'pending', result TEXT DEFAULT '',
          created REAL, claimed REAL, finished REAL);""")
        self.db.execute("INSERT OR IGNORE INTO workspaces(id,name,created) VALUES(?,?,?)",
                        (DEFAULT_WORKSPACE, "默认空间", time.time()))
        self.db.commit()
        self._lock = self.db._lock  # 与连接同一把锁:任务线程落库与API并发写不互撞
        from .artifacts import ArtifactStore
        self.artifacts = ArtifactStore(self.db, self.files_root)
        self.artifacts._lock = self._lock
        from .providers import ProviderStore
        self.providers = ProviderStore(self.db, os.path.join(
            os.path.dirname(os.path.abspath(path)), "provider-secrets.json"))

    # ---- P2-01 真实用量账本 ----
    def record_usage(self, rec):
        self.db.execute("INSERT INTO model_usage(ts,workspace_id,task_id,role,model,"
          "provider_name,endpoint,known,source,input_tokens,output_tokens,total_tokens,"
          "cached_tokens,reasoning_tokens) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          (rec.get("ts") or time.time(), rec.get("workspace_id") or "default",
           rec.get("task_id") or "", rec.get("role") or "", rec.get("model") or "",
           rec.get("provider_name") or "", rec.get("endpoint") or "",
           1 if rec.get("known") else 0, rec.get("source") or "unknown",
           rec.get("input_tokens"), rec.get("output_tokens"), rec.get("total_tokens"),
           rec.get("cached_tokens"), rec.get("reasoning_tokens")))
        self.db.commit()
    def usage_records(self, wid=None, task_id=None, limit=200):
        q="SELECT * FROM model_usage WHERE 1=1"; args=[]
        if wid: q+=" AND workspace_id=?"; args.append(wid)
        if task_id: q+=" AND task_id=?"; args.append(task_id)
        q+=" ORDER BY id DESC LIMIT ?"; args.append(max(1,min(2000,int(limit))))
        return [dict(r) for r in self.db.execute(q, tuple(args))][::-1]
    def usage_summary(self, wid=None, task_id=None):
        from .usage import summarize
        recs=self.usage_records(wid, task_id, limit=2000)
        out=summarize(recs); out["records"]=recs[-50:]; return out
    # ---- P2 MCP 服务器配置(运行时工具循环调用) ----
    def add_mcp_server(self, wid, name, transport="stdio", command="", url="", enabled=True):
        name=(name or "").strip()
        if not name: raise ValueError("MCP 服务器名必填")
        if transport not in ("stdio","http"): raise ValueError("transport 须 stdio/http")
        if transport=="stdio" and not str(command or "").strip(): raise ValueError("stdio 须填 command")
        if transport=="http" and not str(url or "").strip().startswith(("http://","https://")):
            raise ValueError("http 须填 http(s) url")
        self.db.execute("INSERT INTO mcp_servers(workspace_id,name,transport,command,url,enabled,created)"
          " VALUES(?,?,?,?,?,?,?) ON CONFLICT(workspace_id,name) DO UPDATE SET"
          " transport=excluded.transport,command=excluded.command,url=excluded.url,enabled=excluded.enabled",
          (wid,name,transport,str(command or ""),str(url or ""),1 if enabled else 0,time.time()))
        self.db.commit(); return self.mcp_server(wid,name)
    def mcp_server(self, wid, name):
        r=self.db.execute("SELECT * FROM mcp_servers WHERE workspace_id=? AND name=?",(wid,name)).fetchone()
        return dict(r) if r else None
    def list_mcp_servers(self, wid, enabled_only=False):
        q="SELECT * FROM mcp_servers WHERE workspace_id=?"
        if enabled_only: q+=" AND enabled=1"
        return [dict(r) for r in self.db.execute(q+" ORDER BY id",(wid,))]
    def delete_mcp_server(self, wid, name):
        cur=self.db.execute("DELETE FROM mcp_servers WHERE workspace_id=? AND name=?",(wid,name))
        self.db.commit(); return {"deleted": name, "removed": cur.rowcount}
    # ---- P2 跨设备派活:设备轮询认领+回传(协议真实现,真实设备未验证) ----
    def dispatch_device_job(self, wid, device_id, goal):
        if not str(goal or "").strip(): raise ValueError("goal 必填")
        jid=uuid.uuid4().hex[:12]
        self.db.execute("INSERT INTO device_jobs(id,workspace_id,device_id,goal,state,created)"
                        " VALUES(?,?,?,?, 'pending',?)",(jid,wid,device_id,goal,time.time()))
        self.db.commit(); return self.device_job(jid)
    def device_job(self, jid):
        r=self.db.execute("SELECT * FROM device_jobs WHERE id=?",(jid,)).fetchone()
        return dict(r) if r else None
    def claim_device_jobs(self, device_id, limit=5):
        rows=[dict(r) for r in self.db.execute(
            "SELECT * FROM device_jobs WHERE device_id=? AND state='pending' ORDER BY created LIMIT ?",
            (device_id, max(1,min(20,int(limit)))))]
        out=[]
        for j in rows:  # 原子认领:并发轮询不重复派
            cur=self.db.execute("UPDATE device_jobs SET state='claimed',claimed=? WHERE id=? AND state='pending'",
                                (time.time(), j["id"]))
            if cur.rowcount: j["state"]="claimed"; out.append(j)
        self.db.commit(); return out
    def finish_device_job(self, jid, ok, result=""):
        cur=self.db.execute("UPDATE device_jobs SET state=?,result=?,finished=? WHERE id=? AND state IN ('pending','claimed')",
                            ("done" if ok else "failed", str(result or "")[:8000], time.time(), jid))
        self.db.commit()
        if not cur.rowcount: raise ValueError("作业不存在或已终态")
        return self.device_job(jid)
    def list_device_jobs(self, wid, limit=50):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM device_jobs WHERE workspace_id=? ORDER BY created DESC LIMIT ?",
            (wid, max(1,min(200,int(limit)))))]
    # ---- 空间 ----
    def create_workspace(self, name, wid=None):
        wid = wid or uuid.uuid4().hex[:12]
        self.db.execute("INSERT INTO workspaces(id,name,created) VALUES(?,?,?)", (wid, name, time.time()))
        self.db.commit(); return {"id": wid, "name": name}
    def get_pref(self, wid, key, default=None):
        r = self.db.execute("SELECT value FROM ui_prefs WHERE workspace_id=? AND key=?",
                            (wid, key)).fetchone()
        return r["value"] if r else default
    def set_pref(self, wid, key, value):
        self.db.execute("INSERT INTO ui_prefs VALUES(?,?,?,?) "
                        "ON CONFLICT(workspace_id,key) DO UPDATE SET value=excluded.value,updated=excluded.updated",
                        (wid, key, value, time.time())); self.db.commit()
        return value
    def list_workspaces(self, include_deleted=False):
        q="SELECT * FROM workspaces"+("" if include_deleted else " WHERE deleted_at IS NULL")+" ORDER BY created"
        return [dict(r) for r in self.db.execute(q)]
    def get_workspace(self, wid):
        r = self.db.execute("SELECT * FROM workspaces WHERE id=?", (wid,)).fetchone()
        return dict(r) if r else None
    def rename_workspace(self, wid, name):
        # round12 补:空间改名(前端左栏行内改名对接)
        name=(name or "").strip()
        if not name: raise ValueError("空间名必填")
        if not self.get_workspace(wid): raise ValueError(f"空间不存在 {wid}")
        self.db.execute("UPDATE workspaces SET name=? WHERE id=?",(name,wid));self.db.commit()
        return self.get_workspace(wid)
    def delete_workspace(self, wid, purge=False):
        """P0-05 删除保护:默认软删(数据保留可恢复),purge=True 才硬删。"""
        if wid == DEFAULT_WORKSPACE: raise ValueError("默认空间不可删除")
        ws=self.get_workspace(wid)
        if not ws: raise ValueError(f"空间不存在 {wid}")
        if not purge:
            self.db.execute("UPDATE workspaces SET deleted_at=? WHERE id=?",(time.time(),wid))
            self.db.commit(); return {"deleted": wid, "soft": True, "recoverable": True}
        self.artifacts.delete_workspace(wid)
        for tbl in ("organ_configs", "knowledge_entries", "devices", "schedules", "learning_log", "chat_messages", "workspace_tokens", "goals", "ideas", "organ_bindings", "decision_sheets", "execution_reports", "work_areas", "followups", "subagent_runs", "context_markers", "ui_prefs"):
            try: self.db.execute(f"DELETE FROM {tbl} WHERE workspace_id=?", (wid,))
            except Exception: pass
        self.db.execute("DELETE FROM workspaces WHERE id=?", (wid,)); self.db.commit()
        return {"deleted": wid, "soft": False}
    def restore_workspace(self, wid):
        ws=self.get_workspace(wid)
        if not ws: raise ValueError(f"空间不存在 {wid}")
        self.db.execute("UPDATE workspaces SET deleted_at=NULL WHERE id=?",(wid,)); self.db.commit()
        return self.get_workspace(wid)
    # ---- P0-02 令牌撤销(退出/失效) ----
    def revoke_token(self, token, reason="logout"):
        if not token: raise ValueError("token 必填")
        h=hashlib.sha256(token.encode()).hexdigest()
        self.db.execute("INSERT OR REPLACE INTO revoked_tokens VALUES(?,?,?)",(h,time.time(),reason))
        self.db.commit(); return {"revoked": True}
    def token_revoked(self, token):
        if not token: return False
        h=hashlib.sha256(token.encode()).hexdigest()
        return self.db.execute("SELECT 1 FROM revoked_tokens WHERE token_hash=?",(h,)).fetchone() is not None
    def revoke_workspace_token(self, wid):
        self.db.execute("DELETE FROM workspace_tokens WHERE workspace_id=?",(wid,)); self.db.commit()
        return {"revoked_workspace_token": wid}
    # ---- P0-03 调度原子认领 ----
    def claim_schedule(self, sid, expected_next_run, now=None):
        now=now or time.time(); s=self.schedule(sid)
        if not s: return False
        cur=self.db.execute(
          "UPDATE schedules SET next_run=? WHERE id=? AND enabled=1 AND next_run=?",
          (now+s["interval_s"], sid, expected_next_run)); self.db.commit()
        return cur.rowcount==1
    def release_schedule_claim(self, sid, retry_at):
        self.db.execute("UPDATE schedules SET next_run=? WHERE id=?",(retry_at,sid)); self.db.commit()
    # ---- P0-05 备份/导入恢复(不含供应商密钥/令牌) ----
    BACKUP_TABLES=("chat_messages","knowledge_entries","goals","ideas","schedules",
                   "learning_log","decision_sheets","execution_reports","followups",
                   "subagent_runs","context_markers","ui_prefs","organ_configs","work_areas")
    def backup_workspace(self, wid):
        ws=self.get_workspace(wid)
        if not ws: raise ValueError(f"空间不存在 {wid}")
        data={"format":"modular-agent-backup","version":1,"exported_at":time.time(),
              "workspace":{"name":ws["name"]},"tables":{},"files":[],
              "excludes":["provider_secrets","workspace_tokens","service_token"]}
        for tbl in self.BACKUP_TABLES:
            try: data["tables"][tbl]=[dict(r) for r in self.db.execute(
                f"SELECT * FROM {tbl} WHERE workspace_id=?",(wid,))]
            except Exception: data["tables"][tbl]=[]
        for meta in self.artifacts.list_files(wid):
            try:
                m,raw=self.artifacts.read_file(meta["id"])
                data["files"].append({"name":m["name"],"content_type":m["content_type"],
                    "sha256":m["sha256"],"content_base64":base64.b64encode(raw).decode()})
            except Exception as e:
                data["files"].append({"name":meta["name"],"error":str(e)[:200]})
        payload=json.dumps(data,ensure_ascii=False,sort_keys=True)
        data["checksum"]=hashlib.sha256(payload.encode()).hexdigest()
        return data
    def import_backup(self, data, name=None):
        """导入预检后恢复到独立新空间,不覆盖原空间;任务不重放(仅记录)。"""
        if not isinstance(data,dict) or data.get("format")!="modular-agent-backup":
            raise ValueError("备份格式不符")
        if int(data.get("version") or 0)!=1: raise ValueError("备份版本不兼容")
        chk=data.get("checksum"); body={k:v for k,v in data.items() if k!="checksum"}
        expect=hashlib.sha256(json.dumps(body,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        if chk!=expect: raise ValueError("备份校验和不符,拒绝导入")
        ws=self.create_workspace(name or ((data.get("workspace") or {}).get("name") or "恢复空间")+"(恢复)")
        wid=ws["id"]; counts={}
        for tbl,rows in (data.get("tables") or {}).items():
            if tbl not in self.BACKUP_TABLES or not isinstance(rows,list): continue
            n=0
            for row in rows:
                if not isinstance(row,dict): continue
                cols=[c[1] for c in self.db.execute(f"PRAGMA table_info({tbl})")]
                use={k:v for k,v in row.items() if k in cols and k!="id"}
                if "workspace_id" in cols: use["workspace_id"]=wid
                if tbl=="schedules": use["enabled"]=0  # 恢复不自动重放/补发
                if tbl=="followups" and use.get("state")=="queued": use["state"]="cancelled"
                if not use: continue
                try:
                    self.db.execute(f"INSERT INTO {tbl}({','.join(use)}) VALUES({','.join('?'*len(use))})",
                                    tuple(use.values())); n+=1
                except Exception: pass
            counts[tbl]=n
        self.db.commit(); files=0
        for f in data.get("files") or []:
            if not isinstance(f,dict) or not f.get("content_base64"): continue
            raw=base64.b64decode(f["content_base64"])
            if f.get("sha256") and hashlib.sha256(raw).hexdigest()!=f["sha256"]:
                raise ValueError(f"文件校验失败: {f.get('name')}")
            self.artifacts.upload(wid,f.get("name") or "file",
                f.get("content_type") or "application/octet-stream",f["content_base64"]); files+=1
        return {"workspace":ws,"counts":counts,"files":files,"replayed_tasks":False}
    def auto_backup(self, wid, keep=7):
        """自动备份到数据目录 backups/,轮转保留 keep 份,状态入 backup_log。"""
        root=os.path.join(os.path.dirname(os.path.abspath(self.path)),"backups")
        os.makedirs(root,exist_ok=True)
        path=os.path.join(root,f"{wid}-{int(time.time())}.json")
        try:
            data=self.backup_workspace(wid)
            with open(path,"w",encoding="utf-8") as f: json.dump(data,f,ensure_ascii=False)
            ok,detail=1,f"{len(data['files'])} files"
        except Exception as e:
            ok,detail=0,str(e)[:300]
        self.db.execute("INSERT INTO backup_log(workspace_id,path,ok,detail,ts) VALUES(?,?,?,?,?)",
                        (wid,path if ok else "",ok,detail,time.time())); self.db.commit()
        if ok:
            olds=sorted([os.path.join(root,x) for x in os.listdir(root)
                         if x.startswith(wid+"-")],key=os.path.getmtime)
            for p in olds[:-keep] if len(olds)>keep else []:
                try: os.remove(p)
                except OSError: pass
        return {"ok":bool(ok),"path":path if ok else "","detail":detail}
    def backup_status(self, wid):
        r=self.db.execute("SELECT * FROM backup_log WHERE workspace_id=? ORDER BY id DESC LIMIT 1",
                          (wid,)).fetchone()
        return dict(r) if r else {"ok":None,"detail":"尚未自动备份"}
    # ---- 目标 / 点子(round12 补,按空间) ----
    def add_goal(self, wid, title, detail=""):
        now=time.time();cur=self.db.execute(
          "INSERT INTO goals(workspace_id,title,detail,created,updated) VALUES(?,?,?,?,?)",
          (wid,title,detail,now,now));self.db.commit();return self.goal(cur.lastrowid)
    def goal(self, gid):
        r=self.db.execute("SELECT * FROM goals WHERE id=?",(gid,)).fetchone()
        return dict(r) if r else None
    def list_goals(self, wid):
        return [dict(r) for r in self.db.execute(
          "SELECT * FROM goals WHERE workspace_id=? ORDER BY id DESC",(wid,))]
    def update_goal(self, gid, title=None, detail=None, status=None, progress=None):
        g=self.goal(gid)
        if not g: raise ValueError(f"目标不存在 {gid}")
        if status is not None and status not in ("active","done","paused","dropped"):
            raise ValueError("status 须为 active/done/paused/dropped")
        if progress is not None and not (0<=int(progress)<=100): raise ValueError("progress 须为 0-100")
        self.db.execute("UPDATE goals SET title=?,detail=?,status=?,progress=?,updated=? WHERE id=?",
          (title if title is not None else g["title"],detail if detail is not None else g["detail"],
           status if status is not None else g["status"],
           int(progress) if progress is not None else g["progress"],time.time(),gid))
        self.db.commit();return self.goal(gid)
    def delete_goal(self, gid):
        if not self.goal(gid): raise ValueError(f"目标不存在 {gid}")
        self.db.execute("DELETE FROM goals WHERE id=?",(gid,));self.db.commit();return {"deleted":gid}
    def add_idea(self, wid, title, body=""):
        now=time.time();cur=self.db.execute(
          "INSERT INTO ideas(workspace_id,title,body,created,updated) VALUES(?,?,?,?,?)",
          (wid,title,body,now,now));self.db.commit();return self.idea(cur.lastrowid)
    def idea(self, iid):
        r=self.db.execute("SELECT * FROM ideas WHERE id=?",(iid,)).fetchone()
        return dict(r) if r else None
    def list_ideas(self, wid):
        return [dict(r) for r in self.db.execute(
          "SELECT * FROM ideas WHERE workspace_id=? ORDER BY id DESC",(wid,))]
    def update_idea(self, iid, title=None, body=None, status=None):
        i=self.idea(iid)
        if not i: raise ValueError(f"点子不存在 {iid}")
        if status is not None and status not in ("new","doing","done","dropped"):
            raise ValueError("status 须为 new/doing/done/dropped")
        self.db.execute("UPDATE ideas SET title=?,body=?,status=?,updated=? WHERE id=?",
          (title if title is not None else i["title"],body if body is not None else i["body"],
           status if status is not None else i["status"],time.time(),iid))
        self.db.commit();return self.idea(iid)
    def delete_idea(self, iid):
        if not self.idea(iid): raise ValueError(f"点子不存在 {iid}")
        self.db.execute("DELETE FROM ideas WHERE id=?",(iid,));self.db.commit();return {"deleted":iid}
    def search(self, wid, query, limit=20):
        """跨对话/目标/点子/知识/文件统一搜索(本空间)。"""
        q=f"%{query}%";out={"messages":[],"goals":[],"ideas":[],"knowledge":[],"files":[]}
        out["messages"]=[dict(r) for r in self.db.execute(
          "SELECT id,role,type,content,task_id,ts FROM chat_messages WHERE workspace_id=? AND content LIKE ? ORDER BY id DESC LIMIT ?",(wid,q,limit))]
        out["goals"]=[dict(r) for r in self.db.execute(
          "SELECT * FROM goals WHERE workspace_id=? AND (title LIKE ? OR detail LIKE ?) ORDER BY id DESC LIMIT ?",(wid,q,q,limit))]
        out["ideas"]=[dict(r) for r in self.db.execute(
          "SELECT * FROM ideas WHERE workspace_id=? AND (title LIKE ? OR body LIKE ?) ORDER BY id DESC LIMIT ?",(wid,q,q,limit))]
        out["knowledge"]=[dict(r) for r in self.db.execute(
          "SELECT * FROM knowledge_entries WHERE workspace_id=? AND (title LIKE ? OR body LIKE ?) ORDER BY id DESC LIMIT ?",(wid,q,q,limit))]
        out["files"]=[f for f in self.artifacts.list_files(wid) if query.lower() in f["name"].lower()][:limit]
        return out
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
    def add_knowledge(self, wid, title, body, domain=None):
        # 入库自动分类(领域标签+置信度);显式 domain=人工指定,置信度1
        from .knowledge_classify import classify_knowledge, DEFAULT_DOMAINS
        if domain:
            if domain not in DEFAULT_DOMAINS: raise ValueError(f"未知领域: {domain}")
            conf, corrected = 1.0, 1
        else:
            domain, conf = classify_knowledge(f"{title} {body}"); corrected = 0
        cur = self.db.execute("INSERT INTO knowledge_entries(workspace_id,title,body,created,domain,confidence,corrected) VALUES(?,?,?,?,?,?,?)",
                              (wid, title, body, time.time(), domain, conf, corrected))
        self.db.commit(); return cur.lastrowid
    def get_knowledge(self, wid, kid):
        r=self.db.execute("SELECT * FROM knowledge_entries WHERE workspace_id=? AND id=?",(wid,kid)).fetchone()
        return dict(r) if r else None
    def correct_knowledge(self, wid, kid, domain):
        from .knowledge_classify import DEFAULT_DOMAINS
        if domain is not None and domain not in DEFAULT_DOMAINS: raise ValueError(f"未知领域: {domain}")
        if not self.get_knowledge(wid,kid): raise KeyError("知识不存在")
        self.db.execute("UPDATE knowledge_entries SET domain=?,confidence=?,corrected=1 WHERE workspace_id=? AND id=?",
                        (domain, 1.0 if domain else 0.0, wid, kid)); self.db.commit()
        return self.get_knowledge(wid,kid)
    def knowledge_domains(self, wid):
        return [dict(r) for r in self.db.execute(
            "SELECT domain,COUNT(*) n FROM knowledge_entries WHERE workspace_id=? GROUP BY domain ORDER BY n DESC",(wid,))]
    def search_knowledge(self, wid, query="", limit=10, domain=None):
        sql="SELECT * FROM knowledge_entries WHERE workspace_id=? AND (title LIKE ? OR body LIKE ?)"
        args=[wid, f"%{query}%", f"%{query}%"]
        if domain: sql+=" AND domain=?"; args.append(domain)
        sql+=" ORDER BY id DESC LIMIT ?"; args.append(limit)
        return [dict(r) for r in self.db.execute(sql,args)]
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
    def add_schedule(self, wid, goal, interval_s, budget_calls=0, require_approval=False, first_delay_s=None):
        # 全量测试补:间隔下限防 tick 刷任务,预算边界
        if not (goal or "").strip(): raise ValueError("goal 必填")
        interval_s=float(interval_s)
        if not (60<=interval_s<=30*86400): raise ValueError("interval_s 须为 60-2592000 秒")
        if not (0<=int(budget_calls)<=100000): raise ValueError("budget_calls 须为 0(不限)或正整数")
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
        if not self.schedule(sid): raise ValueError(f"预定任务不存在 {sid}")
        self.db.execute("UPDATE schedules SET enabled=? WHERE id=?", (1 if enabled else 0, sid))
        self.db.commit(); return self.schedule(sid)
    def delete_schedule(self, sid):
        if not self.schedule(sid): raise ValueError(f"预定任务不存在 {sid}")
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
    # ---- 决策/执行分层: 决策单与执行回传落库 ----
    def save_decision_sheet(self, sheet):
        with self._lock: return self._save_sheet(sheet)
    def _save_sheet(self, sheet):
        self.db.execute("INSERT OR REPLACE INTO decision_sheets VALUES(?,?,?,?,?,?,?)",
            (sheet["id"], sheet.get("workspace_id","default"), sheet["task_id"],
             sheet.get("round",1), sheet.get("kind","initial"),
             json.dumps(sheet,ensure_ascii=False), sheet.get("created",time.time())))
        self.db.commit(); return sheet
    def save_execution_report(self, report):
        with self._lock: return self._save_report(report)
    def _save_report(self, report):
        self.db.execute("INSERT OR REPLACE INTO execution_reports VALUES(?,?,?,?,?,?,?)",
            (report["id"], report.get("workspace_id","default"), report["task_id"],
             report.get("attempt",1), 1 if report.get("ok") else 0,
             json.dumps(report,ensure_ascii=False), report.get("created",time.time())))
        self.db.commit(); return report
    def layered_records(self, task_id, workspace_id=None):
        def rows(tbl):
            sql=f"SELECT payload FROM {tbl} WHERE task_id=?"; args=[task_id]
            if workspace_id: sql+=" AND workspace_id=?"; args.append(workspace_id)
            return [json.loads(r[0]) for r in self.db.execute(sql+" ORDER BY created",args)]
        return {"decision_sheets":rows("decision_sheets"),
                "execution_reports":rows("execution_reports")}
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

    # ---- 工作区域配置(路径/权限/越界拦截,输入框可切换) ----
    WORK_AREA_PERMISSIONS = ("ask", "full", "readonly")
    def list_work_areas(self, wid):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM work_areas WHERE workspace_id=? ORDER BY id", (wid,))]
    def active_work_area(self, wid):
        r = self.db.execute(
            "SELECT * FROM work_areas WHERE workspace_id=? AND is_active=1 ORDER BY id LIMIT 1",
            (wid,)).fetchone()
        if r: return dict(r)
        rows = self.list_work_areas(wid)
        return rows[0] if rows else None
    def add_work_area(self, wid, name, path, permission="ask", activate=True):
        if not self.get_workspace(wid): raise ValueError(f"空间不存在 {wid}")
        name = (name or "").strip() or "工作区域"
        path = os.path.realpath(os.path.expanduser(str(path or "").strip()))
        if not path or not os.path.isdir(path):
            raise ValueError(f"工作区域路径不存在或不是目录: {path}")
        if permission not in self.WORK_AREA_PERMISSIONS:
            raise ValueError("permission 须为 ask/full/readonly")
        with self._lock:
            if activate:
                self.db.execute("UPDATE work_areas SET is_active=0 WHERE workspace_id=?", (wid,))
            cur = self.db.execute(
                "INSERT INTO work_areas(workspace_id,name,path,permission,is_active,created,updated)"
                " VALUES(?,?,?,?,?,?,?)",
                (wid, name, path, permission, 1 if activate else 0, time.time(), time.time()))
            self.db.commit(); aid = cur.lastrowid
        return dict(self.db.execute("SELECT * FROM work_areas WHERE id=?", (aid,)).fetchone())
    def update_work_area(self, wid, aid, name=None, path=None, permission=None, activate=None):
        row = self.db.execute("SELECT * FROM work_areas WHERE id=? AND workspace_id=?",
                              (aid, wid)).fetchone()
        if not row: raise ValueError("工作区域不存在")
        row = dict(row)
        if path is not None:
            path = os.path.realpath(os.path.expanduser(str(path).strip()))
            if not os.path.isdir(path):
                raise ValueError(f"工作区域路径不存在或不是目录: {path}")
            row["path"] = path
        if permission is not None:
            if permission not in self.WORK_AREA_PERMISSIONS:
                raise ValueError("permission 须为 ask/full/readonly")
            row["permission"] = permission
        if name is not None:
            row["name"] = (name or "").strip() or row["name"]
        with self._lock:
            if activate:
                self.db.execute("UPDATE work_areas SET is_active=0 WHERE workspace_id=?", (wid,))
                row["is_active"] = 1
            self.db.execute(
                "UPDATE work_areas SET name=?,path=?,permission=?,is_active=?,updated=? WHERE id=?",
                (row["name"], row["path"], row["permission"], row["is_active"], time.time(), aid))
            self.db.commit()
        return dict(self.db.execute("SELECT * FROM work_areas WHERE id=?", (aid,)).fetchone())
    def delete_work_area(self, wid, aid):
        with self._lock:
            cur = self.db.execute("DELETE FROM work_areas WHERE id=? AND workspace_id=?", (aid, wid))
            self.db.commit()
            if not cur.rowcount: raise ValueError("工作区域不存在")
            if not self.active_work_area(wid):
                rows = self.list_work_areas(wid)
                if rows:
                    self.db.execute("UPDATE work_areas SET is_active=1 WHERE id=?", (rows[0]["id"],))
                    self.db.commit()
        return {"deleted": aid}
    @staticmethod
    def path_inside(area_path, target):
        """越界判定: realpath 后须等于区域根或在其下(符号链接逃逸同样拦截)。"""
        root = os.path.realpath(area_path)
        p = target if os.path.isabs(str(target)) else os.path.join(root, str(target))
        p = os.path.realpath(p)
        return (p == root or p.startswith(root + os.sep)), p, root
    # ---- 执行中排队追问 ----
    def add_followup(self, wid, task_id, text):
        text = (text or "").strip()
        if not text: raise ValueError("追问内容必填")
        with self._lock:
            cur = self.db.execute(
                "INSERT INTO followups(workspace_id,task_id,text,state,created) VALUES(?,?,?,'queued',?)",
                (wid, task_id, text, time.time()))
            self.db.commit(); fid = cur.lastrowid
        return dict(self.db.execute("SELECT * FROM followups WHERE id=?", (fid,)).fetchone())
    def list_followups(self, task_id=None, wid=None, state=None):
        q = "SELECT * FROM followups"; conds = []; args = []
        if task_id: conds.append("task_id=?"); args.append(task_id)
        if wid: conds.append("workspace_id=?"); args.append(wid)
        if state: conds.append("state=?"); args.append(state)
        if conds: q += " WHERE " + " AND ".join(conds)
        return [dict(r) for r in self.db.execute(q + " ORDER BY id", args)]
    def set_followup_state(self, fid, state, new_task_id=None):
        with self._lock:
            self.db.execute(
                "UPDATE followups SET state=?,new_task_id=?,applied_ts=? WHERE id=?",
                (state, new_task_id, time.time(), fid))
            self.db.commit()
        r = self.db.execute("SELECT * FROM followups WHERE id=?", (fid,)).fetchone()
        return dict(r) if r else None
    # ---- 子代理并行卡片(父任务 -> 子任务映射,状态以子任务为准) ----
    def add_subagent_run(self, wid, parent_task_id, child_task_id, title, goal):
        with self._lock:
            cur = self.db.execute(
                "INSERT INTO subagent_runs(workspace_id,parent_task_id,child_task_id,title,goal,created)"
                " VALUES(?,?,?,?,?,?)",
                (wid, parent_task_id, child_task_id, title, goal, time.time()))
            self.db.commit(); rid = cur.lastrowid
        return dict(self.db.execute("SELECT * FROM subagent_runs WHERE id=?", (rid,)).fetchone())
    def list_subagent_runs(self, parent_task_id):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM subagent_runs WHERE parent_task_id=? ORDER BY id", (parent_task_id,))]
    # ---- 上下文压缩标记(原文保留,可展开) ----
    def save_context_marker(self, wid, marker):
        """同覆盖区间去重: 已有标记直接返回,不重复落。"""
        r = self.db.execute(
            "SELECT * FROM context_markers WHERE workspace_id=? AND covered_from_id=? AND covered_to_id=?",
            (wid, marker.get("covered_from_id"), marker.get("covered_to_id"))).fetchone()
        if r: return dict(r)
        with self._lock:
            cur = self.db.execute(
                "INSERT INTO context_markers(workspace_id,summary,covered_from_id,covered_to_id,"
                "covered_count,kind,created) VALUES(?,?,?,?,?,?,?)",
                (wid, marker.get("summary", ""), marker.get("covered_from_id"),
                 marker.get("covered_to_id"), marker.get("covered_count", 0),
                 marker.get("kind", "extractive"), time.time()))
            self.db.commit(); mid = cur.lastrowid
        return dict(self.db.execute("SELECT * FROM context_markers WHERE id=?", (mid,)).fetchone())
    def context_marker(self, wid, mid):
        r = self.db.execute("SELECT * FROM context_markers WHERE id=? AND workspace_id=?",
                            (mid, wid)).fetchone()
        return dict(r) if r else None
    def list_context_markers(self, wid, limit=20):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM context_markers WHERE workspace_id=? ORDER BY id DESC LIMIT ?",
            (wid, limit))]
    def chat_message(self, wid, mid):
        r = self.db.execute("SELECT * FROM chat_messages WHERE id=? AND workspace_id=?",
                            (mid, wid)).fetchone()
        if not r: return None
        d = dict(r); d["meta"] = json.loads(d["meta"] or "{}"); return d
    def chat_messages_range(self, wid, from_id, to_id):
        out = []
        for r in self.db.execute(
                "SELECT * FROM chat_messages WHERE workspace_id=? AND id>=? AND id<=? ORDER BY id",
                (wid, from_id, to_id)):
            d = dict(r); d["meta"] = json.loads(d["meta"] or "{}"); out.append(d)
        return out
    def audit_since(self, wid, since_ts, limit=50):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM audit_log WHERE workspace_id=? AND ts>=? ORDER BY id DESC LIMIT ?",
            (wid, since_ts, limit))]


def extract_learning_candidate(task, result):
    """从任务产物提炼一条记忆候选文本(规则提炼,不冒充模型总结)。"""
    res = (result or {}).get("result") or {}
    note = res.get("note") or res.get("path") or res.get("content") or ""
    summary = f"任务「{task.goal}」完成(state={task.state})" + (f",产物:{str(note)[:200]}" if note else "")
    return summary
