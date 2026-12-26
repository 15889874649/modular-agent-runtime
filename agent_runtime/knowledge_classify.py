"""知识自动分类(sol 设计落地):入库打领域标签+置信度,按领域召回,人工可纠正。
关键词匹配(领域可注入);置信度=命中占比,非校准概率;低置信标待确认。"""
from dataclasses import dataclass, field, asdict

DEFAULT_DOMAINS = {
    "编程": ("代码", "函数", "python", "接口", "bug", "部署", "服务器", "linux", "git", "编程", "软件"),
    "视频": ("视频", "分镜", "镜头", "漫剧", "剪辑", "动画", "画面", "提示词"),
    "音乐": ("音乐", "歌曲", "旋律", "歌词", "音频", "演唱", "编曲"),
    "商业": ("商业", "赚钱", "市场", "客户", "价格", "运营", "产品", "销售"),
    "健康": ("健康", "睡眠", "运动", "饮食", "医生", "身体"),
    "学习": ("学习", "教程", "知识", "研究", "论文", "课程"),
    "生活": ("生活", "旅行", "做饭", "购物", "家居", "日常"),
}

@dataclass
class KnowledgeItem:
    item_id: str; text: str; domain: object; confidence: float
    corrected_by_human: bool = False

@dataclass
class KnowledgeClassifier:
    domains: dict = field(default_factory=lambda: dict(DEFAULT_DOMAINS))
    items: dict = field(default_factory=dict)
    def __post_init__(self):
        self.domains = {d: tuple(str(w).lower() for w in kws if str(w).strip())
                        for d, kws in self.domains.items()}
    def classify(self, text):
        t = (text or "").lower()
        scores = {d: sum(t.count(k) for k in kws) for d, kws in self.domains.items()}
        scores = {d: s for d, s in scores.items() if s > 0}
        if not scores: return None, 0.0
        best = sorted(scores, key=lambda d: (-scores[d], d))[0]
        return best, round(scores[best] / sum(scores.values()), 3)
    def add(self, item_id, text):
        if not str(item_id).strip(): raise ValueError("item_id 不能为空")
        domain, conf = self.classify(text)
        item = KnowledgeItem(str(item_id), text, domain, conf)
        self.items[str(item_id)] = item; return item
    def recall(self, domain):
        return [i for i in self.items.values() if i.domain == domain]
    def correct(self, item_id, domain):
        if str(item_id) not in self.items: raise KeyError(f"条目不存在: {item_id}")
        if domain is not None and domain not in self.domains:
            raise ValueError(f"未知领域: {domain}")
        item = self.items[str(item_id)]
        item.domain = domain; item.confidence = 1.0 if domain else 0.0
        item.corrected_by_human = True; return item
    def export_data(self): return [asdict(i) for i in self.items.values()]

_classifier = KnowledgeClassifier()
def classify_knowledge(text): return _classifier.classify(text)
