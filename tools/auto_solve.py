#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""基于本地 RAG 知识库（tools/kb_rag.py）的 U校园通用自动作答脚本。

连接常驻浏览器驱动 mcp/serve.mjs（127.0.0.1:8791），把「页面提取 → RAG 检索 →
答案结构化解析 → 置信度与覆盖率闸门 → 拟人节流回填与回读校验 → 审核单输出 →
受控提交 / 挂机刷时长」串成通用闭环，适用于知识库已收录的全部 36+（乃至 200）本教材。

严格遵守 SKILL.md 与 references/submit-policy.md 红线：
  1. 默认 --dry-run / 只填不交（绝不自动点「提 交」），仅在显式传 --auto-submit
     且全部满足「高置信度 + 题目数100%对齐 + 回读全通过 + 无风控/验证码」时才提交；
  2. 拟人节奏由 serve.mjs /fill（≥1.5s 随机抖动）与本脚本步间停顿保障；
  3. 题目文本仅与本地 SQLite RAG 索引比对，不出境；凭据绝不落盘。

常用命令：
  # 1) 离线自测（不依赖浏览器，验证 RAG → 解析 → 审核单全链路）
  python3 tools/auto_solve.py solve-json --self-test

  # 2) 对当前已打开的 U校园题目页做预演（只检索并生成审核单，不回填不提交）
  python3 tools/auto_solve.py solve-page --book "新编大学英语 综合教程3" --unit 3

  # 3) 对当前页面自动回填（只填不交，人工核对后手动提交）
  python3 tools/auto_solve.py solve-page --book nce_4_rw_3 --unit 3 --fill

  # 4) 整单元巡航（自动区分词汇卡 cards / 阅读 read / 做题 fields，默认只填不交）
  python3 tools/auto_solve.py run-unit --book nce_4_rw_3 --unit 3 --detail-url <URL> --fill --stay 5
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import kb_rag  # noqa: E402

DEFAULT_SERVER = os.environ.get("UNIPUS_SERVER", "http://127.0.0.1:8791")
HUMAN_TASK_RE = re.compile(
    r"(Watch and discuss|Listen and discuss|Think and discuss|Group discussion|"
    r"Role-?play|Put on|Make business|Present a proposal|Conduct an interview|"
    r"Design a poster|Give a presentation|Unit project|Speaking out|Present ideas)",
    re.I,
)
RISK_TEXT_RE = re.compile(r"(拖动滑块|验证码|安全验证|操作过于频繁|异常行为|请稍后再试|Login failed out of limit|Forbidden)", re.I)

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---------------------------------------------------------------- HTTP 驱动封装

class DriveClient:
    """mcp/serve.mjs（127.0.0.1:8791）轻量客户端，绕过系统代理。"""

    def __init__(self, base_url: str = DEFAULT_SERVER):
        self.base_url = base_url.rstrip("/")

    def call(self, cmd: str, body=None, timeout: int = 180, **query):
        url = f"{self.base_url}/{cmd}"
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"content-type": "application/json"} if body is not None else {}
        last_err = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, data=data, headers=headers)
                with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except Exception as e:
                last_err = e
                time.sleep(1.5 * (attempt + 1))
        return {"_error": f"驱动请求失败 ({cmd}): {last_err}"}

    def ping(self) -> bool:
        r = self.call("ping", timeout=5)
        return bool(r.get("ok"))

    def evaljs(self, js: str, timeout: int = 60):
        return self.call("eval", body={"js": js}, timeout=timeout).get("result")

    def extract_raw(self) -> dict:
        return self.call("extract", timeout=90)

    def extract(self) -> dict:
        return self.extract_raw().get("data") or {}


# ---------------------------------------------------------------- 答案解析器

_NUM_ITEM_RE = re.compile(r"^\s*(?:\((\d+)\)|(\d+)\s*[.)、:：]|[①②③④⑤⑥⑦⑧⑨⑩])\s*(.+)$")
_CIRCLED = {"①": 1, "②": 2, "③": 3, "④": 4, "⑤": 5, "⑥": 6, "⑦": 7, "⑧": 8, "⑨": 9, "⑩": 10}
_INLINE_PAIR_RE = re.compile(r"(?:^|\s)(\d+)\s*[.)、]\s*([^\d\n][^\n]*?)(?=(?:\s+\d+\s*[.)、])|$)")
_RANGE_CHOICE_RE = re.compile(r"\b(\d+)\s*[-–—~]\s*(\d+)\s*[：:]\s*([A-Za-z]{2,20})\b")
_CHOICE_LETTER_RE = re.compile(r"^([A-Za-z](?:\s*[,，/]\s*[A-Za-z])*)\b")
_MULTI_COMPACT_RE = re.compile(r"^([A-H]{2,6})(?:\s|$|[,;.)（(])")
_TF_TRUE_RE = re.compile(r"^(?:T|TRUE|YES|Y|√|✓|正确|对)(?:\b|[\s（(.:：，,]|$)", re.I)
_TF_FALSE_RE = re.compile(r"^(?:F|FALSE|NO|N|×|✗|✘|错误|错)(?:\b|[\s（(.:：，,]|$)", re.I)


