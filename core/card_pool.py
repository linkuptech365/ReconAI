"""
卡片池查询模块：为 /api/get_pending_cards 与 /api/get_all_project_cards 提供
精简、已在 SQL 层完成过滤的数据。

设计要点
1. 字段精确投影：只取前端卡片展示、金额计算、详情弹窗实际读取的列，不再 SELECT *。
2. 已吸附卡片在 SQL 的 WHERE 中直接排除，不再先全量查出再由 Python 过滤。
3. 提供幂等的复合索引创建函数，缺表或缺列时安全跳过。
4. 全程使用原生游标，不经过 pandas，避免 DataFrame 构造与 NaN 转换开销。
"""
import json
import re
import threading
import time

from core.bank_columns import (
    CANONICAL_CREDIT, CANONICAL_DEBIT, classify_header, clean_text, format_amount,
    parse_amount, repair_bank_flow_directions, resolve_bank_amount,
)

# 前端 project_canvas.html 读取过的全部卡片字段（金额两种括号写法都保留，库里两种都出现过）
_BANK_COLUMNS = [
    '_source', '_direction', '_amount', 'currency',
    '交易时间', '交易日期', '记账日期',
    '借方发生额(支取)', '借方发生额（支取）', '借方发生额',
    '贷方发生额(收入)', '贷方发生额（收入）', '贷方发生额',
    '对方户名', '对方账户', '摘要', '备注',
]
_INVOICE_COLUMNS = [
    '_source', 'currency',
    '数电发票号码', '发票号码', '发票代码',
    '销方名称', '购买方名称', '购方名称', '销售方名称', '销售方',
    '开票日期',
    '货物或应税劳务名称', '产品名称', '规格型号', '数量', '单价',
    '金额', '税率', '税额', '价税合计',
]
_CASH_COLUMNS = [
    '_source', 'entry_date', 'direction', 'amount', 'currency', 'counterparty', 'remark', 'entered_by', 'created_at',
]

POOL_COLUMNS = {
    'bank_flow': _BANK_COLUMNS,
    'in_invoice': _INVOICE_COLUMNS,
    'out_invoice': _INVOICE_COLUMNS,
    'cash_flow': _CASH_COLUMNS,
}

_SORT_DATE_COLUMNS = {
    'bank_flow': ['交易时间', '记账日期'],
    'in_invoice': ['开票日期'],
    'out_invoice': ['开票日期'],
    'cash_flow': ['entry_date'],
}

# (索引名, 表名, [(列名, 排序后缀)])
PERF_INDEXES = [
    ('idx_bank_flow_perf', 'bank_flow', [('_source', ''), ('交易时间', ' DESC')]),
    ('idx_in_inv_perf', 'in_invoice', [('_source', ''), ('开票日期', ' DESC')]),
    ('idx_out_inv_perf', 'out_invoice', [('_source', ''), ('开票日期', ' DESC')]),
]

_DIGITS = re.compile(r'[0-9]{1,18}')
_index_lock = threading.Lock()
_indexes_ready = set()


def _quote(name):
    return '"' + str(name).replace('"', '""') + '"'


def _table_columns(cursor, table):
    return [row[1] for row in cursor.execute(f'PRAGMA table_info({_quote(table)})').fetchall()]


def recent_first_sql(table_name, cols):
    """按业务时间倒序（最新在前）。去掉日期分隔符后做字符串比较，
    兼容 20250112 与 2025-01-12 两种写法；同一时间再按 rowid 倒序保证顺序稳定。"""
    present = [c for c in _SORT_DATE_COLUMNS.get(table_name, []) if c in cols]
    if not present:
        return ' ORDER BY rowid DESC'
    expr = 'COALESCE(' + ', '.join(f"NULLIF({_quote(c)}, '')" for c in present) + ", '')"
    for ch in ('-', '/', ':', ' ', 'T'):
        expr = f"REPLACE({expr}, '{ch}', '')"
    return f' ORDER BY {expr} DESC, rowid DESC'


