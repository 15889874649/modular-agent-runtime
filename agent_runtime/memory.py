import sqlite3, time, json, os
class Memory:
    """记忆: 候选/确认分离。候选不进正式记忆,确认后才可被大脑引用。"""
    def __init__(self,path):
        os.makedirs(os.path.dirname(path) or ".",exist_ok=True)
        self.db=sqlite3.connect(path, check_same_thread=False); self.db.row_factory=sqlite3.Row
        self.db.executescript("""CREATE TABLE IF NOT EXISTS memories(
          id INTEGER PRIMARY KEY, kind TEXT, content TEXT, source TEXT,
          status TEXT DEFAULT 'candidate', created REAL, confirmed REAL);
          CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY,event TEXT,detail TEXT,ts REAL);""")
        from .hosted import _ensure_column, DEFAULT_WORKSPACE
        _ensure_column(self.db, "memories", "workspace_id", f"TEXT DEFAULT '{DEFAULT_WORKSPACE}'")
        self.db.commit()
    def propose(self,kind,content,source="",workspace_id="default"):
        cur=self.db.execute("INSERT INTO memories(kind,content,source,created,workspace_id) VALUES(?,?,?,?,?)",(kind,content,source,time.time(),workspace_id))
        self.db.commit(); return cur.lastrowid
    def confirm(self,mid):
        self.db.execute("UPDATE memories SET status='confirmed',confirmed=? WHERE id=?",(time.time(),mid)); self.db.commit()
    def reject(self,mid):
        self.db.execute("UPDATE memories SET status='rejected' WHERE id=?",(mid,)); self.db.commit()
    def recall(self,query="",only_confirmed=True,limit=20,workspace_id=None):
        sql="SELECT * FROM memories WHERE content LIKE ?"; args=[f"%{query}%"]
        if only_confirmed: sql+=" AND status='confirmed'"
        if workspace_id: sql+=" AND workspace_id=?"; args.append(workspace_id)
        sql+=" ORDER BY id DESC LIMIT ?"; args.append(limit)
        return [dict(r) for r in self.db.execute(sql,args)]
    def get(self,mid):
        r=self.db.execute("SELECT * FROM memories WHERE id=?",(mid,)).fetchone()
        return dict(r) if r else None
    def audit(self,event,detail=""):
        self.db.execute("INSERT INTO audit(event,detail,ts) VALUES(?,?,?)",(event,detail,time.time())); self.db.commit()
