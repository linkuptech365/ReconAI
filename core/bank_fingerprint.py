"""
银行流水（bank_flow）导入去重：业务特征指纹模块

指纹 = md5(f"{_source}|{我方账号}|{交易时间}|{借贷方向_金额}|{交易后余额}|{对方户名}")

设计要点
1. 交易后余额是防撞核心：同一时间向同一人付两笔相同金额，交易完成后的余额也必然不同。
2. 新导入的行（来自 DataFrame）和历史库里的行（来自 sqlite 行）走同一套"取值 + 规范化"逻辑，
   金额 1,234.5 / 1234.50 / 1234.5000000001、日期 2026/1/5 与 2026-01-05 00:00:00 之类的格式差异不会造成误判。
3. _source 参与指纹，不同主体的流水互相隔离。
4. 回填只 UPDATE _fingerprint 一列，不改 rowid、不改任何其它列，已有的对账关联（按 rowid 关联）不受影响。
5. 旧版本回填过的指纹（sha1 + "-序号"，长度不是 32）会被识别为旧格式并按新算法重算，
   所以无论库里是空指纹、旧格式指纹还是新格式指纹，都能平滑兼容。
"""
import hashlib
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import pandas as pd

from core.currency_detect import entity_currency, fingerprint_currency_suffix

TABLE = 'bank_flow'
FP_COLUMN = '_fingerprint'
def _default_source():
    """空 _source 归属的默认主体代号（延迟读取，避免模块导入期访问数据库）。"""
    from core.app_config import get_default_entity_code
    return get_default_entity_code()
FP_LENGTH = 32  # md5 十六进制长度，用来区分旧格式指纹

# 同一语义字段取"第一个非空"的候选列（候选列名会先做全角括号 -> 半角括号归一）
ACCOUNT_COLS = ['账号', '客户账号', '本方账号', '账户']
TIME_COLS = ['交易时间', '交易日期', '记账日期']
DATE_ONLY_COLS = ['交易日期', '记账日期']
DEBIT_COLS = ['借方发生额(支取)', '借方发生额', '支出金额']
CREDIT_COLS = ['贷方发生额(收入)', '贷方发生额', '收入金额']
BALANCE_COLS = ['账户余额', '本次余额', '余额']
COUNTERPART_COLS = ['对方户名', '对方企业名称', '对方客户名称']
# 余额缺失时用来补充区分度的辅助列
TIEBREAK_COLS = ['对方账号', '摘要', '账户明细编号-交易流水号', '交易流水号', '企业流水号', '凭证号', '凭证号码']

_NULL_TEXT = {'', 'nan', 'none', 'nat', 'null'}
_TWO_PLACES = Decimal('0.01')

_DT_RE = re.compile(
    r'^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})'
    r'(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?)?$'
)
_TIME_ONLY_RE = re.compile(r'^(\d{1,2}):(\d{2})(?::(\d{2}))?$')


def _norm_col(name):
    return (str(name).strip().replace('\n', '')
            .replace('（', '(').replace('）', ')'))


def _clean_text(value):
    """去首尾空格、压缩内部空白、去掉末尾 ".0"，空值统一成空字符串。"""
    if value is None:
        return ''
    try:
        if pd.isna(value):
            return ''
    except (TypeError, ValueError):
        pass
    text = re.sub(r'\s+', ' ', str(value)).strip()
    if text.lower() in _NULL_TEXT:
        return ''
    if re.fullmatch(r'-?\d+\.0+', text):
        text = text.split('.')[0]
    return text


def _money2(value):
    """金额格式化为两位小数字符串；空值或 0 返回空字符串（用于判断借/贷哪一侧有发生额）。"""
    text = _clean_text(value).replace(',', '').replace('，', '')
    if not text:
        return ''
    try:
        number = Decimal(text).quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return text
    if number == 0:
        return ''
    return format(number, 'f')