def ensure_perf_indexes(conn):
    """幂等创建复合索引。表或列尚不存在（还没导入过数据）时跳过，下次调用再补。"""
    with _index_lock:
        pending = [item for item in PERF_INDEXES if item[0] not in _indexes_ready]
        if not pending:
            return
        cursor = conn.cursor()
        for index_name, table, parts in pending:
            try:
                existing = set(_table_columns(cursor, table))
                if not existing or any(col not in existing for col, _ in parts):
                    continue
                column_sql = ', '.join(f'{_quote(col)}{suffix}' for col, suffix in parts)
                cursor.execute(
                    f'CREATE INDEX IF NOT EXISTS {index_name} ON {_quote(table)} ({column_sql})'
                )
                _indexes_ready.add(index_name)
            except Exception as e:
                print(f"[卡片池索引] {index_name} 创建跳过: {e}")


def bank_row_hook(expected_direction):
    """银行流水行的兜底处理，返回供 fetch_rows 使用的 row_hook。

    1. _direction 为 '未定义'/空，或 _amount 为 0/空时，按实际借/贷方发生额列重新判定方向与金额
       （兼容 借方发生额/元(支取)、贷方发生额/元(收入) 等带单位的表头）。
    2. 重新判定后方向与目标池不符的行丢弃。
    3. 标准借/贷方列为空时用判定出的金额补上，前端按标准列读金额才不会显示 0。
    4. 'nan'/'None' 的对方户名等文本清成空；户名与对方账户都为空时回退到摘要（如「手续费」）。
    """
    standard_col = CANONICAL_DEBIT if expected_direction == '支出' else CANONICAL_CREDIT

    def hook(record):
        direction = clean_text(record.get('_direction'))
        amount = parse_amount(record.get('_amount'))
        if direction not in ('支出', '收入') or amount <= 0:
            resolved_direction, resolved_amount = resolve_bank_amount(record)
            if resolved_direction is not None:
                direction, amount = resolved_direction, resolved_amount
                record['_direction'] = direction
                record['_amount'] = amount
        if direction != expected_direction:
            return None

        if amount > 0 and parse_amount(record.get(standard_col)) <= 0:
            record[standard_col] = format_amount(amount)

        for key in ('对方户名', '对方账户', '摘要', '备注'):
            if key in record:
                record[key] = clean_text(record[key])
        if '对方户名' in record and not record['对方户名'] and not record.get('对方账户'):
            record['对方户名'] = record.get('摘要', '')
        return record

    return hook


def fetch_rows(conn, table, columns, where=None, exclude_ids=(), include_blank=False, row_hook=None):
    """查询一张表并返回字典列表。

    columns: 需要投影的列名列表（不存在的列自动忽略），或 '*' 表示全部列（仅用于小表）。
    where: (列名, 值)，列不存在时不加过滤，与旧逻辑中"没有 _direction 列则返回全部"一致。
    exclude_ids: 已被项目卡槽吸附的卡片 id，在 SQL 的 WHERE 中直接排除。
    include_blank: where 列为空/'未定义' 的行也一并取出，交给 row_hook 重新判定。
    row_hook: 对每条记录做后处理，返回 None 表示丢弃该行。
    """
    cursor = conn.cursor()
    all_columns = _table_columns(cursor, table)
    if not all_columns:
        return []
    column_set = set(all_columns)

    if 'id' in column_set:
        id_select, id_expr = '"id"', '"id"'
    else:
        id_select, id_expr = 'rowid AS "id"', 'rowid'

    if columns == '*':
        picked = [c for c in all_columns if c != 'id']
    else:
        picked = [c for c in columns if c in column_set and c != 'id']
        if table == 'bank_flow':
            # 带单位的借/贷方发生额变体列也要取出，供 row_hook 兜底判定
            picked += [c for c in all_columns if c not in picked and c != 'id' and classify_header(c)]
    select_sql = ', '.join([id_select] + [_quote(c) for c in picked])

    conditions, params = [], []
    if where and where[0] in column_set:
        if include_blank:
            col = _quote(where[0])
            conditions.append(f"({col} = ? OR {col} IS NULL OR TRIM({col}) IN ('', '未定义'))")
        else:
            conditions.append(f'{_quote(where[0])} = ?')
        params.append(where[1])

    exclude_text = {str(i) for i in exclude_ids}
    numeric_ids = sorted({int(i) for i in exclude_text if _DIGITS.fullmatch(i)})
    other_ids = {i for i in exclude_text if not _DIGITS.fullmatch(i)}
    if numeric_ids:
        id_list = ','.join(str(i) for i in numeric_ids)
        conditions.append(f'({id_expr} IS NULL OR {id_expr} NOT IN ({id_list}))')

    sql = f'SELECT {select_sql} FROM {_quote(table)}'
    if conditions:
        sql += ' WHERE ' + ' AND '.join(conditions)
    sql += recent_first_sql(table, column_set)

    cursor.execute(sql, params)
    names = [d[0] for d in cursor.description]
    rows, seen = [], set()
    for raw in cursor.fetchall():
        record = dict(zip(names, raw))
        record_id = record.get('id')
        if record_id in seen:
            continue
        seen.add(record_id)
        if other_ids and str(record_id) in other_ids:
            continue
        if row_hook is not None:
            record = row_hook(record)
            if record is None:
                continue
        rows.append(record)
    return rows


