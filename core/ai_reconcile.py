"""
AI 智能对账建议引擎（严格只读）。

安全约束（本模块的全部代码路径都必须满足）：
  1. 数据库只通过只读 URI 打开（file:...?mode=ro + PRAGMA query_only），底层即无法写入；
  2. 只分析卡片池里「尚未入槽」的流水/发票/现金卡片，已入槽记录与项目基础信息只作为特征读取，不产生任何修改建议；
  3. 本模块只产出建议，不入槽、不忽略、不拆分；真正的写入只发生在用户勾选确认后的 apply 接口里；
  4. 发给 AI 的文本先把 10 位以上的长数字（银行账号、发票号等）脱敏，且不发送任何账号字段。

对外三个能力：
  suggest_global_matches  —— 未分配卡片 -> 项目/卡槽 归属建议（调用大模型）
  suggest_project_cards   —— 指定项目 -> 可能漏掉的关联卡片（调用大模型）
  suggest_noise_cards     —— 退汇冲正对与银行手续费/利息的「建议忽略」清单（本地规则，不调用大模型，也不外传数据）
"""
import json
import re
import sqlite3
from collections import Counter
from pathlib import Path

from config import DB_FILE
from core.ai_bank_parser import AiParseError, _extract_json, call_chat_completion
from core.ai_settings import get_ai_settings, is_ai_available
from core.bank_columns import parse_amount
from core.card_pool import POOL_COLUMNS, bank_row_hook, fetch_rows, get_attached_card_ids

SLOT_LABELS = {
    'bank_pay': '采购付款',
    'in_invoice': '进项发票',
    'out_invoice': '销项发票',
    'bank_receive': '销售收款',
}
FIXED_SLOT_COLUMNS = {
    'bank_pay': 'slot_bank_pay',
    'in_invoice': 'slot_in_invoice',
    'out_invoice': 'slot_out_invoice',
    'bank_receive': 'slot_bank_receive',
}
# (卡片池键, 来源表, 过滤条件, 对应槽位类型)，与 core.card_pool.build_pending_cards 保持一致
_POOL_JOBS = [
    ('bank_pay', 'bank_flow', ('_direction', '支出'), 'bank_pay'),
    ('in_invoice', 'in_invoice', None, 'in_invoice'),
    ('out_invoice', 'out_invoice', None, 'out_invoice'),
    ('bank_receive', 'bank_flow', ('_direction', '收入'), 'bank_receive'),
    ('cash_pay', 'cash_flow', ('direction', '支出'), 'bank_pay'),
    ('cash_receive', 'cash_flow', ('direction', '收入'), 'bank_receive'),
]

DEFAULT_CARD_LIMIT = 60
MAX_CARD_LIMIT = 150
CHUNK_SIZE = 30
MAX_PROJECTS_FOR_AI = 100
MIN_CONFIDENCE = 0.5
AMOUNT_EPS = 0.005

_LONG_DIGITS = re.compile(r'\d{10,}')
_GROUPED_DIGITS = re.compile(r'(?:\d{4}[ \-]){3,}\d{1,4}')
_REVERSAL_RE = re.compile(r'退汇|冲正|退票|退回')
_FEE_RE = re.compile(r'手续费|结息|利息|账户管理费|年费|小额账户管理|短信费|回单费|工本费')


class AiReconcileError(Exception):
    """AI 不可用或调用失败；消息可直接展示给用户。"""


# ── 只读连接 ──────────────────────────────────────────────────────────────────

def open_readonly(db_path=None):
    """以只读 URI 打开数据库：任何 INSERT/UPDATE/DELETE/DDL 都会被 SQLite 直接拒绝。"""
    path = Path(db_path or DB_FILE).resolve()
    conn = sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True)
    conn.execute('PRAGMA query_only = ON')
    return conn


# ── 脱敏 ──────────────────────────────────────────────────────────────────────

def _mask_digits(match):
    text = match.group(0)
    return f'{text[:2]}{"*" * (len(text) - 4)}{text[-2:]}'


def mask_text(value, limit=60):
    """长数字（10 位以上，含 4 位一组的卡号写法）打码后再外发。"""
    text = '' if value is None else str(value).strip()
    text = _GROUPED_DIGITS.sub(lambda m: '*' * 8, text)
    text = _LONG_DIGITS.sub(_mask_digits, text)
    return text[:limit]


