#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unipus Studio Web Console & Task Queue Server.

轻量零额外 Python 依赖（纯 Python 3.11 标准库 + SQLite），专为低内存 ARM64 Linux
（如 vivo X20A 4GB RAM 口袋服务器）与常规云主机设计：
  - 账号系统（支持邮箱 / 用户名注册与登录，PBKDF2-HMAC-SHA256 哈希，HttpOnly Session Cookie）
  - 游客可浏览控制台、免费秒查 58 本本地教材 RAG 与查看队列排队人数；使用自动作答与充值需登录账号
  - 历史任务、审核单与订单严格按当前登录站点账户隔离（防越权访问）
  - 串行任务队列（MAX_CONCURRENCY=1，防止多开 Chromium OOM）
  - U校园凭据仅存于内存并在登录完成后立刻擦除，绝不落盘明文密码
  - 实时 SSE 日志与审核单流（/api/jobs/<id>/stream）
  - 简洁计费（¥0.25/单元、¥0.99/整本8单元）、卡密兑换与支付网关 Webhook 预留
"""
import argparse
import base64
import hashlib
import hmac
import http.cookies
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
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
REFERRAL_BONUS_CREDITS = int(os.environ.get("UNIPUS_REF_BONUS", "2"))
REFERRAL_MAX_INVITES = int(os.environ.get("UNIPUS_REF_MAX", "10"))
def _load_admin_secret() -> str:
    env_val = os.environ.get("UNIPUS_ADMIN_SECRET", "").strip()
    if env_val:
        return env_val
    sec_file = DATA_DIR / ".admin_secret"
    if sec_file.is_file():
        val = sec_file.read_text(encoding="utf-8").strip()
        if val:
            return val
    return "vivo2026-admin"


def _load_or_create_notify_secret() -> str:
    env_val = os.environ.get("UNIPUS_NOTIFY_SECRET", "").strip()
    if env_val:
        return env_val
    sec_file = DATA_DIR / ".notify_secret"
    if sec_file.is_file():
        val = sec_file.read_text(encoding="utf-8").strip()
        if val:
            return val
    val = "UP-NTF-" + secrets.token_urlsafe(24)
    try:
        sec_file.write_text(val + "\n", encoding="utf-8")
        os.chmod(sec_file, 0o600)
    except OSError:
        pass
    return val


ADMIN_SECRET = _load_admin_secret()
NOTIFY_SECRET = _load_or_create_notify_secret()
PAY_SECRET = os.environ.get("UNIPUS_PAY_SECRET", "change-me-pay-secret")
ORDER_LOCK_MINUTES = max(3, int(os.environ.get("UNIPUS_ORDER_LOCK_MIN", "10")))
HEADLESS_MODE = os.environ.get("UNIPUS_HEADLESS", "1")
CHROME_PATH = os.environ.get("UNIPUS_CHROME_PATH", "")
SESSION_COOKIE_NAME = "unipus_sid"
SESSION_TTL_DAYS = 30

PLANS = [
    {
        "id": "unit_1",
        "name": "按单元计费",
        "credits": 1,
        "amount_fen": 25,
        "price_label": "¥0.25",
        "unit_price": "¥0.25 / 单元",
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
    {"id": "wechat_qr", "name": "微信扫码（自动到账）", "ready": True, "note": "已上线！按页面精确金额扫码支付，监听到收款通知后 1–3 秒自动加额"},
    {"id": "alipay_qr", "name": "支付宝扫码（自动到账）", "ready": True, "note": "已上线！按页面精确金额扫码支付，监听到收款通知后 1–3 秒自动加额"},
    {"id": "card_key", "name": "卡密即时兑换", "ready": True, "note": "已启用，闲鱼 / 拼多多 / 淘宝购卡输入卡密 0 秒自动到账"},
    {"id": "alipay", "name": "支付宝当面付（官方直连）", "ready": False, "note": "已预留标准订单与异步回调接口，后续填入 APPID/密钥即可切换"},
]

# 仅内存保存待执行任务的 U校园凭据，登录完成或任务结束立刻擦除，绝不写盘
_CREDS_LOCK = threading.Lock()
_JOB_CREDS: dict[str, tuple[str, str]] = {}
_CANCEL_FLAGS: set[str] = set()
_SSE_LOCK = threading.Lock()
_SSE_SUBS: dict[str, list[queue.Queue]] = {}
_WORKER_WAKE = threading.Event()
_PROBE_LOCK = threading.Lock()
_ACTIVE_JOB_ID: str | None = None
_ADMIN_FAIL_LOCK = threading.Lock()
_ADMIN_FAILS: dict[str, list[float]] = {}
_CARD_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def normalize_card_code(raw: str) -> str:
    s = re.sub(r"[\s\u3000]+", "", str(raw or "")).upper()
    s = re.sub(r"[—–－_]+", "-", s)
    return s


def generate_card_code(credits: int, prefix: str = "") -> str:
    pfx = re.sub(r"[^A-Z0-9]", "", (prefix or "").upper())[:6] or f"U{credits}"
    p1 = "".join(secrets.choice(_CARD_ALPHABET) for _ in range(4))
    p2 = "".join(secrets.choice(_CARD_ALPHABET) for _ in range(4))
    return f"{pfx}-{p1}-{p2}"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_USERNAME_RE = re.compile(r"^[a-zA-Z0-9_\u4e00-\u9fff-]{3,24}$")


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def hash_password(password: str, salt: str | None = None) -> str:
    s = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), s.encode("utf-8"), 120_000).hex()
    return f"pbkdf2_sha256${s}${dk}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, salt, dk = stored.split("$", 2)
        if algo != "pbkdf2_sha256":
            return False
        cand = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000).hex()
        return hmac.compare_digest(cand, dk)
    except Exception:
        return False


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
        CREATE TABLE IF NOT EXISTS site_users (
            id TEXT PRIMARY KEY,
            username TEXT NOT NULL UNIQUE,
            email TEXT UNIQUE,
            password_hash TEXT NOT NULL,
            credits INTEGER NOT NULL DEFAULT 3,
            total_runs INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_uid ON sessions(user_id);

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
            site_user_id TEXT NOT NULL DEFAULT '',
            account_hash TEXT NOT NULL DEFAULT '',
            display_account TEXT NOT NULL DEFAULT '',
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
            site_user_id TEXT NOT NULL DEFAULT '',
            account_hash TEXT NOT NULL DEFAULT '',
            display_account TEXT NOT NULL DEFAULT '',
            course_name TEXT NOT NULL DEFAULT '',
            book_query TEXT NOT NULL DEFAULT '',
            unit_spec TEXT NOT NULL DEFAULT '1',
            mode TEXT NOT NULL DEFAULT 'auto_submit',
            stay_min REAL NOT NULL DEFAULT 0.0,
            unit_stay_min REAL NOT NULL DEFAULT 0.0,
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

        CREATE TABLE IF NOT EXISTS site_config (
            key TEXT PRIMARY KEY,
            value_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS announcements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            level TEXT NOT NULL DEFAULT 'info',
            pinned INTEGER NOT NULL DEFAULT 1,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS issue_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            site_user_id TEXT NOT NULL DEFAULT '',
            username TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT 'general',
            job_id TEXT NOT NULL DEFAULT '',
            user_contact TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pay_notify_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel TEXT NOT NULL DEFAULT 'unknown',
            amount_fen INTEGER NOT NULL DEFAULT 0,
            raw_text TEXT NOT NULL DEFAULT '',
            matched_order_no TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'unmatched',
            dedup_key TEXT NOT NULL DEFAULT '',
            client_ip TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_pay_notify_created ON pay_notify_logs(created_at DESC);
    """)

    # 兼容旧库平滑迁移新列
    job_cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    if "site_user_id" not in job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN site_user_id TEXT NOT NULL DEFAULT ''")
    if "unit_stay_min" not in job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN unit_stay_min REAL NOT NULL DEFAULT 0.0")
    if "required_only" not in job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN required_only INTEGER NOT NULL DEFAULT 1")

    order_cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
    if "site_user_id" not in order_cols:
        conn.execute("ALTER TABLE orders ADD COLUMN site_user_id TEXT NOT NULL DEFAULT ''")
    if "pay_amount_fen" not in order_cols:
        conn.execute("ALTER TABLE orders ADD COLUMN pay_amount_fen INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE orders SET pay_amount_fen = amount_fen WHERE pay_amount_fen = 0")
    if "expire_at" not in order_cols:
        conn.execute("ALTER TABLE orders ADD COLUMN expire_at TEXT NOT NULL DEFAULT ''")
    if "pay_method" not in order_cols:
        conn.execute("ALTER TABLE orders ADD COLUMN pay_method TEXT NOT NULL DEFAULT ''")

    user_cols = {r[1] for r in conn.execute("PRAGMA table_info(site_users)").fetchall()}
    if "invited_by" not in user_cols:
        conn.execute("ALTER TABLE site_users ADD COLUMN invited_by TEXT NOT NULL DEFAULT ''")
    if "invite_count" not in user_cols:
        conn.execute("ALTER TABLE site_users ADD COLUMN invite_count INTEGER NOT NULL DEFAULT 0")

    code_cols = {r[1] for r in conn.execute("PRAGMA table_info(redeem_codes)").fetchall()}
    if "batch_id" not in code_cols:
        conn.execute("ALTER TABLE redeem_codes ADD COLUMN batch_id TEXT NOT NULL DEFAULT ''")
    if "note" not in code_cols:
        conn.execute("ALTER TABLE redeem_codes ADD COLUMN note TEXT NOT NULL DEFAULT ''")

    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_suid ON jobs(site_user_id, created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_suid ON orders(site_user_id, created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_redeem_batch ON redeem_codes(batch_id, status)")

    # 重启恢复：把异常中断的 running 任务标记为 failed 并退回额度
    stale = conn.execute("SELECT id, site_user_id, credit_cost FROM jobs WHERE status='running'").fetchall()
    for row in stale:
        conn.execute(
            "UPDATE jobs SET status='failed', error='服务重启导致任务中断，额度已自动退回', finished_at=? WHERE id=?",
            (now_iso(), row["id"]),
        )
        if row["site_user_id"] and row["credit_cost"] > 0:
            conn.execute(
                "UPDATE site_users SET credits = credits + ?, updated_at=? WHERE id=?",
                (row["credit_cost"], now_iso(), row["site_user_id"]),
            )

    # 首次初始化写入 1 个演示体验卡密，方便站长立即验测兑换流程
    cnt = conn.execute("SELECT COUNT(*) FROM redeem_codes").fetchone()[0]
    if cnt == 0:
        conn.execute(
            "INSERT INTO redeem_codes (code, credits, plan_name, status, created_at) VALUES (?, ?, ?, 'unused', ?)",
            ("VIVO-DEMO-2026", 8, "站长测试整本体验卡（8 单元）", now_iso()),
        )

    # 首次初始化写入正式《用户须知》公告、站长联系方式与知识库上下预留广告位
    if conn.execute("SELECT COUNT(*) FROM announcements").fetchone()[0] == 0:
        conn.execute(
            "INSERT INTO announcements (title, content, level, pinned, active, created_at) VALUES (?, ?, 'info', 1, 1, ?)",
            (
                "Unipus Studio 用户须知（使用前必读）",
                "欢迎使用 Unipus Studio（本地 58 本外研社常用教材智能助学控制台）。为保障您的使用体验与额度权益，请在使用前花 30 秒阅读以下须知：\n\n"
                "1. 免费范围与计费说明\n"
                "• 「知识库秒查」与「仅生成答案审核单（预演模式）」永久免费开放；\n"
                "• 新注册账号自动赠送 3 单元体验额度；自动作答仅在真正执行含必修任务的单元时扣费（按单元 ¥0.25，整本 8 单元包 ¥0.99）；\n"
                "• 如所选单元实际无可执行必修任务，或执行中遇到验证码/登录异常，系统将自动全额退回对应额度。\n\n"
                "2. 推荐操作流程（省额度技巧）\n"
                "• 填写 U校园账号密码后，先点击「拉取课程」选定教材，再点击「扫描必修目录」，系统将逐单元识别老师设定的必修任务并自动勾选待做单元；\n"
                "• 单元学习停留时长默认 0 分钟（可选 0–30 分钟），默认仅做老师标记的「必修」任务并自动跳过选修与口语题。\n\n"
                "3. 账号安全与隐私保护\n"
                "• 您的 U校园密码仅暂存于服务器内存用于当次无头浏览器登录，任务启动后立即擦除，绝不落盘存储；任务历史与订单按本站账号严格隔离。\n\n"
                "4. 充值渠道与故障维护\n"
                "• 支持闲鱼/淘宝 24 小时自动发货卡密 0 秒直充，亦支持微信/支付宝扫码支付（转账请务必备注本站用户名）；\n"
                "• 如遇系统报错、扫描异常或充值未到账，请点击页面「报告故障」一键提交工单，站长将在第一时间排查修复。",
                now_iso(),
            ),
        )

    if not conn.execute("SELECT 1 FROM site_config WHERE key='contact'").fetchone():
        default_contact = {
            "title": "联系站长 / 核销与合作",
            "email": os.environ.get("UNIPUS_CONTACT_EMAIL", ""),
            "wechat": os.environ.get("UNIPUS_CONTACT_WECHAT", ""),
            "qq": os.environ.get("UNIPUS_CONTACT_QQ", ""),
            "qq_group": os.environ.get("UNIPUS_CONTACT_GROUP", ""),
            "github": "https://github.com/Han-maker-wp/unipus-agent",
            "hours": "每日 09:00 – 23:30",
            "note": "扫码充值后若未及时到账，或需批量卡密、题库补充及商务推广合作，请通过以上方式联系站长并附上订单号或用户名。",
        }
        conn.execute(
            "INSERT INTO site_config (key, value_json, updated_at) VALUES ('contact', ?, ?)",
            (json.dumps(default_contact, ensure_ascii=False), now_iso()),
        )

    if not conn.execute("SELECT 1 FROM site_config WHERE key='promos'").fetchone():
        default_promos = [
            {
                "slot": 1,
                "enabled": True,
                "badge": "顶部推广位 · 预留",
                "title": "校园精选学习工具 / 四六级考研资料合作位",
                "desc": "知识库秒查页顶部首屏展位（免费查题高流量入口），适合学习资料、效率工具与优质校园服务展示。",
                "cta": "商务合作咨询",
                "url": "",
            },
            {
                "slot": 2,
                "enabled": True,
                "badge": "底部推广位 · 预留",
                "title": "站长精选合作伙伴广告位招租",
                "desc": "知识库秒查页底部专属展位，支持自定义标题、卖点文案与外链跳转，站长后台 CLI 一键上线替换。",
                "cta": "联系站长投放",
                "url": "",
            },
        ]
        conn.execute(
            "INSERT INTO site_config (key, value_json, updated_at) VALUES ('promos', ?, ?)",
            (json.dumps(default_promos, ensure_ascii=False), now_iso()),
        )

    if not conn.execute("SELECT 1 FROM site_config WHERE key='shop'").fetchone():
        default_shop = {
            "enabled": True,
            "xianyu_url": "",
            "taobao_url": "",
            "note": "支持在闲鱼 / 淘宝购卡（24 小时自动发货），复制卡密粘贴至下方即可 0 秒到账。",
        }
        conn.execute(
            "INSERT INTO site_config (key, value_json, updated_at) VALUES ('shop', ?, ?)",
            (json.dumps(default_shop, ensure_ascii=False), now_iso()),
        )

    conn.commit()
    conn.close()


def _fire_alert_webhook(report_id: int, category: str, username: str, job_id: str, detail: str):
    """可选：配置 UNIPUS_ALERT_WEBHOOK（如 Bark / 飞书 / 钉钉 / 企业微信 / Server酱）时异步秒推故障告警。"""
    hook = os.environ.get("UNIPUS_ALERT_WEBHOOK", "").strip()
    if not hook:
        return
    def _send():
        try:
            import urllib.request as _ur
            title = f"[Unipus故障#{report_id}] {category}"
            text = f"用户：{username or '游客'}\n任务/单号：{job_id or '-'}\n详情：{detail[:400]}"
            payload = json.dumps({"title": title, "body": text, "msg_type": "text", "content": {"text": f"{title}\n{text}"}}, ensure_ascii=False).encode("utf-8")
            req = _ur.Request(hook, data=payload, headers={"Content-Type": "application/json"})
            _ur.urlopen(req, timeout=8).read()
        except Exception:
            pass
    threading.Thread(target=_send, daemon=True).start()


# ---------------- 免签收款监听与定额码自动到账引擎（方案 A） ----------------

_PAY_QR_DIR = STATIC_DIR / "pay"
_PAY_NOTIFY_LOCK = threading.Lock()
_PAY_RECEIVE_HINTS = (
    "收款", "到账", "向你付款", "向您付款", "成功收款", "二维码收款",
    "赞赏码", "扫码付款", "收钱", "个人收款", "微信支付收款", "支付宝收款",
)
_PAY_IGNORE_HINTS = (
    "你向", "您向", "支出", "消费", "扣款", "提现", "红包已过期", "退款", "账单提醒",
)
_PAY_AMOUNT_RES = (
    re.compile(r"(?:收款|到账|付款|收钱|金额)[^\d]{0,10}[¥￥]?\s*(\d{1,5}(?:\.\d{1,2})?)\s*元?"),
    re.compile(r"[¥￥]\s*(\d{1,5}(?:\.\d{1,2})?)"),
    re.compile(r"(\d{1,5}\.\d{1,2})\s*元"),
)


def _list_fixed_pay_qrs() -> list[dict]:
    """扫描 web/static/pay/ 下已上传的定额收款码（命名规则：wechat_<分>.png / alipay_<分>.png）。"""
    items: list[dict] = []
    if not _PAY_QR_DIR.is_dir():
        return items
    for p in sorted(_PAY_QR_DIR.iterdir()):
        m = re.match(r"^(wechat|alipay)_(\d+)\.(png|jpg|jpeg|webp)$", p.name, re.I)
        if not m:
            continue
        ch = m.group(1).lower()
        fen = int(m.group(2))
        items.append({
            "channel": ch,
            "amount_fen": fen,
            "price_label": f"¥{fen / 100:.2f}",
            "filename": p.name,
            "url": f"./pay/{p.name}",
            "size": p.stat().st_size,
        })
    items.sort(key=lambda x: (x["amount_fen"], x["channel"]))
    return items


def _resolve_order_qrs(pay_amount_fen: int) -> dict:
    """为指定应付金额（分）解析最优微信/支付宝收款码：优先命中定额码（扫码免输），无则降级通用码。"""
    result = {
        "wechat": "./pay/wechat.png",
        "alipay": "./pay/alipay.png",
        "wechat_fixed": False,
        "alipay_fixed": False,
    }
    if _PAY_QR_DIR.is_dir():
        for ch in ("wechat", "alipay"):
            for ext in ("png", "jpg", "jpeg", "webp"):
                cand = _PAY_QR_DIR / f"{ch}_{pay_amount_fen}.{ext}"
                if cand.is_file():
                    result[ch] = f"./pay/{cand.name}"
                    result[f"{ch}_fixed"] = True
                    break
    return result


def _allocate_pay_amount_fen(conn: sqlite3.Connection, base_fen: int) -> tuple[int, str]:
    """在 ORDER_LOCK_MINUTES 锁单窗口内分配全站唯一的精确应付金额（分），返回 (pay_amount_fen, expire_at)。"""
    now = datetime.now()
    now_str = now.isoformat(timespec="seconds")
    expire_str = (now + timedelta(minutes=ORDER_LOCK_MINUTES)).isoformat(timespec="seconds")

    # 收集当前未过期的待付订单已占用金额
    rows = conn.execute(
        "SELECT COALESCE(NULLIF(pay_amount_fen, 0), amount_fen) AS pfen FROM orders "
        "WHERE status='pending' AND channel != 'card_key' AND (expire_at != '' AND expire_at >= ?)",
        (now_str,),
    ).fetchall()
    occupied = {int(r["pfen"]) for r in rows if r["pfen"]}

    offsets = [0] + [-i for i in range(1, 16)] + [1, 2, 3, 4, 5]
    for delta in offsets:
        cand = base_fen + delta
        if cand >= 1 and cand not in occupied:
            return cand, expire_str
    return max(1, base_fen), expire_str


def _parse_payment_notification(payload: dict) -> tuple[str, int, str, str]:
    """解析手机收款通知（兼容原生 JSON / V免签 / SmsForwarder / MacroDroid / 原始通知文本）。
    返回 (channel, amount_fen, raw_text, ignore_reason)。
    """
    pkg = str(payload.get("package") or payload.get("pkg") or payload.get("app") or "").strip().lower()
    title = str(payload.get("title") or "").strip()
    content = str(payload.get("content") or payload.get("msg") or payload.get("text") or payload.get("body") or "").strip()
    raw_text = str(payload.get("raw_text") or "").strip()
    if not raw_text:
        raw_text = " | ".join(x for x in (title, content) if x)

    ch_raw = str(payload.get("channel") or payload.get("type") or "").strip().lower()
    if ch_raw in ("wechat", "wx", "wxpay", "1", "wechat_qr"):
        channel = "wechat"
    elif ch_raw in ("alipay", "zfb", "2", "alipay_qr"):
        channel = "alipay"
    elif "tencent.mm" in pkg or "微信" in raw_text:
        channel = "wechat"
    elif "alipay" in pkg or "支付宝" in raw_text:
        channel = "alipay"
    else:
        channel = ch_raw or "unknown"

    # 1. 若调用方直接传了精确金额字段（amount_fen 或 amount/price/money）
    amount_fen = 0
    if payload.get("amount_fen") not in (None, ""):
        try:
            amount_fen = int(round(float(payload["amount_fen"])))
        except (ValueError, TypeError):
            amount_fen = 0
    elif any(payload.get(k) not in (None, "") for k in ("amount", "price", "money")):
        val = next(payload[k] for k in ("amount", "price", "money") if payload.get(k) not in (None, ""))
        try:
            amount_fen = int(round(float(str(val).replace("¥", "").replace("￥", "").strip()) * 100))
        except (ValueError, TypeError):
            amount_fen = 0
    else:
        # 2. 从微信/支付宝原始通知文案中提取收款金额，并严格过滤支出/无关通知
        if not raw_text:
            return channel, 0, "", "通知内容为空"
        if any(bad in raw_text for bad in _PAY_IGNORE_HINTS) and not any(ok in raw_text for ok in _PAY_RECEIVE_HINTS):
            return channel, 0, raw_text[:300], "非收款通知（已忽略）"
        if not any(ok in raw_text for ok in _PAY_RECEIVE_HINTS):
            return channel, 0, raw_text[:300], "未包含收款关键词（已忽略）"
        for rx in _PAY_AMOUNT_RES:
            m = rx.search(raw_text)
            if m:
                try:
                    amount_fen = int(round(float(m.group(1)) * 100))
                except ValueError:
                    amount_fen = 0
                if amount_fen > 0:
                    break

    if amount_fen <= 0:
        return channel, 0, raw_text[:300], "未能解析出有效收款金额"
    return channel, amount_fen, raw_text[:300], ""


def _process_pay_notify(channel: str, amount_fen: int, raw_text: str, client_ip: str = "", dedup_hint: str = "") -> dict:
    """核心免签自动核销逻辑：防重 + 按精确应付金额匹配待付订单 + 原子加余额 + 留痕日志。"""
    with _PAY_NOTIFY_LOCK:
        now = datetime.now()
        ts = now.isoformat(timespec="seconds")
        grace_cut = (now - timedelta(minutes=30)).isoformat(timespec="seconds")
        dedup_window = (now - timedelta(seconds=20)).isoformat(timespec="seconds")
        dedup_key = dedup_hint or hashlib.sha256(f"{channel}|{amount_fen}|{raw_text[:120]}".encode("utf-8")).hexdigest()[:24]

        conn = open_app_db()
        # 20 秒内完全相同的重复推送直接幂等放行
        dup = conn.execute(
            "SELECT id, matched_order_no, status FROM pay_notify_logs "
            "WHERE dedup_key=? AND created_at >= ? ORDER BY id DESC LIMIT 1",
            (dedup_key, dedup_window),
        ).fetchone()
        if dup:
            conn.close()
            return {
                "ok": True,
                "duplicate": True,
                "matched": dup["status"] == "matched",
                "order_no": dup["matched_order_no"],
                "message": "20 秒内重复通知已幂等忽略",
            }

        # 1) 优先匹配未过期的唯一实付金额待付订单
        orow = conn.execute(
            "SELECT * FROM orders WHERE status='pending' AND channel != 'card_key' "
            "AND COALESCE(NULLIF(pay_amount_fen, 0), amount_fen) = ? "
            "AND (expire_at != '' AND expire_at >= ?) "
            "ORDER BY created_at ASC LIMIT 1",
            (amount_fen, ts),
        ).fetchone()

        # 2) 兜底：若用户晚付了几分钟（30 分钟内刚过期的待付订单），也自动核销不让用户丢单
        if not orow:
            orow = conn.execute(
                "SELECT * FROM orders WHERE status='pending' AND channel != 'card_key' "
                "AND COALESCE(NULLIF(pay_amount_fen, 0), amount_fen) = ? "
                "AND created_at >= ? "
                "ORDER BY created_at DESC LIMIT 1",
                (amount_fen, grace_cut),
            ).fetchone()

        if not orow:
            conn.execute(
                "INSERT INTO pay_notify_logs (channel, amount_fen, raw_text, matched_order_no, status, dedup_key, client_ip, created_at) "
                "VALUES (?, ?, ?, '', 'unmatched', ?, ?, ?)",
                (channel, amount_fen, raw_text, dedup_key, client_ip, ts),
            )
            conn.commit()
            conn.close()
            return {
                "ok": True,
                "matched": False,
                "channel": channel,
                "amount_fen": amount_fen,
                "message": f"已记录收款 ¥{amount_fen/100:.2f}，但未找到对应的待支付订单（可在站长台核对补单）",
            }

        ono = orow["order_no"]
        conn.execute(
            "UPDATE orders SET status='paid', paid_at=?, pay_method=? WHERE order_no=?",
            (ts, channel, ono),
        )
        if orow["site_user_id"]:
            conn.execute(
                "UPDATE site_users SET credits = credits + ?, updated_at=? WHERE id=?",
                (orow["credits"], ts, orow["site_user_id"]),
            )
        conn.execute(
            "INSERT INTO pay_notify_logs (channel, amount_fen, raw_text, matched_order_no, status, dedup_key, client_ip, created_at) "
            "VALUES (?, ?, ?, ?, 'matched', ?, ?, ?)",
            (channel, amount_fen, raw_text, ono, dedup_key, client_ip, ts),
        )
        conn.commit()
        conn.close()
        return {
            "ok": True,
            "matched": True,
            "order_no": ono,
            "username": orow["display_account"],
            "channel": channel,
            "amount_fen": amount_fen,
            "credited": orow["credits"],
            "message": f"自动核销成功：订单 {ono}（{orow['display_account']}）已到账 +{orow['credits']} 单元",
        }


def get_site_info() -> dict:
    conn = open_app_db()
    notices = [
        dict(r)
        for r in conn.execute(
            "SELECT id, title, content, level, pinned, created_at FROM announcements "
            "WHERE active=1 ORDER BY pinned DESC, id DESC LIMIT 10"
        ).fetchall()
    ]
    c_row = conn.execute("SELECT value_json FROM site_config WHERE key='contact'").fetchone()
    p_row = conn.execute("SELECT value_json FROM site_config WHERE key='promos'").fetchone()
    s_row = conn.execute("SELECT value_json FROM site_config WHERE key='shop'").fetchone()
    conn.close()
    contact = json.loads(c_row["value_json"]) if c_row else {}
    promos = json.loads(p_row["value_json"]) if p_row else []
    promos = [p for p in promos if p.get("enabled", True)]
    shop = json.loads(s_row["value_json"]) if s_row else {}
    return {"ok": True, "announcements": notices, "contact": contact, "promos": promos, "shop": shop}


def mint_card_batch(credits: int, count: int, plan_name: str = "", prefix: str = "", note: str = "", batch_id: str = "") -> dict:
    credits = max(1, min(500, int(credits)))
    count = max(1, min(500, int(count)))
    if not plan_name:
        if credits == 1:
            plan_name = "单单元卡密（1 单元）"
        elif credits == 8:
            plan_name = "整本教材卡密（8 单元）"
        else:
            plan_name = f"卡密充值（{credits} 单元）"
    ts = now_iso()
    bid = batch_id.strip() or f"B{datetime.now().strftime('%m%d%H%M')}-{secrets.token_hex(2).upper()}"
    codes = []
    conn = open_app_db()
    try:
        while len(codes) < count:
            code = generate_card_code(credits, prefix)
            try:
                conn.execute(
                    "INSERT INTO redeem_codes (code, credits, plan_name, status, batch_id, note, created_at) "
                    "VALUES (?, ?, ?, 'unused', ?, ?, ?)",
                    (code, credits, plan_name, bid, note.strip(), ts),
                )
                codes.append(code)
            except sqlite3.IntegrityError:
                continue
        conn.commit()
    finally:
        conn.close()
    return {
        "batch_id": bid,
        "credits": credits,
        "plan_name": plan_name,
        "note": note.strip(),
        "count": len(codes),
        "codes": codes,
        "export_text": "\n".join(codes),
        "created_at": ts,
    }


def serialize_site_user(row) -> dict:
    keys = row.keys() if hasattr(row, "keys") else ()
    return {
        "id": row["id"],
        "username": row["username"],
        "email": row["email"] or "",
        "credits": row["credits"],
        "total_runs": row["total_runs"],
        "invite_count": int(row["invite_count"]) if "invite_count" in keys and row["invite_count"] else 0,
        "invited_by": (row["invited_by"] or "") if "invited_by" in keys else "",
        "referral_bonus": REFERRAL_BONUS_CREDITS,
        "referral_max": REFERRAL_MAX_INVITES,
        "created_at": row["created_at"],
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
    _broadcast_sse(job_id, {"type": "log", "ts": ts, "level": level, "message": message})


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
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        env.pop(k, None)

    proc = subprocess.Popen(
        ["node", str(ROOT / "mcp" / "serve.mjs")],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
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
    stop_ephemeral_driver(proc, drive, prof)
    raise RuntimeError("浏览器驱动端口就绪超时（12s）")


def stop_ephemeral_driver(proc, drive, prof):
    try:
        drive.call("quit", timeout=4)
    except Exception:
        pass
    try:
        pgid = os.getpgid(proc.pid)
    except Exception:
        pgid = None
    try:
        proc.wait(timeout=3)
    except Exception:
        if pgid:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except Exception:
                pass
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            if pgid:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except Exception:
                    pass
            try:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass
    # 兜底确保整个进程组内无残留 Chromium/crashpad 子进程
    if pgid:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except Exception:
            pass
    shutil.rmtree(prof, ignore_errors=True)


def _flatten_courses_data(raw_courses) -> list[dict]:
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
    mode = job["mode"]
    do_fill = mode in ("fill", "auto_submit")
    auto_submit = mode == "auto_submit"
    stay_min = max(0.0, min(10.0, float(job["stay_min"] or 0.0)))
    unit_stay_min = max(0.0, min(30.0, float(job.get("unit_stay_min") if job.get("unit_stay_min") is not None else 0.0)))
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
            all_queue = []
            empty_units = []
            for u in units:
                if job_id in _CANCEL_FLAGS:
                    break
                if detail_url:
                    drive.call("nav", url=detail_url, timeout=60)
                    time.sleep(1.0)
                tr = drive.call("tasks", unit=u, timeout=90)
                if not tr.get("ok"):
                    append_log(job_id, f"Unit {u} 读取任务列表失败：{tr.get('reason') or tr}", "warn")
                    empty_units.append(u)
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
                if u_cnt == 0:
                    empty_units.append(u)
                append_log(
                    job_id,
                    f"Unit {u} 共 {raw_cnt} 项：已跳过非必修 {opt_skipped} 项，可执行{'必修' if required_only else ''}任务 {u_cnt} 项",
                )

            # 对没有可执行必修任务的空单元自动退回对应额度（绝不让用户白花钱）
            if empty_units and job.get("credit_cost", 0) > 0 and job.get("site_user_id"):
                refund_u = min(len(empty_units), int(job["credit_cost"]))
                if refund_u > 0:
                    rc = open_app_db()
                    rc.execute(
                        "UPDATE site_users SET credits = credits + ?, updated_at=? WHERE id=?",
                        (refund_u, now_iso(), job["site_user_id"]),
                    )
                    rc.execute(
                        "UPDATE jobs SET credit_cost = credit_cost - ? WHERE id=?",
                        (refund_u, job_id),
                    )
                    rc.commit()
                    rc.close()
                    job["credit_cost"] -= refund_u
                    append_log(job_id, f"Unit {empty_units} 无可执行必修任务，已自动退回 {refund_u} 单元额度。")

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

                is_last_of_unit = (idx == total_tasks) or (all_queue[idx]["unit"] != u_cur)
                if is_last_of_unit and unit_stay_min > 0 and mode != "preview" and job_id not in _CANCEL_FLAGS:
                    elapsed_min = (time.time() - unit_start_ts[u_cur]) / 60.0
                    remain_min = unit_stay_min - elapsed_min
                    if remain_min > 0.15:
                        append_log(job_id, f"Unit {u_cur} 答题完毕，心跳挂机补足单元学习时长约 {remain_min:.1f} 分钟...")
                        update_job_fields(job_id, current_step=f"U{u_cur} 挂机补足单元学习时长（约 {remain_min:.1f} 分钟）")
                        remain_sec = int(remain_min * 60)
                        while remain_sec > 0 and job_id not in _CANCEL_FLAGS:
                            chunk_s = min(30, remain_sec)
                            auto_solve._stay_heartbeat(drive, chunk_s / 60.0)
                            remain_sec -= chunk_s

            append_log(
                job_id,
                f"任务全部完成！处理 {done_cnt}/{total_tasks} 个任务（高置信 {summary['totals']['high']} · 已提交 {summary['totals']['submitted']}）。",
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
        if refund_needed and job.get("site_user_id") and job.get("credit_cost", 0) > 0:
            c2 = open_app_db()
            c2.execute(
                "UPDATE site_users SET credits = credits + ?, updated_at=? WHERE id=?",
                (job["credit_cost"], now_iso(), job["site_user_id"]),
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
    queued_users = app_conn.execute("SELECT COUNT(DISTINCT site_user_id) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]
    app_conn.close()

    return {
        "ok": True,
        "service": "unipus-studio",
        "kb_books": books_cnt,
        "kb_chunks": chunks_cnt,
        "queue_depth": queued,
        "running_jobs": running,
        "queue_people": queued_users,
        "free_trial_credits": FREE_TRIAL_CREDITS,
        "time": now_iso(),
    }


class UnipusHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write(f"[web] {self.address_string()} {fmt % args}\n")

    def _send_json(self, obj, status=200, extra_headers=None):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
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

    def _get_session_token(self) -> str:
        raw = self.headers.get("Cookie") or ""
        if not raw:
            return ""
        c = http.cookies.SimpleCookie()
        try:
            c.load(raw)
        except Exception:
            return ""
        m = c.get(SESSION_COOKIE_NAME)
        return m.value if m else ""

    def _get_current_user(self) -> dict | None:
        tok = self._get_session_token()
        if not tok:
            return None
        conn = open_app_db()
        row = conn.execute(
            "SELECT u.*, s.expires_at FROM sessions s JOIN site_users u ON u.id = s.user_id WHERE s.token=?",
            (tok,),
        ).fetchone()
        if not row:
            conn.close()
            return None
        if row["expires_at"] < now_iso():
            conn.execute("DELETE FROM sessions WHERE token=?", (tok,))
            conn.commit()
            conn.close()
            return None
        conn.close()
        return serialize_site_user(row)

    def _create_session_cookie(self, user_id: str) -> str:
        tok = secrets.token_urlsafe(32)
        exp = (datetime.now() + timedelta(days=SESSION_TTL_DAYS)).isoformat(timespec="seconds")
        conn = open_app_db()
        conn.execute(
            "INSERT INTO sessions (token, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
            (tok, user_id, exp, now_iso()),
        )
        conn.commit()
        conn.close()
        return f"{SESSION_COOKIE_NAME}={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL_DAYS * 86400}"

    def _client_ip(self) -> str:
        xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return xff or (self.client_address[0] if self.client_address else "unknown")

    def _check_admin_auth(self, body: dict | None = None) -> tuple[bool, int, str]:
        ip = self._client_ip()
        now_t = time.time()
        with _ADMIN_FAIL_LOCK:
            fails = [t for t in _ADMIN_FAILS.get(ip, []) if now_t - t < 300]
            _ADMIN_FAILS[ip] = fails
            if len(fails) >= 8:
                return False, 429, "管理密钥错误次数过多，请 5 分钟后再试"
        token = (self.headers.get("X-Admin-Secret") or (body or {}).get("secret") or "").strip()
        if token and hmac.compare_digest(token, ADMIN_SECRET):
            with _ADMIN_FAIL_LOCK:
                _ADMIN_FAILS.pop(ip, None)
            return True, 200, ""
        with _ADMIN_FAIL_LOCK:
            _ADMIN_FAILS.setdefault(ip, []).append(now_t)
        return False, 403, "管理员密钥错误"

    def _serve_static(self, rel_path: str):
        if rel_path in ("", "/"):
            rel_path = "index.html"
        elif rel_path in ("/admin", "/admin/"):
            rel_path = "admin.html"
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

        if path == "/api/site/info":
            return self._send_json(get_site_info())

        if path == "/api/admin/overview":
            ok, st_code, err = self._check_admin_auth()
            if not ok:
                return self._send_json({"ok": False, "error": err}, st_code)
            status_f = q1("status").strip()
            batch_f = q1("batch").strip()
            q_f = q1("q").strip().upper()
            conn = open_app_db()
            inv = [
                dict(r)
                for r in conn.execute(
                    "SELECT credits, "
                    "SUM(CASE WHEN status='unused' THEN 1 ELSE 0 END) AS unused, "
                    "SUM(CASE WHEN status='used' THEN 1 ELSE 0 END) AS used, "
                    "SUM(CASE WHEN status='revoked' THEN 1 ELSE 0 END) AS revoked "
                    "FROM redeem_codes GROUP BY credits ORDER BY credits ASC"
                ).fetchall()
            ]
            batches = [
                dict(r)
                for r in conn.execute(
                    "SELECT COALESCE(NULLIF(batch_id,''), 'LEGACY') AS batch_id, credits, plan_name, MAX(note) AS note, "
                    "COUNT(*) AS total, "
                    "SUM(CASE WHEN status='unused' THEN 1 ELSE 0 END) AS unused, "
                    "SUM(CASE WHEN status='used' THEN 1 ELSE 0 END) AS used, "
                    "SUM(CASE WHEN status='revoked' THEN 1 ELSE 0 END) AS revoked, "
                    "MAX(created_at) AS created_at "
                    "FROM redeem_codes GROUP BY COALESCE(NULLIF(batch_id,''), 'LEGACY'), credits, plan_name "
                    "ORDER BY created_at DESC LIMIT 30"
                ).fetchall()
            ]
            where = ["1=1"]
            params: list = []
            if status_f in ("unused", "used", "revoked"):
                where.append("c.status=?")
                params.append(status_f)
            if batch_f:
                if batch_f == "LEGACY":
                    where.append("(c.batch_id='' OR c.batch_id IS NULL)")
                else:
                    where.append("c.batch_id=?")
                    params.append(batch_f)
            if q_f:
                where.append("(UPPER(c.code) LIKE ? OR UPPER(c.batch_id) LIKE ? OR UPPER(c.note) LIKE ?)")
                params.extend([f"%{q_f}%", f"%{q_f}%", f"%{q_f}%"])
            codes = [
                dict(r)
                for r in conn.execute(
                    f"SELECT c.code, c.credits, c.plan_name, c.status, c.batch_id, c.note, c.used_at, c.created_at, u.username AS used_username "
                    f"FROM redeem_codes c LEFT JOIN site_users u ON u.id = c.used_by "
                    f"WHERE {' AND '.join(where)} ORDER BY c.created_at DESC, c.code ASC LIMIT 200",
                    params,
                ).fetchall()
            ]
            orders = [
                dict(r)
                for r in conn.execute(
                    "SELECT o.order_no, u.username, o.plan_name, o.amount_fen, "
                    "COALESCE(NULLIF(o.pay_amount_fen, 0), o.amount_fen) AS pay_amount_fen, "
                    "o.credits, o.channel, o.pay_method, o.status, o.expire_at, o.created_at, o.paid_at "
                    "FROM orders o LEFT JOIN site_users u ON u.id = o.site_user_id "
                    "WHERE o.channel != 'card_key' ORDER BY o.created_at DESC LIMIT 30"
                ).fetchall()
            ]
            notify_logs = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, channel, amount_fen, raw_text, matched_order_no, status, client_ip, created_at "
                    "FROM pay_notify_logs ORDER BY id DESC LIMIT 25"
                ).fetchall()
            ]
            reports = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, username, category, job_id, user_contact, detail, status, created_at "
                    "FROM issue_reports ORDER BY CASE WHEN status='open' THEN 0 ELSE 1 END, id DESC LIMIT 30"
                ).fetchall()
            ]
            notices = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, title, content, level, active, created_at FROM announcements ORDER BY id DESC LIMIT 20"
                ).fetchall()
            ]
            s_row = conn.execute("SELECT value_json FROM site_config WHERE key='shop'").fetchone()
            total_users = conn.execute("SELECT COUNT(*) FROM site_users").fetchone()[0]
            conn.close()
            return self._send_json({
                "ok": True,
                "stats": {"total_users": total_users, "inventory": inv},
                "batches": batches,
                "codes": codes,
                "orders": orders,
                "reports": reports,
                "notices": notices,
                "shop": json.loads(s_row["value_json"]) if s_row else {},
                "notify_config": {
                    "notify_secret": NOTIFY_SECRET,
                    "lock_minutes": ORDER_LOCK_MINUTES,
                    "fixed_qrs": _list_fixed_pay_qrs(),
                },
                "notify_logs": notify_logs,
            })

        if path == "/api/admin/codes/export":
            ok, st_code, err = self._check_admin_auth()
            if not ok:
                return self._send_json({"ok": False, "error": err}, st_code)
            batch_f = q1("batch").strip()
            credits_f = q1("credits").strip()
            where = ["status='unused'"]
            params = []
            if batch_f:
                where.append("batch_id=?")
                params.append(batch_f)
            if credits_f.isdigit():
                where.append("credits=?")
                params.append(int(credits_f))
            conn = open_app_db()
            rows = conn.execute(
                f"SELECT code FROM redeem_codes WHERE {' AND '.join(where)} ORDER BY created_at DESC, code ASC LIMIT 1000",
                params,
            ).fetchall()
            conn.close()
            txt = "\n".join(r["code"] for r in rows) + ("\n" if rows else "")
            raw = txt.encode("utf-8")
            fname = f"unipus-codes-{batch_f or (credits_f + 'u' if credits_f else 'all')}.txt"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
            return

        if path == "/api/auth/me":
            user = self._get_current_user()
            return self._send_json({"ok": True, "logged_in": bool(user), "user": user})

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
            user = self._get_current_user()
            if not user:
                return self._send_json({"ok": False, "need_auth": True, "error": "请先登录账号查看余额与订单"}, 401)
            conn = open_app_db()
            orders = []
            for r in conn.execute(
                "SELECT order_no, plan_name, amount_fen, "
                "COALESCE(NULLIF(pay_amount_fen, 0), amount_fen) AS pay_amount_fen, "
                "credits, channel, pay_method, status, expire_at, created_at, paid_at "
                "FROM orders WHERE site_user_id=? ORDER BY created_at DESC LIMIT 20",
                (user["id"],),
            ).fetchall():
                od = dict(r)
                if od["status"] == "pending":
                    od["qr_codes"] = _resolve_order_qrs(int(od["pay_amount_fen"] or od["amount_fen"] or 0))
                orders.append(od)
            conn.close()
            return self._send_json({"ok": True, "user": user, "orders": orders})

        m_ord = re.match(r"^/api/billing/order/([A-Za-z0-9_-]+)$", path)
        if m_ord:
            user = self._get_current_user()
            if not user:
                return self._send_json({"ok": False, "need_auth": True, "error": "请先登录"}, 401)
            ono = m_ord.group(1)
            conn = open_app_db()
            orow = conn.execute(
                "SELECT order_no, plan_name, amount_fen, COALESCE(NULLIF(pay_amount_fen, 0), amount_fen) AS pay_amount_fen, "
                "credits, channel, pay_method, status, expire_at, created_at, paid_at "
                "FROM orders WHERE order_no=? AND site_user_id=?",
                (ono, user["id"]),
            ).fetchone()
            urow = conn.execute("SELECT credits FROM site_users WHERE id=?", (user["id"],)).fetchone()
            conn.close()
            if not orow:
                return self._send_json({"ok": False, "error": "订单不存在"}, 404)
            od = dict(orow)
            expired = bool(od["status"] == "pending" and od.get("expire_at") and od["expire_at"] < now_iso())
            return self._send_json({
                "ok": True,
                "order": od,
                "expired": expired,
                "user_credits": urow["credits"] if urow else user["credits"],
            })

        # 兼容部分安卓转发工具仅支持 GET 回调通知
        if path == "/api/billing/webhook/notify":
            q_payload = {k: (v[0] if v else "") for k, v in qs.items()}
            tok = (self.headers.get("X-Notify-Token") or q_payload.get("token") or q_payload.get("key") or "").strip()
            if not tok or not hmac.compare_digest(tok, NOTIFY_SECRET):
                return self._send_json({"ok": False, "error": "通知密钥校验失败"}, 403)
            ch, afen, rtxt, ig = _parse_payment_notification(q_payload)
            if ig:
                return self._send_json({"ok": True, "ignored": True, "reason": ig})
            res = _process_pay_notify(ch, afen, rtxt, client_ip=self._client_ip())
            return self._send_json(res)

        m_ord_cancel = re.match(r"^/api/billing/order/([A-Za-z0-9_-]+)/cancel$", path)
        if m_ord_cancel:
            user = self._get_current_user()
            if not user:
                return self._send_json({"ok": False, "need_auth": True, "error": "请先登录"}, 401)
            ono = m_ord_cancel.group(1)
            conn = open_app_db()
            orow = conn.execute(
                "SELECT order_no, status FROM orders WHERE order_no=? AND site_user_id=?",
                (ono, user["id"]),
            ).fetchone()
            if not orow:
                conn.close()
                return self._send_json({"ok": False, "error": "订单不存在或无权操作"}, 404)
            if orow["status"] != "pending":
                conn.close()
                return self._send_json({"ok": False, "error": "仅待支付状态的订单可以取消"}, 400)
            conn.execute("UPDATE orders SET status='cancelled' WHERE order_no=?", (ono,))
            conn.commit()
            conn.close()
            return self._send_json({"ok": True, "order_no": ono, "status": "cancelled"})

        if path == "/api/jobs":
            user = self._get_current_user()
            conn = open_app_db()
            queued = conn.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0]
            running = conn.execute("SELECT COUNT(*) FROM jobs WHERE status='running'").fetchone()[0]
            queue_people = conn.execute("SELECT COUNT(DISTINCT site_user_id) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]
            if not user:
                conn.close()
                return self._send_json({
                    "ok": True,
                    "logged_in": False,
                    "queue": {"running": running, "queued": queued, "people": queue_people},
                    "jobs": [],
                })
            rows = conn.execute(
                "SELECT * FROM jobs WHERE site_user_id=? ORDER BY created_at DESC LIMIT 30",
                (user["id"],),
            ).fetchall()
            conn.close()
            return self._send_json({
                "ok": True,
                "logged_in": True,
                "queue": {"running": running, "queued": queued, "people": queue_people},
                "jobs": [_serialize_job(r) for r in rows],
            })

        m_stream = re.match(r"^/api/jobs/([a-zA-Z0-9_-]+)/stream$", path)
        if m_stream:
            user = self._get_current_user()
            if not user:
                return self._send_json({"ok": False, "need_auth": True, "error": "请先登录"}, 401)
            job_id = m_stream.group(1)
            conn = open_app_db()
            jrow = conn.execute("SELECT * FROM jobs WHERE id=? AND site_user_id=?", (job_id, user["id"])).fetchone()
            if not jrow:
                conn.close()
                return self._send_json({"ok": False, "error": "任务不存在或无权访问"}, 404)
            logs = conn.execute(
                "SELECT ts, level, message FROM job_logs WHERE job_id=? ORDER BY id ASC LIMIT 200", (job_id,)
            ).fetchall()
            conn.close()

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
                self.wfile.write(f"data: {json.dumps({'type': 'status', 'job': _serialize_job(jrow)}, ensure_ascii=False)}\n\n".encode("utf-8"))
                for lg in logs:
                    self.wfile.write(f"data: {json.dumps({'type': 'log', 'ts': lg['ts'], 'level': lg['level'], 'message': lg['message']}, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.flush()

                if jrow["status"] in ("completed", "failed", "risk_stop", "cancelled"):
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
            user = self._get_current_user()
            if not user:
                return self._send_json({"ok": False, "need_auth": True, "error": "请先登录"}, 401)
            job_id = m_job.group(1)
            conn = open_app_db()
            jrow = conn.execute("SELECT * FROM jobs WHERE id=? AND site_user_id=?", (job_id, user["id"])).fetchone()
            if not jrow:
                conn.close()
                return self._send_json({"ok": False, "error": "任务不存在或无权查看"}, 404)
            logs = [
                dict(r)
                for r in conn.execute(
                    "SELECT ts, level, message FROM job_logs WHERE job_id=? ORDER BY id ASC LIMIT 300", (job_id,)
                ).fetchall()
            ]
            conn.close()
            return self._send_json({"ok": True, "job": _serialize_job(jrow), "logs": logs})

        return self._serve_static(path)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._read_json()

        # ---------------- 账号注册 / 登录 / 退出 ----------------
        if path == "/api/auth/register":
            username = str(body.get("username") or "").strip()
            email = str(body.get("email") or "").strip().lower()
            password = str(body.get("password") or "")
            if not username and email:
                username = email.split("@", 1)[0][:20]
            if not _USERNAME_RE.match(username):
                return self._send_json({"ok": False, "error": "用户名需为 3–24 位中英文、数字或下划线"}, 400)
            if email and not _EMAIL_RE.match(email):
                return self._send_json({"ok": False, "error": "请输入合法的邮箱格式"}, 400)
            if len(password) < 6:
                return self._send_json({"ok": False, "error": "密码至少 6 位"}, 400)

            conn = open_app_db()
            if conn.execute("SELECT 1 FROM site_users WHERE lower(username)=lower(?)", (username,)).fetchone():
                conn.close()
                return self._send_json({"ok": False, "error": "该用户名已被注册"}, 409)
            if email and conn.execute("SELECT 1 FROM site_users WHERE lower(email)=lower(?)", (email,)).fetchone():
                conn.close()
                return self._send_json({"ok": False, "error": "该邮箱已被注册"}, 409)

            uid = f"usr_{secrets.token_hex(8)}"
            ts = now_iso()
            ref_name = str(body.get("ref") or "").strip()
            inviter = None
            if ref_name and ref_name.lower() != username.lower():
                inviter = conn.execute(
                    "SELECT id, username, invite_count FROM site_users WHERE lower(username)=lower(?)",
                    (ref_name,),
                ).fetchone()
            ref_bonus = 0
            invited_by_uname = ""
            if inviter and int(inviter["invite_count"] or 0) < REFERRAL_MAX_INVITES and REFERRAL_BONUS_CREDITS > 0:
                ref_bonus = REFERRAL_BONUS_CREDITS
                invited_by_uname = inviter["username"]

            start_credits = FREE_TRIAL_CREDITS + ref_bonus
            conn.execute(
                "INSERT INTO site_users (id, username, email, password_hash, credits, total_runs, invited_by, invite_count, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 0, ?, 0, ?, ?)",
                (uid, username, email or None, hash_password(password), start_credits, invited_by_uname, ts, ts),
            )
            if ref_bonus > 0 and inviter:
                conn.execute(
                    "UPDATE site_users SET credits = credits + ?, invite_count = invite_count + 1, updated_at=? WHERE id=?",
                    (ref_bonus, ts, inviter["id"]),
                )
                ref_ord1 = f"REF{int(time.time())}{secrets.token_hex(3).upper()}"
                ref_ord2 = f"REF{int(time.time())}{secrets.token_hex(3).upper()}"
                conn.execute(
                    "INSERT INTO orders (order_no, site_user_id, account_hash, display_account, plan_id, plan_name, amount_fen, pay_amount_fen, credits, channel, status, pay_url, created_at, paid_at) "
                    "VALUES (?, ?, ?, ?, 'referral', ?, 0, 0, ?, 'referral', 'paid', '', ?, ?)",
                    (ref_ord1, inviter["id"], inviter["id"], inviter["username"], f"邀请好友奖励（{username}）", ref_bonus, ts, ts),
                )
                conn.execute(
                    "INSERT INTO orders (order_no, site_user_id, account_hash, display_account, plan_id, plan_name, amount_fen, pay_amount_fen, credits, channel, status, pay_url, created_at, paid_at) "
                    "VALUES (?, ?, ?, ?, 'referral', ?, 0, 0, ?, 'referral', 'paid', '', ?, ?)",
                    (ref_ord2, uid, uid, username, f"受邀注册福利（来自 {invited_by_uname}）", ref_bonus, ts, ts),
                )
            conn.commit()
            urow = conn.execute("SELECT * FROM site_users WHERE id=?", (uid,)).fetchone()
            conn.close()
            cookie = self._create_session_cookie(uid)
            return self._send_json(
                {"ok": True, "user": serialize_site_user(urow), "referral_bonus": ref_bonus},
                status=201,
                extra_headers=[("Set-Cookie", cookie)],
            )

        if path == "/api/auth/login":
            identifier = str(body.get("identifier") or body.get("username") or body.get("email") or "").strip()
            password = str(body.get("password") or "")
            if not identifier or not password:
                return self._send_json({"ok": False, "error": "请输入用户名/邮箱与密码"}, 400)
            conn = open_app_db()
            urow = conn.execute(
                "SELECT * FROM site_users WHERE lower(username)=lower(?) OR lower(email)=lower(?)",
                (identifier, identifier),
            ).fetchone()
            conn.close()
            if not urow or not verify_password(password, urow["password_hash"]):
                return self._send_json({"ok": False, "error": "用户名/邮箱或密码错误"}, 401)
            cookie = self._create_session_cookie(urow["id"])
            return self._send_json(
                {"ok": True, "user": serialize_site_user(urow)},
                extra_headers=[("Set-Cookie", cookie)],
            )

        if path == "/api/auth/logout":
            tok = self._get_session_token()
            if tok:
                conn = open_app_db()
                conn.execute("DELETE FROM sessions WHERE token=?", (tok,))
                conn.commit()
                conn.close()
            clear_cookie = f"{SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            return self._send_json({"ok": True}, extra_headers=[("Set-Cookie", clear_cookie)])

        # ---------------- 以下业务接口均要求已登录站点账号 ----------------
        if path == "/api/jobs":
            user = self._get_current_user()
            if not user:
                return self._send_json({"ok": False, "need_auth": True, "error": "请先登录或注册账号后再提交自动任务"}, 401)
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
            unit_stay_min = max(0.0, min(30.0, float(body.get("unit_stay_min") if body.get("unit_stay_min") is not None else 0.0)))
            required_only = 1 if body.get("required_only", True) else 0
            include_done = 1 if body.get("include_done") else 0
            task_limit = max(0, min(50, int(body.get("task_limit") or 0)))

            cost = 0 if mode == "preview" else len(units)
            conn = open_app_db()
            cur_credits = conn.execute("SELECT credits FROM site_users WHERE id=?", (user["id"],)).fetchone()[0]
            if cost > 0 and cur_credits < cost:
                conn.close()
                return self._send_json({
                    "ok": False,
                    "need_recharge": True,
                    "credits": cur_credits,
                    "required": cost,
                    "error": f"当前剩余额度 {cur_credits} 单元，本次任务需要 {cost} 单元，请先前往「额度与充值」兑换卡密或充值。",
                }, 402)

            job_id = f"job_{int(time.time())}_{secrets.token_hex(3)}"
            ts = now_iso()
            ah = hash_account(account)
            disp = mask_account(account)
            if cost > 0:
                conn.execute(
                    "UPDATE site_users SET credits = credits - ?, total_runs = total_runs + 1, updated_at=? WHERE id=?",
                    (cost, ts, user["id"]),
                )
            else:
                conn.execute(
                    "UPDATE site_users SET total_runs = total_runs + 1, updated_at=? WHERE id=?",
                    (ts, user["id"]),
                )
            conn.execute(
                "INSERT INTO jobs (id, site_user_id, account_hash, display_account, course_name, book_query, unit_spec, mode, stay_min, unit_stay_min, required_only, include_done, task_limit, credit_cost, status, current_step, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', '已进入排队队列', ?)",
                (job_id, user["id"], ah, disp, course_name, book_query, ",".join(map(str, units)), mode, stay_min, unit_stay_min, required_only, include_done, task_limit, cost, ts),
            )
            conn.commit()
            jrow = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            new_credits = conn.execute("SELECT credits FROM site_users WHERE id=?", (user["id"],)).fetchone()[0]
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
            user = self._get_current_user()
            if not user:
                return self._send_json({"ok": False, "need_auth": True, "error": "请先登录"}, 401)
            job_id = m_cancel.group(1)
            conn = open_app_db()
            row = conn.execute("SELECT status, site_user_id, credit_cost FROM jobs WHERE id=? AND site_user_id=?", (job_id, user["id"])).fetchone()
            if not row:
                conn.close()
                return self._send_json({"ok": False, "error": "任务不存在或无权操作"}, 404)
            _CANCEL_FLAGS.add(job_id)
            with _CREDS_LOCK:
                _JOB_CREDS.pop(job_id, None)
            if row["status"] == "queued":
                conn.execute("UPDATE jobs SET status='cancelled', current_step='已取消（额度已退回）', finished_at=? WHERE id=?", (now_iso(), job_id))
                if row["credit_cost"] > 0:
                    conn.execute("UPDATE site_users SET credits = credits + ?, updated_at=? WHERE id=?", (row["credit_cost"], now_iso(), user["id"]))
                conn.commit()
            conn.close()
            return self._send_json({"ok": True, "job_id": job_id})

        if path == "/api/courses/scan-units":
            user = self._get_current_user()
            if not user:
                return self._send_json({"ok": False, "need_auth": True, "error": "请先登录账号后再扫描课程必修目录"}, 401)
            account = str(body.get("account") or "").strip()
            password = str(body.get("password") or "")
            course_name = str(body.get("course_name") or "").strip()
            if not account or not password:
                return self._send_json({"ok": False, "error": "请先输入 U校园账号与密码"}, 400)
            if _ACTIVE_JOB_ID is not None:
                return self._send_json({"ok": False, "error": "当前队列有任务正在执行，请稍候片刻再扫描目录"}, 429)
            if not _PROBE_LOCK.acquire(blocking=False):
                return self._send_json({"ok": False, "error": "已有探测请求进行中，请稍候"}, 429)
            proc = drive = prof = None
            try:
                proc, drive, prof = start_ephemeral_driver("scanu")
                st = drive.call("status", timeout=45)
                if not st.get("loggedIn"):
                    lr = drive.call("login", body={"username": account, "password": password}, timeout=45)
                    password = ""
                    if lr.get("needHuman"):
                        return self._send_json({"ok": False, "error": "触发登录验证码，请稍后再试"}, 403)
                    if not lr.get("loggedIn"):
                        hint = (lr.get("bodyText0") or lr.get("reason") or "登录失败").strip()[:120]
                        return self._send_json({"ok": False, "error": f"登录未通过：{hint}"}, 401)
                else:
                    password = ""

                if not course_name:
                    cr = drive.call("courses", timeout=45)
                    courses = _flatten_courses_data(cr.get("data"))
                    active = [c for c in courses if not c.get("expired")]
                    pick = active[0] if active else (courses[0] if courses else None)
                    if not pick:
                        return self._send_json({"ok": False, "error": "未找到可用课程"}, 404)
                    course_name = pick["title"]

                oc = drive.call("open-course", book=course_name, timeout=75)
                if not oc.get("ok"):
                    return self._send_json({"ok": False, "error": f"进入课程失败：{oc.get('reason') or oc}"}, 400)

                matched_title = (oc.get("matched") or {}).get("title") or course_name
                suggested_book = match_kb_book_for_course(matched_title, oc.get("url", ""))

                ui = drive.call("units-info", timeout=30)
                unit_tabs = (ui.get("units") or []) if ui.get("ok") else []
                if not unit_tabs:
                    unit_tabs = [{"unit": i, "label": f"Unit {i}"} for i in range(1, 9)]

                scanned = []
                for ut in unit_tabs[:16]:
                    u_num = int(ut["unit"])
                    tr = drive.call("tasks", unit=u_num, timeout=45)
                    if not tr.get("ok"):
                        continue
                    raw_data = tr.get("data") or {}
                    sections = raw_data.get("sections", []) if isinstance(raw_data, dict) else raw_data
                    req_total = req_todo = req_done = opt_total = total_t = 0
                    for sec in sections:
                        sec_name = sec.get("section", "")
                        for t in sec.get("tasks", []):
                            total_t += 1
                            title = (t.get("title") or "").strip()
                            if t.get("tag") == "必修":
                                req_total += 1
                                if t.get("state") == "已完成":
                                    req_done += 1
                                elif t.get("state") != "已锁定" and not (auto_solve.HUMAN_TASK_RE.search(title) or auto_solve.HUMAN_TASK_RE.search(sec_name)):
                                    req_todo += 1
                            else:
                                opt_total += 1
                    scanned.append({
                        "unit": u_num,
                        "label": ut.get("label") or f"Unit {u_num}",
                        "total_tasks": total_t,
                        "required_total": req_total,
                        "required_todo": req_todo,
                        "required_done": req_done,
                        "optional_total": opt_total,
                        "has_required": req_total > 0,
                    })
                return self._send_json({
                    "ok": True,
                    "course": matched_title,
                    "suggested_book": suggested_book,
                    "units": scanned,
                })
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 500)
            finally:
                password = ""
                if proc and drive and prof:
                    stop_ephemeral_driver(proc, drive, prof)
                _PROBE_LOCK.release()

        if path == "/api/courses/probe":
            user = self._get_current_user()
            if not user:
                return self._send_json({"ok": False, "need_auth": True, "error": "请先登录账号后再拉取 U校园课程"}, 401)
            account = str(body.get("account") or "").strip()
            password = str(body.get("password") or "")
            if not account or not password:
                return self._send_json({"ok": False, "error": "请先输入 U校园账号与密码"}, 400)
            if _ACTIVE_JOB_ID is not None:
                return self._send_json({"ok": False, "error": "当前队列有任务正在执行，请稍候片刻再拉取课程"}, 429)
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
            user = self._get_current_user()
            if not user:
                return self._send_json({"ok": False, "need_auth": True, "error": "请先登录账号后再兑换卡密"}, 401)
            code = normalize_card_code(body.get("code") or "")
            if not code:
                return self._send_json({"ok": False, "error": "请输入卡密激活码"}, 400)
            conn = open_app_db()
            crow = conn.execute("SELECT * FROM redeem_codes WHERE code=?", (code,)).fetchone()
            if not crow:
                conn.close()
                return self._send_json({"ok": False, "error": "卡密不存在，请检查拼写（注意区分连字符）"}, 404)
            if crow["status"] == "revoked":
                conn.close()
                return self._send_json({"ok": False, "error": "该卡密已作废失效，如有疑问请联系卖家/站长"}, 409)
            if crow["status"] != "unused":
                conn.close()
                return self._send_json({"ok": False, "error": "该卡密已被兑换使用"}, 409)
            ts = now_iso()
            cur = conn.execute(
                "UPDATE redeem_codes SET status='used', used_by=?, used_at=? WHERE code=? AND status='unused'",
                (user["id"], ts, code),
            )
            if cur.rowcount != 1:
                conn.rollback()
                conn.close()
                return self._send_json({"ok": False, "error": "该卡密刚刚已被兑换，请勿重复提交"}, 409)
            conn.execute(
                "UPDATE site_users SET credits = credits + ?, updated_at=? WHERE id=?",
                (crow["credits"], ts, user["id"]),
            )
            order_no = f"CK{int(time.time())}{secrets.token_hex(2).upper()}"
            conn.execute(
                "INSERT INTO orders (order_no, site_user_id, account_hash, display_account, plan_id, plan_name, amount_fen, credits, channel, status, created_at, paid_at) "
                "VALUES (?, ?, ?, ?, 'card_key', ?, 0, ?, 'card_key', 'paid', ?, ?)",
                (order_no, user["id"], user["id"], user["username"], crow["plan_name"], crow["credits"], ts, ts),
            )
            conn.commit()
            new_credits = conn.execute("SELECT credits FROM site_users WHERE id=?", (user["id"],)).fetchone()[0]
            conn.close()
            return self._send_json({
                "ok": True,
                "added_credits": crow["credits"],
                "credits": new_credits,
                "plan_name": crow["plan_name"],
                "order_no": order_no,
            })

        if path == "/api/billing/order":
            user = self._get_current_user()
            if not user:
                return self._send_json({"ok": False, "need_auth": True, "error": "请先登录或注册账号后再充值"}, 401)
            plan_id = str(body.get("plan_id") or "").strip()
            channel = str(body.get("channel") or "alipay").strip()
            plan = next((p for p in PLANS if p["id"] == plan_id), None)
            if not plan:
                return self._send_json({"ok": False, "error": "请选择有效套餐"}, 400)
            qty = max(1, min(20, int(body.get("quantity") or 1))) if plan.get("allow_qty") else 1
            total_credits = plan["credits"] * qty
            total_fen = plan["amount_fen"] * qty
            plan_label = f"{plan['name']} × {qty}" if qty > 1 else plan["name"]
            conn = open_app_db()
            order_no = f"UP{int(time.time())}{secrets.token_hex(3).upper()}"
            ts = now_iso()
            pay_fen, expire_at = _allocate_pay_amount_fen(conn, total_fen)
            conn.execute(
                "INSERT INTO orders (order_no, site_user_id, account_hash, display_account, plan_id, plan_name, amount_fen, pay_amount_fen, credits, channel, status, pay_url, expire_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', ?, ?)",
                (order_no, user["id"], user["id"], user["username"], plan["id"], plan_label, total_fen, pay_fen, total_credits, channel, expire_at, ts),
            )
            conn.commit()
            conn.close()
            qrs = _resolve_order_qrs(pay_fen)
            discount_fen = total_fen - pay_fen
            return self._send_json({
                "ok": True,
                "order_no": order_no,
                "plan": {
                    **plan,
                    "name": plan_label,
                    "credits": total_credits,
                    "amount_fen": total_fen,
                    "pay_amount_fen": pay_fen,
                    "discount_fen": discount_fen,
                    "price_label": f"¥{total_fen / 100:.2f}",
                    "pay_price_label": f"¥{pay_fen / 100:.2f}",
                },
                "channel": channel,
                "gateway_ready": True,
                "auto_credit": True,
                "expire_at": expire_at,
                "lock_minutes": ORDER_LOCK_MINUTES,
                "qr_codes": {
                    "wechat": qrs["wechat"],
                    "alipay": qrs["alipay"],
                    "wechat_fixed": qrs["wechat_fixed"],
                    "alipay_fixed": qrs["alipay_fixed"],
                },
                "remark_hint": user["username"],
                "message": f"订单已生成！请务必按精确金额 ¥{pay_fen / 100:.2f} 扫码支付，系统监听到账后 1–3 秒自动增加额度。",
            }, 201)

        if path == "/api/billing/webhook/notify":
            qs_post = urllib.parse.parse_qs(parsed.query)
            tok = (
                self.headers.get("X-Notify-Token")
                or str(body.get("token") or body.get("key") or "")
                or (qs_post.get("token", [""])[0])
                or (qs_post.get("key", [""])[0])
            ).strip()
            sig = (self.headers.get("X-Pay-Signature") or str(body.get("sign") or "")).strip()
            authed = bool(tok and hmac.compare_digest(tok, NOTIFY_SECRET))
            if not authed and sig:
                raw_sign_src = f"{body.get('channel', '')}|{body.get('amount_fen', '')}|{body.get('ts', '')}"
                exp_sig = hmac.new(NOTIFY_SECRET.encode(), raw_sign_src.encode(), hashlib.sha256).hexdigest()
                authed = hmac.compare_digest(sig, exp_sig)
            if not authed:
                return self._send_json({"ok": False, "error": "免签通知密钥或签名校验失败"}, 403)
            ch, afen, rtxt, ig = _parse_payment_notification(body)
            if ig:
                return self._send_json({"ok": True, "ignored": True, "reason": ig})
            res = _process_pay_notify(ch, afen, rtxt, client_ip=self._client_ip())
            return self._send_json(res)

        m_ord_cancel = re.match(r"^/api/billing/order/([A-Za-z0-9_-]+)/cancel$", path)
        if m_ord_cancel:
            user = self._get_current_user()
            if not user:
                return self._send_json({"ok": False, "need_auth": True, "error": "请先登录"}, 401)
            ono = m_ord_cancel.group(1)
            conn = open_app_db()
            orow = conn.execute(
                "SELECT order_no, status FROM orders WHERE order_no=? AND site_user_id=?",
                (ono, user["id"]),
            ).fetchone()
            if not orow:
                conn.close()
                return self._send_json({"ok": False, "error": "订单不存在或无权操作"}, 404)
            if orow["status"] != "pending":
                conn.close()
                return self._send_json({"ok": False, "error": "仅待支付状态的订单可以取消"}, 400)
            conn.execute("UPDATE orders SET status='cancelled' WHERE order_no=?", (ono,))
            conn.commit()
            conn.close()
            return self._send_json({"ok": True, "order_no": ono, "status": "cancelled"})

        m_wh = re.match(r"^/api/billing/webhook/([a-zA-Z0-9_-]+)$", path)
        if m_wh:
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
            if orow["site_user_id"]:
                conn.execute(
                    "UPDATE site_users SET credits = credits + ?, updated_at=? WHERE id=?",
                    (orow["credits"], ts, orow["site_user_id"]),
                )
            conn.commit()
            conn.close()
            return self._send_json({"ok": True, "order_no": order_no, "credited": orow["credits"]})

        # ---------------- 故障上报 / 问题反馈（游客与登录用户均可提交） ----------------
        if path == "/api/reports":
            user = self._get_current_user()
            category = str(body.get("category") or "系统故障").strip()[:40]
            job_id = str(body.get("job_id") or "").strip()[:64]
            user_contact = str(body.get("user_contact") or "").strip()[:80]
            detail = str(body.get("detail") or "").strip()[:1500]
            if len(detail) < 4:
                return self._send_json({"ok": False, "error": "请至少输入 4 个字的故障描述，方便站长快速定位。"}, 400)
            ts = now_iso()
            uid = user["id"] if user else ""
            uname = user["username"] if user else "游客"
            conn = open_app_db()
            cur = conn.execute(
                "INSERT INTO issue_reports (site_user_id, username, category, job_id, user_contact, detail, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'open', ?)",
                (uid, uname, category, job_id, user_contact, detail, ts),
            )
            rid = cur.lastrowid
            c_row = conn.execute("SELECT value_json FROM site_config WHERE key='contact'").fetchone()
            conn.commit()
            conn.close()
            contact = json.loads(c_row["value_json"]) if c_row else {}
            owner_email = (contact.get("email") or "").strip()
            _fire_alert_webhook(rid, category, uname, job_id, detail)
            return self._send_json({
                "ok": True,
                "report_id": rid,
                "owner_email": owner_email,
                "message": f"故障工单 #{rid} 已提交至服务器！站长将在第一时间排查维护。",
            }, 201)

        if path == "/api/admin/codes":
            ok, st_code, err = self._check_admin_auth(body)
            if not ok:
                return self._send_json({"ok": False, "error": err}, st_code)
            res = mint_card_batch(
                credits=int(body.get("credits") or 8),
                count=int(body.get("count") or 1),
                plan_name=str(body.get("plan_name") or "").strip(),
                prefix=str(body.get("prefix") or "").strip(),
                note=str(body.get("note") or "").strip(),
                batch_id=str(body.get("batch_id") or "").strip(),
            )
            return self._send_json({"ok": True, **res}, 201)

        if path == "/api/admin/codes/revoke":
            ok, st_code, err = self._check_admin_auth(body)
            if not ok:
                return self._send_json({"ok": False, "error": err}, st_code)
            code = normalize_card_code(body.get("code") or "")
            batch_id = str(body.get("batch_id") or "").strip()
            conn = open_app_db()
            if code:
                cur = conn.execute("UPDATE redeem_codes SET status='revoked' WHERE code=? AND status='unused'", (code,))
                affected = cur.rowcount
            elif batch_id:
                cur = conn.execute("UPDATE redeem_codes SET status='revoked' WHERE batch_id=? AND status='unused'", (batch_id,))
                affected = cur.rowcount
            else:
                conn.close()
                return self._send_json({"ok": False, "error": "请指定要作废的卡密或批次号"}, 400)
            conn.commit()
            conn.close()
            return self._send_json({"ok": True, "revoked": affected})

        if path == "/api/admin/orders/approve":
            ok, st_code, err = self._check_admin_auth(body)
            if not ok:
                return self._send_json({"ok": False, "error": err}, st_code)
            ono = str(body.get("order_no") or "").strip()
            conn = open_app_db()
            orow = conn.execute("SELECT * FROM orders WHERE order_no=?", (ono,)).fetchone()
            if not orow:
                conn.close()
                return self._send_json({"ok": False, "error": "订单不存在"}, 404)
            if orow["status"] == "paid":
                conn.close()
                return self._send_json({"ok": True, "already_paid": True})
            ts = now_iso()
            conn.execute("UPDATE orders SET status='paid', paid_at=? WHERE order_no=?", (ts, ono))
            if orow["site_user_id"]:
                conn.execute("UPDATE site_users SET credits = credits + ?, updated_at=? WHERE id=?", (orow["credits"], ts, orow["site_user_id"]))
            conn.commit()
            conn.close()
            return self._send_json({"ok": True, "order_no": ono, "credited": orow["credits"]})

        if path == "/api/admin/reports/resolve":
            ok, st_code, err = self._check_admin_auth(body)
            if not ok:
                return self._send_json({"ok": False, "error": err}, st_code)
            rid = int(body.get("id") or 0)
            conn = open_app_db()
            conn.execute("UPDATE issue_reports SET status='resolved' WHERE id=?", (rid,))
            conn.commit()
            conn.close()
            return self._send_json({"ok": True, "id": rid})

        if path == "/api/admin/notices":
            ok, st_code, err = self._check_admin_auth(body)
            if not ok:
                return self._send_json({"ok": False, "error": err}, st_code)
            action = str(body.get("action") or "add").strip()
            conn = open_app_db()
            if action == "delete":
                nid = int(body.get("id") or 0)
                conn.execute("UPDATE announcements SET active=0 WHERE id=?", (nid,))
                conn.commit()
                conn.close()
                return self._send_json({"ok": True, "deleted": nid})
            title = str(body.get("title") or "").strip()
            content = str(body.get("content") or title).strip()
            level = str(body.get("level") or "info").strip()
            if level not in ("info", "ok", "warn"):
                level = "info"
            if not title:
                conn.close()
                return self._send_json({"ok": False, "error": "请输入公告标题"}, 400)
            cur = conn.execute(
                "INSERT INTO announcements (title, content, level, pinned, active, created_at) VALUES (?, ?, ?, 1, 1, ?)",
                (title, content, level, now_iso()),
            )
            nid = cur.lastrowid
            conn.commit()
            conn.close()
            return self._send_json({"ok": True, "id": nid}, 201)

        if path == "/api/admin/shop":
            ok, st_code, err = self._check_admin_auth(body)
            if not ok:
                return self._send_json({"ok": False, "error": err}, st_code)
            conn = open_app_db()
            row = conn.execute("SELECT value_json FROM site_config WHERE key='shop'").fetchone()
            shop = json.loads(row["value_json"]) if row else {}
            for k in ("xianyu_url", "pdd_url", "taobao_url", "note"):
                if k in body and body[k] is not None:
                    shop[k] = str(body[k]).strip()
            if "enabled" in body:
                shop["enabled"] = bool(body["enabled"])
            conn.execute(
                "INSERT OR REPLACE INTO site_config (key, value_json, updated_at) VALUES ('shop', ?, ?)",
                (json.dumps(shop, ensure_ascii=False), now_iso()),
            )
            conn.commit()
            conn.close()
            return self._send_json({"ok": True, "shop": shop})

        if path == "/api/admin/notify/test":
            ok, st_code, err = self._check_admin_auth(body)
            if not ok:
                return self._send_json({"ok": False, "error": err}, st_code)
            ch, afen, rtxt, ig = _parse_payment_notification(body)
            if ig:
                return self._send_json({"ok": False, "error": ig}, 400)
            res = _process_pay_notify(
                ch,
                afen,
                rtxt or f"[站长模拟测试] {ch} 收款 ¥{afen/100:.2f}",
                client_ip=self._client_ip(),
                dedup_hint=f"sim_{secrets.token_hex(6)}",
            )
            return self._send_json(res)

        if path == "/api/admin/pay-qr/upload":
            ok, st_code, err = self._check_admin_auth(body)
            if not ok:
                return self._send_json({"ok": False, "error": err}, st_code)
            ch = str(body.get("channel") or "").strip().lower()
            if ch not in ("wechat", "alipay"):
                return self._send_json({"ok": False, "error": "渠道仅支持 wechat 或 alipay"}, 400)
            try:
                afen = int(round(float(body.get("amount_fen") or 0)))
            except (ValueError, TypeError):
                afen = 0
            if afen < 1 or afen > 100000:
                return self._send_json({"ok": False, "error": "请输入有效金额（分，1–100000）"}, 400)
            data_url = str(body.get("image_base64") or "").strip()
            if not data_url:
                return self._send_json({"ok": False, "error": "请选择要上传的定额收款码图片"}, 400)
            ext = "png"
            m_b64 = re.match(r"^data:image/(png|jpeg|jpg|webp);base64,(.+)$", data_url, re.I | re.S)
            if m_b64:
                ext = "jpg" if m_b64.group(1).lower() in ("jpeg", "jpg") else m_b64.group(1).lower()
                raw_b64 = m_b64.group(2)
            else:
                raw_b64 = data_url
            try:
                img_bytes = base64.b64decode(raw_b64, validate=True)
            except Exception:
                return self._send_json({"ok": False, "error": "图片 Base64 格式无效"}, 400)
            if len(img_bytes) < 200 or len(img_bytes) > 2 * 1024 * 1024:
                return self._send_json({"ok": False, "error": "图片大小需在 200B – 2MB 之间"}, 400)
            _PAY_QR_DIR.mkdir(parents=True, exist_ok=True)
            for old_ext in ("png", "jpg", "jpeg", "webp"):
                old_f = _PAY_QR_DIR / f"{ch}_{afen}.{old_ext}"
                if old_f.exists():
                    old_f.unlink()
            out_path = _PAY_QR_DIR / f"{ch}_{afen}.{ext}"
            out_path.write_bytes(img_bytes)
            return self._send_json({
                "ok": True,
                "filename": out_path.name,
                "url": f"./pay/{out_path.name}",
                "fixed_qrs": _list_fixed_pay_qrs(),
            })

        if path == "/api/admin/pay-qr/delete":
            ok, st_code, err = self._check_admin_auth(body)
            if not ok:
                return self._send_json({"ok": False, "error": err}, st_code)
            fname = Path(str(body.get("filename") or "")).name
            if not re.match(r"^(wechat|alipay)_\d+\.(png|jpg|jpeg|webp)$", fname, re.I):
                return self._send_json({"ok": False, "error": "仅允许删除定额收款码文件"}, 400)
            target = _PAY_QR_DIR / fname
            if target.is_file():
                target.unlink()
            return self._send_json({"ok": True, "fixed_qrs": _list_fixed_pay_qrs()})

        return self._send_json({"ok": False, "error": "API endpoint not found"}, 404)


def main():
    ap = argparse.ArgumentParser(description="Unipus Studio Web Console Server")
    ap.add_argument("--host", default=HOST)
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--mint-code", type=int, default=0, help="生成指定额度的卡密并退出")
    ap.add_argument("--count", type=int, default=1, help="配合 --mint-code 批量生成张数（最高 500）")
    ap.add_argument("--prefix", default="", help="配合 --mint-code 自定义卡密前缀（如 XY8 / TB1）")
    ap.add_argument("--note", default="", help="配合 --mint-code 批次备注（如 闲鱼整本第1批）")
    ap.add_argument("--export-file", default="", help="配合 --mint-code 将纯卡密一行一码写入文本文件")
    ap.add_argument("--list-codes", action="store_true", help="查看卡密库存与批次明细")
    ap.add_argument("--code-status", default="", choices=["", "unused", "used", "revoked"], help="配合 --list-codes 筛选状态")
    ap.add_argument("--batch", default="", help="配合 --list-codes 筛选批次号")
    ap.add_argument("--revoke-code", default="", help="作废指定未使用的卡密（用于买家退款）")
    ap.add_argument("--set-shop", action="store_true", help="配置闲鱼 / 拼多多 / 淘宝自动发货店铺链接")
    ap.add_argument("--xianyu-url", default=None, help="闲鱼商品或主页链接")
    ap.add_argument("--pdd-url", default=None, help="拼多多商品或店铺链接")
    ap.add_argument("--taobao-url", default=None, help="淘宝商品或店铺链接")
    ap.add_argument("--shop-note", default=None, help="购卡提示文案")
    ap.add_argument("--list-orders", action="store_true", help="查看最近订单（含待核对收款订单）")
    ap.add_argument("--approve-order", default="", help="手动确认收款订单并给对应账号到账")
    # 公告管理
    ap.add_argument("--list-notices", action="store_true", help="查看当前有效站点公告")
    ap.add_argument("--add-notice", default="", help="发布新公告标题（配合 --notice-body 与 --notice-level）")
    ap.add_argument("--notice-body", default="", help="公告正文内容")
    ap.add_argument("--notice-level", default="info", choices=["info", "ok", "warn"], help="公告级别")
    ap.add_argument("--del-notice", type=int, default=0, help="下线指定 ID 的公告")
    # 站长联系方式管理
    ap.add_argument("--set-contact", action="store_true", help="更新站长联系方式（配合 --email/--wechat/--qq/--qq-group/--hours/--contact-note）")
    ap.add_argument("--email", default=None, help="站长邮箱")
    ap.add_argument("--wechat", default=None, help="站长微信号")
    ap.add_argument("--qq", default=None, help="站长 QQ")
    ap.add_argument("--qq-group", default=None, help="交流 QQ 群")
    ap.add_argument("--hours", default=None, help="核销/服务时间")
    ap.add_argument("--contact-note", default=None, help="联系说明文字")
    # 充值页推广位管理
    ap.add_argument("--set-promo", type=int, default=0, help="编辑充值页推广位槽位编号（1 或 2）")
    ap.add_argument("--promo-title", default=None, help="推广位标题")
    ap.add_argument("--promo-desc", default=None, help="推广位简介")
    ap.add_argument("--promo-badge", default=None, help="推广位角标（如 推荐/赞助）")
    ap.add_argument("--promo-cta", default=None, help="按钮文字")
    ap.add_argument("--promo-url", default=None, help="跳转外链 URL（留空则点击弹出联系站长）")
    ap.add_argument("--promo-enabled", type=int, default=None, choices=[0, 1], help="1 启用 / 0 隐藏")
    # 故障工单管理
    ap.add_argument("--list-reports", action="store_true", help="查看用户提交的故障上报工单")
    ap.add_argument("--resolve-report", type=int, default=0, help="将指定编号的故障工单标记为已处理")
    # 免签通知调试
    ap.add_argument("--show-notify-secret", action="store_true", help="查看免签收款通知 Webhook 密钥")
    ap.add_argument("--simulate-notify", type=int, default=0, help="模拟收到指定金额（分）的收款通知并尝试自动核销")
    ap.add_argument("--notify-channel", default="alipay", choices=["alipay", "wechat"], help="配合 --simulate-notify 指定渠道")
    args = ap.parse_args()

    init_app_db()

    if args.show_notify_secret:
        print(NOTIFY_SECRET)
        return

    if args.simulate_notify > 0:
        res = _process_pay_notify(args.notify_channel, args.simulate_notify, f"[CLI模拟] 收款 ¥{args.simulate_notify/100:.2f}", "127.0.0.1", dedup_hint=f"cli_{secrets.token_hex(4)}")
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.list_reports:
        conn = open_app_db()
        rows = conn.execute(
            "SELECT id, username, category, job_id, user_contact, detail, status, created_at "
            "FROM issue_reports ORDER BY id DESC LIMIT 30"
        ).fetchall()
        conn.close()
        if not rows:
            print("当前暂无故障上报工单。")
            return
        for r in rows:
            print(f"#{r['id']} [{r['status']}] [{r['category']}] 用户:{r['username']} 单号:{r['job_id'] or '-'} 联系:{r['user_contact'] or '-'} ({r['created_at']})\n    {r['detail']}")
        return

    if args.resolve_report > 0:
        conn = open_app_db()
        conn.execute("UPDATE issue_reports SET status='resolved' WHERE id=?", (args.resolve_report,))
        conn.commit()
        conn.close()
        print(f"✅ 故障工单 #{args.resolve_report} 已标记为 resolved")
        return

    if args.list_notices:
        conn = open_app_db()
        rows = conn.execute("SELECT id, level, title, content, active, created_at FROM announcements ORDER BY id DESC LIMIT 20").fetchall()
        conn.close()
        for r in rows:
            st = "展示中" if r["active"] else "已下线"
            print(f"#{r['id']} [{st}][{r['level']}] {r['title']} ({r['created_at']})\n    {r['content']}")
        return

    if args.add_notice:
        conn = open_app_db()
        cur = conn.execute(
            "INSERT INTO announcements (title, content, level, pinned, active, created_at) VALUES (?, ?, ?, 1, 1, ?)",
            (args.add_notice.strip(), (args.notice_body or args.add_notice).strip(), args.notice_level, now_iso()),
        )
        nid = cur.lastrowid
        conn.commit()
        conn.close()
        print(f"✅ 公告 #{nid} 已发布：{args.add_notice.strip()}")
        return

    if args.del_notice > 0:
        conn = open_app_db()
        conn.execute("UPDATE announcements SET active=0 WHERE id=?", (args.del_notice,))
        conn.commit()
        conn.close()
        print(f"✅ 公告 #{args.del_notice} 已下线")
        return

    if args.set_contact:
        conn = open_app_db()
        row = conn.execute("SELECT value_json FROM site_config WHERE key='contact'").fetchone()
        data = json.loads(row["value_json"]) if row else {}
        mapping = {
            "email": args.email,
            "wechat": args.wechat,
            "qq": args.qq,
            "qq_group": args.qq_group,
            "hours": args.hours,
            "note": args.contact_note,
        }
        for k, v in mapping.items():
            if v is not None:
                data[k] = v.strip()
        conn.execute(
            "INSERT OR REPLACE INTO site_config (key, value_json, updated_at) VALUES ('contact', ?, ?)",
            (json.dumps(data, ensure_ascii=False), now_iso()),
        )
        conn.commit()
        conn.close()
        print("✅ 站长联系方式已更新：", json.dumps(data, ensure_ascii=False))
        return

    if args.set_promo > 0:
        conn = open_app_db()
        row = conn.execute("SELECT value_json FROM site_config WHERE key='promos'").fetchone()
        promos = json.loads(row["value_json"]) if row else []
        target = next((p for p in promos if int(p.get("slot", 0)) == args.set_promo), None)
        if not target:
            target = {"slot": args.set_promo, "enabled": True, "badge": "合作推广", "title": "", "desc": "", "cta": "了解详情", "url": ""}
            promos.append(target)
        if args.promo_title is not None:
            target["title"] = args.promo_title.strip()
        if args.promo_desc is not None:
            target["desc"] = args.promo_desc.strip()
        if args.promo_badge is not None:
            target["badge"] = args.promo_badge.strip()
        if args.promo_cta is not None:
            target["cta"] = args.promo_cta.strip()
        if args.promo_url is not None:
            target["url"] = args.promo_url.strip()
        if args.promo_enabled is not None:
            target["enabled"] = bool(args.promo_enabled)
        promos.sort(key=lambda x: int(x.get("slot", 0)))
        conn.execute(
            "INSERT OR REPLACE INTO site_config (key, value_json, updated_at) VALUES ('promos', ?, ?)",
            (json.dumps(promos, ensure_ascii=False), now_iso()),
        )
        conn.commit()
        conn.close()
        print(f"✅ 充值页推广位 #{args.set_promo} 已更新：", json.dumps(target, ensure_ascii=False))
        return

    if args.list_orders:
        conn = open_app_db()
        rows = conn.execute(
            "SELECT o.order_no, u.username, o.plan_name, o.amount_fen, o.credits, o.channel, o.status, o.created_at "
            "FROM orders o LEFT JOIN site_users u ON u.id = o.site_user_id ORDER BY o.created_at DESC LIMIT 20"
        ).fetchall()
        conn.close()
        for r in rows:
            print(f"{r['order_no']} | {r['username'] or '-'} | {r['plan_name']} | ¥{r['amount_fen']/100:.2f} (+{r['credits']}单元) | {r['status']} | {r['created_at']}")
        return

    if args.approve_order:
        ono = args.approve_order.strip()
        conn = open_app_db()
        orow = conn.execute("SELECT * FROM orders WHERE order_no=?", (ono,)).fetchone()
        if not orow:
            print(f"订单不存在：{ono}")
            return
        if orow["status"] == "paid":
            print(f"订单 {ono} 已经到账，无需重复操作")
            return
        ts = now_iso()
        conn.execute("UPDATE orders SET status='paid', paid_at=? WHERE order_no=?", (ts, ono))
        if orow["site_user_id"]:
            conn.execute("UPDATE site_users SET credits = credits + ?, updated_at=? WHERE id=?", (orow["credits"], ts, orow["site_user_id"]))
        conn.commit()
        conn.close()
        print(f"✅ 订单 {ono} 已确认收款，已到账 +{orow['credits']} 单元！")
        return

    if args.set_shop:
        conn = open_app_db()
        row = conn.execute("SELECT value_json FROM site_config WHERE key='shop'").fetchone()
        shop = json.loads(row["value_json"]) if row else {"enabled": True}
        if args.xianyu_url is not None:
            shop["xianyu_url"] = args.xianyu_url.strip()
        if args.pdd_url is not None:
            shop["pdd_url"] = args.pdd_url.strip()
        if args.taobao_url is not None:
            shop["taobao_url"] = args.taobao_url.strip()
        if args.shop_note is not None:
            shop["note"] = args.shop_note.strip()
        conn.execute(
            "INSERT OR REPLACE INTO site_config (key, value_json, updated_at) VALUES ('shop', ?, ?)",
            (json.dumps(shop, ensure_ascii=False), now_iso()),
        )
        conn.commit()
        conn.close()
        print("✅ 店铺购卡配置已更新：", json.dumps(shop, ensure_ascii=False))
        return

    if args.revoke_code:
        c = normalize_card_code(args.revoke_code)
        conn = open_app_db()
        cur = conn.execute("UPDATE redeem_codes SET status='revoked' WHERE code=? AND status='unused'", (c,))
        conn.commit()
        conn.close()
        print(f"✅ 卡密 {c} 已作废（影响 {cur.rowcount} 条）" if cur.rowcount else f"⚠️ 未找到未使用状态的卡密 {c}")
        return

    if args.list_codes:
        conn = open_app_db()
        inv = conn.execute(
            "SELECT credits, SUM(CASE WHEN status='unused' THEN 1 ELSE 0 END) AS u, "
            "SUM(CASE WHEN status='used' THEN 1 ELSE 0 END) AS d, "
            "SUM(CASE WHEN status='revoked' THEN 1 ELSE 0 END) AS r "
            "FROM redeem_codes GROUP BY credits ORDER BY credits ASC"
        ).fetchall()
        print("=== 卡密库存汇总 ===")
        for x in inv:
            print(f"  {x['credits']} 单元卡 | 未用:{x['u']} | 已用:{x['d']} | 作废:{x['r']}")
        where = ["1=1"]
        params = []
        if args.code_status:
            where.append("status=?")
            params.append(args.code_status)
        if args.batch:
            where.append("batch_id=?")
            params.append(args.batch)
        rows = conn.execute(
            f"SELECT code, credits, status, batch_id, note, created_at FROM redeem_codes "
            f"WHERE {' AND '.join(where)} ORDER BY created_at DESC LIMIT 50",
            params,
        ).fetchall()
        conn.close()
        print("=== 最近卡密明细（最多 50 条）===")
        for r in rows:
            print(f"  {r['code']} | {r['credits']}单元 | {r['status']} | 批次:{r['batch_id'] or '-'} | {r['note'] or '-'}")
        return

    if args.mint_code > 0:
        res = mint_card_batch(
            credits=args.mint_code,
            count=args.count,
            prefix=args.prefix,
            note=args.note,
        )
        if args.export_file:
            Path(args.export_file).write_text(res["export_text"] + "\n", encoding="utf-8")
            print(f"✅ 已生成批次 {res['batch_id']}（{res['count']} 张 × {res['credits']} 单元），纯卡密已导出至 {args.export_file}")
        else:
            print(f"# 批次 {res['batch_id']} | {res['plan_name']} | 共 {res['count']} 张（以下可直接复制粘贴至闲鱼/淘宝自动发货）")
            print(res["export_text"])
        return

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
