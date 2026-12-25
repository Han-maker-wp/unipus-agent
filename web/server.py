#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unipus Studio Web Console & Task Queue Server.

轻量零额外 Python 依赖（纯 Python 3.11 标准库 + SQLite），专为低内存 ARM64 Linux
（如 vivo X20A 4GB RAM 口袋服务器）与常规云主机设计：
  - 静态前端托管（Google Material 3 风格控制台）
  - 本地 58 本教材 RAG 毫秒级秒查与教材目录接口
  - 串行任务队列（MAX_CONCURRENCY=1，防止多开 Chromium OOM）
  - 凭据仅存于内存并在登录完成后立刻擦除，绝不落盘明文密码
  - 实时 SSE 日志与审核单流（/api/jobs/<id>/stream）
  - 额度体系、卡密兑换与充值渠道抽象（预留支付宝/微信/易支付签名回调）
"""
import argparse
import hashlib
import hmac
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = Path(__file__).resolve().parent
STATIC_DIR = WEB_DIR / "static"
DATA_DIR = WEB_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
APP_DB_PATH = DATA_DIR / "app.sqlite"

sys.path.insert(0, str(ROOT / "tools"))
import kb_rag  # noqa: E402
import auto_solve  # noqa: E402

HOST = os.environ.get("UNIPUS_WEB_HOST", "127.0.0.1")
PORT = int(os.environ.get("UNIPUS_WEB_PORT", "8795"))
FREE_TRIAL_CREDITS = int(os.environ.get("UNIPUS_FREE_CREDITS", "3"))
ADMIN_SECRET = os.environ.get("UNIPUS_ADMIN_SECRET", "vivo2026-admin")
PAY_SECRET = os.environ.get("UNIPUS_PAY_SECRET", "change-me-pay-secret")
HEADLESS_MODE = os.environ.get("UNIPUS_HEADLESS", "1")
CHROME_PATH = os.environ.get("UNIPUS_CHROME_PATH", "")

PLANS = [
    {
        "id": "unit_1",
        "name": "按单元计费",
        "credits": 1,
        "amount_fen": 20,
        "price_label": "¥0.20",
        "unit_price": "¥0.20 / 单元",
        "desc": "用几个单元买几个，随用随充不浪费",
        "allow_qty": True,
    },
    {
        "id": "book_1",
        "name": "整本教材包",
        "credits": 8,
        "amount_fen": 99,
        "price_label": "¥0.99",
        "unit_price": "含 8 单元 · 约 ¥0.12 / 单元",
        "desc": "覆盖整本教材全部 6–8 个必修单元，一步到位",
        "recommended": True,
        "allow_qty": False,
    },
]

PAYMENT_CHANNELS = [
    {"id": "card_key", "name": "卡密兑换", "ready": True, "note": "已启用，输入卡密即时到账"},
    {"id": "alipay", "name": "支付宝当面付", "ready": False, "note": "已预留标准订单与异步回调接口，填入商户私钥即启用"},
    {"id": "wechat", "name": "微信 Native 支付", "ready": False, "note": "已预留标准订单与异步回调接口，填入商户号即启用"},
    {"id": "epay", "name": "聚合易支付", "ready": False, "note": "已预留 PID/KEY 签名对接位"},
]

# 仅内存保存待执行任务的凭据，登录完成或任务结束立刻擦除，绝不写盘
_CREDS_LOCK = threading.Lock()
_JOB_CREDS: dict[str, tuple[str, str]] = {}
_CANCEL_FLAGS: set[str] = set()
_SSE_LOCK = threading.Lock()
_SSE_SUBS: dict[str, list[queue.Queue]] = {}
_WORKER_WAKE = threading.Event()
_PROBE_LOCK = threading.Lock()
_ACTIVE_JOB_ID: str | None = None


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def hash_account(account: str) -> str:
    return hashlib.sha256(f"unipus-acct:{account.strip().lower()}".encode("utf-8")).hexdigest()[:32]


def mask_account(account: str) -> str:
    s = account.strip()
    if len(s) >= 7:
        return s[:3] + "****" + s[-4:]
    if len(s) >= 3:
        return s[0] + "***" + s[-1]
    return "***"


def open_app_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(APP_DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_app_db():
    conn = open_app_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            account_hash TEXT PRIMARY KEY,
            display_account TEXT NOT NULL,
            credits INTEGER NOT NULL DEFAULT 3,
            total_runs INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS redeem_codes (
            code TEXT PRIMARY KEY,
            credits INTEGER NOT NULL,
            plan_name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'unused',
            used_by TEXT,
            used_at TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS orders (
            order_no TEXT PRIMARY KEY,
            account_hash TEXT NOT NULL,
            display_account TEXT NOT NULL,
            plan_id TEXT NOT NULL,
            plan_name TEXT NOT NULL,
            amount_fen INTEGER NOT NULL,
            credits INTEGER NOT NULL,
            channel TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            pay_url TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            paid_at TEXT
        );
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            account_hash TEXT NOT NULL,
            display_account TEXT NOT NULL,
            course_name TEXT NOT NULL DEFAULT '',
            book_query TEXT NOT NULL DEFAULT '',
            unit_spec TEXT NOT NULL DEFAULT '1',
            mode TEXT NOT NULL DEFAULT 'auto_submit',
            stay_min REAL NOT NULL DEFAULT 0.0,
            unit_stay_min REAL NOT NULL DEFAULT 10.0,
            required_only INTEGER NOT NULL DEFAULT 1,
            include_done INTEGER NOT NULL DEFAULT 0,
            task_limit INTEGER NOT NULL DEFAULT 0,
            credit_cost INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'queued',
            progress_done INTEGER NOT NULL DEFAULT 0,
            progress_total INTEGER NOT NULL DEFAULT 0,
            current_step TEXT NOT NULL DEFAULT '排队等待执行',
            summary_json TEXT NOT NULL DEFAULT '{}',
            error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT
        );
        CREATE TABLE IF NOT EXISTS job_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            ts TEXT NOT NULL,
            level TEXT NOT NULL DEFAULT 'info',
            message TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_job_logs_jid ON job_logs(job_id, id);
        CREATE INDEX IF NOT EXISTS idx_jobs_acct ON jobs(account_hash, created_at DESC);
    """)
    # 兼容旧库平滑迁移新列
    existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    if "unit_stay_min" not in existing_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN unit_stay_min REAL NOT NULL DEFAULT 10.0")
    if "required_only" not in existing_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN required_only INTEGER NOT NULL DEFAULT 1")
    # 重启恢复：把上次异常中断的 running 任务标记为 failed 并退回额度
    stale = conn.execute("SELECT id, account_hash, credit_cost FROM jobs WHERE status='running'").fetchall()
    for row in stale:
        conn.execute(
            "UPDATE jobs SET status='failed', error='服务重启导致任务中断，额度已自动退回', finished_at=? WHERE id=?",
            (now_iso(), row["id"]),
        )
        conn.execute(
            "UPDATE users SET credits = credits + ?, updated_at=? WHERE account_hash=?",
            (row["credit_cost"], now_iso(), row["account_hash"]),
        )
    # 首次初始化写入 1 个演示体验卡密，方便站长立即验测兑换流程
    cnt = conn.execute("SELECT COUNT(*) FROM redeem_codes").fetchone()[0]
    if cnt == 0:
        conn.execute(
            "INSERT INTO redeem_codes (code, credits, plan_name, status, created_at) VALUES (?, ?, ?, 'unused', ?)",
            ("VIVO-DEMO-2026", 5, "站长测试体验卡（5 单元）", now_iso()),
        )
    conn.commit()
    conn.close()


