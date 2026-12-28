"""上下文混合策略: 记忆/知识检索 + 最近原文 + 70% 自动压缩(标记可展开)。

诚实边界:
- token 数为估算(CJK 约 1 字/token,其余约 4 字符/token),不是模型分词器真值;
  用量圆环显示的是估算占比,UI 须标注"估算"。
- 压缩摘要为抽取式(逐条取首句截断),不冒充模型语义总结;原文不删,
  标记(marker)记录覆盖的消息 id 区间,可随时展开回原文。
- 触发线: 估算用量 >= 预算 70% 时自动压缩:更早消息压成一条标记;
  最近原文优先逐字保留,但单条超长消息(如整段代码回复)进提示时
  按预算截断(头尾保留+注明省略,原文仍在对话记录),否则几条超长
  消息就能把用量顶过 100% 且压旧消息也降不下来。压缩后实际发送
  的提示估算用量不超过触发线,圆环显示的是压缩后的真实用量。
"""
import re

DEFAULT_BUDGET_TOKENS = 32000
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


def cap_text_tokens(text, cap_tokens, note="超长内容已截断,原文保留在对话记录"):
    """把文本截到估算 token 上限内:保留头尾,中间注明省略量。"""
    s = str(text or "")
    cap = max(40, int(cap_tokens))
    if estimate_tokens(s) <= cap:
        return s, False
    # 按字符比例粗截后微调,保证估算不超上限
    keep = max(80, int(len(s) * cap / max(1, estimate_tokens(s))) - 60)
    for _ in range(8):
        head = s[:keep * 2 // 3]
        tail = s[-(keep - len(head)):] if keep > len(head) else ""
        out = f"{head}\n…[{note},省略约 {len(s) - keep} 字]…\n{tail}"
        if estimate_tokens(out) <= cap or keep <= 80:
            return out, True
        keep = int(keep * 0.85)
    return out, True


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
    truncated = 0
    if pct_raw >= threshold and messages:
        # 消息少但单条超长时 older 为空,也要压缩:只留最后 2 条进最近区
        if not older and len(messages) > 2:
            older, recent = messages[:-2], messages[-2:]
            older_text = "\n".join(
                f"{m.get('role','?')}: {m.get('content','')}" for m in older)
        compacted = True
        cap_total = int(budget * threshold)
        retr_capped, _t = cap_text_tokens(retr, max(120, cap_total * 15 // 100))
        truncated += 1 if _t else 0
        older_block = ""
        if older:
            summary = extractive_summary(older)
            key_state = key_state_lines(older)
            marker = {"summary": summary, "key_state": key_state,
                      "covered_from_id": older[0].get("id"),
                      "covered_to_id": older[-1].get("id"),
                      "covered_count": len(older),
                      "kind": "extractive",
                      "note": "抽取式压缩(逐条首句),原文保留,展开标记可看全文"}
            # 关键状态优先保留,摘要先截(否则截断会把禁止/批准挤掉)
            older_block, _t = cap_text_tokens(
                f"[已压缩的较早对话 {len(older)} 条,标记可展开]\n{summary}",
                max(160, cap_total * 15 // 100))
            truncated += 1 if _t else 0
            if key_state:
                older_block += "\n[关键状态,压缩后仍须遵守]\n" + "\n".join(
                    "- " + x for x in key_state)
        # 最近原文按剩余预算分配:最新一条优先(至多占一半),其余均分;
        # 超长单条截断进提示,recent 列表本身仍是逐字原文
        recent_cap = max(200, cap_total - estimate_tokens(retr_capped)
                         - estimate_tokens(older_block) - 40)
        lines = []
        n = len(recent)
        for i, m in enumerate(recent):
            share = (recent_cap // 2 if i == n - 1 and n > 1
                     else recent_cap // max(1, n))
            body, _t = cap_text_tokens(
                str(m.get("content", "")), max(60, share - 10),
                note=f"超长消息已截断(id={m.get('id')}),原文保留在对话记录")
            truncated += 1 if _t else 0
            lines.append(f"{m.get('role','?')}: {body}")
        recent_block = "\n".join(lines)
        # 兜底:分配估算仍超线时整块再截,保证压缩后用量回落到触发线内
        if estimate_tokens(recent_block) > recent_cap:
            recent_block, _t = cap_text_tokens(recent_block, recent_cap)
            truncated += 1 if _t else 0
        retr, recent_text = retr_capped, recent_block
    else:
        # 未达触发线:较早原文按剩余预算带入(超预算部分截断注明,不静默丢)
        room = int(budget * threshold) - estimate_tokens(retr) \
            - estimate_tokens(recent_text) - 40
        older_block, _t = cap_text_tokens(older_text, max(120, room),
                                          note="较早对话超预算已截断,原文保留在对话记录")
        truncated += 1 if _t else 0

    parts = []
    if retr:
        parts.append("[记忆/知识检索]\n" + retr)
    if older_block:
        parts.append(older_block)
    if recent_text:
        parts.append("[最近原文]\n" + recent_text)
    prompt_text = "\n\n".join(parts)
    # 用量 = 实际发送提示的估算(压缩后回落),raw_pct 保留压缩前占比
    used = estimate_tokens(prompt_text)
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
                  "compacted": compacted,
                  "truncated_blocks": truncated,
                  "estimated": True},
        "prompt_text": prompt_text,
    }