def _norm_space(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()


def _strip_chunk_header(text: str) -> str:
    """去掉 kb_rag 注入的首行面包屑标题与词库行，留下正文答案区。"""
    lines = text.splitlines()
    if lines and ("·" in lines[0] or lines[0].startswith("#")):
        lines = lines[1:]
    out = []
    for ln in lines:
        s = ln.strip()
        if not s:
            out.append("")
            continue
        if kb_rag.WORD_BANK_LINE_RE.match(s):
            continue
        if s.startswith(">"):
            continue
        out.append(ln)
    return "\n".join(out).strip()


def extract_numbered_answers(body: str) -> dict:
    """从 Markdown 答案块解析 {题号(int): 答案文本}，支持单行多题、区间字母串、多行段落。"""
    result = {}

    # 1) 优先处理区间简写，例如 "1-5: ABCDA"
    for m in _RANGE_CHOICE_RE.finditer(body):
        start, end, letters = int(m.group(1)), int(m.group(2)), m.group(3).upper()
        if end - start + 1 == len(letters):
            for offset, ch in enumerate(letters):
                result[start + offset] = ch

    # 2) 逐行扫描编号条目（支持续行合并到当前题号，适合翻译/简答题）
    cur_no = None
    cur_lines = []

    def commit():
        nonlocal cur_no, cur_lines
        if cur_no is not None and cur_lines:
            val = "\n".join(cur_lines).strip()
            if val and cur_no not in result:
                result[cur_no] = val
        cur_no = None
        cur_lines = []

    for raw in body.splitlines():
        s = raw.strip()
        if not s:
            if cur_no is not None:
                cur_lines.append("")
            continue
        # 检查一行内是否横向排了多个编号（如 "1. B  2. A  3. C  4. D"）
        inline = list(_INLINE_PAIR_RE.finditer(s))
        if len(inline) >= 2:
            commit()
            for m in inline:
                no = int(m.group(1))
                val = m.group(2).strip().rstrip(";,；")
                if val:
                    result[no] = val
            continue

        m = _NUM_ITEM_RE.match(s)
        if m:
            commit()
            if m.group(1):
                cur_no = int(m.group(1))
            elif m.group(2):
                cur_no = int(m.group(2))
            else:
                cur_no = _CIRCLED.get(s[0], None)
            cur_lines = [m.group(3).strip()]
        else:
            if cur_no is not None:
                cur_lines.append(s)

    commit()
    return result


def _clean_blank_answer(ans: str, word_bank: list) -> str:
    """清理填空/选词填空答案中的注释尾巴（如 'economics（经济学）' → 'economics'）。"""
    ans = ans.strip()
    # 去掉末尾中文括号解释或破折号解析
    cleaned = re.split(r"\s*[—–]\s+|\s*[（(][^\x00-\x7F]", ans, maxsplit=1)[0].strip()
    cleaned = cleaned.strip("`*_ ")
    if word_bank:
        wb_map = {w.lower(): w for w in word_bank}
        low = cleaned.lower()
        if low in wb_map:
            return wb_map[low]
        # 词库词作为首词出现时精确提取
        for w_low, w_orig in wb_map.items():
            if re.search(rf"\b{re.escape(w_low)}\b", low):
                return w_orig
    return cleaned or ans


def _clean_choice_answer(ans: str, options: list) -> str:
    """将知识库条目规范为选择题选项字母；支持多选紧凑串(AC)、T/F↔A(True)/B(False)映射与选项正文匹配。"""
    s = ans.strip()
    avail = {o.get("key", "").strip().upper(): (o.get("text") or "").strip() for o in (options or []) if o.get("key")}

    # 1) 紧凑多选字母串（如 "AC" / "ABD"，且每个字母都在可用选项中且无重复）
    mm = _MULTI_COMPACT_RE.match(s)
    if mm and avail:
        letters = list(mm.group(1))
        if len(letters) == len(set(letters)) and all(ch in avail for ch in letters):
            return ", ".join(letters)

    # 2) 标准单选 / 分隔多选字母（如 "A"、"A, C"、"F (explanation)"）
    m = _CHOICE_LETTER_RE.match(s)
    if m:
        cand = re.sub(r"\s+", "", m.group(1).upper()).replace("，", ",").replace("/", ",")
        parts = cand.split(",")
        if not avail or all(p in avail for p in parts):
            return ", ".join(parts) if len(parts) > 1 else parts[0]

    # 3) 判断题语义映射：T/True/√ ↔ F/False/× 自动对齐 T/F 或 A(True)/B(False) 等选项键
    if avail and len(avail) == 2:
        is_true = bool(_TF_TRUE_RE.match(s))
        is_false = bool(_TF_FALSE_RE.match(s))
        if is_true ^ is_false:
            target_re = _TF_TRUE_RE if is_true else _TF_FALSE_RE
            for k, txt in avail.items():
                if target_re.match(k) or (txt and target_re.match(txt)):
                    return k

    # 4) 按选项正文做包含/词重叠匹配
    if avail:
        s_toks = set(kb_rag.tokenize(s))
        best_k, best_score = "", 0.0
        for k, opt_txt in avail.items():
            o_toks = set(kb_rag.tokenize(opt_txt))
            if not o_toks:
                continue
            ov = len(s_toks & o_toks) / max(1, len(o_toks))
            if ov > best_score:
                best_score = ov
                best_k = k
        if best_score >= 0.5:
            return best_k
    return s


def _extract_essay_body(body: str) -> str:
    """单题写作/段落翻译：去掉常见中文提示前缀，返回完整参考范文。"""
    lines = []
    for ln in body.splitlines():
        s = ln.strip()
        if re.match(r"^(?:参考译文|参考答案|范文|Sample(?:\s+answer)?|Reference(?:\s+translation)?)\s*[：:]?$", s, re.I):
            continue
        lines.append(ln)
    text = "\n".join(lines).strip()
    text = re.sub(r"^(?:参考译文|参考答案|范文|Sample(?:\s+answer)?)\s*[：:]\s*", "", text, flags=re.I)
    return text.strip()


def match_answers_to_questions(chunk: dict, questions: list, word_bank: list):
    """把单个 RAG 命中块映射到页面题目列表，返回 (mapped_items, hit_rate, confidence, reasons)。"""
    body = _strip_chunk_header(chunk["text"])
    numbered = extract_numbered_answers(body)
    q_count = len(questions)
    mapped = []
    reasons = []

    # 特殊情况：页面仅 1 道 essay（翻译/写作）且知识库是整段译文/范文
    if q_count == 1 and questions[0].get("type") == "essay":
        q0 = questions[0]
        # 关键防误配：如果知识库块里是 2 道以上编号小题（如 "1. ... 2. ... 3. ..." 的 Translation skills），
        # 绝不能把多道小题拼成单篇段落翻译标成 HIGH！
        if len(numbered) >= 2:
            ans = _extract_essay_body(body)
            mapped.append({
                "index": q0["index"],
                "no": q0.get("no", "1"),
                "type": "essay",
                "answer": ans,
                "confidence": "LOW",
            })
            reasons.append(f"知识库块含 {len(numbered)} 条编号小题，疑似非单篇段落翻译（降级 LOW）")
            return mapped, 0.5, "LOW", reasons
        ans = numbered.get(1) if len(numbered) == 1 else _extract_essay_body(body)
        ok = bool(ans and len(ans) >= 15)
        mapped.append({
            "index": q0["index"],
            "no": q0.get("no", "1"),
            "type": "essay",
            "answer": ans if ok else "",
            "confidence": "HIGH" if (ok and chunk["score"] >= 10) else ("MEDIUM" if ok else "LOW"),
        })
        hit_rate = 1.0 if ok else 0.0
        conf = mapped[0]["confidence"]
        reasons.append("整段写作/翻译范文直取" if ok else "未提取到有效范文")
        return mapped, hit_rate, conf, reasons

    # 常规题型：按题号优先，序号顺序兜底
    ordered_vals = [numbered[k] for k in sorted(numbered)]
    matched_cnt = 0
    valid_type_cnt = 0

    for pos, q in enumerate(questions):
        qno = int(q["no"]) if str(q.get("no", "")).isdigit() else (pos + 1)
        qtype = q.get("type", "blank")
        raw_ans = numbered.get(qno)
        if raw_ans is None and pos < len(ordered_vals) and len(ordered_vals) == q_count:
            raw_ans = ordered_vals[pos]

        if raw_ans is None:
            mapped.append({
                "index": q["index"], "no": str(qno), "type": qtype,
                "answer": "", "confidence": "LOW",
            })
            continue

        matched_cnt += 1
        if qtype == "choice":
            ans = _clean_choice_answer(raw_ans, q.get("options") or [])
            avail = {o.get("key", "").strip().upper() for o in (q.get("options") or []) if o.get("key")}
            type_ok = (not avail) or all(p.strip() in avail for p in ans.split(","))
        elif qtype == "blank":
            ans = _clean_blank_answer(raw_ans, word_bank)
            type_ok = bool(ans) and len(ans) <= 120
        else:
            ans = raw_ans.strip()
            type_ok = bool(ans)

        if type_ok:
            valid_type_cnt += 1
        mapped.append({
            "index": q["index"], "no": str(qno), "type": qtype,
            "answer": ans,
            "confidence": "HIGH" if type_ok else "MEDIUM",
        })

    hit_rate = matched_cnt / q_count if q_count else 0.0
    wb_ov = float(chunk.get("word_bank_overlap") or 0.0)
    count_exact = (len(numbered) == q_count and matched_cnt == q_count)

    if count_exact and valid_type_cnt == q_count and (wb_ov >= 0.5 or chunk["score"] >= 10.0):
        overall = "HIGH"
        reasons.append(f"题数精确一致({q_count}/{q_count})且题型全兼容")
        if wb_ov >= 0.5:
            reasons.append(f"词库重合 {int(wb_ov * 100)}%")
    elif hit_rate >= 0.8 and valid_type_cnt == matched_cnt:
        overall = "MEDIUM"
        reasons.append(f"命中 {matched_cnt}/{q_count} 题（知识库共解析 {len(numbered)} 条，需核对题号）")
    else:
        overall = "LOW"
        reasons.append(f"命中率不足或题型不匹配（命中 {matched_cnt}/{q_count}，兼容 {valid_type_cnt}）")

    # 整体降级同步反映到未高置信度题目
    if overall == "LOW":
        for m in mapped:
            if m["confidence"] == "HIGH":
                m["confidence"] = "MEDIUM"

    return mapped, round(hit_rate, 3), overall, reasons


# ---------------------------------------------------------------- RAG 求解核心

def infer_book_and_unit_from_url(url: str):
    """从 U校园 URL hash 中尝试推断教材代码与单元号（如 nce_4_rw_3 / u3）。"""
    if not url:
        return "", None
    book_code = ""
    for pat, _ in kb_rag.COURSE_CODE_RULES:
        # 去掉首尾锚点做子串搜索
        inner = pat.pattern.lstrip("^").rstrip("$")
        m = re.search(inner, url, re.I)
        if m:
            book_code = m.group(0)
            break
    u_m = re.search(r"(?:unit|u)[_\-/]?(\d+)\b", url, re.I)
    unit = int(u_m.group(1)) if u_m else None
    return book_code, unit


def solve_extracted_page(conn, page_data: dict, book: str = "", series: str = "",
                         unit=None, top: int = 8) -> dict:
    """核心纯本地求解：提取结果 JSON → RAG 检索 → 候选块打分与答案映射 → 审核单对象。"""
    url = page_data.get("url", "")
    url_book, url_unit = infer_book_and_unit_from_url(url)
    eff_book = book or url_book
    eff_unit = unit if unit is not None else url_unit

    section = (page_data.get("section") or "").strip()
    # 安全护栏：若页面小节明确带单元前缀（如 "3-4 Read and understand"），且与指定 unit 冲突，立即拦截！
    sec_u_m = re.match(r"^(\d+)-\d+\b", section)
    if sec_u_m and unit is not None and int(sec_u_m.group(1)) != int(unit):
        return {
            "ok": False, "elapsed_ms": 0.0, "book": eff_book, "unit": eff_unit,
            "section": section, "query": section, "question_count": len(page_data.get("questions") or []),
            "hit_rate": 0.0, "confidence": "LOW", "can_auto_submit": False,
            "reasons": [f"单元号冲突拦截：页面显示「{section}」（Unit {sec_u_m.group(1)}），但目标参数为 Unit {unit}"],
            "matched_chunk": None, "items": [],
        }
    directions = (page_data.get("directions") or "").strip()
    word_bank = page_data.get("wordBank") or []
    questions = page_data.get("questions") or []

    # 拼装多信号查询：小节名优先，附带前 2 题题干关键词
    stem_bits = []
    for q in questions[:2]:
        s = q.get("stem") or q.get("context") or ""
        if s:
            stem_bits.append(s[:100])
    query_parts = [p for p in (section, " ".join(stem_bits)) if p]
    if not query_parts and directions:
        query_parts.append(directions[:120])
    query = " ".join(query_parts).strip() or "answer"
    wb_str = " ".join(word_bank)

    t0 = time.time()
    hits = kb_rag.search(conn, query, top=top, book=eff_book, series=series,
                         unit=eff_unit, word_bank=wb_str)
    # 若带 unit 查不到（例如跨单元复习题），自动放宽 unit 再试一次
    if not hits and eff_unit is not None:
        hits = kb_rag.search(conn, query, top=top, book=eff_book, series=series,
                             unit=None, word_bank=wb_str)
    elapsed_ms = round((time.time() - t0) * 1000, 1)

    if not hits:
        return {
            "ok": False, "elapsed_ms": elapsed_ms, "book": eff_book, "unit": eff_unit,
            "section": section, "query": query, "question_count": len(questions),
            "hit_rate": 0.0, "confidence": "LOW", "can_auto_submit": False,
            "reasons": ["知识库未命中任何候选块（可检查书名/单元或按 kb-builder.md 补录）"],
            "matched_chunk": None, "items": [],
        }

    # 在 Top-K 命中块中择优挑选「题数与题型最契合」的一块
    best = None
    rank_val = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}
    for ch in hits:
        mapped, hr, conf, reasons = match_answers_to_questions(ch, questions, word_bank)
        # 综合排序：置信度等级 > 命中率 > RAG 分数
        key = (rank_val[conf], hr, ch["score"])
        if best is None or key > best[0]:
            best = (key, ch, mapped, hr, conf, reasons)

    _, chosen, mapped, hit_rate, confidence, reasons = best
    low_cnt = sum(1 for it in mapped if it["confidence"] == "LOW")
    can_auto_submit = (
        len(questions) > 0
        and confidence == "HIGH"
        and hit_rate >= 0.80
        and low_cnt == 0
        and all(it["answer"] for it in mapped)
    )
    return {
        "ok": True,
        "elapsed_ms": elapsed_ms,
        "book": eff_book or chosen["book"],
        "unit": eff_unit if eff_unit is not None else chosen["unit"],
        "section": section,
        "query": query,
        "question_count": len(questions),
        "hit_rate": hit_rate,
        "confidence": confidence,
        "can_auto_submit": can_auto_submit,
        "reasons": reasons,
        "matched_chunk": {
            "series": chosen["series"],
            "book": chosen["book"],
            "unit": chosen["unit"],
            "section": chosen["section"],
            "score": chosen["score"],
            "word_bank_overlap": chosen.get("word_bank_overlap", 0.0),
        },
        "items": mapped,
    }


