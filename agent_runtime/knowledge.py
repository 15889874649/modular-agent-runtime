import os, json
class Knowledge:
    """通用知识适配器: 只读本地目录里的 .md/.json 条目,关键词搜索。
    换实现: 指向任意目录,或实现 search(query)->list 的类替换注册。"""
    def __init__(self, root=None):
        self.root = root or os.path.join(os.path.dirname(__file__), "..", "examples", "knowledge")
    def entries(self):
        out = []
        if not os.path.isdir(self.root): return out
        for name in sorted(os.listdir(self.root)):
            p = os.path.join(self.root, name)
            try:
                if name.endswith(".json"):
                    d = json.load(open(p, encoding="utf-8"))
                    out += d if isinstance(d, list) else [d]
                elif name.endswith((".md", ".txt")):
                    out.append({"title": name, "body": open(p, encoding="utf-8").read()})
            except Exception:
                continue
        return out
    def search(self, query, limit=10):
        q = query.lower(); hits = []
        for e in self.entries():
            if q in json.dumps(e, ensure_ascii=False).lower():
                hits.append(e)
                if len(hits) >= limit: break
        return hits
