"""
AI 智能对账建议接口。

  POST /api/ai/reconcile/suggest   纯只读分析：只读连接 + 只返回建议，绝不写库
  POST /api/ai/reconcile/apply     仅执行用户勾选确认后的条目；单事务、全有或全无，写审计日志
  GET  /api/ai/reconcile/ignored   已归档（忽略）的卡片清单
  POST /api/ai/reconcile/restore   撤销归档，卡片回到未分配池

入槽/拆分复用 routes.api 里的 _attach_card_to_slot 与 card_splits 表（与画布「拆分」按钮写入格式一致），
不另起一套写入逻辑。
"""
import json
import uuid

from flask import Blueprint, jsonify, request, session

from core import ai_reconcile as engine
from core.auth import get_current_role, get_current_user_id, get_current_username
from core.db_connection import db_cursor
from core.error_handling import ForbiddenError, NotFoundError, ValidationError, api_error_handler

ai_reconcile_bp = Blueprint('ai_reconcile', __name__)

MAX_APPLY_ITEMS = 100
_REVIEW_ROLES = ('admin', 'finance')


@ai_reconcile_bp.before_request
def _require_login():
    if 'user' not in session:
        return jsonify({'success': False, 'error': {'message': '请先登录', 'status': 401}}), 401


def _require_review_role():
    if get_current_role() not in _REVIEW_ROLES:
        raise ForbiddenError('退汇/手续费归档仅限管理员或财务操作')


def _owner_scope():
    """销售只能看到/操作自己创建的项目，与 /api/projects 的数据隔离保持一致。"""
    return get_current_user_id() if get_current_role() == 'sales' else None


# ── 建表（只在 apply / restore 这类写路径调用；suggest 路径绝不建表） ────────

