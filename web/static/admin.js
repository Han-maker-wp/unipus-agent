(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  let adminSecret = '';
  let lastMinted = null;
  try { adminSecret = sessionStorage.getItem('unipus_admin_secret') || ''; } catch {}

  const showToast = (msg, kind = 'ok') => {
    const el = $('admin-toast');
    el.hidden = false;
    el.className = `feedback-banner is-${kind}`;
    el.textContent = msg;
  };

  async function api(path, opts = {}) {
    const headers = Object.assign({ 'X-Admin-Secret': adminSecret }, opts.headers || {});
    if (opts.body && typeof opts.body === 'object') {
      headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(opts.body);
    }
    const r = await fetch(path, { ...opts, headers });
    const d = await r.json();
    return { status: r.status, data: d };
  }

  // Tab 切换
  const tabs = [...document.querySelectorAll('#admin-nav .nav-tab')];
  const panels = {
    mint: $('apanel-mint'),
    codes: $('apanel-codes'),
    ops: $('apanel-ops'),
    shop: $('apanel-shop'),
  };
  tabs.forEach((btn) => {
    btn.addEventListener('click', () => {
      const k = btn.dataset.tab;
      tabs.forEach((b) => b.setAttribute('aria-selected', b.dataset.tab === k ? 'true' : 'false'));
      Object.entries(panels).forEach(([pk, el]) => { el.hidden = pk !== k; });
    });
  });

  // 预设 SKU 快捷填充
  document.querySelectorAll('.btn-preset').forEach((btn) => {
    btn.addEventListener('click', () => {
      $('m-credits').value = btn.dataset.credits;
      $('m-prefix').value = btn.dataset.prefix;
      $('m-plan').value = btn.dataset.plan;
      $('m-note').value = btn.dataset.note;
    });
  });

  function downloadTxt(filename, text) {
    const blob = new Blob([text.endsWith('\n') ? text : text + '\n'], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.append(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }

  async function loadOverview() {
    const params = new URLSearchParams();
    if ($('filter-status').value) params.set('status', $('filter-status').value);
    if ($('filter-batch').value) params.set('batch', $('filter-batch').value);
    if ($('filter-q').value.trim()) params.set('q', $('filter-q').value.trim());

    const { status, data } = await api(`./api/admin/overview?${params.toString()}`);
    if (status === 403 || status === 429) {
      $('admin-gate').hidden = false;
      $('admin-app').hidden = true;
      $('admin-nav').hidden = true;
      $('btn-admin-logout').hidden = true;
      const gf = $('gate-feedback');
      gf.hidden = false;
      gf.className = 'feedback-banner is-err';
      gf.textContent = data.error || '密钥无效';
      return false;
    }
    if (!data.ok) {
      showToast(data.error || '加载失败', 'err');
      return false;
    }

    $('admin-gate').hidden = true;
    $('admin-app').hidden = false;
    $('admin-nav').hidden = false;
    $('btn-admin-logout').hidden = false;

    // 1. 库存卡片
    const inv = data.stats?.inventory || [];
    const totalUnused = inv.reduce((s, x) => s + (x.unused || 0), 0);
    const totalUsed = inv.reduce((s, x) => s + (x.used || 0), 0);
    $('stat-grid').innerHTML = [
      `<div class="stat-tile"><div class="stat-label">可用库存卡密</div><div class="stat-num">${totalUnused}</div><div class="stat-sub">累计已核销 ${totalUsed} 张</div></div>`,
      `<div class="stat-tile"><div class="stat-label">注册用户总数</div><div class="stat-num">${data.stats?.total_users || 0}</div><div class="stat-sub">独立账户隔离</div></div>`,
      ...inv.map((x) => `
        <div class="stat-tile">
          <div class="stat-label">${x.credits} 单元面值卡</div>
          <div class="stat-num">${x.unused} <span style="font-size: 0.9rem; font-weight: 500; color: var(--text-muted);">张未售</span></div>
          <div class="stat-sub">已用 ${x.used} · 作废 ${x.revoked}</div>
        </div>
      `),
    ].join('');

    // 2. 批次下拉与列表
    const batches = data.batches || [];
    const prevBatch = $('filter-batch').value;
    $('filter-batch').innerHTML = '<option value="">全部批次</option>' + batches.map((b) =>
      `<option value="${esc(b.batch_id)}">${esc(b.batch_id)} (${b.credits}单元 · 剩${b.unused})</option>`
    ).join('');
    if (prevBatch) $('filter-batch').value = prevBatch;

    $('batches-tbody').innerHTML = batches.length ? batches.map((b) => `
      <tr>
        <th class="code-mono">${esc(b.batch_id)}</th>
        <td>${esc(b.plan_name)}<div style="font-size: 0.78rem; color: var(--text-muted);">${esc(b.note || '-')}</div></td>
        <td class="tabular-nums"><strong>${b.unused}</strong> / ${b.used} / ${b.revoked}</td>
        <td class="tabular-nums">${esc((b.created_at || '').slice(5, 16).replace('T', ' '))}</td>
        <td>
          <button type="button" class="link-btn btn-export-batch" data-batch="${esc(b.batch_id)}">导出未用.txt</button>
          ${b.unused > 0 ? `<button type="button" class="link-btn btn-revoke-batch" data-batch="${esc(b.batch_id)}" style="margin-left: 10px; color: var(--danger);">作废余卡</button>` : ''}
        </td>
      </tr>
    `).join('') : '<tr><td colspan="5" class="empty-cell">暂无批次</td></tr>';

    document.querySelectorAll('.btn-export-batch').forEach((btn) => {
      btn.addEventListener('click', () => exportBatchTxt(btn.dataset.batch));
    });
    document.querySelectorAll('.btn-revoke-batch').forEach((btn) => {
      btn.addEventListener('click', async () => {
        if (!confirm(`确定作废批次 ${btn.dataset.batch} 中全部未使用的卡密？`)) return;
        const r = await api('./api/admin/codes/revoke', { method: 'POST', body: { batch_id: btn.dataset.batch } });
        if (r.data.ok) { showToast(`已作废 ${r.data.revoked} 张未使用卡密`); loadOverview(); }
      });
    });

    // 3. 卡密明细表
    const ST_CN = { unused: '未使用', used: '已兑换', revoked: '已作废' };
    const codes = data.codes || [];
    $('codes-tbody').innerHTML = codes.length ? codes.map((c) => `
      <tr>
        <th class="code-mono">${esc(c.code)}</th>
        <td>${c.credits} 单元 · <span class="code-mono" style="font-size: 0.78rem;">${esc(c.batch_id || 'LEGACY')}</span></td>
        <td><span class="st-text st-${esc(c.status)}">${esc(ST_CN[c.status] || c.status)}</span></td>
        <td style="font-size: 0.8rem; color: var(--text-muted);">${c.used_username ? `${esc(c.used_username)} · ${esc((c.used_at || '').slice(5, 16).replace('T', ' '))}` : esc((c.created_at || '').slice(5, 16).replace('T', ' '))}</td>
        <td>
          ${c.status === 'unused' ? `<button type="button" class="link-btn btn-revoke-one" data-code="${esc(c.code)}" style="color: var(--danger);">作废</button>` : '-'}
        </td>
      </tr>
    `).join('') : '<tr><td colspan="5" class="empty-cell">无符合条件的卡密</td></tr>';

    document.querySelectorAll('.btn-revoke-one').forEach((btn) => {
      btn.addEventListener('click', async () => {
        if (!confirm(`确定将卡密 ${btn.dataset.code} 作废（用于退款拦截）？`)) return;
        const r = await api('./api/admin/codes/revoke', { method: 'POST', body: { code: btn.dataset.code } });
        if (r.data.ok) { showToast(`卡密 ${btn.dataset.code} 已作废`); loadOverview(); }
      });
    });

    // 4. 扫码订单表
    const orders = data.orders || [];
    $('admin-orders-tbody').innerHTML = orders.length ? orders.map((o) => `
      <tr>
        <th class="code-mono">${esc(o.order_no)}</th>
        <td>${esc(o.username || '-')} · ${esc(o.plan_name)}</td>
        <td class="tabular-nums">¥${(o.amount_fen / 100).toFixed(2)} (+${o.credits}单元)</td>
        <td><span class="st-text st-${esc(o.status)}">${o.status === 'paid' ? '已到账' : '待核销'}</span></td>
        <td>
          ${o.status === 'pending' ? `<button type="button" class="btn-tonal btn-sm btn-approve-order" data-ono="${esc(o.order_no)}">确认收款到账</button>` : esc((o.paid_at || '').slice(5, 16).replace('T', ' '))}
        </td>
      </tr>
    `).join('') : '<tr><td colspan="5" class="empty-cell">暂无扫码订单</td></tr>';

    document.querySelectorAll('.btn-approve-order').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const r = await api('./api/admin/orders/approve', { method: 'POST', body: { order_no: btn.dataset.ono } });
        if (r.data.ok) { showToast(`订单 ${btn.dataset.ono} 已到账 +${r.data.credited || 0} 单元`); loadOverview(); }
      });
    });

    // 5. 故障工单表
    const reports = data.reports || [];
    $('admin-reports-tbody').innerHTML = reports.length ? reports.map((r) => `
      <tr>
        <th>#${r.id} · ${esc(r.category)}</th>
        <td>${esc(r.username)}${r.job_id ? `<div class="code-mono" style="font-size: 0.78rem;">${esc(r.job_id)}</div>` : ''}${r.user_contact ? `<div style="font-size: 0.78rem; color: var(--text-muted);">${esc(r.user_contact)}</div>` : ''}</td>
        <td style="max-width: 340px; white-space: pre-wrap;">${esc(r.detail)}</td>
        <td><span class="st-text st-${esc(r.status)}">${r.status === 'open' ? '待处理' : '已处理'}</span></td>
        <td>${r.status === 'open' ? `<button type="button" class="btn-tonal btn-sm btn-resolve-rep" data-id="${r.id}">标记已处理</button>` : '-'}</td>
      </tr>
    `).join('') : '<tr><td colspan="5" class="empty-cell">暂无故障工单</td></tr>';

    document.querySelectorAll('.btn-resolve-rep').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const r = await api('./api/admin/reports/resolve', { method: 'POST', body: { id: Number(btn.dataset.id) } });
        if (r.data.ok) { showToast(`故障工单 #${btn.dataset.id} 已标记处理`); loadOverview(); }
      });
    });

    // 6. 店铺与公告回填
    const shop = data.shop || {};
    $('shop-xianyu').value = shop.xianyu_url || '';
    $('shop-taobao').value = shop.taobao_url || '';
    $('shop-note').value = shop.note || '';

    const notices = data.notices || [];
    $('admin-notices-list').innerHTML = notices.map((n) => `
      <div class="notice-card">
        <div class="notice-card-head">
          <span class="notice-card-title">#${n.id} ${esc(n.title)} ${n.active ? '' : '（已下线）'}</span>
          <div>
            <span class="notice-card-time">${esc((n.created_at || '').slice(0, 16).replace('T', ' '))}</span>
            ${n.active ? `<button type="button" class="link-btn btn-del-notice" data-id="${n.id}" style="margin-left: 10px; color: var(--danger);">下线</button>` : ''}
          </div>
        </div>
        <p class="notice-card-body">${esc(n.content)}</p>
      </div>
    `).join('');

    document.querySelectorAll('.btn-del-notice').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const r = await api('./api/admin/notices', { method: 'POST', body: { action: 'delete', id: Number(btn.dataset.id) } });
        if (r.data.ok) { showToast(`公告 #${btn.dataset.id} 已下线`); loadOverview(); }
      });
    });

    return true;
  }

  async function exportBatchTxt(batchId) {
    const params = new URLSearchParams();
    if (batchId) params.set('batch', batchId);
    const r = await fetch(`./api/admin/codes/export?${params.toString()}`, {
      headers: { 'X-Admin-Secret': adminSecret },
    });
    if (!r.ok) { showToast('导出失败', 'err'); return; }
    const txt = await r.text();
    if (!txt.trim()) { showToast('该筛选条件下没有未使用的卡密', 'info'); return; }
    downloadTxt(`unipus-codes-${batchId || 'unused'}.txt`, txt);
    showToast(`已导出 ${txt.trim().split('\n').length} 张纯卡密 .txt`);
  }

  $('admin-login-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    adminSecret = $('admin-secret-input').value.trim();
    const ok = await loadOverview();
    if (ok) {
      try { sessionStorage.setItem('unipus_admin_secret', adminSecret); } catch {}
      $('admin-secret-input').value = '';
    }
  });

  $('btn-admin-logout').addEventListener('click', () => {
    adminSecret = '';
    try { sessionStorage.removeItem('unipus_admin_secret'); } catch {}
    $('admin-app').hidden = true;
    $('admin-nav').hidden = true;
    $('btn-admin-logout').hidden = true;
    $('admin-gate').hidden = false;
  });

  $('mint-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = $('btn-mint-submit');
    btn.disabled = true;
    try {
      const { data } = await api('./api/admin/codes', {
        method: 'POST',
        body: {
          credits: Number($('m-credits').value || 8),
          count: Number($('m-count').value || 1),
          prefix: $('m-prefix').value.trim(),
          note: $('m-note').value.trim(),
          plan_name: $('m-plan').value.trim(),
        },
      });
      if (!data.ok) { showToast(data.error || '制卡失败', 'err'); return; }
      lastMinted = data;
      $('mint-result-wrap').hidden = false;
      $('mint-result-title').textContent = `批次 ${data.batch_id} · 共 ${data.count} 张 × ${data.credits} 单元（一行一码，直接粘贴至自动发货）`;
      $('mint-output').value = data.export_text;
      showToast(`制卡成功！已生成 ${data.count} 张（批次 ${data.batch_id}）`);
      loadOverview();
    } finally {
      btn.disabled = false;
    }
  });

  $('btn-copy-minted').addEventListener('click', async () => {
    const txt = $('mint-output').value;
    if (!txt) return;
    await navigator.clipboard.writeText(txt);
    showToast('已复制全部纯卡密到剪贴板，可直接粘贴进闲鱼/淘宝自动发货！');
  });

  $('btn-dl-minted').addEventListener('click', () => {
    if (!lastMinted) return;
    downloadTxt(`unipus-${lastMinted.batch_id}-${lastMinted.credits}u.txt`, lastMinted.export_text);
  });

  $('btn-copy-template').addEventListener('click', async () => {
    const baseUrl = window.location.href.replace(/\/admin(?:\.html)?(?:\?.*)?$/, '/');
    const credits = lastMinted?.credits || Number($('m-credits').value || 8);
    const tpl = [
      `感谢购买 Unipus Studio U校园助学卡密（${credits} 单元额度）！`,
      `【你的专属卡密】：[此处由自动发货软件填入卡密]`,
      ``,
      `【3 步极速使用】`,
      `1. 打开网址：${baseUrl}`,
      `2. 点击右上角注册/登录账号（新用户另免费送 3 单元体验额度）`,
      `3. 进入「额度与充值」粘贴上方卡密点「立即兑换」→ 秒到账！`,
      `（小提示：自动任务页支持先点「扫描必修目录」，只勾选老师布置的必修单元，无必修空单元自动退额不浪费～）`,
    ].join('\n');
    await navigator.clipboard.writeText(tpl);
    showToast('已复制闲鱼 / 淘宝自动发货话术模板！');
  });

  $('btn-refresh-admin').addEventListener('click', loadOverview);
  $('btn-filter-go').addEventListener('click', loadOverview);
  $('btn-export-filtered').addEventListener('click', () => exportBatchTxt($('filter-batch').value));

  $('shop-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const { data } = await api('./api/admin/shop', {
      method: 'POST',
      body: {
        xianyu_url: $('shop-xianyu').value.trim(),
        taobao_url: $('shop-taobao').value.trim(),
        note: $('shop-note').value.trim(),
      },
    });
    if (data.ok) showToast('闲鱼 / 淘宝购卡链接已保存并同步前台！');
  });

  $('notice-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const { data } = await api('./api/admin/notices', {
      method: 'POST',
      body: {
        action: 'add',
        title: $('n-title').value.trim(),
        content: $('n-body').value.trim(),
        level: $('n-level').value,
      },
    });
    if (data.ok) {
      $('n-title').value = '';
      $('n-body').value = '';
      showToast(`公告 #${data.id} 已发布！`);
      loadOverview();
    }
  });

  if (adminSecret) loadOverview();
})();
