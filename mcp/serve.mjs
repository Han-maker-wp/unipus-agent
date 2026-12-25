// serve.mjs — 常驻本地驱动：浏览器只启动一次，通过 127.0.0.1:8791 接收指令
// 复用 unipus-mcp 的 helpers，等价于 mcp__unipus__* 工具集
import http from "node:http";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { join as pjoin } from "node:path";
import { chromium } from "playwright-core";
import {
  PROFILE_DIR, COURSE_MGMT, SKILL_ROOT, scriptFn, sleep, jitter,
  persistSessionCookies, clickByText, closeKnownDialog, waitNavigated, extractReady, switchUnit,
} from "./lib/helpers.js";

const PORT = Number(process.env.UNIPUS_PORT || 8791);
let ctx = null, page = null, lastDetailUrl = null;

function attachLogs(pg) {
  pg.on("requestfailed", (r) => {
    const f = r.failure();
    console.error("[reqfail]", r.url().slice(0, 150), "::", f ? f.errorText : "?");
  });
  pg.on("console", (m) => {
    if (m.type() === "error") console.error("[console]", m.text().slice(0, 400));
  });
}

async function ensureBrowser() {
  if (ctx && page && !page.isClosed()) return page;
  const fakeMic = process.env.UNIPUS_FAKE_MIC === "1";
  const isHeadless = process.env.UNIPUS_HEADLESS === "1";
  const baseArgs = [
    "--window-size=1380,900",
    "--disable-blink-features=AutomationControlled",
    "--lang=zh-CN",
    ...(fakeMic ? ["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"] : []),
  ];
  if (isHeadless) {
    const candidates = [
      process.env.UNIPUS_CHROME_PATH,
      "/usr/bin/chromium",
      "/usr/bin/chromium-browser",
      "/usr/bin/google-chrome",
    ].filter(Boolean);
    const executablePath = candidates.find((p) => existsSync(p));
    ctx = await chromium.launchPersistentContext(PROFILE_DIR, {
      ...(executablePath ? { executablePath } : {}),
      headless: true,
      viewport: { width: 1380, height: 900 },
      locale: "zh-CN",
      userAgent:
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
      args: [
        ...baseArgs,
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--disable-software-rasterizer",
        "--no-first-run",
        "--no-default-browser-check",
      ],
    });
  } else {
    const launch = (channel) => chromium.launchPersistentContext(PROFILE_DIR, {
      channel, headless: false, viewport: null,
      args: baseArgs,
    });
    try { ctx = await launch("chrome"); } catch (e) { console.error("chrome fail, try edge:", e.message); ctx = await launch("msedge"); }
  }
  if (process.env.UNIPUS_FAKE_MIC === "1") {
    try { await ctx.grantPermissions(["microphone"], { origin: "https://ucontent.unipus.cn" }); } catch (e) { console.error("[mic] grantPermissions:", e.message); }
  }
  ctx.on("page", (p) => { page = p; attachLogs(p); });
  page = ctx.pages()[0] || (await ctx.newPage());
  attachLogs(page);
  // 原生对话框（如离开页面确认）会自动挂住页面 —— 一律自动接受
  ctx.on("page", (pg) => pg.on("dialog", (d) => d.accept().catch(() => {})));
  page.on("dialog", (d) => d.accept().catch(() => {}));
  return page;
}
async function goto(url) {
  const p = await ensureBrowser();
  await p.goto(url, { waitUntil: "domcontentloaded", timeout: 30000 });
  if (/resource-detail/.test(url)) lastDetailUrl = url;
  await sleep(jitter(1200));
  return p;
}
async function setWindowState(p, state) {
  try {
    const cdp = await p.context().newCDPSession(p);
    const { windowId } = await cdp.send("Browser.getWindowForTarget");
    const b = await cdp.send("Browser.getWindowBounds", { windowId });
    if (state === "normal" && b.windowState === "minimized") {
      await cdp.send("Browser.setWindowBounds", { windowId, windowState: "normal", left: b.left, top: b.top, width: b.width || 1380, height: b.height || 900 });
    } else {
      await cdp.send("Browser.setWindowBounds", { windowId, windowState: state });
    }
    return true;
  } catch (e) { return false; }
}