def _ensure_tables(cursor):
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS card_ignored (
            source_table TEXT NOT NULL,
            card_id      TEXT NOT NULL,
            card_date    TEXT,
            counterparty TEXT,
            summary      TEXT,
            amount       REAL,
            direction    TEXT,
            reason       TEXT,
            ignored_by   TEXT,
            ignored_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (source_table, card_id)
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS ai_reconcile_audit (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id   TEXT NOT NULL,
            action     TEXT NOT NULL,
            card_key   TEXT,
            project_id INTEGER,
            slot_type  TEXT,
            amount     REAL,
            detail     TEXT,
            operator   TEXT,
            role       TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')


def _audit(cursor, batch_id, action, card_key, project_id, slot_type, amount, detail):
    cursor.execute(
        'INSERT INTO ai_reconcile_audit (batch_id, action, card_key, project_id, slot_type, amount, detail, operator, role) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (batch_id, action, card_key, project_id, slot_type, amount,
         json.dumps(detail, ensure_ascii=False), get_current_username() or '', get_current_role() or ''))


# ── suggest：只读 ─────────────────────────────────────────────────────────────

@ai_reconcile_bp.route('/api/ai/reconcile/suggest', methods=['POST'])
@api_error_handler
def suggest():
    data = request.get_json(silent=True) or {}
    mode = data.get('mode', 'global')
    filters = data.get('filters') if isinstance(data.get('filters'), dict) else None
    try:
        if mode == 'global':
            result = engine.suggest_global_matches(
                filters=filters, limit=data.get('limit') or engine.DEFAULT_CARD_LIMIT, owner_id=_owner_scope())
        elif mode == 'project':
            try:
                project_id = int(data.get('project_id'))
            except (TypeError, ValueError):
                raise ValidationError('缺少有效的 project_id')
            result = engine.suggest_project_cards(project_id, owner_id=_owner_scope())
        elif mode == 'noise':
            _require_review_role()
            result = engine.suggest_noise_cards(filters=filters)
        else:
            raise ValidationError(f'不支持的分析模式: {mode}')
    except engine.AiReconcileError as e:
        raise ValidationError(str(e))
    result['success'] = True
    result['read_only'] = True
    return jsonify(result)


# ── apply：仅执行用户勾选确认的条目 ───────────────────────────────────────────

def _to_amount(value):
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def _validate_items(conn, items):
    """逐条对「当前库里的真实状态」重新校验，不信任前端传来的任何展示字段。返回 (计划, 错误列表)。"""
    pool = {c['key']: c for c in engine.load_unassigned_cards(conn)}
    plans, errors, seen = [], [], set()
    projects = {}
    role = get_current_role()

    for index, item in enumerate(items, 1):
        label = f'第 {index} 条'
        if not isinstance(item, dict):
            errors.append(f'{label}：格式错误')
            continue
        action = item.get('action')
        key = str(item.get('card_key') or '').strip()
        if action not in ('attach', 'ignore'):
            errors.append(f'{label}：不支持的操作 {action}')
            continue
        if key in seen:
            errors.append(f'{label}：同一张卡片在本次提交中重复出现')
            continue
        seen.add(key)
        card = pool.get(key)
        if card is None:
            errors.append(f'{label}：卡片已不在未分配池中（可能已被入槽或归档），请重新分析')
            continue

        if action == 'ignore':
            if role not in _REVIEW_ROLES:
                errors.append(f'{label}：归档仅限管理员或财务')
            elif card['table'] != 'bank_flow' or card['is_split_child']:
                errors.append(f'{label}：只有未拆分的银行流水可以归档')
            else:
                plans.append({'action': 'ignore', 'card': card, 'reason': str(item.get('reason') or '')[:200]})
            continue

        try:
            project_id = int(item.get('project_id'))
        except (TypeError, ValueError):
            errors.append(f'{label}：缺少有效的项目')
            continue
        if project_id not in projects:
            found = engine.load_projects(conn, owner_id=_owner_scope(), project_id=project_id, active_only=True)
            projects[project_id] = found[0] if found else None
        project = projects[project_id]
        if project is None:
            errors.append(f'{label}：项目不存在、已核验/已锁定，或你没有权限操作')
            continue
        slot_type = str(item.get('slot_type') or card['slot_type'])
        if slot_type != card['slot_type'] or slot_type not in project['slot_map']:
            errors.append(f'{label}：卡片类型与项目卡槽不匹配')
            continue
        amount = _to_amount(item.get('amount'))
        if amount is None or amount <= 0 or amount > card['amount'] + engine.AMOUNT_EPS:
            errors.append(f'{label}：入槽金额无效或超出剩余可用金额 ¥{card["amount"]:,.2f}')
            continue
        needs_split = amount < card['amount'] - engine.AMOUNT_EPS
        if needs_split and (not card['can_split'] or card['amount'] - amount < 0.01):
            errors.append(f'{label}：该卡片不支持拆单，只能全额入槽')
            continue
        plans.append({'action': 'attach', 'card': card, 'project': project, 'slot_type': slot_type,
                      'amount': amount, 'needs_split': needs_split})
    return plans, errors


@ai_reconcile_bp.route('/api/ai/reconcile/apply', methods=['POST'])
@api_error_handler
def apply():
    from routes.api import _attach_card_to_slot, _check_project_editable, _ensure_card_splits_table, _ensure_project_master_table

    data = request.get_json(silent=True) or {}
    if data.get('confirmed') is not True:
        raise ValidationError('必须由用户确认后才能执行')
    items = data.get('items')
    if not isinstance(items, list) or not items:
        raise ValidationError('没有选中的条目')
    if len(items) > MAX_APPLY_ITEMS:
        raise ValidationError(f'一次最多确认 {MAX_APPLY_ITEMS} 条')

    batch_id = uuid.uuid4().hex[:12]
    applied = []
    with db_cursor() as cursor:
        conn = cursor.connection
        _ensure_tables(cursor)
        _ensure_project_master_table(cursor)
        _ensure_card_splits_table(cursor)
        plans, errors = _validate_items(conn, items)
        if errors:
            raise ValidationError('部分条目未通过校验，本次未执行任何操作', details=errors)

        for plan in plans:
            card = plan['card']
            if plan['action'] == 'ignore':
                cursor.execute(
                    'INSERT OR IGNORE INTO card_ignored (source_table, card_id, card_date, counterparty, summary, amount, '
                    'direction, reason, ignored_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (card['table'], card['card_id'], card['date'], card['counterparty'], card['summary'], card['amount'],
                     '收入' if card['pool'] == 'bank_receive' else '支出', plan['reason'], get_current_username() or ''))
                _audit(cursor, batch_id, 'ignore', card['key'], None, None, card['amount'],
                       {'confirmed_by_user': True, 'reason': plan['reason']})
                applied.append({'card_key': card['key'], 'action': 'ignore'})
                continue

            project = plan['project']
            _check_project_editable(cursor, project['id'])
            attach_id = card['card_id']
            if plan['needs_split']:
                remainder = round(card['amount'] - plan['amount'], 2)
                cursor.execute(
                    'INSERT INTO card_splits (split_id, original_card_id, source_table, split_count, splits_data) '
                    'VALUES (?, ?, ?, ?, ?)',
                    (str(uuid.uuid4()), int(card['card_id']), card['pool'], 2, json.dumps([
                        {'amount': plan['amount'], 'index': 1, 'total': 2},
                        {'amount': remainder, 'index': 2, 'total': 2},
                    ])))
                attach_id = f'{card["card_id"]}_split_1'
            _attach_card_to_slot(cursor, project['id'], project['slot_map'][plan['slot_type']], attach_id, card['table'])
            _audit(cursor, batch_id, 'attach_split' if plan['needs_split'] else 'attach', card['key'], project['id'],
                   plan['slot_type'], plan['amount'],
                   {'confirmed_by_user': True, 'attached_as': f'{card["table"]}:{attach_id}',
                    'card_amount': card['amount'], 'project_name': project['name']})
            applied.append({'card_key': card['key'], 'action': 'attach', 'project_id': project['id'],
                            'attached_as': f'{card["table"]}:{attach_id}'})

    return jsonify({'success': True, 'batch_id': batch_id, 'applied': applied, 'count': len(applied),
                    'message': f'已按你的确认执行 {len(applied)} 项'})


