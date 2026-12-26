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
    def propose(self,kind,content,source=""):
        cur=self.db.execute("INSERT INTO memories(kind,content,source,created) VALUES(?,?,?,?)",(kind,content,source,time.time()))
        self.db.commit(); return cur.lastrowid
    def confirm(self,mid):
        self.db.execute("UPDATE memories SET status='confirmed',confirmed=? WHERE id=?",(time.time(),mid)); self.db.commit()
    def reject(self,mid):
        self.db.execute("UPDATE memories SET status='rejected' WHERE id=?",(mid,)); self.db.commit()
    def recall(self,query="",only_confirmed=True,limit=20):
        sql="SELECT * FROM memories WHERE content LIKE ?"
        if only_confirmed: sql+=" AND status='confirmed'"
        sql+=" ORDER BY id DESC LIMIT ?"
        return [dict(r) for r in self.db.execute(sql,(f"%{query}%",limit))]
    def audit(self,event,detail=""):
        self.db.execute("INSERT INTO audit(event,detail,ts) VALUES(?,?,?)",(event,detail,time.time())); self.db.commit()
