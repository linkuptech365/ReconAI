/**
 * 对账状态提示词配置字典
 * ------------------------------------------------------------
 * 集中管理项目卡片上所有"对账状态徽章"的文案模板，供
 * templates/project_canvas.html 中的 validateProject() 等函数引用。
 *
 * 业务人员/管理员只需修改本文件中的字符串模板，即可调整全站显示的
 * 提示文案，不需要改动任何判定逻辑（差额计算、空槽检测等业务规则
 * 仍在 project_canvas.html 内，本文件只负责"怎么说"，不负责"何时说"）。
 *
 * 占位符使用 {xxx} 形式，通过 formatReconcileTemplate(template, params)
 * 做字符串替换；未提供的占位符会保留原样，不会抛异常。
 */

window.RECONCILE_STATUS_TEMPLATES = {
    // ① 完整匹配：所有已配置的槽位金额两两相等，且无未填写卡槽
    MATCH_SUCCESS: '✓ 账目已完全核对一致',

    // ② 人工标记为"已确认正常"（project.is_verified = 1，管理员/财务手动
    //    点击"标记正常"后写入，跳过后续所有自动判定分支）
    VERIFIED_MANUAL: '✓ 财务人工已核实确认',

    // ③ 空卡槽警告：无金额差异问题，但存在未填写的卡槽
    //    {empty_slots} → 未填写槽位名称，用"、"拼接，如 "采购付款、进项发票"
    SLOTS_EMPTY_WARNING: '! 待补充数据：{empty_slots}',
    //    同一空槽问题在详情/tooltip 列表中的完整文案（可与徽章文案分别定制）
    SLOTS_EMPTY_DETAIL: '以下项目数据未录入完整：{empty_slots}',

    // ④ 差额告警——规则1：采购付款 vs 进项发票
    //    {pay} {inv} {diff} 均为已格式化的金额数字（不含¥符号）
    //    {reason} 传入前必须先用 formatReconcileTemplate() 将 REASONS 中的
    //    {diff} 占位符解析为具体金额，再整体拼入本模板
    DIFF_PURCHASE_INPUT: '采购支出端不平（付款 ¥{pay} / 发票 ¥{inv}，差异 ¥{diff}）：{reason}',

    // ⑤ 差额告警——规则2：销项发票 vs 销售收款
    DIFF_SALES_OUTPUT: '销售收入端不平（发票 ¥{inv} / 回款 ¥{recv}，差异 ¥{diff}）：{reason}',

    // ⑥ 差额告警——规则0（两栏 / 缺发票项目兜底比对）：支出合计 vs 收入合计
    //    当项目自定义卡槽只配置了"采购付款+销售收款"两列（无发票列）时触发
    DIFF_TWO_SLOTS: '收支汇总不平衡（支出 ¥{expense} / 收入 ¥{income}，差额 ¥{diff}）：{reason}',

    // ⑦ 精准业务原因短语，均支持 {diff} 占位符（差额金额，不含¥符号）。
    //    拼入主模板前必须先调用 formatReconcileTemplate(REASONS.XXX, { diff })
    //    单独解析出具体金额的原因文本，再作为 {reason} 整体传入主模板，
    //    否则 {diff} 会以原始占位符文本呈现给用户。
    REASONS: {
        // --- 采购支出端：采购付款 vs 进项发票 ---
        // 采购付款 > 进项发票 → 已付款但供应商未开票，供应商欠票
        IN_INVOICE_MISSING:    '已付款待收进项发票（供应商欠票 ¥{diff}）',
        // 进项发票 > 采购付款 → 发票已到但尾款未付，应付账款未结清
        PURCHASE_PAY_SHORT:    '进项发票已到待支付尾款（应付账款剩余 ¥{diff}）',

        // --- 销售收入端：销项发票 vs 销售收款 ---
        // 销项发票 > 销售收款 → 已开票但客户未回款，客户欠款
        SALES_RECEIVE_MISSING: '已开票待收销售回款（客户欠款 ¥{diff}）',
        // 销售收款 > 销项发票 → 客户已回款但未给客户开票，待开票
        OUT_INVOICE_MISSING:   '回款已到账待开销项发票（待开票 ¥{diff}）',

        // --- 两栏收支汇总端：支出合计 vs 收入合计 ---
        // 支出 > 收入 → 项目垫资/超支
        INCOME_SHORT:          '项目暂处于垫资/超支状态（支出大于收入 ¥{diff}）',
        // 收入 > 支出 → 项目账面结余
        EXPENSE_SHORT:         '项目存在收入结余/账面盈余 ¥{diff}'
    },

    // ⑧ 徽章最终组合规则（多条问题时的汇总展示）
    //    {first_issue} → errorIssues 中第一条问题文案
    //    {extra_hint}  → 问题数 > 1 时追加的条数提示，取自 EXTRA_HINT
    ERROR_BADGE: '⚠️ {first_issue}{extra_hint}',
    EXTRA_HINT: '（另有 {count} 处异常待处理）',

    // ⑨ 项目锁定状态（非对账判定分支，但同属卡片状态徽章，一并纳入集中管理）
    LOCKED_BY:              '🔒 已锁定 · 操作人：{username}',
    LOCKED_UNKNOWN:         '🔒 项目数据已锁定',
    LOCKED_TOOLTIP_BY:      '当前项目已被 {username} 锁定编辑',
    LOCKED_TOOLTIP_UNKNOWN: '当前项目已锁定，暂不支持修改'
};

/**
 * 格式化提示词模板：将 {key} 占位符替换为 params[key]。
 * 找不到对应 key 时保留原始占位符文本，不抛异常，避免因配置文件被
 * 误改（漏填占位符）导致整页报错。
 */
window.formatReconcileTemplate = function (template, params) {
    params = params || {};
    return template.replace(/\{(\w+)\}/g, function (match, key) {
        return (key in params) ? params[key] : match;
    });
};