# ── 小工具 ────────────────────────────────────────────────────────────────────

def _first(record, keys):
    for key in keys:
        value = record.get(key)
        if value is not None and str(value).strip() and str(value).strip().lower() not in ('nan', 'none'):
            return str(value).strip()
    return ''


def _day(text):
    return str(text or '').strip()[:10]


def _norm_name(text):
    return re.sub(r'[\s\-_()（）·.,，。]', '', str(text or '')).lower()


def _bigrams(text):
    text = _norm_name(text)
    return {text[i:i + 2] for i in range(len(text) - 1)}


def _table_exists(conn, name):
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?", (name,)).fetchone()
    return row is not None


def _table_columns(conn, name):
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{name}")').fetchall()]


# ── 卡片池（只读复刻前端看到的未分配卡片） ───────────────────────────────────

def _normalize_card(record, table, pool, slot_type):
    if table == 'bank_flow':
        amount = parse_amount(record.get('_amount'))
        date = _first(record, ['交易时间', '交易日期', '记账日期'])
        counterparty = _first(record, ['对方户名'])
        summary = _first(record, ['摘要', '备注'])
        goods = ''
    elif table == 'cash_flow':
        amount = parse_amount(record.get('amount'))
        date = _first(record, ['entry_date'])
        counterparty = _first(record, ['counterparty'])
        summary = _first(record, ['remark'])
        goods = ''
    else:
        amount = parse_amount(record.get('价税合计'))
        if amount <= 0:
            amount = parse_amount(record.get('金额')) + parse_amount(record.get('税额'))
        date = _first(record, ['开票日期'])
        if table == 'in_invoice':
            counterparty = _first(record, ['销方名称', '销售方名称', '销售方'])
        else:
            counterparty = _first(record, ['购买方名称', '购方名称'])
        summary = ''
        goods = _first(record, ['货物或应税劳务名称', '产品名称'])
    return {
        'key': f'{table}:{record["id"]}',
        'table': table,
        'card_id': str(record['id']),
        'pool': pool,
        'slot_type': slot_type,
        'amount': round(amount, 2),
        'date': _day(date),
        'counterparty': counterparty,
        'summary': summary,
        'goods': goods,
        'can_split': table == 'bank_flow',
        'is_split_child': False,
        'original_id': str(record['id']),
    }


def _load_split_records(conn):
    if not _table_exists(conn, 'card_splits'):
        return {}
    records = {}
    for original_id, source_table, data in conn.execute(
            'SELECT original_card_id, source_table, splits_data FROM card_splits'):
        try:
            records[(source_table, str(original_id))] = json.loads(data)
        except (TypeError, ValueError):
            continue
    return records


def load_ignored_ids(conn):
    """已被用户确认归档（忽略）的卡片，集合元素为 (表名, 卡片id)。"""
    if not _table_exists(conn, 'card_ignored'):
        return set()
    return {(t, str(i)) for t, i in conn.execute('SELECT source_table, card_id FROM card_ignored')}


def load_unassigned_cards(conn):
    """
    返回卡片池里全部尚未入槽、且金额 > 0 的卡片（金额即剩余可用金额）。
    已拆分的银行卡展示为拆分子卡（id 形如 12_split_1），已入槽的子卡和已归档的卡片被排除。
    全程只有 SELECT，可安全运行在只读连接上（不调用会触发建索引/修复写入的 build_pending_cards）。
    """
    cursor = conn.cursor()
    attached = get_attached_card_ids(cursor)
    splits = _load_split_records(conn)
    ignored = load_ignored_ids(conn)
    cards = []

    for pool, table, where, slot in _POOL_JOBS:
        is_bank = table == 'bank_flow'
        attached_here = {cid for (own, cid) in attached[slot] if own == table}
        try:
            rows = fetch_rows(
                conn, table, POOL_COLUMNS[table], where, attached_here,
                include_blank=is_bank,
                row_hook=bank_row_hook(where[1]) if is_bank else None,
            )
        except sqlite3.Error:
            continue
        for record in rows:
            if (table, str(record['id'])) in ignored:
                continue
            card = _normalize_card(record, table, pool, slot)
            split_data = splits.get((pool, card['card_id'])) if pool in ('bank_pay', 'bank_receive') else None
            if split_data:
                for part in split_data:
                    child_id = f'{card["card_id"]}_split_{part.get("index")}'
                    if child_id in attached_here:
                        continue
                    child = dict(card)
                    child.update({
                        'key': f'{table}:{child_id}', 'card_id': child_id, 'amount': round(float(part.get('amount') or 0), 2),
                        'can_split': False, 'is_split_child': True,
                    })
                    if child['amount'] > 0:
                        cards.append(child)
            elif card['amount'] > 0:
                cards.append(card)

    cards.sort(key=lambda c: (c['date'], c['key']), reverse=True)
    return cards


