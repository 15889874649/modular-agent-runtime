"""任务产物闭环(round11,sol任务207设计适配真实签名)。

文件元数据与任务关联存 hosted 同库(files/task_artifacts 两表),内容按空间隔离
目录落盘: <files_root>/<sha256(workspace_id)[:16]>/<file_id>-<安全文件名>。
上传走 base64 JSON(单文件上限 10MiB),下载前校验 sha256 与元数据一致。
本模块只管存储与校验;空间权限判定在 service 层(管理员/空间令牌作用域)。
"""
import base64, binascii, hashlib, os, re, shutil, threading, time, uuid

MAX_FILE_BYTES = 10 * 1024 * 1024  # 10MiB(解码后)

class ArtifactError(Exception):
    """带 HTTP 状态码的产物错误,service 层直接映射。"""
    def __init__(self, status, message):
        super().__init__(message); self.status = status; self.message = message

def _safe_name(name):
    base = os.path.basename(str(name or "").strip().replace("\\", "/"))
    base = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", base).strip("._")
    return (base or "file")[:120]

class ArtifactStore:
    """db: 与 WorkspaceStore 共用 sqlite 连接;root: 文件落盘根目录。"""
    def __init__(self, db, root):
        self.db = db; self.root = os.path.abspath(root)
        self._lock = threading.Lock()
        os.makedirs(self.root, exist_ok=True)
        self.db.executescript("""CREATE TABLE IF NOT EXISTS files(
          id TEXT PRIMARY KEY, workspace_id TEXT, name TEXT, content_type TEXT,
          size INT, sha256 TEXT, storage_path TEXT, created REAL);
          CREATE TABLE IF NOT EXISTS task_artifacts(
          task_id TEXT, file_id TEXT, workspace_id TEXT, role TEXT DEFAULT 'artifact',
          created REAL, PRIMARY KEY(task_id, file_id, role));
          CREATE TABLE IF NOT EXISTS change_reviews(
          id INTEGER PRIMARY KEY, workspace_id TEXT, task_id TEXT, file_id TEXT,
          role TEXT DEFAULT 'artifact', status TEXT DEFAULT 'pending',
          actor TEXT DEFAULT '', created REAL, updated REAL,
          UNIQUE(task_id, file_id, role));""")
        self.db.commit()

    def _ws_dir(self, workspace_id):
        # 空间 id 可能含路径字符,目录名用哈希,杜绝路径穿越与跨空间串目录
        return os.path.join(self.root, hashlib.sha256(
            str(workspace_id).encode()).hexdigest()[:16])

    @staticmethod
    def _meta(row):
        d = dict(row); d.pop("storage_path", None)
        d["download_url"] = f"/files/{d['id']}/download"
        return d

    def upload(self, workspace_id, name, content_type, content_base64):
        if not isinstance(content_base64, str):
            raise ArtifactError(400, "content_base64 必填(字符串)")
        encoded = "".join(content_base64.split())
        # 解码前先按编码长度拦截,避免超大 payload 进内存解码
        if len(encoded) > (MAX_FILE_BYTES * 4 // 3) + 1024:
            raise ArtifactError(413, f"文件超过 {MAX_FILE_BYTES // 1024 // 1024}MiB 上限")
        try:
            data = base64.b64decode(encoded, validate=True) if encoded else b""
        except (binascii.Error, ValueError):
            raise ArtifactError(400, "content_base64 不是合法 base64")
        if len(data) > MAX_FILE_BYTES:
            raise ArtifactError(413, f"文件超过 {MAX_FILE_BYTES // 1024 // 1024}MiB 上限")
        safe = _safe_name(name)
        if not str(name or "").strip():
            raise ArtifactError(400, "name 必填")
        file_id = uuid.uuid4().hex
        ws_dir = self._ws_dir(workspace_id)
        rel = os.path.join(os.path.basename(ws_dir), f"{file_id}-{safe}")
        path = os.path.join(self.root, rel)
        digest = hashlib.sha256(data).hexdigest()
        with self._lock:
            os.makedirs(ws_dir, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "wb") as f: f.write(data)
            os.replace(tmp, path)
            try:
                self.db.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?,?)",
                    (file_id, workspace_id, safe,
                     str(content_type or "application/octet-stream")[:200],
                     len(data), digest, rel, time.time()))
                self.db.commit()
            except Exception:
                self.db.rollback()
                try: os.remove(path)
                except OSError: pass
                raise
        return self.get_file(file_id)

    def get_file(self, file_id):
        r = self.db.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        return self._meta(r) if r else None

    def list_files(self, workspace_id):
        return [self._meta(r) for r in self.db.execute(
            "SELECT * FROM files WHERE workspace_id=? ORDER BY created DESC, id DESC",
            (workspace_id,))]

    def read_file(self, file_id):
        """返回 (meta, bytes);下载前校验大小与 sha256,损坏如实报错不发坏文件。"""
        r = self.db.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        if not r: return None, None
        path = os.path.abspath(os.path.join(self.root, r["storage_path"]))
        if not path.startswith(self.root + os.sep):
            raise ArtifactError(500, "文件存储路径异常")
        if not os.path.isfile(path):
            raise ArtifactError(500, "文件内容缺失(元数据在、落盘文件不在)")
        with open(path, "rb") as f: data = f.read()
        if len(data) != r["size"] or hashlib.sha256(data).hexdigest() != r["sha256"]:
            raise ArtifactError(500, "文件校验失败(大小/sha256 与元数据不一致)")
        return self._meta(r), data

    def link_task_artifact(self, task_id, workspace_id, file_id, role="artifact"):
        """关联文件到任务;文件必须属同一空间,跨空间拒绝(403)。"""
        meta = self.get_file(file_id)
        if not meta: raise ArtifactError(404, "文件不存在")
        if meta["workspace_id"] != workspace_id:
            raise ArtifactError(403, "文件不属于任务所在空间,拒绝关联")
        role = str(role or "artifact")[:50]
        with self._lock:
            self.db.execute("INSERT OR IGNORE INTO task_artifacts VALUES(?,?,?,?,?)",
                            (task_id, file_id, workspace_id, role, time.time()))
            if role != "input":  # 产物即一条待审变更;输入附件不进变更审阅
                now=time.time()
                self.db.execute("""INSERT OR IGNORE INTO change_reviews
                  (workspace_id,task_id,file_id,role,status,created,updated)
                  VALUES(?,?,?,?, 'pending',?,?)""",
                  (workspace_id, task_id, file_id, role, now, now))
            self.db.commit()
        ch = self._change_for(task_id, file_id, role)
        return {"task_id": task_id, "file_id": file_id, "workspace_id": workspace_id,
                "role": role, "file": meta,
                "change_id": ch["id"] if ch else None,
                "change_status": ch["status"] if ch else None}

    def list_task_artifacts(self, task_id, workspace_id):
        out = []
        for r in self.db.execute(
                """SELECT ta.role, ta.created AS linked_at, f.* FROM task_artifacts ta
                   JOIN files f ON f.id=ta.file_id
                   WHERE ta.task_id=? AND ta.workspace_id=?
                   ORDER BY ta.created, f.id""", (task_id, workspace_id)):
            d = dict(r); role, linked_at = d.pop("role"), d.pop("linked_at")
            ch = self._change_for(task_id, d["id"], role)
            out.append({"task_id": task_id, "file_id": d["id"],
                        "workspace_id": workspace_id, "role": role,
                        "linked_at": linked_at, "file": self._meta(d),
                        "change_id": ch["id"] if ch else None,
                        "change_status": ch["status"] if ch else None})
        return out

    # ---- 变更审阅:任务产物待审 -> 接受 / 撤销(撤销摘下产物关联,文件保留) ----
    def _change_for(self, task_id, file_id, role):
        r = self.db.execute(
            "SELECT * FROM change_reviews WHERE task_id=? AND file_id=? AND role=?",
            (task_id, file_id, role)).fetchone()
        return dict(r) if r else None
    def _backfill_changes(self, workspace_id):
        now = time.time()
        self.db.execute("""INSERT OR IGNORE INTO change_reviews
          (workspace_id,task_id,file_id,role,status,created,updated)
          SELECT workspace_id,task_id,file_id,role,'pending',?,?
          FROM task_artifacts WHERE workspace_id=? AND role!='input'""",
          (now, now, workspace_id))
        self.db.commit()
    def list_changes(self, workspace_id, status=None):
        if status not in (None, "", "pending", "accepted", "undone"):
            raise ArtifactError(400, "status 须为 pending/accepted/undone")
        self._backfill_changes(workspace_id)
        q = """SELECT c.*, f.name AS file_name FROM change_reviews c
               JOIN files f ON f.id=c.file_id WHERE c.workspace_id=?"""
        args = [workspace_id]
        if status: q += " AND c.status=?"; args.append(status)
        out = []
        for r in self.db.execute(q + " ORDER BY c.updated DESC, c.id DESC", args):
            d = dict(r); meta = self.get_file(d["file_id"])
            d["file"] = meta; out.append(d)
        return out
    def get_change(self, change_id):
        r = self.db.execute("SELECT * FROM change_reviews WHERE id=?",
                            (change_id,)).fetchone()
        if not r: return None
        d = dict(r); d["file"] = self.get_file(d["file_id"]); return d
    def set_change_status(self, change_id, status, actor="user"):
        """accept: pending/undone -> accepted(撤销过的重新挂回产物);
        undo: pending/accepted -> undone(摘下任务产物关联,文件本身保留)。"""
        if status not in ("accepted", "undone"):
            raise ArtifactError(400, "status 须为 accepted/undone")
        ch = self.get_change(change_id)
        if not ch: raise ArtifactError(404, "变更不存在")
        if ch["status"] == status: return ch  # 幂等
        with self._lock:
            if status == "undone":
                self.db.execute(
                    "DELETE FROM task_artifacts WHERE task_id=? AND file_id=? AND role=?",
                    (ch["task_id"], ch["file_id"], ch["role"]))
            else:
                self.db.execute("INSERT OR IGNORE INTO task_artifacts VALUES(?,?,?,?,?)",
                    (ch["task_id"], ch["file_id"], ch["workspace_id"], ch["role"], time.time()))
            self.db.execute(
                "UPDATE change_reviews SET status=?, actor=?, updated=? WHERE id=?",
                (status, str(actor)[:80], time.time(), change_id))
            self.db.commit()
        return self.get_change(change_id)
    def delete_file(self, file_id):
        # round12 补:单文件删除(元数据+关联+落盘),返回被删 meta
        meta=self.get_file(file_id)
        if not meta: raise ArtifactError(404,"文件不存在")
        r=self.db.execute("SELECT storage_path FROM files WHERE id=?",(file_id,)).fetchone()
        with self._lock:
            self.db.execute("DELETE FROM task_artifacts WHERE file_id=?",(file_id,))
            self.db.execute("DELETE FROM change_reviews WHERE file_id=?",(file_id,))
            self.db.execute("DELETE FROM files WHERE id=?",(file_id,));self.db.commit()
        path=os.path.abspath(os.path.join(self.root,r["storage_path"]))
        if path.startswith(self.root+os.sep):
            try: os.remove(path)
            except OSError: pass
        return meta
    def delete_workspace(self, workspace_id):
        with self._lock:
            self.db.execute("DELETE FROM task_artifacts WHERE workspace_id=?", (workspace_id,))
            self.db.execute("DELETE FROM change_reviews WHERE workspace_id=?", (workspace_id,))
            self.db.execute("DELETE FROM files WHERE workspace_id=?", (workspace_id,))
            self.db.commit()
            shutil.rmtree(self._ws_dir(workspace_id), ignore_errors=True)