_repair_lock = threading.Lock()
_repair_done = False


def ensure_bank_flow_repaired(conn):
    """每个进程只修复一次历史上方向/金额没写对的银行流水，失败只打印不影响卡片池。"""
    global _repair_done
    if _repair_done:
        return
    with _repair_lock:
        if _repair_done:
            return
        try:
            fixed = repair_bank_flow_directions(conn)
            if fixed:
                print(f"[卡片池] 已修复 {fixed} 条方向/金额未识别的银行流水")
        except Exception as e:
            print(f"[卡片池] 银行流水方向修复跳过: {e}")
        _repair_done = True


def get_attached_card_ids(cursor):
    """扫描 project_master，返回按槽位类型分组的已吸附卡片集合，元素为 (表名, 卡片id)。

    必须带表名：现金记录 cash_flow 与银行流水 bank_flow 共用 bank_pay/bank_receive 槽位，
    槽值形如 "bank_flow:12,cash_flow:12"，只比较裸 id 会互相误判为已吸附。
    """
    attached = {'bank_pay': set(), 'in_invoice': set(), 'out_invoice': set(), 'bank_receive': set()}

    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='project_master'")
    if not cursor.fetchone():
        return attached

    cursor.execute(
        'SELECT slot_bank_pay, slot_in_invoice, slot_out_invoice, slot_bank_receive, '
        'slot_custom_1, slot_custom_2, slot_custom_3, slot_custom_4, slot_config FROM project_master'
    )
    for row in cursor.fetchall():
        mappings = [
            (row[0], 'bank_pay'),
            (row[1], 'in_invoice'),
            (row[2], 'out_invoice'),
            (row[3], 'bank_receive'),
        ]
        if row[8]:
            try:
                config = json.loads(row[8])
                mappings.extend([
                    (row[4], config.get('slot1', 'bank_pay')),
                    (row[5], config.get('slot2', 'in_invoice')),
                    (row[6], config.get('slot3', 'out_invoice')),
                    (row[7], config.get('slot4', 'bank_receive')),
                ])
            except (ValueError, AttributeError):
                pass

        for slot_value, slot_type in mappings:
            if slot_type not in attached or not slot_value or ':' not in slot_value:
                continue
            for part in slot_value.split(','):
                part = part.strip()
                if ':' in part:
                    own_table, card_id = part.split(':', 1)
                    attached[slot_type].add((own_table.strip(), card_id.strip()))
    return attached


def _ids_for(attached, slot, table):
    return [card_id for (own_table, card_id) in attached[slot] if own_table == table]


_DUP_COLUMNS = [
    '开票日期', '销方名称', '销售方名称', '销售方', '购买方名称', '购方名称',
    '货物或应税劳务名称', '商品名称', '数量', '价税合计', '金额', '数电发票号码', '发票号码',
]