# ── 项目与特征 ────────────────────────────────────────────────────────────────

def _slot_map(slot_config_raw):
    """槽位类型 -> 项目表里的存放列；普通项目 4 个固定槽，特殊项目按 slot_config 映射到 slot_custom_N。"""
    if slot_config_raw:
        try:
            config = json.loads(slot_config_raw)
        except (TypeError, ValueError):
            config = {}
        mapping = {}
        for index in range(1, 5):
            slot_type = config.get(f'slot{index}')
            if slot_type in SLOT_LABELS and slot_type not in mapping:
                mapping[slot_type] = f'slot_custom_{index}'
        if mapping:
            return mapping
    return dict(FIXED_SLOT_COLUMNS)


def _split_entries(value):
    for part in str(value or '').split(','):
        table, _, card_id = part.strip().partition(':')
        if table and card_id:
            yield table.strip(), card_id.strip()


def resolve_slot_map(slot_config_raw):
    return _slot_map(slot_config_raw)


def _fetch_card_features(conn, wanted):
    """wanted: {表名: {rowid,...}} -> {(表名, rowid): 特征字典}，只读 SELECT。"""
    column_plan = {
        'bank_flow': {'name': ['对方户名'], 'memo': ['摘要']},
        'cash_flow': {'name': ['counterparty'], 'memo': ['remark']},
        'in_invoice': {'name': ['销方名称', '销售方名称', '销售方'], 'goods': ['货物或应税劳务名称', '产品名称']},
        'out_invoice': {'name': ['购买方名称', '购方名称'], 'goods': ['货物或应税劳务名称', '产品名称']},
    }
    amount_plan = {'bank_flow': ['_amount'], 'cash_flow': ['amount'], 'in_invoice': ['价税合计'], 'out_invoice': ['价税合计']}
    out = {}
    for table, ids in wanted.items():
        if table not in column_plan or not _table_exists(conn, table) or not ids:
            continue
        existing = set(_table_columns(conn, table))
        plan = column_plan[table]
        pick = [c for cols in plan.values() for c in cols if c in existing]
        pick += [c for c in amount_plan[table] if c in existing]
        if not pick:
            continue
        select_sql = ', '.join(['rowid'] + [f'"{c}"' for c in pick])
        ids = sorted(ids)
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            marks = ','.join('?' * len(batch))
            for row in conn.execute(f'SELECT {select_sql} FROM "{table}" WHERE rowid IN ({marks})', batch):
                record = dict(zip(['rowid'] + pick, row))
                out[(table, str(record['rowid']))] = {
                    'name': _first(record, plan.get('name', [])),
                    'goods': _first(record, plan.get('goods', [])),
                    'amount': parse_amount(record.get(amount_plan[table][0])) if amount_plan[table][0] in record else 0.0,
                }
    return out