def format_review_sheet(res: dict) -> str:
    """按 SKILL.md 模板输出清晰可读的审核单（低置信度置顶提示）。"""
    mc = res.get("matched_chunk") or {}
    lines = [
        "## U校园知识库作答审核单",
        f"- 题目小节：{res.get('section') or '（未识别）'} · 共 {res.get('question_count', 0)} 题 · RAG 耗时 {res.get('elapsed_ms', 0)}ms",
        f"- 命中知识库：{mc.get('series', '—')} / {mc.get('book', '—')} · Unit {mc.get('unit', '—')} · §{mc.get('section', '—')} (score={mc.get('score', 0)})",
        f"- 命中率：{int(res.get('hit_rate', 0) * 100)}% · 综合置信度：**{res.get('confidence', 'LOW')}** · 自动提交闸门：{'✅ 允许' if res.get('can_auto_submit') else '🔒 拦截（仅人工核对后提交）'}",
        f"- 判定依据：{'；'.join(res.get('reasons') or [])}",
        "",
        "| 题号 | 题型 | 置信度 | 解析答案 |",
        "| --- | --- | --- | --- |",
    ]
    # 低置信度置顶，方便人工一眼扫查
    order = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}
    for it in sorted(res.get("items") or [], key=lambda x: (order.get(x["confidence"], 9), x["index"])):
        ans_preview = (it["answer"] or "（未命中）").replace("\n", " ↵ ")
        if len(ans_preview) > 90:
            ans_preview = ans_preview[:87] + "…"
        lines.append(f"| {it['no']} | {it['type']} | {it['confidence']} | {ans_preview} |")
    return "\n".join(lines)