def _attached_project_names(cursor, table):
    """{记录id(str): [项目名称, ...]}：某张发票表里已入槽的记录分别挂在哪些项目下。"""
    cursor.execute('PRAGMA table_info(project_master)')
    slot_cols = [r[1] for r in cursor.fetchall()
                 if str(r[1]).startswith('slot_') and r[1] != 'slot_config']
    if not slot_cols:
        return {}
    select_cols = ', '.join(f'"{c}"' for c in slot_cols)
    cursor.execute(f'SELECT project_name, {select_cols} FROM project_master')
    names = {}
    for row in cursor.fetchall():
        project_name = row[0]
        for value in row[1:]:
            if not value:
                continue
            for part in str(value).split(','):
                own_table, _, card_id = part.strip().partition(':')
                if own_table.strip() != table or not card_id.strip():
                    continue
                bucket = names.setdefault(card_id.strip(), [])
                if project_name not in bucket:
                    bucket.append(project_name)
    return names


def annotate_suspected_duplicates(conn, results, attached):
    """给待分配池里的发票卡打 _dup_suspect 标记（只读判断，不改库）。

    条件：同一『日期部分+销方+购方+商品+数量+价税合计(+发票号码)』下已有已入槽记录，
    且池里这一组的剩余张数不超过已入槽张数，即剩余的每一张都能和一张已入槽的一一对上，
    更像是重复导入的副本而不是还没分完的同票多行。纯提示，失败不影响卡片池。
    """
    from core.invoice_fingerprint import duplicate_signature

    for table in ('in_invoice', 'out_invoice'):
        pending = results.get(table) or []
        attached_ids = {str(i) for i in _ids_for(attached, table, table)}
        if not pending or not attached_ids:
            continue
        try:
            signatures = {
                str(row['id']): duplicate_signature(row)
                for row in fetch_rows(conn, table, _DUP_COLUMNS)
            }
        except Exception as e:
            print(f"[卡片池] {table} 疑似重复判断跳过: {e}")
            continue

        attached_count = {}
        for rid in attached_ids:
            sig = signatures.get(rid)
            if sig:
                attached_count[sig] = attached_count.get(sig, 0) + 1
        pending_count = {}
        for card in pending:
            sig = signatures.get(str(card['id']))
            if sig:
                pending_count[sig] = pending_count.get(sig, 0) + 1

        project_names = None
        for card in pending:
            sig = signatures.get(str(card['id']))
            if not sig or not sig[0] or not sig[5]:
                continue
            have = attached_count.get(sig, 0)
            if have and pending_count[sig] <= have:
                card['_dup_suspect'] = {'attached': have, 'pending': pending_count[sig]}
                if project_names is None:
                    project_names = _attached_project_names(conn.cursor(), table)
                names = []
                for rid in attached_ids:
                    if signatures.get(rid) == sig:
                        for name in project_names.get(rid, []):
                            if name not in names:
                                names.append(name)
                card['dup_matched_projects'] = names