def load_projects(conn, owner_id=None, project_id=None, active_only=True):
    """
    读取项目及其特征（只读）。
    active_only：仅未核验、未锁定的项目；owner_id：销售角色只看自己创建的项目；project_id：只取单个项目。
    """
    if not _table_exists(conn, 'project_master'):
        return []
    cols = set(_table_columns(conn, 'project_master'))
    wanted_cols = ['id', 'project_name', 'source', 'project_type', 'is_verified', 'is_locked', 'owner_id',
                   'slot_bank_pay', 'slot_in_invoice', 'slot_out_invoice', 'slot_bank_receive',
                   'slot_custom_1', 'slot_custom_2', 'slot_custom_3', 'slot_custom_4',
                   'slot_config', 'slot_project_context']
    pick = [c for c in wanted_cols if c in cols]
    conditions, params = [], []
    if project_id is not None:
        conditions.append('id = ?')
        params.append(int(project_id))
    if active_only:
        if 'is_verified' in cols:
            conditions.append('COALESCE(is_verified, 0) = 0')
        if 'is_locked' in cols:
            conditions.append('COALESCE(is_locked, 0) = 0')
    if owner_id is not None and 'owner_id' in cols:
        conditions.append('owner_id = ?')
        params.append(int(owner_id))
    sql = f'SELECT {", ".join(pick)} FROM project_master'
    if conditions:
        sql += ' WHERE ' + ' AND '.join(conditions)
    sql += ' ORDER BY id DESC'
    rows = [dict(zip(pick, r)) for r in conn.execute(sql, params).fetchall()]

    all_slot_cols = ['slot_bank_pay', 'slot_in_invoice', 'slot_out_invoice', 'slot_bank_receive',
                     'slot_custom_1', 'slot_custom_2', 'slot_custom_3', 'slot_custom_4']
    wanted = {}
    for row in rows:
        for col in all_slot_cols:
            for table, card_id in _split_entries(row.get(col)):
                base = card_id.split('_split')[0]
                if base.isdigit():
                    wanted.setdefault(table, set()).add(base)
    features = _fetch_card_features(conn, wanted)

    context_ids = {}
    for row in rows:
        table, _, cid = str(row.get('slot_project_context') or '').partition(':')
        if table == 'project_context' and cid.isdigit():
            context_ids[row['id']] = int(cid)
    contexts = {}
    if context_ids and _table_exists(conn, 'project_context'):
        ctx_cols = set(_table_columns(conn, 'project_context'))
        ctx_pick = [c for c in ('purchase_contract', 'sales_contract', 'reconciliation_year', 'reconciliation_month') if c in ctx_cols]
        if ctx_pick:
            marks = ','.join('?' * len(context_ids))
            for r in conn.execute(f'SELECT id, {", ".join(ctx_pick)} FROM project_context WHERE id IN ({marks})',
                                  list(context_ids.values())):
                contexts[r[0]] = dict(zip(ctx_pick, r[1:]))

    projects = []
    for row in rows:
        slot_map = _slot_map(row.get('slot_config'))
        names, goods = Counter(), Counter()
        slot_stats = {}
        for slot_type, col in slot_map.items():
            count, total = 0, 0.0
            for table, card_id in _split_entries(row.get(col)):
                count += 1
                feat = features.get((table, card_id.split('_split')[0]))
                if feat:
                    if feat['name']:
                        names[feat['name']] += 1
                    if feat['goods']:
                        goods[feat['goods']] += 1
                    if '_split' not in card_id:
                        total += feat['amount']
            slot_stats[slot_type] = {'count': count, 'sum': round(total, 2)}
        ctx = contexts.get(context_ids.get(row['id']), {})
        projects.append({
            'id': row['id'],
            'name': row.get('project_name') or '',
            'source': row.get('source') or '',
            'type': row.get('project_type') or 'normal',
            'owner_id': row.get('owner_id'),
            'slot_map': slot_map,
            'slot_stats': slot_stats,
            'counterparties': [n for n, _ in names.most_common(6)],
            'goods': [g for g, _ in goods.most_common(6)],
            'purchase_contract': ctx.get('purchase_contract') or 0,
            'sales_contract': ctx.get('sales_contract') or 0,
            'period': '-'.join(str(ctx[k]) for k in ('reconciliation_year', 'reconciliation_month') if ctx.get(k)),
        })
    return projects


# ── AI 调用与结果校验 ─────────────────────────────────────────────────────────

_MATCH_SYSTEM_PROMPT = (
    '你是企业财务对账助手。给你一批「尚未分配到项目」的卡片（银行流水/发票/现金记录）和一批进行中的项目'
    '（含项目已挂载卡片体现出的客户/供应商/货物特征）。请判断每张卡片最可能属于哪个项目的哪个卡槽。\n'
    '只输出一个 JSON 对象：{"suggestions":[{"card_id":卡片 key(原样返回),"project_id":项目ID(整数),'
    '"slot_type":卡片的 slot_type(原样返回),"suggested_amount":建议入槽金额(数字),'
    '"confidence":0到1之间的置信度,"reason":不超过40字的中文判断依据}]}\n'
    '规则：\n'
    '1. 只能使用输入里出现过的 card_id 和 project_id，严禁编造；\n'
    '2. 没有明确依据（对手方/货物/金额/时间吻合）的卡片不要给建议，宁缺毋滥；\n'
    '3. suggested_amount 默认等于卡片 amount；只有判断该笔款项被多个项目分摊、且能确定本项目份额时，才给出小于 amount 的金额；\n'
    '4. 同一张卡片最多给一条建议；\n'
    '5. 卡片的 slot_type 决定它能放进哪类卡槽，项目的 slot_types 里必须包含它。'
)


