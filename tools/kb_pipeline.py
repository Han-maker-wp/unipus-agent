#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""知识库并发转录流水线（微信答案文章 → 图片 → OCR 文本）。

三个子命令，可单独/重复执行（全部断点续跑，可安全并发）：

  python tools/kb_pipeline.py fetch --src .cache/urls.json [--only jz1] [--workers 5]
      抓取每单元文章 HTML（微信 UA + chksm 直取；无 chksm 必被 wappoc 拦），
      解析正文图片清单，下载到 .cache/src/<书代号>/u<N>/001.jpg …

  python tools/kb_pipeline.py ocr   --src .cache/urls.json [--only jz1] [--workers 5]
      多进程 RapidOCR 识别每单元图片，按页合并到 .cache/src/<书代号>/u<N>/ocr.txt

  python tools/kb_pipeline.py status --src .cache/urls.json
      打印各书各单元的「HTML / 图片 / OCR」进度

源清单格式（.cache/urls.json，JSON）：
  {"books": {"<书代号>": {"name": "书名", "series": "系列目录",
                           "units": {"1": "<带 sn/chksm 的 mp.weixin.qq.com 链接>", ...}}}}
  可另放 .cache/urls_extra.json（同结构，只含部分单元的补充链接），自动合并。

经验（2026-12 实测）：
  - 微信文章 URL 必须带 `chksm` 参数；去掉 chksm 的链接一律跳到 wappoc 验证页。
  - 用「微信 Android UA」抓取可直接拿到完整 HTML（含 `#js_content`），本机 IP 无需 cookie。
  - 正文多为整页扫描图（原始尺寸 ~794x1123，即教师用书 PDF 每页一图），RapidOCR
    原尺寸识别准确率高于放大 2x（放大反而漏行）。
