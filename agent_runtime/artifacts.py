"""任务产物闭环(round11,sol任务207设计适配真实签名)+ 文件级变更回滚。

文件元数据与任务关联存 hosted 同库(files/task_artifacts 两表),内容按空间隔离
目录落盘: <files_root>/<sha256(workspace_id)[:16]>/<file_id>-<安全文件名>。
上传单文件上限 520MiB:前端走流式直传(POST /files/raw,不经 base64,
大文件不进内存),base64 JSON 通道保留兼容小文件;下载前校验 sha256。
本模块只管存储与校验;空间权限判定在 service 层(管理员/空间令牌作用域)。

变更回滚:工具循环 write_file/edit_file 写文件前经 record_file_write 快照原
内容(新文件记不存在),快照落 <snapshots_root>/<空间哈希>/<task_id>/,单文件
2MiB、单任务总量 20MiB,超限如实标不可回滚。undo 有快照真回滚文件(恢复原
内容/删除新建文件,撤销前另存 redo 供重新接受);无快照旧变更只解除产物关联、
源文件保留。shell 任意操作不经此通道,不可回滚(service capabilities 如实标注)。
"""
import base64, binascii, hashlib, os, re, shutil, threading, time, uuid

MAX_FILE_BYTES = 520 * 1024 * 1024  # 520MiB(用户定:上传上限最多 520MB)
SNAPSHOT_MAX_FILE_BYTES = 2 * 1024 * 1024   # 单文件快照上限 2MiB
SNAPSHOT_MAX_TASK_BYTES = 20 * 1024 * 1024  # 单任务快照总量上限 20MiB

class ArtifactError(Exception):
    """带 HTTP 状态码的产物错误,service 层直接映射。"""
    def __init__(self, status, message):
        super().__init__(message); self.status = status; self.message = message

def _safe_name(name):
    base = os.path.basename(str(name or "").strip().replace("\\", "/"))
    base = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", base).strip("._")
    return (base or "file")[:120]