def _card_payload(card):
    return {
        'card_id': card['key'], 'slot_type': card['slot_type'], 'date': card['date'], 'amount': card['amount'],
        'counterparty': mask_text(card['counterparty']), 'summary': mask_text(card['summary']),
        'goods': mask_text(card['goods']),
    }


def _project_payload(project):
    return {
        'project_id': project['id'], 'name': mask_text(project['name']), 'slot_types': sorted(project['slot_map']),
        'known_counterparties': [mask_text(n) for n in project['counterparties']],
        'known_goods': [mask_text(g) for g in project['goods']],
        'filled': {k: v for k, v in project['slot_stats'].items() if v['count']},
        'purchase_contract': project['purchase_contract'], 'sales_contract': project['sales_contract'],
        'period': project['period'],
    }


def build_ai_payload(cards, projects):
    """外发给 AI 的完整载荷（已脱敏，不含账号字段）。单独成函数便于审计与测试。"""
    return {'cards': [_card_payload(c) for c in cards], 'projects': [_project_payload(p) for p in projects]}


def _default_ask(system_prompt, payload):
    settings = get_ai_settings()
    if not is_ai_available(settings):
        raise AiReconcileError('AI 未启用或未配置 API Key，请先到「系统设置」里配置 AI 后再使用')
    settings = dict(settings, timeout=max(settings['timeout'], 60))
    try:
        text = call_chat_completion(settings, [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)},
        ])
        return _extract_json(text)
    except AiParseError as e:
        raise AiReconcileError(str(e))


def validate_suggestions(raw, cards_by_key, projects_by_id, fixed_project_id=None, min_confidence=MIN_CONFIDENCE):
    """
    校验 AI 返回：card_id / project_id 必须真实存在，卡槽类型必须匹配，金额不得超过剩余可用金额，
    需要拆单的只允许未拆分的银行卡。返回 (通过的建议列表, 丢弃原因计数)。
    """
    discarded = Counter()
    best = {}
    items = raw.get('suggestions') if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return [], discarded

    for item in items:
        if not isinstance(item, dict):
            discarded['格式错误'] += 1
            continue
        card = cards_by_key.get(str(item.get('card_id') or '').strip())
        if card is None:
            discarded['卡片不存在(疑似幻觉)'] += 1
            continue
        try:
            project_id = int(item.get('project_id'))
        except (TypeError, ValueError):
            discarded['项目ID无效'] += 1
            continue
        if fixed_project_id is not None and project_id != int(fixed_project_id):
            discarded['非目标项目'] += 1
            continue
        project = projects_by_id.get(project_id)
        if project is None:
            discarded['项目不存在(疑似幻觉)'] += 1
            continue
        slot_type = str(item.get('slot_type') or card['slot_type']).strip()
        if slot_type != card['slot_type'] or slot_type not in project['slot_map']:
            discarded['卡槽类型不匹配'] += 1
            continue
        try:
            amount = card['amount'] if item.get('suggested_amount') in (None, '') else round(float(item['suggested_amount']), 2)
        except (TypeError, ValueError):
            discarded['金额无效'] += 1
            continue
        if amount <= 0 or amount > card['amount'] + AMOUNT_EPS:
            discarded['金额超出剩余可用金额'] += 1
            continue
        needs_split = amount < card['amount'] - AMOUNT_EPS
        if needs_split and (not card['can_split'] or card['amount'] - amount < 0.01):
            discarded['该卡片不支持拆单'] += 1
            continue
        try:
            confidence = max(0.0, min(1.0, float(item.get('confidence'))))
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < min_confidence:
            discarded['置信度过低'] += 1
            continue
        result = {
            'card_key': card['key'], 'card_id': card['card_id'], 'source_table': card['table'], 'pool': card['pool'],
            'card_date': card['date'], 'counterparty': card['counterparty'] or card['summary'], 'summary': card['summary'],
            'goods': card['goods'], 'card_amount': card['amount'], 'suggested_amount': amount,
            'needs_split': needs_split, 'remainder': round(card['amount'] - amount, 2) if needs_split else 0,
            'project_id': project_id, 'project_name': project['name'], 'slot_type': slot_type,
            'slot_label': SLOT_LABELS[slot_type], 'confidence': round(confidence, 2),
            'reason': str(item.get('reason') or '').strip()[:120],
        }
        previous = best.get(card['key'])
        if previous is None or result['confidence'] > previous['confidence']:
            best[card['key']] = result
    return sorted(best.values(), key=lambda r: -r['confidence']), discarded