def _balance2(value):
    """余额允许为 0，所以和发生额分开处理：只有真正为空才返回空字符串。"""
    text = _clean_text(value).replace(',', '').replace('，', '')
    if not text:
        return ''
    try:
        return format(Decimal(text).quantize(_TWO_PLACES, rounding=ROUND_HALF_UP), 'f')
    except (InvalidOperation, ValueError):
        return text


def _norm_time(value):
    text = _clean_text(value)
    match = _DT_RE.match(text)
    if not match:
        return text
    y, mo, d, hh, mi, ss = match.groups()
    out = f'{int(y):04d}-{int(mo):02d}-{int(d):02d}'
    if hh is not None:
        stamp = f'{int(hh):02d}:{mi}:{int(ss or 0):02d}'
        if stamp != '00:00:00':
            out += f' {stamp}'
    return out


def _first(row_map, candidates, cleaner=_clean_text):
    for cand in candidates:
        val = cleaner(row_map.get(cand))
        if val:
            return val
    return ''


def _normalize_row(row_map):
    """列名归一；归一后同名列并存时保留第一个非空值。"""
    normalized = {}
    for col, val in row_map.items():
        name = _norm_col(col)
        if name not in normalized or _clean_text(normalized[name]) == '':
            normalized[name] = val
    return normalized


def _transaction_time(row):
    stamp = _first(row, TIME_COLS, _norm_time)
    only_time = _TIME_ONLY_RE.match(stamp)
    if only_time:
        # 日期和时刻分在两列的导出格式：把日期补到时刻前面
        day = _first(row, DATE_ONLY_COLS, _norm_time)
        if day:
            hh, mi, ss = only_time.groups()
            stamp = f'{day[:10]} {int(hh):02d}:{mi}:{int(ss or 0):02d}'
    return stamp


def _direction_amount(row):
    debit = _first(row, DEBIT_COLS, _money2)
    credit = _first(row, CREDIT_COLS, _money2)
    parts = []
    if debit:
        parts.append(f'OUT_{debit}')
    if credit:
        parts.append(f'IN_{credit}')
    return '/'.join(parts) if parts else 'NONE_0.00'


def build_fingerprint(row_map, source=None):
    """row_map: {列名: 值}。返回 32 位 md5 指纹。"""
    row = _normalize_row(row_map)

    src = _clean_text(source if source is not None else row.get('_source')) or _default_source()
    our_account = _first(row, ACCOUNT_COLS)
    trans_time = _transaction_time(row)
    direction_amount = _direction_amount(row)
    balance = _first(row, BALANCE_COLS, _balance2)
    counterpart = _first(row, COUNTERPART_COLS)

    raw_key = f'{src}|{our_account}|{trans_time}|{direction_amount}|{balance}|{counterpart}'

    if not balance:
        # 没有余额就失去了防撞要素：补充流水号/摘要/对方账号等，避免真实的两笔被当成同一笔
        extras = [_first(row, [c]) for c in TIEBREAK_COLS]
        raw_key += '|' + '|'.join(extras)

    if not trans_time and direction_amount == 'NONE_0.00' and not balance:
        # 核心字段几乎全缺：退化为所有业务列，避免大量空行被误认为同一条
        for col in sorted(row):
            if col.startswith('_') or col in ('rowid', 'id', 'created_at', 'updated_at'):
                continue
            val = _clean_text(row[col])
            if val:
                raw_key += f'|{col}={val}'

    # 无余额格式（汇丰《交易总览》）的组内序号：首笔为 0 不参与指纹，第 2、3 笔起追加，
    # 既保证存量/首笔指纹稳定，又能区分同日同额同明细的合法多笔流水
    row_seq = _first(row, ['_row_seq'])
    if row_seq.isdigit() and int(row_seq) > 0:
        raw_key += f'|SEQ={int(row_seq)}'

    # 币种与主体结算货币一致时不追加，存量记录的指纹保持不变
    raw_key += fingerprint_currency_suffix(row.get('currency'), src)

    return hashlib.md5(raw_key.encode('utf-8')).hexdigest()


def fingerprints_for_dataframe(df):
    """为导入文件的每一行计算指纹，返回与 df 等长的 list。"""
    columns = list(df.columns)
    return [build_fingerprint(dict(zip(columns, values)))
            for values in df.itertuples(index=False, name=None)]


