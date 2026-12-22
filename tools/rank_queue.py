#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按「使用人数（热度）」给剩余待转录教材排序，输出 docs/transcription-queue.json。

数据来源：
  - knowledge/INDEX.md           各系列/教材的转录状态与答案源链接（唯一真相）
  - 本文件 SERIES_HEAT            系列级热度分档（S > A > B），依据全国高校采用面

排序规则（模拟「使用人数优先」）：
  1) 系列热度档：S（使用面最大）→ A → B；同档按 SERIES_ORDER 的系列位次；
  2) 同系列内：先「答案」条目后「课件/思政数字课程」；先低册（册1使用人数 > 册2 > …）；
  3) 同一本书：部分完成(🟨/⚠️) 排在未开始(⏳) 之前（续跑成本更低）。
已 ✅ 完成 / ❌ 无源 的条目不计入待办(pending)，只计入 stats。

用法：
  python tools/rank_queue.py            # 打印待办前 25 条
  python tools/rank_queue.py --write    # 写 docs/transcription-queue.json 并打印
  python tools/rank_queue.py --all      # 连已完成/无源也列出
"""
import argparse
import json
import re
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "knowledge" / "INDEX.md"
OUT_JSON = ROOT / "docs" / "transcription-queue.json"

# 系列级热度（使用人数）分档：S=全国高校主干教材（使用面最大）/ A=分类院校与专项常用 / B=专业方向或新形态教材
# 顺序即同档内位次（依据高校采用面 + U校园 上架规模 + 历史需求量）
SERIES_HEAT = [
    ("新视野大学英语（第四版）", "S", "外研社大学英语主干教材，U校园 选课与使用高校数最多的一档"),
    ("新视野大学英语（第三版）", "S", "上一代主干教材，存量高校仍在用，使用人数大"),
    ("新标准大学英语（第二版）", "S", "应用型本科广泛采用的主干教材"),
    ("新标准大学英语（第三版）", "S", "第二版的迭代版，新开课院校多"),
    ("新编大学英语（第四版）", "S", "主干教材，用户本人课程在用（2023版）"),
    ("新一代大学英语", "A", "面向新工科/应用型院校，分基础-提高-发展三级"),
    ("新未来大学英语", "A", "新形态主干教材，使用院校逐年增加"),
    ("理解当代中国系列", "A", "国家「三进」指定系列（外语类专业必修；2026 大学英语综合教程进入 U校园）"),
    ("E英语（第二版）", "A", "艺体类/应用型院校常用"),
    ("现代大学英语", "A", "英语专业精读课主流教材"),
    ("新视野英语教程（第四版）", "A", "高职高专与地方本科常用"),
    ("大学英语听说教程（第二版）", "A", "听说专项课程常用"),
    ("高级英语（第四版）", "A", "英语专业高年级核心课程"),
    ("新视野大学英语 思政数字课程（第三版）", "B", "思政数字课程（配套补充）"),
    ("大学思辨英语教程", "B", "英语专业思辨/写作方向"),
    ("新交际英语", "B", "英语专业交际方向"),
    ("新探索研究生英语", "B", "研究生公共英语"),
    ("新时代核心英语教程", "B", "英语专业综合课"),
    ("新标准商务英语", "B", "商务英语专业"),
    ("应用英语教程", "B", "应用型/职业本科"),
    ("跨文化国际传播英语教程", "B", "新形态教材（U校园，用户账号在用）"),
    ("其他", "B", "单本教材合集（概况类/思政教程）"),
]
TIER_WEIGHT = {"S": 0, "A": 1, "B": 2}

BOOK_TYPE_ORDER = [          # 同系列内题型：综合/读写 > 听说 > 练习册/其他
    ("综合教程", 0), ("读写教程", 0), ("综合英语", 0), ("精读", 0), ("E英语教程", 0), ("读写", 0),
    ("视听说", 1), ("听说", 1), ("听力", 2),
    ("综合训练", 3), ("长篇阅读", 3), ("阅读教程", 2), ("写作教程", 2), ("综合训练", 3),
]


def tier_of(series: str):
    for i, (name, tier, basis) in enumerate(SERIES_HEAT):
        if name in series or series in name:
            return tier, i, basis
    return "B", len(SERIES_HEAT), "未分类"


def parse_index():
    """解析 INDEX.md 的全部条目 → [{series, book, status_text, state, source}]。"""
    rows, series = [], ""
    for line in INDEX.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            series = line[3:].strip()
            continue
        if not line.startswith("|") or "---" in line or "转录状态" in line:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 4:
            continue
        book, status_text, src_cell = cells[0], cells[1], cells[2]
        if not book:
            continue
        # 状态归类：✅ 完成（且无 ❌/⚠️） / ❌ 无源 / 其他（⏳、✅+❌ 混合、教师用书部分等）= 待办
        if status_text.startswith("❌"):
            state = "nosource"
        elif "✅" in status_text and "❌" not in status_text and "⚠️" not in status_text and "待源" not in status_text and "部分" not in status_text:
            state = "done"
        elif "✅" in status_text:
            state = "partial"
        else:
            state = "todo"
        m = re.search(r"\((https?://[^)]+)\)", src_cell)
        rows.append({"series": series, "book": book, "status": status_text,
                     "state": state, "source": m.group(1) if m else ""})
    return rows


def book_sort_key(book: str):
    is_courseware = 1 if ("课件" in book or "思政数字课程" in book) else 0
    order = 5
    for kw, o in BOOK_TYPE_ORDER:
        if kw in book:
            order = o
            break
    nums = re.findall(r"\d+", book)
    n = int(nums[-1]) if nums else 99
    vol = 3 if "3A" in book else 4 if "3B" in book else n
    return (is_courseware, order, vol, book)


def build_queue():
    rows = parse_index()
    pending, stats = [], {"done": 0, "partial": 0, "todo": 0, "nosource": 0, "total": len(rows)}
    series_pos = {}
    for r in rows:
        tier, ti, basis = tier_of(r["series"])
        key = (TIER_WEIGHT[tier], ti)
        series_pos.setdefault(key, 0)
        series_pos[key] += 1
        r.update({"tier": tier, "tier_weight": TIER_WEIGHT[tier], "series_rank": ti,
                  "series_pos": series_pos[key], "basis": basis})
        stats[r["state"]] += 1
    cand = [r for r in rows if r["state"] in ("partial", "todo")]
    cand.sort(key=lambda r: (r["tier_weight"], r["series_rank"], book_sort_key(r["book"]),
                             0 if r["state"] == "partial" else 1))
    for i, r in enumerate(cand, 1):
        pending.append({
            "rank": i, "tier": r["tier"], "series": r["series"], "book": r["book"],
            "state": r["state"], "status": r["status"], "source": r["source"],
            "heat_basis": r["basis"],
        })
    series_list = []
    seen = set()
    for r in rows:
        if r["series"] not in seen:
            seen.add(r["series"])
            series_list.append({"series": r["series"], "tier": r["tier"], "basis": r["basis"]})
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "metric": "使用人数（热度）= 系列级分档 S>A>B，依据全国高校大学英语课程采用面与 U校园 上架/选课规模；同系列内低册优先、答案优先于课件",
        "series": series_list,
        "stats": stats,
        "pending": pending,
        "done": [{"series": r["series"], "book": r["book"], "status": r["status"]} for r in rows if r["state"] == "done"],
        "nosource": [{"series": r["series"], "book": r["book"], "status": r["status"]} for r in rows if r["state"] == "nosource"],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--top", type=int, default=25)
    args = ap.parse_args()
    q = build_queue()
    if args.write:
        OUT_JSON.write_text(json.dumps(q, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    s = q["stats"]
    print(f"共 {s['total']} 条：✅完成 {s['done']} · 🟨部分 {s['partial']} · ⏳待转录 {s['todo']} · ❌无源 {s['nosource']}")
    print(f"待办 {len(q['pending'])} 条（按使用人数热度排序）：")
    for p in (q["pending"] if args.all else q["pending"][: args.top]):
        mark = "🟨" if p["state"] == "partial" else "⏳"
        print(f"  {p['rank']:>3}. [{p['tier']}] {p['series']} / {p['book']} {mark}")
    if args.write:
        print(f"→ 已写入 {OUT_JSON.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
