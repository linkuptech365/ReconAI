"""
系统配置模块：品牌信息（软件名称/副标题/Logo）与业务主体（结算主体、币种、主题色）。

数据与业务库同在 DB_FILE 内，随「备份与恢复」一并导出/恢复。
业务主体只支持软停用，不提供物理删除，避免已入库流水的 _source 失去归属。
"""
import base64
import hashlib
import re
import sqlite3

from config import get_config
from core.db_connection import db_cursor

DEFAULT_APP_NAME = str(get_config('brand', 'app_name', default='财务数据中心'))
DEFAULT_APP_SUBTITLE = str(get_config('brand', 'app_subtitle', default='统一管理财务数据，智能解析、预处理和对账'))

# 预置币种（符号）。运行时以 currency_dict 表为准，管理员可在设置页追加；
# 这里保留一份作为建表种子与读取失败时的兜底，保证历史主体的币种永远可解析。
CURRENCIES = {
    'CNY': '¥',
    'HKD': 'HK$',
    'USD': '$',
    'EUR': '€',
}
_BUILTIN_CURRENCY_NAMES = {
    'CNY': '人民币',
    'HKD': '港元',
    'USD': '美元',
    'EUR': '欧元',
}
DEFAULT_CURRENCY = 'CNY'
# 1 单位外币兑人民币的参考汇率，仅作为首次建列时的初始值，需由管理员按实际结算汇率维护
_DEFAULT_RATES = {'CNY': 1.0, 'HKD': 0.92, 'USD': 7.2, 'EUR': 7.8}
RATE_MAX = 100000.0
CURRENCY_CODE_RE = re.compile(r'^[A-Z][A-Z0-9]{1,7}$')
CURRENCY_NAME_MAX = 20
CURRENCY_SYMBOL_MAX = 8
THEMES = ('blue', 'emerald', 'violet', 'amber')

APP_NAME_MAX = 30
APP_SUBTITLE_MAX = 80
SHORT_NAME_MAX = 12
FULL_NAME_MAX = 60
LOGO_MAX_BYTES = 512 * 1024

CODE_RE = re.compile(r'^[a-z][a-z0-9_]{1,31}$')

# config.yaml 未提供 entities.seed 且库内无历史数据时创建的通用占位主体
_PLACEHOLDER_ENTITY = ('main', '默认主体', '默认主体', 'CNY', 'blue', 1)

# 主体表读取失败（极端异常）时回退的默认主体代号
_FALLBACK_DEFAULT_ENTITY = _PLACEHOLDER_ENTITY[0]

# 用于判断主体是否已有历史流水
_DATA_TABLES = ('bank_flow', 'in_invoice', 'out_invoice')

_ready = False