def build_pending_cards(conn):
    """待分配卡片池：已吸附的卡片在 SQL 层排除，返回结果含 _attached_split_ids。"""
    started = time.perf_counter()
    cursor = conn.cursor()
    ensure_perf_indexes(conn)
    ensure_bank_flow_repaired(conn)
    attached = get_attached_card_ids(cursor)

    results = {
        'bank_pay': [], 'in_invoice': [], 'out_invoice': [],
        'bank_receive': [], 'cash_pay': [], 'cash_receive': [],
    }
    # (结果键, 表, 过滤条件, 与哪个槽位对照已吸附集合)
    jobs = [
        ('bank_pay', 'bank_flow', ('_direction', '支出'), 'bank_pay'),
        ('in_invoice', 'in_invoice', None, 'in_invoice'),
        ('out_invoice', 'out_invoice', None, 'out_invoice'),
        ('bank_receive', 'bank_flow', ('_direction', '收入'), 'bank_receive'),
        # 现金记录与银行流水共用槽位，因此对照 bank_pay / bank_receive 集合里 cash_flow 的部分
        ('cash_pay', 'cash_flow', ('direction', '支出'), 'bank_pay'),
        ('cash_receive', 'cash_flow', ('direction', '收入'), 'bank_receive'),
    ]
    for key, table, where, slot in jobs:
        is_bank = table == 'bank_flow'
        try:
            results[key] = fetch_rows(
                conn, table, POOL_COLUMNS[table], where, _ids_for(attached, slot, table),
                include_blank=is_bank,
                row_hook=bank_row_hook(where[1]) if is_bank else None,
            )
        except Exception as e:
            print(f"[卡片池] {key} 查询失败: {e}")

    # AI 对账里用户确认「归档/忽略」的银行流水（退汇冲正、手续费等）不再出现在待分配池
    try:
        cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='card_ignored'")
        if cursor.fetchone():
            cursor.execute("SELECT card_id FROM card_ignored WHERE source_table = 'bank_flow'")
            ignored_ids = {str(r[0]) for r in cursor.fetchall()}
            if ignored_ids:
                for key in ('bank_pay', 'bank_receive'):
                    results[key] = [c for c in results[key] if str(c.get('id')) not in ignored_ids]
    except Exception as e:
        print(f"[卡片池] 归档过滤失败，已忽略: {e}")

    try:
        annotate_suspected_duplicates(conn, results, attached)
    except Exception as e:
        print(f"[卡片池] 疑似重复标注失败，已忽略: {e}")

    # 拆分子卡片（id 形如 "原始ID_split_序号"）不是库里的真实记录，由前端按拆分记录动态生成。
    # 它们是否已入槽必须以全局的 project_master 为准，不能让前端靠本地（可能被角色过滤的）
    # 项目列表自行推断，所以随卡片池一并返回。
    results['_attached_split_ids'] = {
        slot: sorted({
            card_id for (own_table, card_id) in attached[slot]
            if own_table == 'bank_flow' and '_split_' in card_id
        })
        for slot in ('bank_pay', 'bank_receive')
    }
    print(
        f"[卡片池] get_pending_cards 用时 {(time.perf_counter() - started) * 1000:.0f}ms "
        f"bank_pay={len(results['bank_pay'])} in={len(results['in_invoice'])} "
        f"out={len(results['out_invoice'])} bank_receive={len(results['bank_receive'])}"
    )
    return results


def build_all_cards(conn):
    """槽位渲染用的全量卡片（包含已吸附的），同样只返回投影后的字段。"""
    started = time.perf_counter()
    ensure_perf_indexes(conn)
    ensure_bank_flow_repaired(conn)
    results = {
        'bank_pay': [], 'in_invoice': [], 'out_invoice': [], 'bank_receive': [],
        'cash_pay': [], 'cash_receive': [], 'project_context': [],
    }
    jobs = [
        ('bank_pay', 'bank_flow', POOL_COLUMNS['bank_flow'], ('_direction', '支出')),
        ('bank_receive', 'bank_flow', POOL_COLUMNS['bank_flow'], ('_direction', '收入')),
        ('in_invoice', 'in_invoice', POOL_COLUMNS['in_invoice'], None),
        ('out_invoice', 'out_invoice', POOL_COLUMNS['out_invoice'], None),
        ('cash_pay', 'cash_flow', POOL_COLUMNS['cash_flow'], ('direction', '支出')),
        ('cash_receive', 'cash_flow', POOL_COLUMNS['cash_flow'], ('direction', '收入')),
        # 项目上下文字段多且前端按名称读取多个合同/税务字段，表很小，保持全列
        ('project_context', 'project_context', '*', None),
    ]
    for key, table, columns, where in jobs:
        is_bank = table == 'bank_flow'
        try:
            results[key] = fetch_rows(
                conn, table, columns, where,
                include_blank=is_bank,
                row_hook=bank_row_hook(where[1]) if is_bank else None,
            )
        except Exception as e:
            print(f"[卡片池] {key} 查询失败: {e}")
    print(f"[卡片池] get_all_project_cards 用时 {(time.perf_counter() - started) * 1000:.0f}ms")
    return results
