"""上下文混合策略: 记忆/知识检索 + 最近原文 + 70% 自动压缩(标记可展开)。

诚实边界:
- token 数为估算(CJK 约 1 字/token,其余约 4 字符/token),不是模型分词器真值;
  用量圆环显示的是估算占比,UI 须标注"估算"。
- 压缩摘要为抽取式(逐条取首句截断),不冒充模型语义总结;原文不删,
  标记(marker)记录覆盖的消息 id 区间,可随时展开回原文。
- 触发线: 估算用量 >= 预算 70% 且消息数多于保留的最近原文条数时,
  把更早的消息压成一条标记;最近原文始终逐字保留。
"""
import re

DEFAULT_BUDGET_TOKENS = 8000
COMPACT_THRESHOLD = 0.70
RECENT_VERBATIM = 12

_CJK = re.compile(r"[一-鿿぀-ヿ가-힯]")


def estimate_tokens(text):
    s = str(text or "")
    cjk = len(_CJK.findall(s))
    rest = len(s) - cjk
    return cjk + (rest + 3) // 4


def _first_sentence(text, cap=80):
    s = " ".join(str(text or "").split())
    m = re.split(r"(?<=[。！？.!?])\s*", s, maxsplit=1)
    head = m[0] if m else s
    return head[:cap] + ("…" if len(head) > cap else "")


def extractive_summary(messages, cap_chars=1200):
    """抽取式压缩: 每条取首句,带角色前缀;超长截断并注明省略条数。"""
    lines, omitted = [], 0
    for m in messages:
        line = f"{m.get('role','?')}: {_first_sentence(m.get('content'))}"
        if sum(len(x) for x in lines) + len(line) > cap_chars:
            omitted += 1
            continue
        lines.append(line)
    if omitted:
        lines.append(f"(另有 {omitted} 条较早消息已压缩,展开标记看原文)")
    return "\n".join(lines)


_KEY_STATE = re.compile(r"(目标|禁止|不要|不得|批准|已批准|已完成|未完成|待办|产物|文件[:：]|路径|预算|权限|停损|验收)")

def key_state_lines(messages, cap=12):
    """长任务关键状态:压缩时单独保留目标/禁止/批准/进度/产物,不只靠摘要首句。"""
    out = []
    for m in messages or []:
        for line in str(m.get("content") or "").splitlines():
            line = " ".join(line.split())[:160]
            if line and _KEY_STATE.search(line) and line not in out:
                out.append(line)
    return out[-cap:]

def build_context(messages, memory_hits=None, knowledge_hits=None,
                  budget_tokens=DEFAULT_BUDGET_TOKENS,
                  recent_n=RECENT_VERBATIM, threshold=COMPACT_THRESHOLD):
    """组装混合上下文。messages 按时间升序 [{id,role,content,...}]。

    返回 dict: recent(最近原文逐字), marker(压缩标记或 None),
    retrieval{记忆,知识}, usage{used_tokens,budget_tokens,pct,estimated},
    prompt_text(可直接拼进大脑提示的文本块)。
    """
    messages = list(messages or [])
    memory_hits = list(memory_hits or [])
    knowledge_hits = list(knowledge_hits or [])
    budget = max(200, int(budget_tokens or DEFAULT_BUDGET_TOKENS))
    recent = messages[-recent_n:] if recent_n else []
    older = messages[:len(messages) - len(recent)] if recent else messages
    # 最近原文自身就超 70% 预算时自适应收缩(至少保留 4 条逐字),其余进压缩标记
    while len(recent) > 4 and estimate_tokens(
            "\n".join(str(m.get("content", "")) for m in recent)) > budget * threshold:
        older = older + [recent[0]]
        recent = recent[1:]

    def retrieval_text():
        lines = []
        for m in memory_hits[:5]:
            c = m.get("content") if isinstance(m, dict) else str(m)
            if c:
                _src = m.get("source") if isinstance(m, dict) else ""
            lines.append(f"- [记忆] {str(c)[:300]}"
                         + (f"(来源:{_src})" if _src else ""))
        for k in knowledge_hits[:5]:
            if isinstance(k, dict):
                lines.append(f"- [知识] {k.get('title','')}: {str(k.get('body') or k.get('text') or '')[:300]}")
            elif k:
                lines.append(f"- [知识] {str(k)[:300]}")
        return "\n".join(lines)

    retr = retrieval_text()
    recent_text = "\n".join(f"{m.get('role','?')}: {m.get('content','')}" for m in recent)
    older_text = "\n".join(f"{m.get('role','?')}: {m.get('content','')}" for m in older)
    raw_used = estimate_tokens(retr) + estimate_tokens(recent_text) + estimate_tokens(older_text)
    pct_raw = raw_used / budget if budget else 0

    marker = None
    compacted = False
    if older and pct_raw >= threshold:
        summary = extractive_summary(older)
        key_state = key_state_lines(older)
        marker = {"summary": summary, "key_state": key_state,
                  "covered_from_id": older[0].get("id"),
                  "covered_to_id": older[-1].get("id"),
                  "covered_count": len(older),
                  "kind": "extractive",
                  "note": "抽取式压缩(逐条首句),原文保留,展开标记可看全文"}
        compacted = True
        used = estimate_tokens(retr) + estimate_tokens(recent_text) + estimate_tokens(summary)
        older_block = f"[已压缩的较早对话 {len(older)} 条,标记可展开]\n{summary}"
        if key_state:
            older_block += "\n[关键状态,压缩后仍须遵守]\n" + "\n".join(
                "- " + x for x in key_state)
    else:
        used = raw_used
        # 提示体积上限:较早原文只带尾部,防长对话每轮全量发送拖慢模型响应
        older_block = older_text if len(older_text) <= 5000 else (
            "[较早对话已截断,只保留尾部]\n" + older_text[-5000:])

    parts = []
    if retr:
        parts.append("[记忆/知识检索]\n" + retr)
    if older_block:
        parts.append(older_block)
    if recent_text:
        parts.append("[最近原文]\n" + recent_text)
    return {
        "recent": [{"id": m.get("id"), "role": m.get("role"),
                    "content": m.get("content", "")} for m in recent],
        "marker": marker,
        "compacted": compacted,
        "threshold_pct": int(threshold * 100),
        "retrieval": {"memory": len(memory_hits[:5]),
                      "knowledge": len(knowledge_hits[:5])},
        "usage": {"used_tokens": used, "budget_tokens": budget,
                  "pct": round(used / budget * 100, 1) if budget else 0,
                  "raw_pct": round(pct_raw * 100, 1),
                  "estimated": True},
        "prompt_text": "\n\n".join(parts),
    }