# ---------------------------------------------------------------- 浏览器执行层

NEXT_BTN_JS = (
    "(()=>[...document.querySelectorAll('a,button,div,span')].some("
    "e=>e.children.length===0&&(e.innerText||'').trim()==='下一题'&&e.offsetParent!==null))()"
)
PAGE_SNIP_JS = "(()=>(document.body&&document.body.innerText||'').slice(0,1200))()"
COUNTER_JS = "(()=>{const m=(document.body.innerText||'').match(/(\\d+)\\s*\\/\\s*(\\d+)/);return m?[+m[1],+m[2]]:null;})()"
AUTO_JS = "(()=>{const a=[...document.querySelectorAll('div.action')].find(e=>/自动播放|暂停自动播放/.test(e.innerText||''));return a?a.innerText.replace(/\\s+/g,'').trim():null;})()"
AUTO_CLICK_JS = "(()=>{const a=[...document.querySelectorAll('div.action')].find(e=>/^自动播放$/.test((e.innerText||'').trim()));if(!a)return false;a.click();return true;})()"
NEXT_DISABLED_JS = "(()=>{const n=[...document.querySelectorAll('div.action')].find(e=>/下一个/.test(e.innerText||''));return n?/disabled/.test(n.className):null;})()"


def _stay_heartbeat(drive: DriveClient, minutes: float):
    if minutes <= 0:
        return
    print(f"[stay] 开始挂机停留 {minutes:.1f} 分钟（每分钟输出心跳）…", flush=True)
    end = time.time() + minutes * 60.0
    beat = 0
    while time.time() < end:
        time.sleep(min(60.0, max(1.0, end - time.time())))
        beat += 1
        left = max(0.0, (end - time.time()) / 60.0)
        # 轻量滚动模拟真实阅读
        drive.evaljs("(()=>{window.scrollBy(0,120);setTimeout(()=>window.scrollBy(0,-120),800);return 1;})()")
        print(f"  ⏳ [心跳 #{beat}] 剩余约 {left:.1f} 分钟（正常挂机，非故障）", flush=True)


