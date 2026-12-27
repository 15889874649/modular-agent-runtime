import re, time, os

def _norm(s):
    return re.sub(r"[\s，。；：、,.!?！？「」『』\"'()（）\[\]]+", "", str(s or "").lower())

def _tokens(s):
    s = str(s or "").lower()
    words = set(re.findall(r"[a-z0-9_./-]+", s))
    cjk = re.findall(r"[一-鿿]", s)
    words |= {"".join(cjk[i:i+2]) for i in range(len(cjk) - 1)}
    return words

_NEG = re.compile(r"(不要|禁止|不得|不能|不用|无需|别|没有|不是|不)")

class Memory:
    """记忆: 候选/确认分离,可纠错闭环(P1-01)。
    候选带来源/理由;相同内容去重,曾拒绝不再重复提出;与已确认冲突须显式
    force 确认(旧条停用,不静默覆盖);确认后可纠正/停用,停用后不再召回。"""
    def __init__(self, path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        from .hosted import locked_connect, _ensure_column, DEFAULT_WORKSPACE
        self.db = locked_connect(path)
        self.db.executescript("""CREATE TABLE IF NOT EXISTS memories(
          id INTEGER PRIMARY KEY, kind TEXT, content TEXT, source TEXT,
          status TEXT DEFAULT 'candidate', created REAL, confirmed REAL);
          CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY,event TEXT,detail TEXT,ts REAL);""")
        _ensure_column(self.db, "memories", "workspace_id", f"TEXT DEFAULT '{DEFAULT_WORKSPACE}'")
        _ensure_column(self.db, "memories", "reason", "TEXT DEFAULT ''")
        _ensure_column(self.db, "memories", "conflict_with", "INTEGER")
        _ensure_column(self.db, "memories", "updated", "REAL")
        self.db.commit()

    def _conflict(self, content, workspace_id):
        toks = _tokens(content)
        if not toks:
            return None
        nums = set(re.findall(r"\d+(?:\.\d+)?", str(content)))
        for m in self.recall("", only_confirmed=True, limit=200, workspace_id=workspace_id):
            mt = _tokens(m["content"])
            if not mt:
                continue
            overlap = len(toks & mt) / max(1, min(len(toks), len(mt)))
            if overlap < 0.5:
                continue
            mnums = set(re.findall(r"\d+(?:\.\d+)?", str(m["content"])))
            if bool(_NEG.search(str(content))) != bool(_NEG.search(str(m["content"]))) \
                    or (nums and mnums and nums != mnums):
                return m["id"]
        return None

    def propose(self, kind, content, source="", workspace_id="default", reason=""):
        """返回候选 id;相同内容已有候选/已确认返回其 id;曾被拒绝返回 None(不再打扰)。"""
        n = _norm(content)
        for m in self.recall("", only_confirmed=False, limit=500, workspace_id=workspace_id):
            if _norm(m["content"]) == n:
                return None if m["status"] == "rejected" else m["id"]
        conflict = self._conflict(content, workspace_id)
        cur = self.db.execute(
            "INSERT INTO memories(kind,content,source,created,workspace_id,reason,conflict_with)"
            " VALUES(?,?,?,?,?,?,?)",
            (kind, content, source, time.time(), workspace_id, reason, conflict))
        self.db.commit()
        return cur.lastrowid

    def confirm(self, mid, force=False):
        m = self.get(mid)
        if not m:
            raise ValueError("记忆不存在")
        if m.get("conflict_with") and not force:
            old = self.get(m["conflict_with"])
            if old and old["status"] == "confirmed":
                raise ValueError(
                    f"与已确认记忆#{old['id']}冲突:「{str(old['content'])[:80]}」;"
                    "确认将停用旧条,需显式 force")
        if m.get("conflict_with") and force:
            self.db.execute("UPDATE memories SET status='disabled',updated=? WHERE id=?",
                            (time.time(), m["conflict_with"]))
        self.db.execute(
            "UPDATE memories SET status='confirmed',confirmed=?,updated=? WHERE id=?",
            (time.time(), time.time(), mid))
        self.db.commit()

    def reject(self, mid):
        self.db.execute("UPDATE memories SET status='rejected',updated=? WHERE id=?",
                        (time.time(), mid)); self.db.commit()

    def disable(self, mid):
        self.db.execute("UPDATE memories SET status='disabled',updated=? WHERE id=?",
                        (time.time(), mid)); self.db.commit()

    def correct(self, mid, content):
        content = str(content or "").strip()
        if not content:
            raise ValueError("纠正内容不能为空")
        if not self.get(mid):
            raise ValueError("记忆不存在")
        self.db.execute("UPDATE memories SET content=?,updated=? WHERE id=?",
                        (content, time.time(), mid)); self.db.commit()
        self.audit("memory_correct", f"{mid}:{content[:120]}")
        return self.get(mid)

    def recall(self, query="", only_confirmed=True, limit=20, workspace_id=None):
        sql = "SELECT * FROM memories WHERE content LIKE ?"; args = [f"%{query}%"]
        if only_confirmed: sql += " AND status='confirmed'"
        if workspace_id: sql += " AND workspace_id=?"; args.append(workspace_id)
        sql += " ORDER BY id DESC LIMIT ?"; args.append(limit)
        return [dict(r) for r in self.db.execute(sql, args)]

    def get(self, mid):
        r = self.db.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
        return dict(r) if r else None

    def audit(self, event, detail=""):
        self.db.execute("INSERT INTO audit(event,detail,ts) VALUES(?,?,?)",
                        (event, detail, time.time())); self.db.commit()
