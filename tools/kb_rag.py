#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""知识库 RAG 检索层：Markdown 小节分块 + BM25 索引 + 命令行检索。

零第三方依赖（纯标准库），离线可用，题目数据不出境。索引缓存于 .cache/rag/，
知识库文件有变化时自动重建（也可手动 `build`）。

用法：
  python tools/kb_rag.py build                      # 重建索引
  python tools/kb_rag.py search "banked cloze 词库" --book 新编 --unit 3 --top 5
  python tools/kb_rag.py search "Language in use" --json --top 3
  python tools/kb_rag.py stats                      # 索引规模
  python tools/kb_rag.py eval                       # 内置回归自测

设计要点（2026-12 初版）：
  - 分块：一本书 = 一个文档；`## ` 小节为基本块；超长小节按段落再切成 ≤1400 字符的子块
    （相邻子块保留 120 字符重叠）；`# ` 行里的 `Unit N` 记入块元数据，供 --unit 过滤。
  - 中文按 **字二元组（bigram）** 切词（无需分词词典，对「小节名/题干」这类短查询很稳），
    英文按单词小写 + 轻量去复数 s，过滤常见停用词。
  - BM25（k1=1.2, b=0.75）；书名/系列名/小节名各重复计入 2~3 次做字段加权
    （查询常带教材名或小节名）。
  - 检索结果带 score / 书名 / Unit / 小节 / 文本片段，与 references/knowledge-base.md
    的命中置信度约定配合使用（小节名+词库双命中=高）。
