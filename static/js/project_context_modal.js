/**
 * ProjectContextModal —— 项目属性配置大弹窗（共享组件）
 * ============================================================
 * 由 project_canvas.html 与 view2.html 共同引入，统一承担原来分散在两处的
 * "对账信息"简易弹窗 + view2.html 汇总表内联可编辑单元格 两套编辑入口，
 * 覆盖：对账年月、合同金额、发票税率、项目级过单/税务筹划开关、
 * 关键人1/2/3 分成配置、销售代表奖金配置、备注。
 *
 * 用法：
 *   ProjectContextModal.open({
 *     projectId:   123,
 *     contextId:   45,          // 选填，未知时传 null/undefined，内部会按 projectId 取或建
 *     projectName: '示例项目',   // 选填
 *     locked:      false,       // 选填，调用方已知锁定时传 true 直接只读打开
 *     onSaved:     (data) => {} // 保存成功后的回调，参数为最新的 project_context 行
 *   });
 *
 * 依赖的后端接口：
 *   GET  /api/project_context/by_project/<project_id>   —— 取或建
 *   GET  /api/project_context/<context_id>               —— 按 id 精确获取
 *   PUT  /api/project_context/<context_id>                —— 保存
 *   GET  /api/period_status?year=&month=                  —— 月度锁定状态查询
 */
