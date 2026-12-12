/**
 * 业务主体公共工具。
 * 主体列表由后端通过 window.__ENTITIES__ 注入（见 templates/_entity_bootstrap.html），
 * 结构：[{ code, short_name, full_name, currency, theme, enabled }]
 * 页面里不要再写死 source === 'a' ? '主体A' : '主体B'，统一走这里。
 */
(function (global) {
    'use strict';

    var DEFAULT_THEME = 'blue';

    function getEntities() {
        return Array.isArray(global.__ENTITIES__) ? global.__ENTITIES__ : [];
    }

    /** 主体编码 -> 显示名称；找不到时原样返回编码（已停用或已删除的历史数据仍可读） */
    function getEntityName(code, entities) {
        var list = entities || getEntities();
        for (var i = 0; i < list.length; i++) {
            if (list[i].code === code) return list[i].short_name || list[i].name || code;
        }
        return code;
    }

    function getEntity(code, entities) {
        var list = entities || getEntities();
        for (var i = 0; i < list.length; i++) {
            if (list[i].code === code) return list[i];
        }
        return null;
    }

    /** 主体编码 -> 主题名（blue / emerald / violet / amber） */
    function getEntityTheme(code, entities) {
        var found = getEntity(code, entities);
        return (found && found.theme) || DEFAULT_THEME;
    }

    /** 主体编码 -> 主题 CSS 类名，配合 entity-themes.css 使用 */
    function getEntityThemeClass(code, entities) {
        return 'ent-' + getEntityTheme(code, entities);
    }

    var THEME_PALETTE = {
        blue:    { hex: '#38bdf8', rgb: '56,189,248' },
        emerald: { hex: '#34d399', rgb: '52,211,153' },
        violet:  { hex: '#a78bfa', rgb: '167,139,250' },
        amber:   { hex: '#fb923c', rgb: '251,146,60' }
    };

    /** 主体编码 -> { hex, rgb }，供 Chart.js 等需要具体色值的场景使用 */
    function getEntityPalette(code, entities) {
        return THEME_PALETTE[getEntityTheme(code, entities)] || THEME_PALETTE[DEFAULT_THEME];
    }

    function escapeHtml(text) {
        return String(text == null ? '' : text).replace(/[&<>"']/g, function (ch) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
        });
    }

    /** 渲染表格行里的主体小徽章（HTML 字符串） */
    function renderEntityTag(code, entities) {
        return '<span class="ent-tag ' + getEntityThemeClass(code, entities) + '">' +
            escapeHtml(getEntityName(code, entities)) + '</span>';
    }

    /** 已启用主体编码集合 */
    function getEntityCodes(entities) {
        return (entities || getEntities()).map(function (e) { return e.code; });
    }

    /** 历史数据 _source 为空时的归属主体：第一个已启用主体（与后端旧数据归并口径一致） */
    function getDefaultEntityCode(entities) {
        var list = entities || getEntities();
        return list.length ? list[0].code : '';
    }

    /** 发票的购/销方名称是否属于该主体（按简称或全称包含匹配）；主体不存在时不过滤 */
    function entityMatchesName(code, name, entities) {
        var ent = getEntity(code, entities);
        if (!ent) return true;
        var text = String(name == null ? '' : name);
        var short = ent.short_name || '';
        var full = ent.full_name || '';
        return (short !== '' && text.indexOf(short) !== -1) || (full !== '' && text.indexOf(full) !== -1);
    }

    var DEFAULT_CURRENCY = 'CNY';
    var FALLBACK_CURRENCIES = [
        { code: 'CNY', name: '人民币', symbol: '¥' },
        { code: 'HKD', name: '港元', symbol: 'HK$' },
        { code: 'USD', name: '美元', symbol: '$' },
        { code: 'EUR', name: '欧元', symbol: '€' }
    ];

    /** 币种字典由后端注入 window.__CURRENCIES__：[{ code, name, symbol, builtin }] */
    function getCurrencies() {
        var list = global.__CURRENCIES__;
        return Array.isArray(list) && list.length ? list : FALLBACK_CURRENCIES;
    }

    function getCurrencySymbol(code) {
        var list = getCurrencies();
        for (var i = 0; i < list.length; i++) {
            if (list[i].code === code) return list[i].symbol;
        }
        return code || '¥';
    }

    /** 主体编码 -> 结算货币 code；主体不存在时回退 CNY */
    function getEntityCurrency(code, entities) {
        var ent = getEntity(code, entities);
        return (ent && ent.currency) || DEFAULT_CURRENCY;
    }

    /**
     * 单张卡片的币种：优先使用自身 currency；为空时继承所属主体（_source，缺失时归默认主体）
     * 的结算货币；现金记录没有主体，兜底 CNY。存量记录据此无需回填即可正确渲染。
     */
    function getCardCurrency(card, table) {
        if (card && card.currency) return String(card.currency).toUpperCase();
        if (table === 'cash_flow') return DEFAULT_CURRENCY;
        var source = (card && card._source) || getDefaultEntityCode();
        return getEntityCurrency(source);
    }

    /** 1234.5 -> "1,234.50"，不带符号 */
    function formatAmount(amount) {
        var n = Number(amount) || 0;
        return n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }

    /** { USD: 1000, CNY: 3000 } -> "$ 1,000.00 + ¥ 3,000.00"（不同币种分组展示，绝不相加） */
    function formatCurrencyTotals(totals) {
        var codes = Object.keys(totals || {});
        if (!codes.length) return getCurrencySymbol(DEFAULT_CURRENCY) + ' ' + formatAmount(0);
        return codes.map(function (c) {
            return getCurrencySymbol(c) + ' ' + formatAmount(totals[c]);
        }).join(' + ');
    }

    global.getCurrencies = getCurrencies;
    global.getCurrencySymbol = getCurrencySymbol;
    global.getEntityCurrency = getEntityCurrency;
    global.getCardCurrency = getCardCurrency;
    global.formatAmount = formatAmount;
    global.formatCurrencyTotals = formatCurrencyTotals;
    global.DEFAULT_CURRENCY = DEFAULT_CURRENCY;
    global.entityMatchesName = entityMatchesName;
    global.getDefaultEntityCode = getDefaultEntityCode;
    global.getEntities = getEntities;
    global.getEntity = getEntity;
    global.getEntityName = getEntityName;
    global.getEntityTheme = getEntityTheme;
    global.getEntityThemeClass = getEntityThemeClass;
    global.getEntityPalette = getEntityPalette;
    global.renderEntityTag = renderEntityTag;
    global.getEntityCodes = getEntityCodes;
})(window);