def _filter_cards(cards, filters):
    filters = filters or {}
    slot_types = set(filters.get('slot_types') or [])
    keyword = str(filters.get('keyword') or '').strip().lower()
    date_from = _day(filters.get('date_from'))
    date_to = _day(filters.get('date_to'))
    out = []
    for card in cards:
        if slot_types and card['slot_type'] not in slot_types:
            continue
        if keyword and keyword not in f'{card["counterparty"]} {card["summary"]} {card["goods"]}'.lower():
            continue
        if date_from and card['date'] < date_from:
            continue
        if date_to and card['date'] > date_to:
            continue
        out.append(card)
    return out


def _run_matching(cards, projects, ask, fixed_project_id=None, min_confidence=MIN_CONFIDENCE):
    projects_by_id = {p['id']: p for p in projects}
    suggestions, discarded, raw_total, calls = [], Counter(), 0, 0
    for start in range(0, len(cards), CHUNK_SIZE):
        chunk = cards[start:start + CHUNK_SIZE]
        raw = ask(_MATCH_SYSTEM_PROMPT, build_ai_payload(chunk, projects))
        calls += 1
        raw_total += len(raw.get('suggestions') or []) if isinstance(raw, dict) and isinstance(raw.get('suggestions'), list) else 0
        accepted, dropped = validate_suggestions(
            raw, {c['key']: c for c in chunk}, projects_by_id, fixed_project_id, min_confidence)
        suggestions.extend(accepted)
        discarded.update(dropped)
    suggestions.sort(key=lambda r: -r['confidence'])
    return {
        'suggestions': suggestions,
        'stats': {'analyzed_cards': len(cards), 'projects': len(projects), 'ai_calls': calls,
                  'ai_returned': raw_total, 'accepted': len(suggestions), 'discarded': dict(discarded)},
    }


# ── 能力 A：全局未分配卡片归属建议 ───────────────────────────────────────────

def suggest_global_matches(filters=None, limit=DEFAULT_CARD_LIMIT, owner_id=None, db_path=None,
                           min_confidence=MIN_CONFIDENCE, ask=None):
    ask = ask or _default_ask
    limit = max(1, min(int(limit or DEFAULT_CARD_LIMIT), MAX_CARD_LIMIT))
    conn = open_readonly(db_path)
    try:
        cards = _filter_cards(load_unassigned_cards(conn), filters)[:limit]
        projects = load_projects(conn, owner_id=owner_id)[:MAX_PROJECTS_FOR_AI]
    finally:
        conn.close()
    if not cards:
        return {'suggestions': [], 'stats': {'analyzed_cards': 0, 'projects': len(projects), 'ai_calls': 0,
                                             'ai_returned': 0, 'accepted': 0, 'discarded': {}},
                'message': '当前筛选范围内没有未分配的卡片'}
    if not projects:
        return {'suggestions': [], 'stats': {'analyzed_cards': len(cards), 'projects': 0, 'ai_calls': 0,
                                             'ai_returned': 0, 'accepted': 0, 'discarded': {}},
                'message': '没有可入槽的进行中项目（已核验或已锁定的项目不参与建议）'}
    return _run_matching(cards, projects, ask, min_confidence=min_confidence)


# ── 能力 B：单项目反向找卡 ───────────────────────────────────────────────────

def _relevance(card, project):
    keys = set(_bigrams(project['name']))
    for text in project['counterparties'] + project['goods']:
        keys |= _bigrams(text)
    score = len(keys & (_bigrams(card['counterparty']) | _bigrams(card['goods']) | _bigrams(card['summary'])))
    for contract in (project['purchase_contract'], project['sales_contract']):
        if contract and abs(card['amount'] - float(contract)) < AMOUNT_EPS:
            score += 5
    return score