async function handle(cmd, q, body) {
  switch (cmd) {
    case "status": {
      const p = await goto(COURSE_MGMT);
      const url = p.url();
      const loggedIn = !url.includes("sso.unipus.cn");
      if (loggedIn) await persistSessionCookies(ctx);
      return { loggedIn, url, title: await p.title() };
    }
    case "courses": {
      const p = await goto(COURSE_MGMT);
      if (p.url().includes("sso.unipus.cn")) return { loggedIn: false, url: p.url() };
      for (let i = 0; i < 24; i++) {
        const cnt = await p.evaluate(() => document.querySelectorAll(".ant-card").length).catch(() => 0);
        if (cnt > 0) break;
        await sleep(500);
      }
      await sleep(jitter(600));
      return { loggedIn: true, data: await p.evaluate(scriptFn("list_courses.js")) };
    }
    case "open-course": {
      const p = await goto(COURSE_MGMT);
      // 等待课程卡片异步渲染完成（冷启登录后实测可能需 3~10s）
      for (let i = 0; i < 30; i++) {
        const cnt = await p.evaluate(() => document.querySelectorAll(".ant-card").length).catch(() => 0);
        if (cnt > 0) break;
        await sleep(500);
      }
      const prevUrl = p.url();
      const nth = Number(q.index || 0);
      const tag = "data-unipus-course-" + Date.now();
      const matched = await p.evaluate(({ book, nth, tag }) => {
        const clean = (s) => (s || "").replace(/\s+/g, " ").trim();
        const norm = (s) => clean(s).replace(/\s+/g, "").toLowerCase();
        const want = norm(book);
        const nodes = [...document.querySelectorAll(".course-name p, .course-name")];
        const cards = [];
        const seen = new Set();
        for (const n of nodes) {
          const card = n.closest(".ant-card");
          if (!card || seen.has(card)) continue;
          const t = clean(n.innerText);
          if (t && norm(t).includes(want)) {
            seen.add(card);
            cards.push({ card, t });
          }
        }
        if (!cards.length) return null;
        const pick = cards[Math.min(nth, cards.length - 1)];
        const expired = /已过期/.test(clean(pick.card.innerText));
        pick.card.setAttribute(tag, "1");
        return { title: pick.t, total: cards.length, expired };
      }, { book: q.book || "", nth, tag });
      if (!matched) return { ok: false, reason: "未找到教材名", book: q.book };
      if (matched.expired) {
        await p.evaluate((t) => document.querySelector(`[${t}]`)?.removeAttribute(t), tag).catch(() => {});
        return { ok: false, reason: "该教程已过期（需先在网页端激活）", matched, url: p.url() };
      }
      const existingPages = new Set(ctx.pages());
      const loc = p.locator(`[${tag}]`).first();
      try { await loc.scrollIntoViewIfNeeded(); await sleep(300); await loc.click({ timeout: 4000 }); }
      catch { await p.evaluate((t) => document.querySelector(`[${t}]`)?.click(), tag).catch(() => {}); }
      await p.evaluate((t) => document.querySelector(`[${t}]`)?.removeAttribute(t), tag).catch(() => {});
      const nav = await waitNavigated(ctx, p, { prevUrl, existingPages, ms: 10000 });
      if (!nav) return { ok: false, reason: "点击课程卡片后未跳转", matched, url: p.url() };
      page = nav.page;
      await sleep(jitter(1200));
      await closeKnownDialog(page);
      if (/resource-detail/.test(page.url())) lastDetailUrl = page.url();
      return { ok: true, matched, url: page.url(), newTab: !!nav?.newTab };
    }
    case "units-info": {
      const p = await ensureBrowser();
      if (!p.url().includes("resource-detail")) return { ok: false, reason: "当前不在教程详情页", url: p.url() };
      const units = await p.evaluate(() => {
        const clean = (s) => (s || "").replace(/\s+/g, " ").trim();
        const tabs = [...document.querySelectorAll("[class*=tabItemContainer], [role=tab]")];
        const out = [];
        const seen = new Set();
        for (const t of tabs) {
          if (t.offsetParent === null) continue;
          const txt = clean(t.innerText);
          const m = txt.match(/^Unit\s*(\d+)\b(.*)$/i);
          if (!m) continue;
          const num = Number(m[1]);
          if (seen.has(num)) continue;
          seen.add(num);
          out.push({ unit: num, label: txt });
        }
        return out.sort((a, b) => a.unit - b.unit);
      });
      return { ok: true, units };
    }
    case "tasks": {
      const p = await ensureBrowser();
      if (!p.url().includes("resource-detail")) return { ok: false, reason: "当前不在教程详情页", url: p.url() };
      if (q.unit) {
        const sw = await switchUnit(p, Number(q.unit));
        if (!sw.ok) return { ok: false, reason: `切到 Unit ${q.unit} 失败` };
        await sleep(jitter(900));
      }
      return { ok: true, url: p.url(), data: await p.evaluate(scriptFn("list_tasks_v2.js")) };
    }
    case "open-task": {
      const p = await ensureBrowser();
      if (q.hash) {
        const base = p.url().split("#")[0];
        const np = await goto(base + "#" + q.hash);
        await sleep(jitter(1800));
        const dc = await closeKnownDialog(np);
        page = np;
        return { ok: true, url: np.url(), dialogClosed: dc };
      }
      if (!p.url().includes("resource-detail")) return { ok: false, reason: "请先进入教程详情页", url: p.url() };
      const prevUrl = p.url();
      let clicked = await clickByText(p, q.title, { exact: true });
      let nav = clicked ? await waitNavigated(ctx, p, { prevUrl, ms: 10000 }) : null;
      if (!nav) { clicked = await clickByText(p, q.title, { exact: true, mode: "js" }); nav = clicked ? await waitNavigated(ctx, p, { prevUrl, ms: 10000 }) : null; }
      if (!nav) return { ok: false, reason: "点击后未跳转（UI/JS 均无效）" };
      page = nav.page;
      await sleep(jitter(1200));
      const dc = await closeKnownDialog(page);
      return { ok: true, url: page.url(), newTab: nav.newTab, dialogClosed: dc };
    }
    case "login": {
      const username = body?.username, password = body?.password;
      const p = await ensureBrowser();
      if (!p.url().includes("sso.unipus.cn")) return { needLogin: false, url: p.url(), note: "当前不在 SSO 页" };
      await setWindowState(p, "normal");
      const user = p.getByRole("textbox", { name: /手机号|用户名|邮箱/ }).first();
      if ((await user.count()) === 0) {
        const snap = await p.evaluate(() => (document.body.innerText || "").slice(0, 400));
        return { needHuman: true, reason: "登录页结构不符", url: p.url(), snap };
      }
      await user.fill(username); await sleep(jitter(600));
      await p.getByRole("textbox", { name: "密码" }).first().fill(password); await sleep(jitter(600));
      const agree = p.getByRole("checkbox", { name: /已阅读并同意/ });
      if ((await agree.count()) >= 1 && !(await agree.first().isChecked())) await agree.first().check().catch(() => {});
      await sleep(jitter(500));
      await p.getByRole("button", { name: "登录" }).first().click();
      await sleep(3500);
      const url = p.url();
      const bodyText0 = await p.evaluate(() => (document.body.innerText || "").slice(0, 400));
      const needHuman = url.includes("sso.unipus.cn") && /拖动滑块|验证码|安全验证/.test(bodyText0);
      if (!url.includes("sso.unipus.cn")) await persistSessionCookies(ctx);
      return { loggedIn: !url.includes("sso.unipus.cn"), needHuman, url, bodyText0 };
    }
    case "click-row": {
      const p = await ensureBrowser();
      const { title, unit, section } = q;
      const nth = Number(q.nth || 0);
      const tag = "data-unipus-row-" + Date.now();
      const lookup = ({ title, section, nth, tag }) => {
        const clean = (s) => (s || "").replace(/\s+/g, " ").trim();
        const cs = [...document.querySelectorAll("div[class*=courseDetailNodeCollapseContainer]")];
        const scope = cs.find((c) => c.offsetParent !== null) || cs[0] || document;
        const hits = [];
        // 同时兼容 ucontent（taskItemContainer）与 iPublish（nodeItemContainer/nodeNameContainer）
        const rows = [...scope.querySelectorAll("div[class*=taskItemContainer], div[class*=nodeItemContainer]")];
        for (const r of rows) {
          if (r.offsetParent === null) continue;
          const panel = r.closest("[class*=nodePanel]");
          const secHeader = clean(panel?.querySelector(":scope > .ant-collapse-header")?.innerText || "");
          if (section) {
            const wantSec = section.toLowerCase();
            const wantNoNum = wantSec.replace(/^\d+-\d+\s*/, "").trim();
            const hdrLow = secHeader.toLowerCase();
            if (!hdrLow.includes(wantSec) && !(wantNoNum && hdrLow.includes(wantNoNum))) continue;
          }
          const nameEl = r.querySelector("[class*=taskTypeName], [class*=nodeTypeName]");
          if (nameEl && /disabledTheme/.test(nameEl.className || "")) continue;
          let t = nameEl ? clean(nameEl.innerText) : "";
          if (!t) {
            const inner = r.querySelector("div[class*=taskItemInnerLayout], div[class*=nodeItemInnerLayout]");
            t = clean((inner && inner.children[0] && inner.children[0].innerText) || "");
          }
          const textClean = t.replace(/(必修|选修)/g, "").trim();
          if (textClean === title.trim()) {
            const clickTarget = r.querySelector("[class*=nodeNameContainer]") || r;
            hits.push({ el: clickTarget, t: textClean, sec: secHeader });
          }
        }
        if (!hits.length) return null;
        const k = Math.min(nth, hits.length - 1);
        hits[k].el.setAttribute(tag, "1");
        return { t: hits[k].t, sec: hits[k].sec, total: hits.length, picked: k };
      };
      let found = null;
      for (let attempt = 0; attempt < 5 && !found; attempt++) {
        if (attempt > 0 && !/resource-detail/.test(p.url()) && lastDetailUrl) {
          await p.goto(lastDetailUrl, { waitUntil: "domcontentloaded", timeout: 30000 }).catch(() => {});
          await sleep(1800);
        }
        if (unit) {
          const sw = await switchUnit(p, Number(unit));
          if (!sw.ok) {
            if (attempt === 4) return { ok: false, reason: `切到 Unit ${unit} 失败`, title, unit };
            await sleep(1200);
            continue;
          }
          await sleep(jitter(600));
        }
        found = await p.evaluate(lookup, { title, section: section || "", nth, tag });
        if (!found) await sleep(1300);
      }
      if (!found) return { ok: false, reason: "row not found", title, unit, section };
      const prevUrl = p.url();
      const existingPages = new Set(ctx.pages());
      const loc = p.locator(`[${tag}]`).first();
      try { await loc.scrollIntoViewIfNeeded(); await sleep(300); await loc.click({ timeout: 3000 }); }
      catch { await p.evaluate((t) => document.querySelector(`[${t}]`)?.click(), tag).catch(() => {}); }
      await p.evaluate((t) => document.querySelector(`[${t}]`)?.removeAttribute(t), tag).catch(() => {});
      const nav = await waitNavigated(ctx, p, { prevUrl, existingPages, ms: 12000 });
      page = nav ? nav.page : p;
      await sleep(jitter(1200));
      await closeKnownDialog(page);
      return { ok: true, found, url: page.url(), newTab: !!nav?.newTab };
    }
    case "extract": {
      const p = await ensureBrowser();
      // 检测 CAS 限流页（Forbidden: Login failed out of limit）
      if (p.url().includes("cas-auth/login")) {
        const casTxt = await p.evaluate(() => (document.body?.innerText || "").slice(0, 300)).catch(() => "");
        if (/Login failed out of limit|Forbidden/i.test(casTxt)) {
          return { ok: false, risk: true, reason: "ucontent CAS 票据短时限流（Login failed out of limit），请冷却 2-3 分钟后再试", url: p.url() };
        }
      }
      let data = null, dialogClosed = false;
      const deadline = Date.now() + 15000;
      while (Date.now() < deadline) {
        if (await closeKnownDialog(p)) {
          dialogClosed = true;
          await sleep(600);
        }
        const ipubFrame = p.frames().find((f) => f.url().includes("ipub.unipus.cn"));
        data = await p.evaluate(scriptFn("extract_questions_v2.js"));
        if (ipubFrame) {
          data.ipubFrameUrl = ipubFrame.url();
          if (!data.questions.length) {
            try {
              const fdata = await ipubFrame.evaluate(scriptFn("extract_questions_v2.js"));
              if (fdata && fdata.questions && fdata.questions.length) {
                data = { ...fdata, url: p.url(), ipubFrameUrl: ipubFrame.url(), fromIpubFrame: true };
              }
            } catch {}
          }
        }
        if (data.questions.length || data.disabledFieldCount) break;
        await sleep(900);
      }
      return { ok: true, url: p.url(), dialogClosed, data };
    }
    case "raw-extract": {
      const p = await ensureBrowser();
      return { ok: true, url: p.url(), data: await p.evaluate(scriptFn("extract_questions.js")) };
    }
    case "nav": {
      const p = await goto(q.url);
      await sleep(jitter(1500));
      const dc = await closeKnownDialog(p);
      return { ok: true, url: p.url(), dialogClosed: dc };
    }
    case "click": {
      const p = await ensureBrowser();
      const ok = await clickByText(p, q.text, { exact: q.exact !== "0" });
      await sleep(jitter(700));
      return { ok, url: p.url() };
    }
    case "fill": {
      const answers = body?.answers || {};
      const dryRun = !!body?.dryRun;
      const p = await ensureBrowser();
      const ipubFrame = p.frames().find((f) => f.url().includes("ipub.unipus.cn"));
      let target = p;
      if (ipubFrame) {
        const mainCnt = await p.evaluate(() => document.querySelectorAll("div[class*=question-common-abs-choice], input[type=text], input:not([type]), textarea").length).catch(() => 0);
        if (mainCnt === 0) target = ipubFrame;
      }
      const results = [];
      const entries = Object.entries(answers).sort((a, b) => Number(a[0]) - Number(b[0]));
      for (const [idx, answer] of entries) {
        const r = await target.evaluate(scriptFn("fill_answers_v2.js"), { index: Number(idx), answer, dryRun });
        results.push({ index: Number(idx), ...r });
        if (!dryRun) await sleep(jitter(1600));
      }
      let verify = null;
      if (!dryRun) {
        const data = await target.evaluate(scriptFn("extract_questions_v2.js"));
        verify = data.questions.map((qq) => ({ no: qq.no, index: qq.index, type: qq.type, expected: answers[String(qq.index)] ?? null, actual: qq.value, ok: answers[String(qq.index)] != null && qq.value === answers[String(qq.index)] }));
      }
      return { results, verify, allOk: verify ? verify.every((v) => v.ok) : true };
    }
    case "submit": {
      const p = await ensureBrowser();
      await closeKnownDialog(p);
      const clicked = await clickByText(p, "提 交", { exact: true }) || await clickByText(p, "提交", { exact: true });
      if (!clicked) return { ok: false, reason: "未找到提交按钮" };
      await sleep(2000);
      let confirmClicked = false;
      for (const t of ["确 定", "确定"]) { if (await clickByText(p, t, { exact: true })) { confirmClicked = true; break; } }
      await sleep(3500);
      const data = await p.evaluate(scriptFn("extract_questions_v2.js"));
      await closeKnownDialog(p);
      const pageText = await p.evaluate(() => document.body.innerText.slice(0, 2500));
      return { ok: true, confirmClicked, hasSubmitAfter: data.hasSubmit, successSignal: /提交成功|已提交|恭喜|成绩|正确率|得分/.test(pageText), pageText: pageText.slice(0, 800) };
    }
    case "stay": {
      const minutes = Number(q.minutes || 1);
      const p = await ensureBrowser();
      await setWindowState(p, "normal");
      const end = Date.now() + minutes * 60000;
      let n = 0;
      while (Date.now() < end) { await sleep(Math.min(60000, end - Date.now())); n++; console.error(`[stay] 心跳 #${n} 剩余 ${Math.max(0, Math.round((end - Date.now()) / 60000))} 分钟`); }
      return { stayedMinutes: minutes, url: p.url() };
    }
    case "shot": {
      const p = await ensureBrowser();
      await setWindowState(p, "normal");
      const file = q.file || "shot.png";
      await p.screenshot({ path: file });
      return { ok: true, file, url: p.url() };
    }
    case "snapshot": {
      const p = await ensureBrowser();
      return { ok: true, url: p.url(), text: await p.locator("body").ariaSnapshot() };
    }
    case "pw": {
      // 通用 Playwright 动作序列（真实鼠标键盘）：{ops:[{op:"click",sel,nth}|{op:"type",text,delay}|{op:"press",key}|{op:"fill",sel,value}|{op:"evaluate",js}]}
      const p = await ensureBrowser();
      const ops = body?.ops || [];
      const out = [];
      for (const op of ops) {
        try {
          if (op.op === "click") { await p.locator(op.sel).nth(op.nth || 0).click({ timeout: op.timeout || 5000 }); out.push({ op: "click", ok: true }); }
          else if (op.op === "type") { await p.keyboard.type(op.text || "", { delay: op.delay || 60 }); out.push({ op: "type", ok: true }); }
          else if (op.op === "press") { await p.keyboard.press(op.key); out.push({ op: "press", ok: true }); }
          else if (op.op === "fill") { await p.locator(op.sel).nth(op.nth || 0).fill(op.value || ""); out.push({ op: "fill", ok: true }); }
          else if (op.op === "evaluate") { out.push({ op: "evaluate", ok: true, result: await p.evaluate(op.js) }); }
          else out.push({ op: op.op, ok: false, reason: "unknown" });
        } catch (e) { out.push({ op: op.op, ok: false, error: String(e.message || e).slice(0, 200) }); }
        await sleep(op.wait || jitter(500));
      }
      return { ok: true, out, url: p.url() };
    }
    case "frames": {
      const p = await ensureBrowser();
      return { ok: true, frames: p.frames().map((f) => ({ name: f.name(), url: f.url() })) };
    }
    case "feval": {
      // 在匹配 url 的 iframe 内求值（如新形态 iPublish 教材正文 ipub.unipus.cn）
      const p = await ensureBrowser();
      const match = q.match || body?.match || "ipub.unipus.cn";
      const fr = p.frames().find((f) => f.url().includes(match));
      if (!fr) return { ok: false, error: "frame not found", frames: p.frames().map((f) => f.url()) };
      const js = q.js ?? body?.js;
      const r = await fr.evaluate(js);
      return { ok: true, frameUrl: fr.url(), result: r };
    }
    case "eval": {
      const p = await ensureBrowser();
      const js = q.js ?? body?.js;
      const r = await p.evaluate(js);
      return { ok: true, url: p.url(), result: r };
    }
    case "window": {
      const p = await ensureBrowser();
      return { ok: await setWindowState(p, q.action === "show" ? "normal" : "minimized"), state: q.action };
    }
    case "kb": {
      const KB_DIR = pjoin(SKILL_ROOT, "knowledge");
      const hits = [];
      const walk = (dir) => {
        for (const name of readdirSync(dir)) {
          const full = pjoin(dir, name);
          if (statSync(full).isDirectory()) { walk(full); continue; }
          if (!name.endsWith(".md")) continue;
          if (q.book && !full.includes(q.book)) continue;
          readFileSync(full, "utf8").split("\n").forEach((line, i) => {
            if (line.includes(q.query)) hits.push({ file: full.slice(KB_DIR.length + 1), line: i + 1, text: line.trim().slice(0, 400) });
          });
        }
      };
      walk(KB_DIR);
      return { total: hits.length, hits: hits.slice(0, Number(q.max || 60)) };
    }
    case "kb-rag": {
      const py = process.env.UNIPUS_PYTHON || "python3";
      const query = q.query ?? body?.query ?? "";
      if (!query) return { error: "missing query" };
      const args = [pjoin(SKILL_ROOT, "tools", "kb_rag.py"), "search", query, "--json", "--top", String(q.top || body?.top || 5)];
      const bk = q.book ?? body?.book;
      const ser = q.series ?? body?.series;
      const u = q.unit ?? body?.unit;
      const wb = q.wordBank ?? body?.wordBank;
      if (bk) args.push("--book", String(bk));
      if (ser) args.push("--series", String(ser));
      if (u != null && u !== "") args.push("--unit", String(u));
      if (wb) args.push("--word-bank", String(wb));
      if (q.full === "1" || body?.full) args.push("--full");
      const { stdout } = await promisify(execFile)(py, args, { cwd: SKILL_ROOT, maxBuffer: 8 * 1024 * 1024, timeout: 60000 });
      return JSON.parse(stdout.trim() || "{}");
    }
    case "quit": {
      try { await ctx?.close(); } catch {}
      setTimeout(() => process.exit(0), 300);
      return { ok: true, bye: true };
    }
    default: return { error: "unknown cmd", cmd };
  }
}

