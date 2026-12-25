#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""知识库 RAG 检索层 v2：层级分块 + SQLite FTS5 BM25F + 增量索引 + 别名/词库加权。

零第三方依赖（纯 Python 标准库 + 内置 SQLite FTS5），离线可用，题目数据不出境。
索引缓存于 .cache/rag/index.sqlite，知识库文件有增删改时自动按文件增量更新。

用法：
  python tools/kb_rag.py build                      # 全量重建索引
  python tools/kb_rag.py update                     # 按文件增量同步索引
  python tools/kb_rag.py search "banked cloze 词库" --book 新编 --unit 3 --top 5
  python tools/kb_rag.py search "Banked cloze" --book nce_4_rw_3 --unit 3 --word-bank "economics maximize optimal"
  python tools/kb_rag.py search "Language in use" --json --top 3
  python tools/kb_rag.py stats                      # 索引规模（按 系列/书名 精确计数）
  python tools/kb_rag.py eval                       # 内置回归自测（覆盖短答案/中文单元/跨版本/词库等）
"""
import argparse
import json
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KB_DIR = ROOT / "knowledge"
INDEX_DIR = ROOT / ".cache" / "rag"
DB_FILE = INDEX_DIR / "index.sqlite"
SCHEMA_VERSION = "2.1"

MAX_CHARS = 1400
MIN_CHARS = 3        # 修复：原 30 会丢弃 682 个真实短选择题答案（如 "1) A\n2) C\n3) F"）
OVERLAP = 120

CJK = r"\u4e00-\u9fff"
TOKEN_RE = re.compile(rf"[{CJK}]+|[a-z][a-z0-9'\-]*|\d+-\d+|\d+(?:\.\d+)?")
SEC_CODE_RE = re.compile(r"\b(\d+-\d+)\b")
STOP_EN = set("""a an the of to in on at by for with from and or but not no is are was were be been being
this that these those as it its their his her they we you i he she them our your my me do does did
have has had will would can could should may might must than then so such into over under about
more most some any each other also only very there here when where what which who whom how why
all both if else while during before after above below up down out off again further once""".split())
STOP_ZH = set("的了是和等与及或且而之其此那哪吗呢啊吧着过也就都还又才把被让给对向从到于以为所")

# 单元号提取：兼容 Unit N / 第N单元（含中文数字）/ — N <English Title>
UNIT_EN_RE = re.compile(r"\bUnit\s*(\d+)\b", re.I)
UNIT_ZH_RE = re.compile(r"第\s*([一二三四五六七八九十百零两\d]+)\s*单元")
# 仅用于一级标题（如 "# 新编大学英语 视听说教程1（第四版/智慧版）— 1 Good to great"）
UNIT_DASH_H1_RE = re.compile(r"[—–]\s*(\d+)\s+[A-Za-z]")
TEST_HEAD_RE = re.compile(r"^(?:Test|Final\s*Test|期末测试|综合测试)\b", re.I)
WORD_BANK_LINE_RE = re.compile(r"^(?:[>*#\s]*)(?:词库|Word\s*bank|备选词|选词词库)\s*[：:]\s*(.+)$", re.I)
BANKED_SEC_RE = re.compile(r"(?:banked\s*cloze|word\s*bank|words\s*in\s*use|选词填空)", re.I)

# U校园常见课程代码 → (series 子串, book 子串) 别名解析
COURSE_CODE_RULES = [
    (re.compile(r"^nce_4_rw_(\d+)$", re.I), lambda m: ("新编大学英语（第四版）", f"新编大学英语 综合教程{m.group(1)}")),
    (re.compile(r"^nce_4_lsn?_(\d+)$", re.I), lambda m: ("新编大学英语（第四版）", f"新编大学英语 视听说教程{m.group(1)}")),
    (re.compile(r"^nse_4_rw_(\d+)$", re.I), lambda m: ("新视野大学英语（第四版）", f"新视野大学英语 读写教程{m.group(1)}")),
    (re.compile(r"^nse_4_lsn?_(\d+)$", re.I), lambda m: ("新视野大学英语（第四版）", f"新视野大学英语 视听说教程{m.group(1)}")),
    (re.compile(r"^nse_4_ct_(\d+)$", re.I), lambda m: ("新视野大学英语（第四版）", f"新视野大学英语 综合训练{m.group(1)}")),
    (re.compile(r"^nse_3_rw_(\d+)$", re.I), lambda m: ("新视野大学英语（第三版）", f"新视野大学英语 读写教程{m.group(1)}")),
    (re.compile(r"^nse_3_lsn?_(\d+)$", re.I), lambda m: ("新视野大学英语（第三版）", f"新视野大学英语 视听说教程{m.group(1)}")),
    (re.compile(r"^nsc_3_rw_(\d+)$", re.I), lambda m: ("新标准大学英语（第三版）", f"新标准大学英语 综合教程{m.group(1)}")),
    (re.compile(r"^nsc_2_rw_(\d+)$", re.I), lambda m: ("新标准大学英语（第二版）", f"新标准大学英语 综合教程{m.group(1)}")),
    (re.compile(r"^nf_rw_(\d+[ab]?)$", re.I), lambda m: ("新未来大学英语", f"新未来大学英语 综合教程{m.group(1).upper()}")),
    (re.compile(r"^mde_rw_(\d+)$", re.I), lambda m: ("现代大学英语", f"现代大学英语 精读{m.group(1)}")),
    (re.compile(r"^ljddzgdxyyzhjc(\d+)$", re.I), lambda m: ("理解当代中国系列", f"理解当代中国 大学英语综合教程{m.group(1)}")),
]

_CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def cn_to_int(s: str):
    """把中文数字（一..九十九）或阿拉伯数字转成 int，失败返回 None。"""
    s = s.strip()
    if s.isdigit():
        return int(s)
    if not s:
        return None
    if s == "十":
        return 10
    if "十" in s:
        parts = s.split("十", 1)
        tens = _CN_DIGIT.get(parts[0], 1) if parts[0] else 1
        ones = _CN_DIGIT.get(parts[1], 0) if parts[1] else 0
        return tens * 10 + ones
    if len(s) == 1 and s in _CN_DIGIT:
        return _CN_DIGIT[s]
    return None


def extract_unit_num(line: str, allow_dash: bool = False):
    """从标题行提取单元号（Unit N / 第N单元；一级标题另支持 — N Title）。未匹配返回 None。"""
    m = UNIT_EN_RE.search(line)
    if m:
        return int(m.group(1))
    m = UNIT_ZH_RE.search(line)
    if m:
        val = cn_to_int(m.group(1))
        if val is not None:
            return val
    if allow_dash:
        m = UNIT_DASH_H1_RE.search(line)
        if m:
            val = int(m.group(1))
            if 1 <= val <= 20:
                return val
    return None


def resolve_book_alias(book: str, series: str = ""):
    """解析 U校园教材代码别名（如 nce_4_rw_3 → (系列, 书名)）。"""
    b = (book or "").strip()
    s = (series or "").strip()
    if not b:
        return b, s
    for pat, fn in COURSE_CODE_RULES:
        m = pat.match(b)
        if m:
            al_series, al_book = fn(m)
            return al_book, (s or al_series)
    return b, s


# ---------------------------------------------------------------- 分词

def stem_en(w: str) -> str:
    """轻量英文词形归一化（保留词干区分度，不依赖外部词库）。"""
    n = len(w)
    if n <= 3 or not w.isalpha():
        return w
    if n > 5 and w.endswith("ies"):
        return w[:-3] + "y"
    if n > 5 and w.endswith("ing"):
        base = w[:-3]
        if len(base) >= 3 and base[-1] == base[-2] and base[-1] not in "lsz":
            base = base[:-1]
        return base
    if n > 5 and w.endswith("ed") and not w.endswith("eed"):
        base = w[:-2]
        if len(base) >= 3 and base[-1] == base[-2] and base[-1] not in "lsz":
            base = base[:-1]
        return base
    if n > 4 and w.endswith(("ches", "shes", "xes", "zes", "sses")):
        return w[:-2]
    if n > 4 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def tokenize(text: str):
    """文本 → token 列表（中文 bigram + 保留关键单字 + 英文归一化词 + 数字）。"""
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


def tok_str(text: str) -> str:
    return " ".join(tokenize(text))


# ---------------------------------------------------------------- 分块

def _is_meaningful_body(body: str) -> bool:
    """判断小节正文是否有实质内容（保留短选择题答案，过滤纯分隔线/空文本）。"""
    cleaned = re.sub(r"[\s\-_=*~`|>]+", "", body)
    return len(cleaned) >= MIN_CHARS


def split_long(text: str, max_chars: int = MAX_CHARS, overlap: int = OVERLAP):
    """把超长小节按段落切成 ≤max_chars 的子块（相邻块带 overlap 字符重叠）。"""
    text = text.strip()
    if len(text) <= max_chars:
        return [text]
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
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


def _extract_word_bank(text: str, section: str = "") -> str:
    """提取小节中的词库词表（含显式「词库：」行，以及 Banked Cloze / Words in use 的答案词表）。"""
    words = []
    for line in text.splitlines():
        m = WORD_BANK_LINE_RE.match(line.strip())
        if m:
            for w in re.findall(r"[A-Za-z][A-Za-z'\-]{1,}", m.group(1)):
                words.append(w.lower())
    if not words and BANKED_SEC_RE.search(section or ""):
        for line in text.splitlines():
            m = re.match(r"^\s*\d+\s*[.)、]\s*([A-Za-z][A-Za-z'\-\s]{1,30})$", line.strip())
            if m:
                for w in re.findall(r"[A-Za-z][A-Za-z'\-]{1,}", m.group(1)):
                    words.append(w.lower())
    return " ".join(dict.fromkeys(words))


def parse_book(path: Path, rel_path: str, series: str, book: str):
    """解析一本书的 Markdown，保留 # / ## / ### 层级、单元号与单元主题，产出结构化块列表。"""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    chunks = []
    unit = None
    unit_title = ""
    section = ""
    subsection = ""
    buf = []

    def flush():
        nonlocal buf
        body = "\n".join(buf).strip()
        buf = []
        # 书头引用块（来源/已转录单元等）不进索引，避免污染检索
        if not section and not subsection and body.startswith(">"):
            return
        if not body or not _is_meaningful_body(body):
            return
        header_parts = [p for p in (section, subsection) if p]
        header = " · ".join(header_parts)
        word_bank = _extract_word_bank(body, header)
        sub_max = max(400, MAX_CHARS - len(header) - 4)
        for piece in split_long(body, max_chars=sub_max, overlap=OVERLAP):
            full_text = f"{header}\n{piece}" if header else piece
            chunks.append({
                "rel_path": rel_path,
                "series": series,
                "book": book,
                "unit": unit,
                "unit_title": unit_title,
                "section": section,
                "subsection": subsection,
                "word_bank": word_bank,
                "text": full_text,
                "chars": len(full_text),
            })

    for line in lines:
        if line.startswith("# ") and not line.startswith("## "):
            flush()
            title = line[2:].strip()
            u = extract_unit_num(title, allow_dash=True)
            if u is not None:
                unit = u
                unit_title = title
                section = ""
                subsection = ""
            elif TEST_HEAD_RE.match(title):
                # 书末独立 Test（如 综合训练1 的 # Test）
                unit = 0
                unit_title = title
                section = title
                subsection = ""
            else:
                # 关键修复：OCR 杂散一级标题（如 "# / no. number"、"# 2021)."）绝不清零当前 unit！
                if unit is not None and len(title) > 2:
                    buf.append(title)
        elif line.startswith("## ") and not line.startswith("### "):
            flush()
            section = line[3:].strip()
            subsection = ""
            u = extract_unit_num(section, allow_dash=False)
            if u is not None:
                unit = u
        elif line.startswith("### "):
            # 保留 ### 子小节边界，避免长小节内不同题型混在同一块
            flush()
            subsection = line.lstrip("#").strip()
        else:
            buf.append(line)
    flush()
    return chunks