def suggest_project_cards(project_id, owner_id=None, db_path=None, min_confidence=MIN_CONFIDENCE, ask=None):
    ask = ask or _default_ask
    conn = open_readonly(db_path)
    try:
        projects = load_projects(conn, owner_id=owner_id, project_id=project_id, active_only=False)
        if not projects:
            raise AiReconcileError('项目不存在，或你没有权限查看该项目')
        project = projects[0]
        cards = [c for c in load_unassigned_cards(conn) if c['slot_type'] in project['slot_map']]
    finally:
        conn.close()

    scored = sorted(cards, key=lambda c: _relevance(c, project), reverse=True)
    relevant = [c for c in scored if _relevance(c, project) > 0][:80]
    if len(relevant) < 40:
        seen = {c['key'] for c in relevant}
        relevant += [c for c in cards if c['key'] not in seen][:40 - len(relevant)]
    if not relevant:
        return {'suggestions': [], 'project': {'id': project['id'], 'name': project['name']},
                'stats': {'analyzed_cards': 0, 'projects': 1, 'ai_calls': 0, 'ai_returned': 0, 'accepted': 0, 'discarded': {}},
                'message': '卡片池里没有可供该项目使用的未分配卡片'}
    result = _run_matching(relevant, [project], ask, fixed_project_id=project['id'], min_confidence=min_confidence)
    result['project'] = {'id': project['id'], 'name': project['name']}
    return result


# ── 能力 C：退汇冲正 / 银行手续费（本地规则，不外传数据） ────────────────────

def _noise_view(card):
    return {
        'card_key': card['key'], 'card_id': card['card_id'], 'source_table': card['table'], 'pool': card['pool'],
        'card_date': card['date'], 'counterparty': card['counterparty'], 'summary': card['summary'],
        'card_amount': card['amount'], 'direction': '收入' if card['pool'] == 'bank_receive' else '支出',
    }


def find_noise(cards):
    banks = [c for c in cards if c['table'] == 'bank_flow' and not c['is_split_child']]
    pays = [c for c in banks if c['pool'] == 'bank_pay']
    receives = [c for c in banks if c['pool'] == 'bank_receive']
    used, items = set(), []

    for pay in pays:
        name = _norm_name(pay['counterparty'])
        if not name:
            continue
        candidates = [
            r for r in receives
            if r['key'] not in used and _norm_name(r['counterparty']) == name
            and abs(r['amount'] - pay['amount']) < AMOUNT_EPS
            and (_REVERSAL_RE.search(pay['summary']) or _REVERSAL_RE.search(r['summary']))
        ]
        if not candidates or pay['key'] in used:
            continue
        match = min(candidates, key=lambda r: abs(int(r['date'].replace('-', '')[:8] or 0) - int(pay['date'].replace('-', '')[:8] or 0)))
        used.update({pay['key'], match['key']})
        items.append({
            'kind': 'reversal_pair', 'confidence': 0.95,
            'cards': [_noise_view(pay), _noise_view(match)],
            'reason': f'同对手方、同金额 ¥{pay["amount"]:,.2f}，一收一支且摘要含退汇/冲正，两笔相互抵消',
        })

    for card in banks:
        if card['key'] in used:
            continue
        keyword = _FEE_RE.search(card['summary'] or '') or _FEE_RE.search(card['counterparty'] or '')
        if not keyword:
            continue
        party = card['counterparty']
        if party and party != card['summary'] and '银行' not in party and not _FEE_RE.search(party):
            continue
        items.append({
            'kind': 'fee', 'confidence': 0.85, 'cards': [_noise_view(card)],
            'reason': f'摘要含「{keyword.group(0)}」，疑似银行手续费/利息，通常不属于任何项目',
        })
    return items


def suggest_noise_cards(filters=None, limit=MAX_CARD_LIMIT * 4, db_path=None):
    conn = open_readonly(db_path)
    try:
        cards = _filter_cards(load_unassigned_cards(conn), filters)[:limit]
    finally:
        conn.close()
    items = find_noise(cards)
    return {'items': items,
            'stats': {'analyzed_cards': len(cards), 'reversal_pairs': sum(i['kind'] == 'reversal_pair' for i in items),
                      'fees': sum(i['kind'] == 'fee' for i in items)}}
