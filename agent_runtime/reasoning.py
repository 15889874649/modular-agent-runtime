"""推理强度自动调整(sol 设计落地):任务打分 -> low/medium/high -> reasoning_effort。
平台按任务强度自行调整,不用人工在对话框选强度;高风险/不可逆强制升档。
config 可固定 reasoning_effort 覆盖自动(高级覆盖),extra.payload 已设则不覆盖。"""
from dataclasses import dataclass

LEVELS = ("low", "medium", "high")
_RULES = (
    (30, ("架构", "重构", "并发", "分布式", "性能", "安全", "迁移", "严谨", "全量测试"), "工程复杂度高"),
    (25, ("调试", "排查", "修复", "故障", "兼容", "集成", "优化", "删除", "发布", "部署", "付款"), "分析/高风险任务"),
    (20, ("设计", "实现", "开发", "编程", "代码", "接口", "算法", "分析", "方案", "项目", "平台",
          "系统", "软件", "网站", "应用", "程序", "脚本", "研究", "规划", "对比", "评估"), "实现/分析任务"),
    (15, ("多个", "批量", "完整", "全面", "端到端", "跨模块", "全部", "测试", "验证", "报告",
          "创建", "生成", "制作", "整理", "汇总", "检查"), "任务范围大"),
)

@dataclass(frozen=True)
class ReasoningDecision:
    score: int; level: str; reasoning_effort: str
    forced_upgrade: bool; reasons: tuple

def choose_reasoning_effort(task, metadata=None, force_upgrade=False):
    text = (task or "").strip().lower()
    if not text:
        return ReasoningDecision(0, "low", "low", False, ("任务为空",))
    score, reasons = 0, []
    if len(text) >= 300: score += 15; reasons.append("描述较长")
    elif len(text) >= 100: score += 5; reasons.append("描述信息多")
    for pts, kws, why in _RULES:
        hits = sum(1 for k in kws if k in text)
        if hits:  # 同组多关键词叠加(旧版只算一次,复杂任务常卡在 low)
            score += pts + min(15, 5 * (hits - 1)); reasons.append(why)
    md = metadata or {}
    files = md.get("files")
    if isinstance(files, int) and files >= 5: score += 20; reasons.append("多文件")
    elif isinstance(files, int) and files >= 2: score += 10; reasons.append("多文件")
    if md.get("dependencies"): score += 15; reasons.append("外部依赖")
    if md.get("irreversible"): score += 25; reasons.append("不可逆操作"); force_upgrade = True
    if md.get("sensitive"): force_upgrade = True; reasons.append("敏感操作强制升档")
    score = max(0, min(100, score))
    level = "low" if score < 25 else "medium" if score < 45 else "high"
    if md.get("task") and level == "low":  # 真任务(决策/执行)至少 medium,闲聊才 low
        level = "medium"; reasons.append("任务执行保底中档")
    if force_upgrade:
        up = LEVELS[min(LEVELS.index(level) + 1, 2)]
        if up != level: reasons.append(f"强制升档 {level}->{up}")
        level = up
    return ReasoningDecision(score, level, level, bool(force_upgrade), tuple(reasons))

def effort_for(config, task, metadata=None):
    """返回应发送的 reasoning_effort:config 固定值优先(高级覆盖),否则自动打分。
    config.reasoning_effort='auto'/缺省=自动;'off'=不发送参数。"""
    fixed = (config or {}).get("reasoning_effort")
    if fixed == "off": return None
    if fixed in LEVELS: return fixed
    return choose_reasoning_effort(task, metadata).reasoning_effort