# ---------------------------------------------------------------- SQLite FTS5 索引

def _init_db(conn: sqlite3.Connection):
    conn.executescript("""
        PRAGMA journal_mode = WAL;
        PRAGMA synchronous = NORMAL;
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS files (
            rel_path TEXT PRIMARY KEY,
            mtime_ns INTEGER NOT NULL,
            size INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rel_path TEXT NOT NULL,
            series TEXT NOT NULL,
            book TEXT NOT NULL,
            unit INTEGER,
            unit_title TEXT NOT NULL DEFAULT '',
            section TEXT NOT NULL,
            subsection TEXT NOT NULL,
            word_bank TEXT NOT NULL,
            text TEXT NOT NULL,
            chars INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_chunks_rel ON chunks(rel_path);
        CREATE INDEX IF NOT EXISTS idx_chunks_book_unit ON chunks(series, book, unit);
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
            book_tok,
            series_tok,
            unit_tok,
            section_tok,
            wordbank_tok,
            body_tok,
            content='',
            tokenize='unicode61'
        );
    """)


def snapshot_kb(kb_dir: Path = KB_DIR):
    out = {}
    for p in sorted(kb_dir.rglob("*.md")):
        if p.name == "INDEX.md" or p.name.startswith("."):
            continue
        st = p.stat()
        out[str(p.relative_to(kb_dir))] = (st.st_mtime_ns, st.st_size)
    return out