def _do_cards(drive: DriveClient):
    c = drive.evaljs(COUNTER_JS)
    if not c:
        drive.evaljs("(()=>{window.scrollTo({top:300});setTimeout(()=>window.scrollTo({top:0}),1200);return 1;})()")
        return "read"
    total = int(c[1])
    if drive.evaljs(AUTO_JS) == "自动播放":
        drive.evaljs(AUTO_CLICK_JS)
    t0, last, stuck, cur = time.time(), -1, 0, 0
    while time.time() - t0 < 1200:
        time.sleep(6)
        c2 = drive.evaljs(COUNTER_JS)
        cur = int(c2[0]) if c2 else 0
        if cur >= total and drive.evaljs(NEXT_DISABLED_JS):
            break
        if cur == last:
            stuck += 1
            if stuck >= 2 and drive.evaljs(AUTO_JS) == "自动播放":
                drive.evaljs(AUTO_CLICK_JS)
                stuck = 0
        else:
            stuck = 0
        last = cur
    print(f"  [cards] 词汇卡播放结束 {cur}/{total}（{int(time.time() - t0)}s）", flush=True)
    return "cards_ok"


def execute_current_page(drive: DriveClient, conn, book: str = "", series: str = "",
                         unit=None, do_fill: bool = False, auto_submit: bool = False,
                         stay_min: float = 0.0, section_hint: str = "") -> dict:
    """对当前已打开的题目页（支持多步「下一题」）执行检索 → 审核单 → 可选回填与受控提交。"""
    step = 0
    step_reports = []
    all_steps_high = True
    all_steps_filled_ok = True

    while True:
        step += 1
        cur_url = drive.evaljs("location.href") or ""
        if cur_url and not re.search(r"(ucontent|ipub)\.unipus\.cn", cur_url):
            print(f"⚠️ 当前页面不是 U校园习题页（{cur_url[:80]}），已中止避免误填非作答输入框。", flush=True)
            return {"status": "not_exercise_page", "url": cur_url, "steps": step_reports}
        page_text = drive.evaljs(PAGE_SNIP_JS) or ""
        if RISK_TEXT_RE.search(page_text):
            print("🛑 检测到风控/验证码提示，立即停手交人工处理！", flush=True)
            return {"status": "risk_stop", "steps": step_reports}

        ex = drive.extract_raw()
        if ex.get("risk"):
            print(f"🛑 驱动回报风控/限流信号：{ex.get('reason')}，立即停手！", flush=True)
            return {"status": "risk_stop", "reason": ex.get("reason"), "steps": step_reports}
        data = ex.get("data") or {}
        if section_hint:
            cur_sec = (data.get("section") or "").strip()
            if not cur_sec:
                data["section"] = section_hint
            elif section_hint.lower() not in cur_sec.lower():
                # 补齐任务子标题（避免只剩父节名导致同节内多个子任务混淆）
                tail = section_hint.split("·")[-1].strip()
                if tail and tail.lower() not in cur_sec.lower():
                    data["section"] = f"{cur_sec} · {tail}"
        qs = data.get("questions") or []
        if not qs:
            if step == 1:
                print("ℹ️ 当前页面无作答控件（可能是阅读/导学页），仅做轻量滚动。", flush=True)
                drive.evaljs("(()=>{window.scrollTo({top:300});setTimeout(()=>window.scrollTo({top:0}),1200);return 1;})()")
                if stay_min > 0:
                    _stay_heartbeat(drive, stay_min)
                return {"status": "read", "steps": step_reports}
            break

        res = solve_extracted_page(conn, data, book=book, series=series, unit=unit)
        step_reports.append(res)
        print(f"\n--- Step {step} ---\n{format_review_sheet(res)}\n", flush=True)

        if not res["can_auto_submit"]:
            all_steps_high = False

        if do_fill:
            payload = {str(it["index"]): it["answer"] for it in res["items"] if it["answer"]}
            if not payload:
                print("⚠️ 无可回填答案，跳过本步回填。", flush=True)
                all_steps_filled_ok = False
            else:
                fr = drive.call("fill", body={"answers": payload}, timeout=300)
                if fr.get("_error"):
                    print(f"❌ 回填出错：{fr['_error']}", flush=True)
                    all_steps_filled_ok = False
                    return {"status": "fill_error", "steps": step_reports}
                ok = bool(fr.get("allOk"))
                if not ok:
                    bad = [v for v in (fr.get("verify") or []) if not v.get("ok")]
                    hard = [v for v in bad if not (
                        v.get("type") == "essay"
                        and _norm_space(v.get("actual"))
                        and _norm_space(v.get("actual")) == _norm_space(v.get("expected"))
                    )]
                    ok = (len(hard) == 0)
                print(f"  [fill] 回填 {len(payload)}/{len(qs)} 题 · 回读校验={'✅ 通过' if ok else '❌ 存在差异'}", flush=True)
                if not ok:
                    all_steps_filled_ok = False
                    return {"status": "verify_fail", "steps": step_reports}

        if not drive.evaljs(NEXT_BTN_JS):
            break
        drive.call("click", text="下一题", exact="1", timeout=60)
        time.sleep(2.0)

    status = "preview"
    if do_fill:
        status = "filled_not_submitted"
        if auto_submit:
            if all_steps_high and all_steps_filled_ok:
                sr = drive.call("submit", timeout=150)
                ok_sub = bool(sr.get("successSignal") or not sr.get("hasSubmitAfter"))
                status = "submitted" if ok_sub else "submit_uncertain"
                print(f"  [submit] 自动提交结果：{status}（successSignal={sr.get('successSignal')}）", flush=True)
            else:
                print("🔒 未满足自动提交安全门槛（置信度/完整度/回读校验未全绿），已降级为【只填不交】！", flush=True)
        else:
            print("🔒 遵守默认安全策略【只填不交】：答案已回填并校验，请在页面检查后手动点击「提 交」。", flush=True)

    if stay_min > 0:
        _stay_heartbeat(drive, stay_min)

    return {"status": status, "steps": step_reports}


