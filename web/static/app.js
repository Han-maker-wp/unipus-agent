(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  let currentUser = null;

  // ---------------- 0. Google 风格明暗主题切换 ----------------
  const schemeMeta = document.querySelector('meta[name="color-scheme"]');
  const darkMQ = window.matchMedia('(prefers-color-scheme: dark)');

  const getSystemScheme = () => (darkMQ.matches ? 'dark' : 'light');
  const getStoredScheme = () => {
    try {
      const v = localStorage.getItem('color-scheme');
      return v === 'light' || v === 'dark' ? v : null;
    } catch { return null; }
  };
  const applySchemeMeta = (val) => {
    if (schemeMeta) schemeMeta.content = val || 'light dark';
  };

  $('btn-theme-toggle').addEventListener('click', () => {
    const rendered = getStoredScheme() || getSystemScheme();
    const target = rendered === 'dark' ? 'light' : 'dark';
    try {
      if (target === getSystemScheme()) {
        localStorage.removeItem('color-scheme');
        applySchemeMeta('light dark');
      } else {
        localStorage.setItem('color-scheme', target);
        applySchemeMeta(target);
      }
    } catch {
      applySchemeMeta(target);
    }
  });

  window.addEventListener('storage', (e) => {
    if (e.key === 'color-scheme') applySchemeMeta(e.newValue || 'light dark');
  });

  // ---------------- 1. 单元区间选择器（Unit 1 ~ Unit 16） ----------------
  const uStart = $('unit-start');
  const uEnd = $('unit-end');
  const uCountLabel = $('unit-count-label');

  for (let i = 1; i <= 16; i++) {
    uStart.add(new Option(`Unit ${i}`, String(i)));
    uEnd.add(new Option(`Unit ${i}`, String(i)));
  }
  uStart.value = '1';
  uEnd.value = '1';

  const syncUnitRange = (changed) => {
    let a = Number(uStart.value);
    let b = Number(uEnd.value);
    if (changed === 'start' && b < a) { uEnd.value = String(a); b = a; }
    else if (changed === 'end' && a > b) { uStart.value = String(b); a = b; }
    uCountLabel.textContent = `（共 ${b - a + 1} 个单元）`;
  };
  uStart.addEventListener('change', () => syncUnitRange('start'));
  uEnd.addEventListener('change', () => syncUnitRange('end'));

  // ---------------- 2. 无障碍交互后校验同步 ----------------
  const announcer = document.createElement('div');
  announcer.setAttribute('aria-live', 'polite');
  announcer.className = 'visually-hidden';
  document.body.append(announcer);

  const supportsUserInvalid = CSS.supports('selector(:user-invalid)');
  const dirtyMap = new WeakMap();

  const linkError = (el, shown) => {
    const errId = el.dataset?.error;
    if (!errId) return;
    const ids = (el.getAttribute('aria-describedby') || '').split(/\s+/).filter((x) => x && x !== errId);
    if (shown) ids.push(errId);
    if (ids.length) el.setAttribute('aria-describedby', ids.join(' '));
    else el.removeAttribute('aria-describedby');
  };

  const syncFieldState = (el, announce = false) => {
    if (!el.matches?.('input, select, textarea')) return;
    let invalid = false;
    if (supportsUserInvalid) {
      invalid = el.matches(':user-invalid');
    } else {
      const st = dirtyMap.get(el);
      invalid = Boolean(st?.show && !el.validity.valid);
      el.classList.toggle('user-invalid-fallback', invalid);
      el.classList.toggle('user-valid-fallback', Boolean(st?.show && el.validity.valid));
    }
    el.setAttribute('aria-invalid', invalid ? 'true' : 'false');
    linkError(el, invalid);
    if (invalid && announce && el.dataset?.error) {
      const errNode = $(el.dataset.error);
      if (errNode) announcer.textContent = errNode.textContent.trim();
    }
  };

  document.querySelectorAll('input, select, textarea').forEach((el) => el.setAttribute('aria-invalid', 'false'));
  document.addEventListener('blur', (e) => {
    const el = e.target;
    if (!supportsUserInvalid && el.matches?.('input, select, textarea')) {
      const st = dirtyMap.get(el) || { touched: false, show: false };
      if (st.touched) st.show = true;
      dirtyMap.set(el, st);
    }
    syncFieldState(el, true);
  }, true);
  document.addEventListener('input', (e) => {
    const el = e.target;
    if (!supportsUserInvalid && el.matches?.('input, select, textarea')) {
      const st = dirtyMap.get(el) || { touched: false, show: false };
      st.touched = true;
      dirtyMap.set(el, st);
    }
    syncFieldState(el, false);
  });
  document.addEventListener('invalid', (e) => {
    if (!supportsUserInvalid) dirtyMap.set(e.target, { touched: true, show: true });
    syncFieldState(e.target, false);
  }, true);

  // ---------------- 3. 原生 Dialog + Light-Dismiss 回退 ----------------
  const bindDialogLightDismiss = (dlg) => {
    if (!('closedBy' in HTMLDialogElement.prototype)) {
      dlg.addEventListener('click', (ev) => {
        if (ev.target !== dlg) return;
        const r = dlg.getBoundingClientRect();
        const inside = r.top <= ev.clientY && ev.clientY <= r.top + r.height && r.left <= ev.clientX && ev.clientX <= r.left + r.width;
        if (!inside) dlg.close();
      });
    }
  };

  const detailDialog = $('detail-dialog');
  const authDialog = $('auth-dialog');
  bindDialogLightDismiss(detailDialog);
  bindDialogLightDismiss(authDialog);

  $('dialog-close').addEventListener('click', () => detailDialog.close());
  $('auth-dialog-close').addEventListener('click', () => authDialog.close());

  const openModal = (title, html) => {
    $('dialog-title').textContent = title;
    $('dialog-body').innerHTML = html;
    detailDialog.showModal();
  };

  const showBanner = (el, msg, kind = 'info') => {
    el.hidden = false;
    el.className = `feedback-banner is-${kind}`;
    el.textContent = msg;
  };

  // ---------------- 4. 账号登录 / 注册 / 游客态管理 ----------------
  const switchAuthMode = (mode) => {
    const isLogin = mode === 'login';
    $('auth-tab-login').setAttribute('aria-selected', isLogin ? 'true' : 'false');
    $('auth-tab-register').setAttribute('aria-selected', isLogin ? 'false' : 'true');
    $('login-form').hidden = !isLogin;
    $('register-form').hidden = isLogin;
    $('auth-feedback').hidden = true;
  };

  $('auth-tab-login').addEventListener('click', () => switchAuthMode('login'));
  $('auth-tab-register').addEventListener('click', () => switchAuthMode('register'));

  const openAuthModal = (mode = 'login', reason = '') => {
    switchAuthMode(mode);
    if (reason) {
      $('auth-reason').hidden = false;
      $('auth-reason').textContent = reason;
    } else {
      $('auth-reason').hidden = true;
    }
    authDialog.showModal();
  };

  $('btn-open-auth').addEventListener('click', () => openAuthModal('login'));
  $('btn-notice-login').addEventListener('click', () => openAuthModal('register', '注册账号即送 3 单元免费体验额度，任务历史与余额独立隔离。'));
  $('btn-billing-login').addEventListener('click', () => openAuthModal('login', '登录后即可充值或兑换卡密。'));

  function renderAuthState() {
    const logged = Boolean(currentUser);
    $('auth-guest-zone').hidden = logged;
    $('auth-user-zone').hidden = !logged;
    $('guest-notice').hidden = logged;
    $('user-credit-strip').hidden = !logged;
    $('billing-guest-strip').hidden = logged;
    $('billing-balance-info').hidden = !logged;

    if (logged) {
      $('nav-user-info').textContent = `${currentUser.username} · ${currentUser.credits} 单元`;
      const txt = `已登录账号 ${currentUser.username} · 当前剩余额度：${currentUser.credits} 单元（累计执行 ${currentUser.total_runs} 次）`;
      $('user-credit-text').textContent = txt;
      $('billing-balance-val').textContent = txt;
    } else {
      $('orders-tbody').innerHTML = '<tr><td colspan="4" class="empty-cell">登录后查看你的充值订单</td></tr>';
    }
  }

  async function refreshMe() {
    try {
      const r = await fetch('./api/auth/me');
      const d = await r.json();
      currentUser = d.logged_in ? d.user : null;
    } catch {
      currentUser = null;
    }
    renderAuthState();
    if (currentUser) refreshBalance();
    loadJobs();
  }

  $('login-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const form = e.currentTarget;
    if (!form.checkValidity()) {
      const firstBad = form.querySelector(':invalid');
      if (firstBad) { syncFieldState(firstBad, true); firstBad.focus(); }
      return;
    }
    const fd = new FormData(form);
    const btn = $('btn-do-login');
    btn.disabled = true;
    try {
      const r = await fetch('./api/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ identifier: fd.get('identifier'), password: fd.get('password') }),
      });
      const d = await r.json();
      if (!d.ok) {
        showBanner($('auth-feedback'), d.error || '登录失败', 'err');
        return;
      }
      currentUser = d.user;
      form.reset();
      authDialog.close();
      renderAuthState();
      refreshBalance();
      loadJobs();
    } catch (err) {
      showBanner($('auth-feedback'), '网络异常：' + err.message, 'err');
    } finally {
      btn.disabled = false;
    }
  });

  $('register-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const form = e.currentTarget;
    if (!form.checkValidity()) {
      const firstBad = form.querySelector(':invalid');
      if (firstBad) { syncFieldState(firstBad, true); firstBad.focus(); }
      return;
    }
    const fd = new FormData(form);
    const btn = $('btn-do-register');
    btn.disabled = true;
    try {
      const r = await fetch('./api/auth/register', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          username: fd.get('username'),
          email: fd.get('email'),
          password: fd.get('password'),
        }),
      });
      const d = await r.json();
      if (!d.ok) {
        showBanner($('auth-feedback'), d.error || '注册失败', 'err');
        return;
      }
      currentUser = d.user;
      form.reset();
      authDialog.close();
      renderAuthState();
      refreshBalance();
      loadJobs();
      showBanner($('form-feedback'), `欢迎 ${currentUser.username}！已自动赠送 ${currentUser.credits} 单元体验额度。`, 'ok');
    } catch (err) {
      showBanner($('auth-feedback'), '网络异常：' + err.message, 'err');
    } finally {
      btn.disabled = false;
    }
  });

  $('btn-logout').addEventListener('click', async () => {
    await fetch('./api/auth/logout', { method: 'POST' });
    currentUser = null;
    if (activeEventSource) { activeEventSource.close(); activeEventSource = null; }
    $('log-terminal').innerHTML = '<div class="log-empty">等待任务启动...</div>';
    $('active-step-text').textContent = '暂无正在监控的任务，提交后将实时推流日志与每题命中率。';
    $('active-ratio').textContent = '0 / 0';
    $('active-progress').value = 0;
    $('btn-cancel-job').hidden = true;
    renderAuthState();
    loadJobs();
  });

  // ---------------- 5. 顶部 Tab 切换 ----------------
  const tabs = [...document.querySelectorAll('.nav-tab')];
  const panels = { run: $('panel-run'), kb: $('panel-kb'), billing: $('panel-billing') };

  const switchTab = (name) => {
    tabs.forEach((btn) => btn.setAttribute('aria-selected', btn.dataset.tab === name ? 'true' : 'false'));
    Object.entries(panels).forEach(([k, sec]) => { sec.hidden = k !== name; });
    if (name === 'billing' && currentUser) refreshBalance();
  };
  tabs.forEach((btn) => btn.addEventListener('click', () => switchTab(btn.dataset.tab)));
  $('btn-open-recharge-inline').addEventListener('click', () => switchTab('billing'));

  // ---------------- 6. 密码显示切换 ----------------
  const pwInput = $('password');
  const pwToggle = $('toggle-password');
  pwToggle.addEventListener('click', () => {
    const showing = pwInput.type === 'text';
    pwInput.type = showing ? 'password' : 'text';
    pwToggle.setAttribute('aria-pressed', showing ? 'false' : 'true');
    pwToggle.setAttribute('aria-label', showing ? '显示密码' : '隐藏密码');
    pwToggle.textContent = showing ? '显示' : '隐藏';
  });

  const STATUS_MAP = {
    queued: '排队中',
    running: '执行中',
    completed: '已完成',
    failed: '失败',
    risk_stop: '风控熔断',
    cancelled: '已取消',
    paid: '已到账',
    pending: '待支付',
  };
  const MODE_MAP = { preview: '审核单预演', fill: '自动回填', auto_submit: '自动提交' };

  // ---------------- 7. 健康状态、排队人数、58 本书与套餐 ----------------
  function renderQueueBar(q) {
    if (!q) return;
    const running = q.running || 0;
    const queued = q.queued || 0;
    const people = q.people || 0;
    const bar = $('queue-status-bar');
    if (running === 0 && queued === 0) {
      bar.innerHTML = '<span>当前服务器空闲：<strong>0 人排队</strong>，提交后立即执行</span><span>单并发防风控保护</span>';
    } else {
      bar.innerHTML = `<span>当前队列：<strong>${running} 个执行中 · ${queued} 个排队等待（共 ${people} 人）</strong></span><span>按提交顺序依次执行</span>`;
    }
  }

  async function loadHealth() {
    try {
      const r = await fetch('./api/health');
      const d = await r.json();
      if (d.ok) {
        const qText = (d.running_jobs || d.queue_depth)
          ? ` · 排队 ${d.queue_people} 人`
          : ' · 队列空闲';
        $('health-summary').textContent = `${d.kb_books} 本书 · ${d.kb_chunks.toLocaleString()} 块${qText}`;
        renderQueueBar({ running: d.running_jobs, queued: d.queue_depth, people: d.queue_people });
      }
    } catch {
      $('health-summary').textContent = '题库离线';
    }
  }

  async function loadBooksDatalist() {
    try {
      const r = await fetch('./api/kb/books');
      const d = await r.json();
      if (!d.ok) return;
      $('kb-books-datalist').innerHTML = d.books
        .map((b) => `<option value="${esc(b.book)}">${esc(b.series)} (${b.chunks} 块)</option>`)
        .join('');
    } catch {}
  }

  async function loadBillingPlans() {
    try {
      const r = await fetch('./api/billing/plans');
      const d = await r.json();
      if (!d.ok) return;
      $('plan-grid').innerHTML = d.plans.map((p) => `
        <div class="plan-card ${p.recommended ? 'is-rec' : ''}">
          <div class="plan-name">${esc(p.name)}</div>
          <div class="plan-price" id="price-${esc(p.id)}">${esc(p.price_label)}</div>
          <div class="plan-unit">${esc(p.unit_price)}</div>
          <div class="plan-desc">${esc(p.desc)}</div>
          ${p.allow_qty ? `
            <div class="plan-qty-row">
              <label for="qty-${esc(p.id)}">购买数量</label>
              <select id="qty-${esc(p.id)}" data-plan="${esc(p.id)}" data-fen="${p.amount_fen}">
                <option value="1">1 单元（¥0.25）</option>
                <option value="2">2 单元（¥0.50）</option>
                <option value="4">4 单元（¥1.00）</option>
                <option value="8">8 单元（¥2.00）</option>
              </select>
            </div>
          ` : ''}
          <button type="button" class="btn-tonal btn-order-plan" data-plan="${esc(p.id)}">购买 ${esc(p.price_label)}</button>
        </div>
      `).join('');

      document.querySelectorAll('.plan-qty-row select').forEach((sel) => {
        sel.addEventListener('change', () => {
          const total = ((Number(sel.dataset.fen) * Number(sel.value)) / 100).toFixed(2);
          const pid = sel.dataset.plan;
          $(`price-${pid}`).textContent = `¥${total}`;
          const btn = document.querySelector(`.btn-order-plan[data-plan="${pid}"]`);
          if (btn) btn.textContent = `购买 ¥${total}`;
        });
      });

      document.querySelectorAll('.btn-order-plan').forEach((btn) => {
        btn.addEventListener('click', () => {
          if (!currentUser) {
            openAuthModal('login', '充值前请先登录或注册你的 Unipus Studio 账号。');
            return;
          }
          const pid = btn.dataset.plan;
          const qtySel = $(`qty-${pid}`);
          createOrder(pid, qtySel ? Number(qtySel.value) : 1);
        });
      });

      $('channel-list').innerHTML = d.channels.map((ch) => `
        <li class="channel-item">
          <div class="channel-top">
            <span>${esc(ch.name)}</span>
            <span class="st-text ${ch.ready ? 'st-completed' : 'st-pending'}">${ch.ready ? '已就绪' : '接口预留'}</span>
          </div>
          <div class="channel-note">${esc(ch.note)}</div>
        </li>
      `).join('');
    } catch {}
  }

  // ---------------- 8. 余额、卡密兑换与下单 ----------------
  async function refreshBalance() {
    if (!currentUser) return;
    try {
      const r = await fetch('./api/billing/balance');
      if (r.status === 401) { currentUser = null; renderAuthState(); return; }
      const d = await r.json();
      if (!d.ok) return;
      currentUser = d.user;
      renderAuthState();
      renderOrders(d.orders || []);
    } catch {}
  }

  function renderOrders(orders) {
    const tb = $('orders-tbody');
    if (!orders.length) {
      tb.innerHTML = '<tr><td colspan="4" class="empty-cell">暂无充值订单</td></tr>';
      return;
    }
    tb.innerHTML = orders.map((o) => `
      <tr>
        <th>${esc(o.order_no)}</th>
        <td>${esc(o.plan_name)}</td>
        <td class="tabular-nums">+${esc(o.credits)} 单元</td>
        <td><span class="st-text st-${esc(o.status)}">${esc(STATUS_MAP[o.status] || o.status)}</span></td>
      </tr>
    `).join('');
  }

  async function createOrder(planId, quantity = 1) {
    try {
      const r = await fetch('./api/billing/order', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ plan_id: planId, quantity, channel: 'alipay' }),
      });
      const d = await r.json();
      if (r.status === 401 || d.need_auth) {
        openAuthModal('login', d.error || '请先登录账号再充值。');
        return;
      }
      if (!d.ok) {
        showBanner($('redeem-feedback'), d.error || '创建订单失败', 'err');
        return;
      }
      refreshBalance();
      openModal('充值订单已创建（支付通道预留）', `
        <p><strong>订单号：</strong>${esc(d.order_no)}</p>
        <p><strong>套餐：</strong>${esc(d.plan.name)}（+${esc(d.plan.credits)} 单元 · ${esc(d.plan.price_label)}）</p>
        <p style="color: var(--text-muted); margin-top: 10px;">${esc(d.message)}</p>
        <div class="review-card" style="margin-top: 14px;">
          <div class="review-head"><span>卡密体验提示</span><span>即时可用</span></div>
          <p style="margin: 0; font-size: var(--text-sm); color: var(--text-muted);">
            你可以在下方卡密框输入体验卡密 <code>VIVO-DEMO-2026</code> 验证加额闭环；配置支付宝当面付或易支付密钥后此处将展示实时收款码。
          </p>
        </div>
      `);
    } catch (e) {
      showBanner($('redeem-feedback'), '网络异常：' + e.message, 'err');
    }
  }

  $('redeem-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!currentUser) {
      openAuthModal('login', '兑换卡密前请先登录或注册账号。');
      return;
    }
    const code = $('redeem-code').value.trim();
    if (!code) { $('redeem-code').focus(); return; }
    try {
      const r = await fetch('./api/billing/redeem', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ code }),
      });
      const d = await r.json();
      if (r.status === 401 || d.need_auth) {
        openAuthModal('login', d.error || '请先登录账号。');
        return;
      }
      if (!d.ok) {
        showBanner($('redeem-feedback'), d.error || '兑换失败', 'err');
        return;
      }
      $('redeem-code').value = '';
      showBanner($('redeem-feedback'), `兑换成功！已到账 +${d.added_credits} 单元，当前总余额 ${d.credits} 单元。`, 'ok');
      refreshBalance();
    } catch (err) {
      showBanner($('redeem-feedback'), '请求失败：' + err.message, 'err');
    }
  });

  // ---------------- 9. 探测课程（需登录） ----------------
  $('btn-probe-courses').addEventListener('click', async () => {
    if (!currentUser) {
      openAuthModal('login', '拉取 U校园课程需要先登录或注册账号。');
      return;
    }
    const account = $('account').value.trim();
    const password = $('password').value;
    if (!account || !password) {
      showBanner($('form-feedback'), '拉取课程需要先填写 U校园账号和密码。', 'err');
      return;
    }
    const btn = $('btn-probe-courses');
    btn.disabled = true;
    btn.textContent = '拉取中...';
    showBanner($('form-feedback'), '正在启动临时无头浏览器登录并扫描你的 U校园课程（约 15 秒）...', 'info');
    try {
      const r = await fetch('./api/courses/probe', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ account, password }),
      });
      const d = await r.json();
      if (r.status === 401 && d.need_auth) {
        openAuthModal('login', d.error);
        return;
      }
      if (!d.ok) {
        showBanner($('form-feedback'), d.error || '拉取课程失败', 'err');
        return;
      }
      const listEl = $('probe-list');
      if (!d.courses?.length) {
        listEl.hidden = true;
        showBanner($('form-feedback'), '账号登录成功，但未检测到可见课程卡片。', 'info');
        return;
      }
      listEl.hidden = false;
      listEl.innerHTML = d.courses.map((c) => `
        <button type="button" class="probe-item" data-title="${esc(c.title)}" data-book="${esc(c.suggested_book)}">
          <span>${esc(c.title)}${c.expired ? '（已过期）' : ''}</span>
          <span class="probe-item-action">选用</span>
        </button>
      `).join('');
      listEl.querySelectorAll('.probe-item').forEach((item) => {
        item.addEventListener('click', () => {
          $('course-name').value = item.dataset.title;
          $('book-query').value = item.dataset.book;
          listEl.hidden = true;
          showBanner($('form-feedback'), `已选定课程《${item.dataset.title}》，自动匹配知识库：${item.dataset.book}`, 'ok');
        });
      });
      showBanner($('form-feedback'), `成功读取 ${d.courses.length} 门课程，请点击上方列表选择。`, 'ok');
    } catch (err) {
      showBanner($('form-feedback'), '拉取异常：' + err.message, 'err');
    } finally {
      btn.disabled = false;
      btn.textContent = '拉取课程';
    }
  });

  // ---------------- 10. 提交自动任务与实时 SSE 监听 ----------------
  let activeEventSource = null;
  let activeJobId = null;

  function appendLogLine(ts, level, message) {
    const term = $('log-terminal');
    if (term.querySelector('.log-empty')) term.innerHTML = '';
    const div = document.createElement('div');
    div.className = `log-line level-${level || 'info'}`;
    div.innerHTML = `<span class="log-ts">[${esc(ts)}]</span>${esc(message)}`;
    term.append(div);
    term.scrollTop = term.scrollHeight;
  }

  function updateMonitorJob(job) {
    if (!job) return;
    activeJobId = job.id;
    const total = job.progress_total || 0;
    const done = job.progress_done || 0;
    const pct = total > 0 ? Math.round((done / total) * 100) : (job.status === 'completed' ? 100 : 12);
    $('active-step-text').textContent = `[${STATUS_MAP[job.status] || job.status}] ${job.current_step || ''}`;
    $('active-ratio').textContent = `${done} / ${total}`;
    $('active-progress').value = pct;
    const active = job.status === 'queued' || job.status === 'running';
    $('btn-cancel-job').hidden = !active;
  }

  function watchJob(jobId) {
    if (activeEventSource) { activeEventSource.close(); activeEventSource = null; }
    $('log-terminal').innerHTML = '';
    const es = new EventSource(`./api/jobs/${encodeURIComponent(jobId)}/stream`);
    activeEventSource = es;
    es.onmessage = (ev) => {
      try {
        const data = JSON.parse(ev.data);
        if (data.type === 'status' && data.job) {
          updateMonitorJob(data.job);
          if (['completed', 'failed', 'risk_stop', 'cancelled'].includes(data.job.status)) {
            loadJobs();
            loadHealth();
            refreshBalance();
          }
        } else if (data.type === 'log') {
          appendLogLine(data.ts, data.level, data.message);
        }
      } catch {}
    };
    es.onerror = () => { es.close(); activeEventSource = null; };
  }

  $('btn-cancel-job').addEventListener('click', async () => {
    if (!activeJobId) return;
    await fetch(`./api/jobs/${encodeURIComponent(activeJobId)}/cancel`, { method: 'POST' });
    loadJobs();
    loadHealth();
    refreshBalance();
  });

  $('job-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!currentUser) {
      openAuthModal('login', '提交自动作答任务前请先登录或注册账号（注册即送 3 单元体验额度）。');
      return;
    }
    const form = e.currentTarget;
    if (!form.checkValidity()) {
      const firstBad = form.querySelector(':invalid');
      if (firstBad) {
        if (!supportsUserInvalid) dirtyMap.set(firstBad, { touched: true, show: true });
        syncFieldState(firstBad, true);
        firstBad.focus();
      }
      return;
    }
    const fd = new FormData(form);
    const a = Number(uStart.value);
    const b = Number(uEnd.value);
    const unitSpec = a === b ? String(a) : `${a}-${b}`;

    const payload = {
      account: fd.get('account'),
      password: fd.get('password'),
      course_name: fd.get('course_name'),
      book_query: fd.get('book_query'),
      unit_spec: unitSpec,
      mode: fd.get('mode'),
      unit_stay_min: Number(fd.get('unit_stay_min') ?? 10),
      stay_min: Number(fd.get('stay_min') || 0),
      required_only: $('required-only').checked,
      include_done: $('include-done').checked,
    };

    const btn = $('btn-submit-job');
    btn.disabled = true;
    btn.textContent = '提交中...';
    try {
      const r = await fetch('./api/jobs', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const d = await r.json();
      if (r.status === 401 || d.need_auth) {
        openAuthModal('login', d.error || '请先登录账号。');
        return;
      }
      if (!d.ok) {
        showBanner($('form-feedback'), d.error || '提交任务失败', 'err');
        return;
      }
      showBanner($('form-feedback'), `任务已入队（${d.job.id}），剩余额度 ${d.remaining_credits} 单元，正在实时监听进度...`, 'ok');
      refreshBalance();
      loadJobs();
      loadHealth();
      watchJob(d.job.id);
    } catch (err) {
      showBanner($('form-feedback'), '网络异常：' + err.message, 'err');
    } finally {
      btn.disabled = false;
      btn.textContent = '提交任务开始执行';
    }
  });

  // ---------------- 11. 仅显示当前账号的历史任务 ----------------
  async function loadJobs() {
    try {
      const r = await fetch('./api/jobs');
      const d = await r.json();
      if (!d.ok) return;
      renderQueueBar(d.queue);
      const tb = $('jobs-tbody');
      if (!d.logged_in) {
        tb.innerHTML = '<tr><td colspan="5" class="empty-cell">游客无法查看他人记录，登录后将仅展示你自己的历史任务</td></tr>';
        return;
      }
      if (!d.jobs.length) {
        tb.innerHTML = '<tr><td colspan="5" class="empty-cell">当前账号暂无任务记录</td></tr>';
        return;
      }
      tb.innerHTML = d.jobs.map((j) => {
        const courseLabel = j.summary?.course || j.course_name || '自动识别课程';
        return `
          <tr>
            <th>
              <div>${esc(courseLabel)}</div>
              <div style="font-size: 0.78rem; color: var(--text-muted); font-weight: 400;">${esc(j.display_account)} · ${esc(j.created_at.slice(5, 16).replace('T', ' '))}</div>
            </th>
            <td>U${esc(j.unit_spec)} · ${esc(MODE_MAP[j.mode] || j.mode)}</td>
            <td class="tabular-nums">${j.progress_done}/${j.progress_total}</td>
            <td><span class="st-text st-${esc(j.status)}">${esc(STATUS_MAP[j.status] || j.status)}</span></td>
            <td>
              <button type="button" class="link-btn btn-inspect-job" data-id="${esc(j.id)}">查看审核单</button>
            </td>
          </tr>
        `;
      }).join('');

      tb.querySelectorAll('.btn-inspect-job').forEach((btn) => {
        btn.addEventListener('click', () => inspectJob(btn.dataset.id));
      });
    } catch {}
  }

  async function inspectJob(jobId) {
    try {
      const r = await fetch(`./api/jobs/${encodeURIComponent(jobId)}`);
      const d = await r.json();
      if (!d.ok) return;
      const j = d.job;
      watchJob(jobId);
      const tasks = j.summary?.tasks || [];
      const tasksHtml = tasks.length
        ? tasks.map((t) => `
            <div class="review-card">
              <div class="review-head">
                <span>U${esc(t.unit)} · ${esc(t.section)} · ${esc(t.title)}</span>
                <span class="st-text ${t.confidence === 'HIGH' ? 'st-completed' : 'st-pending'}">${esc(t.confidence)} · ${Math.round((t.hit_rate || 0) * 100)}%</span>
              </div>
              <div style="font-size: var(--text-sm); color: var(--text-muted); margin-bottom: 6px;">状态：${esc(t.status)}${t.matched_section ? ' · 命中块：' + esc(t.matched_section) : ''}</div>
              ${t.items?.length ? `<ol class="review-items">${t.items.map((it) => `<li>[${esc(it.type)}] ${esc(it.answer)}</li>`).join('')}</ol>` : ''}
            </div>
          `).join('')
        : `<p style="color: var(--text-muted);">暂无明细题目审核单${j.error ? '（原因：' + esc(j.error) + '）' : ''}。</p>`;

      openModal(`任务审核单 · ${j.id}`, `
        <p><strong>课程：</strong>${esc(j.summary?.course || j.course_name || '自动识别')} · <strong>匹配教材：</strong>${esc(j.summary?.matched_book || j.book_query || '-')}</p>
        <p><strong>状态：</strong>${esc(STATUS_MAP[j.status] || j.status)} · <strong>进度：</strong>${j.progress_done}/${j.progress_total}</p>
        <div class="divider"></div>
        ${tasksHtml}
      `);
    } catch {}
  }

  $('btn-refresh-jobs').addEventListener('click', () => { loadJobs(); loadHealth(); });

  // ---------------- 12. 知识库毫秒秒查（游客免费） ----------------
  $('kb-search-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const q = $('kb-q').value.trim();
    if (!q) { $('kb-q').focus(); return; }
    const params = new URLSearchParams({ q });
    if ($('kb-book').value.trim()) params.set('book', $('kb-book').value.trim());
    if ($('kb-unit').value.trim()) params.set('unit', $('kb-unit').value.trim());

    $('kb-meta').textContent = '检索中...';
    try {
      const r = await fetch(`./api/kb/search?${params.toString()}`);
      const d = await r.json();
      if (!d.ok) { $('kb-meta').textContent = d.error || '检索失败'; return; }
      $('kb-meta').textContent = `命中 ${d.total} 条结果 · 本地检索耗时 ${d.elapsed_ms} ms`;
      if (!d.hits.length) {
        $('kb-results').innerHTML = '<div class="kb-hit">未匹配到相关内容，请尝试缩短关键词或放宽教材/单元过滤。</div>';
        return;
      }
      $('kb-results').innerHTML = d.hits.map((h) => `
        <article class="kb-hit">
          <div class="kb-hit-head">
            <span class="kb-hit-title">${esc(h.book)} · Unit ${esc(h.unit ?? '-')} · ${esc(h.section || '')}</span>
            <span class="kb-hit-score">相关度 ${Number(h.score || 0).toFixed(2)}</span>
          </div>
          <pre class="kb-hit-body">${esc(h.text || '')}</pre>
        </article>
      `).join('');
    } catch (err) {
      $('kb-meta').textContent = '请求失败：' + err.message;
    }
  });

  // 启动加载
  loadHealth();
  loadBooksDatalist();
  loadBillingPlans();
  refreshMe();
  setInterval(loadHealth, 15000);
})();