def _delete_file_chunks(conn: sqlite3.Connection, rel_path: str):
    rows = conn.execute(
        "SELECT id, book, series, unit, unit_title, section, subsection, word_bank, text FROM chunks WHERE rel_path = ?",
        (rel_path,),
    ).fetchall()
    for cid, book, series, unit, unit_title, section, subsection, word_bank, text in rows:
        u_tok = f"unit{unit} u{unit} {unit} {tok_str(unit_title)}".strip() if unit is not None else tok_str(unit_title)
        sec_full = f"{section} {subsection}".strip()
        conn.execute(
            "INSERT INTO chunks_fts(chunks_fts, rowid, book_tok, series_tok, unit_tok, section_tok, wordbank_tok, body_tok) "
            "VALUES('delete', ?, ?, ?, ?, ?, ?, ?)",
            (cid, tok_str(book), tok_str(series), u_tok, tok_str(sec_full), tok_str(word_bank), tok_str(text)),
        )
    conn.execute("DELETE FROM chunks WHERE rel_path = ?", (rel_path,))
    conn.execute("DELETE FROM files WHERE rel_path = ?", (rel_path,))


def _insert_file_chunks(conn: sqlite3.Connection, kb_dir: Path, rel_path: str, mtime_ns: int, size: int):
    path = kb_dir / rel_path
    series = path.parent.name if path.parent != kb_dir else ""
    book = path.stem
    chunks = parse_book(path, rel_path, series, book)
    cur = conn.cursor()
    for ch in chunks:
        cur.execute(
            "INSERT INTO chunks(rel_path, series, book, unit, unit_title, section, subsection, word_bank, text, chars) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ch["rel_path"], ch["series"], ch["book"], ch["unit"], ch["unit_title"], ch["section"],
             ch["subsection"], ch["word_bank"], ch["text"], ch["chars"]),
        )
        cid = cur.lastrowid
        u_tok = f"unit{ch['unit']} u{ch['unit']} {ch['unit']} {tok_str(ch['unit_title'])}".strip() if ch["unit"] is not None else tok_str(ch["unit_title"])
        sec_full = f"{ch['section']} {ch['subsection']}".strip()
        cur.execute(
            "INSERT INTO chunks_fts(rowid, book_tok, series_tok, unit_tok, section_tok, wordbank_tok, body_tok) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (cid, tok_str(ch["book"]), tok_str(ch["series"]), u_tok,
             tok_str(sec_full), tok_str(ch["word_bank"]), tok_str(ch["text"])),
        )
    cur.execute(
        "INSERT OR REPLACE INTO files(rel_path, mtime_ns, size) VALUES (?, ?, ?)",
        (rel_path, mtime_ns, size),
    )
    return len(chunks)