class ArtifactStore:
    """db: 与 WorkspaceStore 共用 sqlite 连接;root: 文件落盘根目录;
    snapshots_root: 写前快照根(默认 root 同级的 snapshots/,即 data/snapshots)。"""
    def __init__(self, db, root, snapshots_root=None):
        self.db = db; self.root = os.path.abspath(root)
        self.snapshots_root = os.path.abspath(snapshots_root or os.path.join(
            os.path.dirname(self.root), "snapshots"))
        self._lock = threading.Lock()
        os.makedirs(self.root, exist_ok=True)
        os.makedirs(self.snapshots_root, exist_ok=True)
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
        # 文件级回滚扩列(旧库迁移;旧变更 kind=artifact/rollbackable=0,语义不变)
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(change_reviews)")]
        for col, decl in (("kind", "TEXT DEFAULT 'artifact'"),
                          ("target_path", "TEXT DEFAULT ''"),
                          ("existed_before", "INT"),
                          ("snapshot_path", "TEXT DEFAULT ''"),
                          ("snapshot_size", "INT DEFAULT 0"),
                          ("rollbackable", "INT DEFAULT 0"),
                          ("rollback_note", "TEXT DEFAULT ''"),
                          ("rolled_back", "INT DEFAULT 0"),
                          ("redo_path", "TEXT DEFAULT ''"),
                          ("redo_existed", "INT"),
                          ("redo_available", "INT DEFAULT 0")):
            if col not in cols:
                self.db.execute(
                    f"ALTER TABLE change_reviews ADD COLUMN {col} {decl}")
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

    def upload_stream(self, workspace_id, name, content_type, stream, length):
        """流式直传:分块落盘+增量 sha256,520MiB 大文件不进内存。
        length 为 Content-Length(可为 None);超限删临时文件抛 413。"""
        if not str(name or "").strip():
            raise ArtifactError(400, "name 必填")
        if length is not None and length > MAX_FILE_BYTES:
            raise ArtifactError(413, f"文件超过 {MAX_FILE_BYTES // 1024 // 1024}MB 上限")
        safe = _safe_name(name)
        file_id = uuid.uuid4().hex
        ws_dir = self._ws_dir(workspace_id)
        rel = os.path.join(os.path.basename(ws_dir), f"{file_id}-{safe}")
        path = os.path.join(self.root, rel)
        os.makedirs(ws_dir, exist_ok=True)
        tmp = path + ".tmp"
        h = hashlib.sha256(); size = 0; remain = length
        try:
            with open(tmp, "wb") as f:
                while remain is None or remain > 0:
                    chunk = stream.read(min(1024 * 1024, remain)
                                        if remain is not None else 1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_FILE_BYTES:
                        raise ArtifactError(
                            413, f"文件超过 {MAX_FILE_BYTES // 1024 // 1024}MB 上限")
                    h.update(chunk); f.write(chunk)
                    if remain is not None:
                        remain -= len(chunk)
            if length is not None and size != length:
                raise ArtifactError(400, "上传中断:收到字节数与 Content-Length 不符")
            with self._lock:
                os.replace(tmp, path)
                try:
                    self.db.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?,?)",
                        (file_id, workspace_id, safe,
                         str(content_type or "application/octet-stream")[:200],
                         size, h.hexdigest(), rel, time.time()))
                    self.db.commit()
                except Exception:
                    self.db.rollback()
                    try: os.remove(path)
                    except OSError: pass
                    raise
        except BaseException:
            try: os.remove(tmp)
            except OSError: pass
            raise
        return self.get_file(file_id)

    def import_path(self, workspace_id, src_path, name=None, content_type=None):
        """把宿主机已有文件(执行模型写在工作区域的产物)流式导入文件区,
        不经 base64/内存;超 520MiB 拒绝。返回 meta。"""
        src=os.path.abspath(str(src_path))
        if not os.path.isfile(src): raise ArtifactError(404, f"产物文件不存在:{src_path}")
        size=os.path.getsize(src)
        if size>MAX_FILE_BYTES:
            raise ArtifactError(413, f"产物超过 {MAX_FILE_BYTES//1024//1024}MB 上限:{src_path}")
        import mimetypes
        with open(src,"rb") as f:
            return self.upload_stream(workspace_id, name or os.path.basename(src),
                content_type or mimetypes.guess_type(src)[0] or "application/octet-stream",
                f, size)
    def file_path(self, file_id):
        """落盘绝对路径(大附件给工具处理用,如 ffmpeg 抽帧/转写);不存在 None。"""
        r = self.db.execute("SELECT storage_path FROM files WHERE id=?",
                            (file_id,)).fetchone()
        if not r: return None
        path = os.path.abspath(os.path.join(self.root, r["storage_path"]))
        return path if path.startswith(self.root + os.sep) else None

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

    # ---- 变更审阅:产物变更(解除关联) / 文件变更(有快照真回滚) ----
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
    @staticmethod
    def _change_out(d):
        """对外变更 dict:布尔归一、内部快照路径不外露、带 rolled_back/原因。"""
        d = dict(d)
        d["kind"] = d.get("kind") or "artifact"
        d["rollbackable"] = bool(d.get("rollbackable"))
        d["rolled_back"] = bool(d.get("rolled_back"))
        d["existed_before"] = (None if d.get("existed_before") is None
                               else bool(d["existed_before"]))
        d["has_snapshot"] = bool(d.get("snapshot_path")) or (
            d["kind"] == "file_write" and d["existed_before"] is False
            and d["rollbackable"])
        d["rollback_reason"] = d.get("rollback_note") or ""
        if not d.get("file_name"):
            d["file_name"] = os.path.basename(d.get("target_path") or "") or "文件"
        d.pop("snapshot_path", None); d.pop("redo_path", None)
        d.pop("redo_existed", None); d.pop("redo_available", None)
        return d
    def list_changes(self, workspace_id, status=None):
        if status not in (None, "", "pending", "accepted", "undone"):
            raise ArtifactError(400, "status 须为 pending/accepted/undone")
        self._backfill_changes(workspace_id)
        q = """SELECT c.*, f.name AS file_name FROM change_reviews c
               LEFT JOIN files f ON f.id=c.file_id WHERE c.workspace_id=?"""
        args = [workspace_id]
        if status: q += " AND c.status=?"; args.append(status)
        out = []
        for r in self.db.execute(q + " ORDER BY c.updated DESC, c.id DESC", args):
            d = self._change_out(r)
            d["file"] = self.get_file(d["file_id"]) if d["file_id"] else None
            out.append(d)
        return out
    def _get_change_raw(self, change_id):
        r = self.db.execute("SELECT * FROM change_reviews WHERE id=?",
                            (change_id,)).fetchone()
        return dict(r) if r else None
    def get_change(self, change_id):
        d = self._get_change_raw(change_id)
        if not d: return None
        out = self._change_out(d)
        out["file"] = self.get_file(d["file_id"]) if d["file_id"] else None
        return out

    # ---- 写前快照:工具循环 write_file/edit_file 落盘前调用 ----
    def _snapshot_dir(self, workspace_id, task_id):
        safe_task = re.sub(r"[^A-Za-z0-9_\-]+", "_", str(task_id))[:80] or "task"
        return os.path.join(self.snapshots_root,
                            os.path.basename(self._ws_dir(workspace_id)), safe_task)
    def _copy_snapshot(self, src, workspace_id, task_id):
        """复制 src 到快照目录,返回相对 snapshots_root 的路径。"""
        d = self._snapshot_dir(workspace_id, task_id)
        os.makedirs(d, exist_ok=True)
        rel = os.path.relpath(os.path.join(d, uuid.uuid4().hex + ".snap"),
                              self.snapshots_root)
        dst = os.path.join(self.snapshots_root, rel)
        tmp = dst + ".tmp"
        shutil.copyfile(src, tmp); os.replace(tmp, dst)
        return rel
    def record_file_write(self, workspace_id, task_id, target_path):
        """写文件前登记变更+快照原内容;同任务同路径只留首次快照(任务开始前
        状态),后续写入只刷新待审状态。超限/快照失败如实标不可回滚,不阻断写入。"""
        target = os.path.abspath(str(target_path))
        with self._lock:
            r = self.db.execute(
                """SELECT * FROM change_reviews WHERE task_id=? AND kind='file_write'
                   AND target_path=?""", (task_id, target)).fetchone()
            if r:
                # 已接受/已撤销后任务又写同一文件:重新待审,快照仍是首次写入前
                self.db.execute(
                    """UPDATE change_reviews SET status='pending', rolled_back=0,
                       updated=? WHERE id=?""", (time.time(), r["id"]))
                self.db.commit()
                return self.get_change(r["id"])
            existed = os.path.isfile(target)
            snap_rel, snap_size, rollbackable = "", 0, 0
            if os.path.isdir(target):
                note = "目标是目录,无文件快照,不可回滚"
            elif not existed:
                rollbackable = 1
                note = "新建文件,撤销将删除该文件"
            else:
                size = os.path.getsize(target)
                total = self.db.execute(
                    """SELECT COALESCE(SUM(snapshot_size),0) FROM change_reviews
                       WHERE task_id=?""", (task_id,)).fetchone()[0]
                if size > SNAPSHOT_MAX_FILE_BYTES:
                    note = (f"原文件 {size} 字节超过单文件快照上限 "
                            f"{SNAPSHOT_MAX_FILE_BYTES // 1024 // 1024}MiB,"
                            "未快照,不可回滚")
                elif total + size > SNAPSHOT_MAX_TASK_BYTES:
                    note = (f"本任务快照总量将超过 "
                            f"{SNAPSHOT_MAX_TASK_BYTES // 1024 // 1024}MiB 上限,"
                            "未快照,不可回滚")
                else:
                    try:
                        snap_rel = self._copy_snapshot(target, workspace_id, task_id)
                        snap_size = os.path.getsize(
                            os.path.join(self.snapshots_root, snap_rel))
                        rollbackable = 1
                        note = "已快照写入前内容,撤销将恢复原文件"
                    except OSError as e:
                        note = f"快照失败({e}),不可回滚"
            now = time.time()
            role = "file_write:" + hashlib.sha256(target.encode()).hexdigest()[:16]
            cur = self.db.execute(
                """INSERT INTO change_reviews(workspace_id,task_id,file_id,role,
                   status,created,updated,kind,target_path,existed_before,
                   snapshot_path,snapshot_size,rollbackable,rollback_note)
                   VALUES(?,?,?,?,'pending',?,?,'file_write',?,?,?,?,?,?)""",
                (workspace_id, task_id, "", role, now, now, target,
                 1 if existed else 0, snap_rel, snap_size, rollbackable, note))
            self.db.commit()
            return self.get_change(cur.lastrowid)

    @staticmethod
    def _restore_bytes(src, target):
        """快照内容原子恢复到 target(父目录不存在则重建)。"""
        parent = os.path.dirname(target)
        if parent: os.makedirs(parent, exist_ok=True)
        tmp = target + ".rollback-tmp-" + uuid.uuid4().hex[:8]
        shutil.copyfile(src, tmp); os.replace(tmp, target)
    def _apply_snapshot_state(self, existed, snap_rel, target):
        """把 target 恢复为快照记录的状态:存在则写回内容,不存在则删除。"""
        if existed:
            src = os.path.join(self.snapshots_root, snap_rel or "")
            if not snap_rel or not os.path.isfile(src):
                raise ArtifactError(500, "快照文件缺失,无法回滚(变更状态未改)")
            self._restore_bytes(src, target)
        elif os.path.isfile(target) or os.path.islink(target):
            os.remove(target)
    def set_change_status(self, change_id, status, actor="user"):
        """accept: pending->accepted;已撤销的文件变更凭 redo 快照重新应用,
        产物变更重新挂回。undo:有快照真回滚文件(rolled_back=true);无快照
        只解除产物关联、源文件保留(rolled_back=false+原因)。"""
        if status not in ("accepted", "undone"):
            raise ArtifactError(400, "status 须为 accepted/undone")
        with self._lock:
            ch = self._get_change_raw(change_id)
            if not ch: raise ArtifactError(404, "变更不存在")
            if ch["status"] == status: return self.get_change(change_id)  # 幂等
            kind = ch.get("kind") or "artifact"
            rolled_back = bool(ch.get("rolled_back"))
            note = ch.get("rollback_note") or ""
            redo_rel = ch.get("redo_path") or ""
            redo_existed, redo_ok = ch.get("redo_existed"), ch.get("redo_available")
            if status == "undone":
                if kind == "file_write" and ch.get("rollbackable"):
                    # 先存 redo(撤销前现状)供重新接受;过大则如实标不可重做
                    target = ch["target_path"]
                    redo_rel, redo_ok = "", 0
                    redo_existed = 1 if os.path.isfile(target) else 0
                    if redo_existed and os.path.getsize(target) <= SNAPSHOT_MAX_FILE_BYTES:
                        try:
                            redo_rel = self._copy_snapshot(
                                target, ch["workspace_id"], ch["task_id"])
                            redo_ok = 1
                        except OSError:
                            redo_rel, redo_ok = "", 0
                    elif not redo_existed:
                        redo_ok = 1
                    self._apply_snapshot_state(bool(ch.get("existed_before")),
                                               ch.get("snapshot_path"), target)
                    rolled_back = True
                    note = ("已回滚:恢复写入前内容" if ch.get("existed_before")
                            else "已回滚:删除任务新建文件")
                elif kind == "file_write":
                    rolled_back = False
                    note = (note + ";仅解除关联,源文件保留,非文件回滚"
                            if note else "无快照,仅解除关联,源文件保留,非文件回滚")
                else:
                    self.db.execute(
                        "DELETE FROM task_artifacts WHERE task_id=? AND file_id=? AND role=?",
                        (ch["task_id"], ch["file_id"], ch["role"]))
                    rolled_back = False
                    note = "无快照,仅解除产物关联,源文件保留,非文件回滚"
            else:  # accepted
                if kind == "file_write" and ch["status"] == "undone" and rolled_back:
                    if not redo_ok:
                        raise ArtifactError(
                            409, "该变更已回滚且无 redo 快照(撤销时文件过大或"
                                 "快照失败),无法重新接受;如需重做请重新下发任务")
                    self._apply_snapshot_state(bool(redo_existed), redo_rel,
                                               ch["target_path"])
                    rolled_back = False
                    note = "已重新接受:文件恢复为撤销前内容"
                elif kind == "file_write":
                    note = ("已接受;撤销仍可回滚文件" if ch.get("rollbackable")
                            else note)
                else:
                    self.db.execute(
                        "INSERT OR IGNORE INTO task_artifacts VALUES(?,?,?,?,?)",
                        (ch["task_id"], ch["file_id"], ch["workspace_id"],
                         ch["role"], time.time()))
                    rolled_back = False
                    note = "已接受,产物关联保留"
            self.db.execute(
                """UPDATE change_reviews SET status=?, actor=?, updated=?,
                   rolled_back=?, rollback_note=?, redo_path=?, redo_existed=?,
                   redo_available=? WHERE id=?""",
                (status, str(actor)[:80], time.time(), 1 if rolled_back else 0,
                 note, redo_rel, redo_existed, redo_ok or 0, change_id))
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
            # 快照同空间隔离目录一并清,不留孤儿快照
            shutil.rmtree(os.path.join(self.snapshots_root,
                                       os.path.basename(self._ws_dir(workspace_id))),
                          ignore_errors=True)
