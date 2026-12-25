// list_tasks_v2.js — U校园教程详情页「单元目录」提取回调（v2.1，2026-12-25 真机校准）
// 同时兼容两套 U校园目录引擎：
//  1) 经典 ucontent 教材（如 新编/新视野）：[class*=taskTypeName] / [class*=taskItemInnerLayout]
//  2) 新版 iPublish 教材（如 理解当代中国）：[class*=nodeTypeName] / [class*=nodeItemInnerLayout] / [class*=ipublishNode]
// 并且不再写死 /^\d+-\d+\s/ 小节编号过滤，无编号小节（Language in focus 等）同样完整提取。
() => {
  const clean = (s) => (s || "").replace(/\s+/g, " ").trim();
  const cs = [...document.querySelectorAll("div[class*=courseDetailNodeCollapseContainer]")];
  const scope = cs.find((c) => c.offsetParent !== null) || cs[0] || document.body;

  const sections = [];
  const seenKey = new Set();

  for (const node of scope.querySelectorAll("[class*=nodePanel]")) {
    // 跳过外层套娃 panel：只取直接包含任务条目的叶子 panel，避免重复
    const header = node.querySelector(":scope > .ant-collapse-header");
    const sec = clean(header ? header.innerText : "").slice(0, 80);
    if (!sec) continue;

    // 找出本 panel 内的任务名元素（排除嵌套子 nodePanel 内的任务，防止重复归类）
    const nameEls = [...node.querySelectorAll("[class*=taskTypeName], [class*=nodeTypeName]")]
      .filter((el) => el.closest("[class*=nodePanel]") === node);
    if (!nameEls.length) continue;

    const tasks = [];
    for (const nameEl of nameEls) {
      const row = nameEl.closest("[class*=taskItemInnerLayout], [class*=nodeItemInnerLayout]");
      if (!row) continue;
      const tagEl = row.querySelector("[class*=taskRequireIcon], [class*=requireIcon], [class*=requireTag]");
      const stEl = row.querySelector("[class*=nodePassStateTip], [class*=passState], [class*=stateTip]");
      const rowText = clean(row.innerText);
      const title = clean(nameEl.innerText);
      let tag = tagEl ? clean(tagEl.innerText) : "";
      if (!tag) {
        const tm = rowText.match(/\b(必修|选修)\b|(必修|选修)/);
        if (tm) tag = tm[1] || tm[2] || "";
      }
      let state = stEl ? clean(stEl.innerText) : "";
      if (!state) {
        const sm = rowText.match(/(已完成|进行中|未开始|已锁定)/);
        if (sm) state = sm[1];
      }
      if (!state && /disabledTheme/.test(nameEl.className || "")) {
        state = "已锁定";
      }
      tasks.push({ title, tag, state });
    }
    const key = `${sec}||${tasks.map((t) => t.title).join("|")}`;
    if (tasks.length && !seenKey.has(key)) {
      seenKey.add(key);
      sections.push({ section: sec, tasks });
    }
  }

  const units = [...document.querySelectorAll("[class*=tabItemContainer]")]
    .map((e) => {
      const m = clean(e.innerText).match(/Unit\s*\d+/i);
      return m ? m[0] : "";
    })
    .filter(Boolean);

  const activeTab = document.querySelector("[class*=tabItemContainer][class*=tabActive]");
  const am = activeTab ? clean(activeTab.innerText).match(/Unit\s*(\d+)/i) : null;
  const activeUnit = am ? Number(am[1]) : null;

  return {
    url: location.href,
    activeUnit,
    units: [...new Set(units)],
    sections,
  };
};