(function () {
  'use strict';

  const VAT_RATE_STEPS = [13, 9, 6, 3, 1, 0];

  const KP_CALC_BASE_OPTIONS = ['net_profit', 'gross_profit', 'contract', 'fixed'];

  // 内置分类兜底列表，与 project_canvas.html 里的 DEFAULT_PROJECT_CATEGORIES
  // 保持一致（两处各自独立维护一份，因为这个模态框要能在没有 project_canvas.html
  // 全局变量的 view2.html 里独立工作）。/api/categories 请求失败时直接用它渲染
  // 下拉框，保证弹窗仍可用；请求成功时以后端返回的列表为准（包含用户自定义分类）。
  const DEFAULT_PROJECT_CATEGORIES = [
    { key: 'business',        display_name: '业务项目' },
    { key: 'guodan',          display_name: '过单' },
    { key: 'yahuo',           display_name: '压货' },
    { key: 'salary',          display_name: '工资发放' },
    { key: 'finance_fee',     display_name: '财务手续费' },
    { key: 'admin',           display_name: '行政办公' },
    { key: 'tax_planning',    display_name: '税务筹划' },
    { key: 'service_project', display_name: '服务项目' },
  ];

  const state = {
    projectId: null,
    contextId: null,
    onSaved: null,
    locked: false,
    lockReason: 'period', // 'period'（对账月份锁定）| 'project'（项目本身被锁定）
    canManageLock: false, // 当前角色是否为 admin/finance，决定 save() 是否携带 is_locked
    saving: false,
  };

  // 分类列表 / 当前用户角色：单次页面会话内几乎不会变化，取过一次就缓存，
  // 避免每次打开弹窗都重新请求。请求失败时兜底为最保守的值（分类用内置列表，
  // 角色为 null——null 角色会让锁定开关按"非 admin/finance"处理，禁用交互，
  // 这是比"误判为有权限"更安全的默认行为）。
  let _categoriesCache = null;
  let _currentRole = undefined; // undefined = 尚未请求过；null = 已请求但未登录/失败

  async function ensureCategoryOptions() {
    const select = $('pcmProjectCategory');
    if (!select) return;
    if (!_categoriesCache) {
      try {
        const res = await fetch('/api/categories');
        const json = await res.json();
        _categoriesCache = (json && json.success && Array.isArray(json.categories) && json.categories.length)
          ? json.categories
          : DEFAULT_PROJECT_CATEGORIES;
      } catch (_) {
        _categoriesCache = DEFAULT_PROJECT_CATEGORIES;
      }
    }
    select.innerHTML = '';
    _categoriesCache.forEach((c) => {
      const opt = document.createElement('option');
      opt.value = c.key;
      opt.textContent = c.display_name;
      select.appendChild(opt);
    });
  }

  async function ensureCurrentRole() {
    if (_currentRole !== undefined) return _currentRole;
    try {
      const res = await fetch('/api/auth/me');
      const json = await res.json();
      _currentRole = (json && json.success && json.user) ? (json.user.role || null) : null;
    } catch (_) {
      _currentRole = null;
    }
    return _currentRole;
  }

  function $(id) {
    return document.getElementById(id);
  }

  function parseMoney(val) {
    if (val === null || val === undefined || val === '') return 0;
    const clean = String(val).replace(/,/g, '').replace(/¥/g, '').trim();
    const n = parseFloat(clean);
    return isNaN(n) ? 0 : n;
  }

  function fmtMoney(n) {
    const v = parseFloat(n) || 0;
    const sign = v < 0 ? '-' : '';
    return sign + '¥' + Math.abs(v).toFixed(2).replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  }

  function inputVal(id) {
    const el = $(id);
    return el ? el.value : '';
  }

  function setInputVal(id, v) {
    const el = $(id);
    if (el) el.value = v === null || v === undefined ? '' : v;
  }

  // 后端错误响应有两种历史格式并存：
  // - AppError 统一格式：{ error: { message, code, status } }
  // - 少数手写分支（如月度锁定 403）：{ error: "纯字符串" }
  // 这里统一兼容，取不到时兜底成"未知错误"。
  function extractErrorMessage(json) {
    if (!json) return '未知错误';
    const err = json.error;
    if (!err) return '未知错误';
    if (typeof err === 'string') return err;
    if (typeof err === 'object' && err.message) return err.message;
    return '未知错误';
  }

  function setChecked(id, v) {
    const el = $(id);
    if (el) el.checked = !!v;
  }

  function setOutput(id, moneyVal) {
    const el = $(id);
    if (el) el.textContent = fmtMoney(moneyVal);
  }

  // ── 打开 / 关闭 ────────────────────────────────────────────────
  async function open(opts) {
    opts = opts || {};
    if (!opts.projectId && !opts.contextId) {
      console.error('[ProjectContextModal] open() 需要传入 projectId 或 contextId');
      return;
    }

    state.projectId = opts.projectId || null;
    state.contextId = opts.contextId || null;
    state.onSaved = typeof opts.onSaved === 'function' ? opts.onSaved : null;
    state.locked = !!opts.locked;
    state.lockReason = 'period';
    state.saving = false;

    await ensureCategoryOptions();
    const role = await ensureCurrentRole();
    const canManageLock = role === 'admin' || role === 'finance';
    state.canManageLock = canManageLock;
    const lockHint = $('pcmLockRoleHint');
    if (lockHint) lockHint.hidden = canManageLock;

    resetForm();
    showOverlay();
    setSaveState('');
    hideError();

    $('pcmProjectName').textContent = opts.projectName ? String(opts.projectName) : '加载中...';

    try {
      const data = await fetchContextData();
      if (!data) return;
      state.contextId = data.id;
      populateForm(data);
      $('pcmProjectName').textContent = opts.projectName || data.project_name || '';
      // 项目级锁定联动（弥补此前的缺口：这里之前只检查"对账月份是否锁定"，从未
      // 检查过 project_master.is_locked）。仅 sales 角色受此约束——与服务端
      // _check_project_editable 的角色语义保持一致，admin/finance 作为锁定的
      // 设置者始终可以继续编辑（用于纠错）。
      const projectLocked = !!data.project_is_locked;
      if (!state.locked && projectLocked && role === 'sales') {
        state.locked = true;
        state.lockReason = 'project';
      } else if (!state.locked) {
        await checkPeriodLock(data.reconciliation_year, data.reconciliation_month);
      }
      applyLockUI();
      await loadLink();
      // 🔒 项目锁定开关额外叠加角色限制：非 admin/finance 角色即使表单其余部分
      // 因为不在锁定态而可编辑，这个开关也始终禁用（与 lock_project/
      // unlock_project 独立端点的角色收敛保持一致）。表单整体只读时
      // （applyLockUI 已统一禁用），这里只做"或"运算，不会反向放开。
      const lockToggle = $('pcmIsLocked');
      if (lockToggle) lockToggle.disabled = lockToggle.disabled || !canManageLock;
      recomputeAll();
    } catch (e) {
      console.error('[ProjectContextModal] 加载项目属性失败:', e);
      showError('加载失败：' + e.message);
    }
  }

  async function fetchContextData() {
    let res, json;
    if (state.contextId) {
      res = await fetch(`/api/project_context/${state.contextId}`);
      json = await res.json();
    } else {
      res = await fetch(`/api/project_context/by_project/${state.projectId}`);
      json = await res.json();
    }
    if (!json.success) {
      throw new Error(extractErrorMessage(json));
    }
    return json.data;
  }

  async function checkPeriodLock(year, month) {
    if (!year || !month) return;
    try {
      const res = await fetch(`/api/period_status?year=${encodeURIComponent(year)}&month=${encodeURIComponent(month)}`);
      const data = await res.json();
      if (data && data.locked === true) {
        state.locked = true;
      }
    } catch (_) {
      // 查询失败时不阻塞编辑，保存时后端仍会做权威校验并拒绝
    }
  }

  function close() {
    hideOverlay();
    state.projectId = null;
    state.contextId = null;
    state.onSaved = null;
    state.locked = false;
    linkState.detail = null;
  }

  function showOverlay() {
    $('pcmOverlay').classList.add('pcm-visible');
    $('pcmOverlay').setAttribute('aria-hidden', 'false');
  }

  function hideOverlay() {
    $('pcmOverlay').classList.remove('pcm-visible');
    $('pcmOverlay').setAttribute('aria-hidden', 'true');
  }

  function showError(msg) {
    const el = $('pcmErrorBanner');
    el.textContent = msg;
    el.hidden = false;
  }

  function hideError() {
    const el = $('pcmErrorBanner');
    el.hidden = true;
    el.textContent = '';
  }

  function applyLockUI() {
    const banner = $('pcmLockBanner');
    const saveBtn = $('pcmSaveBtn');
    if (state.locked) {
      banner.textContent = state.lockReason === 'project'
        ? '该项目已被锁定，当前为只读查看模式，无法保存修改，请联系财务/管理员解锁。'
        : '该项目所属月份已锁定，当前为只读查看模式，无法保存修改。';
      banner.hidden = false;
      saveBtn.disabled = true;
    } else {
      banner.hidden = true;
      saveBtn.disabled = false;
    }
    setFormDisabled(state.locked);
  }

  function setFormDisabled(disabled) {
    const body = $('pcmBody');
    body.querySelectorAll('input, select, textarea, button.pcm-rate-toggle').forEach((el) => {
      el.disabled = disabled;
    });
  }

  function resetForm() {
    const body = $('pcmBody');
    body.querySelectorAll('input[type="text"], input:not([type]), input[type="number"]').forEach((el) => { el.value = ''; });
    body.querySelectorAll('textarea').forEach((el) => { el.value = ''; });
    body.querySelectorAll('input[type="checkbox"]').forEach((el) => { el.checked = false; });
    body.querySelectorAll('select').forEach((el) => { el.selectedIndex = 0; });
    body.querySelectorAll('output').forEach((el) => { el.textContent = '¥0.00'; });
    $('pcmInvoiceVatRate').dataset.value = '13';
    $('pcmInvoiceVatRate').textContent = '13%';
    setFormDisabled(false);
    switchKpTab('1');
  }

  // ── 数据回填 ──────────────────────────────────────────────────
  function populateForm(d) {
    // 项目基础信息（来自 GET 接口联查 project_master 后混入的 project_ 前缀字段）
    setInputVal('pcmProjectName2', d.project_name || '');
    if ($('pcmProjectSource')) $('pcmProjectSource').value = d.project_source || getDefaultEntityCode();
    if ($('pcmProjectCategory')) $('pcmProjectCategory').value = d.project_category || 'business';
    setChecked('pcmIsLocked', d.project_is_locked);
    setChecked('pcmIsVerified', d.project_is_verified);
    const lockedInfo = $('pcmLockedInfo');
    if (lockedInfo) {
      lockedInfo.textContent = (d.project_is_locked && d.project_locked_by)
        ? `由 ${d.project_locked_by} 于 ${d.project_locked_at || ''} 锁定`
        : '';
    }

    setInputVal('pcmYear', d.reconciliation_year || '');
    setInputVal('pcmMonth', d.reconciliation_month || '');

    // 非标准档位的历史值照常回显；点击后由切换逻辑回落到 13%
    const rawVatRate = Math.round(parseMoney(d.invoice_vat_rate != null ? d.invoice_vat_rate : 13));
    const vatRate = Number.isFinite(rawVatRate) ? rawVatRate : 13;
    $('pcmInvoiceVatRate').dataset.value = String(vatRate);
    $('pcmInvoiceVatRate').textContent = vatRate + '%';

    // 增值税汇总 = 销项发票税额 - 进项发票税额，由后端从发票卡片汇总计算并写入
    // project_context.vat_total（见 routes/api.py 的 vat_total 计算逻辑），前端
    // 无法从合同金额/税率推导，这里只做只读展示，不参与 recomputeAll() 的实时预览。
    setOutput('pcmVatTotal', parseMoney(d.vat_total));

    const pc = parseMoney(d.purchase_contract);
    const sc = parseMoney(d.sales_contract);
    setInputVal('pcmPurchaseContract', pc ? pc : '');
    setInputVal('pcmSalesContract', sc ? sc : '');

    setChecked('pcmIsPassthrough', d.is_passthrough);
    setInputVal('pcmPassthroughRate', parseMoney(d.passthrough_rate) || '');
    setInputVal('pcmPassthroughAmount', parseMoney(d.passthrough_amount) || '');
    setInputVal('pcmPassthroughNote', d.passthrough_note || '');
    setChecked('pcmIsTaxPlanning', d.is_tax_planning_no_profit);

    setInputVal('pcmKp1Name', d.key_person_name || '');
    setInputVal('pcmKp1Ratio', parseMoney(d.key_person_ratio) || '');
    setInputVal('pcmKp1Amount', parseMoney(d.key_person_amount) || '');
    setInputVal('pcmKp1VatRate', parseMoney(d.key_person_vat_rate) || '');
    setInputVal('pcmKp1IncomeTaxRate', parseMoney(d.key_person_income_tax_rate) || '');
    setInputVal('pcmKp1PassthroughRate', parseMoney(d.key_person_passthrough_rate) || '');
    $('pcmKp1CalcBase').value = KP_CALC_BASE_OPTIONS.includes(d.key_person1_calc_base) ? d.key_person1_calc_base : 'net_profit';

    setInputVal('pcmKp2Name', d.key_person2_name || '');
    setInputVal('pcmKp2Ratio', parseMoney(d.key_person2_ratio) || '');
    setInputVal('pcmKp2Amount', parseMoney(d.key_person2_amount) || '');
    setInputVal('pcmKp2VatRate', parseMoney(d.key_person2_vat_rate) || '');
    setInputVal('pcmKp2IncomeTaxRate', parseMoney(d.key_person2_income_tax_rate) || '');
    $('pcmKp2CalcBase').value = KP_CALC_BASE_OPTIONS.includes(d.key_person2_calc_base) ? d.key_person2_calc_base : 'net_profit';

    setInputVal('pcmKp3Name', d.key_person3_name || '');
    setInputVal('pcmKp3Ratio', parseMoney(d.key_person3_ratio) || '');
    setInputVal('pcmKp3Amount', parseMoney(d.key_person3_amount) || '');
    setInputVal('pcmKp3VatRate', parseMoney(d.key_person3_vat_rate) || '');
    setInputVal('pcmKp3IncomeTaxRate', parseMoney(d.key_person3_income_tax_rate) || '');
    $('pcmKp3CalcBase').value = KP_CALC_BASE_OPTIONS.includes(d.key_person3_calc_base) ? d.key_person3_calc_base : 'net_profit';

    setInputVal('pcmSrName', d.sales_rep_name || '');
    setInputVal('pcmSrBonusRate', parseMoney(d.sales_rep_bonus_rate) || '');
    setInputVal('pcmSrVatRate', parseMoney(d.sales_rep_vat_rate) || '');

    setInputVal('pcmRemark', d.remark || '');
  }

  // ── 实时预览计算（与后端 routes/api.py 的关键人分成公式保持一致）──────
  function calcKpBase(mode, { salesContract, effectivePool, priorPretax }) {
    if (mode === 'contract') return salesContract;
    if (mode === 'gross_profit') return effectivePool;
    return effectivePool - priorPretax; // net_profit（默认）
  }

  // 过单开关关闭时，比例/固定金额/说明三个输入框整体禁用变灰——它们此时不参与
  // 任何计算（effective_profit_pool 恒等于毛利润），禁用可以防止用户误填了数值
  // 却因为开关没打开而以为已经生效。开关本身和整个表单的锁定态（setFormDisabled）
  // 互不冲突：锁定态优先级更高，锁定时这里即使把 disabled 设为 false 也不会生效，
  // 因为 setFormDisabled(true) 会在锁定分支里统一覆盖所有 input/select。
  function updatePassthroughFieldsState(enabled) {
    const group = $('pcmPassthroughFields');
    if (!group) return;
    group.querySelectorAll('input').forEach((el) => {
      el.disabled = !enabled;
    });
    group.classList.toggle('pcm-fields-disabled', !enabled);
  }

  const EXPENSE_ONLY_CATEGORIES = ['salary', 'admin', 'finance_fee', 'tax_planning'];

  function isExpenseCategory() {
    const el = $('pcmProjectCategory');
    return !!el && EXPENSE_ONLY_CATEGORIES.indexOf(el.value) !== -1;
  }

  // 仅销售侧、非支出类项目并入采购侧毛利；采购侧恒为 0。
  // 对方毛利取已保存值（对方项目的实时修改不在本弹窗内），本项目合同金额仍实时重算。
  function getPoolExtra() {
    let d = null;
    try { d = linkState.detail; } catch (_) { d = null; }
    if (!d || d.my_role !== 'sales' || isExpenseCategory()) return 0;
    return Number(d.purchase_side_gross) || 0;
  }

  function renderPoolHint(grossProfit, poolExtra) {
    const hint = $('pcmEffectivePoolHint');
    if (!hint) return;
    let d = null;
    try { d = linkState.detail; } catch (_) { d = null; }
    if (d && d.my_role === 'sales' && !isExpenseCategory()) {
      hint.textContent = `(含跨主体合并：自身毛利 ${fmtMoney(grossProfit)} + 采购侧毛利 ${fmtMoney(poolExtra)})`;
      hint.hidden = false;
    } else if (d && d.my_role === 'purchase') {
      hint.textContent = '采购侧不计提分成，毛利已并入销售侧';
      hint.hidden = false;
    } else {
      hint.textContent = '';
      hint.hidden = true;
    }
  }

  function recomputeAll() {
    const purchase = parseMoney(inputVal('pcmPurchaseContract'));
    const sales = parseMoney(inputVal('pcmSalesContract'));
    const grossProfit = sales - purchase;
    setOutput('pcmGrossProfit', grossProfit);

    const isPassthrough = $('pcmIsPassthrough').checked;
    updatePassthroughFieldsState(isPassthrough);
    const ptRate = parseMoney(inputVal('pcmPassthroughRate'));
    const ptAmount = parseMoney(inputVal('pcmPassthroughAmount'));
    let projectPassthroughAmount = 0;
    if (isPassthrough) {
      projectPassthroughAmount = ptAmount ? ptAmount : (grossProfit * ptRate / 100);
    }
    // 销售侧联动：分成基数 = 自身毛利 + 采购侧毛利（合并利润池）再扣过单留点，
    // 与后端 core/project_links.calc_profit_split 同一口径。
    const poolExtra = getPoolExtra();
    const effectivePool = grossProfit + poolExtra - projectPassthroughAmount;
    setOutput('pcmEffectivePool', effectivePool);
    renderPoolHint(grossProfit, poolExtra);

    // 关键人1（专属过单留点比例先扣一次，与后端历史公式保持一致）
    const kp1PtRate = parseMoney(inputVal('pcmKp1PassthroughRate'));
    const kp1PtAmount = sales * kp1PtRate / 100;
    const kp1Ratio = parseMoney(inputVal('pcmKp1Ratio'));
    const kp1Amount = parseMoney(inputVal('pcmKp1Amount'));
    const kp1VatRate = parseMoney(inputVal('pcmKp1VatRate'));
    const kp1ItxRate = parseMoney(inputVal('pcmKp1IncomeTaxRate'));
    const kp1Mode = $('pcmKp1CalcBase').value;
    let kp1Pretax;
    if (kp1Mode === 'fixed') {
      kp1Pretax = kp1Amount;
    } else {
      const base = kp1Mode === 'contract' ? sales
        : kp1Mode === 'gross_profit' ? effectivePool
        : (effectivePool - kp1PtAmount);
      kp1Pretax = base * kp1Ratio / 100 + kp1Amount;
    }
    const kp1Vat = kp1Pretax * kp1VatRate / 100;
    const kp1Itx = kp1Pretax * kp1ItxRate / 100;
    const kp1Net = kp1Pretax - kp1Vat - kp1Itx;
    setOutput('pcmKp1Pretax', kp1Pretax);
    setOutput('pcmKp1Vat', kp1Vat);
    setOutput('pcmKp1IncomeTax', kp1Itx);
    setOutput('pcmKp1Net', kp1Net);

    // 关键人2
    const kp2Ratio = parseMoney(inputVal('pcmKp2Ratio'));
    const kp2Amount = parseMoney(inputVal('pcmKp2Amount'));
    const kp2VatRate = parseMoney(inputVal('pcmKp2VatRate'));
    const kp2ItxRate = parseMoney(inputVal('pcmKp2IncomeTaxRate'));
    const kp2Mode = $('pcmKp2CalcBase').value;
    let kp2Pretax;
    if (kp2Mode === 'fixed') {
      kp2Pretax = kp2Amount;
    } else {
      const base = calcKpBase(kp2Mode, { salesContract: sales, effectivePool, priorPretax: kp1Pretax });
      kp2Pretax = base * kp2Ratio / 100 + kp2Amount;
    }
    const kp2Vat = kp2Pretax * kp2VatRate / 100;
    const kp2Itx = kp2Pretax * kp2ItxRate / 100;
    const kp2Net = kp2Pretax - kp2Vat - kp2Itx;
    setOutput('pcmKp2Pretax', kp2Pretax);
    setOutput('pcmKp2Vat', kp2Vat);
    setOutput('pcmKp2IncomeTax', kp2Itx);
    setOutput('pcmKp2Net', kp2Net);

    // 关键人3
    const kp3Ratio = parseMoney(inputVal('pcmKp3Ratio'));
    const kp3Amount = parseMoney(inputVal('pcmKp3Amount'));
    const kp3VatRate = parseMoney(inputVal('pcmKp3VatRate'));
    const kp3ItxRate = parseMoney(inputVal('pcmKp3IncomeTaxRate'));
    const kp3Mode = $('pcmKp3CalcBase').value;
    let kp3Pretax;
    if (kp3Mode === 'fixed') {
      kp3Pretax = kp3Amount;
    } else {
      const base = calcKpBase(kp3Mode, { salesContract: sales, effectivePool, priorPretax: kp1Pretax + kp2Pretax });
      kp3Pretax = base * kp3Ratio / 100 + kp3Amount;
    }
    const kp3Vat = kp3Pretax * kp3VatRate / 100;
    const kp3Itx = kp3Pretax * kp3ItxRate / 100;
    const kp3Net = kp3Pretax - kp3Vat - kp3Itx;
    setOutput('pcmKp3Pretax', kp3Pretax);
    setOutput('pcmKp3Vat', kp3Vat);
    setOutput('pcmKp3IncomeTax', kp3Itx);
    setOutput('pcmKp3Net', kp3Net);

    // 销售代表
    const srBonusRate = parseMoney(inputVal('pcmSrBonusRate'));
    const srVatRate = parseMoney(inputVal('pcmSrVatRate'));
    const srPretax = (effectivePool - kp1Pretax - kp2Pretax - kp3Pretax) * srBonusRate / 100;
    const srVat = srPretax * srVatRate / 100;
    const srBonus = srPretax - srVat;
    setOutput('pcmSrPretax', srPretax);
    setOutput('pcmSrVat', srVat);
    setOutput('pcmSrBonus', srBonus);
  }

  // ── 保存 ──────────────────────────────────────────────────────
  function setSaveState(kind, msg) {
    const el = $('pcmSaveState');
    el.className = 'pcm-save-state' + (kind ? ' pcm-state-' + kind : '');
    if (kind === 'saving') el.textContent = '正在保存...';
    else if (kind === 'saved') el.textContent = '已保存';
    else if (kind === 'error') el.textContent = msg || '保存失败';
    else el.textContent = '';
  }

  async function save() {
    if (state.saving || state.locked) return;
    if (!state.contextId) {
      showError('缺少项目属性记录，无法保存');
      return;
    }
    state.saving = true;
    setSaveState('saving');
    hideError();

    const payload = {
      reconciliation_year: inputVal('pcmYear').trim(),
      reconciliation_month: inputVal('pcmMonth').trim(),
      invoice_vat_rate: parseMoney($('pcmInvoiceVatRate').dataset.value),
      purchase_contract: parseMoney(inputVal('pcmPurchaseContract')),
      sales_contract: parseMoney(inputVal('pcmSalesContract')),

      is_passthrough: $('pcmIsPassthrough').checked ? 1 : 0,
      passthrough_rate: parseMoney(inputVal('pcmPassthroughRate')),
      passthrough_amount: parseMoney(inputVal('pcmPassthroughAmount')),
      passthrough_note: inputVal('pcmPassthroughNote').trim(),
      is_tax_planning_no_profit: $('pcmIsTaxPlanning').checked ? 1 : 0,

      key_person_name: inputVal('pcmKp1Name').trim(),
      key_person_ratio: parseMoney(inputVal('pcmKp1Ratio')),
      key_person_amount: parseMoney(inputVal('pcmKp1Amount')),
      key_person_vat_rate: parseMoney(inputVal('pcmKp1VatRate')),
      key_person_income_tax_rate: parseMoney(inputVal('pcmKp1IncomeTaxRate')),
      key_person_passthrough_rate: parseMoney(inputVal('pcmKp1PassthroughRate')),
      key_person1_calc_base: $('pcmKp1CalcBase').value,

      key_person2_name: inputVal('pcmKp2Name').trim(),
      key_person2_ratio: parseMoney(inputVal('pcmKp2Ratio')),
      key_person2_amount: parseMoney(inputVal('pcmKp2Amount')),
      key_person2_vat_rate: parseMoney(inputVal('pcmKp2VatRate')),
      key_person2_income_tax_rate: parseMoney(inputVal('pcmKp2IncomeTaxRate')),
      key_person2_calc_base: $('pcmKp2CalcBase').value,

      key_person3_name: inputVal('pcmKp3Name').trim(),
      key_person3_ratio: parseMoney(inputVal('pcmKp3Ratio')),
      key_person3_amount: parseMoney(inputVal('pcmKp3Amount')),
      key_person3_vat_rate: parseMoney(inputVal('pcmKp3VatRate')),
      key_person3_income_tax_rate: parseMoney(inputVal('pcmKp3IncomeTaxRate')),
      key_person3_calc_base: $('pcmKp3CalcBase').value,

      sales_rep_name: inputVal('pcmSrName').trim(),
      sales_rep_bonus_rate: parseMoney(inputVal('pcmSrBonusRate')),
      sales_rep_vat_rate: parseMoney(inputVal('pcmSrVatRate')),

      remark: inputVal('pcmRemark'),
    };

    // 项目基础属性（项目名称/分类/所属主体/锁定/核实）单独走
    // PUT /api/projects/<id>，与 project_context 是两张不同的表。is_locked
    // 只有 admin/finance 才携带——非该角色即使开关在 DOM 里被禁用，也不应该
    // 把陈旧值传给后端触发不必要的 403（后端本身也会拒绝，这里是双重保险）。
    const projectPayload = {
      project_name: inputVal('pcmProjectName2').trim(),
      category: $('pcmProjectCategory') ? $('pcmProjectCategory').value : '',
      source: $('pcmProjectSource') ? $('pcmProjectSource').value : '',
      is_verified: $('pcmIsVerified').checked ? 1 : 0,
    };
    if (state.canManageLock) {
      projectPayload.is_locked = $('pcmIsLocked').checked ? 1 : 0;
    }

    try {
      const res = await fetch(`/api/project_context/${state.contextId}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const json = await res.json();
      if (!res.ok || !json.success) {
        const msg = json ? extractErrorMessage(json) : `保存失败（HTTP ${res.status}）`;
        setSaveState('error', msg);
        showError(msg);
        state.saving = false;
        return;
      }

      // 第二步：项目基础属性。任一步失败都不关闭弹窗、不清空已填内容，允许
      // 用户直接重试——避免"对账数据已存但项目基础属性没存上"的半成功假象。
      if (state.projectId) {
        const res2 = await fetch(`/api/projects/${state.projectId}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(projectPayload),
        });
        const json2 = await res2.json();
        if (!res2.ok || !json2.success) {
          const msg2 = json2 ? extractErrorMessage(json2) : `保存失败（HTTP ${res2.status}）`;
          setSaveState('error', msg2);
          showError(msg2);
          state.saving = false;
          return;
        }
      }

      setSaveState('saved');
      state.saving = false;
      const savedContextId = state.contextId;
      const savedProjectId = state.projectId;
      const cb = state.onSaved;
      close();
      if (window.FinanceSync) window.FinanceSync.notifyProjectUpdated(savedProjectId, 'context_saved');
      if (cb) cb({ contextId: savedContextId, projectId: savedProjectId, ...payload, ...projectPayload });
    } catch (e) {
      setSaveState('error', e.message);
      showError('网络异常：' + e.message);
      state.saving = false;
    }
  }

  // ── 交互事件绑定 ──────────────────────────────────────────────
  // ── 跨主体协作关联 ────────────────────────────────────────────
  const linkState = { detail: null, searchTimer: null };

  function setLinkMsg(msg, isError) {
    const el = $('pcmLinkMsg');
    if (!el) return;
    el.textContent = msg || '';
    el.style.color = isError ? '#c0392b' : '';
  }

  async function loadLink() {
    if (!$('pcmLinkSection') || !state.projectId) return;
    setLinkMsg('');
    try {
      const res = await fetch(`/api/project_links/by_project/${state.projectId}`);
      const json = await res.json();
      linkState.detail = json && json.success ? json.data : null;
    } catch (_) {
      linkState.detail = null;
    }
    renderLink();
    if (!linkState.detail) await searchCandidates();
  }

  function renderLink() {
    const d = linkState.detail;
    $('pcmLinkLinked').hidden = !d;
    $('pcmLinkUnlinked').hidden = !!d;
    if (d) {
      const roleText = d.my_role === 'sales' ? '销售侧' : '采购侧';
      const lines = [
        `本项目为${roleText}，对方：${d.counterpart_name || ''}`,
        `销售侧毛利 ${fmtMoney(d.sales_side_gross)}　采购侧毛利 ${fmtMoney(d.purchase_side_gross)}　合并毛利 ${fmtMoney(d.merged_gross)}`,
        `内部对账差异 Δ = 销售侧采购额 − 采购侧销售额 = ${fmtMoney(d.delta_i)}` +
          (d.delta_alert ? '（两侧内部金额不一致，请核对）' : '（一致）'),
      ];
      if (d.internal_amount_mismatch) lines.push('提示：登记的内部结算金额与某一侧合同额不一致。');
      if (d.my_role === 'purchase') lines.push('采购侧不计提分成与销售代表奖金，分成统一在销售侧合并利润池计提。');
      const box = $('pcmLinkSummary');
      box.innerHTML = '';
      lines.forEach((t, i) => {
        const p = document.createElement('div');
        p.textContent = t;
        if (i === 2 && d.delta_alert) p.style.color = '#c0392b';
        box.appendChild(p);
      });
      setInputVal('pcmLinkAmount', d.internal_amount || '');
      $('pcmLinkStatus').value = d.internal_status || 'unbilled';
      setInputVal('pcmLinkRemark', d.remark || '');
    }
    const lockedOff = !!state.locked;
    ['pcmLinkSaveBtn', 'pcmLinkRemoveBtn', 'pcmLinkCreateBtn', 'pcmLinkGenerateBtn'].forEach((id) => {
      const el = $(id);
      if (el) el.disabled = lockedOff;
    });
  }

  // 「配套项目所属主体」取自系统主体配置（服务端渲染的完整列表），仅过滤掉当前项目所属主体，
  // 不硬编码具体主体，新增主体后自动出现。
  let allTargetSourceOptions = null;
  function refreshTargetSourceOptions(mySource) {
    const select = $('pcmLinkTargetSource');
    if (!select) return;
    if (!allTargetSourceOptions) {
      allTargetSourceOptions = Array.from(select.options).map((o) => ({ value: o.value, text: o.textContent }));
    }
    const previous = select.value;
    select.innerHTML = '';
    allTargetSourceOptions
      .filter((o) => o.value && o.value !== mySource)
      .forEach((o) => {
        const opt = document.createElement('option');
        opt.value = o.value;
        opt.textContent = o.text;
        select.appendChild(opt);
      });
    if (!select.options.length) {
      const opt = document.createElement('option');
      opt.value = '';
      opt.textContent = '无其他可选主体';
      select.appendChild(opt);
    } else if (previous && Array.from(select.options).some((o) => o.value === previous)) {
      select.value = previous;
    }
  }

  async function searchCandidates() {
    const select = $('pcmLinkCandidate');
    if (!select || !state.projectId) return;
    const q = inputVal('pcmLinkSearch').trim();
    try {
      const res = await fetch(`/api/project_links/candidates?project_id=${state.projectId}&q=${encodeURIComponent(q)}`);
      const json = await res.json();
      const items = json && json.success ? json.data : [];
      if (json && json.success) refreshTargetSourceOptions(json.my_source);
      select.innerHTML = '';
      if (!items.length) {
        const opt = document.createElement('option');
        opt.value = '';
        opt.textContent = '无可关联项目（需不同主体且未被关联）';
        select.appendChild(opt);
        return;
      }
      items.forEach((it) => {
        const opt = document.createElement('option');
        opt.value = it.id;
        opt.textContent = it.display_name || `[${it.source_name}] ${it.project_name}`;
        select.appendChild(opt);
      });
    } catch (_) {
      select.innerHTML = '<option value="">候选加载失败</option>';
    }
  }

  async function linkRequest(url, method, body) {
    const res = await fetch(url, {
      method,
      headers: { 'Content-Type': 'application/json' },
      body: body ? JSON.stringify(body) : undefined,
    });
    const json = await res.json();
    if (!json.success) throw new Error(extractErrorMessage(json));
    return json;
  }

  // 关联关系变化会影响本项目的合并利润池与采购侧字段清零，刷新表单并通知调用方刷新页面
  async function afterLinkChanged() {
    await loadLink();
    try {
      const data = await fetchContextData();
      if (data) { populateForm(data); applyLockUI(); recomputeAll(); }
    } catch (_) { /* 刷新失败不阻断，用户可重开弹窗 */ }
    if (window.FinanceSync) window.FinanceSync.notifyProjectUpdated(state.projectId, 'link_changed');
    if (state.onSaved) { try { state.onSaved(null); } catch (_) {} }
  }

  async function createLink() {
    const target = parseInt(inputVal('pcmLinkCandidate'), 10);
    if (!target) { setLinkMsg('请先选择对方项目', true); return; }
    const myRole = inputVal('pcmLinkMyRole') || 'sales';
    const body = {
      sales_project_id: myRole === 'sales' ? state.projectId : target,
      purchase_project_id: myRole === 'sales' ? target : state.projectId,
    };
    const amt = inputVal('pcmLinkNewAmount');
    if (amt !== '') body.internal_amount = parseMoney(amt);
    try {
      const json = await linkRequest('/api/project_links', 'POST', body);
      await afterLinkChanged();
      setLinkMsg(json.message || '关联已建立');
    } catch (e) { setLinkMsg('关联失败：' + e.message, true); }
  }

  async function generateCounterpart() {
    const body = {
      project_id: state.projectId,
      my_role: inputVal('pcmLinkMyRole') || 'sales',
      target_source: inputVal('pcmLinkTargetSource'),
    };
    const amt = inputVal('pcmLinkNewAmount');
    if (amt !== '') body.internal_amount = parseMoney(amt);
    try {
      const json = await linkRequest('/api/project_links/generate_counterpart', 'POST', body);
      await afterLinkChanged();
      setLinkMsg((json.message || '配套项目已生成') + '：' + (json.project_name || ''));
    } catch (e) { setLinkMsg('生成失败：' + e.message, true); }
  }

  async function saveLink() {
    const d = linkState.detail;
    if (!d) return;
    try {
      await linkRequest(`/api/project_links/${d.link_id}`, 'PATCH', {
        internal_amount: parseMoney(inputVal('pcmLinkAmount')),
        internal_status: inputVal('pcmLinkStatus'),
        remark: inputVal('pcmLinkRemark'),
      });
      await afterLinkChanged();
      setLinkMsg('关联信息已更新');
    } catch (e) { setLinkMsg('更新失败：' + e.message, true); }
  }

  async function removeLink() {
    const d = linkState.detail;
    if (!d) return;
    if (!window.confirm('解除后两侧项目恢复各自独立口径，已有数据保持不变。确认解除？')) return;
    try {
      await linkRequest(`/api/project_links/${d.link_id}`, 'DELETE');
      await afterLinkChanged();
      setLinkMsg('关联已解除');
    } catch (e) { setLinkMsg('解除失败：' + e.message, true); }
  }

  function switchKpTab(kp) {
    document.querySelectorAll('.pcm-tab').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.kp === String(kp));
    });
    document.querySelectorAll('.pcm-kp-panel').forEach((panel) => {
      panel.classList.toggle('active', panel.dataset.kp === String(kp));
    });
  }

  function bindEvents() {
    $('pcmCloseBtn').addEventListener('click', close);
    $('pcmCancelBtn').addEventListener('click', close);
    $('pcmSaveBtn').addEventListener('click', save);

    if ($('pcmLinkSection')) {
      $('pcmLinkCreateBtn').addEventListener('click', createLink);
      $('pcmLinkGenerateBtn').addEventListener('click', generateCounterpart);
      $('pcmLinkSaveBtn').addEventListener('click', saveLink);
      $('pcmLinkRemoveBtn').addEventListener('click', removeLink);
      $('pcmLinkSearch').addEventListener('input', () => {
        clearTimeout(linkState.searchTimer);
        linkState.searchTimer = setTimeout(searchCandidates, 250);
      });
    }

    $('pcmOverlay').addEventListener('click', (e) => {
      if (e.target === $('pcmOverlay')) close();
    });

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && $('pcmOverlay').classList.contains('pcm-visible')) close();
    });

    $('pcmInvoiceVatRate').addEventListener('click', function () {
      if (this.disabled) return;
      const parsed = parseInt(this.dataset.value, 10);
      const idx = Number.isNaN(parsed) ? -1 : VAT_RATE_STEPS.indexOf(parsed);
      // 值缺失或不在标准档位内时回落到第一档（13%），而不是把 0 当成"缺失"
      const next = idx === -1 ? VAT_RATE_STEPS[0] : VAT_RATE_STEPS[(idx + 1) % VAT_RATE_STEPS.length];
      this.dataset.value = String(next);
      this.textContent = next + '%';
    });

    document.querySelectorAll('.pcm-tab').forEach((btn) => {
      btn.addEventListener('click', () => switchKpTab(btn.dataset.kp));
    });

    $('pcmBody').addEventListener('input', (e) => {
      if (e.target.matches('input, select')) recomputeAll();
    });
    $('pcmBody').addEventListener('change', (e) => {
      if (e.target.matches('select, input[type="checkbox"]')) recomputeAll();
    });
  }

  document.addEventListener('DOMContentLoaded', () => {
    if (!$('pcmOverlay')) return; // 该页面未引入弹窗 partial
    bindEvents();
  });

  window.ProjectContextModal = { open, close };
})();