"""
import argparse
import gzip
import json
import math
import pickle
import re
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KB_DIR = ROOT / "knowledge"
INDEX_DIR = ROOT / ".cache" / "rag"
INDEX_FILE = INDEX_DIR / "index.pkl.gz"
MANIFEST = INDEX_DIR / "manifest.json"

MAX_CHARS = 1400
MIN_CHARS = 30
OVERLAP = 120
K1, B = 1.2, 0.75

CJK = r"\u4e00-\u9fff"
TOKEN_RE = re.compile(rf"[{CJK}]+|[a-z][a-z0-9'\-]*|\d+(?:\.\d+)?")
STOP_EN = set("""a an the of to in on at by for with from and or but not no is are was were be been being
this that these those as it its their his her they we you i he she them our your my me do does did
have has had will would can could should may might must than then so such into over under about
more most some any each other also only very there here when where what which who whom how why
all both if else while during before after above below up down out off again further once""".split())
STOP_ZH = set("的了是和等与及或且而之其此那哪吗呢啊吧着过也就都还又才把被让给对向从到于以为所")
HEAD_RE = re.compile(r"^Unit\s*(\d+)\b", re.I)
UNIT_IN_TITLE = re.compile(r"\bUnit\s*(\d+)\b", re.I)


# ---------------------------------------------------------------- 分词

def stem_en(w: str) -> str:
    if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def tokenize(text: str):
    """文本 → token 列表（中文 bigram + 英文/数字词）。"""
    out = []
    for m in TOKEN_RE.finditer(text.lower()):
        s = m.group(0)
        if s[0] >= "\u4e00":
            n = len(s)
            if n == 1:
                if s not in STOP_ZH:
                    out.append(s)
                continue
            for i in range(n - 1):
                a, b = s[i], s[i + 1]
                if a in STOP_ZH and b in STOP_ZH:
                    continue
                out.append(a + b)
        else:
            if s in STOP_EN:
                continue
            if s.isalpha() and len(s) == 1:
                continue
            out.append(stem_en(s))
    return out


# ---------------------------------------------------------------- 分块

def split_long(text: str, max_chars: int = MAX_CHARS, overlap: int = OVERLAP):
    """把超长小节按段落切成 ≤max_chars 的子块（相邻块带 overlap 字符重叠）。"""
    text = text.strip()
    if len(text) <= max_chars:
        return [text]
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    # 超长段落先按行切，再不行按句子/硬切
    pieces = []
    for p in paras:
        if len(p) <= max_chars:
            pieces.append(p)
            continue
        for line in p.split("\n"):
            line = line.strip()
            while len(line) > max_chars:
                cut = line.rfind("。", 0, max_chars - 20)
                if cut < max_chars * 0.3:
                    cut = line.rfind(". ", 0, max_chars - 20)
                if cut < max_chars * 0.3:
                    cut = max_chars - 1
                pieces.append(line[:cut + 1].strip())
                line = line[cut + 1:].strip()
            if line:
                pieces.append(line)

    chunks, buf = [], ""
    for p in pieces:
        cand = (buf + "\n\n" + p) if buf else p
        if len(cand) <= max_chars:
            buf = cand
        else:
            if buf:
                chunks.append(buf)
            tail = buf[-overlap:] if buf else ""
            buf = (tail + "\n" + p) if (tail and len(tail) + 1 + len(p) <= max_chars + overlap) else p
    if buf:
        chunks.append(buf)
    return chunks


def parse_book(path: Path, series: str, book: str):
    """解析一本书的 Markdown，产出 [{series, book, unit, section, text}]。"""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    chunks = []
    unit = None
    section = ""
    buf = []

    def flush():
        nonlocal buf
        body = "\n".join(buf).strip()
        # 书头引用块（来源/已转录单元等）不是答案内容，不进索引，避免污染检索
        if not section and body.startswith(">"):
            buf = []
            return
        if not body or len(body) < MIN_CHARS:
            return
        full = f"{section}\n{body}" if section else body
        for piece in split_long(full):
            if len(piece) >= MIN_CHARS:
                chunks.append({"series": series, "book": book, "unit": unit,
                               "section": section, "text": piece})

    for line in lines:
        if line.startswith("# "):
            flush()
            buf = []
            m = HEAD_RE.match(line[2:].strip()) or UNIT_IN_TITLE.search(line)
            unit = int(m.group(1)) if m else None
            section = ""
        elif line.startswith("## "):
            flush()
            buf = []
            section = line[3:].strip()
            m = UNIT_IN_TITLE.search(section)
            if m:
                unit = int(m.group(1))
        else:
            buf.append(line)
    flush()
    return chunks


def collect_chunks(kb_dir: Path = KB_DIR):
    chunks = []
    for path in sorted(kb_dir.rglob("*.md")):
        if path.name == "INDEX.md" or path.name.startswith("."):
            continue
        series = path.parent.name if path.parent != kb_dir else ""
        book = path.stem
        chunks.extend(parse_book(path, series, book))
    return chunks


# ---------------------------------------------------------------- 索引

def build_index(kb_dir: Path = KB_DIR, index_dir: Path = INDEX_DIR, verbose=True):
    t0 = time.time()
    chunks = collect_chunks(kb_dir)
    postings = {}   # term -> list[(chunk_idx, tf)]
    doclen = []
    for ci, ch in enumerate(chunks):
        # 字段加权：书名/系列/小节名重复计入，查询带教材名或小节名时更易命中
        head = f"{ch['book']} {ch['book']} {ch['series']} {ch['section']} {ch['section']}"
        toks = tokenize(head + "\n" + ch["text"])
        doclen.append(len(toks))
        tf = {}
        for t in toks:
            tf[t] = tf.get(t, 0) + 1
        for t, f in tf.items():
            postings.setdefault(t, []).append((ci, f))
    n = len(chunks)
    avgdl = sum(doclen) / n if n else 0.0
    idf = {t: math.log(1 + (n - len(p) + 0.5) / (len(p) + 0.5)) for t, p in postings.items()}
    index = {
        "version": 1,
        "built_at": datetime.now().isoformat(timespec="seconds"),
        "n_chunks": n, "avgdl": avgdl,
        "chunks": chunks, "doclen": doclen, "idf": idf, "postings": postings,
    }
    index_dir.mkdir(parents=True, exist_ok=True)
    with gzip.open(index_dir / INDEX_FILE.name, "wb", compresslevel=6) as f:
        pickle.dump(index, f, protocol=pickle.HIGHEST_PROTOCOL)
    files = snapshot_kb(kb_dir)
    (index_dir / MANIFEST.name).write_text(json.dumps({
        "built_at": index["built_at"], "n_chunks": n, "vocab": len(postings),
        "avgdl": round(avgdl, 1), "files": files,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    if verbose:
        print(f"[rag] 索引完成：{n} 块 · 词表 {len(postings)} · 均长 {avgdl:.0f} tok · "
              f"{time.time() - t0:.1f}s → {index_dir / INDEX_FILE.name}")
    return index


def snapshot_kb(kb_dir: Path = KB_DIR):
    out = {}
    for p in sorted(kb_dir.rglob("*.md")):
        if p.name == "INDEX.md":
            continue
        st = p.stat()
        out[str(p.relative_to(kb_dir))] = [st.st_mtime_ns, st.st_size]
    return out


def load_index(index_dir: Path = INDEX_DIR, auto_build=True, kb_dir: Path = KB_DIR):
    need = False
    idx, man = None, None
    if not (index_dir / INDEX_FILE.name).exists() or not (index_dir / MANIFEST.name).exists():
        need = True
    else:
        man = json.loads((index_dir / MANIFEST.name).read_text(encoding="utf-8"))
        if man.get("files") != snapshot_kb(kb_dir):
            need = True
    if need:
        if not auto_build:
            raise SystemExit("索引不存在或已过期，请先运行：python tools/kb_rag.py build")
        print("[rag] 索引缺失/过期，自动重建…", file=sys.stderr)
        idx = build_index(kb_dir, index_dir, verbose=False)
    if idx is None:
        with gzip.open(index_dir / INDEX_FILE.name, "rb") as f:
            idx = pickle.load(f)
    return idx


# ---------------------------------------------------------------- 检索

def search(idx, query: str, top: int = 5, book: str = "", series: str = "", unit=None):
    q_toks = tokenize(query)
    if not q_toks:
        return []
    n, avgdl, k1, b = idx["n_chunks"], idx["avgdl"], K1, B
    doclen, idf, postings, chunks = idx["doclen"], idx["idf"], idx["postings"], idx["chunks"]
    qfreq = {}
    for t in q_toks:
        qfreq[t] = qfreq.get(t, 0) + 1
    scores = {}
    for t, qf in qfreq.items():
        plist = postings.get(t)
        if not plist:
            continue
        w = idf[t] * qf
        for ci, tf in plist:
            dl = doclen[ci]
            s = w * tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl / avgdl))
            scores[ci] = scores.get(ci, 0.0) + s
    # 过滤（book/series/unit）后取 top
    book_l, series_l = book.lower(), series.lower()
    out = []
    for ci, s in sorted(scores.items(), key=lambda kv: -kv[1]):
        ch = chunks[ci]
        if book_l and book_l not in (ch["book"] + " " + ch["series"]).lower():
            continue
        if series_l and series_l not in ch["series"].lower():
            continue
        if unit is not None and ch["unit"] != int(unit):
            continue
        out.append({
            "score": round(s, 3), "book": ch["book"], "series": ch["series"],
            "unit": ch["unit"], "section": ch["section"], "chars": len(ch["text"]),
            "text": ch["text"],
        })
        if len(out) >= top:
            break
    return out


# ---------------------------------------------------------------- 自测

EVAL_CASES = [
    # (查询, 过滤参数, 期望命中的书名子串, 期望 Unit)
    ("banked cloze 词库", {"book": "新编大学英语 综合教程3", "unit": 3}, "新编大学英语 综合教程3", 3),
    ("Unit overview", {"book": "新标准大学英语 综合教程1"}, "新标准大学英语 综合教程1", None),
    ("Reading 1 Banked cloze", {"book": "新视野大学英语 读写教程1"}, "新视野大学英语 读写教程1", None),
    ("Language in use", {"book": "新编大学英语 综合教程1", "unit": 1}, "新编大学英语 综合教程1", 1),
    ("Translation of the Text", {"book": "现代大学英语 精读1"}, "现代大学英语 精读1", None),
]


def cmd_eval(args):
    idx = load_index()
    ok = 0
    for q, params, expect_book, expect_unit in EVAL_CASES:
        res = search(idx, q, top=3, **params)
        hit = any(expect_book in r["book"] and (expect_unit is None or r["unit"] == expect_unit)
                  for r in res)
        ok += hit
        top1 = f"{res[0]['book']} U{res[0]['unit']} §{res[0]['section'][:28]} ({res[0]['score']})" if res else "-"
        print(f"  {'✅' if hit else '❌'} {q!r} → {top1}")
    print(f"[eval] {ok}/{len(EVAL_CASES)} 命中期望书目")


def main():
    ap = argparse.ArgumentParser(description="知识库 RAG 检索（BM25）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("build"); p.add_argument("--knowledge", default=str(KB_DIR))
    p.add_argument("--out", default=str(INDEX_DIR))
    p = sub.add_parser("search")
    p.add_argument("query")
    p.add_argument("--book", default="", help="书名/系列名过滤（子串，不区分大小写）")
    p.add_argument("--series", default="", help="系列目录名过滤")
    p.add_argument("--unit", type=int, default=None, help="只检索指定 Unit")
    p.add_argument("--top", type=int, default=5)
    p.add_argument("--json", action="store_true", help="输出 JSON（给脚本/MCP 用）")
    p.add_argument("--full", action="store_true", help="文本不截断")
    p.add_argument("--max-chars", type=int, default=1600)
    sub.add_parser("stats")
    sub.add_parser("eval")
    args = ap.parse_args()

    if args.cmd == "build":
        build_index(Path(args.knowledge), Path(args.out))
    elif args.cmd == "stats":
        idx = load_index()
        sizes = {}
        for ch in idx["chunks"]:
            sizes[ch["book"]] = sizes.get(ch["book"], 0) + 1
        print(f"块数 {idx['n_chunks']} · 词表 {len(idx['postings'])} · 均长 {idx['avgdl']:.0f} · "
              f"构建于 {idx['built_at']}")
        print(f"覆盖 {len(sizes)} 本书")
    elif args.cmd == "eval":
        cmd_eval(args)
    else:
        idx = load_index()
        res = search(idx, args.query, args.top, args.book, args.series, args.unit)
        if args.json:
            for r in res:
                if not args.full and len(r["text"]) > args.max_chars:
                    r["text"] = r["text"][:args.max_chars] + "…"
            print(json.dumps({"query": args.query, "total": len(res), "results": res},
                             ensure_ascii=False, indent=1))
        else:
            if not res:
                print("（无命中：可换关键词、去掉 --book/--unit 过滤，或退回 grep 精确检索）")
            for i, r in enumerate(res, 1):
                u = f"Unit {r['unit']}" if r["unit"] else "—"
                text = r["text"] if args.full or len(r["text"]) <= args.max_chars else r["text"][:args.max_chars] + "…"
                print(f"\n[{i}] score={r['score']} · {r['book']} · {u} · {r['section']}\n{text}")


if __name__ == "__main__":
    main()