def init_app_config_tables():
    """幂等建表；业务主体表为空时按 config.yaml / 历史数据 / 占位主体写入初始主体。"""
    global _ready
    with db_cursor() as cursor:
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS app_settings (
                key        TEXT PRIMARY KEY,
                value      TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS business_entities (
                code       TEXT PRIMARY KEY,
                short_name TEXT NOT NULL,
                full_name  TEXT NOT NULL,
                currency   TEXT NOT NULL DEFAULT 'CNY',
                theme      TEXT NOT NULL DEFAULT 'blue',
                enabled    INTEGER NOT NULL DEFAULT 1,
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS currency_dict (
                code       TEXT PRIMARY KEY,
                name       TEXT NOT NULL,
                symbol     TEXT NOT NULL,
                is_builtin INTEGER NOT NULL DEFAULT 0,
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        # INSERT OR IGNORE：已存在的预置币种（含管理员未改动过的）不会被覆盖
        cursor.executemany(
            'INSERT OR IGNORE INTO currency_dict (code, name, symbol, is_builtin, sort_order) '
            'VALUES (?, ?, ?, 1, ?)',
            [(code, _BUILTIN_CURRENCY_NAMES[code], symbol, order)
             for order, (code, symbol) in enumerate(CURRENCIES.items(), start=1)],
        )
        cursor.execute('PRAGMA table_info(currency_dict)')
        if 'rate_to_cny' not in [r[1] for r in cursor.fetchall()]:
            cursor.execute('ALTER TABLE currency_dict ADD COLUMN rate_to_cny REAL')
        # 仅对尚未设置汇率的预置币种写入参考值；管理员改过的汇率不会被覆盖
        cursor.executemany(
            'UPDATE currency_dict SET rate_to_cny = ? WHERE code = ? AND rate_to_cny IS NULL',
            [(rate, code) for code, rate in _DEFAULT_RATES.items()],
        )
        # 只有主体表完全为空才会写入初始数据；已有主体的库（含当前生产库）原样使用，不做任何覆盖
        cursor.execute('SELECT COUNT(*) FROM business_entities')
        if cursor.fetchone()[0] == 0:
            cursor.executemany(
                'INSERT INTO business_entities '
                '(code, short_name, full_name, currency, theme, enabled, sort_order) '
                'VALUES (?, ?, ?, ?, ?, 1, ?)',
                [(c, s, f, cur, th, order)
                 for c, s, f, cur, th, order in _initial_entity_seeds(cursor)],
            )
    _reset_default_entity_cache()
    _ready = True


def _has_business_data(cursor):
    """库里是否已有历史业务数据（用于区分老环境升级与全新客户环境）。"""
    for table in ('bank_flow', 'in_invoice', 'out_invoice', 'project_master'):
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,))
        if not cursor.fetchone():
            continue
        cursor.execute(f'SELECT 1 FROM "{table}" LIMIT 1')
        if cursor.fetchone():
            return True
    return False


def _configured_entity_seeds():
    """读取 config.yaml 的 entities.seed，跳过格式不合法的条目。"""
    seeds = []
    raw = get_config('entities', 'seed', default=[])
    if not isinstance(raw, list):
        return seeds
    for item in raw:
        if not isinstance(item, dict):
            continue
        code = str(item.get('code') or '').strip()
        short_name = str(item.get('short_name') or '').strip()
        full_name = str(item.get('full_name') or short_name).strip()
        if not CODE_RE.match(code) or not short_name:
            continue
        currency = str(item.get('currency') or DEFAULT_CURRENCY).strip().upper()
        theme = str(item.get('theme') or 'blue').strip()
        seeds.append((code, short_name[:SHORT_NAME_MAX], full_name[:FULL_NAME_MAX],
                      currency if currency in CURRENCIES else DEFAULT_CURRENCY,
                      theme if theme in THEMES else 'blue', len(seeds) + 1))
    return seeds


def _entity_seeds_from_data(cursor):
    """从历史业务数据的 _source 取值推断主体代号（按出现次数从多到少），名称暂用代号，可在设置页改名。"""
    counts = {}
    for table in _DATA_TABLES:
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,))
        if not cursor.fetchone():
            continue
        cursor.execute(f'PRAGMA table_info("{table}")')
        if '_source' not in [r[1] for r in cursor.fetchall()]:
            continue
        cursor.execute(f'SELECT "_source", COUNT(*) FROM "{table}" '
                       f'WHERE "_source" IS NOT NULL AND TRIM("_source") != \'\' GROUP BY "_source"')
        for source, n in cursor.fetchall():
            code = str(source).strip()
            if CODE_RE.match(code):
                counts[code] = counts.get(code, 0) + n
    ordered = sorted(counts, key=lambda c: (-counts[c], c))
    return [(code, code[:SHORT_NAME_MAX], code[:FULL_NAME_MAX], DEFAULT_CURRENCY,
             THEMES[i % len(THEMES)], i + 1) for i, code in enumerate(ordered)]


def _initial_entity_seeds(cursor):
    configured = _configured_entity_seeds()
    if configured:
        return configured
    if _has_business_data(cursor):
        derived = _entity_seeds_from_data(cursor)
        if derived:
            return derived
    return (_PLACEHOLDER_ENTITY,)


# ── 默认主体 ──────────────────────────────────────────────────────────────────

_default_entity_cache = None


def _reset_default_entity_cache():
    global _default_entity_cache
    _default_entity_cache = None


