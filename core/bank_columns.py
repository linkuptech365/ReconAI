"""
银行流水借/贷方发生额列名识别（不依赖 pandas，导入、卡片池、历史修复共用）。

不同网银导出的表头写法很多：
    借方发生额(支取) / 借方发生额（支取） / 借方发生额/元(支取) / 借方发生额/元(支出) / 借方发生额(元)
    贷方发生额(收入) / 贷方发生额/元(收入) / 支出金额 / 收入金额 ...
统一做法：先归一化（全角括号转半角、去空白、去掉 "/元"、"(元)" 这类单位），再按关键字分类，
所以以后再出现新的单位写法也不用逐个枚举。
"""
import re

CANONICAL_DEBIT = '借方发生额(支取)'
CANONICAL_CREDIT = '贷方发生额(收入)'

# 同一侧有多列时的优先顺序（越靠前越优先），不在列表里的变体排在后面
_DEBIT_PRIORITY = [
    '借方发生额(支出)', '借方发生额(支取)', '借方发生额', '支出金额',
]
_CREDIT_PRIORITY = [
    '贷方发生额(收入)', '贷方发生额', '收入金额',
]

_NULL_TEXT = {'', 'nan', 'none', 'nat', 'null'}
_UNIT_RE = re.compile(r'/元|\(元\)|\(人民币\)|/人民币|单位[:：]?元')
_MONEY_NOISE_RE = re.compile(r'[¥￥$,，\s]')


def canonical_header(name):
    """列名归一：全角括号转半角、去空白与换行、去掉金额单位。"""
    text = (str(name).replace('（', '(').replace('）', ')')
            .replace('\n', '').replace('\r', ''))
    text = re.sub(r'\s+', '', text)
    return _UNIT_RE.sub('', text)


def classify_header(name):
    """返回 'debit'（支出侧）/ 'credit'（收入侧）/ None。余额类列一律不算。"""
    text = canonical_header(name)
    if not text or '余额' in text or text.startswith('_'):
        return None
    if text in ('借方', '支出', '支出金额') or ('借方' in text and ('发生额' in text or '金额' in text)):
        return 'debit'
    if text in ('贷方', '收入', '收入金额') or ('贷方' in text and ('发生额' in text or '金额' in text)):
        return 'credit'
    return None


def parse_amount(value):
    """把 5880、'5,880.00'、'¥5880.0'、'(28000)' 之类转成 float；空值与无法解析返回 0.0。"""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return 0.0 if value != value else float(value)
    text = _MONEY_NOISE_RE.sub('', str(value))
    if text.lower() in _NULL_TEXT:
        return 0.0
    negative = text.startswith('(') and text.endswith(')')
    text = text.strip('()')
    try:
        number = float(text)
    except ValueError:
        return 0.0
    return -number if negative else number


def _ordered(columns, side):
    priority = _DEBIT_PRIORITY if side == 'debit' else _CREDIT_PRIORITY
    found = [(i, c) for i, c in enumerate(columns) if classify_header(c) == side]

    def rank(item):
        index, col = item
        key = canonical_header(col)
        return (priority.index(key) if key in priority else len(priority), index)

    return [c for _, c in sorted(found, key=rank)]


def resolve_bank_amount(row_map):
    """
    由整行数据判定方向与金额。返回 (方向, 金额)：方向为 '支出' / '收入' / None（两侧都没有正数）。
    每一侧按优先顺序取第一个大于 0 的列；支出侧优先，与历史行为保持一致。
    """
    columns = list(row_map.keys())
    for side, label in (('debit', '支出'), ('credit', '收入')):
        for col in _ordered(columns, side):
            amount = parse_amount(row_map.get(col))
            if amount > 0:
                return label, amount
    return None, 0.0


def canonical_rename_map(columns):
    """
    导入时的标准列映射：把借/贷方发生额的各种变体改名为标准列名。
    标准列已存在则该侧不动，避免产生重名列；每一侧只改名优先级最高的一列。
    """
    existing = set(columns)
    mapping = {}
    for side, target in (('debit', CANONICAL_DEBIT), ('credit', CANONICAL_CREDIT)):
        if target in existing:
            continue
        candidates = _ordered(list(columns), side)
        if candidates:
            mapping[candidates[0]] = target
    return mapping


def clean_text(value):
    """'nan' / 'None' / 空白统一成空字符串，其余原样去首尾空格。"""
    if value is None:
        return ''
    text = str(value).strip()
    return '' if text.lower() in _NULL_TEXT else text


def format_amount(amount):
    return f'{amount:.2f}'


def repair_bank_flow_directions(conn):
    """
    修复历史坏数据：带 "/元" 等单位表头导入的流水，_direction 被写成 '未定义'、_amount 为 0，
    标准借/贷方列也是空的。这里按实际发生额列回填 _direction、_amount 与标准借/贷方列，
    并清空这些行的 _fingerprint，让下次导入时按正确金额重算。
    可重复执行；没有需要修复的行时只做一次轻量查询。返回修复的行数。
    """
    cur = conn.cursor()
    cur.execute('PRAGMA table_info("bank_flow")')
    columns = [row[1] for row in cur.fetchall()]
    if '_direction' not in columns:
        return 0
    side_columns = [c for c in columns if classify_header(c)]
    if not side_columns:
        return 0

    conditions = ['"_direction" IS NULL', 'TRIM("_direction") IN (\'\', \'未定义\')']
    if '_amount' in columns:
        conditions += ['"_amount" IS NULL', 'TRIM(CAST("_amount" AS TEXT)) IN (\'\', \'0\', \'0.0\', \'0.00\')']
    select_cols = ', '.join(f'"{c}"' for c in ['_direction'] + (['_amount'] if '_amount' in columns else []) + side_columns)
    cur.execute(f'SELECT rowid, {select_cols} FROM "bank_flow" WHERE ' + ' OR '.join(conditions))
    names = [d[0] for d in cur.description][1:]

    updates = []
    for row in cur.fetchall():
        record = dict(zip(names, row[1:]))
        direction, amount = resolve_bank_amount(record)
        if direction is None:
            continue
        updates.append((row[0], direction, amount))
    if not updates:
        return 0

    for rowid, direction, amount in updates:
        sets, params = ['"_direction" = ?'], [direction]
        if '_amount' in columns:
            sets.append('"_amount" = ?')
            params.append(amount)
        target = CANONICAL_DEBIT if direction == '支出' else CANONICAL_CREDIT
        if target in columns:
            sets.append(f'"{target}" = ?')
            params.append(format_amount(amount))
        if '_fingerprint' in columns:
            sets.append('"_fingerprint" = NULL')
        cur.execute(f'UPDATE "bank_flow" SET {", ".join(sets)} WHERE rowid = ?', params + [rowid])
    conn.commit()
    return len(updates)