def ensure_user(conn: sqlite3.Connection, account: str) -> dict:
    ah = hash_account(account)
    disp = mask_account(account)
    row = conn.execute("SELECT * FROM users WHERE account_hash=?", (ah,)).fetchone()
    if row:
        return dict(row)
    ts = now_iso()
    conn.execute(
        "INSERT INTO users (account_hash, display_account, credits, total_runs, created_at, updated_at) VALUES (?, ?, ?, 0, ?, ?)",
        (ah, disp, FREE_TRIAL_CREDITS, ts, ts),
    )
    conn.commit()
    return {
        "account_hash": ah,
        "display_account": disp,
        "credits": FREE_TRIAL_CREDITS,
        "total_runs": 0,
        "created_at": ts,
        "updated_at": ts,
    }


def append_log(job_id: str, message: str, level: str = "info"):
    ts = datetime.now().strftime("%H:%M:%S")
    conn = open_app_db()
    conn.execute(
        "INSERT INTO job_logs (job_id, ts, level, message) VALUES (?, ?, ?, ?)",
        (job_id, ts, level, message),
    )
    conn.commit()
    conn.close()
    payload = {"type": "log", "ts": ts, "level": level, "message": message}
    _broadcast_sse(job_id, payload)


def update_job_fields(job_id: str, **fields):
    if not fields:
        return
    conn = open_app_db()
    cols = ", ".join(f"{k}=?" for k in fields)
    vals = list(fields.values()) + [job_id]
    conn.execute(f"UPDATE jobs SET {cols} WHERE id=?", vals)
    conn.commit()
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    conn.close()
    if row:
        _broadcast_sse(job_id, {"type": "status", "job": _serialize_job(row)})


def _broadcast_sse(job_id: str, event: dict):
    with _SSE_LOCK:
        subs = list(_SSE_SUBS.get(job_id, []))
    for q in subs:
        try:
            q.put_nowait(event)
        except Exception:
            pass


def _serialize_job(row) -> dict:
    d = dict(row)
    try:
        d["summary"] = json.loads(d.pop("summary_json") or "{}")
    except Exception:
        d["summary"] = {}
    return d