def get_default_entity_code():
    """默认主体代号：历史空值（_source / source 为 NULL 或空串）归属的主体。

    取值优先级：config.yaml 的 entities.default_code（需在主体表中存在）
    > business_entities 中 enabled=1 且 sort_order 最小的一条
    > 任意主体中 sort_order 最小的一条 > 占位主体代号。
    """
    global _default_entity_cache
    if _default_entity_cache:
        return _default_entity_cache
    code = _FALLBACK_DEFAULT_ENTITY
    try:
        _ensure_ready()
        pinned = str(get_config('entities', 'default_code', default='') or '').strip()
        with db_cursor() as cursor:
            if pinned:
                cursor.execute('SELECT code FROM business_entities WHERE code = ?', (pinned,))
                row = cursor.fetchone()
            else:
                row = None
            if not row:
                cursor.execute(
                    'SELECT code FROM business_entities WHERE enabled = 1 '
                    'ORDER BY sort_order, rowid LIMIT 1')
                row = cursor.fetchone()
            if not row:
                cursor.execute('SELECT code FROM business_entities ORDER BY sort_order, rowid LIMIT 1')
                row = cursor.fetchone()
        if row:
            code = row[0]
            _default_entity_cache = code
    except Exception:
        pass
    return code


def _ensure_ready():
    if not _ready:
        init_app_config_tables()


# ── 设置键值 ──────────────────────────────────────────────────────────────────

def _get_setting(cursor, key, default=None):
    cursor.execute('SELECT value FROM app_settings WHERE key = ?', (key,))
    row = cursor.fetchone()
    return row[0] if row and row[0] is not None else default


def _put_setting(cursor, key, value):
    cursor.execute(
        'INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) '
        'ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP',
        (key, value),
    )


def _delete_setting(cursor, key):
    cursor.execute('DELETE FROM app_settings WHERE key = ?', (key,))


# ── 入槽主体一致性开关 ────────────────────────────────────────────────────────

ENFORCE_SAME_ENTITY_SLOT_KEY = 'enforce_same_entity_slot'


def get_enforce_same_entity_slot():
    """是否强制卡片所属主体与项目所属主体一致才能入槽。未配置或读取异常均视为关闭。"""
    try:
        _ensure_ready()
        with db_cursor() as cursor:
            value = _get_setting(cursor, ENFORCE_SAME_ENTITY_SLOT_KEY, '0')
        return str(value).strip().lower() in ('1', 'true', 'yes', 'on')
    except Exception:
        return False


def set_enforce_same_entity_slot(enabled):
    _ensure_ready()
    with db_cursor() as cursor:
        _put_setting(cursor, ENFORCE_SAME_ENTITY_SLOT_KEY, '1' if enabled else '0')


# ── 品牌 ──────────────────────────────────────────────────────────────────────

def default_brand():
    return {
        'app_name': DEFAULT_APP_NAME,
        'app_subtitle': DEFAULT_APP_SUBTITLE,
        'has_logo': False,
        'logo_url': None,
    }


def get_brand():
    """读取品牌配置；任何异常都回退默认值，不影响页面渲染。"""
    try:
        _ensure_ready()
        with db_cursor() as cursor:
            name = _get_setting(cursor, 'app_name', DEFAULT_APP_NAME)
            subtitle = _get_setting(cursor, 'app_subtitle', DEFAULT_APP_SUBTITLE)
            version = _get_setting(cursor, 'logo_version')
        has_logo = bool(version)
        return {
            'app_name': name,
            'app_subtitle': subtitle,
            'has_logo': has_logo,
            'logo_url': f'/api/config/logo/file?v={version}' if has_logo else None,
        }
    except Exception:
        return default_brand()


def get_logo():
    """返回 (bytes, mime)；未设置返回 (None, None)。"""
    _ensure_ready()
    with db_cursor() as cursor:
        data = _get_setting(cursor, 'logo_data')
        mime = _get_setting(cursor, 'logo_mime')
    if not data or not mime:
        return None, None
    return base64.b64decode(data), mime


def validate_logo(filename, data):
    """校验 Logo 文件，返回 (mime, 错误信息)。扩展名、体积与文件头都必须匹配。"""
    if not data:
        return None, '未选择 Logo 文件'
    if len(data) > LOGO_MAX_BYTES:
        return None, 'Logo 文件不能超过 512KB'
    ext = (filename or '').rsplit('.', 1)[-1].lower() if '.' in (filename or '') else ''
    if ext not in ('png', 'jpg', 'jpeg', 'svg'):
        return None, '仅支持 PNG / SVG / JPG 格式'

    if ext == 'png':
        if not data.startswith(b'\x89PNG\r\n\x1a\n'):
            return None, '文件内容不是有效的 PNG 图片'
        return 'image/png', None
    if ext in ('jpg', 'jpeg'):
        if not data.startswith(b'\xff\xd8\xff'):
            return None, '文件内容不是有效的 JPG 图片'
        return 'image/jpeg', None

    try:
        text = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        return None, 'SVG 文件需为 UTF-8 编码'
    lowered = text.lower()
    if '<svg' not in lowered:
        return None, '文件内容不是有效的 SVG'
    if '<script' in lowered or 'javascript:' in lowered or '<foreignobject' in lowered \
            or re.search(r'\son\w+\s*=', lowered):
        return None, 'SVG 含有不安全的脚本内容，已拒绝上传'
    return 'image/svg+xml', None


