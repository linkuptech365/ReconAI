"""
增值税发票（in_invoice / out_invoice）导入去重：业务指纹模块

指纹 = sha256(f"{_source}_{发票号码}_{发票代码}_{开票日期}_{价税合计}_{货物名称}" + 明细区分后缀)

设计要点
1. _source 参与指纹，且库内比对只取当前主体的指纹，不同主体互不误杀。
2. 指纹只取"业务键"，不含发票状态、导出时间等会变的列，重新导出（状态变更）不会再被当成新发票。
3. 新导入的行与库内存量行走同一个 calc_invoice_fp，日期 / 金额 / 编号的格式差异先归一再入键。
4. 一票多行：除规范里的货物名称外，再追加 金额/税额/数量/单价/规格型号 作为明细区分后缀，
   避免同一张发票里同名货物的两行被误判为重复而丢行。
5. 存量数据只 UPDATE _fingerprint 一列，不删除、不改 rowid、不改其它列，已有对账关联不受影响。
6. 库内比对只按 (_source, _fingerprint IN 当前批次) 查询，不再整表读入内存。
"""
import hashlib
import re
import threading
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import pandas as pd

from core.currency_detect import fingerprint_currency_suffix

INVOICE_TABLES = ('in_invoice', 'out_invoice')
FP_COLUMN = '_fingerprint'
def _default_source():
    """空 _source 归属的默认主体代号（延迟读取，避免模块导入期访问数据库）。"""
    from core.app_config import get_default_entity_code
    return get_default_entity_code()
FP_LENGTH = 64  # sha256 十六进制长度

NUMBER_COLS = ['发票号码', '数电发票号码']
CODE_COLS = ['发票代码']
DATE_COLS = ['开票日期']
AMOUNT_COLS = ['价税合计', '金额']
ITEM_COLS = ['货物或应税劳务名称', '商品名称']

_NULL_TEXT = {'', 'nan', 'none', 'nat', 'null'}
_TWO_PLACES = Decimal('0.01')
_DATE_RE = re.compile(r'(\d{4})\D+(\d{1,2})\D+(\d{1,2})')
_TRAILING_ZERO_RE = re.compile(r'\.0+$')
_IN_CHUNK = 500  # 低于 SQLite 老版本 999 个绑定变量的上限

_backfill_lock = threading.Lock()


def _clean(value):
    if value is None:
        return ''
    try:
        if pd.isna(value):
            return ''
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    if text.lower() in _NULL_TEXT:
        return ''
    return text


def _clean_id(value):
    """发票号码 / 代码：去空格与末尾 ".0"（只去结尾，不动号码中间的 ".0"）。"""
    return _TRAILING_ZERO_RE.sub('', _clean(value))


def _norm_date(value):
    text = _clean(value)
    match = _DATE_RE.search(text)
    if match:
        y, m, d = match.groups()
        return f'{int(y):04d}{int(m):02d}{int(d):02d}'
    for ch in ('-', '/', '.'):
        text = text.replace(ch, '')
    return text.strip()


def _to_decimal(text):
    text = text.replace(',', '').replace('，', '').replace('¥', '').replace('￥', '').strip()
    return Decimal(text)


def _money2(value, empty='0'):
    text = _clean(value)
    if not text:
        return empty
    try:
        return format(_to_decimal(text).quantize(_TWO_PLACES, rounding=ROUND_HALF_UP), 'f')
    except (InvalidOperation, ValueError):
        return text.replace(',', '').replace('¥', '').strip()


def _plain_number(value):
    """数量 / 单价：去掉无意义的尾零，1、1.0、1.00 视为同一个值。"""
    text = _clean(value)
    if not text:
        return ''
    try:
        number = _to_decimal(text)
    except (InvalidOperation, ValueError):
        return text
    if number == 0:
        return '0'
    return format(number.normalize(), 'f')


def _first(row, candidates, cleaner):
    for name in candidates:
        val = cleaner(row.get(name))
        if val:
            return val
    return ''