def parse_units(spec: str) -> list[int]:
    spec = (spec or "1").strip()
    units = []
    for part in re.split(r"[,，\s]+", spec):
        if not part:
            continue
        m = re.match(r"^(\d+)-(\d+)$", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a <= b:
                units.extend(range(a, min(b, a + 15) + 1))
        elif part.isdigit():
            units.append(int(part))
    dedup = []
    for u in units:
        if 1 <= u <= 20 and u not in dedup:
            dedup.append(u)
    return dedup or [1]


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_ephemeral_driver(tag: str):
    """启动一个独立临时 profile + 独立端口的无头 mcp/serve.mjs 浏览器驱动。"""
    port = pick_free_port()
    prof = tempfile.mkdtemp(prefix=f"unipus-{tag}-")
    env = os.environ.copy()
    env["UNIPUS_PORT"] = str(port)
    env["UNIPUS_PROFILE_DIR"] = prof
    env["UNIPUS_HEADLESS"] = HEADLESS_MODE
    if CHROME_PATH:
        env["UNIPUS_CHROME_PATH"] = CHROME_PATH
    # 避免走宿主机 HTTP 代理连 U校园国内站点（除非用户显式强制）
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        env.pop(k, None)

    proc = subprocess.Popen(
        ["node", str(ROOT / "mcp" / "serve.mjs")],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    drive = auto_solve.DriveClient(f"http://127.0.0.1:{port}")
    for _ in range(30):
        if proc.poll() is not None:
            err = (proc.stderr.read() if proc.stderr else "")[:400]
            shutil.rmtree(prof, ignore_errors=True)
            raise RuntimeError(f"浏览器驱动启动失败：{err}")
        if drive.ping():
            return proc, drive, prof
        time.sleep(0.4)
    proc.terminate()
    shutil.rmtree(prof, ignore_errors=True)
    raise RuntimeError("浏览器驱动端口就绪超时（12s）")


def stop_ephemeral_driver(proc, drive, prof):
    try:
        drive.call("quit", timeout=5)
    except Exception:
        pass
    try:
        proc.wait(timeout=4)
    except Exception:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    shutil.rmtree(prof, ignore_errors=True)


def _flatten_courses_data(raw_courses) -> list[dict]:
    """兼容 list_courses.js 返回的 {courses: [{course, books: [...], progress: [...]}]} 结构，展开为可点击教材条目。"""
    items = raw_courses.get("courses") or raw_courses.get("list") or [] if isinstance(raw_courses, dict) else (raw_courses or [])
    out = []
    seen = set()
    for c in items:
        if not isinstance(c, dict):
            continue
        blob = json.dumps(c, ensure_ascii=False)
        expired = bool(re.search(r"已过期", blob))
        course_label = (c.get("course") or c.get("title") or c.get("name") or c.get("courseName") or "").strip()
        books = c.get("books") or []
        if isinstance(books, list) and books:
            for b in books:
                bt = str(b or "").strip()
                if not bt or re.match(r"^(?:课程名称|班级名称|记分周期|主讲教师)", bt):
                    continue
                if bt in seen:
                    continue
                seen.add(bt)
                out.append({
                    "title": bt,
                    "course": course_label,
                    "expired": expired or ("已过期" in bt),
                    "suggested_book": match_kb_book_for_course(bt),
                })
        elif course_label and course_label not in seen:
            seen.add(course_label)
            out.append({
                "title": course_label,
                "course": course_label,
                "expired": expired,
                "suggested_book": match_kb_book_for_course(course_label),
            })
    return out


def match_kb_book_for_course(course_title: str, url: str = "") -> str:
    """根据课程标题或 URL 自动匹配最贴近的本地 RAG 教材名。"""
    if url:
        code, _ = auto_solve.infer_book_and_unit_from_url(url)
        if code:
            return code
    title = (course_title or "").strip()
    if not title:
        return ""
    conn = kb_rag.open_db()
    rows = conn.execute("SELECT DISTINCT book, series FROM chunks").fetchall()
    conn.close()
    norm = lambda s: re.sub(r"[\s（）()·\-_《》]+", "", s).lower()
    want = norm(title)
    best_book, best_score = "", 0.0
    for b, ser in rows:
        nb = norm(b)
        if nb in want or want in nb:
            score = len(nb) / max(1, len(want)) + 1.0
        else:
            b_toks = set(kb_rag.tokenize(b + " " + ser))
            w_toks = set(kb_rag.tokenize(title))
            score = len(b_toks & w_toks) / max(1, len(b_toks))
        if score > best_score:
            best_score = score
            best_book = b
    return best_book if best_score >= 0.45 else title


def run_job_execution(job_id: str):
    global _ACTIVE_JOB_ID
    _ACTIVE_JOB_ID = job_id

    conn = open_app_db()
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    conn.close()
    if not row:
        _ACTIVE_JOB_ID = None
        return
    job = dict(row)

    with _CREDS_LOCK:
        creds = _JOB_CREDS.pop(job_id, None)
    if not creds:
        update_job_fields(job_id, status="failed", error="内存凭据已失效（请重新提交任务）", finished_at=now_iso())
        _ACTIVE_JOB_ID = None
        return

    username, password = creds
    units = parse_units(job["unit_spec"])
    mode = job["mode"]  # preview | auto_submit | fill
    do_fill = mode in ("fill", "auto_submit")
    auto_submit = mode == "auto_submit"
    stay_min = max(0.0, min(10.0, float(job["stay_min"] or 0.0)))
    unit_stay_min = max(0.0, min(60.0, float(job.get("unit_stay_min") if job.get("unit_stay_min") is not None else 10.0)))
    required_only = bool(job.get("required_only", 1))
    include_done = bool(job["include_done"])
    task_limit = int(job["task_limit"] or 0)

    update_job_fields(
        job_id,
        status="running",
        started_at=now_iso(),
        current_step="正在拉起独立无头 Chromium 沙箱...",
    )
    append_log(
        job_id,
        f"启动任务：模式={mode} · 目标单元={units} · 仅必修={required_only} · 单元停留={unit_stay_min}min · 单节停留={stay_min}min",
    )

    proc = drive = prof = None
    refund_needed = False
    summary = {"course": "", "matched_book": "", "units": units, "tasks": [], "totals": {"high": 0, "medium": 0, "low": 0, "filled": 0, "submitted": 0, "skipped": 0}}

    try:
        proc, drive, prof = start_ephemeral_driver(job_id[:8])
        append_log(job_id, "独立浏览器驱动就绪，正在检查 U校园 SSO 登录态...")
        update_job_fields(job_id, current_step="正在登录 U校园 SSO...")

        st = drive.call("status", timeout=60)
        if not st.get("loggedIn"):
            lr = drive.call("login", body={"username": username, "password": password}, timeout=60)
            # 无论成败，立即擦除局部变量里的明文密码
            password = ""
            if lr.get("needHuman"):
                refund_needed = True
                append_log(job_id, "触发 U校园安全验证 / 滑块验证码，已按安全策略自动熔断并退回额度。", "warn")
                update_job_fields(
                    job_id,
                    status="risk_stop",
                    current_step="触发登录验证码已安全熔断",
                    error="登录触发滑块或验证码校验，为保护账号已中止并退回本次额度",
                    finished_at=now_iso(),
                    summary_json=json.dumps(summary, ensure_ascii=False),
                )
                return
            if not lr.get("loggedIn"):
                refund_needed = True
                hint = (lr.get("bodyText0") or lr.get("reason") or "账号或密码错误").strip()[:160]
                append_log(job_id, f"登录失败：{hint}", "error")
                update_job_fields(
                    job_id,
                    status="failed",
                    current_step="登录失败",
                    error=f"U校园登录未通过：{hint}",
                    finished_at=now_iso(),
                )
                return
        else:
            password = ""

        append_log(job_id, "U校园登录成功（密码已从内存彻底擦除），正在读取课程列表...")
        update_job_fields(job_id, current_step="正在拉取课程目录...")

        cr = drive.call("courses", timeout=60)
        courses = _flatten_courses_data(cr.get("data"))
        append_log(job_id, f"检测到 {len(courses)} 本课程教材")

        target_course = (job["course_name"] or "").strip()
        if not target_course:
            active_courses = [c for c in courses if not c.get("expired")]
            pick = active_courses[0] if active_courses else (courses[0] if courses else None)
            if pick:
                target_course = pick["title"]
        if not target_course:
            refund_needed = True
            raise RuntimeError("未在账号下检测到可用课程，请确认已激活 U校园课程")

        append_log(job_id, f"正在打开目标课程：{target_course}")
        update_job_fields(job_id, current_step=f"打开课程：{target_course}")
        oc = drive.call("open-course", book=target_course, timeout=90)
        if not oc.get("ok"):
            refund_needed = True
            raise RuntimeError(f"进入课程失败：{oc.get('reason') or oc}")

        detail_url = oc.get("url", "")
        matched_course_title = (oc.get("matched") or {}).get("title") or target_course
        eff_book = (job["book_query"] or "").strip() or match_kb_book_for_course(matched_course_title, detail_url)
        summary["course"] = matched_course_title
        summary["matched_book"] = eff_book
        append_log(job_id, f"已进入课程《{matched_course_title}》→ 自动匹配本地知识库：{eff_book}")

        rag_conn = kb_rag.open_db()
        try:
            # 按单元扫描所有可执行任务
            all_queue = []
            unit_task_counts = {}
            for u in units:
                if job_id in _CANCEL_FLAGS:
                    break
                if detail_url:
                    drive.call("nav", url=detail_url, timeout=60)
                    time.sleep(1.0)
                tr = drive.call("tasks", unit=u, timeout=90)
                if not tr.get("ok"):
                    append_log(job_id, f"Unit {u} 读取任务列表失败：{tr.get('reason') or tr}", "warn")
                    continue
                raw_data = tr.get("data") or {}
                sections = raw_data.get("sections", []) if isinstance(raw_data, dict) else raw_data
                seen_title = {}
                u_cnt = 0
                raw_cnt = 0
                opt_skipped = 0
                for sec in sections:
                    sec_name = sec.get("section", "")
                    for t in sec.get("tasks", []):
                        raw_cnt += 1
                        title = (t.get("title") or "").strip()
                        nth = seen_title.get(title, 0)
                        seen_title[title] = nth + 1
                        if required_only and t.get("tag") != "必修":
                            opt_skipped += 1
                            continue
                        if t.get("state") == "已锁定":
                            continue
                        if not include_done and t.get("state") == "已完成":
                            continue
                        if auto_solve.HUMAN_TASK_RE.search(title) or auto_solve.HUMAN_TASK_RE.search(sec_name):
                            continue
                        all_queue.append({
                            "unit": u, "section": sec_name, "title": title, "nth": nth,
                            "state": t.get("state", ""),
                        })
                        u_cnt += 1
                unit_task_counts[u] = u_cnt
                append_log(
                    job_id,
                    f"Unit {u} 共 {raw_cnt} 项：已跳过非必修 {opt_skipped} 项，可执行{'必修' if required_only else ''}任务 {u_cnt} 项",
                )

            if task_limit > 0:
                all_queue = all_queue[:task_limit]
            total_tasks = len(all_queue)
            update_job_fields(job_id, progress_total=total_tasks, progress_done=0, summary_json=json.dumps(summary, ensure_ascii=False))

            if total_tasks == 0:
                append_log(job_id, "所选单元暂无未完成的可执行必修任务（若要复查已完成单元，请勾选「包含已完成任务」）。")

            done_cnt = 0
            unit_start_ts: dict[int, float] = {}
            for idx, item in enumerate(all_queue, 1):
                if job_id in _CANCEL_FLAGS:
                    append_log(job_id, "收到用户取消指令，安全中止剩余任务。", "warn")
                    update_job_fields(
                        job_id, status="cancelled", current_step="已手动取消",
                        finished_at=now_iso(), summary_json=json.dumps(summary, ensure_ascii=False),
                    )
                    return

                u_cur = item["unit"]
                if u_cur not in unit_start_ts:
                    unit_start_ts[u_cur] = time.time()

                step_label = f"[{idx}/{total_tasks}] U{u_cur} · {item['section']} · {item['title']}"
                update_job_fields(job_id, current_step=step_label)
                append_log(job_id, f"开始处理 {step_label}")

                if detail_url:
                    drive.call("nav", url=detail_url, timeout=60)
                    time.sleep(1.0)
                click_res = drive.call(
                    "click-row",
                    unit=u_cur,
                    title=item["title"],
                    section=item["section"],
                    nth=item["nth"],
                    timeout=90,
                )
                if not click_res.get("ok"):
                    append_log(job_id, f"  跳过（打开任务失败）：{click_res.get('reason')}", "warn")
                    summary["totals"]["skipped"] += 1
                    summary["tasks"].append({
                        "unit": u_cur, "section": item["section"], "title": item["title"],
                        "status": "navfail", "confidence": "-", "hit_rate": 0, "question_count": 0,
                    })
                    done_cnt += 1
                    update_job_fields(job_id, progress_done=done_cnt, summary_json=json.dumps(summary, ensure_ascii=False))
                    continue

                time.sleep(2.0)
                t0 = time.time()
                if item["title"].lower() == "vocabulary":
                    st_cards = auto_solve._do_cards(drive)
                    if stay_min > 0:
                        auto_solve._stay_heartbeat(drive, max(0.0, stay_min - (time.time() - t0) / 60.0))
                    summary["tasks"].append({
                        "unit": u_cur, "section": item["section"], "title": item["title"],
                        "status": st_cards, "confidence": "HIGH", "hit_rate": 1.0, "question_count": 0,
                    })
                    append_log(job_id, f"  词汇卡处理完成：{st_cards}")
                else:
                    sec_hint = f"{item['section']} · {item['title']}".strip(" ·")
                    rep = auto_solve.execute_current_page(
                        drive, rag_conn, book=eff_book, unit=u_cur,
                        do_fill=do_fill, auto_submit=auto_submit,
                        stay_min=max(0.0, stay_min - (time.time() - t0) / 60.0),
                        section_hint=sec_hint,
                    )
                    st_page = rep.get("status", "unknown")
                    plan = rep.get("plan") or {}
                    conf = plan.get("confidence", "-")
                    hr = plan.get("hit_rate", 0.0)
                    qcnt = plan.get("question_count", 0)

                    if conf == "HIGH":
                        summary["totals"]["high"] += 1
                    elif conf == "MEDIUM":
                        summary["totals"]["medium"] += 1
                    elif conf == "LOW":
                        summary["totals"]["low"] += 1

                    if st_page == "submitted":
                        summary["totals"]["submitted"] += 1
                    elif st_page == "filled_not_submitted":
                        summary["totals"]["filled"] += 1
                    elif st_page in ("skipped_low_conf", "no_questions"):
                        summary["totals"]["skipped"] += 1

                    task_rec = {
                        "unit": u_cur,
                        "section": item["section"],
                        "title": item["title"],
                        "status": st_page,
                        "confidence": conf,
                        "hit_rate": hr,
                        "question_count": qcnt,
                        "matched_section": (plan.get("matched_chunk") or {}).get("section", ""),
                        "items": [
                            {"no": it["no"], "type": it["type"], "answer": it["answer"][:80], "confidence": it["confidence"]}
                            for it in (plan.get("items") or [])[:15]
                        ],
                    }
                    summary["tasks"].append(task_rec)
                    append_log(
                        job_id,
                        f"  结果：{st_page} | 置信度={conf} | 命中={int(hr * 100)}% ({qcnt} 题)",
                        "info" if conf == "HIGH" else "warn",
                    )
                    if st_page == "risk_stop":
                        append_log(job_id, "检测到页面风控/验证码提示，立即熔断停止。", "error")
                        update_job_fields(
                            job_id, status="risk_stop", current_step="触发风控已熔断",
                            error="运行中触发风控/验证码提示，已安全停止",
                            finished_at=now_iso(), summary_json=json.dumps(summary, ensure_ascii=False),
                        )
                        return

                done_cnt += 1
                update_job_fields(job_id, progress_done=done_cnt, summary_json=json.dumps(summary, ensure_ascii=False))

                # 单元学习时长补足：在当前单元最后一个任务完成后，若未达到 unit_stay_min 则心跳停留补足
                is_last_of_unit = (idx == total_tasks) or (all_queue[idx]["unit"] != u_cur)
                if is_last_of_unit and unit_stay_min > 0 and mode != "preview" and job_id not in _CANCEL_FLAGS:
                    elapsed_min = (time.time() - unit_start_ts[u_cur]) / 60.0
                    remain_min = unit_stay_min - elapsed_min
                    if remain_min > 0.15:
                        append_log(job_id, f"Unit {u_cur} 答题完毕，心跳挂机补足单元学习时长约 {remain_min:.1f} 分钟...")
                        update_job_fields(job_id, current_step=f"U{u_cur} 挂机补足单元学习时长（约 {remain_min:.1f} 分钟）")
                        # 分片停留，每 30s 检查一次取消标记
                        remain_sec = int(remain_min * 60)
                        while remain_sec > 0 and job_id not in _CANCEL_FLAGS:
                            chunk_s = min(30, remain_sec)
                            auto_solve._stay_heartbeat(drive, chunk_s / 60.0)
                            remain_sec -= chunk_s

            append_log(
                job_id,
                f"任务全部完成！处理 {done_cnt}/{total_tasks} 个任务（高置信 {summary['totals']['high']} · 已回填 {summary['totals']['filled']} · 已提交 {summary['totals']['submitted']}）。",
            )
            update_job_fields(
                job_id,
                status="completed",
                current_step="已完成",
                finished_at=now_iso(),
                summary_json=json.dumps(summary, ensure_ascii=False),
            )
        finally:
            rag_conn.close()

    except Exception as e:
        append_log(job_id, f"执行异常：{e}", "error")
        update_job_fields(
            job_id,
            status="failed",
            current_step="执行异常",
            error=str(e)[:300],
            finished_at=now_iso(),
            summary_json=json.dumps(summary, ensure_ascii=False),
        )
        if refund_needed:
            c2 = open_app_db()
            c2.execute(
                "UPDATE users SET credits = credits + ?, updated_at=? WHERE account_hash=?",
                (job["credit_cost"], now_iso(), job["account_hash"]),
            )
            c2.commit()
            c2.close()
    finally:
        password = ""
        _CANCEL_FLAGS.discard(job_id)
        if proc and drive and prof:
            stop_ephemeral_driver(proc, drive, prof)
            append_log(job_id, "无头浏览器已关闭，临时会话目录已彻底清理。")
        _ACTIVE_JOB_ID = None


def worker_loop():
    while True:
        conn = open_app_db()
        row = conn.execute(
            "SELECT id FROM jobs WHERE status='queued' ORDER BY created_at ASC LIMIT 1"
        ).fetchone()
        conn.close()
        if row:
            run_job_execution(row["id"])
        else:
            _WORKER_WAKE.wait(timeout=3.0)
            _WORKER_WAKE.clear()


def get_system_health() -> dict:
    rag_conn = kb_rag.open_db()
    books_cnt = rag_conn.execute("SELECT COUNT(DISTINCT series || '/' || book) FROM chunks").fetchone()[0]
    chunks_cnt = rag_conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    rag_conn.close()

    app_conn = open_app_db()
    queued = app_conn.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0]
    running = app_conn.execute("SELECT COUNT(*) FROM jobs WHERE status='running'").fetchone()[0]
    total_jobs = app_conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    app_conn.close()

    mem_avail_mb = None
    try:
        for ln in Path("/proc/meminfo").read_text().splitlines():
            if ln.startswith("MemAvailable:"):
                mem_avail_mb = int(ln.split()[1]) // 1024
                break
    except Exception:
        pass

    return {
        "ok": True,
        "service": "unipus-studio",
        "kb_books": books_cnt,
        "kb_chunks": chunks_cnt,
        "queue_depth": queued,
        "running_jobs": running,
        "active_job_id": _ACTIVE_JOB_ID,
        "total_jobs": total_jobs,
        "mem_avail_mb": mem_avail_mb,
        "free_trial_credits": FREE_TRIAL_CREDITS,
        "time": now_iso(),
    }


class UnipusHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # 简洁单行日志
        sys.stderr.write(f"[web] {self.address_string()} {fmt % args}\n")

    def _send_json(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict:
        cl = int(self.headers.get("Content-Length") or 0)
        if cl <= 0 or cl > 2 * 1024 * 1024:
            return {}
        raw = self.rfile.read(cl)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _serve_static(self, rel_path: str):
        if rel_path in ("", "/"):
            rel_path = "index.html"
        rel_path = rel_path.lstrip("/")
        target = (STATIC_DIR / rel_path).resolve()
        if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
            self._send_json({"error": "Not found"}, 404)
            return
        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif target.suffix == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif target.suffix == ".html":
            ctype = "text/html; charset=utf-8"
        elif target.suffix == ".svg":
            ctype = "image/svg+xml"
        raw = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        q1 = lambda k, d="": (qs.get(k) or [d])[0]

        if path == "/api/health":
            return self._send_json(get_system_health())

        if path == "/api/kb/books":
            conn = kb_rag.open_db()
            rows = conn.execute(
                "SELECT series, book, COUNT(*) AS chunks, MAX(unit) AS max_unit FROM chunks GROUP BY series, book ORDER BY series, book"
            ).fetchall()
            conn.close()
            books = [{"series": r[0], "book": r[1], "chunks": r[2], "max_unit": r[3]} for r in rows]
            return self._send_json({"ok": True, "total": len(books), "books": books})

        if path == "/api/kb/search":
            query_str = q1("q").strip()
            if not query_str:
                return self._send_json({"ok": False, "error": "请输入检索关键词"}, 400)
            book = q1("book").strip()
            unit_raw = q1("unit").strip()
            unit = int(unit_raw) if unit_raw.isdigit() else None
            top = min(15, max(1, int(q1("top", "6") or 6)))
            t0 = time.time()
            conn = kb_rag.open_db()
            hits = kb_rag.search(conn, query_str, top=top, book=book, unit=unit)
            conn.close()
            return self._send_json({
                "ok": True,
                "elapsed_ms": round((time.time() - t0) * 1000, 1),
                "total": len(hits),
                "hits": hits,
            })

        if path == "/api/billing/plans":
            return self._send_json({"ok": True, "plans": PLANS, "channels": PAYMENT_CHANNELS})

        if path == "/api/billing/balance":
            acct = q1("account").strip()
            if not acct:
                return self._send_json({"ok": False, "error": "缺少账号"}, 400)
            conn = open_app_db()
            user = ensure_user(conn, acct)
            orders = [
                dict(r)
                for r in conn.execute(
                    "SELECT order_no, plan_name, amount_fen, credits, channel, status, created_at, paid_at "
                    "FROM orders WHERE account_hash=? ORDER BY created_at DESC LIMIT 10",
                    (user["account_hash"],),
                ).fetchall()
            ]
            conn.close()
            return self._send_json({"ok": True, "user": user, "orders": orders})

        if path == "/api/jobs":
            acct = q1("account").strip()
            conn = open_app_db()
            if acct:
                ah = hash_account(acct)
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE account_hash=? ORDER BY created_at DESC LIMIT 30", (ah,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT 20").fetchall()
            conn.close()
            return self._send_json({"ok": True, "jobs": [_serialize_job(r) for r in rows]})

        m_stream = re.match(r"^/api/jobs/([a-zA-Z0-9_-]+)/stream$", path)
        if m_stream:
            job_id = m_stream.group(1)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            sub_q: queue.Queue = queue.Queue(maxsize=200)
            with _SSE_LOCK:
                _SSE_SUBS.setdefault(job_id, []).append(sub_q)
            try:
                # 先推送已有快照与历史日志
                conn = open_app_db()
                jrow = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
                logs = conn.execute(
                    "SELECT ts, level, message FROM job_logs WHERE job_id=? ORDER BY id ASC LIMIT 200", (job_id,)
                ).fetchall()
                conn.close()
                if jrow:
                    self.wfile.write(f"data: {json.dumps({'type': 'status', 'job': _serialize_job(jrow)}, ensure_ascii=False)}\n\n".encode("utf-8"))
                for lg in logs:
                    self.wfile.write(f"data: {json.dumps({'type': 'log', 'ts': lg['ts'], 'level': lg['level'], 'message': lg['message']}, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.flush()

                if jrow and jrow["status"] in ("completed", "failed", "risk_stop", "cancelled"):
                    return

                while True:
                    try:
                        ev = sub_q.get(timeout=15.0)
                        self.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        if ev.get("type") == "status" and ev.get("job", {}).get("status") in ("completed", "failed", "risk_stop", "cancelled"):
                            break
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                with _SSE_LOCK:
                    if job_id in _SSE_SUBS and sub_q in _SSE_SUBS[job_id]:
                        _SSE_SUBS[job_id].remove(sub_q)
            return

        m_job = re.match(r"^/api/jobs/([a-zA-Z0-9_-]+)$", path)
        if m_job:
            job_id = m_job.group(1)
            conn = open_app_db()
            jrow = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            logs = [
                dict(r)
                for r in conn.execute(
                    "SELECT ts, level, message FROM job_logs WHERE job_id=? ORDER BY id ASC LIMIT 300", (job_id,)
                ).fetchall()
            ]
            conn.close()
            if not jrow:
                return self._send_json({"ok": False, "error": "任务不存在"}, 404)
            return self._send_json({"ok": True, "job": _serialize_job(jrow), "logs": logs})

        return self._serve_static(path)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._read_json()

        if path == "/api/jobs":
            account = str(body.get("account") or "").strip()
            password = str(body.get("password") or "")
            if not account or not password:
                return self._send_json({"ok": False, "error": "请输入 U校园账号与密码"}, 400)
            course_name = str(body.get("course_name") or "").strip()
            book_query = str(body.get("book_query") or "").strip()
            unit_spec = str(body.get("unit_spec") or "1").strip()
            units = parse_units(unit_spec)
            mode = str(body.get("mode") or "auto_submit").strip()
            if mode not in ("preview", "fill", "auto_submit"):
                mode = "auto_submit"
            stay_min = max(0.0, min(10.0, float(body.get("stay_min") or 0.0)))
            unit_stay_min = max(0.0, min(60.0, float(body.get("unit_stay_min") if body.get("unit_stay_min") is not None else 10.0)))
            required_only = 1 if body.get("required_only", True) else 0
            include_done = 1 if body.get("include_done") else 0
            task_limit = max(0, min(50, int(body.get("task_limit") or 0)))

            # 预演模式（preview）免费不扣额度；实际作答提交按单元数扣额度
            cost = 0 if mode == "preview" else len(units)
            conn = open_app_db()
            user = ensure_user(conn, account)
            if cost > 0 and user["credits"] < cost:
                conn.close()
                return self._send_json({
                    "ok": False,
                    "need_recharge": True,
                    "credits": user["credits"],
                    "required": cost,
                    "error": f"当前剩余额度 {user['credits']} 单元，本次任务需要 {cost} 单元，请先使用卡密兑换或充值。",
                }, 402)

            job_id = f"job_{int(time.time())}_{secrets.token_hex(3)}"
            ts = now_iso()
            if cost > 0:
                conn.execute(
                    "UPDATE users SET credits = credits - ?, total_runs = total_runs + 1, updated_at=? WHERE account_hash=?",
                    (cost, ts, user["account_hash"]),
                )
            else:
                conn.execute(
                    "UPDATE users SET total_runs = total_runs + 1, updated_at=? WHERE account_hash=?",
                    (ts, user["account_hash"]),
                )
            conn.execute(
                "INSERT INTO jobs (id, account_hash, display_account, course_name, book_query, unit_spec, mode, stay_min, unit_stay_min, required_only, include_done, task_limit, credit_cost, status, current_step, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', '已进入排队队列', ?)",
                (job_id, user["account_hash"], user["display_account"], course_name, book_query, ",".join(map(str, units)), mode, stay_min, unit_stay_min, required_only, include_done, task_limit, cost, ts),
            )
            conn.commit()
            jrow = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            new_credits = conn.execute("SELECT credits FROM users WHERE account_hash=?", (user["account_hash"],)).fetchone()[0]
            conn.close()

            with _CREDS_LOCK:
                _JOB_CREDS[job_id] = (account, password)
            _WORKER_WAKE.set()

            return self._send_json({
                "ok": True,
                "job": _serialize_job(jrow),
                "remaining_credits": new_credits,
            }, 201)

        m_cancel = re.match(r"^/api/jobs/([a-zA-Z0-9_-]+)/cancel$", path)
        if m_cancel:
            job_id = m_cancel.group(1)
            _CANCEL_FLAGS.add(job_id)
            with _CREDS_LOCK:
                _JOB_CREDS.pop(job_id, None)
            conn = open_app_db()
            row = conn.execute("SELECT status, account_hash, credit_cost FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row and row["status"] == "queued":
                conn.execute("UPDATE jobs SET status='cancelled', current_step='已取消（额度已退回）', finished_at=? WHERE id=?", (now_iso(), job_id))
                if row["credit_cost"] > 0:
                    conn.execute("UPDATE users SET credits = credits + ?, updated_at=? WHERE account_hash=?", (row["credit_cost"], now_iso(), row["account_hash"]))
                conn.commit()
            conn.close()
            return self._send_json({"ok": True, "job_id": job_id})

        if path == "/api/courses/probe":
            account = str(body.get("account") or "").strip()
            password = str(body.get("password") or "")
            if not account or not password:
                return self._send_json({"ok": False, "error": "请先输入 U校园账号与密码"}, 400)
            if _ACTIVE_JOB_ID is not None:
                return self._send_json({"ok": False, "error": "当前有运行中任务，请等待该任务完成后再拉取课程（手机单核防 OOM 保护）"}, 429)
            if not _PROBE_LOCK.acquire(blocking=False):
                return self._send_json({"ok": False, "error": "已有探测请求进行中，请稍候"}, 429)
            proc = drive = prof = None
            try:
                proc, drive, prof = start_ephemeral_driver("probe")
                st = drive.call("status", timeout=45)
                if not st.get("loggedIn"):
                    lr = drive.call("login", body={"username": account, "password": password}, timeout=45)
                    password = ""
                    if lr.get("needHuman"):
                        return self._send_json({"ok": False, "error": "触发登录验证码，请稍后再试或手工确认账号安全状态"}, 403)
                    if not lr.get("loggedIn"):
                        hint = (lr.get("bodyText0") or lr.get("reason") or "登录失败").strip()[:120]
                        return self._send_json({"ok": False, "error": f"登录未通过：{hint}"}, 401)
                cr = drive.call("courses", timeout=45)
                enriched = _flatten_courses_data(cr.get("data"))
                return self._send_json({"ok": True, "courses": enriched})
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 500)
            finally:
                password = ""
                if proc and drive and prof:
                    stop_ephemeral_driver(proc, drive, prof)
                _PROBE_LOCK.release()

        if path == "/api/billing/redeem":
            account = str(body.get("account") or "").strip()
            code = str(body.get("code") or "").strip().upper()
            if not account or not code:
                return self._send_json({"ok": False, "error": "请输入账号与卡密"}, 400)
            conn = open_app_db()
            user = ensure_user(conn, account)
            crow = conn.execute("SELECT * FROM redeem_codes WHERE code=?", (code,)).fetchone()
            if not crow:
                conn.close()
                return self._send_json({"ok": False, "error": "卡密不存在，请检查拼写"}, 404)
            if crow["status"] != "unused":
                conn.close()
                return self._send_json({"ok": False, "error": "该卡密已被兑换使用"}, 409)
            ts = now_iso()
            conn.execute(
                "UPDATE redeem_codes SET status='used', used_by=?, used_at=? WHERE code=?",
                (user["account_hash"], ts, code),
            )
            conn.execute(
                "UPDATE users SET credits = credits + ?, updated_at=? WHERE account_hash=?",
                (crow["credits"], ts, user["account_hash"]),
            )
            order_no = f"CK{int(time.time())}{secrets.token_hex(2).upper()}"
            conn.execute(
                "INSERT INTO orders (order_no, account_hash, display_account, plan_id, plan_name, amount_fen, credits, channel, status, created_at, paid_at) "
                "VALUES (?, ?, ?, 'card_key', ?, 0, ?, 'card_key', 'paid', ?, ?)",
                (order_no, user["account_hash"], user["display_account"], crow["plan_name"], crow["credits"], ts, ts),
            )
            conn.commit()
            new_credits = conn.execute("SELECT credits FROM users WHERE account_hash=?", (user["account_hash"],)).fetchone()[0]
            conn.close()
            return self._send_json({
                "ok": True,
                "added_credits": crow["credits"],
                "credits": new_credits,
                "plan_name": crow["plan_name"],
                "order_no": order_no,
            })

        if path == "/api/billing/order":
            account = str(body.get("account") or "").strip()
            plan_id = str(body.get("plan_id") or "").strip()
            channel = str(body.get("channel") or "alipay").strip()
            plan = next((p for p in PLANS if p["id"] == plan_id), None)
            if not account or not plan:
                return self._send_json({"ok": False, "error": "请选择有效套餐并填写账号"}, 400)
            qty = max(1, min(20, int(body.get("quantity") or 1))) if plan.get("allow_qty") else 1
            total_credits = plan["credits"] * qty
            total_fen = plan["amount_fen"] * qty
            plan_label = f"{plan['name']} × {qty}" if qty > 1 else plan["name"]
            conn = open_app_db()
            user = ensure_user(conn, account)
            order_no = f"UP{int(time.time())}{secrets.token_hex(3).upper()}"
            ts = now_iso()
            conn.execute(
                "INSERT INTO orders (order_no, account_hash, display_account, plan_id, plan_name, amount_fen, credits, channel, status, pay_url, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', ?)",
                (order_no, user["account_hash"], user["display_account"], plan["id"], plan_label, total_fen, total_credits, channel, ts),
            )
            conn.commit()
            conn.close()
            return self._send_json({
                "ok": True,
                "order_no": order_no,
                "plan": {**plan, "name": plan_label, "credits": total_credits, "amount_fen": total_fen, "price_label": f"¥{total_fen / 100:.2f}"},
                "channel": channel,
                "gateway_ready": False,
                "message": "订单已生成！当前为支付网关预留态：后续接入支付宝/微信/易支付商户参数后将在此展示收款码并自动回调到账；当前可用卡密即时兑换测试。",
            }, 201)

        m_wh = re.match(r"^/api/billing/webhook/([a-zA-Z0-9_-]+)$", path)
        if m_wh:
            # 标准支付异步回调预留（HMAC-SHA256 验签：X-Pay-Signature = hmac(PAY_SECRET, order_no)）
            order_no = str(body.get("order_no") or "").strip()
            sig = (self.headers.get("X-Pay-Signature") or str(body.get("sign") or "")).strip()
            expected = hmac.new(PAY_SECRET.encode(), order_no.encode(), hashlib.sha256).hexdigest()
            if not order_no or not hmac.compare_digest(sig, expected):
                return self._send_json({"ok": False, "error": "签名校验失败"}, 403)
            conn = open_app_db()
            orow = conn.execute("SELECT * FROM orders WHERE order_no=?", (order_no,)).fetchone()
            if not orow:
                conn.close()
                return self._send_json({"ok": False, "error": "订单不存在"}, 404)
            if orow["status"] == "paid":
                conn.close()
                return self._send_json({"ok": True, "already_paid": True})
            ts = now_iso()
            conn.execute("UPDATE orders SET status='paid', paid_at=? WHERE order_no=?", (ts, order_no))
            conn.execute(
                "UPDATE users SET credits = credits + ?, updated_at=? WHERE account_hash=?",
                (orow["credits"], ts, orow["account_hash"]),
            )
            conn.commit()
            conn.close()
            return self._send_json({"ok": True, "order_no": order_no, "credited": orow["credits"]})

        if path == "/api/admin/codes":
            token = (self.headers.get("X-Admin-Secret") or str(body.get("secret") or "")).strip()
            if not hmac.compare_digest(token, ADMIN_SECRET):
                return self._send_json({"ok": False, "error": "管理员密钥错误"}, 403)
            count = max(1, min(50, int(body.get("count") or 1)))
            credits = max(1, min(200, int(body.get("credits") or 10)))
            plan_name = str(body.get("plan_name") or f"卡密充值（{credits} 单元）")
            codes = []
            ts = now_iso()
            conn = open_app_db()
            for _ in range(count):
                code = f"UP-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}"
                conn.execute(
                    "INSERT INTO redeem_codes (code, credits, plan_name, status, created_at) VALUES (?, ?, ?, 'unused', ?)",
                    (code, credits, plan_name, ts),
                )
                codes.append(code)
            conn.commit()
            conn.close()
            return self._send_json({"ok": True, "codes": codes, "credits": credits})

        return self._send_json({"ok": False, "error": "API endpoint not found"}, 404)


def main():
    ap = argparse.ArgumentParser(description="Unipus Studio Web Console Server")
    ap.add_argument("--host", default=HOST)
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--mint-code", type=int, default=0, help="生成一张指定额度的卡密并退出")
    args = ap.parse_args()

    init_app_db()

    if args.mint_code > 0:
        code = f"UP-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}"
        conn = open_app_db()
        conn.execute(
            "INSERT INTO redeem_codes (code, credits, plan_name, status, created_at) VALUES (?, ?, ?, 'unused', ?)",
            (code, args.mint_code, f"手动签发卡密（{args.mint_code} 单元）", now_iso()),
        )
        conn.commit()
        conn.close()
        print(f"已生成卡密：{code}（{args.mint_code} 单元）")
        return

    # 启动时确保 RAG 索引存在
    if not kb_rag.DB_FILE.exists():
        print("[web] 首次启动，正在构建本地 SQLite RAG 索引...")
        kb_rag.open_db().close()

    t = threading.Thread(target=worker_loop, daemon=True, name="unipus-worker")
    t.start()

    httpd = ThreadingHTTPServer((args.host, args.port), UnipusHandler)
    print(f"[unipus-studio] listening on http://{args.host}:{args.port} (books/rag ready, headless={HEADLESS_MODE})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