# ---------------------------------------------------------------- 离线自测（端到端验证）

SELF_TEST_CASES = [
    {
        "name": "Banked Cloze（词库+小节双命中 · 高置信度）",
        "book": "nce_4_rw_3",
        "unit": 3,
        "page": {
            "url": "https://ucontent.unipus.cn/#/course/nce_4_rw_3/u3",
            "section": "3-6 Read and practice · Banked cloze",
            "directions": "Fill in the blanks by selecting suitable words from the word bank.",
            "wordBank": ["economics", "maximize", "optimal", "outcomes", "classical",
                         "competition", "rational", "welfare", "account", "context"],
            "questions": [{"index": i, "type": "blank", "no": str(i + 1), "context": f"{i+1}. ___"} for i in range(10)],
        },
        "expect_conf": "HIGH",
        "expect_first": "economics",
    },
    {
        "name": "短选择题答案（曾被 MIN_CHARS=30 丢弃 · 现 100% 召回）",
        "book": "新未来大学英语 综合教程1",
        "unit": 1,
        "page": {
            "url": "https://ucontent.unipus.cn/#/course/nf_rw_1/u1",
            "section": "Section 1 · Episode 1 · Viewing · Comprehension-2",
            "directions": "Watch the video and choose the best answer.",
            "wordBank": [],
            "questions": [
                {"index": i, "type": "choice", "no": str(i + 1), "stem": f"{i+1}. Question",
                 "options": [{"key": k, "text": ""} for k in "ABCDEF"]}
                for i in range(3)
            ],
        },
        "expect_conf": "HIGH",
        "expect_first": "A",
    },
    {
        "name": "常规选择题（新编3 U4 Detailed understanding）",
        "book": "新编大学英语 综合教程3",
        "unit": 4,
        "page": {
            "url": "https://ucontent.unipus.cn/#/course/nce_4_rw_3/u4",
            "section": "4-4 Read and understand · Detailed understanding",
            "directions": "Choose the best answer.",
            "wordBank": [],
            "questions": [
                {"index": i, "type": "choice", "no": str(i + 1), "stem": f"{i+1}. Freediving",
                 "options": [{"key": "A", "text": ""}, {"key": "B", "text": ""}, {"key": "C", "text": ""}, {"key": "D", "text": ""}]}
                for i in range(6)
            ],
        },
        "expect_conf": "HIGH",
        "expect_first": "B",
    },
    {
        "name": "段落翻译（新编3 U2 Translating · 整段范文直取）",
        "book": "新编大学英语 综合教程3",
        "unit": 2,
        "page": {
            "url": "https://ucontent.unipus.cn/#/course/nce_4_rw_3/u2",
            "section": "2-14 Read and translate · Translating",
            "directions": "Translate the following passage into Chinese.",
            "wordBank": [],
            "questions": [{"index": 0, "type": "essay", "no": "1", "context": "Many people think their career path begins..."}],
        },
        "expect_conf": "HIGH",
        "expect_first": "许多人",
    },
    {
        "name": "单元号冲突安全护栏（页面 3-4 但参数指定 Unit 4）",
        "book": "nce_4_rw_3",
        "unit": 4,
        "page": {
            "url": "https://ucontent.unipus.cn/#/course/nce_4_rw_3/u3",
            "section": "3-4 Read and understand · Detailed understanding",
            "directions": "",
            "wordBank": [],
            "questions": [{"index": 0, "type": "choice", "no": "1", "options": [{"key": "A", "text": ""}, {"key": "B", "text": ""}]}],
        },
        "expect_conf": "LOW",
        "expect_first": "",
    },
    {
        "name": "理解当代中国2 课程代码自动推断（ljddzgdxyyzhjc2）",
        "book": "",
        "unit": None,
        "page": {
            "url": "https://ucontent.unipus.cn/_ipublishpc_default/pc.html#/course-v3:xxx+ljddzgdxyyzhjc2+2025/courseware/u5/u5g1",
            "section": "Language in focus",
            "directions": "",
            "wordBank": [],
            "questions": [{"index": 0, "type": "essay", "no": "1", "context": "Language in focus"}],
        },
        "expect_conf": "HIGH",
        "expect_first": "",
    },
    {
        "name": "未收录/不匹配安全闸门（自动拦截提交）",
        "book": "不存在的虚拟教材999",
        "unit": 1,
        "page": {
            "url": "https://ucontent.unipus.cn/#/course/fake/u1",
            "section": "Fake Section",
            "directions": "",
            "wordBank": [],
            "questions": [{"index": 0, "type": "blank", "no": "1", "context": "1. ___"}],
        },
        "expect_conf": "LOW",
        "expect_first": "",
    },
    {
        "name": "新标准三版视听说3 U1 判断题（T/F 选项键 + 含 False 订正句剥离）",
        "book": "新标准大学英语 视听说教程3",
        "unit": 1,
        "page": {
            "url": "",
            "section": "Inside view · Conversation 1 · Reference answers",
            "directions": "Check the true statements and correct the false ones.",
            "wordBank": [],
            "questions": [
                {"index": i, "type": "choice", "no": str(i + 1), "stem": "Janet Andy London New York website",
                 "options": [{"key": "T", "text": "True"}, {"key": "F", "text": "False"}]}
                for i in range(5)
            ],
        },
        "expect_conf": "HIGH",
        "expect_first": "T",
    },
    {
        "name": "新标准三版视听说3 U1 判断题（U校园 A:True/B:False 语义映射）",
        "book": "新标准大学英语 视听说教程3",
        "unit": 1,
        "page": {
            "url": "",
            "section": "Inside view · Conversation 1 · Reference answers",
            "directions": "Decide whether the statements are true or false.",
            "wordBank": [],
            "questions": [
                {"index": i, "type": "choice", "no": str(i + 1), "stem": "Janet Andy London New York website",
                 "options": [{"key": "A", "text": "True"}, {"key": "B", "text": "False"}]}
                for i in range(5)
            ],
        },
        "expect_conf": "HIGH",
        "expect_first": "A",
    },
    {
        "name": "新一代综合1（提高篇）U1 Words and expressions 选词填空",
        "book": "新一代大学英语 综合教程1（提高篇）",
        "unit": 1,
        "page": {
            "url": "",
            "section": "iExplore 1 · Words and expressions",
            "directions": "Fill in the blanks with the words given below.",
            "wordBank": ["tremendous", "frightened", "deserves", "dominated", "complicated", "educational", "supervision", "evolve"],
            "questions": [{"index": i, "type": "blank", "no": str(i + 1), "context": f"{i+1}. ___"} for i in range(8)],
        },
        "expect_conf": "HIGH",
        "expect_first": "tremendous",
    },
    {
        "name": "新一代综合2（提高篇）U1 Translation 段落翻译",
        "book": "新一代大学英语 综合教程2（提高篇）",
        "unit": 1,
        "page": {
            "url": "",
            "section": "Translation",
            "directions": "Translate the paragraph into Chinese.",
            "wordBank": [],
            "questions": [{"index": 0, "type": "essay", "no": "1", "context": "在社交媒体时代 社交网络 微信 微博"}],
        },
        "expect_conf": "HIGH",
        "expect_first": "在社交媒体时代",
    },
]