def build_index(kb_dir: Path = KB_DIR, index_dir: Path = INDEX_DIR, verbose: bool = True, incremental: bool = False):
    t0 = time.time()
    index_dir.mkdir(parents=True, exist_ok=True)
    db_path = index_dir / DB_FILE.name

    if not incremental and db_path.exists():
        for p in (db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")):
            if p.exists():
                p.unlink()

    conn = sqlite3.connect(str(db_path))
    _init_db(conn)

    if incremental:
        ver_row = conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()
        if not ver_row or ver_row[0] != SCHEMA_VERSION:
            conn.close()
            return build_index(kb_dir, index_dir, verbose=verbose, incremental=False)

    current = snapshot_kb(kb_dir)
    existing = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT rel_path, mtime_ns, size FROM files").fetchall()}

    removed = [rp for rp in existing if rp not in current]
    changed = [rp for rp, meta in current.items() if existing.get(rp) != meta]

    if removed or changed or not existing:
        with conn:
            for rp in removed:
                _delete_file_chunks(conn, rp)
            for rp in changed:
                if rp in existing:
                    _delete_file_chunks(conn, rp)
                mtime_ns, size = current[rp]
                _insert_file_chunks(conn, kb_dir, rp, mtime_ns, size)
            built_at = datetime.now().isoformat(timespec="seconds")
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('version', ?)", (SCHEMA_VERSION,))
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('built_at', ?)", (built_at,))
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('kb_dir', ?)", (str(kb_dir.resolve()),))

    n_chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    n_books = conn.execute("SELECT COUNT(DISTINCT series || '/' || book) FROM chunks").fetchone()[0]
    avg_chars = conn.execute("SELECT COALESCE(AVG(chars), 0) FROM chunks").fetchone()[0]
    conn.close()

    if verbose:
        mode = "增量更新" if incremental else "全量重建"
        print(f"[rag] {mode}完成：{n_chunks} 块 · {n_books} 本书 · 均长 {avg_chars:.0f} 字 · "
              f"变更 {len(changed)} / 删除 {len(removed)} 文件 · {time.time() - t0:.2f}s → {db_path}")
    return db_path


def open_db(index_dir: Path = INDEX_DIR, auto_build: bool = True, kb_dir: Path = KB_DIR) -> sqlite3.Connection:
    db_path = index_dir / DB_FILE.name
    need_sync = False
    if not db_path.exists():
        need_sync = True
    else:
        conn = sqlite3.connect(str(db_path))
        try:
            ver_row = conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()
            if not ver_row or ver_row[0] != SCHEMA_VERSION:
                need_sync = True
            else:
                existing = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT rel_path, mtime_ns, size FROM files").fetchall()}
                if existing != snapshot_kb(kb_dir):
                    need_sync = True
        except sqlite3.OperationalError:
            need_sync = True
        if need_sync:
            conn.close()
        else:
            return conn

    if not auto_build:
        raise SystemExit("索引不存在或已过期，请先运行：python tools/kb_rag.py build")
    print("[rag] 索引缺失/过期，自动增量同步…", file=sys.stderr)
    build_index(kb_dir, index_dir, verbose=False, incremental=db_path.exists())
    return sqlite3.connect(str(db_path))


# ---------------------------------------------------------------- 检索（BM25F + 精准重排）

def _build_fts_query(tokens):
    """构造安全的 FTS5 OR 查询表达式（避免连字符/引号触发 FTS 语法错误）。"""
    uniq = list(dict.fromkeys(tokens))[:32]
    if not uniq:
        return ""
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in uniq)