def save_brand(app_name, app_subtitle, logo_bytes=None, logo_mime=None, reset_logo=False):
    """保存品牌配置，返回 (True, None) 或 (False, 错误信息)。"""
    _ensure_ready()
    app_name = (app_name or '').strip()
    app_subtitle = (app_subtitle or '').strip()
    if not app_name:
        return False, '软件名称不能为空'
    if len(app_name) > APP_NAME_MAX:
        return False, f'软件名称不能超过 {APP_NAME_MAX} 个字符'
    if len(app_subtitle) > APP_SUBTITLE_MAX:
        return False, f'软件副标题不能超过 {APP_SUBTITLE_MAX} 个字符'

    with db_cursor() as cursor:
        _put_setting(cursor, 'app_name', app_name)
        _put_setting(cursor, 'app_subtitle', app_subtitle)
        if logo_bytes is not None:
            _put_setting(cursor, 'logo_data', base64.b64encode(logo_bytes).decode('ascii'))
            _put_setting(cursor, 'logo_mime', logo_mime)
            _put_setting(cursor, 'logo_version', hashlib.md5(logo_bytes).hexdigest()[:10])
        elif reset_logo:
            for key in ('logo_data', 'logo_mime', 'logo_version'):
                _delete_setting(cursor, key)
    return True, None


# ── 业务主体 ──────────────────────────────────────────────────────────────────

def _has_history(cursor, code):
    """该主体在导入表中是否已有流水/发票（以 _source 判定；默认主体含历史空值）。"""
    is_default = code == get_default_entity_code()
    for table in _DATA_TABLES:
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,))
        if not cursor.fetchone():
            continue
        cursor.execute(f'PRAGMA table_info("{table}")')
        if '_source' not in [c[1] for c in cursor.fetchall()]:
            continue
        if is_default:
            cursor.execute(
                f'SELECT 1 FROM "{table}" WHERE "_source" IS NULL OR "_source" = \'\' OR "_source" = ? LIMIT 1',
                (code,),
            )
        else:
            cursor.execute(f'SELECT 1 FROM "{table}" WHERE "_source" = ? LIMIT 1', (code,))
        if cursor.fetchone():
            return True
    return False


# ── 币种字典 ──────────────────────────────────────────────────────────────────

def _currency_symbol_map(cursor):
    """{code: symbol}；字典表读取失败时回退到预置币种，避免页面渲染中断。"""
    try:
        cursor.execute('SELECT code, symbol FROM currency_dict')
        symbols = {r[0]: r[1] for r in cursor.fetchall()}
    except sqlite3.Error:
        symbols = {}
    return {**CURRENCIES, **symbols}


def get_currency_symbols():
    _ensure_ready()
    with db_cursor() as cursor:
        return _currency_symbol_map(cursor)


def list_currencies():
    """按排序列出全部币种：[{code, name, symbol, builtin}]。"""
    _ensure_ready()
    try:
        with db_cursor() as cursor:
            cursor.execute(
                'SELECT code, name, symbol, is_builtin, rate_to_cny '
                'FROM currency_dict ORDER BY sort_order, rowid')
            rows = cursor.fetchall()
    except sqlite3.Error:
        rows = []
    if not rows:
        return [{'code': c, 'name': _BUILTIN_CURRENCY_NAMES[c], 'symbol': s, 'builtin': True,
                 'rate_to_cny': _DEFAULT_RATES.get(c)}
                for c, s in CURRENCIES.items()]
    return [{'code': r[0], 'name': r[1], 'symbol': r[2], 'builtin': bool(r[3]),
             'rate_to_cny': 1.0 if r[0] == DEFAULT_CURRENCY else r[4]} for r in rows]


# ── 汇率（外币 → 人民币） ─────────────────────────────────────────────────────

_rate_cache = None


