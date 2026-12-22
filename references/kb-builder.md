# 知识库自扩充（kb-builder）

> 任何人（或任何 AI 会话）都可以按此流程把 `knowledge/INDEX.md` 里 ⏳ 的书补录成 Markdown。
> 全程零硬编码依赖：一个浏览器 + 本目录三个 Python 工具。

## 源结构（2026-09 实测）

微信文章《U校园英语答案（最新版）》是三级目录：

```
总目录文章（21系列/约200本书卡片）
  └─ 每本书一篇文章（书内是 Unit 链接列表，个别老书直接放答案图）
      └─ 每个单元一篇文章（15~22 张答案截图，svg 分隔图忽略）
```

## 流水线

### 1. 目录页 → catalog + INDEX

```bash
# 目录页 HTML 用浏览器另存或 curl 抓一次（通常不被拦）
python tools/crawl_directory.py --html .cache/html/directory.html
# 产物：.cache/catalog.json（含每本书的子文章URL） + knowledge/INDEX.md
```

### 2. 书文章 → 单元链接

在浏览器打开书的文章 URL，页面回调提取（模式代码，整段粘进 evaluate）：

```js
[...document.querySelector("#js_content").querySelectorAll("a[href]")]
  .map(a => ({ text: a.innerText.trim(), href: a.getAttribute("href").replace(/&amp;/g,"&") }))
  .filter(u => u.text && u.href.includes("mp.weixin.qq.com"))
```

存为 `.cache/<书代号>-units.json`。若书文章没有链接而直接是图片（老书），跳到第 4 步按整书处理。

### 3. 单元文章 → 图片清单

逐个 Unit 文章提取图片（data-src 优先，过滤 `mmbiz_svg` 装饰图），存
`.cache/<书代号>-unit-images.json`，格式 `{"1":{"status":"ok","imgs":[...]}}`。

**反爬纪律（实测）**：mp.weixin.qq.com 同 IP 连续抓 10 篇左右触发「环境异常」验证页。
- 用真实浏览器访问（宿主的浏览器自动化或本地 Playwright 打开的浏览器），节奏 ≥8-12s/篇 + 随机抖动；
- 被拦（`#js_content` 不存在或标题变「微信公众平台」）→ 冷却 60s+ 再重试，最多 3 次；
- 每篇抓完立刻落盘（断点续跑，重跑只补缺）。

### 4. 下载图片

```bash
python tools/download_images.py --manifest .cache/<书代号>-unit-images.json \
    --out .cache/images/<书代号> --units 1
```

带 `Referer: https://mp.weixin.qq.com/`；<1KB 的响应是校验页，当失败处理。图片 CDN 基本不限频。

### 5. 视觉转录（AI 执行）

按顺序 Read 图片（每批 ≤5 张），转录进 `knowledge/<系列>/<书名>.md`：

- 标题：`# <书名>— Unit N <单元主题>`（单元主题看 U校园目录或首图）；
- 小节标题 `## < Reading 1/Reading 2 · ><小节路径>`，**逐字对齐 U校园小节名**；
- 客观题保持题号与答案；Banked cloze 先写「词库：a / b / c」再列题号答案；
- 主观题（Read and think / 写作）全文转录，`参考` 标注的次选答案一并保留；
- 翻译题标注方向（英译汉/汉译英）；
- 转录完一个 Unit：文件头「已转录单元」更新 + INDEX 该书状态改 🟨（部分）/ ✅（全部）。

### 6. 质检

```bash
python tools/verify_kb.py            # 结构/占位符/空节检查
```

再抽查 2 张已转录图片对照 md（回读核对），确认无漏题号、无串行。

## 并发批量流水线（2026-12 新增，`tools/kb_pipeline.py`）

一本书甚至一个系列（几十个单元）手工逐篇跑太慢时，用统一流水线 **并发抓取 → 下载图片 → OCR**：

```bash
# 1) 准备源清单 .cache/urls.json（+ 可选的 .cache/urls_extra.json 合并）
#    {"books": {"<书代号>": {"name": "书名", "series": "系列目录名",
#                            "units": {"1": "<带 sn/chksm 的微信文章 URL>", ...}}}}
python tools/kb_pipeline.py fetch --workers 5      # 抓 HTML + 解析图片 + 下载图片（断点续跑）
python tools/kb_pipeline.py ocr   --workers 6      # 多进程 RapidOCR → .cache/src/<书>/u<N>/ocr.txt
python tools/kb_pipeline.py status                 # 进度表
```

产物：`.cache/src/<书>/u<N>.html`、`u<N>.json`（标题+图片清单）、`u<N>/001.jpg…`、`u<N>/ocr.txt`
（`===== PAGE k =====` 分页）。之后把 `ocr.txt` 整理成 `knowledge/<系列>/<书>.md`（小节标题对齐 U校园，
教师用书文件头写「教师用书」可跳过小节名对齐软校验），再 `python tools/verify_kb.py` 与
`python tools/kb_rag.py build` 重建 RAG 索引。

**实测要点**：

1. **微信文章 URL 必须带 `chksm`**（`?__biz=…&mid=…&idx=…&sn=…&chksm=…`）。去掉 chksm 的链接
   一律 302 到 `wappoc_appmsgcaptcha` 验证页，重试/带 cookie 都过不去——缺 chksm 就去搜索引擎按标题
   找带 chksm 的原链（公众号目录文章里的链接也不带 chksm，只能当标题清单用）。
2. **用微信 Android UA**（`MicroMessenger/8.0.47` + `XWEB` + `Mobile Safari`）直连 `mp.weixin.qq.com`，
   带 `Referer: https://mp.weixin.qq.com/`，本机 IP 无需 cookie 即可拿到完整 HTML（`#js_content`）。
3. 正文是整页扫描图（`data-src` 指向 `mmbiz.qpic.cn`，约 794×1123 一页一张，`/640` 后缀也能用）。
   图片按 URL 路径去重、滤掉 `wx_fmt=svg/gif`；下载带 Referer，<1KB 视为校验页重试。
4. **OCR 进程池必须用 spawn**：Linux 默认 fork 后子进程加载 onnxruntime 会死锁（表现为长时间零输出）。
   `kb_pipeline.py` 已处理，并给每进程设 `OMP_NUM_THREADS=2`（6 进程并行，16 核机器 ~1 单元/2 分钟）。
5. RapidOCR 原尺寸（794 宽）识别率高于放大 2x（2x 反而会漏行）；OCR 文本需整理格式、修正个别错字
   （如「剪攀」→「勇攀」），成文后抽查 2-3 页对照原图复核。
6. 公众号「英语答案大全」（`MzkyNDY5NDUzMg==`）与「满分外语」（`MzcwMzM2MDEzNQ==`）是理解当代中国
   系列教师用书的主力源；同系列文章同 mid 连续 idx。

## RAG 索引（`tools/kb_rag.py`）

知识库写完/改完，重建检索索引（纯本地 BM25，无第三方依赖）：

```bash
python tools/kb_rag.py build      # → .cache/rag/（知识库变化时 search 会自动重建）
python tools/kb_rag.py eval       # 回归自测，应 5/5
```

## 书代号约定

`nce4-rw3` = 新编大学英语四版综合教程3，`nce4-ls2` = 视听说2，`nv4-rw1` = 新视野四版读写1，
以此类推（系列缩写 + 版本 + 类型 + 册数），缓存目录与清单文件都用它。