def search(conn: sqlite3.Connection, query: str, top: int = 5, book: str = "",
           series: str = "", unit=None, word_bank: str = ""):
    book_resolved, series_resolved = resolve_book_alias(book, series)

    # 若未显式传 --unit，尝试从 query 里识别单元提示（用于打分加权，不做硬过滤以免漏检）
    unit_hint = unit if unit is not None else extract_unit_num(query)

    q_toks = tokenize(query)
    wb_toks = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z'\-]{1,}", word_bank or "")]
    all_toks = list(q_toks)
    if unit_hint is not None:
        all_toks.extend([f"unit{unit_hint}", f"u{unit_hint}"])
    all_toks.extend(stem_en(w) for w in wb_toks)

    fts_q = _build_fts_query(all_toks)
    if not fts_q:
        return []

    where = ["chunks_fts MATCH ?"]
    params = [fts_q]
    if book_resolved:
        where.append("(lower(c.book) LIKE ? OR lower(c.series) LIKE ?)")
        pat = f"%{book_resolved.lower()}%"
        params.extend([pat, pat])
    if series_resolved:
        where.append("lower(c.series) LIKE ?")
        params.append(f"%{series_resolved.lower()}%")
    if unit is not None:
        where.append("c.unit = ?")
        params.append(int(unit))

    # BM25F 列权重：book=3.0, series=1.5, unit=2.5, section=4.0, wordbank=5.0, body=1.0
    cand_limit = max(60, top * 12)
    sql = f"""
        SELECT c.id, c.rel_path, c.series, c.book, c.unit, c.section, c.subsection,
               c.word_bank, c.text, c.chars,
               -bm25(chunks_fts, 3.0, 1.5, 2.5, 4.0, 5.0, 1.0) AS raw_score
        FROM chunks_fts
        JOIN chunks c ON c.id = chunks_fts.rowid
        WHERE {' AND '.join(where)}
        ORDER BY bm25(chunks_fts, 3.0, 1.5, 2.5, 4.0, 5.0, 1.0)
        LIMIT ?
    """
    params.append(cand_limit)
    rows = conn.execute(sql, params).fetchall()

    q_lower = re.sub(r"\s+", " ", query.strip().lower())
    q_sec_codes = set(SEC_CODE_RE.findall(query))
    q_tok_set = set(q_toks)
    wb_set = set(wb_toks)
    if not wb_set:
        # 查询本身如果包含大量英文词（如直接贴词库），也做词库重合检查
        en_in_q = {w.lower() for w in re.findall(r"[A-Za-z]{3,}", query) if w.lower() not in STOP_EN}
        if len(en_in_q) >= 4:
            wb_set = en_in_q

    reranked = []
    for cid, rel_path, ser, bk, u, sec, subsec, ch_wb, text, chars, raw_score in rows:
        score = float(raw_score)
        sec_full = f"{sec} · {subsec}".strip(" ·") if subsec else sec
        sec_low = sec_full.lower()

        # 1) 小节编号（如 2-14 / 3-6）与小节名精确匹配加分，编号冲突则降权
        if q_sec_codes:
            doc_sec_codes = set(SEC_CODE_RE.findall(sec_full))
            if doc_sec_codes:
                if q_sec_codes & doc_sec_codes:
                    score += 7.0
                else:
                    score -= 5.0
        if len(q_lower) >= 4 and q_lower in sec_low:
            score += 4.5
        elif sec_low and len(sec_low) >= 4 and sec_low in q_lower:
            score += 4.5

        # 2) Query token 覆盖度加分（避免只命中单个高频词的块排到前面）
        if q_tok_set:
            doc_toks = set(tokenize(f"{bk} {ser} {sec_full}\n{text[:600]}"))
            cov = len(q_tok_set & doc_toks) / len(q_tok_set)
            score += cov * 3.0

        # 3) Unit 提示匹配加分（解决 "Unit 3 Reading 1" 误返回 Unit 1）
        if unit is None and unit_hint is not None and u == unit_hint:
            score += 3.5

        # 4) Banked Cloze 词库集合重合度强加分
        wb_overlap = 0.0
        if wb_set and ch_wb:
            ch_wb_set = set(ch_wb.split())
            if ch_wb_set:
                inter = len(wb_set & ch_wb_set)
                wb_overlap = inter / max(1, min(len(wb_set), len(ch_wb_set)))
                score += wb_overlap * 8.0

        reranked.append({
            "score": round(score, 3),
            "book": bk,
            "series": ser,
            "rel_path": rel_path,
            "unit": u,
            "section": sec_full,
            "chars": chars,
            "word_bank_overlap": round(wb_overlap, 3) if wb_overlap else 0.0,
            "text": text,
        })

    reranked.sort(key=lambda r: -r["score"])
    return reranked[:top]