def get_rate_map():
    """{币种代码: 兑人民币汇率}。未设置汇率的币种不在结果里，由 convert_to_cny 决定兜底方式。"""
    global _rate_cache
    if _rate_cache is not None:
        return _rate_cache
    _ensure_ready()
    try:
        with db_cursor() as cursor:
            cursor.execute('SELECT code, rate_to_cny FROM currency_dict WHERE rate_to_cny IS NOT NULL')
            rates = {r[0]: float(r[1]) for r in cursor.fetchall() if r[1] and float(r[1]) > 0}
    except sqlite3.Error:
        rates = {}
    rates[DEFAULT_CURRENCY] = 1.0
    _rate_cache = rates
    return rates


def convert_to_cny(amount, currency):
    """把金额按币种折算成人民币；币种为空按人民币处理，未设置汇率的外币保持原值并记录告警。"""
    code = str(currency or '').strip().upper() or DEFAULT_CURRENCY
    if code == DEFAULT_CURRENCY:
        return amount
    rate = get_rate_map().get(code)
    if rate is None:
        print(f'[v0] 币种 {code} 未设置汇率，金额按原值计入')
        return amount
    return amount * rate


def set_currency_rate(code, rate):
    """设置币种兑人民币汇率；人民币固定为 1，不允许修改。"""
    global _rate_cache
    _ensure_ready()
    code = (code or '').strip().upper()
    if code == DEFAULT_CURRENCY:
        return False, '人民币是本位币，汇率固定为 1'
    try:
        rate = float(rate)
    except (TypeError, ValueError):
        return False, '汇率必须是数字'
    if not (0 < rate <= RATE_MAX):
        return False, f'汇率必须大于 0 且不超过 {int(RATE_MAX)}'
    with db_cursor() as cursor:
        cursor.execute('UPDATE currency_dict SET rate_to_cny = ? WHERE code = ?', (rate, code))
        if cursor.rowcount == 0:
            return False, f'币种 {code} 不存在'
    _rate_cache = None
    return True, None


def create_currency(code, name, symbol):
    """新增自定义币种；预置币种与已有代码不允许覆盖，避免已入库数据的符号被悄悄改变。"""
    _ensure_ready()
    code = (code or '').strip().upper()
    name = (name or '').strip()
    symbol = (symbol or '').strip()
    if not CURRENCY_CODE_RE.match(code):
        return False, '币种代码需为 2-8 位大写字母或数字，并以字母开头（如 JPY、GBP）'
    if not name:
        return False, '币种名称不能为空'
    if len(name) > CURRENCY_NAME_MAX:
        return False, f'币种名称不能超过 {CURRENCY_NAME_MAX} 个字符'
    if not symbol:
        return False, '币种符号不能为空'
    if len(symbol) > CURRENCY_SYMBOL_MAX:
        return False, f'币种符号不能超过 {CURRENCY_SYMBOL_MAX} 个字符'
    try:
        with db_cursor() as cursor:
            cursor.execute('SELECT COALESCE(MAX(sort_order), 0) + 1 FROM currency_dict')
            next_order = cursor.fetchone()[0]
            cursor.execute(
                'INSERT INTO currency_dict (code, name, symbol, is_builtin, sort_order) '
                'VALUES (?, ?, ?, 0, ?)',
                (code, name, symbol, next_order),
            )
    except sqlite3.IntegrityError:
        return False, f'币种代码 {code} 已存在'
    return True, None


def _row_to_entity(row, symbols=None):
    symbols = symbols if symbols is not None else CURRENCIES
    return {
        'code': row['code'],
        'short_name': row['short_name'],
        'full_name': row['full_name'],
        'currency': row['currency'],
        'symbol': symbols.get(row['currency'], ''),
        'theme': row['theme'] if row['theme'] in THEMES else 'blue',
        'enabled': bool(row['enabled']),
        'sort_order': row['sort_order'],
    }


def list_entities(enabled_only=False, with_usage=False):
    """按排序列出业务主体；with_usage 时附带 has_data 标记（仅管理页使用）。"""
    _ensure_ready()
    sql = ('SELECT code, short_name, full_name, currency, theme, enabled, sort_order '
           'FROM business_entities')
    if enabled_only:
        sql += ' WHERE enabled = 1'
    sql += ' ORDER BY sort_order, rowid'
    with db_cursor() as cursor:
        symbols = _currency_symbol_map(cursor)
        cursor.execute(sql)
        entities = [_row_to_entity(r, symbols) for r in cursor.fetchall()]
        if with_usage:
            for entity in entities:
                entity['has_data'] = _has_history(cursor, entity['code'])
    return entities


