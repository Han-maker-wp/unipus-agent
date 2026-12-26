(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  let currentUser = null;
  let siteInfoCache = { announcements: [], contact: {}, promos: [] };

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

  // ---------------- 1. 多选目标单元 + 扫描必修目录 ----------------
  const uStart = $('unit-start');
  const uEnd = $('unit-end');
  const uCountLabel = $('unit-count-label');
  const unitGrid = $('unit-grid');
  let scannedUnitsData = null; // [{unit, label, total_tasks, required_total, required_todo, required_done, optional_total, has_required}]

  function populateRangeSelects(unitNums) {
    const nums = unitNums && unitNums.length ? unitNums : [1, 2, 3, 4, 5, 6, 7, 8];
    const prevA = Number(uStart.value) || nums[0];
    const prevB = Number(uEnd.value) || nums[nums.length - 1];
    uStart.innerHTML = '';
    uEnd.innerHTML = '';
    nums.forEach((n) => {
      uStart.add(new Option(`Unit ${n}`, String(n)));
      uEnd.add(new Option(`Unit ${n}`, String(n)));
    });
    uStart.value = nums.includes(prevA) ? String(prevA) : String(nums[0]);
    uEnd.value = nums.includes(prevB) ? String(prevB) : String(nums[nums.length - 1]);
  }

  function getSelectedUnits() {
    return [...unitGrid.querySelectorAll('.unit-cb:checked')]
      .map((cb) => Number(cb.value))
      .filter((n) => Number.isFinite(n))
      .sort((a, b) => a - b);
  }

  function updateUnitCountLabel() {
    const selected = getSelectedUnits();
    const mode = document.querySelector('input[name="mode"]:checked')?.value || 'auto_submit';
    const costNote = mode === 'preview' ? '预演免费' : `预计 ${selected.length} 额度`;
    uCountLabel.textContent = selected.length
      ? `（已选 ${selected.length} 个单元 · ${costNote}）`
      : '（未选择单元）';
  }

  function renderUnitGrid(unitsList, defaultCheckedSet) {
    const items = unitsList || Array.from({ length: 8 }, (_, idx) => ({
      unit: idx + 1,
      label: `Unit ${idx + 1}`,
      scanned: false,
    }));
    unitGrid.innerHTML = items.map((u) => {
      const checked = defaultCheckedSet.has(u.unit) ? 'checked' : '';
      let cls = '';
      let sub = '待扫描 · 手选';
      if (u.scanned !== false && typeof u.required_total === 'number') {
        if (u.required_todo > 0) {
          cls = 'has-todo';
          sub = `待做 ${u.required_todo} / ${u.required_total} 项必修`;
        } else if (u.required_total > 0) {
          cls = 'all-done';
          sub = `必修已完成 (${u.required_done})`;
        } else {
          cls = 'no-req';
          sub = u.optional_total > 0 ? `无必修（选修 ${u.optional_total}）` : '无必修任务';
        }
      }
      return `
        <label class="unit-chip ${cls}">
          <input type="checkbox" class="unit-cb" value="${u.unit}" ${checked}>
          <span class="unit-chip-body">
            <span class="unit-chip-title">Unit ${u.unit}</span>
            <span class="unit-chip-sub">${esc(sub)}</span>
          </span>
        </label>
      `;
    }).join('');
    unitGrid.querySelectorAll('.unit-cb').forEach((cb) => {
      cb.addEventListener('change', updateUnitCountLabel);
    });
    updateUnitCountLabel();
  }

  // 初始化默认 1~8 单元，默认勾选 Unit 1
  populateRangeSelects([1, 2, 3, 4, 5, 6, 7, 8]);
  uStart.value = '1';
  uEnd.value = '1';
  renderUnitGrid(null, new Set([1]));

  uStart.addEventListener('change', () => {
    if (Number(uEnd.value) < Number(uStart.value)) uEnd.value = uStart.value;
  });
  uEnd.addEventListener('change', () => {
    if (Number(uStart.value) > Number(uEnd.value)) uStart.value = uEnd.value;
  });

  $('btn-apply-range').addEventListener('click', () => {
    const a = Number(uStart.value);
    const b = Number(uEnd.value);
    const lo = Math.min(a, b);
    const hi = Math.max(a, b);
    const skipEmpty = Boolean(scannedUnitsData);
    unitGrid.querySelectorAll('.unit-cb').forEach((cb) => {
      const n = Number(cb.value);
      if (n < lo || n > hi) {
        cb.checked = false;
        return;
      }
      if (skipEmpty) {
        const info = scannedUnitsData.find((x) => x.unit === n);
        cb.checked = info ? info.required_total > 0 : true;
      } else {
        cb.checked = true;
      }
    });
    updateUnitCountLabel();
  });

  $('btn-select-required').addEventListener('click', () => {
    if (!scannedUnitsData) return;
    const todoSet = new Set(scannedUnitsData.filter((u) => u.required_todo > 0).map((u) => u.unit));
    const fallbackSet = todoSet.size ? todoSet : new Set(scannedUnitsData.filter((u) => u.required_total > 0).map((u) => u.unit));
    unitGrid.querySelectorAll('.unit-cb').forEach((cb) => {
      cb.checked = fallbackSet.has(Number(cb.value));
    });
    updateUnitCountLabel();
  });

  $('btn-clear-units').addEventListener('click', () => {
    unitGrid.querySelectorAll('.unit-cb').forEach((cb) => { cb.checked = false; });
    updateUnitCountLabel();
  });

  document.querySelectorAll('input[name="mode"]').forEach((r) => {
    r.addEventListener('change', updateUnitCountLabel);
  });

  // 扫描必修目录按钮
  $('btn-scan-units').addEventListener('click', async () => {
    if (!currentUser) {
      openAuthModal('login', '扫描课程必修目录需要先登录或注册账号。');
      return;
    }
    const account = $('account').value.trim();
    const password = $('password').value;
    if (!account || !password) {
      showBanner($('form-feedback'), '扫描必修目录需要先填写 U校园账号和密码。', 'err');
      return;
    }
    const btn = $('btn-scan-units');
    btn.disabled = true;
    btn.textContent = '扫描中...';
    showBanner($('form-feedback'), '正在登录 U校园逐单元扫描老师设定的必修任务（约 20–35 秒），请稍候...', 'info');
    try {
      const r = await fetch('./api/courses/scan-units', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          account,
          password,
          course_name: $('course-name').value.trim(),
        }),
      });
      const d = await r.json();
      if (r.status === 401 && d.need_auth) {
        openAuthModal('login', d.error);
        return;
      }
      if (!d.ok) {
        showBanner($('form-feedback'), d.error || '扫描必修目录失败', 'err');
        return;
      }
      if (d.course && !$('course-name').value.trim()) $('course-name').value = d.course;
      if (d.suggested_book && !$('book-query').value.trim()) $('book-query').value = d.suggested_book;

      scannedUnitsData = d.units || [];
      const nums = scannedUnitsData.map((u) => u.unit);
      populateRangeSelects(nums);

      const todoUnits = scannedUnitsData.filter((u) => u.required_todo > 0);
      const reqUnits = scannedUnitsData.filter((u) => u.required_total > 0);
      const defaultChecked = new Set(todoUnits.map((u) => u.unit));
      renderUnitGrid(scannedUnitsData, defaultChecked);
      $('btn-select-required').hidden = false;

      if (todoUnits.length > 0) {
        $('unit-scan-hint').textContent = `已扫描《${d.course}》：共 ${scannedUnitsData.length} 个单元，${reqUnits.length} 个含必修任务，其中 ${todoUnits.length} 个有待做必修，已自动为你勾选（也可手动增删）。`;
        showBanner($('form-feedback'), `扫描完成！已自动勾选 ${todoUnits.length} 个含待做必修任务的单元，无必修单元已自动排除。`, 'ok');
      } else if (reqUnits.length > 0) {
        $('unit-scan-hint').textContent = `已扫描《${d.course}》：${reqUnits.length} 个必修单元均已完成！如需用预演模式复核，可手动勾选对应单元并勾选「包含已完成任务」。`;
        showBanner($('form-feedback'), `扫描完成：《${d.course}》的全部 ${reqUnits.length} 个必修单元都已完成啦！`, 'ok');
      } else {
        $('unit-scan-hint').textContent = `已扫描《${d.course}》：共 ${scannedUnitsData.length} 个单元，未检测到老师标记的「必修」任务。`;
        showBanner($('form-feedback'), `扫描完成，未检测到标记为「必修」的任务；如需做选修题，可取消勾选下方「仅做必修」。`, 'info');
      }
    } catch (err) {
      showBanner($('form-feedback'), '扫描异常：' + err.message, 'err');
    } finally {
      btn.disabled = false;
      btn.textContent = '扫描必修目录';
    }
  });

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
  const reportDialog = $('report-dialog');
  bindDialogLightDismiss(detailDialog);
  bindDialogLightDismiss(authDialog);
  bindDialogLightDismiss(reportDialog);

  $('dialog-close').addEventListener('click', () => detailDialog.close());
  $('auth-dialog-close').addEventListener('click', () => authDialog.close());
  $('report-dialog-close').addEventListener('click', () => reportDialog.close());

  let orderPollTimer = null;
  let orderCountdownTimer = null;
  function stopOrderPolling() {
    if (orderPollTimer) { clearInterval(orderPollTimer); orderPollTimer = null; }
    if (orderCountdownTimer) { clearInterval(orderCountdownTimer); orderCountdownTimer = null; }
  }
  detailDialog.addEventListener('close', stopOrderPolling);

  const openModal = (title, html) => {
    stopOrderPolling();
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
      if ($('ref-guest-tip')) $('ref-guest-tip').hidden = true;
      if ($('ref-user-box')) $('ref-user-box').hidden = false;
      const shareOrigin = window.location.origin + window.location.pathname.replace(/index\.html$/, '');
      if ($('ref-link-input')) $('ref-link-input').value = `${shareOrigin}?ref=${encodeURIComponent(currentUser.username)}`;
      const ic = currentUser.invite_count || 0;
      const imax = currentUser.referral_max || 10;
      const ibonus = currentUser.referral_bonus || 2;
      if ($('ref-progress-badge')) $('ref-progress-badge').textContent = `已邀 ${ic}/${imax} 人 · 已赚 +${ic * ibonus} 单元`;
    } else {
      $('orders-tbody').innerHTML = '<tr><td colspan="5" class="empty-cell">登录后查看你的充值订单</td></tr>';
      if ($('ref-guest-tip')) $('ref-guest-tip').hidden = false;
      if ($('ref-user-box')) $('ref-user-box').hidden = true;
      if ($('ref-progress-badge')) $('ref-progress-badge').textContent = '最高领 20 单元';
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
      let savedRef = '';
      try { savedRef = localStorage.getItem('unipus_ref') || ''; } catch {}
      const r = await fetch('./api/auth/register', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          username: fd.get('username'),
          email: fd.get('email'),
          password: fd.get('password'),
          ref: savedRef,
        }),
      });
      const d = await r.json();
      if (!d.ok) {
        showBanner($('auth-feedback'), d.error || '注册失败', 'err');
        return;
      }
      try { localStorage.removeItem('unipus_ref'); } catch {}
      currentUser = d.user;
      form.reset();
      authDialog.close();
      renderAuthState();
      refreshBalance();
      if (d.referral_bonus > 0) {
        showBanner($('redeem-feedback'), `注册成功！已获赠新手 3 单元 + 好友邀请奖励 +${d.referral_bonus} 单元，当前共 ${d.user.credits} 单元！`, 'ok');
      }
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
      tb.innerHTML = '<tr><td colspan="5" class="empty-cell">暂无充值订单</td></tr>';
      return;
    }
    tb.innerHTML = orders.map((o) => {
      const payFen = o.pay_amount_fen || o.amount_fen || 0;
      const amtStr = payFen > 0 ? ` · ¥${(payFen / 100).toFixed(2)}` : '';
      const isPending = o.status === 'pending';
      return `
      <tr>
        <th>${esc(o.order_no)}</th>
        <td>${esc(o.plan_name)}${amtStr}</td>
        <td class="tabular-nums">+${esc(o.credits)} 单元</td>
        <td><span class="st-text st-${esc(o.status)}">${esc(STATUS_MAP[o.status] || o.status)}</span></td>
        <td>
          ${isPending
            ? `<div style="display:inline-flex;gap:8px;flex-wrap:wrap;">
                 <button type="button" class="link-btn btn-repay-order" data-ono="${esc(o.order_no)}" data-plan="${esc(o.plan_name)}" data-credits="${esc(o.credits)}" data-fen="${payFen}" data-orig="${o.amount_fen || payFen}" data-exp="${esc(o.expire_at || '')}">去支付</button>
                 <button type="button" class="link-btn btn-cancel-order" data-ono="${esc(o.order_no)}" style="color: var(--danger);">取消</button>
               </div>`
            : '<span style="color:var(--text-muted);">-</span>'}
        </td>
      </tr>
    `;
    }).join('');

    tb.querySelectorAll('.btn-cancel-order').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const ono = btn.dataset.ono;
        if (!confirm(`确定取消待支付订单 ${ono} 吗？`)) return;
        btn.disabled = true;
        try {
          const r = await fetch(`./api/billing/order/${encodeURIComponent(ono)}/cancel`, { method: 'POST' });
          const d = await r.json();
          if (!d.ok) {
            showBanner($('redeem-feedback'), d.error || '取消订单失败', 'err');
            return;
          }
          showBanner($('redeem-feedback'), `订单 ${ono} 已取消。`, 'info');
          refreshBalance();
        } catch (err) {
          showBanner($('redeem-feedback'), '网络异常：' + err.message, 'err');
        } finally {
          btn.disabled = false;
        }
      });
    });

    const orderMap = new Map(orders.map((o) => [o.order_no, o]));
    tb.querySelectorAll('.btn-repay-order').forEach((btn) => {
      btn.addEventListener('click', () => {
        const rawOrder = orderMap.get(btn.dataset.ono);
        const payFen = Number(btn.dataset.fen || 0);
        const origFen = Number(btn.dataset.orig || payFen);
        showOrderPaymentModal({
          order_no: btn.dataset.ono,
          plan: {
            name: btn.dataset.plan,
            credits: Number(btn.dataset.credits || 0),
            amount_fen: origFen,
            pay_amount_fen: payFen,
            discount_fen: Math.max(0, origFen - payFen),
            price_label: `¥${(origFen / 100).toFixed(2)}`,
            pay_price_label: `¥${(payFen / 100).toFixed(2)}`,
          },
          expire_at: btn.dataset.exp || '',
          qr_codes: rawOrder?.qr_codes || { wechat: './pay/wechat.png', alipay: './pay/alipay.png', wechat_fixed: false, alipay_fixed: false },
          remark_hint: currentUser?.username || btn.dataset.ono,
        });
      });
    });
  }

  function openBuyCardModal() {
    const shop = siteInfoCache?.shop || {};
    const btns = [];
    if (shop.xianyu_url) {
      btns.push(`<a class="btn-primary promo-link" href="${esc(shop.xianyu_url)}" target="_blank" rel="noopener noreferrer">闲鱼 24h 自动发卡</a>`);
    }
    if (shop.pdd_url) {
      btns.push(`<a class="btn-tonal promo-link" href="${esc(shop.pdd_url)}" target="_blank" rel="noopener noreferrer">拼多多自动发卡</a>`);
    }
    if (shop.taobao_url) {
      btns.push(`<a class="btn-tonal promo-link" href="${esc(shop.taobao_url)}" target="_blank" rel="noopener noreferrer">淘宝自动发卡</a>`);
    }
    const shopBlock = btns.length
      ? `<div style="display:flex;flex-wrap:wrap;gap:10px;margin:12px 0 16px;">${btns.join('')}</div>`
      : `<div class="order-remark-box" style="margin: 12px 0 16px;">
           <strong>自助购卡渠道（24 小时自动发货）：</strong><br>
           在 <strong>闲鱼 / 拼多多</strong> 搜索 <code>U校园 58本</code> 即可拍下秒发卡密，或点下方直接联系站长获取卡密（也可以直接在充值页下方扫码下单）。
         </div>`;
    openModal('购买自动发货卡密（0 秒到账）', `
      <p style="margin-top:0;color:var(--text-muted);font-size:var(--text-sm);">购买卡密后复制粘贴到「卡密即时兑换」框中，<strong>0 秒全自动到账</strong>，无需等待人工核销。</p>
      ${shopBlock}
      <div class="table-wrapper" style="margin-bottom:14px;">
        <table class="data-table">
          <thead><tr><th>卡密规格</th><th>含单元额度</th><th>参考价</th></tr></thead>
          <tbody>
            <tr><th>体验单单元卡</th><td>1 单元</td><td><strong>¥0.25</strong></td></tr>
            <tr><th>半本精简卡</th><td>4 单元</td><td><strong>¥0.88</strong></td></tr>
            <tr><th>整本教材卡（热销）</th><td>8 单元</td><td><strong>¥0.99</strong></td></tr>
            <tr><th>双书学期卡</th><td>16 单元</td><td><strong>¥1.88</strong></td></tr>
          </tbody>
        </table>
      </div>
      <div style="display:flex;gap:10px;flex-wrap:wrap;">
        <button type="button" class="btn-tonal" id="btn-buycard-contact">联系站长直接购卡</button>
        <button type="button" class="icon-btn" id="btn-buycard-close">返回兑换</button>
      </div>
    `);
    $('btn-buycard-contact')?.addEventListener('click', () => openContactModal());
    $('btn-buycard-close')?.addEventListener('click', () => detailDialog.close());
  }

  $('btn-buy-card')?.addEventListener('click', openBuyCardModal);

  function showOrderPaymentModal(d) {
      const remark = d.remark_hint || currentUser?.username || d.order_no;
      const payFen = d.plan.pay_amount_fen || d.plan.amount_fen;
      const payPrice = d.plan.pay_price_label || `¥${(payFen / 100).toFixed(2)}`;
      const payNumStr = (payFen / 100).toFixed(2);
      const discountFen = d.plan.discount_fen || 0;
      const wxFixed = !!d.qr_codes?.wechat_fixed;
      const aliFixed = !!d.qr_codes?.alipay_fixed;
      const expireMs = d.expire_at ? new Date(d.expire_at).getTime() : (Date.now() + 10 * 60 * 1000);

      openModal(`请支付 ${payPrice} · 自动到账监听中`, `
        <div class="pay-hero-box">
          <div class="pay-hero-top">
            <span class="pay-hero-label">本单精确应付金额</span>
            <span class="pay-countdown" id="pay-countdown">剩余 10:00</span>
          </div>
          <div class="pay-hero-amount-row">
            <strong class="pay-hero-amount">${esc(payPrice)}</strong>
            <button type="button" class="btn-tonal btn-sm" id="btn-copy-pay-amt">复制金额 ${esc(payNumStr)}</button>
          </div>
          ${discountFen > 0
            ? `<div class="pay-hero-warn">原价 ${esc(d.plan.price_label)} · 为避免并发重单已立减 ¥${(discountFen / 100).toFixed(2)}，<strong>请务必按精确金额 ${esc(payPrice)} 付款</strong>，系统即可秒级自动加额！</div>`
            : `<div class="pay-hero-hint">请按精确金额 <strong>${esc(payPrice)}</strong> 扫码支付（套餐：${esc(d.plan.name)} · +${esc(d.plan.credits)} 单元），付款后 1–3 秒自动到账！</div>`
          }
        </div>
        <div class="pay-live-bar" id="pay-live-bar">
          <span class="pay-pulse-dot" aria-hidden="true"></span>
          <span id="pay-live-text">正在自动检测收款到账，付款后无需刷新页面…</span>
        </div>
        <div class="qr-grid">
          <figure class="qr-card qr-wechat">
            <div class="qr-frame">
              <img src="${esc(d.qr_codes?.wechat || './pay/wechat.png')}" alt="微信收款二维码" width="160" height="160">
            </div>
            <figcaption>
              <span class="qr-title">微信支付</span>
              <span class="qr-sub ${wxFixed ? 'qr-fixed-tag' : ''}">${wxFixed ? `固定金额码 · 扫码免输 ${esc(payPrice)}` : `扫码输入精确金额 ${esc(payPrice)}`}</span>
            </figcaption>
          </figure>
          <figure class="qr-card qr-alipay">
            <div class="qr-frame">
              <img src="${esc(d.qr_codes?.alipay || './pay/alipay.png')}" alt="支付宝收款二维码" width="160" height="160">
            </div>
            <figcaption>
              <span class="qr-title">支付宝</span>
              <span class="qr-sub ${aliFixed ? 'qr-fixed-tag' : ''}">${aliFixed ? `固定金额码 · 扫码免输 ${esc(payPrice)}` : `扫码输入精确金额 ${esc(payPrice)}`}</span>
            </figcaption>
          </figure>
        </div>
        <div class="order-remark-box" style="margin-top: 12px;">
          <strong>订单号：</strong><code>${esc(d.order_no)}</code> · 备选转账备注：<code>${esc(remark)}</code>
        </div>
        <p style="color: var(--text-muted); font-size: var(--text-sm); margin-top: 12px;">
          若超过 1 分钟未自动到账（如不小心付错金额），可<button type="button" class="link-btn" data-open-contact-inline>联系站长极速补单</button>；或直接在充值页兑换自动发货卡密。
        </p>
      `);

      $('dialog-body').querySelector('[data-open-contact-inline]')?.addEventListener('click', () => openContactModal());
      $('btn-copy-pay-amt')?.addEventListener('click', async () => {
        try {
          await navigator.clipboard.writeText(payNumStr);
          const b = $('btn-copy-pay-amt');
          if (b) { b.textContent = `已复制 ${payNumStr}`; setTimeout(() => { b.textContent = `复制金额 ${payNumStr}`; }, 1800); }
        } catch {}
      });

      const updateCountdown = () => {
        const el = $('pay-countdown');
        if (!el) return;
        const left = Math.max(0, Math.floor((expireMs - Date.now()) / 1000));
        const mm = String(Math.floor(left / 60)).padStart(2, '0');
        const ss = String(left % 60).padStart(2, '0');
        el.textContent = left > 0 ? `剩余 ${mm}:${ss}` : '已过锁单期';
      };
      updateCountdown();
      orderCountdownTimer = setInterval(updateCountdown, 1000);

      orderPollTimer = setInterval(async () => {
        try {
          const pr = await fetch(`./api/billing/order/${encodeURIComponent(d.order_no)}`);
          if (!pr.ok) return;
          const pd = await pr.json();
          if (pd.ok && pd.order?.status === 'paid') {
            stopOrderPolling();
            refreshBalance();
            $('dialog-title').textContent = '充值已自动到账！';
            $('dialog-body').innerHTML = `
              <div class="pay-success-box">
                <div class="pay-success-icon">✓</div>
                <h3>收款确认成功，额度已自动到账！</h3>
                <p>订单 <code>${esc(d.order_no)}</code> 已实付 <strong>${esc(payPrice)}</strong>，已为您的账户自动增加 <strong>+${esc(d.plan.credits)} 单元</strong>。</p>
                <p style="font-size: var(--text-sm); color: var(--text-muted);">当前最新可用余额：<strong>${esc(pd.user_credits)} 单元</strong></p>
                <div style="margin-top: 16px;">
                  <button type="button" class="btn-primary" id="btn-pay-done-close">立即开始使用</button>
                </div>
              </div>
            `;
            $('btn-pay-done-close')?.addEventListener('click', () => detailDialog.close());
          } else if (pd.ok && pd.expired) {
            const lt = $('pay-live-text');
            if (lt) lt.textContent = '该订单已超过 10 分钟锁单期，若尚未支付请取消后重新下单；若已支付请等待片刻或联系站长核销。';
          }
        } catch {}
      }, 2500);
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
      showOrderPaymentModal(d);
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
          scannedUnitsData = null;
          $('btn-select-required').hidden = true;
          $('unit-scan-hint').textContent = `已选课程《${item.dataset.title}》，点击上方「扫描必修目录」即可精准查看每个单元的必修任务分布。`;
          renderUnitGrid(null, new Set([1]));
          showBanner($('form-feedback'), `已选定课程《${item.dataset.title}》，可点击「扫描必修目录」自动勾选必修单元。`, 'ok');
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
    const selectedUnits = getSelectedUnits();
    if (!selectedUnits.length) {
      showBanner($('form-feedback'), '请至少勾选 1 个目标单元（或先点击「扫描必修目录」）。', 'err');
      return;
    }
    const unitSpec = selectedUnits.join(',');

    const payload = {
      account: fd.get('account'),
      password: fd.get('password'),
      course_name: fd.get('course_name'),
      book_query: fd.get('book_query'),
      unit_spec: unitSpec,
      mode: fd.get('mode'),
      unit_stay_min: Number(fd.get('unit_stay_min') || 0),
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

  // ---------------- 13. 铃铛公告弹窗（未读/新消息自动弹出）、站长联系与知识库上下广告位 ----------------
  const NOTICE_READ_KEY = 'unipus_read_notice_id';
  let lastPopupNoticeId = 0;

  function getReadNoticeId() {
    try { return Number(localStorage.getItem(NOTICE_READ_KEY) || 0) || 0; } catch { return 0; }
  }

  function setReadNoticeId(id) {
    try { localStorage.setItem(NOTICE_READ_KEY, String(id)); } catch {}
    updateBellDot();
  }

  function getLatestNoticeId() {
    const list = siteInfoCache.announcements || [];
    return list.length ? Math.max(...list.map((n) => Number(n.id) || 0)) : 0;
  }

  function updateBellDot() {
    const latest = getLatestNoticeId();
    const unread = latest > getReadNoticeId();
    const dot = $('bell-dot');
    if (dot) dot.hidden = !unread;
  }

  function openNoticesModal() {
    const list = siteInfoCache.announcements || [];
    const latest = getLatestNoticeId();
    const unread = latest > getReadNoticeId();
    const html = list.length
      ? list.map((n) => `
          <article class="notice-card">
            <div class="notice-card-head">
              <span class="notice-card-title">${esc(n.title)}</span>
              <span class="notice-card-time">${esc((n.created_at || '').replace('T', ' ').slice(0, 16))}</span>
            </div>
            <p class="notice-card-body">${esc(n.content)}</p>
          </article>
        `).join('') + `
          <div class="notice-modal-footer">
            <span class="hint">${unread ? '点击右侧确认后，本次公告将标记为已读（有新公告时会自动再次提醒）。' : '你已阅读全部最新公告，随时可点击顶栏小铃铛回顾。'}</span>
            <button type="button" class="btn-primary" id="btn-mark-notice-read">${unread ? '我已阅读并知晓' : '关闭'}</button>
          </div>
        `
      : '<p style="color: var(--text-muted);">当前暂无公告。</p>';
    openModal('站点公告与用户须知', html);
    $('btn-mark-notice-read')?.addEventListener('click', () => {
      if (latest > 0) setReadNoticeId(latest);
      detailDialog.close();
    });
  }

  function openContactModal() {
    const c = siteInfoCache.contact || {};
    const rows = [];
    if (c.email) {
      rows.push({
        label: '站长邮箱',
        valHtml: `<a href="mailto:${esc(c.email)}">${esc(c.email)}</a>`,
        copy: c.email,
      });
    }
    if (c.wechat) rows.push({ label: '站长微信', valHtml: esc(c.wechat), copy: c.wechat });
    if (c.qq) rows.push({ label: '站长 QQ', valHtml: esc(c.qq), copy: c.qq });
    if (c.qq_group) rows.push({ label: '交流 QQ 群', valHtml: esc(c.qq_group), copy: c.qq_group });
    if (c.hours) rows.push({ label: '服务时间', valHtml: esc(c.hours), copy: '' });
    if (c.github) {
      rows.push({
        label: 'GitHub',
        valHtml: `<a href="${esc(c.github)}" target="_blank" rel="noopener noreferrer">${esc(c.github.replace(/^https?:\/\//, ''))}</a>`,
        copy: '',
      });
    }

    const rowsHtml = rows.map((r) => `
      <div class="contact-row">
        <span class="contact-label">${esc(r.label)}</span>
        <span class="contact-val">${r.valHtml}</span>
        ${r.copy ? `<button type="button" class="icon-btn btn-copy-contact" data-copy="${esc(r.copy)}">复制</button>` : ''}
      </div>
    `).join('');

    openModal(c.title || '联系站长', `
      <div class="contact-list">${rowsHtml || '<p style="color: var(--text-muted);">站长暂未配置公开联系方式。</p>'}</div>
      ${c.note ? `<p style="margin: 0 0 14px; font-size: var(--text-sm); color: var(--text-muted);">${esc(c.note)}</p>` : ''}
      <div style="display: flex; justify-content: flex-end;">
        <button type="button" class="btn-tonal btn-sm" id="btn-contact-to-report">系统故障？点此在线上报</button>
      </div>
    `);

    $('btn-contact-to-report')?.addEventListener('click', () => {
      detailDialog.close();
      openReportModal();
    });

    $('dialog-body').querySelectorAll('.btn-copy-contact').forEach((btn) => {
      btn.addEventListener('click', async () => {
        try {
          await navigator.clipboard.writeText(btn.dataset.copy);
          btn.textContent = '已复制';
          setTimeout(() => { btn.textContent = '复制'; }, 1600);
        } catch {
          btn.textContent = btn.dataset.copy;
        }
      });
    });
  }

  function renderKbPromoBanner(container, p) {
    if (!container) return;
    if (!p) {
      container.hidden = true;
      container.innerHTML = '';
      return;
    }
    const hasUrl = Boolean((p.url || '').trim());
    const actionHtml = hasUrl
      ? `<a class="btn-tonal btn-sm promo-link" href="${esc(p.url)}" target="_blank" rel="noopener noreferrer sponsored">${esc(p.cta || '了解详情')}</a>`
      : `<button type="button" class="btn-tonal btn-sm btn-promo-inquire">${esc(p.cta || '商务合作咨询')}</button>`;
    container.hidden = false;
    container.innerHTML = `
      <div class="kb-promo-banner ${hasUrl ? 'has-url' : ''}">
        <div class="kb-promo-copy">
          <div class="kb-promo-meta">
            <span class="promo-badge">${esc(p.badge || '合作推广')}</span>
            <span class="promo-slot-id">展位 #${esc(p.slot)}</span>
          </div>
          <div class="promo-title">${esc(p.title)}</div>
          <p class="promo-desc">${esc(p.desc)}</p>
        </div>
        <div class="kb-promo-actions">
          ${actionHtml}
        </div>
      </div>
    `;
    container.querySelector('.btn-promo-inquire')?.addEventListener('click', openContactModal);
  }

  function renderSiteInfo(info, allowAutoPopup = true) {
    siteInfoCache = info || { announcements: [], contact: {}, promos: [] };

    // 1. 铃铛未读红点 + 未读/新公告自动弹窗
    updateBellDot();
    const latest = getLatestNoticeId();
    const unread = latest > getReadNoticeId();
    if (allowAutoPopup && unread && latest > lastPopupNoticeId) {
      const anyModalOpen = detailDialog.open || authDialog.open || reportDialog.open;
      if (!anyModalOpen) {
        lastPopupNoticeId = latest;
        openNoticesModal();
      }
    }

    // 2. 页脚邮箱快捷显示
    const email = siteInfoCache.contact?.email || '';
    const emailLink = $('footer-email-link');
    if (email) {
      emailLink.href = `mailto:${email}`;
      emailLink.textContent = email;
      emailLink.hidden = false;
    } else {
      emailLink.hidden = true;
    }

    // 3. 闲鱼 / 淘宝自动发货店铺入口
    const shop = siteInfoCache.shop || {};
    if (shop.note && $('shop-guide-note')) $('shop-guide-note').textContent = shop.note;
    const shopRow = $('shop-links-row');
    if (shopRow) {
      const links = [];
      if (shop.xianyu_url) {
        links.push(`<a class="btn-tonal btn-sm promo-link" href="${esc(shop.xianyu_url)}" target="_blank" rel="noopener noreferrer">前往闲鱼自动发货购卡</a>`);
      }
      if (shop.pdd_url) {
        links.push(`<a class="btn-tonal btn-sm promo-link" href="${esc(shop.pdd_url)}" target="_blank" rel="noopener noreferrer">前往拼多多购卡</a>`);
      }
      if (shop.taobao_url) {
        links.push(`<a class="btn-tonal btn-sm promo-link" href="${esc(shop.taobao_url)}" target="_blank" rel="noopener noreferrer">前往淘宝购卡</a>`);
      }
      shopRow.innerHTML = links.join('');
      shopRow.hidden = links.length === 0;
    }

    // 4. 知识库秒查页上下夹心推广广告位（Slot 1 在上，Slot 2 在下）
    const promos = siteInfoCache.promos || [];
    const slot1 = promos.find((x) => Number(x.slot) === 1) || promos[0] || null;
    const slot2 = promos.find((x) => Number(x.slot) === 2) || (promos.length > 1 ? promos[1] : null);
    renderKbPromoBanner($('kb-promo-top'), slot1);
    renderKbPromoBanner($('kb-promo-bottom'), slot2);
  }

  async function loadSiteInfo(allowAutoPopup = true) {
    try {
      const r = await fetch('./api/site/info');
      const d = await r.json();
      if (d.ok) renderSiteInfo(d, allowAutoPopup);
    } catch {}
  }

  function openReportModal(presetCategory = '', presetJobId = '') {
    $('report-feedback').hidden = true;
    $('report-mailto-wrap').hidden = true;
    if (presetCategory) $('report-category').value = presetCategory;
    $('report-job-id').value = presetJobId || activeJobId || '';
    if (currentUser?.email && !$('report-contact').value.trim()) {
      $('report-contact').value = currentUser.email;
    }
    reportDialog.showModal();
  }

  $('report-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const detail = $('report-detail').value.trim();
    if (detail.length < 4) {
      showBanner($('report-feedback'), '请至少输入 4 个字的故障现象描述。', 'err');
      $('report-detail').focus();
      return;
    }
    const category = $('report-category').value;
    const jobId = $('report-job-id').value.trim();
    const userContact = $('report-contact').value.trim();
    const btn = $('btn-submit-report');
    btn.disabled = true;
    btn.textContent = '提交中...';
    try {
      const r = await fetch('./api/reports', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ category, job_id: jobId, user_contact: userContact, detail }),
      });
      const d = await r.json();
      if (!d.ok) {
        showBanner($('report-feedback'), d.error || '提交失败', 'err');
        return;
      }
      showBanner($('report-feedback'), d.message || `故障工单 #${d.report_id} 已记录！`, 'ok');
      const ownerEmail = d.owner_email || siteInfoCache.contact?.email || '';
      if (ownerEmail) {
        const subject = encodeURIComponent(`[Unipus Studio 故障#${d.report_id}] ${category}`);
        const body = encodeURIComponent(`故障单号：#${d.report_id}\n类型：${category}\n关联任务/订单号：${jobId || '无'}\n反馈人联系：${userContact || currentUser?.username || '游客'}\n\n故障描述：\n${detail}`);
        const mBtn = $('report-mailto-btn');
        mBtn.href = `mailto:${ownerEmail}?subject=${subject}&body=${body}`;
        mBtn.textContent = `一键发邮件直达站长 (${ownerEmail})`;
        $('report-mailto-wrap').hidden = false;
      }
      $('report-detail').value = '';
    } catch (err) {
      showBanner($('report-feedback'), '网络异常：' + err.message, 'err');
    } finally {
      btn.disabled = false;
      btn.textContent = '提交故障上报';
    }
  });

  $('btn-monitor-report').addEventListener('click', () => openReportModal('任务执行失败 / 报错', activeJobId || ''));
  $('btn-footer-report').addEventListener('click', () => openReportModal());
  $('btn-bell-notices').addEventListener('click', openNoticesModal);
  $('btn-footer-notices').addEventListener('click', openNoticesModal);
  $('btn-footer-contact').addEventListener('click', openContactModal);
  $('btn-billing-contact').addEventListener('click', openContactModal);
  $('btn-ref-login')?.addEventListener('click', () => openAuthModal('login', '登录后即可获取专属邀请链接，每邀 1 位同学双方各得 +2 单元！'));
  $('btn-copy-ref-link')?.addEventListener('click', async () => {
    const u = $('ref-link-input')?.value;
    if (!u) return;
    try {
      await navigator.clipboard.writeText(u);
      const b = $('btn-copy-ref-link');
      b.textContent = '已复制链接';
      setTimeout(() => { b.textContent = '复制邀请链接'; }, 1800);
    } catch {}
  });
  $('btn-copy-ref-share')?.addEventListener('click', async () => {
    const u = $('ref-link-input')?.value;
    if (!u) return;
    const msg = `期末赶 U校园大学英语的同学快冲！外研社58本教材（新视野/新编/新标准/理解当代中国）题库免费秒查，还能精准扫描老师布置的必修目录！点我这个邀请链接注册直接送 5 单元免费额度（比普通注册多送 2 单元）：${u}`;
    try {
      await navigator.clipboard.writeText(msg);
      const b = $('btn-copy-ref-share');
      b.textContent = '已复制安利文案';
      setTimeout(() => { b.textContent = '复制宿舍群安利文案'; }, 1800);
    } catch {}
  });

  // 启动加载（支持 ?code=XXXX 自动预填卡密，?ref=用户名 记录好友邀请奖励）
  const urlParams = new URLSearchParams(window.location.search);
  const presetCode = (urlParams.get('code') || '').trim();
  const presetRef = (urlParams.get('ref') || '').trim();
  const presetTab = (urlParams.get('tab') || '').trim();
  if (presetRef) {
    try { localStorage.setItem('unipus_ref', presetRef); } catch {}
  }
  if (presetCode) {
    switchTab('billing');
    $('redeem-code').value = presetCode.toUpperCase();
    showBanner($('redeem-feedback'), `已自动填入卡密 ${presetCode.toUpperCase()}，登录账号后点击「立即兑换」即可 0 秒到账！`, 'info');
  } else if (presetRef) {
    setTimeout(() => {
      if (!currentUser) {
        openAuthModal('register', `来自好友「${presetRef}」的专属邀请：立即注册可领 5 单元免费体验额度（含 +2 单元邀请奖励）！`);
      }
    }, 600);
  } else if (presetTab && panels[presetTab]) {
    switchTab(presetTab);
  }

  loadHealth();
  loadSiteInfo(true);
  loadBooksDatalist();
  loadBillingPlans();
  refreshMe();
  setInterval(loadHealth, 15000);
  // 每 45 秒静默轮询公告，有新消息时自动弹出提醒
  setInterval(() => loadSiteInfo(true), 45000);
})();
