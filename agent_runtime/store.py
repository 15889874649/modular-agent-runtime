import sqlite3, time, json, os
class TaskStore:
    """任务持久化: SQLite 任务表 + 事件日志,进程重启可恢复未完成任务。"""
    def __init__(self, path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False); self.db.row_factory = sqlite3.Row
        self.db.executescript("""CREATE TABLE IF NOT EXISTS tasks(
          id TEXT PRIMARY KEY, goal TEXT, state TEXT, budget_calls INT, budget_cost REAL,
          used_calls INT, used_cost REAL, result TEXT, created REAL, updated REAL);
          CREATE TABLE IF NOT EXISTS events(
          id INTEGER PRIMARY KEY, task_id TEXT, type TEXT, payload TEXT, ts REAL);""")
    def save_task(self, t, result=None):
        now = time.time()
        self.db.execute("""INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?)
          ON CONFLICT(id) DO UPDATE SET state=excluded.state, used_calls=excluded.used_calls,
          used_cost=excluded.used_cost, result=COALESCE(excluded.result,tasks.result), updated=excluded.updated""",
          (t.id, t.goal, t.state, t.budget_calls, t.budget_cost, t.used_calls, t.used_cost,
           json.dumps(result, ensure_ascii=False) if result is not None else None, now, now))
        self.db.commit()
    def log_event(self, task_id, type, payload=None):
        self.db.execute("INSERT INTO events(task_id,type,payload,ts) VALUES(?,?,?,?)",
                        (task_id, type, json.dumps(payload or {}, ensure_ascii=False), time.time()))
        self.db.commit()
    def events(self, task_id):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM events WHERE task_id=? ORDER BY id", (task_id,))]
    def load_tasks(self, states=None):
        q = "SELECT * FROM tasks"; args = []
        if states:
            q += f" WHERE state IN ({','.join('?'*len(states))})"; args = list(states)
        return [dict(r) for r in self.db.execute(q + " ORDER BY created", args)]