def ensure_fingerprint_column(conn):
    """bank_flow 存在时补 _fingerprint 列并建普通索引；已存在则忽略。表不存在时什么都不做。"""
    cur = conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (TABLE,))
    if not cur.fetchone():
        return False
    cur.execute(f'PRAGMA table_info("{TABLE}")')
    cols = {row[1] for row in cur.fetchall()}
    if FP_COLUMN not in cols:
        try:
            cur.execute(f'ALTER TABLE "{TABLE}" ADD COLUMN "{FP_COLUMN}" TEXT')
        except Exception:
            pass
    try:
        cur.execute(f'CREATE INDEX IF NOT EXISTS idx_bank_flow_fingerprint ON "{TABLE}"("{FP_COLUMN}")')
    except Exception:
        pass
    conn.commit()
    return True


def backfill_fingerprints(conn, batch_size=2000):
    """
    为需要指纹的存量行生成指纹：_fingerprint 为空，或还是旧格式（长度不是 32）。
    只 UPDATE _fingerprint 一列，可重复执行，返回本次回填的行数。
    """
    need = f'("{FP_COLUMN}" IS NULL OR "{FP_COLUMN}" = \'\' OR length("{FP_COLUMN}") != {FP_LENGTH})'
    cur = conn.cursor()
    cur.execute(f'SELECT COUNT(*) FROM "{TABLE}" WHERE {need}')
    if not cur.fetchone()[0]:
        return 0

    read_cur = conn.cursor()
    read_cur.execute(f'SELECT rowid AS _rid, * FROM "{TABLE}" WHERE {need} ORDER BY rowid')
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
                updates.append((build_fingerprint(row_map), rid))
            conn.executemany(f'UPDATE "{TABLE}" SET "{FP_COLUMN}" = ? WHERE rowid = ?', updates)
            updated += len(updates)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return updated


def prepare_bank_flow(conn):
    """补列 + 回填存量指纹。返回回填的行数。"""
    if not ensure_fingerprint_column(conn):
        return 0
    return backfill_fingerprints(conn)


def load_existing_fingerprints(conn, source):
    """库内某个来源已有的指纹集合（_source 为空的存量行按默认主体算）。"""
    cur = conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (TABLE,))
    if not cur.fetchone():
        return set()
    cur.execute(f'PRAGMA table_info("{TABLE}")')
    cols = {row[1] for row in cur.fetchall()}
    if '_source' in cols:
        cur.execute(
            f'SELECT "{FP_COLUMN}" FROM "{TABLE}" '
            f'WHERE COALESCE(NULLIF("_source", \'\'), ?) = ? AND "{FP_COLUMN}" IS NOT NULL',
            (_default_source(), source),
        )
    else:
        cur.execute(f'SELECT "{FP_COLUMN}" FROM "{TABLE}" WHERE "{FP_COLUMN}" IS NOT NULL')
    return {r[0] for r in cur.fetchall()}


def build_loose_key(row_map, source=None):
    """
    不含余额的业务键：主体|账号|日期|方向金额|对方户名|币种。
    用来在「带余额的旧版汇丰 CSV」与「无余额的汇丰《交易总览》」之间做跨格式查重，
    两种格式解析出的这些字段口径一致，但指纹因余额而不同。
    """
    row = _normalize_row(row_map)
    src = _clean_text(source if source is not None else row.get('_source')) or _default_source()
    currency = (_clean_text(row.get('currency')) or entity_currency(src)).upper()
    return '|'.join([
        src,
        _first(row, ACCOUNT_COLS),
        _transaction_time(row)[:10],
        _direction_amount(row),
        _first(row, COUNTERPART_COLS),
        currency,
    ])