# ── 已归档清单与撤销 ──────────────────────────────────────────────────────────

@ai_reconcile_bp.route('/api/ai/reconcile/ignored', methods=['GET'])
@api_error_handler
def list_ignored():
    _require_review_role()
    with db_cursor() as cursor:
        cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='card_ignored'")
        if not cursor.fetchone():
            return jsonify({'success': True, 'items': []})
        cursor.execute(
            'SELECT source_table, card_id, card_date, counterparty, summary, amount, direction, reason, ignored_by, ignored_at '
            'FROM card_ignored ORDER BY ignored_at DESC LIMIT 300')
        names = ['source_table', 'card_id', 'card_date', 'counterparty', 'summary', 'amount', 'direction',
                 'reason', 'ignored_by', 'ignored_at']
        items = [dict(zip(names, row)) for row in cursor.fetchall()]
    return jsonify({'success': True, 'items': items})


@ai_reconcile_bp.route('/api/ai/reconcile/restore', methods=['POST'])
@api_error_handler
def restore_ignored():
    _require_review_role()
    data = request.get_json(silent=True) or {}
    keys = data.get('card_keys')
    if not isinstance(keys, list) or not keys or len(keys) > MAX_APPLY_ITEMS:
        raise ValidationError('请选择要恢复的卡片')
    batch_id = uuid.uuid4().hex[:12]
    restored = 0
    with db_cursor() as cursor:
        _ensure_tables(cursor)
        for key in keys:
            table, _, card_id = str(key).partition(':')
            cursor.execute('DELETE FROM card_ignored WHERE source_table = ? AND card_id = ?', (table, card_id))
            if cursor.rowcount:
                restored += 1
                _audit(cursor, batch_id, 'restore_ignored', str(key), None, None, None, {'confirmed_by_user': True})
    if not restored:
        raise NotFoundError('所选卡片不在归档清单中')
    return jsonify({'success': True, 'restored': restored, 'message': f'已恢复 {restored} 张卡片到未分配池'})