def get_entity(code):
    _ensure_ready()
    with db_cursor() as cursor:
        symbols = _currency_symbol_map(cursor)
        cursor.execute(
            'SELECT code, short_name, full_name, currency, theme, enabled, sort_order '
            'FROM business_entities WHERE code = ?', (code,))
        row = cursor.fetchone()
    return _row_to_entity(row, symbols) if row else None


def get_active_entity_codes():
    return {e['code'] for e in list_entities(enabled_only=True)}


def get_all_entity_codes():
    """含已停用主体：停用不删除历史数据，校验归属时仍需认得。"""
    return {e['code'] for e in list_entities()}


def source_clause(code, column='"_source"'):
    """按主体识别代号生成 SQL 过滤条件。

    默认主体（见 get_default_entity_code）历史空值归它；其余主体只认精确匹配。
    code 会被正则校验后再内联，非法代号返回恒假条件，避免注入。
    """
    code = (code or '').strip()
    if not CODE_RE.match(code):
        return '1=0'
    if code == get_default_entity_code():
        return f"({column} IS NULL OR {column} = '' OR {column} = '{code}')"
    return f"{column} = '{code}'"


def normalize_source(value):
    """_source / project_master.source 的归属值；空值归默认主体。"""
    return (value or '').strip() or get_default_entity_code()


def _validate_entity_fields(short_name, full_name, currency, theme):
    if not short_name:
        return '主体简称不能为空'
    if len(short_name) > SHORT_NAME_MAX:
        return f'主体简称不能超过 {SHORT_NAME_MAX} 个字符'
    if not full_name:
        return '企业法定全称不能为空'
    if len(full_name) > FULL_NAME_MAX:
        return f'企业法定全称不能超过 {FULL_NAME_MAX} 个字符'
    if currency not in get_currency_symbols():
        return '不支持的结算货币'
    if theme not in THEMES:
        return '不支持的主题色'
    return None


def create_entity(code, short_name, full_name, currency, theme):
    _ensure_ready()
    code = (code or '').strip()
    short_name = (short_name or '').strip()
    full_name = (full_name or '').strip()
    if not CODE_RE.match(code):
        return False, '识别代号需以小写字母开头，仅含小写字母、数字、下划线，长度 2-32'
    err = _validate_entity_fields(short_name, full_name, currency, theme)
    if err:
        return False, err
    try:
        with db_cursor() as cursor:
            cursor.execute('SELECT COALESCE(MAX(sort_order), 0) + 1 FROM business_entities')
            next_order = cursor.fetchone()[0]
            cursor.execute(
                'INSERT INTO business_entities '
                '(code, short_name, full_name, currency, theme, enabled, sort_order) '
                'VALUES (?, ?, ?, ?, ?, 1, ?)',
                (code, short_name, full_name, currency, theme, next_order),
            )
    except sqlite3.IntegrityError:
        return False, f'识别代号 {code} 已存在'
    return True, None


def update_entity(code, short_name, full_name, currency, theme):
    """识别代号不可修改，因为它是历史数据 _source 的归属标识。"""
    _ensure_ready()
    short_name = (short_name or '').strip()
    full_name = (full_name or '').strip()
    err = _validate_entity_fields(short_name, full_name, currency, theme)
    if err:
        return False, err
    with db_cursor() as cursor:
        cursor.execute(
            'UPDATE business_entities SET short_name = ?, full_name = ?, currency = ?, theme = ?, '
            'updated_at = CURRENT_TIMESTAMP WHERE code = ?',
            (short_name, full_name, currency, theme, code),
        )
        if cursor.rowcount == 0:
            return False, '业务主体不存在'
    _reset_default_entity_cache()
    return True, None


def set_entity_enabled(code, enabled):
    _ensure_ready()
    with db_cursor() as cursor:
        cursor.execute(
            'UPDATE business_entities SET enabled = ?, updated_at = CURRENT_TIMESTAMP WHERE code = ?',
            (1 if enabled else 0, code),
        )
        if cursor.rowcount == 0:
            return False, '业务主体不存在'
    _reset_default_entity_cache()
    return True, None