# ---------------------------------------------------------------- 回归自测（12 条全场景）

EVAL_CASES = [
    # (说明, 查询, 参数, 校验函数)
    ("新编3 U3 Banked cloze", "banked cloze 词库", {"book": "新编大学英语 综合教程3", "unit": 3},
     lambda rs: any("综合教程3" in r["book"] and r["unit"] == 3 and "Banked cloze" in r["section"] for r in rs)),
    ("新标准三版1 Unit overview", "Unit overview", {"book": "新标准大学英语 综合教程1"},
     lambda rs: any("新标准大学英语 综合教程1" in r["book"] for r in rs)),
    ("新视野四版读写1 Banked cloze", "Reading 1 Banked cloze", {"book": "新视野大学英语 读写教程1"},
     lambda rs: any("读写教程1" in r["book"] for r in rs)),
    ("新编1 U1 Language in use", "Language in use", {"book": "新编大学英语 综合教程1", "unit": 1},
     lambda rs: any("综合教程1" in r["book"] and r["unit"] == 1 for r in rs)),
    ("现代大学英语精读1 Translation", "Translation of the Text", {"book": "现代大学英语 精读1"},
     lambda rs: any("精读1" in r["book"] for r in rs)),
    ("短选择题答案召回（原 MIN_CHARS=30 丢失）", "Section 1 Episode 1 Viewing Comprehension-2",
     {"book": "新未来大学英语 综合教程1", "unit": 1},
     lambda rs: any("1) A" in r["text"] and "Comprehension-2" in r["section"] for r in rs)),
    ("中文数字单元号（原 unit=None）", "汉英翻译",
     {"book": "理解当代中国 汉英翻译教程", "unit": 3},
     lambda rs: any(r["unit"] == 3 and "汉英翻译" in r["book"] for r in rs)),
    ("破折号单元号（原 unit=None）", "Good to great",
     {"book": "新编大学英语 视听说教程1", "unit": 1},
     lambda rs: any(r["unit"] == 1 and "视听说教程1" in r["book"] for r in rs)),
    ("OCR 杂散一级标题不清空 unit（新视野四版视听说1 U6）", "Wild and wonderful",
     {"series": "新视野大学英语（第四版）", "book": "视听说教程1", "unit": 6},
     lambda rs: any(r["unit"] == 6 and "第四版" in r["series"] for r in rs)),
    ("跨版本精准区分（第三版 vs 第四版视听说1）", "Listening to the world",
     {"series": "新视野大学英语（第三版）", "book": "视听说教程1"},
     lambda rs: bool(rs) and all("第三版" in r["series"] for r in rs)),
    ("课程代码别名映射（nce_4_rw_3）", "Banked cloze",
     {"book": "nce_4_rw_3", "unit": 3, "word_bank": "economics maximize optimal outcomes classical"},
     lambda rs: bool(rs) and "综合教程3" in rs[0]["book"] and rs[0]["unit"] == 3 and rs[0]["word_bank_overlap"] >= 0.5),
    ("无 --unit 时自动感知查询中的 Unit 3", "Unit 3 Banked cloze",
     {"book": "新编大学英语 综合教程3"},
     lambda rs: bool(rs) and rs[0]["unit"] == 3),
    ("新编四版视听说2 U1 检索（WorkBuddy 新入库）", "Mind the gap Warming up",
     {"book": "nce_4_ls_2", "unit": 1},
     lambda rs: bool(rs) and "视听说教程2" in rs[0]["book"] and rs[0]["unit"] == 1),
    ("新编四版视听说3 U1 Viewing 校订答案（1. C）", "Viewing and understanding Mid-career",
     {"book": "nce_4_ls_3", "unit": 1},
     lambda rs: any("视听说教程3" in r["book"] and r["unit"] == 1 and "1. C" in r["text"] for r in rs)),
    ("新视野四版读写1 U5 补全检索", "Friendship across border Banked cloze",
     {"book": "nse_4_rw_1", "unit": 5},
     lambda rs: any("读写教程1" in r["book"] and r["unit"] == 5 for r in rs)),
]