def calc_invoice_fp(row, source):
    """row: 任何带 .get 的映射（dict / Series）。返回 64 位 sha256 指纹。"""
    src = _clean(source).lower()
    inv_num = _first(row, NUMBER_COLS, _clean_id)
    inv_code = _first(row, CODE_COLS, _clean_id)
    inv_date = _first(row, DATE_COLS, _norm_date)
    amt = _first(row, AMOUNT_COLS, lambda v: _money2(v, empty='')) or '0.00'
    item_name = _first(row, ITEM_COLS, _clean)

    raw_key = f'{src}_{inv_num}_{inv_code}_{inv_date}_{amt}_{item_name}'

    detail = '|'.join([
        _money2(row.get('金额'), empty=''),
        _money2(row.get('税额'), empty=''),
        _plain_number(row.get('数量')),
        _plain_number(row.get('单价')),
        _clean(row.get('规格型号')),
    ])
    if detail.strip('|'):
        raw_key += f'_{detail}'

    # 币种与主体结算货币一致时不追加，存量记录的指纹保持不变
    raw_key += fingerprint_currency_suffix(row.get('currency'), src)

    return hashlib.sha256(raw_key.encode('utf-8')).hexdigest()


def fingerprints_for_dataframe(df, source):
    columns = list(df.columns)
    return [calc_invoice_fp(dict(zip(columns, values)), source)
            for values in df.itertuples(index=False, name=None)]


_DT_HEAD_RE = re.compile(r'^\s*(\d{4})\D+(\d{1,2})\D+(\d{1,2})')
_TIME_RE = re.compile(r'(\d{1,2}):(\d{2})(?::(\d{2}))?')

SELLER_COLS = ['销方名称', '销售方名称', '销售方']
BUYER_COLS = ['购买方名称', '购方名称']


def normalize_invoice_datetime(value):
    """开票日期规整为 YYYY-MM-DD HH:MM:SS，去掉微秒尾巴；原值只有日期就保持 YYYY-MM-DD，
    不凭空补 00:00:00；无法识别的格式原样返回，不做破坏性改写。"""
    if isinstance(value, (datetime, pd.Timestamp)):
        if pd.isna(value):
            return value
        if value.hour == 0 and value.minute == 0 and value.second == 0:
            return value.strftime('%Y-%m-%d')
        return value.strftime('%Y-%m-%d %H:%M:%S')
    text = _clean(value)
    head = _DT_HEAD_RE.match(text)
    if not head:
        return value
    y, m, d = (int(g) for g in head.groups())
    out = f'{y:04d}-{m:02d}-{d:02d}'
    clock = _TIME_RE.search(text[head.end():])
    if clock:
        hh, mm, ss = clock.group(1), clock.group(2), clock.group(3) or '0'
        out += f' {int(hh):02d}:{int(mm):02d}:{int(ss):02d}'
    return out


def normalize_invoice_dates(df):
    """返回 (新 DataFrame, 被改写的行数)；只处理本次导入的 df，不碰库内存量。"""
    if '开票日期' not in df.columns:
        return df, 0
    out = df.copy()
    before = out['开票日期']
    after = before.map(normalize_invoice_datetime)
    changed = int((before.astype(str) != after.astype(str)).sum())
    out['开票日期'] = after
    return out, changed


def duplicate_signature(row):
    """『同日同明细』签名：日期部分 + 销方 + 购方 + 商品 + 数量 + 价税合计 + 发票号码。
    不含时分秒，用来识别时间戳不同、其余完全一致的重复发票。"""
    return (
        _first(row, DATE_COLS, _norm_date),
        _first(row, SELLER_COLS, _clean),
        _first(row, BUYER_COLS, _clean),
        _first(row, ITEM_COLS, _clean),
        _plain_number(row.get('数量')),
        _first(row, AMOUNT_COLS, lambda v: _money2(v, empty='')),
        _first(row, NUMBER_COLS, _clean_id),
    )


def _table_columns(conn, table):
    cur = conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,))
    if not cur.fetchone():
        return None
    cur.execute(f'PRAGMA table_info("{table}")')
    return {row[1] for row in cur.fetchall()}


def ensure_fingerprint_column(conn, table):
    """表存在时补 _fingerprint 列并建普通索引；已存在则忽略。表不存在返回 False。"""
    cols = _table_columns(conn, table)
    if cols is None:
        return False
    cur = conn.cursor()
    if FP_COLUMN not in cols:
        try:
            cur.execute(f'ALTER TABLE "{table}" ADD COLUMN "{FP_COLUMN}" TEXT')
        except Exception:
            pass
    try:
        cur.execute(f'CREATE INDEX IF NOT EXISTS idx_{table}_fingerprint ON "{table}"("{FP_COLUMN}")')
    except Exception:
        pass
    conn.commit()
    return True