def cmd_solve_json(args):
    conn = kb_rag.open_db()
    if args.self_test:
        passed = 0
        for case in SELF_TEST_CASES:
            res = solve_extracted_page(conn, case["page"], book=case["book"], unit=case["unit"])
            first_ans = res["items"][0]["answer"] if res["items"] else ""
            ok = (res["confidence"] == case["expect_conf"]) and (
                (not case["expect_first"]) or (case["expect_first"] in first_ans)
            )
            passed += ok
            print(f"  {'✅' if ok else '❌'} [{case['name']}] conf={res['confidence']} "
                  f"hit={int(res['hit_rate']*100)}% gate={res['can_auto_submit']} "
                  f"q1={first_ans[:32]!r} ({res['elapsed_ms']}ms)")
        conn.close()
        print(f"[auto_solve self-test] {passed}/{len(SELF_TEST_CASES)} 端到端离线验证通过")
        if passed != len(SELF_TEST_CASES):
            sys.exit(1)
        return

    page_data = json.loads(Path(args.input).read_text(encoding="utf-8"))
    res = solve_extracted_page(conn, page_data, book=args.book, series=args.series, unit=args.unit)
    conn.close()
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(format_review_sheet(res))
    if args.report:
        Path(args.report).write_text(
            json.dumps(res, ensure_ascii=False, indent=2) if args.report.endswith(".json") else format_review_sheet(res),
            encoding="utf-8",
        )


def cmd_solve_page(args):
    drive = DriveClient(args.server)
    if not drive.ping():
        raise SystemExit(f"无法连接本地驱动 {args.server}，请先运行：node mcp/serve.mjs")
    conn = kb_rag.open_db()
    report = execute_current_page(
        drive, conn, book=args.book, series=args.series, unit=args.unit,
        do_fill=args.fill, auto_submit=args.auto_submit, stay_min=args.stay,
    )
    conn.close()
    if args.report:
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"→ 已写入报告 {args.report}")