def cmd_eval(args):
    conn = open_db()
    ok = 0
    t0 = time.time()
    for label, q, params, check in EVAL_CASES:
        t1 = time.time()
        res = search(conn, q, top=3, **params)
        ms = (time.time() - t1) * 1000
        hit = bool(check(res))
        ok += hit
        top1 = (f"{res[0]['series']}/{res[0]['book']} U{res[0]['unit']} "
                f"§{res[0]['section'][:26]} ({res[0]['score']}, {ms:.1f}ms)") if res else "-"
        print(f"  {'✅' if hit else '❌'} [{label}] → {top1}")
    total_ms = (time.time() - t0) * 1000
    print(f"[eval] {ok}/{len(EVAL_CASES)} 全部回归用例通过（总查询耗时 {total_ms:.1f}ms）")
    conn.close()
    if ok != len(EVAL_CASES):
        sys.exit(1)


def main():
    ap = argparse.ArgumentParser(description="知识库 RAG 检索 v2（SQLite FTS5 BM25F）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cname in ("build", "update"):
        p = sub.add_parser(cname)
        p.add_argument("--knowledge", default=str(KB_DIR))
        p.add_argument("--out", default=str(INDEX_DIR))
    p = sub.add_parser("search")
    p.add_argument("query")
    p.add_argument("--book", default="", help="书名/系列名/课程代码（如 nce_4_rw_3、综合教程3）")
    p.add_argument("--series", default="", help="系列目录名过滤（区分第三版/第四版）")
    p.add_argument("--unit", type=int, default=None, help="只检索指定 Unit")
    p.add_argument("--word-bank", default="", help="Banked Cloze 词库词表（空格/斜杠分隔，用于精准加权）")
    p.add_argument("--top", type=int, default=5)
    p.add_argument("--json", action="store_true", help="输出 JSON（给脚本/MCP 用）")
    p.add_argument("--full", action="store_true", help="文本不截断")
    p.add_argument("--max-chars", type=int, default=1600)
    sub.add_parser("stats")
    sub.add_parser("eval")
    args = ap.parse_args()

    if args.cmd in ("build", "update"):
        build_index(Path(args.knowledge), Path(args.out), incremental=(args.cmd == "update"))
    elif args.cmd == "stats":
        conn = open_db()
        n_chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        n_books = conn.execute("SELECT COUNT(DISTINCT series || '/' || book) FROM chunks").fetchone()[0]
        n_none = conn.execute("SELECT COUNT(*) FROM chunks WHERE unit IS NULL").fetchone()[0]
        n_wb = conn.execute("SELECT COUNT(*) FROM chunks WHERE word_bank != ''").fetchone()[0]
        avg_chars = conn.execute("SELECT COALESCE(AVG(chars), 0) FROM chunks").fetchone()[0]
        built_at = (conn.execute("SELECT value FROM meta WHERE key='built_at'").fetchone() or ("?",))[0]
        size_mb = (INDEX_DIR / DB_FILE.name).stat().st_size / (1024 * 1024)
        print(f"块数 {n_chunks} · 覆盖 {n_books} 本书 · 均长 {avg_chars:.0f} 字 · "
              f"含词库块 {n_wb} · unit=None {n_none} · 索引 {size_mb:.1f}MB · 构建于 {built_at}")
        conn.close()
    elif args.cmd == "eval":
        cmd_eval(args)
    else:
        conn = open_db()
        t0 = time.time()
        res = search(conn, args.query, args.top, args.book, args.series, args.unit, args.word_bank)
        elapsed_ms = round((time.time() - t0) * 1000, 1)
        conn.close()
        if args.json:
            for r in res:
                if not args.full and len(r["text"]) > args.max_chars:
                    r["text"] = r["text"][:args.max_chars] + "…"
            print(json.dumps({"query": args.query, "elapsed_ms": elapsed_ms, "total": len(res), "results": res},
                             ensure_ascii=False, indent=1))
        else:
            if not res:
                print("（无命中：可换关键词、去掉 --book/--unit 过滤，或退回 grep 精确检索）")
            for i, r in enumerate(res, 1):
                u = f"Unit {r['unit']}" if r["unit"] else ("Test" if r["unit"] == 0 else "—")
                text = r["text"] if args.full or len(r["text"]) <= args.max_chars else r["text"][:args.max_chars] + "…"
                wb_tag = f" · 词库重合 {int(r['word_bank_overlap']*100)}%" if r["word_bank_overlap"] else ""
                print(f"\n[{i}] score={r['score']} · {r['series']} / {r['book']} · {u} · {r['section']}{wb_tag}\n{text}")


if __name__ == "__main__":
    main()