def loose_duplicate_mask(conn, df, balanceless_db_only=False):
    """
    跨格式查重：按「不含余额的业务键」做多重集合匹配，返回与 df 等长的 bool 列表。
    文件里同一业务键的第 k 笔（按文件顺序）在库内已有 >= k+1 笔时判为库内重复，
    所以同日多笔相同流水只会按「库内已有几笔就跳过几笔」处理，不会误吞新增的那一笔。
    balanceless_db_only=True：只和库内无余额的行比对（旧版 CSV 导入时，只需避开总览表已入库的行）。
    """
    mask = [False] * len(df)
    if df.empty:
        return mask
    cur = conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (TABLE,))
    if not cur.fetchone():
        return mask
    cur.execute(f'PRAGMA table_info("{TABLE}")')
    cols = {row[1] for row in cur.fetchall()}
    if '交易时间' not in cols:
        return mask

    columns = list(df.columns)
    source = _clean_text(df['_source'].iloc[0]) if '_source' in columns else _default_source()
    source = source or _default_source()
    file_keys = [build_loose_key(dict(zip(columns, values)), source)
                 for values in df.itertuples(index=False, name=None)]
    days = sorted(k.split('|')[2] for k in file_keys if k.split('|')[2])
    if not days:
        return mask

    sql = f'SELECT * FROM "{TABLE}" WHERE substr("交易时间", 1, 10) BETWEEN ? AND ?'
    params = [days[0], days[-1]]
    if '_source' in cols:
        sql += ' AND COALESCE(NULLIF("_source", \'\'), ?) = ?'
        params += [_default_source(), source]
    cur.execute(sql, params)
    names = [d[0] for d in cur.description]

    db_counts = {}
    for values in cur.fetchall():
        row_map = dict(zip(names, tuple(values)))
        if balanceless_db_only and _first(_normalize_row(row_map), BALANCE_COLS, _balance2):
            continue
        key = build_loose_key(row_map, source)
        db_counts[key] = db_counts.get(key, 0) + 1

    used = {}
    for i, key in enumerate(file_keys):
        seen = used.get(key, 0)
        used[key] = seen + 1
        mask[i] = seen < db_counts.get(key, 0)
    return mask


def split_new_and_duplicate(conn, df, loose_mode=None):
    """
    幂等入库的过滤流水线。返回 (to_insert_df, db_duplicate_df, file_duplicate_df)：
      0. 跨格式查重（仅汇丰）：loose_mode='all' 与库内全部行比对（总览表导入）；
         'balanceless' 只与库内无余额行比对（旧版 CSV 导入）；命中的计入 db_duplicate_df；
      1. 文件自查：生成 _fingerprint 后 drop_duplicates，文件自带的重复行进入 file_duplicate_df；
      2. 库内比对：按来源取出库内已有指纹集合，命中的进入 db_duplicate_df；
      3. 其余为 to_insert_df（带 _fingerprint 列，可直接 append 写库）。
    """
    prepare_bank_flow(conn)

    new_df = df.copy()
    new_df[FP_COLUMN] = fingerprints_for_dataframe(new_df)

    if loose_mode:
        loose_mask = pd.Series(
            loose_duplicate_mask(conn, new_df, balanceless_db_only=(loose_mode == 'balanceless')),
            index=new_df.index,
        )
    else:
        loose_mask = pd.Series(False, index=new_df.index)
    loose_dup_df = new_df[loose_mask].copy()
    new_df = new_df[~loose_mask]

    file_dup_mask = new_df.duplicated(subset=[FP_COLUMN], keep='first')
    file_dup_df = new_df[file_dup_mask].copy()
    new_df = new_df.drop_duplicates(subset=[FP_COLUMN], keep='first')

    if '_source' in new_df.columns:
        sources = {_clean_text(s) or _default_source() for s in new_df['_source']}
    else:
        sources = {_default_source()}
    existing_fps = set()
    for src in sources:
        existing_fps |= load_existing_fingerprints(conn, src)

    is_dup = new_df[FP_COLUMN].isin(existing_fps)
    db_dup_df = pd.concat([loose_dup_df, new_df[is_dup]]) if len(loose_dup_df) else new_df[is_dup].copy()
    return new_df[~is_dup].copy(), db_dup_df, file_dup_df