const server = http.createServer((req, res) => {
  const u = new URL(req.url, "http://127.0.0.1");
  const cmd = u.pathname.replace(/^\//, "") || u.searchParams.get("cmd");
  const q = Object.fromEntries(u.searchParams.entries());
  if (req.method === "GET" && u.pathname === "/ping") { res.end(JSON.stringify({ ok: true })); return; }
  let chunks = [];
  req.on("data", (c) => chunks.push(c));
  req.on("end", async () => {
    let body = null;
    if (chunks.length) { try { body = JSON.parse(Buffer.concat(chunks).toString("utf8")); } catch {} }
    try {
      const result = await handle(cmd, q, body);
      res.writeHead(200, { "content-type": "application/json; charset=utf-8" });
      res.end(JSON.stringify(result));
    } catch (e) {
      res.writeHead(500, { "content-type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({ error: e.stack || e.message }));
    }
  });
});
server.listen(PORT, "127.0.0.1", () => console.error(`[unipus-drive] listening on http://127.0.0.1:${PORT} headless=${process.env.UNIPUS_HEADLESS === "1"}`));
const shutdown = async () => {
  try { await ctx?.close(); } catch {}
  process.exit(0);
};
process.on("SIGTERM", shutdown);
process.on("SIGINT", shutdown);
