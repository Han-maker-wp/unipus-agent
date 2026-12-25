# 🎓 unipus-agent — 让 AI 替你完成 U校园作业

> **一个给 AI 用的 U校园（Unipus AI版）自动作答技能包**：内置 21 个系列 / 约 200 本教材的答案知识库，
> AI 自动定位作业 → 检索答案 → 三重核查 → 回填页面 → 挂机刷学习时长。
> 安全设计：**默认只填不提交**，每次都先问过你。

![License](https://img.shields.io/badge/license-MIT-green) ![Platform](https://img.shields.io/badge/platform-U%E6%A0%A1%E5%9B%ADAI%E7%89%88-blue) ![Textbooks](https://img.shields.io/badge/%E6%95%99%E6%9D%90%E8%A6%86%E7%96%96-21%E7%B3%BB%E5%88%97%2F200%E6%9C%AC-orange) ![AI Native](https://img.shields.io/badge/design-AI%20Native-9cf) ![Version](https://img.shields.io/badge/version-0.1.0-yellow)

## ✨ 它能做什么

| 能力 | 说明 |
| --- | --- |
| 🔍 **答案知识库** | 微信公开答案文章全量转录为 Markdown：新视野（三/四版）、新标准、新编（第四版）、新一代、思辨、现代大学英语、研究生英语等 21 系列，按「单元→小节→题号」组织，grep 即得 |
| 🧠 **RAG 检索（v2）** | `tools/kb_rag.py`：层级分块 + **SQLite FTS5 BM25F** 索引（纯标准库离线、毫秒级增量同步、支持词库加权与课程代码别名），`search` / MCP `unipus_kb_rag` / `/kb-rag` 同源 |
| 🤖 **通用自动作答脚本** | `tools/auto_solve.py`：直连本地 RAG 知识库与 `mcp/serve.mjs`，支持单页 `solve-page`、整单元巡航 `run-unit` 与离线自测 `solve-json --self-test`（11/11 通过），带置信度安全闸门 |
| 🌐 **Unipus Studio Web 控制台** | `web/`：Google Material Design 3 明暗双主题控制台（纯 Python 标准库 + SQLite，空闲 ~20MB 内存），支持一键拉取课程、单元区间、仅做必修过滤、单元学习时长保活、SSE 实时日志、本地 58 本书毫秒秒查与卡密/支付回调预留 |
| 🎯 **自动定位作业** | 登录 → 课程 → 教程 → Unit → 小节任务，全程浏览器语义动作，不逆向接口 |
| ✍️ **拟人化作答** | 逐题回填、≥1.5s 节流、随机抖动，避免「机器人式瞬完」触发风控 |
| ✅ **三重核查** | 知识库比对 + 代入通顺性检查 + 独立复核，输出审核单；低置信度自动拒绝提交 |
| ⏳ **挂机刷时长** | 每节默认停留 10 分钟（可配），轻量滚动模拟真实学习，每分钟心跳提示「非故障」 |
| 🔒 **提交要你点头** | 默认只填不交；自动提交需当场授权 + 命中率门槛，不满分自动反省（封顶 3 次防风控） |
| 🧩 **自扩充知识库** | 爬取→下载→视觉转录→质检 全流水线文档化，任何 AI 会话可照着把剩余教材补齐 |

## ⚙️ 工作原理

```mermaid
flowchart LR
    A[登录 U校园AI版] --> B[定位单元任务]
    B --> C[提取题目 JSON]
    C --> D{检索本地知识库}
    D -->|命中| E[三重核查]
    D -->|未命中| F[AI 作答·低置信度]
    F --> E
    E --> G[审核单]
    G --> H{提交策略?}
    H -->|默认·只填不交| I[人工检查后自己交]
    H -->|已授权自动提交| J[提交+查分+不满分反省]
    I --> K[挂机刷时长·心跳提示]
    J --> K
    K --> L[下一节任务]
```

## 🔌 接入任意 AI（三种方式，宿主无关）

本技能的资产只有两类：**Markdown 手册**（给 AI 读的流程与纪律）和**纯 JS 页面回调**（标准浏览器
evaluate 语法，零依赖）。任何能操作浏览器、能读本地文件的 AI 都能用：

| 你的环境 | 接入方式 |
| --- | --- |
| 支持 Agent Skills 标准（Claude Code / ZCode / Codex CLI…） | 整个目录拷进技能目录即装即用（`~/.claude/skills/unipus` 或 `~/.agents/skills/unipus`） |
| 有规则文件但无技能机制（Cursor / Cline / Windsurf…） | 把 [agent-integration.md](references/agent-integration.md) 里的现成片段粘进 `AGENTS.md` / `.cursor/rules` |
| 裸 LLM / 自研 agent / API 编排 | SKILL.md 进 system prompt + 挂任意浏览器 MCP；或直接跑 [scripts/playwright-runner.example.js](scripts/playwright-runner.example.js)（纯 Node + Playwright，无需任何 agent） |
| 想用 MCP 工具替代「逐次内联 evaluate」 | 启动 [mcp/](mcp/README.md)（unipus-mcp，13 个工具），注册进宿主的 `mcp.servers` 即可 |

**环境要求**：任意一种浏览器自动化（独立 Playwright / 浏览器类 MCP / 宿主内置浏览器）+
本地文件读取；Python 3.10+ 仅知识库建库工具需要。完整能力清单与各工具映射见
[browser-adapters.md](references/browser-adapters.md)。

首次运行 AI 会问你要 **U校园账号密码**（只在本会话使用，不落盘）以及 **每节停留时长**（默认 10 分钟）。

## 🌐 Unipus Studio Web 控制台（在线体验 & 自托管）

> **在线控制台（HTTPS）**：[`https://shiyehub.studio/unipus/`](https://shiyehub.studio/unipus/)（短域直达：[`https://unipus.shiyehub.studio`](https://unipus.shiyehub.studio)）

不想在命令行敲参数，或者想把自动作答和 58 本教材毫秒秒查挂在自己的 Linux / ARM64 服务器上随时用手机浏览器打开？仓库内置了零额外 Python 依赖的 **Unipus Studio**（[web/server.py](web/server.py) + [web/static/](web/static/)）：

- **Google Material Design 3 界面**：支持浅色 / 深色 / 跟随系统三态切换，右上角账号系统、顶栏小铃铛未读公告弹窗、一键故障上报，桌面与移动端自适应；
- **精准必修目录扫描**：输入账号密码（仅存于内存、登录完成后立刻擦除，不落盘）→ 一键「拉取课程」自动匹配本地 58 本书 → 点击「扫描必修目录」精准识别老师设定的必修单元并多选勾选（无必修空单元自动退回额度）→ 单元学习停留时长默认 `0` 分钟（可选 `0–30` 分钟）→ SSE 实时推流进度日志与在线审核单；
- **免费本地 RAG 秒查**：内置「知识库秒查」标签页，游客与注册用户均可永久免费检索本地 58 本书 / 18,264 块 SQLite FTS5 索引；
- **电商级卡密系统与站长管理台**：内置 `/admin` 独立卡密管理台（强随机密钥鉴权 + 防爆破限流），支持分批次制卡（剔除 `0/O/1/I` 易混字符）、纯文本一行一码 `.txt` 导出、退款即时作废、扫码核销与闲鱼/淘宝/拼多多自动发货 `?code=` 链接预填。

### 一键自托管启动

```bash
# 1. 安装浏览器驱动依赖（复用系统 Chromium，无需重复下载浏览器）
cd mcp && PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 npm install --omit=dev && cd ..

# 2. 构建/更新本地 RAG 索引（58 本书 / 18,264 块）
python3 tools/kb_rag.py update

# 3. 启动 Web 控制台（默认 127.0.0.1:8795，可通过环境变量开放公网或挂 Nginx /unipus/ 反代）
UNIPUS_WEB_HOST=0.0.0.0 UNIPUS_WEB_PORT=8795 UNIPUS_HEADLESS=1 python3 web/server.py
```

> **为什么不建议直接托管到 GitHub Pages？**
> GitHub Pages 仅支持纯静态页面，无法运行 Python 后端、SQLite 索引和无头 Chromium 浏览器；将前后端一体部署在自己的 Linux VPS、树莓派或旧手机 Debian 服务器上（配合 Nginx / Cloudflare Tunnel），零跨域、国内出口 IP 更不易触发 SSO 验证码，且单实例常驻仅占 ~20 MB 内存。

## 📚 知识库覆盖（已入库 **58 本 / 18,264 块**，完整见 [knowledge/INDEX.md](knowledge/INDEX.md)）

| 系列 | 已入库 / 总册 | 状态 |
| --- | --- | --- |
| 新编大学英语（第四版） | 6 / 8 | 🟩 **综合教程 1–3 + 视听说教程 1–3 全书已转录 ✅** |
| 新视野大学英语（第四版/第三版） | 12 / 46 | 🟩 **第四版主力全部收齐 ✅**：读写教程 1–4（含 U5 补全）+ 视听说教程 1–4 + 综合训练 1–2；第三版视听说 1–3 ✅ |
| 新标准大学英语（第二版/第三版） | 11 / 16 | 🟩 **第三版全系列 8 册满编收官 ✅**（综合 1–4 + 视听说 1–4 官方教师用书）；第二版综合 1–3 ✅ |
| 现代大学英语（第二/三版） | 8 / 14 | 🟩 **精读 1–4（第三版）+ 听力 1–4（第二版）全系列收官 ✅** |
| 新未来大学英语 | 5 / 7 | 🟩 **综合教程 1–2 + 视听说教程 1 / 3A / 3B 全书已转录 ✅** |
| E英语（第二版） | 4 / 8 | 🟩 **E英语教程 1–4 官方教师用书全系列收官 ✅** |
| 新一代大学英语 | 3 / 24 | 🟨 **综合教程 1（基础篇）+ 综合教程 1–2（提高篇）全书已转录 ✅** |
| 理解当代中国系列 | 5 / 22 | 🟩 **英语读写 + 汉英翻译 + 高级汉英笔译 + 大学英语综合教程 1–2 ✅** |
| 其余系列（大学思辨 / 新交际 / 研究生等） | 4 / 57 | ⏳ 源链接就绪（按热度排序见 [docs/transcription-queue.json](docs/transcription-queue.json)） |

> ⏳ = 答案源文章链接已索引，按 [references/kb-builder.md](references/kb-builder.md) 十分钟补录一本书的单个单元。

## 🧠 设计原则（吸收自 chaoxing / AutoUnipus / UnipusAI 等优秀前作）

- **知识库优先、AI 兜底**：题库命中率决定提交资格（借鉴 chaoxing 的覆盖率门槛提交）
- **题库 Provider 化 + 随使用增长**（借鉴 chaoxing Provider 模式与本地缓存层）
- **拟人节奏 + 频率冷却**（借鉴 UnipusAI 的 180s 递增冷却）
- **时长均分到节 + 倒计时**（借鉴 UnipusAIAutoPlayer 的均分策略）
- **只读浏览器语义动作，不做协议逆向**（借鉴油猴系的风控友好路线）

完整设计笔记与致谢见文末「致敬」。

## ❓ FAQ

**Q: 会被风控/封号吗？**
A: 本技能不逆向接口、复用你自己的登录态、操作带节流、默认不自动提交。但任何自动化都有风险，
请控制在自用范围、避免高频连刷，风险自担（见免责声明）。

**Q: 学习时长会涨吗？**
A: 会。挂机是在真实页面上的真实停留；直接调接口的项目「只进步不进时长」的坑我们已经替你踩过了。

**Q: 答案会填错吗？**
A: 三重核查 + 审核单把关，且默认不提交——提交前你总能人工看一眼。知识库未覆盖的题会明确标注
「AI 兜底·低置信度」。

**Q: 我的教材不在知识库？**
A: 看 INDEX.md 是否有源链接；有链接就能按 kb-builder.md 让 AI 现场补录（单个单元约 10-20 分钟）。

## 🛠️ 仓库结构

```
├── SKILL.md               # AI 技能入口：纪律红线 + 路由表 + 流程速览
├── references/            # 10 份分场景手册（登录/作答/核查/时长/提交/建库/踩坑/任意agent接入…）
├── scripts/               # 页面回调脚本（宿主无关）+ Playwright 独立运行示例
├── knowledge/             # 答案知识库（Markdown，AI 可检索）
│   ├── INDEX.md           # 21 系列 / 约 200 本总索引
│   └── 新编大学英语（第四版）/…
├── tools/                 # 建库流水线：目录爬取 / 并发抓取-OCR（kb_pipeline.py）/ 质量校验（verify_kb.py）
│   ├── kb_rag.py          # RAG 检索层 v2：层级分块 + SQLite FTS5 BM25F + 增量同步 + 15条eval（纯标准库离线）
│   ├── auto_solve.py      # 基于本地 RAG 的通用自动作答脚本（solve-page / run-unit / solve-json，11条自测全过）
│   └── rank_queue.py      # 按「使用人数（热度）」给剩余书目排序 → docs/transcription-queue.json
├── web/                   # Unipus Studio Web 控制台（Google M3 明暗双主题 + 串行队列 + SSE + 卡密/支付预留）
│   ├── server.py          # 纯 Python 标准库后端服务 + SQLite 任务/额度库
│   └── static/            # index.html / app.css / app.js
├── mcp/                   # unipus-mcp：浏览器自动化 MCP 服务端（13 工具，支持无头 ARM64 与有头桌面模式）
└── docs/screenshots/      # 界面结构存证
```

## ⚠️ 免责声明

- 本项目仅供**个人学习交流**，答案知识库来自公开网络整理，请以「核对自学」心态使用；
- 请遵守所在学校与平台的相关规定，因使用本项目产生的任何后果由使用者自担；
- 禁止用于商业代做、批量账号等场景；
- 项目与外研社/Unipus 官方无任何关联。

## 🙏 致敬

设计吸收了以下开源项目的经验（调研于 2026-09）：

- [Samueli924/chaoxing](https://github.com/Samueli924/chaoxing) — 题库 Provider 模式、覆盖率门槛提交
- [CXRunfree/AutoUnipus](https://github.com/CXRunfree/AutoUnipus) — U校园自动化双模式
- [Zzj-klwgxdz/UnipusAI](https://github.com/Zzj-klwgxdz/UnipusAI) — 频率冷却、模块分层
- [uxudjs/UnipusAIAutoPlayer](https://github.com/uxudjs/UnipusAIAutoPlayer) — 时长均分策略
- [NealJun/unipus](https://github.com/NealJun/unipus) — 油猴路线的风控友好思路

## 📄 License

[MIT](LICENSE) © 2026 Han-maker-wp
