"""
导入数据的币种识别，以及指纹中的币种标识。

识别优先级（逐行）：
  1. Excel 里的「币种 / 货币 / 币别 / Currency」列，按中英文别名映射成标准代码
  2. 金额单元格自带的币种符号前缀（HK$、US$、$、€ ...）
  3. 兜底：继承本次导入所选业务主体的结算货币

指纹兼容：
  币种与所属业务主体的结算货币一致时，指纹保持原样（存量记录 100% 幂等，不论主体是不是人民币）；
  只有币种与主体结算货币不一致时才追加 "|CCY=代码"，避免同主体不同币种同额流水互相碰撞。
"""
import re
import time

import pandas as pd

DEFAULT_CURRENCY = 'CNY'
CURRENCY_COLUMN = 'currency'

CURRENCY_COLS = ['币种', '货币', '币别', '交易币种', '货币名称', '币种名称',
                 'currency', 'ccy', 'currency code']
AMOUNT_COL_KEYWORDS = ('金额', '发生额', '余额', '价税合计', '税额', '收入', '支出')

# 预置币种的常见中英文写法；仅当该币种存在于币种字典时才生效
_ALIASES = {
    'CNY': ['人民币', '人民币元', 'RMB', 'CNY', 'CNH', 'CN¥', 'RMB¥', '元'],
    'HKD': ['港币', '港元', '港幣', 'HKD', 'HK$', 'HK＄'],
    'USD': ['美元', '美金', '美圆', 'USD', 'US$', 'US＄'],
    'EUR': ['欧元', '歐元', 'EUR'],
}

_PREFIX_RE = re.compile(r'^\s*(?P<prefix>[^\d\-+.,()（）\s]+)\s*(?P<num>[-+]?\d[\d,]*(?:\.\d+)?)\s*$')
_TOKEN_RE = re.compile(r'[A-Za-z]{2,8}')

_ENTITY_CACHE_TTL = 5.0
_entity_cache = {}


def _load_dictionary():
    """返回 (别名/名称/代码 -> 代码, 符号 -> 代码, 已知代码集合)。"""
    from core.app_config import list_currencies
    items = list_currencies()
    codes = {c['code'] for c in items}
    names = {}
    symbols = {}
    for c in items:
        names[c['code'].upper()] = c['code']
        names[c['name'].strip().upper()] = c['code']
        symbols[c['symbol'].strip().upper()] = c['code']
    for code, aliases in _ALIASES.items():
        if code in codes:
            for alias in aliases:
                names[alias.upper()] = code
    return names, symbols, codes


def _clean(value):
    if value is None:
        return ''
    try:
        if pd.isna(value):
            return ''
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    return '' if text.lower() in ('nan', 'none', 'nat', 'null') else text


def _resolve_label(text, names, symbols):
    """把「币种」列里的文字解析成标准代码；认不出返回 None。"""
    text = _clean(text)
    if not text:
        return None
    key = text.upper()
    if key in names:
        return names[key]
    if key in symbols and key != '$':
        return symbols[key]
    for token in _TOKEN_RE.findall(key):
        if token in names:
            return names[token]
    for name, code in names.items():
        if len(name) >= 2 and name in key:
            return code
    return None


def _resolve_prefix(prefix, default_code, names, symbols):
    """金额前缀 -> 代码。裸 $ 有歧义：主体结算币种本身用 $ 系符号则沿用，否则按美元。"""
    key = prefix.strip().upper()
    if key == '$' or key == '＄':
        default_symbol = next((s for s, c in symbols.items() if c == default_code), '')
        return default_code if '$' in default_symbol else ('USD' if 'USD' in names.values() else None)
    if key in ('¥', '￥'):
        return 'CNY' if 'CNY' in names.values() else None
    if key in names:
        return names[key]
    return symbols.get(key)