"""
import argparse
import concurrent.futures as cf
import html as H
import json
import os
import random
import re
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / ".cache" / "src"

WX_UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Version/4.0 Chrome/116.0.0.0 Mobile Safari/537.36 "
         "XWEB/1160065 MMWEBSDK/20231202 MicroMessenger/8.0.47.2560(0x28002F35) "
         "WeChat/arm64 Weixin NetType/WIFI Language/zh_CN ABI/arm64")
IMG_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


# ---------------------------------------------------------------- 源清单

def load_sources(src_path: str) -> dict:
    """读取源清单，并合并同目录的 urls_extra.json（如有）。"""
    path = Path(src_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    extra = path.parent / "urls_extra.json"
    if extra.exists():
        try:
            more = json.loads(extra.read_text(encoding="utf-8"))
        except Exception:
            more = {}
        for book, units in more.items():
            if not isinstance(units, dict):
                continue
            b = data["books"].setdefault(book, {"name": book, "series": "", "units": {}})
            for u, url in units.items():
                if url and str(u) not in b["units"]:
                    b["units"][str(u)] = url
    return data["books"]


def select_books(books: dict, only: str) -> dict:
    if not only:
        return books
    keys = [k for k in only.split(",") if k]
    return {k: v for k, v in books.items() if k in keys}


# ---------------------------------------------------------------- 抓取

def _get(url: str, ua: str, referer: str = "", timeout: int = 40) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": ua,
        "Referer": referer or "https://mp.weixin.qq.com/",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def parse_article(page: str):
    """从微信文章 HTML 解析标题与正文图片列表。返回 (title, [img_url]) 或抛错。"""
    m = re.search(r'<h1[^>]*id="activity-name"[^>]*>(.*?)</h1>', page, re.S)
    title = H.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else ""
    j = page.find('id="js_content"')
    if j < 0:
        raise ValueError("缺少 #js_content（验证页或文章已删）")
    seg = page[j:j + 800_000]
    for mark in ('id="js_pc_qr_code"', 'id="js_tags"', "js_article_bottom", "rich_media_tool"):
        p = seg.find(mark)
        if p > 500:
            seg = seg[:p]
            break
    imgs, seen = [], set()
    for u in re.findall(r'data-src="([^"]+)"', seg):
        u = H.unescape(u).replace("&amp;", "&")
        if "mmbiz.qpic.cn" not in u or "wx_fmt=svg" in u or "wx_fmt=gif" in u:
            continue
        # 同一图片的 640 缩略版与原始版可能同时出现，按路径去重
        key = u.split("?")[0]
        if key in seen:
            continue
        seen.add(key)
        imgs.append(u)
    return title, imgs


def fetch_unit(book_code: str, unit: str, url: str, workers: int = 8) -> dict:
    """抓一篇文章 + 下载其全部图片。返回元信息 dict。"""
    out = CACHE / book_code
    udir = out / f"u{unit}"
    udir.mkdir(parents=True, exist_ok=True)
    meta_path = out / f"u{unit}.json"
    html_path = out / f"u{unit}.html"

    meta = {}
    if meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    imgs = meta.get("images") or []
    need_html = (not html_path.exists()) or (not meta.get("images"))
    if need_html:
        last = None
        for attempt in range(3):
            try:
                page = _get(url, WX_UA).decode("utf-8", errors="replace")
                title, imgs = parse_article(page)
                html_path.write_text(page, encoding="utf-8")
                meta = {"unit": int(unit), "url": url, "title": title, "images": imgs}
                meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
                break
            except Exception as e:  # 验证页/网络抖动 → 退避重试
                last = e
                time.sleep(2.5 * (attempt + 1) + random.random())
        else:
            raise RuntimeError(f"{book_code} u{unit} 抓取失败：{last}")

    # 下载缺失图片（文件名 001.jpg…；<1KB 视为校验页，重试）
    def dl(i_u):
        i, u = i_u
        dst = udir / f"{i:03d}.jpg"
        if dst.exists() and dst.stat().st_size > 1024:
            return True
        for attempt in range(3):
            try:
                data = _get(u, IMG_UA, referer="https://mp.weixin.qq.com/", timeout=30)
                if len(data) > 1024:
                    dst.write_bytes(data)
                    return True
            except Exception:
                time.sleep(1.5 * (attempt + 1))
        return False

    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        ok = list(ex.map(dl, enumerate(imgs, 1)))
    meta["downloaded"] = sum(ok)
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return meta


def cmd_fetch(args):
    books = select_books(load_sources(args.src), args.only)
    jobs = [(b, u, url) for b, v in books.items() for u, url in v["units"].items() if url]
    print(f"[fetch] {len(jobs)} 篇（并发 {args.workers}）")
    # 文章之间节流：同 IP 连续请求控制在 ~1.5s/篇
    with cf.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {}
        for b, u, url in jobs:
            futs[ex.submit(fetch_unit, b, u, url)] = (b, u)
            time.sleep(args.delay)
        for f in cf.as_completed(futs):
            b, u = futs[f]
            try:
                m = f.result()
                print(f"  ✅ {b} u{u}: {m.get('title', '')[:40]} · 图 {m.get('downloaded', 0)}/{len(m.get('images', []))}")
            except Exception as e:
                print(f"  ❌ {b} u{u}: {e}")


# ---------------------------------------------------------------- OCR

_OCR = None


def _get_ocr():
    """懒加载 RapidOCR，并把 onnxruntime 会话线程钉死（默认吃满全部核 → 多进程互相 thrash）。"""
    global _OCR
    if _OCR is not None:
        return _OCR
    import onnxruntime as ort
    n_threads = int(os.environ.get("OCR_THREADS", "2"))
    orig_init = ort.InferenceSession.__init__

    def _init(self, *a, **k):
        so = k.get("sess_options")
        if so is None:
            so = ort.SessionOptions()
            k["sess_options"] = so
        so.intra_op_num_threads = n_threads
        so.inter_op_num_threads = 1
        orig_init(self, *a, **k)

    ort.InferenceSession.__init__ = _init
    from rapidocr_onnxruntime import RapidOCR
    _OCR = RapidOCR()
    return _OCR


def _ocr_image(path):
    ocr = _get_ocr()
    res, _ = ocr(str(path))
    return [r[1] for r in res] if res else []


def ocr_unit(book_code: str, unit: str) -> str:
    """OCR 一个单元全部图片 → ocr.txt（页间用 ===== PAGE k ===== 分隔）。"""
    # 注意：必须在 import onnxruntime 之前设线程数；OCR 用 spawn 子进程跑（fork 后加载
    # onnxruntime 会死锁），每进程限 2 线程避免 N 进程互抢 16 核导致比单进程还慢。
    os.environ.setdefault("OMP_NUM_THREADS", "2")
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "2")
    udir = CACHE / book_code / f"u{unit}"
    out = udir / "ocr.txt"
    if out.exists() and out.stat().st_size > 200:
        return f"skip {out.name}"
    imgs = sorted(udir.glob("[0-9][0-9][0-9].jpg"))
    if not imgs:
        return "no images"
    pages = []
    for i, p in enumerate(imgs, 1):
        lines = _ocr_image(p)
        pages.append(f"===== PAGE {int(p.stem)} =====\n" + "\n".join(lines))
        if i % 6 == 0 or i == len(imgs):
            print(f"  … {book_code} u{unit} {i}/{len(imgs)}", flush=True)
    out.write_text("\n\n".join(pages) + "\n", encoding="utf-8")
    return f"{len(imgs)} 页 → {out}"


def cmd_ocr(args):
    import multiprocessing as mp
    books = select_books(load_sources(args.src), args.only)
    jobs = []
    for b, v in books.items():
        for u in v["units"]:
            udir = CACHE / b / f"u{u}"
            if (udir / "ocr.txt").exists() and (udir / "ocr.txt").stat().st_size > 200:
                continue
            if list(udir.glob("[0-9][0-9][0-9].jpg")):
                jobs.append((b, u))
    print(f"[ocr] 待识别 {len(jobs)} 个单元（进程数 {args.workers}）", flush=True)
    if not jobs:
        return
    mp_ctx = mp.get_context("spawn")   # fork 后加载 onnxruntime 会卡死，必须 spawn
    with cf.ProcessPoolExecutor(max_workers=args.workers, mp_context=mp_ctx) as ex:
        futs = {ex.submit(ocr_unit, b, u): (b, u) for b, u in jobs}
        for f in cf.as_completed(futs):
            b, u = futs[f]
            try:
                print(f"  ✅ {b} u{u}: {f.result()}", flush=True)
            except Exception as e:
                print(f"  ❌ {b} u{u}: {e}", flush=True)


# ---------------------------------------------------------------- 状态

def cmd_status(args):
    books = select_books(load_sources(args.src), args.only)
    print(f"{'书':<8}{'单元':<6}{'HTML':<6}{'图片':<12}{'OCR'}")
    for b, v in books.items():
        for u in sorted(v["units"], key=int):
            d = CACHE / b / f"u{u}"
            html_ok = "✓" if (CACHE / b / f"u{u}.html").exists() else "-"
            n_img = len(list(d.glob("[0-9][0-9][0-9].jpg"))) if d.exists() else 0
            ocr = d / "ocr.txt"
            ocr_info = f"{ocr.stat().st_size}B" if ocr.exists() else "-"
            print(f"{b:<8}u{u:<5}{html_ok:<6}{n_img:<12}{ocr_info}")


def main():
    ap = argparse.ArgumentParser(description="知识库并发转录流水线")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("fetch", "ocr", "status"):
        p = sub.add_parser(name)
        p.add_argument("--src", default=str(ROOT / ".cache" / "urls.json"))
        p.add_argument("--only", default="", help="只处理这些书代号，逗号分隔")
        if name != "status":
            p.add_argument("--workers", type=int, default=5)
        if name == "fetch":
            p.add_argument("--delay", type=float, default=1.2, help="每篇之间的间隔秒数")
    args = ap.parse_args()
    {"fetch": cmd_fetch, "ocr": cmd_ocr, "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    main()