def backfill_fingerprints(conn, table, batch_size=2000):
    """
    为 _fingerprint 为空的存量行生成指纹，只 UPDATE _fingerprint 一列，可重复执行。
    _source 为空的老数据按默认主体计算。返回本次回填行数。
    """
    with _backfill_lock:
        cols = _table_columns(conn, table)
        if cols is None or FP_COLUMN not in cols:
            return 0
        need = f'("{FP_COLUMN}" IS NULL OR "{FP_COLUMN}" = \'\')'
        cur = conn.cursor()
        cur.execute(f'SELECT COUNT(*) FROM "{table}" WHERE {need}')
        if not cur.fetchone()[0]:
            return 0

        read_cur = conn.cursor()
        read_cur.execute(f'SELECT rowid AS _rid, * FROM "{table}" WHERE {need} ORDER BY rowid')
        names = [d[0] for d in read_cur.description]
        updated = 0
        try:
            while True:
                rows = read_cur.fetchmany(batch_size)
                if not rows:
                    break
                updates = []
                for row in rows:
                    row_map = dict(zip(names, tuple(row)))
                    rid = row_map.pop('_rid')
                    src = _clean(row_map.get('_source')) or _default_source()
                    updates.append((calc_invoice_fp(row_map, src), rid))
                conn.executemany(f'UPDATE "{table}" SET "{FP_COLUMN}" = ? WHERE rowid = ?', updates)
                updated += len(updates)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return updated


def prepare_invoice_table(conn, table):
    """补列 + 建索引 + 回填存量指纹。返回回填行数。"""
    if not ensure_fingerprint_column(conn, table):
        return 0
    return backfill_fingerprints(conn, table)


def find_existing_fingerprints(conn, table, source, fingerprints):
    """只查当前主体、且在本批指纹里的已有指纹，分批 IN 查询。"""
    wanted = list({fp for fp in fingerprints if fp})
    cols = _table_columns(conn, table)
    if not wanted or cols is None or FP_COLUMN not in cols:
        return set()

    has_source = '_source' in cols
    found = set()
    cur = conn.cursor()
    for start in range(0, len(wanted), _IN_CHUNK):
        chunk = wanted[start:start + _IN_CHUNK]
        marks = ','.join('?' * len(chunk))
        if has_source:
            sql = (f'SELECT "{FP_COLUMN}" FROM "{table}" '
                   f'WHERE COALESCE(NULLIF("_source", \'\'), ?) = ? AND "{FP_COLUMN}" IN ({marks})')
            params = [_default_source(), source, *chunk]
        else:
            sql = f'SELECT "{FP_COLUMN}" FROM "{table}" WHERE "{FP_COLUMN}" IN ({marks})'
            params = chunk
        cur.execute(sql, params)
        found.update(r[0] for r in cur.fetchall())
    return found


def split_new_and_duplicate(conn, df, table, source):
    """
    两阶段去重，返回 (to_insert_df, db_duplicate_df, file_duplicate_df)：
      Phase 1 文件内：生成 _fingerprint，重复行进入 file_duplicate_df；
      Phase 2 库内：仅查当前主体已有指纹，命中的进入 db_duplicate_df；
      其余为 to_insert_df（带 _fingerprint 列，可直接 append 写库）。
    """
    prepare_invoice_table(conn, table)

    src = _clean(source) or _default_source()
    new_df = df.copy()
    new_df[FP_COLUMN] = fingerprints_for_dataframe(new_df, src)

    is_file_dup = new_df.duplicated(subset=[FP_COLUMN], keep='first')
    file_dup_df = new_df[is_file_dup].copy()
    df_valid = new_df[~is_file_dup]

    existing = find_existing_fingerprints(conn, table, src, df_valid[FP_COLUMN].tolist())
    is_db_dup = df_valid[FP_COLUMN].isin(existing)
    return df_valid[~is_db_dup].copy(), df_valid[is_db_dup].copy(), file_dup_df