def cmd_run_unit(args):
    drive = DriveClient(args.server)
    if not drive.ping():
        raise SystemExit(f"无法连接本地驱动 {args.server}，请先运行：node mcp/serve.mjs")
    if args.detail_url:
        drive.call("nav", url=args.detail_url, timeout=90)
        time.sleep(1.5)
    elif args.course_name:
        r = drive.call("open-course", book=args.course_name, timeout=90)
        if not r.get("ok"):
            raise SystemExit(f"打开课程失败：{r}")
        time.sleep(1.5)

    tasks_resp = drive.call("tasks", unit=args.unit, timeout=90)
    if not tasks_resp.get("ok"):
        raise SystemExit(f"读取单元任务失败：{tasks_resp}")
    detail_url = args.detail_url or tasks_resp.get("url", "")
    raw_data = tasks_resp.get("data") or {}
    sections = raw_data.get("sections", []) if isinstance(raw_data, dict) else raw_data

    state_path = Path(args.state_file)
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    conn = kb_rag.open_db()

    queue = []
    seen_title = {}
    for sec in sections:
        sec_name = sec.get("section", "")
        for t in sec.get("tasks", []):
            title = t.get("title", "").strip()
            nth = seen_title.get(title, 0)
            seen_title[title] = nth + 1
            if not args.all_tasks and t.get("tag") != "必修":
                continue
            if t.get("state") == "已锁定":
                continue
            if not args.include_done and t.get("state") == "已完成":
                continue
            if HUMAN_TASK_RE.search(title) or HUMAN_TASK_RE.search(sec_name):
                continue
            key = f"U{args.unit}|{sec_name}|{title}"
            if args.only and args.only not in key:
                continue
            if state.get(key) in ("submitted", "filled_not_submitted", "cards_ok", "read"):
                continue
            queue.append({"key": key, "section": sec_name, "title": title, "nth": nth})

    print(f"[run-unit] Unit {args.unit} 待处理 {len(queue)} 个任务 | fill={args.fill} | auto_submit={args.auto_submit} | stay={args.stay}min")
    done = 0
    for item in queue:
        if args.limit and done >= args.limit:
            print(f"[run-unit] 已达 --limit {args.limit}，停止。")
            break
        print(f"\n================ {item['key']} ================", flush=True)
        if detail_url:
            drive.call("nav", url=detail_url, timeout=90)
            time.sleep(1.2)
        cr = drive.call("click-row", unit=args.unit, title=item["title"], section=item["section"], nth=item["nth"], timeout=120)
        if not cr.get("ok"):
            print(f"  ❌ 打开任务失败：{cr}", flush=True)
            state[item["key"]] = "navfail"
            state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            continue
        time.sleep(2.5)

        t0 = time.time()
        if item["title"].lower() == "vocabulary":
            st = _do_cards(drive)
            if args.stay > 0:
                _stay_heartbeat(drive, max(0.0, args.stay - (time.time() - t0) / 60.0))
        else:
            sec_hint = f"{item['section']} · {item['title']}".strip(" ·")
            rep = execute_current_page(
                drive, conn, book=args.book, series=args.series, unit=args.unit,
                do_fill=args.fill, auto_submit=args.auto_submit,
                stay_min=max(0.0, args.stay - (time.time() - t0) / 60.0),
                section_hint=sec_hint,
            )
            st = rep["status"]
            if st == "risk_stop":
                state[item["key"]] = st
                state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
                break

        state[item["key"]] = st
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        done += 1

    conn.close()
    print(f"\n[run-unit] 本轮结束，共处理 {done} 个任务。状态已保存至 {state_path}")


def main():
    ap = argparse.ArgumentParser(description="基于 RAG 知识库的 U校园自动作答脚本（默认只填不交）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("solve-page", help="对当前已打开的题目页检索知识库、生成审核单并可选回填")
    p1.add_argument("--server", default=DEFAULT_SERVER, help="mcp/serve.mjs 地址（默认 http://127.0.0.1:8791）")
    p1.add_argument("--book", default="", help="教材名或课程代码（如 nce_4_rw_3 / 综合教程3）")
    p1.add_argument("--series", default="", help="系列名（用于区分第三版/第四版）")
    p1.add_argument("--unit", type=int, default=None, help="单元号")
    p1.add_argument("--fill", action="store_true", help="将高/中置信度答案回填到页面（默认仅预览审核单）")
    p1.add_argument("--auto-submit", action="store_true", help="显式授权自动提交（须同时满足高置信度与回读全通过）")
    p1.add_argument("--stay", type=float, default=0.0, help="完成后挂机刷时长（分钟）")
    p1.add_argument("--report", default="", help="保存 JSON 报告路径")

    p2 = sub.add_parser("run-unit", help="整单元巡航作答（自动分流词汇卡/阅读/习题，支持断点续跑）")
    p2.add_argument("--server", default=DEFAULT_SERVER)
    p2.add_argument("--book", required=True, help="知识库教材名或课程代码（如 nce_4_rw_3）")
    p2.add_argument("--series", default="", help="系列名过滤")
    p2.add_argument("--unit", type=int, required=True, help="要巡航的 Unit 编号")
    p2.add_argument("--detail-url", default="", help="教程详情页 URL（优先于 --course-name）")
    p2.add_argument("--course-name", default="", help="课程管理页上的教材名片段（自动点击进入）")
    p2.add_argument("--all-tasks", action="store_true", help="连选修任务一起做（默认仅做必修）")
    p2.add_argument("--include-done", action="store_true", help="也遍历已完成任务（用于审计/复核已通关课程）")
    p2.add_argument("--only", default="", help="只处理 key 包含此子串的任务")
    p2.add_argument("--limit", type=int, default=0, help="最多处理几个任务（0=不限）")
    p2.add_argument("--fill", action="store_true", help="执行回填（默认只生成审核单）")
    p2.add_argument("--auto-submit", action="store_true", help="显式授权自动提交（受高置信度安全闸门保护）")
    p2.add_argument("--stay", type=float, default=0.0, help="每节目标停留时长（分钟）")
    p2.add_argument("--state-file", default=str(ROOT / ".cache" / "auto_solve_state.json"))

    p3 = sub.add_parser("solve-json", help="离线模式：对本地提取题目 JSON 或内置自测集运行 RAG 求解")
    p3.add_argument("--input", default="", help="extract_questions_v2.js 导出的 JSON 文件")
    p3.add_argument("--self-test", action="store_true", help="运行内置 5 场景端到端回归自测")
    p3.add_argument("--book", default="")
    p3.add_argument("--series", default="")
    p3.add_argument("--unit", type=int, default=None)
    p3.add_argument("--json", action="store_true")
    p3.add_argument("--report", default="")

    args = ap.parse_args()
    {"solve-page": cmd_solve_page, "run-unit": cmd_run_unit, "solve-json": cmd_solve_json}[args.cmd](args)


if __name__ == "__main__":
    main()