def attach_currency_column(df, default_code):
    """
    给导入的 DataFrame 新增/覆盖 currency 列（标准币种代码），并把「HK$1,000.00」这类带符号前缀的
    金额单元格还原成纯数字，保证后续金额计算可用。
    返回 (df, stats)，stats = {'by_code': {代码: 行数}, 'by_column': n, 'by_symbol': n, 'by_default': n}。
    """
    default_code = (default_code or DEFAULT_CURRENCY).upper()
    names, symbols, codes = _load_dictionary()
    if default_code not in codes:
        default_code = DEFAULT_CURRENCY

    columns = list(df.columns)
    currency_cols = [c for c in columns if str(c).strip().lower() in CURRENCY_COLS and c != CURRENCY_COLUMN]
    if CURRENCY_COLUMN in columns:
        currency_cols.append(CURRENCY_COLUMN)
    amount_cols = [c for c in columns
                   if c not in currency_cols
                   and any(k in str(c) for k in AMOUNT_COL_KEYWORDS)
                   and '币' not in str(c)]

    result = []
    by_column = by_symbol = by_default = 0
    cleaned_cells = {}

    for idx, row in df.iterrows():
        code = None
        for col in currency_cols:
            code = _resolve_label(row.get(col), names, symbols)
            if code:
                by_column += 1
                break
        if not code:
            for col in amount_cols:
                cell = row.get(col)
                if not isinstance(cell, str):
                    continue
                match = _PREFIX_RE.match(cell)
                if not match:
                    continue
                resolved = _resolve_prefix(match.group('prefix'), default_code, names, symbols)
                if resolved:
                    code = resolved
                    by_symbol += 1
                    break
        if not code:
            code = default_code
            by_default += 1
        result.append(code)

    # 无论币种来自哪一层，只要金额单元格是「符号+数字」，都还原成纯数字（识别不出的前缀原样保留）
    for col in amount_cols:
        if pd.api.types.is_numeric_dtype(df[col]):
            continue
        for idx, cell in df[col].items():
            if not isinstance(cell, str):
                continue
            match = _PREFIX_RE.match(cell)
            if not match:
                continue
            if _resolve_prefix(match.group('prefix'), default_code, names, symbols):
                cleaned_cells[(col, idx)] = float(match.group('num').replace(',', ''))
    # 新版 pandas 的字符串列不接受写入浮点数，先转成通用 object 列
    for col in {c for c, _ in cleaned_cells}:
        df[col] = df[col].astype(object)
    for (col, idx), number in cleaned_cells.items():
        df.at[idx, col] = number

    df[CURRENCY_COLUMN] = result
    by_code = {}
    for code in result:
        by_code[code] = by_code.get(code, 0) + 1
    return df, {'by_code': by_code, 'by_column': by_column,
                'by_symbol': by_symbol, 'by_default': by_default}


def find_unregistered_currencies(values):
    """返回 values 中无法对应到系统币种字典的原始写法（去重、保序）；全部登记过则返回空列表。"""
    names, symbols, _ = _load_dictionary()
    unknown = []
    for text in dict.fromkeys(_clean(v) for v in values):
        if text and _resolve_label(text, names, symbols) is None:
            unknown.append(text)
    return unknown


def entity_currency(source):
    """业务主体的结算货币（带 5 秒缓存，避免给大批量行算指纹时反复查库）。查不到按人民币。"""
    source = _clean(source)
    now = time.monotonic()
    cached = _entity_cache.get(source)
    if cached and now - cached[0] < _ENTITY_CACHE_TTL:
        return cached[1]
    code = DEFAULT_CURRENCY
    try:
        from core.app_config import get_entity
        entity = get_entity(source) if source else None
        if entity and entity.get('currency'):
            code = str(entity['currency']).upper()
    except Exception:
        code = DEFAULT_CURRENCY
    _entity_cache[source] = (now, code)
    return code


def fingerprint_currency_suffix(currency, source):
    """指纹里追加的币种标识；币种为空，或与主体结算货币一致时返回空串（保持原指纹不变）。"""
    code = _clean(currency).upper()
    if not code or code == entity_currency(source):
        return ''
    return f'|CCY={code}'
